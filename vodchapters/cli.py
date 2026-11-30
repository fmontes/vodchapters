"""Command line: parse arguments, run the pipeline, print the outcome, and set the exit code."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import shlex
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any

from . import pipeline, recordings, restream, settings
from .chapters import chapter_block, read_chapters, shift_chapters, write_chapters
from .pipeline import Options, RunResult
from .settings import (COMMAND, EXIT_BLOCKED, EXIT_FAILED, EXIT_OK, EXIT_REAUTH, ReauthRequired,
                       StopRun, env_path)
from .state import State
from .transcripts import transcript_duration
from .youtube import YouTubeClient


def video_id_arg(value: str) -> str:
    """Reject anything but a plain ID: it becomes file names and the glob that deletes audio."""
    if not re.fullmatch(r"[A-Za-z0-9_-]+", value):
        raise argparse.ArgumentTypeError(f"not a YouTube video ID: {value!r}")
    return value


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="vodchapters",
        description="Add chapters to recorded livestreams on YouTube. With no command, process the "
                    "next batch of videos. Commands: `vodchapters status`, `vodchapters shift VIDEO_ID`.")
    parser.add_argument("--batch-size", type=int, default=5)
    parser.add_argument("--video", type=video_id_arg, help="process only this video ID")
    parser.add_argument("--retry-failed", action="store_true")
    parser.add_argument("--force", action="store_true",
                        help="with --video: process the episode whatever its status, e.g. "
                             "re-publish a completed one from its saved chapters")
    parser.add_argument("--dry-run", action="store_true", help="transcribe/generate chapters without YouTube updates")
    parser.add_argument("--channel", default=os.environ.get("YOUTUBE_CHANNEL_URL"))
    parser.add_argument("--model", "--mw-model", dest="model",
                        help="transcription model; defaults to TRANSCRIBER_MODEL, then the engine's own default")
    parser.add_argument("--language", default=os.environ.get("TRANSCRIPT_LANGUAGE", "auto"))
    parser.add_argument("--min-delay", type=float, default=15)
    parser.add_argument("--max-delay", type=float, default=45)
    parser.add_argument("--client-secret", type=Path, default=env_path("YOUTUBE_CLIENT_SECRET", settings.ROOT / "client_secret.json"))
    parser.add_argument("--token", type=Path, default=env_path("YOUTUBE_TOKEN", settings.ROOT / "token.json"))
    parser.add_argument("--skip-trim-check", action="store_true",
                        help="publish even when the video is much shorter than its transcript "
                             "(use when the cut was at the end, so timestamps are still right)")
    parser.add_argument("--audio-fallback", action="store_true",
                        help="do not wait for a Restream transcription that is still in progress; "
                             "download the YouTube audio and transcribe it locally now")
    parser.add_argument("--json", action="store_true",
                        help="print one JSON report on stdout; progress goes to stderr")
    parser.add_argument("--auth", action="store_true",
                        help="grant YouTube access in a browser, save the token, and exit")
    args = parser.parse_args()
    if not args.auth and not args.video and not args.channel:
        parser.error("set YOUTUBE_CHANNEL_URL or pass --channel (unless using --video)")
    if args.force and not args.video:
        parser.error("--force needs --video, so a whole channel is never re-published by accident")
    if args.batch_size < 1 or args.min_delay < 0 or args.max_delay < args.min_delay:
        parser.error("invalid batch size or delay range")
    return args


def authorize(args: argparse.Namespace) -> int:
    print("Opening the browser for YouTube access; approve within 5 minutes.", flush=True)
    try:
        client = YouTubeClient(args.client_secret, args.token, interactive=True)
        problem = client.ownership_problem(os.environ.get("YOUTUBE_CHANNEL_ID", "").strip())
    except Exception as exc:
        print(f"Authorization failed: {exc}", file=sys.stderr)
        return 1
    print(f"Authorized. Token saved to {args.token}")
    if problem:
        print(f"{problem} Run --auth again with the account that owns the podcast.",
              file=sys.stderr)
        return 1
    return EXIT_OK


def run(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    """Run one batch and return the exit code with the report for --json."""
    def report(code: int, outcome: RunResult, next_action: str | None) -> tuple[int, dict[str, Any]]:
        statuses = [episode.status for episode in outcome.episodes]
        return code, {
            "ok": code == EXIT_OK, "exit_code": code, "dry_run": bool(args.dry_run),
            "processed": len(statuses),
            "completed": statuses.count("completed"), "ready": statuses.count("ready"),
            "waiting": statuses.count("waiting"), "failed": statuses.count("failed"),
            "stopped": outcome.stopped, "next_action": next_action,
            "episodes": [asdict(episode) for episode in outcome.episodes],
        }

    youtube: YouTubeClient | None = None
    if not args.dry_run:
        # Check the grant before touching any episode: a dead token must fail in a second,
        # not hang on a browser callback or leave an episode marked blocked.
        try:
            youtube = YouTubeClient(args.client_secret, args.token)
        except ReauthRequired as exc:
            print(str(exc), file=sys.stderr)
            return report(EXIT_REAUTH, RunResult(stopped=str(exc)), f"Ask a person to run: {COMMAND} --auth")
        except StopRun as exc:
            print(f"Startup failure: {exc}", file=sys.stderr)
            return report(EXIT_BLOCKED, RunResult(stopped=str(exc)), "Retry later.")
    options = Options(
        video_id=args.video, channel=args.channel, batch_size=args.batch_size,
        retry_failed=args.retry_failed, force=args.force, model=args.model, language=args.language,
        download_delay=(args.min_delay, args.max_delay), skip_trim_check=args.skip_trim_check,
        audio_fallback=args.audio_fallback)
    settings.prepare_dirs()
    state = State(settings.STATE_DB)
    try:
        outcome = pipeline.run(options, state, youtube)
    finally:
        state.close()

    statuses = [episode.status for episode in outcome.episodes]
    if outcome.needs_reauth:
        code, next_action = EXIT_REAUTH, f"Ask a person to run: {COMMAND} --auth"
    elif outcome.stopped and not outcome.startup_failed:
        code, next_action = EXIT_BLOCKED, "Retry later; blocked episodes resume from their last stage."
    elif "failed" in statuses or outcome.startup_failed:
        code, next_action = EXIT_FAILED, "Read each failed episode's error and next_action."
    elif "waiting" in statuses:
        code, next_action = EXIT_BLOCKED, "Run again in a few minutes; Restream is still transcribing."
    else:
        code, next_action = EXIT_OK, None
    print("\nBatch complete")
    for label in ("completed", "ready", "waiting", "failed", "blocked"):
        if label in statuses:
            print(f"{label.capitalize()}: {statuses.count(label)}")
    print(f"Stopped early: {outcome.stopped or 'no'}")
    return report(code, outcome, next_action)


def emit(payload: dict[str, Any], as_json: bool, lines: list[str]) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2) if as_json else "\n".join(lines))


def cmd_status(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="vodchapters status", description="Show pipeline state without changing it.")
    parser.add_argument("--video", type=video_id_arg, help="show only this video ID")
    parser.add_argument("--all", action="store_true", help="list completed episodes too")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    if not settings.STATE_DB.exists():
        emit({"counts": {}, "episodes": []}, args.json, ["No state yet; nothing has been processed."])
        return EXIT_OK
    state = State(settings.STATE_DB, readonly=True)
    try:
        rows = state.rows()
    finally:
        state.close()
    counts: dict[str, int] = {}
    for row in rows:
        counts[row["status"]] = counts.get(row["status"], 0) + 1
    if args.video:
        rows = [row for row in rows if row["video_id"] == args.video]
        if not rows:
            emit({"error": f"unknown video {args.video}"}, args.json, [f"Unknown video {args.video}"])
            return EXIT_FAILED
    elif not args.all:
        rows = [row for row in rows if row["status"] != "completed"]
    episodes = [{
        "video_id": row["video_id"], "title": row["title"], "status": row["status"],
        "stage": row["last_stage"], "error": row["error"], "updated_at": row["updated_at"],
        "has_transcript": (settings.TRANSCRIPTS_DIR / f"{row['video_id']}.json").exists(),
        "has_chapters": (settings.CHAPTERS_DIR / f"{row['video_id']}.json").exists(),
    } for row in rows]
    lines = ["  ".join(f"{name}: {count}" for name, count in sorted(counts.items())) or "no episodes"]
    lines += [f"{e['video_id']}  {e['status']:<9}  {e['title']}"
              + (f"\n    stopped at {e['stage']}: {e['error']}" if e["error"] else "")
              for e in episodes]
    if not episodes:
        lines.append("Nothing pending.")
    emit({"counts": counts, "episodes": episodes}, args.json, lines)
    return EXIT_OK


def cmd_shift(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="vodchapters shift",
        description="Move an episode's saved chapters when the published video was trimmed. "
                    "Changes only local files; publish afterwards with --video ID.")
    parser.add_argument("video", type=video_id_arg)
    parser.add_argument("--seconds", type=int, required=True,
                        help="offset to add, negative when the start of the stream was cut (e.g. -309)")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    chapters_path = settings.CHAPTERS_DIR / f"{args.video}.json"
    transcript_path = settings.TRANSCRIPTS_DIR / f"{args.video}.json"
    try:
        before, already_shifted = read_chapters(chapters_path)
        total = already_shifted + args.seconds
        published_seconds = transcript_duration(json.loads(transcript_path.read_text())) + total
        after = shift_chapters(before, args.seconds, published_seconds)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        emit({"ok": False, "error": str(exc)}, args.json, [f"Shift failed, nothing changed: {exc}"])
        return EXIT_FAILED
    write_chapters(chapters_path, after, total)
    if settings.STATE_DB.exists():
        state = State(settings.STATE_DB)
        try:
            if state.stored(args.video):
                state.save(args.video, "pending", "chapters")  # Reopen it so a plain run publishes.
        finally:
            state.close()
    publish = f"{COMMAND} --video {args.video}"
    emit({"ok": True, "video_id": args.video, "seconds": args.seconds, "total_shift_seconds": total,
          "dropped": len(before) - len(after), "before": before, "after": after,
          "next_action": f"Publish with: {publish}"}, args.json,
         [chapter_block(after), "", f"Shifted {len(after)} chapters by {args.seconds}s "
          f"({len(before) - len(after)} dropped). Publish with: {publish}"])
    return EXIT_OK


def cmd_recordings(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="vodchapters recordings",
        description="Download new Restream episode masters before Restream deletes them "
                    "(about 15 days). Only events named here are ever acquired.")
    parser.add_argument("--out", type=Path, default=settings.RECORDINGS_DIR,
                        help="folder for the masters; point it outside the repository")
    parser.add_argument("--event-id", action="append", default=[],
                        help="Restream event ID to acquire; repeat for several")
    parser.add_argument("--allowlist", type=Path,
                        help="file with one permitted event ID per line; '#' starts a comment")
    parser.add_argument("--ingest-command",
                        help="command that receives each saved master as its last argument")
    parser.add_argument("--dry-run", action="store_true",
                        help="report what would be acquired without downloading")
    parser.add_argument("--json", action="store_true", help="print one JSON report on stdout")
    args = parser.parse_args(argv)

    try:
        event_ids = recordings.resolve_allowlist(args.event_id, args.allowlist)
    except recordings.RecordingError as exc:
        emit({"ok": False, "error": str(exc)}, args.json, [f"Nothing acquired: {exc}"])
        return settings.EXIT_FAILED
    ingest_command = shlex.split(args.ingest_command) if args.ingest_command else None
    try:
        token = restream.refresh_access_token()
    except (RuntimeError, OSError) as exc:
        emit({"ok": False, "error": str(exc)}, args.json,
             [f"Restream login failed, nothing acquired: {exc}"])
        return settings.EXIT_BLOCKED
    try:
        report = recordings.poll(out_dir=args.out, event_ids=event_ids, token=token,
                                 ingest_command=ingest_command, dry_run=args.dry_run)
    except (RuntimeError, OSError, ValueError) as exc:
        emit({"ok": False, "error": str(exc)}, args.json,
             [f"Acquisition failed, nothing else changed: {exc}"])
        return settings.EXIT_BLOCKED

    report["ok"] = not report["failed"]
    lines = [f"Events checked: {len(event_ids)}; acquired: {len(report['acquired'])}; "
             f"already saved: {len(report['present'])}; no recording: {len(report['no_recording'])}; "
             f"expired: {len(report['expired'])}; not in history: {len(report['missing'])}; "
             f"failed: {len(report['failed'])}"]
    for entry in report["acquired"]:
        if args.dry_run:
            lines.append(f"would acquire {entry['event_id']} -> {entry['would_save']}")
        else:
            lines.append(f"{entry['event_id']}  {entry['bytes']} bytes  sha256 {entry['sha256']}  "
                         f"{entry['path']}")
    for failure in report["failed"]:
        lines.append(f"{failure['event_id']}  failed: {failure['error']}")
    lines.append(f"Masters: {report['out_dir']}")
    emit(report, args.json, lines)
    return settings.EXIT_OK if report["ok"] else settings.EXIT_FAILED


def main() -> int:
    if sys.argv[1:2] == ["recordings"]:
        return cmd_recordings(sys.argv[2:])
    if sys.argv[1:2] == ["status"]:
        return cmd_status(sys.argv[2:])
    if sys.argv[1:2] == ["shift"]:
        return cmd_shift(sys.argv[2:])
    args = parse_args()
    if args.auth:
        return authorize(args)
    if not args.json:
        return run(args)[0]
    # Keep stdout to exactly one JSON document; all progress text moves to stderr.
    with contextlib.redirect_stdout(sys.stderr):
        code, report = run(args)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return code
