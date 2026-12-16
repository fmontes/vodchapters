"""Offline coverage for the Restream CLI, recording archive and local camera import."""

import hashlib
import io
import json
import subprocess
import traceback
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from vodchapters import restream
from vodchapters import restream_archive as archive

EVENT = "11111111-1111-1111-1111-111111111111"
COMMAND = ["acquire", "--event-id", EVENT]
URL = "https://example.invalid/media"


def forbidden(*args, **kwargs):
    pytest.fail("unexpected external call or write")


@pytest.fixture(autouse=True)
def offline(tmp_path, monkeypatch):
    monkeypatch.setenv("VODCHAPTERS_RESTREAM_DEST", str(tmp_path))
    monkeypatch.setattr(urllib.request, "urlopen", forbidden)
    monkeypatch.setattr(restream, "refresh_access_token", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    # main() builds WebSession from Chrome for a real run; this suite must never read
    # Chrome, the Keychain or the network, so those runs behave as a manual import.
    monkeypatch.setattr(restream, "WebSession", lambda *args, **kwargs: None)
    monkeypatch.setattr(restream, "chrome_cookies", forbidden)
    monkeypatch.setattr(restream, "chrome_safe_storage_password", forbidden)


def response(body, status=200, **headers):
    result = io.BytesIO(body)
    result.status = status
    result.headers = {"Content-Length": str(len(body)), **headers}
    return result


def lengthless_response(body, status=200, **headers):
    result = io.BytesIO(body)
    result.status = status
    result.headers = dict(headers)
    return result


def make_camera(dest, slug, participant):
    path = dest / "restream-split" / f"{slug}--{participant}--camera.mkv"
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(b"camera")
    return path


@pytest.fixture
def cameras(tmp_path):
    return [make_camera(tmp_path, "una-charla-tecnica", participant)
            for participant in ("angela-ocando", "anibal-rojas")]


@pytest.fixture
def media(monkeypatch):
    recordings = {prop: [dict(fileName=key + (".m4a" if key == "audio" else ".mp4"), expiresAt=99)]
                  for key, prop in archive.ROLES.items()}
    target = dict(id=EVENT, title="Una charla... técnica", startedAt=42)
    monkeypatch.setattr(restream, "refresh_access_token", lambda: "test")
    monkeypatch.setattr(restream, "api_json", lambda path, token:
                        recordings if path.endswith("/recordings") else {"items": [target]})
    monkeypatch.setattr(restream, "request", lambda *a, **kw: json.dumps({"downloadUrl": URL}))
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **kw: response(b"media"))
    monkeypatch.setattr(archive, "probe", lambda *args: {"duration": 60})
    return recordings


@pytest.fixture
def camera_source():
    source = Mock()
    source.recordings.return_value = [dict(
        user_id=3885719, event_id=EVENT, suid="studio-id", timestamp=43, expires_at=120)]
    source.metadata.return_value = {
        "clients": [
            {
                "clientName": "Angela Ocando",
                "mediaStreams": [
                    dict(kind="SCREEN", consumers=[dict(fileName="ignore")]),
                    dict(kind="WEBCAM", consumers=[
                        dict(fileName="angela.opus", fileSize=3, kind="audio"),
                        dict(fileName="angela", fileSize=5, kind="video"),
                    ]),
                ],
            },
            {
                "clientName": "Aníbal Rojas - @anibal",
                "mediaStreams": [
                    dict(kind="VIDEO", consumers=[dict(fileName="ignore")]),
                    dict(kind="WEBCAM", consumers=[
                        dict(fileName="anibal", fileSize=5, kind="video"),
                        dict(fileName="anibal.opus", fileSize=3, kind="audio"),
                    ]),
                ],
            },
        ],
    }
    source.download_url.return_value = URL + "?test=private-test-value"
    return source


def test_download_reporting_counts_transfers_only(monkeypatch, capsys, media, cameras):
    monkeypatch.setenv("VODCHAPTERS_RESTREAM_REPORT_DOWNLOADS", "1")
    command = COMMAND + ["--slug", "una-charla-tecnica"]
    assert restream.main(command) == 0
    transfers = [json.loads(line.removeprefix("Downloaded ")) for line in capsys.readouterr().out.splitlines()
                 if line.startswith("Downloaded ")]
    assert {Path(path).name for path in transfers} == {"42-audio.m4a", "42-primary.mp4", "42-secondary.mp4"}
    assert restream.main(command) == 0
    assert "Downloaded " not in capsys.readouterr().out


def test_match_recording_prefers_unique_title_and_then_time():
    first = dict(title="Exact title", timestamp=900)
    second = dict(title="Other title", timestamp=301)
    third = dict(title="Another title", timestamp=305)
    assert archive.match_recording([first, second], EVENT, "Exact title", 1) is first
    assert archive.match_recording([first, second, third], EVENT, "Missing title", 1) is second
    assert archive.match_recording([first, dict(second, title=first["title"])],
                                   EVENT, "Exact title", 1)["timestamp"] == 301


def test_match_recording_prefers_event_id_over_title_and_time():
    live = dict(user_id=3885719, event_id=EVENT,
                suid="3885719-179729281357339157", timestamp=1797292814,
                expires_at=1798588814)
    other = dict(event_id="22222222-2222-2222-2222-222222222222",
                 suid="other", timestamp=1797292815, expires_at=1798588815)
    assert archive.match_recording([other, live], EVENT, "Missing title", 1797292814) is live
    with pytest.raises(SystemExit, match="2 candidates"):
        archive.match_recording([dict(live, suid="a"), dict(live, suid="b")],
                                EVENT, "Missing title", 1797292814)


def test_match_recording_handles_iso_and_millisecond_timestamps():
    recording = dict(title="Near", timestamp="2026-12-14T00:01:00Z")
    assert archive.match_recording([recording], EVENT, "Missing title", 1797206400000) is recording


@pytest.mark.parametrize("recordings,count", [
    ([dict(title="Other", timestamp=401)], 0),
    ([dict(title="Exact", timestamp=99), dict(title="Exact", timestamp=101)], 2),
    ([dict(title="One", timestamp=100), dict(title="Two", timestamp=100)], 2),
])
def test_match_recording_rejects_missing_or_ambiguous_recordings(recordings, count):
    with pytest.raises(SystemExit, match=rf"'Exact'.*{count} candidates"):
        archive.match_recording(recordings, EVENT, "Exact", 100)


def test_camera_metadata_uses_webcams_and_client_names(camera_source):
    assert archive.camera_metadata(camera_source.metadata.return_value) == {
        "angela-ocando": dict(participant="Angela Ocando", display_name="Angela Ocando",
                              slug="angela-ocando", file_name="angela", file_size=5, kind="video"),
        "anibal-rojas": dict(participant="Aníbal Rojas", display_name="Aníbal Rojas",
                             slug="anibal-rojas", file_name="anibal", file_size=5, kind="video"),
    }


@pytest.mark.parametrize("client_name,key,participant", [
    ("Aníbal Rojas - @anibal", "anibal-rojas", "Aníbal Rojas"),
    ("Angela Ocando", "angela-ocando", "Angela Ocando"),
    ("Freddy Montes - @fmontes", "freddy-montes", "Freddy Montes"),
])
def test_camera_metadata_strips_handle_suffix(client_name, key, participant):
    metadata = {"clients": [{
        "clientName": client_name,
        "mediaStreams": [dict(kind="WEBCAM", consumers=[
            dict(fileName="camera.opus", fileSize=3, kind="audio"),
            dict(fileName="camera.mkv", fileSize=5, kind="video"),
        ])],
    }]}
    assert archive.camera_metadata(metadata) == {
        key: dict(participant=participant, display_name=participant, slug=key,
                  file_name="camera.mkv", file_size=5, kind="video"),
    }


def test_index_entries_prefers_camera_slug_and_supports_legacy_participant():
    current = dict(participant="Ángela Ocando", slug="angela-camera", sha256="camera-one")
    legacy = dict(participant="Aníbal Rojas - @anibal", sha256="camera-two")
    _, cameras = archive.index_entries([dict(role="audio", split_camera_tracks=[current, legacy])])
    assert cameras == {"angela-camera": current, "anibal-rojas": legacy}


def test_index_entries_falls_back_to_participant_when_camera_slug_is_none():
    camera = dict(participant="Aníbal Rojas", slug=None, sha256="camera")
    _, cameras = archive.index_entries([dict(role="audio", split_camera_tracks=[camera])])
    assert cameras == {"anibal-rojas": camera}


def test_camera_metadata_rejects_ambiguous_video_consumers():
    metadata = {"clients": [{
        "clientName": "Angela Ocando",
        "mediaStreams": [dict(kind="WEBCAM", consumers=[
            dict(fileName="one.mkv", fileSize=5, kind="video"),
            dict(fileName="two.mkv", fileSize=5, kind="video"),
        ])],
    }]}
    with pytest.raises(SystemExit, match="duplicate Restream split camera metadata"):
        archive.camera_metadata(metadata)


def test_camera_metadata_rejects_duplicate_participant_paths(camera_source):
    metadata = camera_source.metadata.return_value
    metadata["clients"][1]["clientName"] = "Angela Ocando"
    with pytest.raises(SystemExit, match="duplicate Restream split camera metadata"):
        archive.camera_metadata(metadata)


def test_acquire_cameras_from_supplied_source(media, camera_source, tmp_path, monkeypatch, capsys):
    slug = "una-charla-tecnica"
    args = SimpleNamespace(event_id=EVENT, date=None, dest=tmp_path, slug=slug, plan=False)
    local = make_camera(tmp_path, slug, "angela-ocando")
    assert archive.acquire(args, camera_source=camera_source) == 0
    camera_source.recordings.assert_called_once_with()
    camera_source.metadata.assert_called_once_with("studio-id")
    camera_source.download_url.assert_called_once_with("studio-id", "anibal")
    downloaded = tmp_path / "restream-split" / f"{slug}--anibal-rojas--camera.mkv"
    assert local.read_bytes() == b"camera"
    assert downloaded.read_bytes() == b"media"

    manifest = tmp_path / "masters.json"
    entries = archive.load_manifest(manifest)["masters"]
    assert len(entries) == 3
    for entry in entries:
        imported, restored = entry["split_camera_tracks"]
        assert imported["file"] == str(local)
        assert imported["display_name"] == "Angela Ocando"
        assert imported["slug"] == "angela-ocando"
        assert restored == dict(
            participant="Aníbal Rojas", display_name="Aníbal Rojas", slug="anibal-rojas",
            file=str(downloaded), bytes=5,
            sha256=hashlib.sha256(b"media").hexdigest(), probe={"duration": 60},
            expires_at=120, expires_source="event recording", file_name="anibal", kind="video",
        )
    marker = b"private-test-value"
    out, err = capsys.readouterr()
    assert marker.decode() not in out + err
    assert all(marker not in path.read_bytes() for path in tmp_path.rglob("*") if path.is_file())

    camera_source.reset_mock()
    monkeypatch.setattr(urllib.request, "urlopen", forbidden)
    monkeypatch.setattr(archive, "save", forbidden)
    assert archive.acquire(args, camera_source=camera_source) == 0
    assert not camera_source.mock_calls


def test_fresh_event_is_resolved_before_the_camera_source(media, camera_source, tmp_path, monkeypatch):
    """A fresh dest has no manifest entry, so recording_api must fill the title first."""
    slug = "una-charla-tecnica"
    calls = []
    target = dict(id=EVENT, title="Una charla... técnica", startedAt=42)

    def recording_api(event, name=None):
        calls.append("recording_api")
        return (target, media) if name is None else URL + "/" + name

    def recordings():
        calls.append("recordings")
        entries = archive.load_manifest(tmp_path / "masters.json")["masters"]
        assert {entry["role"] for entry in entries} == set(archive.ROLES)
        return [dict(user_id=3885719, event_id=EVENT, suid="studio-id",
                     timestamp=43, expires_at=120)]

    monkeypatch.setattr(archive, "recording_api", recording_api)
    monkeypatch.setattr(camera_source, "recordings", recordings)
    args = SimpleNamespace(event_id=EVENT, date=None, dest=tmp_path, slug=slug, plan=False)

    assert not (tmp_path / "masters.json").exists()
    assert archive.acquire(args, camera_source=camera_source) == 0
    assert calls[0] == "recording_api" and calls.count("recordings") == 1
    assert calls.index("recordings") > 0
    entries = archive.load_manifest(tmp_path / "masters.json")["masters"]
    assert {entry["role"] for entry in entries} == set(archive.ROLES)
    assert [camera["participant"] for camera in entries[0]["split_camera_tracks"]] == [
        "Angela Ocando", "Aníbal Rojas"]
    downloaded = tmp_path / "restream-split" / f"{slug}--anibal-rojas--camera.mkv"
    assert downloaded.read_bytes() == b"media"


def test_keychain_denial_archives_recordings_and_allows_camera_retry(
        media, camera_source, tmp_path, monkeypatch, capsys):
    args = SimpleNamespace(event_id=EVENT, date=None, dest=tmp_path, slug=None, plan=False)
    message = (
        "Could not read the Chrome Safe Storage key from the macOS Keychain. Choose "
        '\u201cAlways Allow\u201d when Chrome Safe Storage asks for approval, and run this '
        "from your logged-in GUI session (for example a launchd LaunchAgent under gui/$UID) "
        "rather than a background daemon, then rerun acquire.")
    camera_source.recordings.side_effect = RuntimeError(message)

    assert archive.acquire(args, camera_source=camera_source) == archive.CAMERAS_PENDING == 3
    camera_source.metadata.assert_not_called()
    camera_source.download_url.assert_not_called()
    manifest = tmp_path / "masters.json"
    entries = archive.load_manifest(manifest)["masters"]
    assert len(entries) == 3
    assert {entry["role"] for entry in entries} == set(archive.ROLES)
    assert all(entry["event_id"] == EVENT and entry["split_camera_tracks"] == [] for entry in entries)
    assert all(archive.local_path(tmp_path, entry).read_bytes() == b"media" for entry in entries)
    directory = tmp_path / "restream-split"
    assert not directory.exists()
    out, err = capsys.readouterr()
    assert err.splitlines() == [message]
    assert "Always Allow" in err and "GUI session" in err
    assert "private-test-value" not in out + err and "://" not in out + err

    camera_source.recordings.side_effect = None
    monkeypatch.setattr(archive, "recording_api", forbidden)
    assert archive.acquire(args, camera_source=camera_source) == 0
    out, err = capsys.readouterr()
    assert out.count("Verified ") == 3 and err == ""
    restored = archive.load_manifest(manifest)["masters"]
    assert len(restored) == len(entries)
    for entry, original in zip(restored, entries):
        tracks = entry["split_camera_tracks"]
        assert [track["participant"] for track in tracks] == ["Angela Ocando", "Aníbal Rojas"]
        assert all(archive.local_path(tmp_path, track).read_bytes() == b"media" for track in tracks)
        assert dict(entry, split_camera_tracks=[]) == original
    assert len(list(directory.glob("*.mkv"))) == 2


def test_camera_source_failure_allows_local_import(media, camera_source, cameras, tmp_path, capsys):
    args = SimpleNamespace(event_id=EVENT, date=None, dest=tmp_path, slug=None, plan=False)
    camera_source.metadata.side_effect = RuntimeError("Restream camera source unavailable.")

    assert archive.acquire(args, camera_source=camera_source) == 0
    entries = archive.load_manifest(tmp_path / "masters.json")["masters"]
    assert len(entries) == 3
    for entry in entries:
        assert [track["file"] for track in entry["split_camera_tracks"]] == list(map(str, cameras))
        assert {track["expires_at"] for track in entry["split_camera_tracks"]} == {99}
    camera_source.download_url.assert_not_called()
    assert capsys.readouterr().err == ""


def test_camera_source_missing_expected_tracks_is_a_hard_failure(media, camera_source, tmp_path):
    args = SimpleNamespace(event_id=EVENT, date=None, dest=tmp_path, slug=None, plan=False)
    inventory = tmp_path / ".state" / f"{EVENT}-cameras.json"
    inventory.parent.mkdir()
    inventory.write_text(json.dumps(["missing-guest"]))

    with pytest.raises(SystemExit, match=r"^Restream split camera metadata is missing the expected tracks\.$"):
        archive.acquire(args, camera_source=camera_source)
    entries = archive.load_manifest(tmp_path / "masters.json")["masters"]
    assert len(entries) == 3
    assert all(not entry["split_camera_tracks"] for entry in entries)
    camera_source.download_url.assert_not_called()


def test_camera_source_size_mismatch_preserves_manifest(media, camera_source, tmp_path):
    args = SimpleNamespace(event_id=EVENT, date=None, dest=tmp_path, slug=None, plan=False)
    camera_source.metadata.return_value["clients"][0]["mediaStreams"][1]["consumers"][1]["fileSize"] = 4
    with pytest.raises(SystemExit, match="Incomplete download or SHA-256 mismatch"):
        archive.acquire(args, camera_source=camera_source)
    assert all(not entry["split_camera_tracks"] for entry in archive.load_manifest(tmp_path / "masters.json")["masters"])
    assert not list((tmp_path / "restream-split").glob("*.mkv"))


@pytest.mark.parametrize("operation", ["recordings", "metadata"])
def test_camera_source_401_blocks_camera_downloads_and_redacts_error(
        operation, media, camera_source, tmp_path, capsys):
    args = SimpleNamespace(event_id=EVENT, date=None, dest=tmp_path, slug=None, plan=False)
    marker = "private-test-value"
    getattr(camera_source, operation).side_effect = urllib.error.HTTPError(URL, 401, marker, {}, None)

    assert archive.acquire(args, camera_source=camera_source) == archive.CAMERAS_PENDING
    out, err = capsys.readouterr()
    assert err.splitlines() == ["Restream camera source authorization expired. Renew access and rerun acquire."]
    assert marker not in out + err
    entries = archive.load_manifest(tmp_path / "masters.json")["masters"]
    assert {entry["role"] for entry in entries} == set(archive.ROLES)
    camera_source.download_url.assert_not_called()
    assert not (tmp_path / "restream-split").exists()


def test_acquire_rejects_manifest_changed_during_lock(tmp_path, camera_source, monkeypatch):
    args = SimpleNamespace(event_id=EVENT, date=None, dest=tmp_path, slug=None, plan=False)
    manifest = tmp_path / "masters.json"
    data = archive.load_manifest(manifest)
    updated = dict(data, note="Updated by another acquire")
    flock = archive.fcntl.flock

    def lock_and_update(lock, operation):
        flock(lock, operation)
        archive.save(manifest, updated)

    monkeypatch.setattr(archive.fcntl, "flock", lock_and_update)
    monkeypatch.setattr(archive, "recording_api", forbidden)
    with pytest.raises(SystemExit, match=r"^Archive changed during checks\. Retry acquire\.$"):
        archive.acquire(args, camera_source=camera_source)
    assert archive.load_manifest(manifest) == updated
    assert not camera_source.mock_calls


def test_plan_with_camera_source_stays_offline(tmp_path, camera_source, capsys):
    dest = tmp_path / "new"
    args = SimpleNamespace(event_id=EVENT, date=None, dest=dest, slug=None, plan=True)
    assert archive.acquire(args, camera_source=camera_source) == 0
    assert "Would discover and download split cameras from Restream" in capsys.readouterr().out
    assert not camera_source.mock_calls
    assert not dest.exists()


def test_acquire_and_offline_recheck(media, cameras, tmp_path, monkeypatch, capsys):
    assert archive.slugify("  Ángela...  OcaNdo ") == "angela-ocando"
    assert restream.main(COMMAND) == 0
    camera = cameras[1]
    assert camera.read_bytes() == b"camera"
    manifest = tmp_path / "masters.json"
    original = manifest.read_bytes()
    data = archive.load_manifest(manifest)
    assert len(data["masters"]) == 3
    for entry in data["masters"]:
        assert entry["recording_expires_at"] == entry["expires_at"] == 99
        assert entry["probe_detail"]["label"] == entry["role"]
        assert entry["path"] == str(tmp_path / "video" / entry["file"])
        assert entry["started_at_iso"] == "1970-01-01T00:00:42Z"
        assert len(entry["split_camera_tracks"]) == 2
        assert entry["split_camera_tracks"][1]["file"] == str(camera)
    archive.save(manifest, data)
    assert manifest.read_bytes() == original
    monkeypatch.setattr(archive, "recording_api", forbidden)
    monkeypatch.setattr(archive, "save", forbidden)
    monkeypatch.setattr(urllib.request, "urlopen", forbidden)
    capsys.readouterr()
    assert restream.main(COMMAND) == 0
    assert capsys.readouterr().out.count("Verified ") == 5
    assert manifest.read_bytes() == original
    camera.write_bytes(b"other")
    with pytest.raises(SystemExit, match="SHA-256/size mismatch"):
        restream.main(COMMAND)


def test_plan_and_verify_legacy_duplicates(media, cameras, tmp_path, monkeypatch, capsys):
    restream.main(COMMAND)
    manifest = tmp_path / "masters.json"
    data = archive.load_manifest(manifest)
    for entry in list(data["masters"]):
        entry.pop("expires_at")
        if entry["role"] != "audio":
            data["masters"].append(dict(event_id=EVENT, role=entry["role"], file="video/old.mp4"))
        entry["role"] = "full recording"
    original = json.dumps(data).encode()
    manifest.write_bytes(original)
    monkeypatch.setattr(archive, "recording_api", forbidden)
    monkeypatch.setattr(archive, "save", forbidden)
    capsys.readouterr()
    command = COMMAND + ["--slug", "longer-name", "--date", "2026-12-15"]
    assert restream.main(command + ["--plan"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "Would verify audio", "Would verify primary", "Would verify secondary",
        "Would verify camera angela-ocando", "Would verify camera anibal-rojas"]
    assert restream.main(command) == 0
    assert capsys.readouterr().out.count("Verified ") == 5
    assert manifest.read_bytes() == original


def test_plan_unknown_event(tmp_path, capsys):
    dest = tmp_path / "new"
    assert restream.main(COMMAND + ["--plan", "--dest", str(dest)]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines == ["Would download audio", "Would download primary", "Would download secondary",
                     "Download all split camera tracks manually"]
    assert not dest.exists()


def test_restore_missing_recording_preserves_manifest(tmp_path, media, cameras, monkeypatch):
    assert restream.main(COMMAND) == 0
    manifest = tmp_path / "masters.json"
    original = manifest.read_bytes()
    path = next((tmp_path / "video").glob("*-primary.mp4"))
    path.unlink()
    save = Mock(wraps=archive.save)
    monkeypatch.setattr(archive, "save", save)
    assert restream.main(COMMAND) == 0
    assert path.read_bytes() == b"media"
    assert manifest.read_bytes() == original
    assert all(call.args[0] != manifest for call in save.call_args_list)


def test_import_local_camera_without_subprocess(tmp_path, media, monkeypatch, capsys):
    media.pop("secondaryVideos")
    path = make_camera(tmp_path, "talk", "guest")
    command = COMMAND + ["--slug", "talk"]
    assert restream.main(command + ["--plan"]) == 0
    assert f"Would import {path.name}" in capsys.readouterr().out
    assert restream.main(command) == 0
    for entry in archive.load_manifest(tmp_path / "masters.json")["masters"]:
        camera, = entry["split_camera_tracks"]
        assert camera["participant"] == camera["slug"] == "guest"
        assert camera["display_name"] is None
    monkeypatch.setattr(archive, "recording_api", forbidden)
    monkeypatch.setattr(archive, "probe", forbidden)
    assert restream.main(command) == 0


@pytest.mark.parametrize("name", ["Aníbal", "anibal.", "...", ""])
def test_invalid_local_participant(tmp_path, name):
    make_camera(tmp_path, "talk", name)
    with pytest.raises(SystemExit, match="Split video tracks"):
        restream.main(COMMAND + ["--slug", "talk"])


def test_missing_cameras_exits_with_manual_instructions(tmp_path, media):
    with pytest.raises(SystemExit) as exc:
        restream.main(COMMAND)
    assert str(exc.value) == (
        "Open Restream Storage -> Recordings -> Download -> Split video tracks. "
        f"Save each Camera MKV as {tmp_path}/restream-split/"
        "una-charla-tecnica--<participant>--camera.mkv, then rerun acquire."
    )


def test_interrupted_cameras_require_full_inventory(tmp_path, media, cameras, monkeypatch, capsys):
    inventory = tmp_path / ".state" / f"{EVENT}-cameras.json"

    def interrupt(path, *args):
        if path == cameras[1]:
            assert json.loads(inventory.read_text()) == ["angela-ocando", "anibal-rojas"]
            raise KeyboardInterrupt
        return {"duration": 60}

    with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
        patch.setattr(archive, "probe", interrupt)
        restream.main(COMMAND)
    cameras[1].unlink()
    monkeypatch.setattr(archive, "recording_api", forbidden)
    capsys.readouterr()
    assert restream.main(COMMAND + ["--plan"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert f"Would import {cameras[0].name}" in lines
    assert "Download camera manually: anibal-rojas" in lines
    with pytest.raises(SystemExit, match="Split video tracks"):
        restream.main(COMMAND)
    assert all(not entry["split_camera_tracks"]
               for entry in archive.load_manifest(tmp_path / "masters.json")["masters"])
    make_camera(tmp_path, "una-charla-tecnica", "anibal-rojas")
    assert restream.main(COMMAND) == 0


def test_missing_camera_and_wrong_replacement(media, cameras, monkeypatch, capsys):
    restream.main(COMMAND)
    path = cameras[0]
    path.unlink()
    monkeypatch.setattr(archive, "recording_api", forbidden)
    capsys.readouterr()
    assert restream.main(COMMAND + ["--plan"]) == 0
    assert "Download camera manually: angela-ocando" in capsys.readouterr().out.splitlines()
    with pytest.raises(SystemExit, match="Split video tracks"):
        restream.main(COMMAND)
    path.write_bytes(b"other")
    with pytest.raises(SystemExit, match="Archive SHA-256/size mismatch"):
        restream.main(COMMAND)


def test_restore_camera_from_local_file_with_legacy_manifest_path(tmp_path, media, cameras, monkeypatch):
    assert restream.main(COMMAND) == 0
    manifest = tmp_path / "masters.json"
    data = archive.load_manifest(manifest)
    for entry in data["masters"]:
        first, second = entry["split_camera_tracks"]
        first.update(path=str(tmp_path / "old-camera.mkv"), display_name="Ángela Ocando")
        second.pop("slug")
        second.pop("display_name")
    archive.save(manifest, data)
    monkeypatch.setattr(archive, "recording_api", forbidden)

    assert restream.main(COMMAND) == 0

    for entry in archive.load_manifest(manifest)["masters"]:
        first, second = entry["split_camera_tracks"]
        assert archive.local_path(tmp_path, first) == cameras[0]
        assert first["display_name"] == "Ángela Ocando"
        assert second["slug"] == "anibal-rojas"
        assert second["display_name"] is None


@pytest.fixture
def partial(tmp_path, monkeypatch):
    path = tmp_path / "test.mkv"
    part = tmp_path / "test.mkv.part"
    state = tmp_path / "test.mkv.part.json"
    part.write_bytes(b"abc")
    archive.save(state, {"etag": "v1", "total": 6})
    monkeypatch.setattr(archive, "probe", lambda *args: {"duration": 1})
    return path, part, state


@pytest.mark.parametrize("resume", [True, False])
def test_resume_or_restart(partial, monkeypatch, resume):
    path, part, state = partial
    if resume:
        result = response(b"def", 206, **{"Content-Range": "bytes 3-5/6", "ETag": "v1"})
        expected = b"abcdef"
    else:
        expected = b"new version"
        result = response(expected, ETag="v2")
    send = Mock(return_value=result)
    monkeypatch.setattr(urllib.request, "urlopen", send)
    sha = hashlib.sha256(expected).hexdigest()
    info = archive.download(URL, path, expected=sha)
    headers = {k.lower(): v for k, v in send.call_args.args[0].header_items()}
    assert headers == {"range": "bytes=3-", "if-range": "v1", "accept-encoding": "identity"}
    assert path.read_bytes() == expected and info["sha256"] == sha
    assert not part.exists() and not state.exists()


@pytest.mark.parametrize("span,etag", [
    ("bytes 2-5/6", "v1"), ("bytes 3-4/6", "v1"), ("bytes 3-6/7", "v1"), ("bytes 3-5/6", "v2")])
def test_reject_invalid_resume(partial, monkeypatch, span, etag):
    path, part, state = partial
    result = response(b"def", 206, **{"Content-Range": span, "ETag": etag})
    monkeypatch.setattr(urllib.request, "urlopen", Mock(return_value=result))
    with pytest.raises(SystemExit, match="Inconsistent"):
        archive.download(URL, path)
    assert part.read_bytes() == b"abc" and state.exists() and not path.exists()


@pytest.mark.parametrize("kwargs", [{"expected": "0" * 64}, {"expected_size": 4}])
def test_no_commit_on_mismatch(partial, monkeypatch, kwargs):
    path, part, state = partial
    monkeypatch.setattr(urllib.request, "urlopen", Mock(return_value=response(b"media")))
    with pytest.raises(SystemExit, match="SHA-256 mismatch") as exc:
        archive.download(URL, path, **kwargs)
    assert exc.value.code and not path.exists() and part.exists() and not state.exists()


def test_download_without_length_uses_expected_size(tmp_path, monkeypatch):
    path = tmp_path / "camera.mkv"
    body = b"media"
    sha = hashlib.sha256(body).hexdigest()
    send = Mock(return_value=lengthless_response(body))
    monkeypatch.setattr(urllib.request, "urlopen", send)
    monkeypatch.setattr(archive, "probe", lambda *args: {"duration": 1})
    info = archive.download(URL, path, expected=sha, expected_size=len(body))
    headers = {k.lower(): v for k, v in send.call_args.args[0].header_items()}
    assert headers == {"accept-encoding": "identity"}
    assert path.read_bytes() == body
    assert info == {"bytes": len(body), "sha256": sha, "probe": {"duration": 1}}
    assert not path.with_name("camera.mkv.part").exists()
    assert not path.with_name("camera.mkv.part.json").exists()


def test_download_without_length_requires_expected_size(tmp_path, monkeypatch):
    path = tmp_path / "camera.mkv"
    monkeypatch.setattr(urllib.request, "urlopen", Mock(return_value=lengthless_response(b"media")))
    monkeypatch.setattr(archive, "probe", lambda *args: {"duration": 1})
    with pytest.raises(SystemExit, match="Missing Restream download length"):
        archive.download(URL, path)
    assert not path.exists()


def test_download_without_length_accepts_overestimated_expected_size(tmp_path, monkeypatch):
    path = tmp_path / "camera.mkv"
    body = b"media"
    sha = hashlib.sha256(body).hexdigest()
    monkeypatch.setattr(urllib.request, "urlopen", Mock(return_value=lengthless_response(body)))
    monkeypatch.setattr(archive, "probe", lambda *args: {"duration": 1})
    info = archive.download(URL, path, expected=sha, expected_size=len(body) + 1423)
    assert path.read_bytes() == body
    assert info["bytes"] == len(body) and info["sha256"] == sha
    assert not path.with_name("camera.mkv.part.json").exists()


def test_download_without_length_rejects_underestimated_size(tmp_path, monkeypatch):
    path = tmp_path / "camera.mkv"
    monkeypatch.setattr(urllib.request, "urlopen", Mock(return_value=lengthless_response(b"media")))
    monkeypatch.setattr(archive, "probe", lambda *args: {"duration": 1})
    with pytest.raises(SystemExit, match="Incomplete download or SHA-256 mismatch"):
        archive.download(URL, path, expected_size=4)
    assert not path.exists()


def test_download_without_length_still_requires_expected_sha256(tmp_path, monkeypatch):
    path = tmp_path / "camera.mkv"
    monkeypatch.setattr(urllib.request, "urlopen", Mock(return_value=lengthless_response(b"media")))
    monkeypatch.setattr(archive, "probe", lambda *args: {"duration": 1})
    with pytest.raises(SystemExit, match="Incomplete download or SHA-256 mismatch"):
        archive.download(URL, path, expected="0" * 64, expected_size=len(b"media") + 1423)
    assert not path.exists()


def test_download_without_etag_discards_stale_resume_state(tmp_path, monkeypatch):
    path = tmp_path / "camera.mkv"
    part = tmp_path / "camera.mkv.part"
    state = tmp_path / "camera.mkv.part.json"
    part.write_bytes(b"abc")
    archive.save(state, {"etag": "v1", "total": 6})
    monkeypatch.setattr(urllib.request, "urlopen",
                        Mock(return_value=lengthless_response(b"media")))
    monkeypatch.setattr(archive, "probe", lambda *args: {"duration": 1})
    monkeypatch.setattr(archive, "save", Mock(wraps=archive.save))
    archive.download(URL, path, expected_size=5)
    assert path.read_bytes() == b"media"
    assert not part.exists() and not state.exists()
    archive.save.assert_not_called()


def test_download_preserves_existing_master(tmp_path, monkeypatch):
    path = tmp_path / "video" / "episode.mp4"
    path.parent.mkdir()
    path.write_bytes(b"original")
    monkeypatch.setattr(urllib.request, "urlopen", Mock(return_value=response(b"replacement")))
    monkeypatch.setattr(archive, "probe", Mock(return_value={"duration": 1}))

    with pytest.raises(SystemExit) as exc:
        archive.download(URL, path)

    assert str(exc.value) == "Refusing to overwrite existing master episode.mp4"
    assert path.read_bytes() == b"original"
    assert not (path.parent / "episode.mp4.part").exists()
    assert not (path.parent / "episode.mp4.part.json").exists()


def test_refuse_non_https(tmp_path):
    with pytest.raises(SystemExit, match="non-HTTPS"):
        archive.download("http://example.invalid", tmp_path / "test.mkv")


def test_download_error_only_names_the_file(tmp_path, monkeypatch):
    url = URL + "?test=private-test-value"
    monkeypatch.setattr(urllib.request, "urlopen", Mock(side_effect=urllib.error.URLError(url)))
    with pytest.raises(SystemExit) as exc:
        archive.download(url, tmp_path / "camera.mkv")
    assert str(exc.value) == "Interrupted download of camera.mkv. Re-run acquire to resume."
    assert url not in "".join(traceback.format_exception(exc.type, exc.value, exc.tb))


@pytest.mark.parametrize("audio,kinds,duration,valid", [
    (True, ["audio"], "1", True), (True, ["audio", "video"], "1", False),
    (False, ["audio", "video"], "1", True), (False, ["audio"], "1", False),
    (False, ["video"], "1", False), (True, ["audio"], "0", False)])
def test_probe(tmp_path, monkeypatch, audio, kinds, duration, valid):
    data = {"streams": [{"codec_type": kind} for kind in kinds], "format": {"duration": duration}}
    monkeypatch.setattr(subprocess, "check_output", Mock(return_value=json.dumps(data)))
    if valid:
        assert archive.probe(tmp_path / "test", audio) == data
    else:
        with pytest.raises(SystemExit, match="Wrong streams or duration"):
            archive.probe(tmp_path / "test", audio)


@pytest.mark.parametrize("failure", ["scheme", "http", "network"])
def test_request_redacts_errors(monkeypatch, failure):
    marker = "private-test-value"
    url = ("http" if failure == "scheme" else "https") + "://example.invalid/" + marker
    error = (urllib.error.HTTPError(url, 403, marker, {}, io.BytesIO(url.encode()))
             if failure == "http" else urllib.error.URLError(url))
    monkeypatch.setattr(urllib.request, "urlopen", Mock(side_effect=error))
    with pytest.raises(RuntimeError) as exc:
        restream.request(url, token=marker)
    rendered = "".join(traceback.format_exception(exc.type, exc.value, exc.tb))
    assert marker not in rendered and url not in rendered


def test_oauth_and_transcript_modes(monkeypatch):
    authorize = Mock()
    monkeypatch.setattr(restream, "authorize", authorize)
    assert restream.main(["--authorize"]) == 0
    authorize.assert_called_once_with()
    monkeypatch.setattr(restream, "refresh_access_token", lambda: "test")
    monkeypatch.setattr(restream, "api_json", lambda *args: {"items": []})
    assert restream.main([]) == 2


def test_completed_transcript_is_saved_to_configured_directory(tmp_path, monkeypatch, capsys):
    transcript_dir = tmp_path / "transcripts" / "restream"
    monkeypatch.setattr(restream.settings, "RESTREAM_TRANSCRIPTS_DIR", transcript_dir)
    monkeypatch.setattr(restream, "refresh_access_token", lambda: "test")
    monkeypatch.setattr(restream, "api_json", Mock(side_effect=[
        {"items": [{"id": "event", "status": "finished"}]},
        {"transcriptions": [{"id": "transcript", "status": "Completed", "downloadUrl": URL}]},
    ]))
    monkeypatch.setattr(restream, "request", Mock(return_value=b"Transcript"))

    assert restream.main([]) == 0
    output = transcript_dir / "event-transcript.txt"
    assert output.read_bytes() == b"Transcript"
    assert f"Saved: {output}" in capsys.readouterr().out
