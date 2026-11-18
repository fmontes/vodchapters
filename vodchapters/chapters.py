"""Chapter rules: validating, generating with Claude, shifting, and formatting for a description."""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any, Iterable

from . import settings
from .settings import CHAPTER_HEADING, MIN_CHAPTER_SECONDS, Video
from .transcripts import transcript_duration


def validate_chapters(chapters: Any, duration: float) -> list[dict[str, Any]]:
    if not isinstance(chapters, list) or len(chapters) < 3:
        raise ValueError("at least 3 chapters are required")
    clean = []
    for chapter in chapters:
        start = chapter.get("start_seconds") if isinstance(chapter, dict) else None
        title = str(chapter.get("title", "")).strip() if isinstance(chapter, dict) else ""
        if isinstance(start, bool) or not isinstance(start, (int, float)) or not title:
            raise ValueError("each chapter needs a numeric start_seconds and non-empty title")
        clean.append({"start_seconds": int(start), "title": title})
    if clean[0]["start_seconds"] != 0:
        raise ValueError("the first chapter must start at 00:00")
    starts = [c["start_seconds"] for c in clean]
    if starts != sorted(set(starts)):
        raise ValueError("chapter timestamps must be strictly ascending")
    boundaries = starts[1:] + [duration]
    if any(end - start < MIN_CHAPTER_SECONDS for start, end in zip(starts, boundaries)):
        raise ValueError(f"every chapter must be at least {MIN_CHAPTER_SECONDS} seconds")
    if any(start > duration for start in starts):
        raise ValueError("chapter timestamp falls outside the transcript")
    return clean


def generate_chapters(video: Video, transcript_path: Path, output_path: Path) -> list[dict[str, Any]]:
    try:
        prompt = (settings.PROMPT_PATH.read_text()
                  .replace("{{TRANSCRIPT_PATH}}", str(transcript_path))
                  .replace("{{EPISODE_TITLE}}", video.title))
        schema_payload = json.loads(settings.SCHEMA_PATH.read_text())
        schema_payload.pop("$schema", None)
        schema = json.dumps(schema_payload, separators=(",", ":"))
    except OSError as exc:
        raise RuntimeError(f"Could not read chapter prompt or schema: {exc}") from exc
    cmd = [
        "claude", "--print", "--safe-mode", "--no-session-persistence",
        "--tools", "Read", "--model", os.environ.get("CLAUDE_MODEL", "sonnet"),
        "--effort", os.environ.get("CLAUDE_EFFORT", "low"),
        "--output-format", "json", "--json-schema", schema,
    ]
    try:
        proc = subprocess.run(
            cmd, input=prompt, text=True, capture_output=True, cwd=settings.ROOT,
            timeout=int(os.environ.get("CLAUDE_TIMEOUT_SECONDS", "600")),
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("Claude chapter generation timed out") from exc
    if proc.returncode:
        raise RuntimeError(f"Claude chapter generation failed: {(proc.stderr or proc.stdout).strip()}")
    response = json.loads(proc.stdout)
    payload = response.get("structured_output")
    if not isinstance(payload, dict):
        result = response.get("result")
        payload = json.loads(result) if isinstance(result, str) else None
    if not isinstance(payload, dict):
        raise RuntimeError("Claude did not return structured chapter output")
    segments = json.loads(transcript_path.read_text())
    chapters = validate_chapters(payload.get("chapters"), transcript_duration(segments))
    write_chapters(output_path, chapters)
    return chapters


def read_chapters(path: Path) -> tuple[list[dict[str, Any]], int]:
    """Return a saved episode's chapters and the offset they carry (see write_chapters)."""
    payload = json.loads(path.read_text())
    if not isinstance(payload, dict) or not isinstance(payload.get("chapters"), list):
        raise ValueError(f"{path.name} is not a chapters file")
    return payload["chapters"], int(payload.get("shift_seconds", 0))


def write_chapters(path: Path, chapters: list[dict[str, Any]], shift_seconds: int = 0) -> None:
    """Save chapters with `shift_seconds`, the offset already applied to them relative to the
    transcript's clock. It is zero unless the published video was trimmed and `shift` was run."""
    payload = {"shift_seconds": shift_seconds, "chapters": chapters}
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def shift_chapters(chapters: list[dict[str, Any]], seconds: int, duration: float) -> list[dict[str, Any]]:
    """Move every chapter by `seconds` for a video trimmed (negative) or padded (positive).

    `duration` is the length of the published video. Chapters that end up before 00:00 were
    cut out with the trim; the last of them is the one playing at 00:00, so it stays and the
    earlier ones are dropped.
    """
    moved = [{"start_seconds": int(c["start_seconds"]) + seconds, "title": c["title"]} for c in chapters]
    before_start = [c for c in moved if c["start_seconds"] <= 0]
    kept = before_start[-1:] + [c for c in moved if c["start_seconds"] > 0]
    kept[0]["start_seconds"] = 0
    return validate_chapters(kept, duration)


def format_time(seconds: int) -> str:
    hours, rem = divmod(seconds, 3600)
    minutes, secs = divmod(rem, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes:02d}:{secs:02d}"


def chapter_block(chapters: Iterable[dict[str, Any]]) -> str:
    lines = [f"{format_time(c['start_seconds'])} {c['title']}" for c in chapters]
    return f"{CHAPTER_HEADING}\n\n" + "\n".join(lines)


def replace_chapter_block(description: str, new_block: str) -> str:
    # The chapter section is always appended, so an existing one runs to the end.
    existing = rf"\n+{CHAPTER_HEADING}\s*\n(?:\d{{1,2}}:)?\d{{2}}:\d{{2}}\s+.+(?:\n|\Z).*\Z"
    cleaned = re.sub(existing, "", description, flags=re.DOTALL).rstrip()
    return f"{cleaned}\n\n{new_block}" if cleaned else new_block
