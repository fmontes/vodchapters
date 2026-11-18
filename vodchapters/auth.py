"""Google OAuth for the YouTube scripts: refresh silently, never open a browser unasked."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Sequence


class AuthRequired(Exception):
    """The saved token cannot be refreshed; a person has to grant access in a browser."""


def save_token(token: Path, creds) -> None:
    # Create the file private from the start instead of narrowing it after the write.
    with os.fdopen(os.open(token, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as file:
        file.write(creds.to_json())
    os.chmod(token, 0o600)  # An older, wider file keeps its mode through O_TRUNC.


def load_credentials(
    token: Path,
    client_secret: Path,
    scopes: Sequence[str],
    *,
    interactive: bool = False,
    force: bool = False,
    prompt: str | None = None,
    timeout_seconds: int = 300,
):
    """Return valid credentials, refreshing the saved token when possible.

    Only `interactive=True` may start the browser grant. Otherwise a dead token raises
    AuthRequired at once, so an unattended run fails in a second rather than waiting on a
    localhost callback nobody will answer. Network errors during refresh propagate unchanged:
    they do not mean the grant is gone.
    """
    from google.auth.exceptions import RefreshError
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    creds = None
    if token.exists() and not force:
        try:
            creds = Credentials.from_authorized_user_file(token, list(scopes))
        except ValueError:
            creds = None  # Unreadable or incomplete token file: treat as no grant.
    if creds and not creds.valid and creds.refresh_token:
        try:
            creds.refresh(Request())
            save_token(token, creds)
        except RefreshError:
            creds = None  # Revoked or expired grant.
    if creds and creds.valid:
        return creds
    if not interactive:
        raise AuthRequired(f"{token.name} is missing, expired, or revoked")

    from google_auth_oauthlib.flow import InstalledAppFlow

    if not client_secret.exists():
        raise FileNotFoundError(f"Missing OAuth client secret: {client_secret}")
    flow = InstalledAppFlow.from_client_secrets_file(str(client_secret), list(scopes))
    kwargs = {"prompt": prompt} if prompt else {}
    creds = flow.run_local_server(port=0, timeout_seconds=timeout_seconds, **kwargs)
    save_token(token, creds)
    return creds
