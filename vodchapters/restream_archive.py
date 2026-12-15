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
import urllib.request
import uuid
from pathlib import Path

from . import restream

ROLES = {"audio": "audio", "primary": "primaryVideos", "secondary": "secondaryVideos"}


def destination(dest=None) -> Path:
    return Path(dest or os.environ.get("VODCHAPTERS_RESTREAM_DEST") or
                "~/Developer/business/ocorres/clips/masters").expanduser().resolve()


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
            if r.status == 206:
                match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", r.headers.get("Content-Range", ""))
                if (not match or "Range" not in headers or etag != old["etag"]
                        or int(match[1]) != size or int(match[2]) + 1 != int(match[3])
                        or int(match[3]) != old["total"]):
                    sys.exit(f"Inconsistent Restream byte range for {path.name}")
                total = int(match[3])
                digest, mode = file_digest(part), "ab"
            elif r.status == 200:
                total = int(r.headers.get("Content-Length", 0))
                digest, mode = hashlib.sha256(), "wb"
            else:
                sys.exit(f"Unexpected Restream status {r.status} for {path.name}")
            if total <= 0:
                sys.exit(f"Missing Restream download length for {path.name}")
            with part.open(mode) as f:
                save(state, dict(etag=etag, total=total))
                while chunk := r.read(1024 * 1024):
                    f.write(chunk)
                    digest.update(chunk)
                f.flush()
                os.fsync(f.fileno())
    except Exception:
        sys.exit(f"Interrupted download of {path.name}. Re-run acquire to resume.")
    sha = digest.hexdigest()
    if (part.stat().st_size != total or (expected_size is not None and expected_size != total)
            or (expected is not None and expected != sha) or sha != file_digest(part).hexdigest()):
        sys.exit(f"Incomplete download or SHA-256 mismatch for {path.name}")
    info = dict(bytes=total, sha256=sha, probe=probe(part, audio))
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
    state.unlink()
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


def _browser(dest, event="", title=""):
    profile = dest / ".restream-browser"
    if event and not profile.is_dir():
        return []
    command = ["node", Path(__file__).with_name("restream_browser.cjs"), profile, event, title]
    try:
        profile.mkdir(mode=0o700, parents=True, exist_ok=True)
        profile.chmod(0o700)
        # Drain concurrently so a large list cannot block the child. Signed links
        # never cross stdout/stderr, even if Playwright logs a failed request.
        read, write = os.pipe()
        with os.fdopen(read, "rb") as reader, os.fdopen(write, "wb") as writer:
            with subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                  pass_fds=(write,), env=dict(os.environ, VODCHAPTERS_PIPE=str(write))) as proc:
                writer.close()
                raw = reader.read()
        if proc.returncode == 0:
            return json.loads(raw) if raw else []
    except (OSError, ValueError):
        pass
    if event:
        return []
    sys.exit("Cannot start Restream. Check Node, Playwright, Chromium and profile permissions.")


def login(dest=None) -> int:
    print("Sign in to Restream, then close Chromium to save the session.", flush=True)
    _browser(destination(dest))
    return 0


def collect_tracks(dest, event, title):
    return _browser(dest, event, title)


def manual(slug, directory):
    sys.exit("Missing verified participant cameras. Run python -m vodchapters.restream login "
             "and retry, or open Restream Storage -> Recordings -> Download -> Split video tracks. "
             f"Save each Camera MKV as {directory}/{slug}--<participant>--camera.mkv and rerun acquire.")


def index_entries(entries):
    refs, cameras = {}, {}
    for entry in entries:
        refs.setdefault(role(entry), entry)
        # The same camera list is repeated on each recording.
        seen = set()
        for cam in entry.get("split_camera_tracks", []):
            key = slugify(cam["participant"])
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
            key = path.name[len(slug) + 2:-len("--camera.mkv")]
            if not key or key != slugify(key) or key in paths:
                manual(slug, directory)
            paths[key] = path
    return paths


def plan(dest, required, refs, cameras, paths, expected):
    for name in required:
        present = name in refs and local_path(dest, refs[name]).is_file()
        print("Would verify" if present else "Would download", name)
    for key, cam in cameras.items():
        if local_path(dest, cam).is_file():
            print("Would verify camera", key)
        elif key not in paths:
            print("Would download camera", key)
    for key, path in paths.items():
        if key not in cameras or not local_path(dest, cameras[key]).is_file():
            print("Would import", path.name)
    if not (cameras or paths) or expected - cameras.keys() - paths.keys():
        print("Would download split camera tracks via Storage")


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


def restore_cameras(dest, event, title, slug, inventory, expected, cameras, known, paths, expires):
    directory = dest / "restream-split"
    tracks = {}
    if not (known or paths) or expected - known.keys() - paths.keys():
        for track in collect_tracks(dest, event, title):
            key = slugify(track["participant"])
            if not key or key in tracks:
                sys.exit("Duplicate or empty camera participant in Restream Storage")
            tracks[key] = track
        # Save names only. If interrupted, the next run must still require every camera.
        if tracks:
            expected.update(tracks)
            save(inventory, sorted(expected | paths.keys()))
        for key in tracks:
            paths.setdefault(key, directory / f"{slug}--{key}--camera.mkv")

    for key, path in paths.items():
        if key in known:
            continue
        prior = cameras.get(key, {})
        url = None if path.exists() else tracks[key]["url"]
        info = record(path, prior, url)
        participant = prior.get("participant") or tracks.get(key, {}).get("participant", key)
        known[key] = dict(prior, participant=participant, file=str(path), expires_at=expires,
                          expires_source="event recording", **info)
        archived(dest, known[key])
    if not known or expected - known.keys():
        manual(slug, directory)
    return [known[key] for key in sorted(known)]


def acquire(args) -> int:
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
        plan(dest, required, refs, cameras, paths, expected)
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
        if missing:
            target, recordings = recording_api(event)
            if not slug:
                slug = slugify(target["title"])
                paths = local_cameras(dest / "restream-split", slug)
            if not slug:
                sys.exit("Supply a kebab-case slug with --slug")
            restore_recordings(manifest, data, event, target, recordings, missing, refs, slug, args.date)

        audio = refs["audio"]
        expires = audio.get("expires_at") or audio.get("recording_expires_at")
        tracks = restore_cameras(dest, event, target["title"], slug, inventory, expected,
                                 cameras, known, paths, expires)
        for entry in refs.values():
            entry["split_camera_tracks"] = tracks
        save_manifest(manifest, data)
    return 0
