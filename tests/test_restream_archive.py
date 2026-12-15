"""Offline coverage for the Restream CLI, recording archive and private browser bridge."""

import hashlib
import io
import json
import os
import subprocess
import traceback
import urllib.error
import urllib.request
from unittest.mock import Mock

import pytest

from vodchapters import restream
from vodchapters import restream_archive as archive

EVENT = "11111111-1111-1111-1111-111111111111"
COMMAND = ["acquire", "--event-id", EVENT]
URL = "https://example.invalid/media"
TRACKS = [{"participant": "Aníbal Rojas", "url": URL}, {"participant": "Angela Ocando", "url": URL + "2"}]


def forbidden(*args, **kwargs):
    pytest.fail("unexpected external call or write")


@pytest.fixture(autouse=True)
def offline(tmp_path, monkeypatch):
    monkeypatch.setenv("VODCHAPTERS_RESTREAM_DEST", str(tmp_path))
    monkeypatch.setattr(urllib.request, "urlopen", forbidden)
    monkeypatch.setattr(restream, "refresh_access_token", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)


def response(body, status=200, **headers):
    result = io.BytesIO(body)
    result.status = status
    result.headers = {"Content-Length": str(len(body)), **headers}
    return result


@pytest.fixture
def media(monkeypatch):
    recordings = {prop: [dict(fileName=key + (".m4a" if key == "audio" else ".mp4"), expiresAt=99)]
                  for key, prop in archive.ROLES.items()}
    target = dict(id=EVENT, title="Una charla... técnica", startedAt=42)
    monkeypatch.setattr(restream, "refresh_access_token", lambda: "test")
    monkeypatch.setattr(restream, "api_json", lambda path, token:
                        recordings if path.endswith("/recordings") else {"items": [target]})
    monkeypatch.setattr(restream, "request", lambda *a, **kw: json.dumps({"downloadUrl": URL}))
    monkeypatch.setattr(archive, "collect_tracks", lambda *args: TRACKS)
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **kw: response(b"media"))
    monkeypatch.setattr(archive, "probe", lambda *args: {"duration": 60})
    return recordings


def test_acquire_and_offline_recheck(media, tmp_path, monkeypatch, capsys):
    assert archive.slugify("  Ángela...  OcaNdo ") == "angela-ocando"
    assert restream.main(COMMAND) == 0
    camera = tmp_path / "restream-split/una-charla-tecnica--anibal-rojas--camera.mkv"
    assert camera.read_bytes() == b"media"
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
    monkeypatch.setattr(archive, "collect_tracks", forbidden)
    monkeypatch.setattr(archive, "save", forbidden)
    monkeypatch.setattr(urllib.request, "urlopen", forbidden)
    capsys.readouterr()
    assert restream.main(COMMAND) == 0
    assert capsys.readouterr().out.count("Verified ") == 5
    assert manifest.read_bytes() == original
    camera.write_bytes(b"other")
    with pytest.raises(SystemExit, match="SHA-256/size mismatch"):
        restream.main(COMMAND)


def test_plan_and_verify_legacy_duplicates(media, tmp_path, monkeypatch, capsys):
    restream.main(COMMAND + ["--slug", "short"])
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
    monkeypatch.setattr(archive, "collect_tracks", forbidden)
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
    assert len(lines) == 4 and all(line.startswith("Would download ") for line in lines)
    assert not dest.exists()


def test_restore_missing_recording_preserves_manifest(tmp_path, media, monkeypatch):
    assert restream.main(COMMAND) == 0
    manifest = tmp_path / "masters.json"
    original = manifest.read_bytes()
    path = next((tmp_path / "video").glob("*-primary.mp4"))
    path.unlink()
    monkeypatch.setattr(archive, "collect_tracks", forbidden)
    save = Mock(wraps=archive.save)
    monkeypatch.setattr(archive, "save", save)
    assert restream.main(COMMAND) == 0
    assert path.read_bytes() == b"media"
    assert manifest.read_bytes() == original
    assert all(call.args[0] != manifest for call in save.call_args_list)


def test_import_camera_without_browser(tmp_path, media, monkeypatch, capsys):
    media.pop("secondaryVideos")
    path = tmp_path / "restream-split/talk--guest--camera.mkv"
    path.parent.mkdir()
    path.write_bytes(b"camera")
    monkeypatch.setattr(archive, "collect_tracks", forbidden)
    command = COMMAND + ["--slug", "talk"]
    assert restream.main(command + ["--plan"]) == 0
    assert f"Would import {path.name}" in capsys.readouterr().out
    assert restream.main(command) == 0
    monkeypatch.setattr(archive, "recording_api", forbidden)
    assert restream.main(command) == 0


@pytest.mark.parametrize("names", [["Aníbal", "anibal."], ["..."], [""]])
def test_invalid_participants(media, monkeypatch, names):
    monkeypatch.setattr(archive, "collect_tracks", lambda *args: [
        {"participant": name, "url": URL} for name in names])
    with pytest.raises(SystemExit, match="Duplicate or empty"):
        restream.main(COMMAND)


def test_interrupted_cameras_require_full_inventory(tmp_path, media, monkeypatch):
    inventory = tmp_path / ".state" / f"{EVENT}-cameras.json"

    def fetch(request, **kwargs):
        if request.full_url == URL + "2":
            assert json.loads(inventory.read_text()) == ["angela-ocando", "anibal-rojas"]
            raise OSError
        return response(b"media")

    monkeypatch.setattr(urllib.request, "urlopen", fetch)
    with pytest.raises(SystemExit, match="Interrupted"):
        restream.main(COMMAND)
    assert len(list((tmp_path / "restream-split").glob("*.mkv"))) == 1
    monkeypatch.setattr(archive, "recording_api", forbidden)
    monkeypatch.setattr(archive, "collect_tracks", lambda *args: [])
    with pytest.raises(SystemExit, match="Restream Storage -> Recordings -> Download -> Split video tracks"
                                        ".*restream-split/una-charla-tecnica--<participant>--camera.mkv"):
        restream.main(COMMAND)


def test_missing_camera_and_wrong_replacement(tmp_path, media, monkeypatch):
    restream.main(COMMAND)
    path = next((tmp_path / "restream-split").glob("*.mkv"))
    path.unlink()
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **kw: response(b"other"))
    with pytest.raises(SystemExit, match="SHA-256 mismatch"):
        restream.main(COMMAND)
    assert not path.exists()
    monkeypatch.setattr(archive, "collect_tracks", lambda *args: [])
    with pytest.raises(SystemExit, match="Split video tracks"):
        restream.main(COMMAND)
    path.write_bytes(b"other")
    with pytest.raises(SystemExit, match="Archive SHA-256/size mismatch"):
        restream.main(COMMAND)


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


@pytest.mark.parametrize("kwargs", [{"expected": "0" * 64}, {"expected_size": 100}])
def test_no_commit_on_mismatch(partial, monkeypatch, kwargs):
    path, part, state = partial
    monkeypatch.setattr(urllib.request, "urlopen", Mock(return_value=response(b"media")))
    with pytest.raises(SystemExit, match="SHA-256 mismatch") as exc:
        archive.download(URL, path, **kwargs)
    assert exc.value.code and not path.exists() and part.exists() and state.exists()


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
    monkeypatch.setattr(urllib.request, "urlopen", Mock(side_effect=urllib.error.URLError(URL)))
    with pytest.raises(SystemExit) as exc:
        archive.download(URL, tmp_path / "camera.mkv")
    assert str(exc.value) == "Interrupted download of camera.mkv. Re-run acquire to resume."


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


def test_private_browser_pipe(tmp_path, monkeypatch, capsys):
    profile = tmp_path / ".restream-browser"
    profile.mkdir(mode=0o755)

    def launch(command, *, stdout, stderr, pass_fds, env):
        assert stdout == stderr == subprocess.DEVNULL
        fd, = pass_fds
        assert fd == int(env["VODCHAPTERS_PIPE"])
        assert command[-3:] == [profile, EVENT, "Title"]
        os.write(fd, json.dumps(TRACKS).encode())
        return MockProcess()

    class MockProcess:
        returncode = 0

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

    monkeypatch.setattr(subprocess, "Popen", launch)
    assert archive.collect_tracks(tmp_path, EVENT, "Title") == TRACKS
    assert profile.stat().st_mode & 0o777 == 0o700
    assert capsys.readouterr() == ("", "")
    monkeypatch.setattr(subprocess, "Popen", Mock(side_effect=FileNotFoundError))
    assert archive.collect_tracks(tmp_path, EVENT, "Title") == []


def test_existing_modes_and_login(monkeypatch, tmp_path):
    authorize = Mock()
    monkeypatch.setattr(restream, "authorize", authorize)
    assert restream.main(["--authorize"]) == 0
    authorize.assert_called_once_with()
    monkeypatch.setattr(restream, "refresh_access_token", lambda: "test")
    monkeypatch.setattr(restream, "api_json", lambda *args: {"items": []})
    assert restream.main([]) == 2
    browser = Mock()
    monkeypatch.setattr(archive, "_browser", browser)
    assert restream.main(["login", "--dest", str(tmp_path / "other")]) == 0
    browser.assert_called_once_with((tmp_path / "other").resolve())
