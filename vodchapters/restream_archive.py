"""Verify and restore Restream recordings and isolated cameras in a local archive."""

from __future__ import annotations

import datetime
import fcntl
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import unicodedata
import urllib.error
import urllib.request
import uuid
from functools import partial
from pathlib import Path

from . import restream

ROLES = {"audio": "audio", "primary": "primaryVideos", "secondary": "secondaryVideos"}
CAMERAS_PENDING = 3


def destination(dest=None) -> Path:
    return Path(dest or os.environ.get("VODCHAPTERS_RESTREAM_DEST") or
                "~/Developer/business/ocorres/clips/masters").expanduser().resolve()


HANDLE_SUFFIX = re.compile(r"\s*-\s*@\S+\s*$")


def participant_name(name: str) -> str:
    return HANDLE_SUFFIX.sub("", name).strip()


def slugify(s: str) -> str:
    clean = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()
    return re.sub("[^a-z0-9]+", "-", clean).strip("-")


def save(path: Path, data) -> None:
    text = json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as f:
        f.write(text)
    Path(f.name).replace(path)


def load_manifest(path: Path) -> dict:
    if path.exists():
        return json.loads(path.read_text())
    return {"location": str(path.parent), "note": "Restream recording archive", "masters": []}


def save_manifest(path: Path, data: dict) -> None:
    if not path.exists() or load_manifest(path) != data:
        save(path, data)


def recording_api(event: str, name: str | None = None):
    """Use the same OAuth refresh and rotation as transcript downloads."""
    path = f"/v2/user/events/{event}/recordings"
    try:
        token = restream.refresh_access_token()
        if name:
            payload = restream.request(
                restream.API_ROOT + path + "/download-url", token=token,
                data=json.dumps({"fileName": name}).encode(),
                headers={"Content-Type": "application/json"})
            return json.loads(payload)["downloadUrl"]
        for page in range(1, 11):
            events = restream.api_json(f"/v2/user/events/history?page={page}&limit=25", token)["items"]
            for item in events:
                if item["id"] == event:
                    return item, restream.api_json(path, token)
            if not events:
                break
    except Exception:
        sys.exit("Restream request failed. Check vodchapters OAuth and recording retention.")
    sys.exit("Restream event unavailable")


def probe(path: Path, audio: bool = False) -> dict:
    try:
        data = json.loads(subprocess.check_output([
            "ffprobe", "-v", "error", "-of", "json", "-show_entries",
            "format=duration,format_name:stream=codec_type,codec_name,width,height,avg_frame_rate,sample_rate,channels",
            path], stderr=subprocess.DEVNULL))
        kinds = {s["codec_type"] for s in data["streams"]}
        duration = float(data["format"]["duration"])
    except (OSError, subprocess.CalledProcessError, KeyError, TypeError, ValueError):
        sys.exit(f"Cannot probe {path.name}. Check ffprobe and the recording.")
    if ("audio" not in kinds or ("video" in kinds) == audio
            or not math.isfinite(duration) or duration <= 0):
        sys.exit(f"Wrong streams or duration in {path.name}")
    return data


def file_digest(path: Path):
    # hashlib.file_digest is unavailable on Python 3.9 and 3.10.
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
    return digest


def download(url, path: Path, audio=False, expected=None, expected_size=None) -> dict:
    """Resume only the same object. Link the finished file without overwriting a master."""
    if not isinstance(url, str) or not url.startswith("https://"):
        sys.exit(f"Refusing non-HTTPS download for {path.name}")
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_name(path.name + ".part")
    state = part.with_suffix(".part.json")
    old = json.loads(state.read_text()) if state.exists() else {}
    size = part.stat().st_size if part.exists() else 0
    headers = {"Accept-Encoding": "identity"}
    if 0 < size < old.get("total", 0) and old.get("etag"):
        headers.update({"Range": f"bytes={size}-", "If-Range": old["etag"]})
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=180) as r:
            etag = r.headers.get("ETag")
            exact_size = True
            if r.status == 206:
                match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", r.headers.get("Content-Range", ""))
                if (not match or "Range" not in headers or etag != old["etag"]
                        or int(match[1]) != size or int(match[2]) + 1 != int(match[3])
                        or int(match[3]) != old["total"]):
                    sys.exit(f"Inconsistent Restream byte range for {path.name}")
                total = int(match[3])
                digest, mode = file_digest(part), "ab"
            elif r.status == 200:
                content_length = r.headers.get("Content-Length")
                if content_length:
                    total = int(content_length)
                elif expected_size:
                    # The split-camera download endpoint omits Content-Length and its
                    # metadata fileSize is an over-estimate (live: 1,156,064,359 vs
                    # 1,156,062,936 bytes served), so treat it as an upper bound, not an
                    # exact total. Do not tighten this back to an equality check.
                    total = expected_size
                    exact_size = False
                else:
                    total = 0
                digest, mode = hashlib.sha256(), "wb"
            else:
                sys.exit(f"Unexpected Restream status {r.status} for {path.name}")
            if total <= 0:
                sys.exit(f"Missing Restream download length for {path.name}")
            with part.open(mode) as f:
                if etag and exact_size:
                    save(state, dict(etag=etag, total=total))
                else:
                    # No ETag or no exact total means no resume support: never persist an offset.
                    state.unlink(missing_ok=True)
                while chunk := r.read(1024 * 1024):
                    f.write(chunk)
                    digest.update(chunk)
                f.flush()
                os.fsync(f.fileno())
    except Exception:
        raise SystemExit(f"Interrupted download of {path.name}. Re-run acquire to resume.") from None
    sha = digest.hexdigest()
    actual = part.stat().st_size
    size_mismatch = ((exact_size and actual != total)
                     or actual <= 0 or (expected_size is not None and actual > expected_size))
    if (size_mismatch or (expected is not None and expected != sha)
            or sha != file_digest(part).hexdigest()):
        sys.exit(f"Incomplete download or SHA-256 mismatch for {path.name}")
    info = dict(bytes=actual, sha256=sha, probe=probe(part, audio))
    try:
        os.link(part, path)
    except OSError as exc:
        message = (f"Refusing to overwrite existing master {path.name}"
                   if isinstance(exc, FileExistsError) else f"Cannot link downloaded master {path.name}")
        for temporary in (part, state):
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                message += f". Cannot remove {temporary.name}"
        sys.exit(message)
    part.unlink()
    state.unlink(missing_ok=True)
    if os.environ.get("VODCHAPTERS_RESTREAM_REPORT_DOWNLOADS") == "1":
        print("Downloaded", json.dumps(str(path.resolve())), flush=True)
    return info


def local_path(dest, entry):
    return dest / (entry.get("path") or entry["file"])


def archived(dest, entry):
    path = local_path(dest, entry)
    if not path.is_file():
        return False
    if entry["bytes"] != path.stat().st_size or file_digest(path).hexdigest() != entry["sha256"]:
        sys.exit(f"Archive SHA-256/size mismatch: {path.name}")
    print("Verified", path.name, entry["bytes"], "bytes SHA-256", entry["sha256"], flush=True)
    return True


def role(entry):
    label = (entry.get("probe_detail") or {}).get("label") or entry.get("role")
    if label in ROLES:
        return label
    if entry["file"].endswith(".m4a"):
        return "audio"


def manual(slug, directory):
    pattern = directory / f"{slug}--<participant>--camera.mkv"
    sys.exit("Open Restream Storage -> Recordings -> Download -> Split video tracks. "
             f"Save each Camera MKV as {pattern}, then rerun acquire.")


def index_entries(entries):
    refs, cameras = {}, {}
    for entry in entries:
        refs.setdefault(role(entry), entry)
        # The same camera list is repeated on each recording.
        seen = set()
        for cam in entry.get("split_camera_tracks", []):
            key = cam.get("slug") or slugify(participant_name(cam.get("participant", "")))
            if not key or key in seen:
                sys.exit("Duplicate or empty camera participant in masters.json")
            seen.add(key)
            if key in cameras and cameras[key]["sha256"] != cam["sha256"]:
                sys.exit(f"Conflicting camera hashes for {key}")
            cameras.setdefault(key, cam)
    return refs, cameras


def local_cameras(directory, slug):
    paths = {}
    if slug:
        for path in sorted(directory.glob(f"{slug}--*--camera.mkv")):
            if not path.is_file():
                continue
            key = path.name[len(slug) + 2:-len("--camera.mkv")]
            if not key or key != slugify(key) or key in paths:
                manual(slug, directory)
            paths[key] = path
    return paths


def timestamp_seconds(value):
    try:
        seconds = float(value)
    except (TypeError, ValueError, OverflowError):
        if not isinstance(value, str):
            return math.inf
        try:
            date = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return math.inf
        if date.tzinfo is None:
            date = date.replace(tzinfo=datetime.timezone.utc)
        return date.timestamp()
    if not math.isfinite(seconds):
        return math.inf
    return seconds / 1000 if abs(seconds) >= 100_000_000_000 else seconds


def match_recording(recordings, event_id, title, started_at) -> dict:
    event_matches = [recording for recording in recordings
                     if recording.get("event_id") == event_id]
    if len(event_matches) == 1:
        return event_matches[0]
    candidates = event_matches if event_matches else recordings
    title_matches = [recording for recording in candidates if recording.get("title") == title]
    if len(title_matches) == 1:
        return title_matches[0]

    started = timestamp_seconds(started_at)
    nearby = []
    for recording in title_matches or candidates:
        distance = abs(timestamp_seconds(recording.get("timestamp")) - started)
        if distance <= 300:
            nearby.append((distance, recording))
    nearby.sort(key=lambda candidate: candidate[0])
    if nearby and (len(nearby) == 1 or nearby[0][0] < nearby[1][0]):
        return nearby[0][1]
    sys.exit(f"Cannot match Restream recording for {title!r}: found {len(nearby)} candidates within 300 seconds.")


def camera_metadata(metadata: dict) -> dict:
    tracks = {}
    try:
        for client in metadata["clients"]:
            participant = participant_name(client["clientName"])
            key = slugify(participant)
            for stream in client["mediaStreams"]:
                if stream["kind"] != "WEBCAM":
                    continue
                videos = [consumer for consumer in stream["consumers"]
                          if consumer.get("kind") == "video"]
                if len(videos) != 1:
                    sys.exit("Unexpected or duplicate Restream split camera metadata.")
                consumer = videos[0]
                file_name, file_size = consumer["fileName"], consumer["fileSize"]
                if (not key or key in tracks or not isinstance(file_name, str) or not file_name
                        or type(file_size) is not int or file_size <= 0):
                    sys.exit("Unexpected or duplicate Restream split camera metadata.")
                tracks[key] = dict(participant=participant, display_name=participant, slug=key,
                                   file_name=file_name, file_size=file_size, kind=consumer["kind"])
    except (AttributeError, KeyError, TypeError):
        sys.exit("Unexpected Restream split camera metadata.")
    return tracks


def camera_request(operation, *args, preserve_runtime_error=False):
    try:
        return operation(*args)
    except urllib.error.HTTPError as error:
        if error.code == 401:
            raise SystemExit("Restream camera source authorization expired. Renew access and rerun acquire.") from None
    except RuntimeError:
        if preserve_runtime_error:
            raise
    except Exception:
        pass
    sys.exit("Restream split camera request failed. Rerun acquire to retry.")


def plan(dest, required, refs, cameras, paths, expected, has_camera_source=False):
    for name in required:
        present = name in refs and local_path(dest, refs[name]).is_file()
        print("Would verify" if present else "Would download", name)
    for key in sorted(expected | paths.keys()):
        if key in cameras and local_path(dest, cameras[key]).is_file():
            print("Would verify camera", key)
        elif key in paths:
            print("Would import", paths[key].name)
        elif has_camera_source:
            print("Would download camera from Restream", key)
        else:
            print("Download camera manually:", key)
    if not (expected or paths):
        print("Would discover and download split cameras from Restream" if has_camera_source else
              "Download all split camera tracks manually")
    elif has_camera_source and not cameras:
        print("Would check Restream for additional split cameras")


def record(path, prior, url=None, audio=False):
    if url is not None:
        return download(url, path, audio, expected=prior.get("sha256"), expected_size=prior.get("bytes"))
    size = path.stat().st_size
    sha = file_digest(path).hexdigest()
    if prior and (prior["sha256"] != sha or prior["bytes"] != size):
        sys.exit(f"Replacement SHA-256/size mismatch for {path.name}")
    return dict(bytes=size, sha256=sha, probe=probe(path, audio))


def restore_recordings(manifest, data, event, target, recordings, missing, refs, slug, date):
    dest = manifest.parent
    roles = [key for key, prop in ROLES.items() if key != "secondary" or recordings.get(prop)]
    started = datetime.datetime.fromtimestamp(int(target["startedAt"]), datetime.timezone.utc)
    for name in missing:
        items = recordings.get(ROLES[name], [])
        if not items and name == "secondary" and name not in refs:
            continue
        if len(items) != 1:
            sys.exit(f"Expected one {name} recording, found {len(items)}")
        item, prior = items[0], refs.get(name, {})
        filename = item["fileName"]
        if not re.fullmatch(r"[\w .-]+\.(mp4|m4a)", filename):
            sys.exit("Unexpected recording filename")
        path = (local_path(dest, prior) if prior else
                dest / "video" / f"{int(target['startedAt'])}-{filename}")
        url = None if path.exists() else recording_api(event, filename)
        info = record(path, prior, url, audio=name == "audio")
        if not prior:
            prior = dict(event_id=event, title=target["title"], started_at=target["startedAt"],
                         started_at_iso=started.isoformat().replace("+00:00", "Z"),
                         role=name, probe_detail={"label": name}, file=path.name, path=str(path),
                         slug=slug, project_date=date or started.date().isoformat(),
                         recording_roles=roles, split_camera_tracks=[])
            data["masters"].append(prior)
            refs[name] = prior
        prior.update(info, expires_at=item["expiresAt"], recording_expires_at=item["expiresAt"])
        archived(dest, prior)
        save_manifest(manifest, data)


def restore_cameras(dest, slug, inventory, expected, cameras, known, paths, expires,
                    *, remote_tracks=None, download_url=None):
    directory = dest / "restream-split"
    listed_tracks = remote_tracks or {}
    available = paths.keys() | listed_tracks.keys()
    # Persist newly discovered participants before importing any cameras.
    if available - expected:
        expected.update(available)
        save(inventory, sorted(expected))
    if not (known or available) or expected - known.keys() - available:
        if remote_tracks is not None:
            sys.exit("Restream split camera metadata is missing the expected tracks.")
        manual(slug, directory)
    for key in sorted(available - known.keys()):
        prior = cameras.get(key, {})
        track = listed_tracks.get(key)
        path = paths.get(key)
        if path is None:
            path = directory / f"{slug}--{key}--camera.mkv"
            url = camera_request(download_url, track["file_name"])
            info = download(url, path, expected=prior.get("sha256"), expected_size=track["file_size"])
        else:
            info = record(path, prior)
        participant = track["participant"] if track else prior.get("participant") or key
        camera_expires = expires
        if track is None and "file_name" in prior:
            camera_expires = prior.get("expires_at", expires)
        camera = dict(prior, participant=participant, file=str(path), expires_at=camera_expires,
                      expires_source="event recording", **info)
        if track:
            camera.update(file_name=track["file_name"], kind=track["kind"])
        if camera.get("path"):
            camera["path"] = str(path)
        if key in paths and not archived(dest, camera):
            manual(slug, directory)
        known[key] = camera
    return [dict(known[key], slug=key,
                 display_name=listed_tracks.get(key, known[key]).get("display_name") or None)
            for key in sorted(known)]


def acquire(args, *, camera_source=None) -> int:
    """Archive an event with an optional source providing recordings, metadata and download URLs."""
    try:
        event = str(uuid.UUID(args.event_id))
        if args.date and datetime.date.fromisoformat(args.date).isoformat() != args.date:
            raise ValueError
    except ValueError:
        sys.exit("Expected a Restream event UUID and a YYYY-MM-DD date")
    dest = destination(args.dest)
    manifest = dest / "masters.json"
    data = load_manifest(manifest)
    entries = [m for m in data["masters"] if m["event_id"] == event]
    refs, cameras = index_entries(entries)
    target = entries[0] if entries else {}
    slug = args.slug or target.get("slug") or slugify(target.get("title", ""))
    if (args.slug is not None and not args.slug) or slug != slugify(slug):
        sys.exit("Expected a kebab-case slug")
    paths = local_cameras(dest / "restream-split", slug)
    inventory = dest / ".state" / f"{event}-cameras.json"
    expected = set(cameras)
    if inventory.exists():
        expected.update(json.loads(inventory.read_text()))
    required = target.get("recording_roles", list(ROLES))
    if args.plan:
        plan(dest, required, refs, cameras, paths, expected, camera_source is not None)
        return 0

    missing = [name for name in required if name not in refs or not archived(dest, refs[name])]
    known = {key: cam for key, cam in cameras.items() if archived(dest, cam)}
    if not missing and known and expected == known.keys() and paths.keys() <= known.keys():
        return 0

    dest.mkdir(parents=True, exist_ok=True)
    with (dest / ".acquire.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if load_manifest(manifest) != data:
            sys.exit("Archive changed during checks. Retry acquire.")
        # An interrupted import can update the inventory without updating the manifest.
        if inventory.exists():
            expected.update(json.loads(inventory.read_text()))
        if missing:
            target, recordings = recording_api(event)
            if not slug:
                slug = slugify(target["title"])
                paths = local_cameras(dest / "restream-split", slug)
            if not slug:
                sys.exit("Supply a kebab-case slug with --slug")
            restore_recordings(manifest, data, event, target, recordings, missing, refs, slug, args.date)
        save_manifest(manifest, data)

        remote_tracks = download_url = camera_expires = None
        camera_problem = None
        if camera_source is not None and (not cameras or expected - known.keys()):
            try:
                split_recording = match_recording(
                    camera_request(camera_source.recordings, preserve_runtime_error=True),
                    event, target["title"], target.get("startedAt", target.get("started_at")))
                suid = split_recording.get("suid")
                camera_expires = split_recording.get("expiresAt", split_recording.get("expires_at"))
                if not isinstance(suid, str) or not suid or camera_expires is None:
                    sys.exit("Unexpected Restream split camera recording metadata.")
                remote_tracks = camera_metadata(camera_request(
                    camera_source.metadata, suid, preserve_runtime_error=True))
                download_url = partial(camera_source.download_url, suid)
            except (RuntimeError, SystemExit) as error:
                camera_problem = str(error)
                remote_tracks = download_url = camera_expires = None
            else:
                if (not (known or paths or remote_tracks)
                        or expected - known.keys() - paths.keys() - remote_tracks.keys()):
                    sys.exit("Restream split camera metadata is missing the expected tracks.")

        if camera_problem is not None and not paths:
            save_manifest(manifest, data)
            message = re.sub(r"https?://\S+", "[URL omitted]", camera_problem, flags=re.IGNORECASE)
            print(" ".join(message.splitlines()), file=sys.stderr)
            return CAMERAS_PENDING

        audio = refs["audio"]
        expires = (camera_expires if remote_tracks is not None else
                   audio.get("expires_at") or audio.get("recording_expires_at"))
        tracks = restore_cameras(dest, slug, inventory, expected, cameras, known, paths, expires,
                                 remote_tracks=remote_tracks, download_url=download_url)
        for entry in data["masters"]:
            if entry["event_id"] == event:
                entry["split_camera_tracks"] = tracks
        save_manifest(manifest, data)
    return 0
