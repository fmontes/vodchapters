#!/usr/bin/env python3
"""Restream OAuth, transcripts and recording archive.

Run `python -m vodchapters.restream` to check access, or add --authorize to grant it.
"""

from __future__ import annotations

import argparse
import base64
import datetime
import hashlib
import json
import os
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from email.utils import parsedate_to_datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from . import settings

TOKEN_PATH = settings.DATA_DIR / "restream_token.json"
SESSION_PATH = settings.DATA_DIR / "restream_web_session.json"
# The long-lived cookies a background run needs to refresh its own access token.
WEB_SESSION_COOKIES = ("refreshToken", "refreshXsrfToken")
API_ROOT = "https://api.restream.io"
WEB_ROOT = "https://website-backend.restream.io"
STUDIO_ROOT = "https://streaming-recordings.restream.io"
CHROME_SAFE_STORAGE = ["security", "find-generic-password", "-w",
                       "-s", "Chrome Safe Storage", "-a", "Chrome"]
CHROME_USER_AGENT = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                     "AppleWebKit/537.36 (KHTML, like Gecko) "
                     "Chrome/131.0.0.0 Safari/537.36")


def request(url: str, *, token: str | None = None, data: bytes | None = None,
            headers: dict[str, str] | None = None) -> bytes:
    request_headers = dict(headers or {})
    if token:
        request_headers["Authorization"] = f"Bearer {token}"
    if not url.startswith("https://"):
        # urllib would also open file:// and other schemes; only Restream's HTTPS API is expected.
        raise RuntimeError("Refusing a non-HTTPS Restream URL")
    try:
        req = urllib.request.Request(url, data=data, headers=request_headers)
        with urllib.request.urlopen(req, timeout=30) as response:
            return response.read()
    except urllib.error.HTTPError as exc:
        # Both the response body and the original exception can echo credentials.
        raise RuntimeError(f"Restream returned HTTP {exc.code}") from None
    except Exception:
        raise RuntimeError("Restream request failed") from None


def _write_private_json(path: Path, payload: dict) -> None:
    """Write a 0600 JSON file atomically, next to the files it belongs with."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}-", dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as file:
            json.dump(payload, file, indent=2)
            file.write("\n")
        os.replace(temp_name, path)
    except BaseException:
        Path(temp_name).unlink(missing_ok=True)
        raise


def save_token(payload: dict) -> None:
    _write_private_json(TOKEN_PATH, payload)


def refresh_access_token() -> str:
    client_id = os.environ.get("RESTREAM_CLIENT_ID")
    client_secret = os.environ.get("RESTREAM_CLIENT_SECRET")
    if not client_id or not client_secret:
        raise RuntimeError("RESTREAM_CLIENT_ID and RESTREAM_CLIENT_SECRET are required")

    saved = json.loads(TOKEN_PATH.read_text()) if TOKEN_PATH.exists() else {}
    refresh_token = (saved.get("refresh_token") or saved.get("refreshToken")
                     or os.environ.get("RESTREAM_REFRESH_TOKEN"))
    if not refresh_token:
        raise RuntimeError("RESTREAM_REFRESH_TOKEN is required for the first run")

    basic = base64.b64encode(f"{client_id}:{client_secret}".encode()).decode()
    body = urllib.parse.urlencode({
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
    }).encode()
    payload = json.loads(request(
        f"{API_ROOT}/oauth/token",
        data=body,
        headers={
            "Authorization": f"Basic {basic}",
            "Content-Type": "application/x-www-form-urlencoded",
        },
    ))
    save_token(payload)
    access_token = payload.get("access_token") or payload.get("accessToken")
    if not access_token:
        raise RuntimeError("Restream token response did not contain an access token")
    return access_token


def exchange_authorization_code(code: str) -> None:
    client_id = os.environ.get("RESTREAM_CLIENT_ID")
    client_secret = os.environ.get("RESTREAM_CLIENT_SECRET")
    redirect_uri = os.environ.get("RESTREAM_REDIRECT_URI")
    if not client_id or not client_secret or not redirect_uri:
        raise RuntimeError(
            "RESTREAM_CLIENT_ID, RESTREAM_CLIENT_SECRET, and RESTREAM_REDIRECT_URI are required"
        )
    basic = base64.b64encode(f"{client_id}:{client_secret}".encode()).decode()
    body = urllib.parse.urlencode({
        "grant_type": "authorization_code",
        "redirect_uri": redirect_uri,
        "code": code,
    }).encode()
    payload = json.loads(request(
        f"{API_ROOT}/oauth/token",
        data=body,
        headers={
            "Authorization": f"Basic {basic}",
            "Content-Type": "application/x-www-form-urlencoded",
        },
    ))
    save_token(payload)


def authorize() -> None:
    client_id = os.environ.get("RESTREAM_CLIENT_ID")
    redirect_uri = os.environ.get("RESTREAM_REDIRECT_URI")
    if not client_id or not redirect_uri:
        raise RuntimeError("RESTREAM_CLIENT_ID and RESTREAM_REDIRECT_URI are required")
    redirect = urllib.parse.urlparse(redirect_uri)
    if redirect.hostname not in {"localhost", "127.0.0.1"} or not redirect.port:
        raise RuntimeError("The probe requires a localhost redirect URI with an explicit port")
    state = secrets.token_urlsafe(32)
    result: dict[str, str] = {}
    expected_path = redirect.path or "/"

    class CallbackHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            params = urllib.parse.parse_qs(parsed.query)
            if parsed.path != expected_path or params.get("state", [None])[0] != state:
                self.send_response(400)
                message = b"Invalid Restream OAuth callback."
            elif not params.get("code"):
                self.send_response(400)
                message = b"Restream authorization did not return a code."
            else:
                result["code"] = params["code"][0]
                self.send_response(200)
                message = b"Restream authorization received. You can close this tab."
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(message)))
            self.end_headers()
            self.wfile.write(message)

        def log_message(self, format: str, *args: object) -> None:
            return

    query = urllib.parse.urlencode({
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "state": state,
    })
    url = f"{API_ROOT}/login?{query}"
    server = HTTPServer((redirect.hostname, redirect.port), CallbackHandler)
    print(f"Open this Restream authorization URL: {url}", flush=True)
    print("Waiting for the OAuth callback.", flush=True)
    server.handle_request()
    server.server_close()
    if "code" not in result:
        raise RuntimeError("Restream authorization callback was rejected")
    exchange_authorization_code(result["code"])
    print(f"Authorization: OK; token saved securely at {TOKEN_PATH.relative_to(settings.ROOT)}")


def api_json(path: str, token: str) -> dict:
    return json.loads(request(f"{API_ROOT}{path}", token=token))


def chrome_profile_dir() -> Path:
    return Path(os.environ.get("VODCHAPTERS_CHROME_PROFILE") or
                Path.home() / "Library" / "Application Support" / "Google" / "Chrome" / "Default")


def chrome_safe_storage_password() -> str:
    """Read Chrome's cookie key from the login Keychain. The value is never logged."""
    try:
        result = subprocess.run(CHROME_SAFE_STORAGE, capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.SubprocessError):
        result = None
    if result is None or result.returncode != 0 or not result.stdout.strip():
        raise RuntimeError(
            "Could not read the Chrome Safe Storage key from the macOS Keychain. Choose "
            '\u201cAlways Allow\u201d when Chrome Safe Storage asks for approval, and run this '
            "from your logged-in GUI session (for example a launchd LaunchAgent under gui/$UID) "
            "rather than a background daemon, then rerun acquire.")
    return result.stdout.strip()


def decrypt_chrome_value(blob: bytes, host_key: str, password: str) -> str:
    """Decrypt a v10/v11 Chrome cookie. The derived key stays in this process."""
    if blob[:3] not in (b"v10", b"v11"):
        raise ValueError("Unsupported Chrome cookie encryption version")
    key = hashlib.pbkdf2_hmac("sha1", password.encode(), b"saltysalt", 1003, 16)
    iv = b" " * 16
    # The key is a session secret: it goes to openssl through argv, as the proven probe
    # does, and neither the argv nor the process output is ever printed.
    try:
        result = subprocess.run(
            ["openssl", "enc", "-aes-128-cbc", "-d", "-K", key.hex(), "-iv", iv.hex()],
            input=blob[3:], capture_output=True)
    except (OSError, subprocess.SubprocessError):
        raise RuntimeError("Could not decrypt the Chrome cookie") from None
    if result.returncode != 0 or not result.stdout:
        raise RuntimeError("Could not decrypt the Chrome cookie")
    decrypted = result.stdout
    pad = decrypted[-1]
    if 1 <= pad <= 16 and decrypted[-pad:] == bytes([pad]) * pad:
        decrypted = decrypted[:-pad]
    prefix = hashlib.sha256(host_key.encode()).digest()
    if decrypted.startswith(prefix):
        decrypted = decrypted[32:]
    return decrypted.decode("utf-8")


def chrome_expiry(expires_utc: int | None) -> int | None:
    """Chrome stores expiry as microseconds since 1601-01-01 UTC; 0 means a session cookie."""
    if not expires_utc or expires_utc <= 0:
        return None
    return int(expires_utc / 1_000_000 - 11644473600)


def _chrome_cookie_store(host_suffix: str, profile: Path | None) -> tuple[dict[str, str], dict[str, int]]:
    """Decrypt the matching cookies from a throwaway copy of Chrome's cookie store."""
    directory = Path(profile) if profile else chrome_profile_dir()
    source = directory / "Cookies"
    message = (f"No Restream web session was found in Chrome (profile: {directory}). "
               "Sign in once at https://restream.io in Chrome, then rerun acquire.")
    if not source.is_file():
        raise RuntimeError(message)
    workspace = tempfile.mkdtemp()
    os.chmod(workspace, 0o700)
    copy = Path(workspace) / "Cookies"
    cookies: dict[str, str] = {}
    expires: dict[str, int] = {}
    try:
        shutil.copyfile(source, copy)
        connection = sqlite3.connect("file:" + str(copy) + "?immutable=1", uri=True)
        try:
            # Older stores and the test fixture have no expires_utc column.
            columns = {row[1] for row in connection.execute("PRAGMA table_info(cookies)")}
            expiry = ", expires_utc" if "expires_utc" in columns else ""
            rows = connection.execute(
                "SELECT host_key, name, encrypted_value" + expiry + " FROM cookies WHERE host_key LIKE ?",
                (f"%{host_suffix}",))
            password = None
            for row in rows:
                host_key, name, encrypted = row[:3]
                try:
                    password = password or chrome_safe_storage_password()
                    cookies[name] = decrypt_chrome_value(encrypted, host_key, password)
                except (ValueError, UnicodeDecodeError):
                    continue
                if len(row) > 3:
                    moment = chrome_expiry(row[3])
                    if moment:
                        expires[name] = moment
        finally:
            connection.close()
    except sqlite3.Error:
        raise RuntimeError(message) from None
    finally:
        shutil.rmtree(workspace, ignore_errors=True)
    if "refreshToken" not in cookies:
        raise RuntimeError(message)
    return cookies, expires


def chrome_cookies(host_suffix: str = "restream.io", profile: Path | None = None) -> dict[str, str]:
    """Read and decrypt Restream cookies from a throwaway copy of Chrome's cookie store."""
    cookies, _ = _chrome_cookie_store(host_suffix, profile)
    return cookies


def chrome_web_session(profile: Path | None = None) -> tuple[dict[str, str], int | None]:
    """The long-lived Restream session cookies from Chrome, with their earliest expiry."""
    cookies, expires = _chrome_cookie_store("restream.io", profile)
    session = {name: cookies[name] for name in WEB_SESSION_COOKIES if name in cookies}
    if "refreshToken" not in session:
        raise RuntimeError("No Restream web session was found in Chrome.")
    known = [expires[name] for name in session if expires.get(name)]
    return session, (min(known) if known else None)


def _session_label() -> str:
    try:
        return str(SESSION_PATH.relative_to(settings.ROOT))
    except ValueError:
        return str(SESSION_PATH)


def format_expiry(expires_at: float | None) -> str:
    if not expires_at:
        return "unknown"
    return (datetime.datetime.fromtimestamp(expires_at, datetime.timezone.utc)
            .strftime("%Y-%m-%d %H:%M UTC"))


def cache_hint() -> str:
    return f"`{sys.executable} -m vodchapters.restream web-session-cache`"


def save_web_session(cookies: dict[str, str], expires_at: float | None) -> None:
    """Cache only the long-lived session cookies, never access tokens, in a 0600 file."""
    payload = {
        "cookies": {name: cookies[name] for name in WEB_SESSION_COOKIES if cookies.get(name)},
        "expires_at": expires_at,
        "imported_at": int(time.time()),
    }
    _write_private_json(SESSION_PATH, payload)


def cached_web_session() -> tuple[dict[str, str], float | None]:
    """Load the cache written by `web-session-cache`; every failure is one actionable line."""
    label = _session_label()
    cookies: dict[str, str] = {}
    expires_at = None
    try:
        payload = json.loads(SESSION_PATH.read_text())
        raw = payload.get("cookies") or {}
        cookies = {name: value for name, value in raw.items()
                   if name in WEB_SESSION_COOKIES and isinstance(value, str) and value}
        expires_at = payload.get("expires_at")
    except (OSError, ValueError, AttributeError):
        pass
    if not cookies.get("refreshToken"):
        raise RuntimeError(
            f"No Restream web session cache is available at {label}. The Keychain is not "
            "readable from a background session, so import the Chrome login once from a GUI "
            f"terminal (Terminal.app or Herdr): {cache_hint()}, then rerun.")
    if isinstance(expires_at, (int, float)) and expires_at < time.time():
        raise RuntimeError(
            f"The Restream web session cache at {label} expired on {format_expiry(expires_at)}. "
            "Sign in at restream.io in Chrome, then run "
            f"{cache_hint()} from a GUI terminal (Terminal.app or Herdr), and rerun.")
    if not isinstance(expires_at, (int, float)):
        expires_at = None
    return cookies, expires_at


def describe_web_session(cookies: dict[str, str], expires_at: float | None) -> str:
    """Names, count and expiry only; cookie values never reach the caller."""
    names = [name for name in WEB_SESSION_COOKIES if cookies.get(name)]
    return (f"Restream web session: {len(names)} cookies ({', '.join(names)}); "
            f"refresh token expires {format_expiry(expires_at)}")


def cookie_expiry(attributes: list[str]) -> float | None:
    """Read a Set-Cookie Max-Age or Expires attribute as a unix timestamp."""
    for attribute in attributes:
        name, _, value = attribute.partition("=")
        name, value = name.strip().lower(), value.strip()
        try:
            if name == "max-age":
                return time.time() + int(value)
            if name == "expires":
                return parsedate_to_datetime(value).timestamp()
        except (TypeError, ValueError):
            continue
    return None


class WebSession:
    """Restream website session backed by the Chrome login or its cron-safe cache."""

    WEB = WEB_ROOT
    SR = STUDIO_ROOT

    def __init__(self, cookies: dict[str, str] | None = None):
        # Chrome, the Keychain and the network are only touched on first use, so a --plan
        # run or a plain construction stays offline.
        self._cookies = None if cookies is None else dict(cookies)
        self._source = "given" if cookies is not None else None
        self._cache_expiry = None
        self._access_refresh_attempted = False

    @property
    def cookies(self) -> dict[str, str]:
        if self._cookies is None:
            try:
                self._cookies = chrome_cookies()
                self._source = "chrome"
            except RuntimeError:
                # A background session cannot read the login Keychain (rc 36); the cache
                # written once from a GUI terminal carries the same long-lived cookies.
                self._cookies, self._cache_expiry = cached_web_session()
                self._source = "cache"
        return self._cookies

    def _headers(self) -> dict[str, str]:
        headers = {
            "Cookie": "; ".join(f"{name}={value}" for name, value in self.cookies.items()),
            "User-Agent": CHROME_USER_AGENT,
            "Accept": "application/json, text/plain, */*",
            "Origin": "https://app.restream.io",
            "Referer": "https://app.restream.io/video-storage/recordings",
        }
        if self.cookies.get("refreshXsrfToken"):
            # The website sends these raw; percent-encoding them breaks the request.
            headers["x-xsrf-rtoken"] = self.cookies["refreshXsrfToken"]
        if self.cookies.get("accessXsrfToken"):
            headers["x-axsrf-token"] = self.cookies["accessXsrfToken"]
        return headers

    def _get(self, url: str):
        request_ = urllib.request.Request(url, headers=self._headers())
        with urllib.request.urlopen(request_, timeout=30) as response:
            return response.read(), response.headers

    def refresh(self) -> None:
        _, headers = self._get(f"{self.WEB}/v2/public/refresh/refreshAccessToken")
        rotated = False
        for line in headers.get_all("Set-Cookie") or []:
            parts = line.split(";")
            name, _, value = parts[0].partition("=")
            name, value = name.strip(), value.strip()
            if not value:
                continue
            if name in {"accessToken", "accessXsrfToken"}:
                self.cookies[name] = value
            elif name in WEB_SESSION_COOKIES:
                rotated = rotated or self.cookies.get(name) != value
                self.cookies[name] = value
                if name == "refreshToken":
                    self._cache_expiry = cookie_expiry(parts[1:]) or self._cache_expiry
        if rotated and (self._source == "cache" or SESSION_PATH.exists()):
            # The refresh token rotates; a stale cache would strand the next cron run.
            save_web_session(self.cookies, self._cache_expiry)

    def _ensure_access(self) -> None:
        if self.cookies.get("accessToken"):
            self._access_refresh_attempted = False
            return
        if self._access_refresh_attempted:
            return
        self._access_refresh_attempted = True
        self.refresh()

    def token(self) -> str:
        self._ensure_access()
        body, _ = self._get(f"{self.WEB}/v2/api/recordings/token")
        return json.loads(body)["token"]

    def recordings(self) -> list:
        self._ensure_access()
        body, _ = self._get(f"{self.SR}/studio-recordings")
        payload = json.loads(body)
        return payload if isinstance(payload, list) else payload.get("recordings", [])

    def metadata(self, suid: str) -> dict:
        self._ensure_access()
        body, _ = self._get(f"{self.SR}/studio-recordings/{urllib.parse.quote(suid, safe='')}/metadata")
        return json.loads(body)

    def download_url(self, suid: str, file_name: str) -> str:
        token = self.token()
        # Restream's studio download endpoint requires the .mkv suffix even when the
        # metadata fileName already ends in .mkv; omitting it returns HTTP 400.
        return (f"{self.SR}/download/studio-recordings/"
                f"{urllib.parse.quote(suid, safe='')}/{urllib.parse.quote(file_name, safe='')}.mkv"
                f"?token={urllib.parse.quote(token, safe='')}")


def check_transcripts() -> int:
    token = refresh_access_token()
    history = api_json("/v2/user/events/history?page=1&limit=25", token)
    events = [event for event in history.get("items", []) if event.get("status") == "finished"]
    print(f"OAuth refresh: OK; finished events inspected: {len(events)}")

    for event in events:
        event_id = event["id"]
        payload = api_json(f"/v2/user/events/{event_id}/recordings/transcriptions", token)
        for transcription in payload.get("transcriptions", []):
            if transcription.get("status") != "Completed" or not transcription.get("downloadUrl"):
                continue
            content = request(transcription["downloadUrl"])
            output = settings.RESTREAM_TRANSCRIPTS_DIR / f"{event_id}-{transcription['id']}.txt"
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_bytes(content)
            print(f"Transcript: OK; event={event_id}; title={event.get('title', '')!r}")
            print(f"Saved: {output} ({len(content)} bytes)")
            return 0

    print("No completed transcript was available among the latest finished events.")
    return 2


def read_events(limit: int) -> list[dict]:
    token = refresh_access_token()
    events = api_json(f"/v2/user/events/history?page=1&limit={limit}", token)["items"]
    result = []
    for event in events:
        started = event["startedAt"]
        iso = (datetime.datetime.fromtimestamp(started, datetime.timezone.utc)
               .isoformat().replace("+00:00", "Z")) if started is not None else None
        result.append(dict(id=event["id"], title=event["title"], status=event["status"],
                           startedAt=started, startedAtIso=iso))
    return sorted(result, key=lambda event: (event["startedAt"] is not None,
                                             event["startedAt"]), reverse=True)


def read_recordings(event_id: str) -> dict:
    token = refresh_access_token()
    payload = api_json(f"/v2/user/events/{event_id}/recordings", token)
    groups = ("primaryVideos", "secondaryVideos", "audio")
    if not isinstance(payload, dict) or not any(group in payload for group in groups):
        raise ValueError("Missing recording groups")
    return {"eventId": event_id, **{
        group: [dict(fileName=item["fileName"], expiresAt=item["expiresAt"])
                for item in payload.get(group, [])]
        for group in groups
    }}


def read_command(args) -> int:
    event_id = None
    if args.command == "recordings":
        try:
            event_id = str(uuid.UUID(args.event_id))
        except ValueError:
            print("Expected a Restream event UUID.", file=sys.stderr)
            return 2
    try:
        result = read_recordings(event_id) if event_id else read_events(args.limit)
    except Exception as exc:
        # API/transport errors can contain response bodies or signed URLs.
        if event_id and (getattr(exc, "code", None) == 404
                         or str(exc) == "Restream returned HTTP 404"):
            message = f"Unknown Restream event {event_id}."
        else:
            message = f"Restream {args.command} request failed; check OAuth and event availability."
        print(message, file=sys.stderr)
        return 2
    if not args.text:
        print(json.dumps(result, ensure_ascii=False))
    elif event_id:
        print(f"Event {event_id}")
        print("Kind\tFile\tExpires")
        for group in ("primaryVideos", "secondaryVideos", "audio"):
            for item in result[group]:
                print(f"{group}\t{item['fileName']}\t{item['expiresAt']}")
    else:
        print("Started (UTC)\tStatus\tEvent ID\tTitle")
        for event in result:
            print(f"{event['startedAtIso'] or '-'}\t{event['status']}\t{event['id']}\t{event['title']}")
    return 0


def web_session_command(args) -> int:
    """Import the long-lived Restream cookies from Chrome, or report the cache's state."""
    try:
        if args.status:
            cookies, expires_at = cached_web_session()
            print(f"{describe_web_session(cookies, expires_at)}; cache: {_session_label()}")
            return 0
        cookies, expires_at = chrome_web_session(args.profile)
        save_web_session(cookies, expires_at)
    except RuntimeError as error:
        print(str(error), file=sys.stderr)
        return 2
    print(f"{describe_web_session(cookies, expires_at)}; "
          f"saved to {_session_label()} (mode 0600)")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--authorize", action="store_true")
    commands = parser.add_subparsers(dest="command")
    events = commands.add_parser("events", help="List recent events newest first")
    events.add_argument("--limit", type=int, default=10)
    recordings = commands.add_parser("recordings", help="List an event's recording files")
    recordings.add_argument("--event-id", required=True)
    for command in (events, recordings):
        output = command.add_mutually_exclusive_group()
        output.add_argument("--json", dest="text", action="store_false", help="Emit JSON (default)")
        output.add_argument("--text", action="store_true", help="Print a readable table")
        command.set_defaults(text=False)
    session = commands.add_parser(
        "web-session-cache",
        help="Import the Chrome Restream session into a private cache for background runs")
    session.add_argument("--profile", type=Path, help="Chrome profile directory")
    session.add_argument("--status", action="store_true",
                         help="Show the cache without reading Chrome or the Keychain")
    acquire = commands.add_parser("acquire", help="Verify or restore event recordings and cameras")
    acquire.add_argument("--dest", type=Path, help="Archive directory")
    acquire.add_argument("--event-id", required=True)
    acquire.add_argument("--date")
    acquire.add_argument("--slug")
    acquire.add_argument("--plan", action="store_true", help="Preview offline without writing")
    args = parser.parse_args(argv)
    if args.authorize:
        if args.command:
            parser.error("--authorize must be used alone")
        authorize()
        return 0
    if not args.command:
        return check_transcripts()
    if args.command == "events" and args.limit < 1:
        events.error("--limit must be positive")
    if args.command == "web-session-cache":
        return web_session_command(args)
    if args.command in ("events", "recordings"):
        return read_command(args)

    from . import restream_archive
    try:
        return restream_archive.acquire(args, camera_source=WebSession())
    except RuntimeError as error:
        # The session is lazy: a missing Keychain item or Chrome login surfaces here.
        sys.exit(str(error))


if __name__ == "__main__":
    raise SystemExit(main())
