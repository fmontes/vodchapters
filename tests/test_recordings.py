"""Restream recording acquisition: the three API calls, the safety gates, and no leaks."""

import hashlib
import io
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from vodchapters import cli, recordings, settings

TOKEN = "access-token-DO-NOT-PRINT"
PRESIGNED = "https://s3.amazonaws.com/private/master.m4a?X-Amz-Signature=DO-NOT-PRINT"
EVENT = "c6644a9a-5c6e-444a-9d66-c5e2b9bfcec3"
OTHER = "11111111-2222-3333-4444-555555555555"
FILE_NAME = "audio-2026-11-17-00-00-22.m4a"
BODY = b"fake-m4a-bytes" * 1000
NOW = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)


def event_item(event_id=EVENT, title="Agentes de IA en vivo", started=1794873621):
    return {"id": event_id, "title": title, "status": "finished", "startedAt": started}


def wire(monkeypatch, *, items=None, audio=None, expires="2026-12-02T00:00:22.000Z"):
    calls = []

    def get_json(path, token):
        calls.append(("GET", path))
        assert token == TOKEN
        if path == recordings.HISTORY_PATH:
            return {"items": [event_item()] if items is None else items}
        if path.endswith("/recordings"):
            payload = {"audio": [{"fileName": FILE_NAME, "expiresAt": expires}]}
            return payload if audio is None else audio
        raise AssertionError(f"unexpected GET {path}")

    def post_json(path, token, body):
        calls.append(("POST", path, body))
        assert token == TOKEN
        return {"downloadUrl": PRESIGNED}

    class Stream(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.close()

    def open_stream(url, timeout=600):
        calls.append(("STREAM", url))
        assert url == PRESIGNED
        return Stream(BODY)

    monkeypatch.setattr(recordings, "_get_json", get_json)
    monkeypatch.setattr(recordings, "_post_json", post_json)
    monkeypatch.setattr(recordings.restream, "open_stream", open_stream)
    return calls


def test_acquire_uses_the_three_documented_api_calls(monkeypatch, tmp_path):
    calls = wire(monkeypatch)
    report = recordings.poll(out_dir=tmp_path, event_ids=[EVENT], token=TOKEN, now=NOW)

    assert [c[0] for c in calls] == ["GET", "GET", "POST", "STREAM"]
    assert calls[0] == ("GET", "/v2/user/events/history?page=1&limit=25")
    assert calls[1] == ("GET", f"/v2/user/events/{EVENT}/recordings")
    assert calls[2] == ("POST", f"/v2/user/events/{EVENT}/recordings/download-url", {"fileName": FILE_NAME})

    entry = report["acquired"][0]
    saved = Path(entry["path"])
    assert saved.parent == tmp_path and saved.name == f"1794873621-{FILE_NAME}"
    assert saved.read_bytes() == BODY
    assert entry["bytes"] == len(BODY) and entry["sha256"] == hashlib.sha256(BODY).hexdigest()
    assert entry["expires_at"] == "2026-12-02T00:00:22.000Z"
    assert entry["title"] == "Agentes de IA en vivo"


def test_ledger_never_stores_a_token_or_a_url(monkeypatch, tmp_path):
    wire(monkeypatch)
    recordings.poll(out_dir=tmp_path, event_ids=[EVENT], token=TOKEN, now=NOW)
    ledger = (tmp_path / recordings.LEDGER_NAME).read_text()
    assert TOKEN not in ledger and PRESIGNED not in ledger and "downloadUrl" not in ledger
    assert EVENT in ledger


def test_a_second_run_reuses_the_saved_master(monkeypatch, tmp_path):
    calls = wire(monkeypatch)
    recordings.poll(out_dir=tmp_path, event_ids=[EVENT], token=TOKEN, now=NOW)
    calls.clear()
    report = recordings.poll(out_dir=tmp_path, event_ids=[EVENT], token=TOKEN, now=NOW)
    assert report["present"] == [EVENT] and report["acquired"] == []
    assert [c[0] for c in calls] == ["GET", "GET"]  # no download-url and no transfer


def test_expired_and_missing_recordings_are_skipped_without_downloading(monkeypatch, tmp_path):
    calls = wire(monkeypatch, expires="2026-11-01T00:00:00.000Z")
    report = recordings.poll(out_dir=tmp_path, event_ids=[EVENT], token=TOKEN, now=NOW)
    assert report["expired"] == [EVENT] and report["acquired"] == []
    assert not [c for c in calls if c[0] in {"POST", "STREAM"}]

    no_audio = wire(monkeypatch, audio={"audio": []})
    no_audio.clear()
    report = recordings.poll(out_dir=tmp_path, event_ids=[EVENT], token=TOKEN, now=NOW)
    assert report["no_recording"] == [EVENT]


def test_events_outside_the_allowlist_are_never_downloaded(monkeypatch, tmp_path):
    items = [event_item(), event_item(OTHER, "Unrelated stream", 1794000000)]
    wire(monkeypatch, items=items)
    allowlist = tmp_path / "ocorres-events.txt"
    allowlist.write_text(f"# Ocorres only\n{EVENT}\n")
    allowed = recordings.resolve_allowlist([], allowlist)
    report = recordings.poll(out_dir=tmp_path, event_ids=allowed, token=TOKEN, now=NOW)
    assert allowed == [EVENT]
    assert [e["event_id"] for e in report["acquired"]] == [EVENT]
    assert not list(tmp_path.glob("*Unrelated*"))


def test_without_an_allowlist_nothing_is_acquired():
    with pytest.raises(recordings.NoAllowlist, match="--event-id"):
        recordings.resolve_allowlist([], None, environ={})
    with pytest.raises(recordings.RecordingError, match="not a Restream event ID"):
        recordings.resolve_allowlist(["../etc/passwd"], None, environ={})
    assert recordings.resolve_allowlist([], None, environ={"RESTREAM_RECORDINGS_EVENTS": EVENT}) == [EVENT]


def test_a_hostile_file_name_cannot_escape_the_output_folder(monkeypatch, tmp_path):
    wire(monkeypatch, audio={"audio": [{"fileName": "../../escape.m4a", "expiresAt": "2026-12-02T00:00:22.000Z"}]})
    report = recordings.poll(out_dir=tmp_path / "masters", event_ids=[EVENT], token=TOKEN, now=NOW)
    saved = Path(report["acquired"][0]["path"])
    assert saved == tmp_path / "masters" / f"1794873621-escape.m4a" and saved.is_file()


def test_ingest_command_receives_the_saved_master(monkeypatch, tmp_path):
    wire(monkeypatch)
    marker = tmp_path / "ingested.txt"
    script = tmp_path / "ingest.py"
    script.write_text(
        "import pathlib, sys\n"
        f"pathlib.Path({str(marker)!r}).write_text(sys.argv[-1])\n")
    report = recordings.poll(out_dir=tmp_path, event_ids=[EVENT], token=TOKEN, now=NOW,
                             ingest_command=[sys.executable, str(script)])
    assert report["failed"] == []
    assert marker.read_text() == report["acquired"][0]["path"]


def test_cli_prints_the_sha_but_never_the_token_or_the_url(monkeypatch, tmp_path, capsys):
    wire(monkeypatch)
    monkeypatch.setattr(cli.restream, "refresh_access_token", lambda: TOKEN)
    monkeypatch.setattr("sys.argv", ["vodchapters", "recordings", "--out", str(tmp_path),
                                     "--event-id", EVENT, "--json"])
    assert cli.main() == settings.EXIT_OK
    captured = capsys.readouterr()
    output = captured.out + captured.err
    report = json.loads(captured.out)
    assert report["ok"] is True and report["acquired"][0]["event_id"] == EVENT
    assert TOKEN not in output and PRESIGNED not in output and "Signature" not in output
    assert report["acquired"][0]["sha256"] in output


def test_cli_refuses_to_run_without_naming_events(monkeypatch, tmp_path, capsys):
    def must_not_run():
        pytest.fail("no network call may happen without an allowlist")

    monkeypatch.setattr(cli.restream, "refresh_access_token", must_not_run)
    monkeypatch.setattr("sys.argv", ["vodchapters", "recordings", "--out", str(tmp_path)])
    assert cli.main() == settings.EXIT_FAILED
    assert "--event-id" in capsys.readouterr().out


def test_dry_run_reports_without_downloading(monkeypatch, tmp_path, capsys):
    calls = wire(monkeypatch)
    monkeypatch.setattr(cli.restream, "refresh_access_token", lambda: TOKEN)
    monkeypatch.setattr("sys.argv", ["vodchapters", "recordings", "--out", str(tmp_path),
                                     "--event-id", EVENT, "--dry-run", "--json"])
    assert cli.main() == settings.EXIT_OK
    report = json.loads(capsys.readouterr().out)
    assert report["acquired"][0]["would_save"].endswith(f"1794873621-{FILE_NAME}")
    assert not [c for c in calls if c[0] in {"POST", "STREAM"}]
