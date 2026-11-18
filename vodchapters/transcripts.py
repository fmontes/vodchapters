"""Where transcripts come from: Restream, or a local Whisper engine run on downloaded audio."""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from . import settings
from .settings import TranscriptPending, Video


def normalize_transcript(payload: Any, scale: float = 1.0) -> list[dict[str, Any]]:
    """Reduce a transcript export to start/end/text segments, multiplying times by `scale`."""
    if isinstance(payload, dict):
        for key in ("segments", "transcript", "result", "items"):
            if isinstance(payload.get(key), list):
                payload = payload[key]
                break
    if not isinstance(payload, list):
        raise ValueError("transcript did not contain a segment list")
    result = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        start = item.get("start", item.get("startTime", item.get("start_time")))
        end = item.get("end", item.get("endTime", item.get("end_time")))
        text = item.get("text", item.get("content", ""))
        if isinstance(start, dict): start = start.get("seconds")
        if isinstance(end, dict): end = end.get("seconds")
        try:
            result.append({"start": round(float(start) * scale, 3), "end": round(float(end) * scale, 3),
                           "text": str(text).strip()})
        except (TypeError, ValueError):
            continue
    if not result:
        raise ValueError("transcript contained no timestamped segments")
    return result


def normalize_restream_transcript(content: str) -> list[dict[str, Any]]:
    pattern = re.compile(
        r"^(\d{1,2}):(\d{2}):(\d{2})\s+\[([^\]]+)\]\s*\n(.*?)(?=^\d{1,2}:\d{2}:\d{2}\s+\[|\Z)",
        re.MULTILINE | re.DOTALL,
    )
    parsed: list[tuple[float, str]] = []
    for hours, minutes, seconds, speaker, text in pattern.findall(content):
        start = int(hours) * 3600 + int(minutes) * 60 + int(seconds)
        clean_text = " ".join(text.split())
        if clean_text:
            parsed.append((float(start), f"[{speaker}] {clean_text}"))
    if not parsed:
        raise ValueError("Restream transcript did not contain timestamped speaker segments")
    result: list[dict[str, Any]] = []
    for index, (start, text) in enumerate(parsed):
        if index + 1 < len(parsed):
            end = max(start + 0.1, parsed[index + 1][0])
        else:
            # Restream provides segment starts but no end for the final utterance.
            end = start + max(10.0, len(text.split()) / 2.5)
        result.append({"start": start, "end": end, "text": text})
    return result


def normalized_title(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", value.casefold()).strip()


_RESTREAM_ACCESS_TOKEN: str | None = None


def restream_transcript(video: Video, output: Path, wait_for_pending: bool = True) -> str | None:
    """Fetch a Restream transcript when an event maps unambiguously to the video.

    Returns None on success, otherwise the reason no transcript was written. A transcription
    that Restream is still producing raises TranscriptPending unless `wait_for_pending` is off.
    """
    global _RESTREAM_ACCESS_TOKEN
    required = ("RESTREAM_CLIENT_ID", "RESTREAM_CLIENT_SECRET", "RESTREAM_REFRESH_TOKEN")
    if not all(os.environ.get(key) for key in required) and not (settings.DATA_DIR / "restream_token.json").exists():
        return "Restream is not configured"

    from .restream import api_json, refresh_access_token, request

    if _RESTREAM_ACCESS_TOKEN is None:
        _RESTREAM_ACCESS_TOKEN = refresh_access_token()
    token = _RESTREAM_ACCESS_TOKEN
    matched: dict[str, Any] | None = None
    title_match: dict[str, Any] | None = None
    for page in range(1, 6):
        history = api_json(f"/v2/user/events/history?page={page}&limit=25", token)
        items = [item for item in history.get("items", []) if item.get("status") == "finished"]
        for event in items:
            urls = [str(item.get("externalUrl") or "") for item in event.get("destinations", [])]
            if any(video.video_id in url for url in urls):
                matched = event
                break
            if normalized_title(str(event.get("title") or "")) == normalized_title(video.title):
                title_match = event
        if matched:
            break
        pagination = history.get("pagination") or {}
        if page >= int(pagination.get("pages_total") or page):
            break
    matched = matched or title_match
    if not matched:
        return "no finished Restream event matches this video"

    event_id = str(matched["id"])
    payload = api_json(f"/v2/user/events/{event_id}/recordings/transcriptions", token)
    completed = [item for item in payload.get("transcriptions", [])
                 if item.get("status") == "Completed" and item.get("downloadUrl")]
    if not completed:
        pending = [str(item.get("status")) for item in payload.get("transcriptions", [])]
        if "InProgress" in pending and wait_for_pending:
            raise TranscriptPending(f"Restream is still transcribing event {event_id}")
        if pending:
            return f"Restream event {event_id} transcription is {', '.join(pending)}"
        # No transcription and no recording means there is nothing Restream could transcribe.
        recordings = api_json(f"/v2/user/events/{event_id}/recordings", token)
        if not any(recordings.get(key) for key in ("primaryVideos", "secondaryVideos", "audio")):
            return f"Restream event {event_id} kept no recording, so it will never have a transcript"
        return f"Restream event {event_id} has a recording but no transcription yet"
    transcription = completed[0]
    raw = request(str(transcription["downloadUrl"])).decode("utf-8-sig")
    raw_path = settings.RESTREAM_TRANSCRIPTS_DIR / f"{video.video_id}-{event_id}.txt"
    raw_path.write_text(raw)
    segments = normalize_restream_transcript(raw)
    output.write_text(json.dumps(segments, ensure_ascii=False, indent=2) + "\n")
    print(f"  Transcript source: Restream event {event_id}")
    return None


DEFAULT_MLX_MODEL = "mlx-community/whisper-large-v3-turbo"


def transcribe_macwhisper(audio: Path, model: str | None, language: str) -> list[dict[str, Any]]:
    with tempfile.TemporaryDirectory() as folder:
        raw = Path(folder) / "transcript.json"
        cmd = ["mw", "transcribe", str(audio), "--format", "json",
               "--language", language, "--output", str(raw), "--overwrite"]
        if model:
            cmd[2:2] = ["--model", model]
        try:
            proc = subprocess.run(cmd, text=True, capture_output=True)
        except FileNotFoundError as exc:
            raise RuntimeError("MacWhisper's `mw` is not installed; set TRANSCRIBER=mlx") from exc
        if proc.returncode:
            raise RuntimeError(f"MacWhisper failed: {(proc.stderr or proc.stdout).strip()}")
        # MacWhisper's JSON export times are milliseconds; everything downstream is seconds.
        return normalize_transcript(json.loads(raw.read_text()), scale=0.001)


def transcribe_mlx(audio: Path, model: str | None, language: str) -> list[dict[str, Any]]:
    """Whisper on the Apple GPU. Needs `pip install -e '.[mlx]'` and ffmpeg on PATH."""
    try:
        import mlx_whisper
    except ImportError as exc:
        raise RuntimeError("mlx-whisper is not installed; run: pip install -e '.[mlx]'") from exc
    result = mlx_whisper.transcribe(
        str(audio), path_or_hf_repo=model or DEFAULT_MLX_MODEL,
        language=None if language == "auto" else language)
    return normalize_transcript(result["segments"])


TRANSCRIBERS = {"mw": transcribe_macwhisper, "mlx": transcribe_mlx}


def transcribe(audio: Path, output: Path, model: str | None, language: str) -> None:
    engine = os.environ.get("TRANSCRIBER", "mw").strip().lower()
    if engine not in TRANSCRIBERS:
        raise RuntimeError(f"TRANSCRIBER must be one of {sorted(TRANSCRIBERS)}, not {engine!r}")
    # MW_MODEL is the older, MacWhisper-only name; its IDs mean nothing to other engines.
    model = (model or os.environ.get("TRANSCRIBER_MODEL")
             or (os.environ.get("MW_MODEL") if engine == "mw" else None) or None)
    print(f"  Transcribing with {engine}")
    segments = TRANSCRIBERS[engine](audio, model, language)
    output.write_text(json.dumps(segments, ensure_ascii=False, indent=2) + "\n")


def transcript_duration(segments: list[dict[str, Any]]) -> float:
    return max(float(segment["end"]) for segment in segments)
