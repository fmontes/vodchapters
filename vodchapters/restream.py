#!/usr/bin/env python3
"""Restream OAuth and transcript API helpers.

Run `python -m vodchapters.restream` to check access, or add --authorize to grant it in a browser.
"""

from __future__ import annotations

import base64
import argparse
import json
import os
import secrets
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from .settings import DATA_DIR, ROOT

TOKEN_PATH = DATA_DIR / "restream_token.json"
TRANSCRIPT_DIR = DATA_DIR / "transcripts" / "restream"
API_ROOT = "https://api.restream.io"


def request(url: str, *, token: str | None = None, data: bytes | None = None,
            headers: dict[str, str] | None = None) -> bytes:
    request_headers = dict(headers or {})
    if token:
        request_headers["Authorization"] = f"Bearer {token}"
    if not url.startswith("https://"):
        # urllib would also open file:// and other schemes; only Restream's HTTPS API is expected.
        raise RuntimeError(f"Refusing a non-HTTPS Restream URL: {url[:60]}")
    req = urllib.request.Request(url, data=data, headers=request_headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as response:
            return response.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:500]
        raise RuntimeError(f"Restream returned HTTP {exc.code}: {detail}") from exc


def open_stream(url: str, timeout: int = 600):
    """Open an HTTPS URL for streaming reads, e.g. a presigned recording download.

    Presigned URLs already carry their own signature, so no token is sent with them.
    """
    if not url.startswith("https://"):
        raise RuntimeError("Refusing a non-HTTPS download URL")
    return urllib.request.urlopen(urllib.request.Request(url), timeout=timeout)


def save_token(payload: dict) -> None:
    TOKEN_PATH.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=".restream-token-", dir=TOKEN_PATH.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as file:
            json.dump(payload, file, indent=2)
            file.write("\n")
        os.replace(temp_name, TOKEN_PATH)
    except BaseException:
        Path(temp_name).unlink(missing_ok=True)
        raise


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
    print("Opening Restream authorization in your browser...")
    print(f"If it does not open, visit: {url}")
    print("Waiting for the OAuth callback; no credentials will be printed.")
    webbrowser.open(url)
    server.handle_request()
    server.server_close()
    if "code" not in result:
        raise RuntimeError("Restream authorization callback was rejected")
    exchange_authorization_code(result["code"])
    print(f"Authorization: OK; token saved securely at {TOKEN_PATH.relative_to(ROOT)}")


def api_json(path: str, token: str) -> dict:
    return json.loads(request(f"{API_ROOT}{path}", token=token))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--authorize", action="store_true")
    args = parser.parse_args()
    if args.authorize:
        authorize()
        return 0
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
            TRANSCRIPT_DIR.mkdir(parents=True, exist_ok=True)
            output = TRANSCRIPT_DIR / f"{event_id}-{transcription['id']}.txt"
            output.write_bytes(content)
            print(f"Transcript: OK; event={event_id}; title={event.get('title', '')!r}")
            print(f"Saved: {output.relative_to(ROOT)} ({len(content)} bytes)")
            return 0

    print("No completed transcript was available among the latest finished events.")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
