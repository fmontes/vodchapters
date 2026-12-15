"""Offline coverage for the Restream metadata commands."""

import json
from unittest.mock import Mock

import pytest

from vodchapters import restream

EVENT = "11111111-1111-1111-1111-111111111111"


@pytest.fixture(autouse=True)
def fake_oauth(monkeypatch):
    monkeypatch.setattr(restream, "refresh_access_token", lambda: "test-token")


def test_events_newest_first_with_utc_and_selected_fields(monkeypatch, capsys):
    api = Mock(return_value={"items": [
        dict(id="one", title="Old", status="finished", startedAt=1, secret="private"),
        dict(id="two", title="En vivo", status="active", startedAt=2, secret="private"),
    ]})
    monkeypatch.setattr(restream, "api_json", api)
    assert restream.main(["events", "--json", "--limit", "3"]) == 0
    api.assert_called_once_with("/v2/user/events/history?page=1&limit=3", "test-token")
    assert json.loads(capsys.readouterr().out) == [
        dict(id="two", title="En vivo", status="active", startedAt=2, startedAtIso="1970-01-01T00:00:02Z"),
        dict(id="one", title="Old", status="finished", startedAt=1, startedAtIso="1970-01-01T00:00:01Z"),
    ]
    assert restream.main(["events", "--text"]) == 0
    assert "1970-01-01T00:00:02Z\tactive\ttwo\tEn vivo" in capsys.readouterr().out


def test_recordings_defaults_to_safe_json(monkeypatch, capsys):
    request = Mock(return_value=json.dumps(dict(
        primaryVideos=[dict(fileName="wide.mp4", expiresAt=12, recordingIdentifier="private",
                            downloadUrl="https://example.invalid/?token=private")],
        secondaryVideos=[], audio=[dict(fileName="audio.m4a", expiresAt=14)],
    )).encode())
    monkeypatch.setattr(restream, "request", request)
    args = ["recordings", "--event-id", EVENT]
    assert restream.main(args) == 0
    request.assert_called_once_with(f"{restream.API_ROOT}/v2/user/events/{EVENT}/recordings", token="test-token")
    assert json.loads(capsys.readouterr().out) == dict(
        eventId=EVENT, primaryVideos=[dict(fileName="wide.mp4", expiresAt=12)],
        secondaryVideos=[], audio=[dict(fileName="audio.m4a", expiresAt=14)],
    )
    assert restream.main(args + ["--text"]) == 0
    assert "primaryVideos\twide.mp4\t12" in capsys.readouterr().out


@pytest.mark.parametrize("error, message", [
    (RuntimeError("Restream returned HTTP 404"), "Unknown Restream event"),
    (RuntimeError("https://example.invalid/?token=private"), "Restream recordings request failed"),
])
def test_recordings_reports_failure_without_response_body(monkeypatch, capsys, error, message):
    monkeypatch.setattr(restream, "api_json", Mock(side_effect=error))
    assert restream.main(["recordings", "--event-id", EVENT, "--json"]) == 2
    capture = capsys.readouterr()
    assert capture.out == ""
    assert message in capture.err
    assert "private" not in capture.err
