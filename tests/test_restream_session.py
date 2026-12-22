"""Offline coverage for the Chrome-backed Restream web session."""

import hashlib
import json
import sqlite3
import subprocess
import time
import urllib.error

import pytest

from vodchapters import restream
from vodchapters import restream_archive as archive

EVENT = "11111111-1111-1111-1111-111111111111"
PASSWORD = "synthetic-keychain-password"
HOST = ".restream.io"
XRST = "ab%2Fcd+ef=="


def encrypt(plaintext: bytes, password: str = PASSWORD) -> bytes:
    """Produce the same ciphertext Chrome writes, using the same openssl call."""
    key = hashlib.pbkdf2_hmac("sha1", password.encode(), b"saltysalt", 1003, 16)
    return subprocess.run(
        ["openssl", "enc", "-aes-128-cbc", "-e", "-K", key.hex(), "-iv", (b" " * 16).hex()],
        input=plaintext, capture_output=True, check=True).stdout


def cookie_blob(value: str, host_key: str = HOST, prefixed: bool = False) -> bytes:
    plaintext = value.encode()
    if prefixed:
        plaintext = hashlib.sha256(host_key.encode()).digest() + plaintext
    return b"v10" + encrypt(plaintext)


def make_store(path, rows) -> None:
    path.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path / "Cookies")
    connection.execute("CREATE TABLE cookies (host_key TEXT, name TEXT, encrypted_value BLOB)")
    connection.executemany("INSERT INTO cookies VALUES (?, ?, ?)", rows)
    connection.commit()
    connection.close()


@pytest.fixture(autouse=True)
def fake_keychain(monkeypatch):
    monkeypatch.setattr(restream, "chrome_safe_storage_password", lambda: PASSWORD)


@pytest.fixture(autouse=True)
def isolated_session_cache(monkeypatch, tmp_path):
    # No test may read or write the real data/restream_web_session.json.
    monkeypatch.setattr(restream, "SESSION_PATH", tmp_path / "restream_web_session.json")


class Headers:
    def __init__(self, *set_cookies):
        self.set_cookies = list(set_cookies)

    def get_all(self, name):
        return self.set_cookies if name.lower() == "set-cookie" else []


class FakeResponse:
    def __init__(self, body, set_cookies=()):
        self.body = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.headers = Headers(*set_cookies)

    def read(self):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def dispatcher(calls, routes):
    def opener(request, timeout=None):
        calls.append((request.full_url, {name.lower(): value
                                         for name, value in request.header_items()}))
        for fragment, result in routes:
            if fragment in request.full_url:
                if isinstance(result, Exception):
                    raise result
                return result
        raise AssertionError(f"unexpected URL route {request.full_url}")

    return opener


def session_routes(token="down-token"):
    return [
        ("/v2/public/refresh/refreshAccessToken",
         FakeResponse(b"", ["accessToken=access-marker; Path=/; Secure",
                            "accessXsrfToken=access-xsrf-marker; Path=/"])),
        ("/v2/api/recordings/token", FakeResponse({"token": token})),
        ("/metadata", FakeResponse({"clients": []})),
        ("/studio-recordings", FakeResponse([{
            "user_id": 3885719, "event_id": EVENT, "suid": "studio-id",
            "timestamp": 1, "expires_at": 2}])),
    ]


@pytest.mark.parametrize("prefixed", [False, True])
def test_decrypt_chrome_value_reads_both_layouts(prefixed):
    blob = cookie_blob("refresh-value", prefixed=prefixed)
    assert restream.decrypt_chrome_value(blob, HOST, PASSWORD) == "refresh-value"


def test_decrypt_chrome_value_rejects_other_versions():
    with pytest.raises(ValueError, match="Unsupported Chrome cookie encryption version"):
        restream.decrypt_chrome_value(b"v20" + encrypt(b"value"), HOST, PASSWORD)


def test_chrome_cookies_decrypts_restream_rows_only(tmp_path):
    make_store(tmp_path, [
        (HOST, "refreshToken", cookie_blob("refresh-value")),
        (HOST, "refreshXsrfToken", cookie_blob(XRST, prefixed=True)),
        (".example.test", "otherHostToken", cookie_blob("other-value")),
        (HOST, "legacy", b"v00notdecryptable"),
    ])
    assert restream.chrome_cookies(profile=tmp_path) == {
        "refreshToken": "refresh-value", "refreshXsrfToken": XRST}


def test_chrome_cookies_requires_a_restream_session(tmp_path):
    make_store(tmp_path, [(HOST, "someOtherCookie", cookie_blob("value"))])
    with pytest.raises(RuntimeError) as caught:
        restream.chrome_cookies(profile=tmp_path)
    message = str(caught.value)
    assert "No Restream web session was found in Chrome" in message
    assert str(tmp_path) in message
    assert "Sign in once at https://restream.io" in message


def test_chrome_cookies_requires_a_chrome_profile(tmp_path):
    with pytest.raises(RuntimeError, match="No Restream web session was found in Chrome"):
        restream.chrome_cookies(profile=tmp_path / "missing")


def test_chrome_profile_dir_honours_override(monkeypatch, tmp_path):
    monkeypatch.setenv("VODCHAPTERS_CHROME_PROFILE", str(tmp_path))
    assert restream.chrome_profile_dir() == tmp_path


def test_web_session_headers_refresh_and_download(monkeypatch):
    calls = []
    monkeypatch.setattr(restream.urllib.request, "urlopen", dispatcher(calls, session_routes()))
    session = restream.WebSession({"refreshToken": "refresh-marker",
                                   "refreshXsrfToken": XRST})
    assert session.recordings() == [{
        "user_id": 3885719, "event_id": EVENT, "suid": "studio-id",
        "timestamp": 1, "expires_at": 2}]
    headers = calls[0][1]
    assert headers["x-xsrf-rtoken"] == XRST
    assert headers["cookie"] == f"refreshToken=refresh-marker; refreshXsrfToken={XRST}"
    assert "x-axsrf-token" not in headers
    assert headers["referer"] == "https://app.restream.io/video-storage/recordings"
    assert headers["origin"] == "https://app.restream.io"

    session.refresh()
    assert session.cookies["accessToken"] == "access-marker"
    assert session.cookies["accessXsrfToken"] == "access-xsrf-marker"
    assert session.token() == "down-token"
    assert calls[-1][1]["x-axsrf-token"] == "access-xsrf-marker"

    url = session.download_url("studio-id", "guest 1")
    assert url == ("https://streaming-recordings.restream.io/download/studio-recordings/"
                   "studio-id/guest%201.mkv?token=down-token")


def test_web_session_token_refreshes_once_when_missing(monkeypatch):
    calls = []
    monkeypatch.setattr(restream.urllib.request, "urlopen", dispatcher(calls, session_routes()))
    session = restream.WebSession({"refreshToken": "refresh-marker"})
    assert session.token() == "down-token"
    assert [url.split("?")[0] for url, _ in calls] == [
        f"{restream.WEB_ROOT}/v2/public/refresh/refreshAccessToken",
        f"{restream.WEB_ROOT}/v2/api/recordings/token",
    ]


def test_web_session_propagates_401(monkeypatch):
    calls = []
    error = urllib.error.HTTPError(f"{restream.STUDIO_ROOT}/studio-recordings", 401,
                                    "unauthorized", {}, None)
    monkeypatch.setattr(restream.urllib.request, "urlopen",
                        dispatcher(calls, [("/studio-recordings", error)]))
    with pytest.raises(urllib.error.HTTPError):
        restream.WebSession({"refreshToken": "refresh-marker",
                             "accessToken": "access-marker",
                             "accessXsrfToken": "access-xsrf-marker"}).recordings()


def test_access_scoped_requests_refresh_when_access_token_is_missing(monkeypatch):
    calls = []
    monkeypatch.setattr(restream.urllib.request, "urlopen", dispatcher(calls, session_routes()))
    session = restream.WebSession({"refreshToken": "refresh-marker",
                                   "refreshXsrfToken": XRST})
    session.recordings()
    session.metadata("studio-id")
    urls = [url.split("?")[0] for url, _ in calls]
    assert urls == [
        f"{restream.WEB_ROOT}/v2/public/refresh/refreshAccessToken",
        f"{restream.STUDIO_ROOT}/studio-recordings",
        f"{restream.STUDIO_ROOT}/studio-recordings/studio-id/metadata",
    ]
    for _, headers in calls[1:]:
        assert headers["x-axsrf-token"] == "access-xsrf-marker"
        assert "accessToken=access-marker" in headers["cookie"]


def test_missing_access_token_refreshes_at_most_once(monkeypatch):
    calls = []
    routes = [
        ("/v2/public/refresh/refreshAccessToken", FakeResponse(b"", [])),
        ("/v2/api/recordings/token", FakeResponse({"token": "down-token"})),
        ("/metadata", FakeResponse({"clients": []})),
        ("/studio-recordings", FakeResponse([])),
    ]
    monkeypatch.setattr(restream.urllib.request, "urlopen", dispatcher(calls, routes))
    session = restream.WebSession({"refreshToken": "refresh-marker"})
    session.recordings()
    session.metadata("studio-id")
    session.token()
    urls = [url.split("?")[0] for url, _ in calls]
    assert urls.count(f"{restream.WEB_ROOT}/v2/public/refresh/refreshAccessToken") == 1
    assert len(urls) == 4


def test_web_session_never_prints_cookies_or_tokens(monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(restream.urllib.request, "urlopen",
                        dispatcher(calls, session_routes(token="token-marker")))
    session = restream.WebSession({"refreshToken": "refresh-marker",
                                   "refreshXsrfToken": "xsrf-marker"})
    url = session.download_url("studio-id", "guest.mkv")
    assert "token-marker" in url
    out, err = capsys.readouterr()
    for marker in ("refresh-marker", "xsrf-marker", "access-marker",
                   "access-xsrf-marker", "token-marker"):
        assert marker not in out + err


def wire(monkeypatch, captured):
    def fake_acquire(args, *, camera_source=None):
        captured["camera_source"] = camera_source
        return 0

    monkeypatch.setattr(archive, "acquire", fake_acquire)


def test_main_always_passes_the_lazy_web_session(monkeypatch):
    captured = []
    monkeypatch.setattr(archive, "acquire",
                        lambda args, *, camera_source=None: captured.append(camera_source) or 0)

    assert restream.main(["acquire", "--event-id", EVENT, "--plan"]) == 0
    assert restream.main(["acquire", "--event-id", EVENT]) == 0
    assert len(captured) == 2
    assert all(isinstance(source, restream.WebSession) for source in captured)


def test_web_session_construction_is_lazy(monkeypatch):
    calls = []
    monkeypatch.setattr(restream, "chrome_cookies", lambda *args, **kwargs: calls.append(1) or {})
    session = restream.WebSession()
    assert calls == []
    assert session.cookies == {}
    assert calls == [1]


def test_plan_stays_offline_with_a_lazy_session(monkeypatch, tmp_path, capsys):
    def forbidden(*args, **kwargs):
        raise AssertionError("the plan path must not leave the process")

    monkeypatch.setattr(restream.urllib.request, "urlopen", forbidden)
    monkeypatch.setattr(restream, "chrome_cookies", forbidden)
    monkeypatch.setattr(restream, "chrome_safe_storage_password", forbidden)
    dest = tmp_path / "fresh"

    assert restream.main(["acquire", "--event-id", EVENT, "--plan",
                          "--dest", str(dest)]) == 0
    out = capsys.readouterr().out
    assert "Would discover and download split cameras from Restream" in out
    assert "manually" not in out
    assert not dest.exists()


def test_plan_lists_the_known_split_cameras(monkeypatch, tmp_path, capsys):
    def forbidden(*args, **kwargs):
        raise AssertionError("the plan path must not leave the process")

    monkeypatch.setattr(restream.urllib.request, "urlopen", forbidden)
    monkeypatch.setattr(restream, "chrome_cookies", forbidden)
    dest = tmp_path / "known"
    inventory = dest / ".state" / f"{EVENT}-cameras.json"
    inventory.parent.mkdir(parents=True)
    inventory.write_text(json.dumps(["angela-ocando"]))

    assert restream.main(["acquire", "--event-id", EVENT, "--plan",
                          "--dest", str(dest)]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert "Would download camera from Restream angela-ocando" in lines
    assert not any("manually" in line for line in lines)


def test_main_reports_a_session_error_without_a_traceback(monkeypatch, capsys):
    message = "No Restream web session was found in Chrome (profile: test). Sign in once."
    monkeypatch.setattr(archive, "acquire", lambda args, *, camera_source=None: (_ for _ in ()).throw(
        RuntimeError(message)))

    with pytest.raises(SystemExit) as caught:
        restream.main(["acquire", "--event-id", EVENT])
    assert str(caught.value) == message
    out, err = capsys.readouterr()
    assert "Traceback" not in out + err


def chrome_time(seconds):
    """Chrome stores cookie expiry as microseconds since 1601-01-01 UTC."""
    return int((seconds + 11644473600) * 1_000_000)


def make_store_with_expiry(path, rows):
    path.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path / "Cookies")
    connection.execute("CREATE TABLE cookies (host_key TEXT, name TEXT, "
                       "encrypted_value BLOB, expires_utc INTEGER)")
    connection.executemany("INSERT INTO cookies VALUES (?, ?, ?, ?)", rows)
    connection.commit()
    connection.close()


def write_cache(cookies=None, expires_at="fresh"):
    payload = {
        "cookies": cookies if cookies is not None else {
            "refreshToken": "refresh-marker", "refreshXsrfToken": XRST},
        "expires_at": time.time() + 86400 if expires_at == "fresh" else expires_at,
        "imported_at": int(time.time()),
    }
    restream.SESSION_PATH.write_text(json.dumps(payload))
    return restream.SESSION_PATH


def test_save_web_session_caches_only_session_cookies_at_0600():
    restream.save_web_session(
        {"refreshToken": "refresh-marker", "refreshXsrfToken": XRST,
         "accessToken": "access-marker"}, 1900000000)
    path = restream.SESSION_PATH
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    payload = json.loads(path.read_text())
    assert payload["cookies"] == {"refreshToken": "refresh-marker", "refreshXsrfToken": XRST}
    assert payload["expires_at"] == 1900000000


def test_web_session_falls_back_to_the_cache_when_the_keychain_is_denied(monkeypatch):
    def denied():
        raise RuntimeError("Could not read the Chrome Safe Storage key from the macOS Keychain.")

    monkeypatch.setattr(restream, "chrome_cookies", denied)
    write_cache()
    calls = []
    monkeypatch.setattr(restream.urllib.request, "urlopen", dispatcher(calls, session_routes()))
    session = restream.WebSession()
    assert session.recordings()[0]["suid"] == "studio-id"
    assert calls[0][1]["cookie"] == f"refreshToken=refresh-marker; refreshXsrfToken={XRST}"


def test_web_session_prefers_chrome_over_the_cache(monkeypatch):
    write_cache()
    monkeypatch.setattr(restream, "chrome_cookies",
                        lambda *args, **kwargs: {"refreshToken": "chrome-marker"})
    calls = []
    monkeypatch.setattr(restream.urllib.request, "urlopen", dispatcher(calls, session_routes()))
    restream.WebSession().refresh()
    assert calls[0][1]["cookie"] == "refreshToken=chrome-marker"


def test_web_session_names_the_import_command_when_the_cache_is_missing(monkeypatch):
    monkeypatch.setattr(restream, "chrome_cookies",
                        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("denied")))
    session = restream.WebSession()
    with pytest.raises(RuntimeError) as caught:
        session.recordings()
    message = str(caught.value)
    assert "No Restream web session cache" in message
    assert str(restream.SESSION_PATH) in message
    assert "web-session-cache" in message


def test_web_session_rejects_an_expired_cache(monkeypatch):
    monkeypatch.setattr(restream, "chrome_cookies",
                        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("denied")))
    write_cache(expires_at=time.time() - 60)
    with pytest.raises(RuntimeError) as caught:
        restream.WebSession().recordings()
    message = str(caught.value)
    assert "expired" in message
    assert "Sign in at restream.io" in message
    assert "web-session-cache" in message


def test_refresh_rotation_updates_the_cache(monkeypatch):
    monkeypatch.setattr(restream, "chrome_cookies",
                        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("denied")))
    write_cache()
    routes = [
        ("/v2/public/refresh/refreshAccessToken", FakeResponse(b"", [
            "refreshToken=rotated-marker; Path=/; Max-Age=2592000",
            "accessToken=access-marker; Path=/",
            "accessXsrfToken=access-xsrf-marker; Path=/"])),
        ("/studio-recordings", FakeResponse([])),
    ]
    calls = []
    monkeypatch.setattr(restream.urllib.request, "urlopen", dispatcher(calls, routes))
    restream.WebSession().recordings()
    payload = json.loads(restream.SESSION_PATH.read_text())
    assert payload["cookies"] == {"refreshToken": "rotated-marker",
                                  "refreshXsrfToken": XRST}
    assert "accessToken" not in payload["cookies"]
    assert payload["expires_at"] > time.time() + 86400
    assert oct(restream.SESSION_PATH.stat().st_mode & 0o777) == "0o600"


def test_refresh_does_not_write_a_cache_that_was_never_imported(monkeypatch):
    monkeypatch.setattr(restream, "chrome_cookies",
                        lambda *args, **kwargs: {"refreshToken": "refresh-marker"})
    routes = [("/v2/public/refresh/refreshAccessToken", FakeResponse(b"", [
        "refreshToken=rotated-marker; Path=/", "accessToken=access-marker; Path=/"])),
        ("/studio-recordings", FakeResponse([]))]
    calls = []
    monkeypatch.setattr(restream.urllib.request, "urlopen", dispatcher(calls, routes))
    restream.WebSession().recordings()
    assert not restream.SESSION_PATH.exists()


def test_cache_command_imports_and_prints_no_values(monkeypatch, capsys):
    expiry = time.time() + 86400
    monkeypatch.setattr(restream, "chrome_web_session",
                        lambda profile=None: ({"refreshToken": "refresh-marker",
                                               "refreshXsrfToken": "xsrf-marker"}, expiry))
    assert restream.main(["web-session-cache"]) == 0
    out, err = capsys.readouterr()
    assert "2 cookies (refreshToken, refreshXsrfToken)" in out
    assert "saved to" in out and "mode 0600" in out
    for marker in ("refresh-marker", "xsrf-marker"):
        assert marker not in out + err
    assert restream.cached_web_session()[0]["refreshToken"] == "refresh-marker"


def test_cache_status_reports_without_reading_chrome(monkeypatch, capsys):
    write_cache()
    monkeypatch.setattr(restream, "chrome_cookies",
                        lambda *args, **kwargs: pytest.fail("must not read Chrome"))
    monkeypatch.setattr(restream, "chrome_safe_storage_password",
                        lambda: pytest.fail("must not read the Keychain"))
    assert restream.main(["web-session-cache", "--status"]) == 0
    out = capsys.readouterr().out
    assert "2 cookies (refreshToken, refreshXsrfToken)" in out
    assert "refresh-marker" not in out


def test_cache_status_explains_a_missing_cache(capsys):
    assert restream.main(["web-session-cache", "--status"]) == 2
    err = capsys.readouterr().err
    assert "No Restream web session cache" in err
    assert "web-session-cache" in err


def test_chrome_web_session_keeps_the_earliest_expiry(tmp_path):
    soon, later = time.time() + 3600, time.time() + 7200
    make_store_with_expiry(tmp_path, [
        (HOST, "refreshToken", cookie_blob("refresh-value"), chrome_time(later)),
        (HOST, "refreshXsrfToken", cookie_blob(XRST), chrome_time(soon)),
        (HOST, "otherCookie", cookie_blob("other"), chrome_time(soon)),
    ])
    cookies, expires_at = restream.chrome_web_session(profile=tmp_path)
    assert set(cookies) == {"refreshToken", "refreshXsrfToken"}
    assert expires_at == pytest.approx(soon, abs=2)
