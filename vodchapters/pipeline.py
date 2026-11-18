"""The pipeline: pick episodes, get each a transcript and chapters, and publish them."""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import settings
from .chapters import (chapter_block, generate_chapters, read_chapters, replace_chapter_block,
                       validate_chapters)
from .settings import COMMAND, EpisodeProblem, ReauthRequired, StopRun, TranscriptPending, Video
from .state import State
from .transcripts import restream_transcript, transcribe, transcript_duration
from .youtube import YouTubeClient, download_audio, existing_audio, fetch_videos, remove_audio


@dataclass(frozen=True)
class Options:
    video_id: str | None = None       # Process only this episode.
    channel: str | None = None        # Otherwise list this channel, newest first.
    batch_size: int = 5
    retry_failed: bool = False
    force: bool = False               # Also reprocess a completed episode (needs video_id).
    model: str | None = None
    language: str = "auto"
    download_delay: tuple[float, float] = (15, 45)
    skip_trim_check: bool = False
    audio_fallback: bool = False      # Do not wait for an in-progress Restream transcription.


@dataclass
class EpisodeResult:
    video_id: str
    title: str
    status: str = "pending"           # completed, ready, waiting, failed, or blocked.
    stage: str = "transcript"         # transcript, chapters, or publish: how far it got.
    transcript_source: str = "cached"
    transcript_note: str | None = None
    chapters_source: str = "cached"
    audio_downloaded: bool = False
    description_updated: bool = False
    error: str | None = None
    next_action: str | None = None


@dataclass
class RunResult:
    episodes: list[EpisodeResult] = field(default_factory=list)
    stopped: str | None = None        # Why the run ended before finishing its batch.
    needs_reauth: bool = False
    startup_failed: bool = False


def select_videos(options: Options, state: State) -> list[Video]:
    if options.video_id:
        # Keep the stored title and date: the ID alone would overwrite them in the state
        # table and reach the chapter prompt as the episode title.
        known = state.stored(options.video_id)
        videos = [Video(options.video_id,
                        str(known["title"]) if known and known["title"] else options.video_id,
                        int(known["published_at"] or 0) if known else 0,
                        f"https://youtu.be/{options.video_id}")]
    else:
        videos = fetch_videos(options.channel)
    for video in videos:
        state.upsert_video(video)
    state.commit_discovery()
    # Ordinary failures are opt-in so one persistently bad episode cannot starve older,
    # untouched episodes.
    allowed = {"pending", "blocked"}
    if options.retry_failed or options.force:
        allowed.add("failed")
    if options.force:
        allowed.add("completed")
    return [v for v in videos if state.status(v.video_id) in allowed][:options.batch_size]


def ensure_transcript(video: Video, options: Options, result: EpisodeResult,
                      sleep_before_download: bool) -> None:
    """Write the episode's transcript if it is missing."""
    transcript_path = settings.TRANSCRIPTS_DIR / f"{video.video_id}.json"
    if transcript_path.exists():
        return
    try:
        reason = restream_transcript(video, transcript_path,
                                     wait_for_pending=not options.audio_fallback)
    except TranscriptPending:
        raise
    except Exception as exc:
        reason = f"Restream unavailable ({exc})"
    result.transcript_source = "restream"
    if not reason:
        return
    print(f"  {reason}; using YouTube audio fallback")
    result.transcript_source, result.transcript_note = "youtube_audio", reason
    audio = existing_audio(video.video_id)
    if audio is None:
        audio = download_audio(video, options.download_delay, sleep_before_download)
        result.audio_downloaded = True
    else:
        print("  Reusing retained audio from an earlier attempt")
    transcribe(audio, transcript_path, options.model, options.language)
    remove_audio(video.video_id)


def check_fits_published_video(video: Video, chapters: list[dict[str, Any]], chapters_path: Path,
                               expected_seconds: float, video_seconds: int,
                               skip_trim_check: bool) -> None:
    """Fail when the chapters were timed against a recording longer than the published video."""
    gap = round(expected_seconds - video_seconds)
    if gap > settings.MAX_TRIM_GAP_SECONDS and not skip_trim_check:
        raise EpisodeProblem(
            f"published video is {gap}s shorter than its transcript; the start was "
            f"probably trimmed, so every chapter would be about {gap}s late",
            f"Measure the real cut (the {gap}s gap overstates it: transcripts usually run "
            f"10-20s past the video), then: {COMMAND} shift {video.video_id} --seconds -CUT "
            f"and publish with: {COMMAND} --video {video.video_id}. "
            f"If the cut was at the end, add --skip-trim-check to the publish command instead.")
    try:
        validate_chapters(chapters, video_seconds)
    except ValueError as exc:
        raise EpisodeProblem(
            f"chapters do not fit the {video_seconds}s published video: {exc}",
            f"Fix or delete {chapters_path}, then: {COMMAND} --retry-failed --video {video.video_id}") from exc


def process_episode(video: Video, options: Options, youtube: YouTubeClient | None,
                    metadata: dict[str, dict[str, Any]], result: EpisodeResult,
                    sleep_before_download: bool) -> None:
    """Take one episode as far as this run allows, recording the outcome on `result`.

    Without a YouTube client (a dry run) it stops once chapters exist.
    """
    if youtube is not None and video.video_id not in metadata:
        raise EpisodeProblem(
            "YouTube returned no video with this ID for the authorized account",
            "Check the video ID; nothing was downloaded or changed.")
    transcript_path = settings.TRANSCRIPTS_DIR / f"{video.video_id}.json"
    chapters_path = settings.CHAPTERS_DIR / f"{video.video_id}.json"
    ensure_transcript(video, options, result, sleep_before_download)
    transcript_seconds = transcript_duration(json.loads(transcript_path.read_text()))

    result.stage = "chapters"
    if chapters_path.exists():
        chapters, shift = read_chapters(chapters_path)
        chapters = validate_chapters(chapters, transcript_seconds + shift)
    else:
        chapters, shift = generate_chapters(video, transcript_path, chapters_path), 0
        result.chapters_source = "generated"
    if youtube is None:
        result.status = "ready"
        result.next_action = f"Review {chapters_path}, then publish with: {COMMAND} --video {video.video_id}"
        return

    result.stage = "publish"
    snippet, video_seconds = metadata[video.video_id]["snippet"], metadata[video.video_id]["duration"]
    if video_seconds:
        check_fits_published_video(video, chapters, chapters_path, transcript_seconds + shift,
                                   video_seconds, options.skip_trim_check)
    desired = replace_chapter_block(snippet.get("description", ""), chapter_block(chapters))
    if desired != snippet.get("description", ""):
        youtube.update_description(video.video_id, snippet, desired)
        result.description_updated = True
    result.status = "completed"


def run(options: Options, state: State, youtube: YouTubeClient | None) -> RunResult:
    """Process one batch. `youtube=None` is a dry run: nothing is published."""
    outcome = RunResult()
    selected: list[Video] = []
    try:
        selected = select_videos(options, state)
        # One batched read, only for episodes this run may update.
        metadata = youtube.metadata([v.video_id for v in selected]) if youtube is not None else {}
        downloaded_this_run = False
        for video in selected:
            result = EpisodeResult(video.video_id, video.title)
            outcome.episodes.append(result)
            print(f"\n[{len(outcome.episodes)}/{len(selected)}] {video.title} ({video.video_id})")
            try:
                process_episode(video, options, youtube, metadata, result, downloaded_this_run)
                if result.status == "completed":
                    state.save(video.video_id, "completed", result.stage)
                elif state.status(video.video_id) != "completed":
                    # Ready after a dry run: clear any earlier failure, but never reopen
                    # an episode that is already published.
                    state.save(video.video_id, "pending", result.stage)
            except TranscriptPending as exc:
                # Not a failure: the episode keeps its status and the next run picks it up.
                print(f"  {exc}; skipping until it completes")
                result.status, result.transcript_note = "waiting", str(exc)
                result.next_action = ("Run again in a few minutes. To stop waiting for Restream and "
                                      "transcribe the YouTube audio instead, add --audio-fallback.")
            except StopRun as exc:
                state.save(video.video_id, "blocked", result.stage, str(exc))
                outcome.stopped = str(exc)
                outcome.needs_reauth = isinstance(exc, ReauthRequired)
                result.status, result.error = "blocked", str(exc)
                result.next_action = "The episode resumes from its last stage on the next run."
                break
            except Exception as exc:
                state.save(video.video_id, "failed", result.stage, str(exc))
                result.status, result.error = "failed", str(exc)
                result.next_action = getattr(
                    exc, "next_action", f"Fix the cause, then: {COMMAND} --retry-failed --video {video.video_id}")
                print(f"  Failed: {exc}", file=sys.stderr)
            finally:
                downloaded_this_run = downloaded_this_run or result.audio_downloaded
    except StopRun as exc:
        outcome.stopped = str(exc)
        outcome.needs_reauth = isinstance(exc, ReauthRequired)
        # Quota can fail during the single batched metadata read, before the loop.
        if selected and not outcome.episodes:
            state.save(selected[0].video_id, "blocked", "transcript", outcome.stopped)
    except Exception as exc:
        outcome.stopped = f"Startup failure: {exc}"
        outcome.startup_failed = True
        print(outcome.stopped, file=sys.stderr)
    return outcome
