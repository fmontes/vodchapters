"""Scheduled acquisition of Restream episode masters.

Restream deletes a finished event's recordings about 15 days after the stream. The only
unattended way to keep an episode master is to poll the event history and download each new
recording before it expires; this module does that and `vodchapters recordings` exposes it.

Acquisition is restricted on purpose: an event is only downloaded when it is named explicitly
(`--event-id`) or listed in the allowlist (`--allowlist`, or `RESTREAM_RECORDINGS_EVENTS`).
Without that list the command refuses to touch anything, so a scheduler can never silently
pull an unrelated stream from the same Restream account.

Nothing here prints an access token or a presigned download URL, and neither is written to the
ledger: only the local file, its size, and its SHA-256 are recorded.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tempfile
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

from . import restream

HISTORY_PATH = "/v2/user/events/history?page=1&limit=25"
LEDGER_NAME = "recordings.json"
# Restream's published retention; older recordings are already gone, so never wait past it.
RETENTION_DAYS = 15

EVENT_ID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")


class RecordingError(RuntimeError):
    """Restream would not hand over an expected recording."""


class NoAllowlist(RecordingError):
    """Nothing was named as in scope, so nothing may be acquired."""


@dataclass(frozen=True)
class Acquired:
    event_id: str
    title: str
    started_at: int
    file_name: str
    path: str
    bytes: int
    sha256: str
    expires_at: str
    acquired_at: str


def _get_json(path: str, token: str) -> dict:
    return restream.api_json(path, token)


def _post_json(path: str, token: str, body: dict) -> dict:
    raw = restream.request(
        f"{restream.API_ROOT}{path}",
        token=token,
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
    )
    return json.loads(raw)


def finished_events(token: str) -> list[dict]:
    """GET the recent event history and keep the finished events."""
    history = _get_json(HISTORY_PATH, token)
    return [event for event in history.get("items", []) if event.get("status") == "finished"]


def audio_recording(event_id: str, token: str) -> dict | None:
    """GET an event's recordings and return its audio recording, if Restream still has one."""
    payload = _get_json(f"/v2/user/events/{event_id}/recordings", token)
    audio = payload.get("audio") or []
    return audio[0] if audio else None


def download_url(event_id: str, file_name: str, token: str) -> str:
    """POST for the official presigned GET URL of one recording file."""
    payload = _post_json(
        f"/v2/user/events/{event_id}/recordings/download-url", token, {"fileName": file_name})
    url = payload.get("downloadUrl")
    if not url:
        raise RecordingError("Restream did not return a download URL for the recording")
    return url


def expires_at(recording: dict) -> datetime | None:
    value = str(recording.get("expiresAt") or "").strip()
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def safe_file_name(file_name: object) -> str:
    """The API's file name becomes a local name; a path or empty value must not escape `--out`."""
    name = Path(str(file_name or "")).name
    if not name or name in {".", ".."} or "/" in name or "\\" in name:
        raise RecordingError("Restream returned an unusable recording file name")
    return name


def local_path(out_dir: Path, started_at: int, file_name: str) -> Path:
    return Path(out_dir) / f"{started_at}-{file_name}"


def acquire(event: dict, recording: dict, token: str, out_dir: Path) -> Acquired:
    """Download one recording to `out_dir`, write it atomically, and hash what landed."""
    file_name = safe_file_name(recording.get("fileName"))
    url = download_url(event["id"], file_name, token)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    destination = local_path(out_dir, int(event.get("startedAt") or 0), file_name)
    digest = hashlib.sha256()
    fd, temporary = tempfile.mkstemp(prefix=".recording-", dir=out_dir)
    try:
        with os.fdopen(fd, "wb") as handle, restream.open_stream(url) as response:
            while chunk := response.read(1 << 20):
                digest.update(chunk)
                handle.write(chunk)
        os.replace(temporary, destination)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
    return Acquired(
        event_id=event["id"],
        title=str(event.get("title") or ""),
        started_at=int(event.get("startedAt") or 0),
        file_name=file_name,
        path=str(destination),
        bytes=destination.stat().st_size,
        sha256=digest.hexdigest(),
        expires_at=str(recording.get("expiresAt") or ""),
        acquired_at=datetime.now(timezone.utc).isoformat(),
    )


def resolve_allowlist(event_ids: list[str] | None = None, allowlist: Path | None = None,
                      environ: dict[str, str] | None = None) -> list[str]:
    """Collect the Ocorres event IDs this run may touch, from flags, a file, or the environment."""
    environ = os.environ if environ is None else environ
    candidates: list[str] = list(event_ids or [])
    if allowlist is not None:
        try:
            text = Path(allowlist).read_text()
        except OSError as exc:
            raise RecordingError(f"cannot read the event allowlist: {exc}") from exc
        for line in text.splitlines():
            candidates.append(line.split("#", 1)[0].strip())
    candidates.extend(part.strip() for part in environ.get("RESTREAM_RECORDINGS_EVENTS", "").split(","))
    allowed: list[str] = []
    for candidate in candidates:
        if not candidate:
            continue
        if not EVENT_ID.fullmatch(candidate):
            raise RecordingError(f"not a Restream event ID: {candidate[:40]!r}")
        if candidate not in allowed:
            allowed.append(candidate)
    if not allowed:
        raise NoAllowlist(
            "No events named for acquisition. Pass --event-id, --allowlist FILE, or"
            " RESTREAM_RECORDINGS_EVENTS so only the podcast's own events are downloaded.")
    return allowed


def read_ledger(out_dir: Path) -> dict[str, dict]:
    path = Path(out_dir) / LEDGER_NAME
    try:
        payload = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def write_ledger(out_dir: Path, ledger: dict[str, dict]) -> None:
    path = Path(out_dir) / LEDGER_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(ledger, indent=2, sort_keys=True) + "\n")
    os.replace(temporary, path)


def ingest(command: list[str], path: Path) -> str:
    """Hand a downloaded master to the ingest step; returns '' on success or the failure text."""
    try:
        result = subprocess.run([*command, str(path)], capture_output=True, text=True, timeout=1800)
    except (OSError, subprocess.SubprocessError) as exc:
        return f"ingest could not run: {exc}"
    if result.returncode != 0:
        return f"ingest exited {result.returncode}: {(result.stderr or result.stdout).strip()[:300]}"
    return ""


def poll(*, out_dir: Path, event_ids: list[str], token: str, now: datetime | None = None,
         ingest_command: list[str] | None = None, dry_run: bool = False) -> dict:
    """Acquire every named event that still has a recording, skipping ones already saved."""
    now = now or datetime.now(timezone.utc)
    ledger = read_ledger(out_dir)
    report: dict = {"out_dir": str(out_dir), "dry_run": dry_run,
                    "acquired": [], "present": [], "missing": [], "no_recording": [],
                    "expired": [], "failed": []}
    events = {event["id"]: event for event in finished_events(token)}

    for event_id in event_ids:
        event = events.get(event_id)
        if event is None:
            report["missing"].append(event_id)
            continue
        try:
            recording = audio_recording(event_id, token)
        except RecordingError as exc:
            report["failed"].append({"event_id": event_id, "error": str(exc)})
            continue
        if recording is None:
            report["no_recording"].append(event_id)
            continue
        expiry = expires_at(recording)
        if expiry is not None and expiry <= now:
            report["expired"].append(event_id)
            continue

        name = safe_file_name(recording.get("fileName"))
        known = ledger.get(event_id) or {}
        saved = Path(str(known.get("path") or local_path(out_dir, int(event.get("startedAt") or 0), name)))
        if known.get("sha256") and saved.is_file() and saved.stat().st_size == known.get("bytes"):
            report["present"].append(event_id)
            continue
        if dry_run:
            report["acquired"].append({"event_id": event_id, "title": event.get("title"),
                                       "would_save": str(saved)})
            continue
        try:
            result = acquire(event, recording, token, out_dir)
        except (RecordingError, OSError) as exc:
            report["failed"].append({"event_id": event_id, "error": str(exc)})
            continue
        entry = asdict(result)
        report["acquired"].append(entry)
        ledger[event_id] = entry
        write_ledger(out_dir, ledger)  # Durable before ingest: a retry never downloads twice.
        if ingest_command:
            problem = ingest(list(ingest_command), Path(result.path))
            ledger[event_id]["ingested"] = not problem
            if problem:
                ledger[event_id]["ingest_error"] = problem
                report["failed"].append({"event_id": event_id, "error": problem})
            write_ledger(out_dir, ledger)
    return report
