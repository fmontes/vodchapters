"""Everything that talks to YouTube: channel listing, audio download, and the Data API."""

from __future__ import annotations

import random
import re
import time
from pathlib import Path
from typing import Any

from . import settings
from .settings import COMMAND, ApiUnavailable, DownloadBlocked, ReauthRequired, Video


def throttling_message(text: str) -> bool:
    value = text.lower()
    signals = (
        "429", "too many requests", "sign in to confirm you're not a bot",
        "confirm you’re not a bot", "bot challenge", "temporarily blocked",
        "http error 403", "the page needs to be reloaded",
    )
    return any(signal in value for signal in signals)


def fetch_videos(channel_url: str) -> list[Video]:
    from yt_dlp import YoutubeDL
    from yt_dlp.utils import DownloadError

    opts = {"quiet": True, "no_warnings": True, "extract_flat": "in_playlist", "skip_download": True}
    try:
        with YoutubeDL(opts) as ydl:
            info = ydl.extract_info(channel_url, download=False)
    except DownloadError as exc:
        if throttling_message(str(exc)):
            raise DownloadBlocked(f"YouTube blocked channel listing: {exc}") from exc
        raise RuntimeError(f"Could not list channel: {exc}") from exc
    entries = (info or {}).get("entries") or []
    videos: list[Video] = []
    for index, entry in enumerate(entries):
        if not entry or not entry.get("id"):
            continue
        # Channel stream tabs include scheduled and still-running broadcasts.
        # Only archived VODs are stable enough to download and update.
        if entry.get("live_status") in {"is_upcoming", "is_live", "post_live"}:
            continue
        raw_date = str(entry.get("upload_date") or "")
        date_sort = int(raw_date) if raw_date.isdigit() else 0
        timestamp = int(entry.get("timestamp") or entry.get("release_timestamp") or date_sort or 0)
        video_id = str(entry["id"])
        videos.append(Video(video_id, str(entry.get("title") or video_id), timestamp, f"https://youtu.be/{video_id}"))
    # Playlist position is a stable fallback; channel video tabs are normally newest-first.
    return sorted(videos, key=lambda v: v.timestamp, reverse=True) if any(v.timestamp for v in videos) else videos


def download_audio(video: Video, delay: tuple[float, float], should_sleep: bool) -> Path:
    from yt_dlp import YoutubeDL
    from yt_dlp.utils import DownloadError

    if should_sleep:
        wait = random.uniform(*delay)
        print(f"  Waiting {wait:.0f}s before next download")
        time.sleep(wait)
    template = str(settings.TEMP_DIR / f"{video.video_id}.%(ext)s")
    if not settings.POT_PROVIDER_SERVER.is_dir():
        raise RuntimeError(
            f"PO-token provider is missing at {settings.POT_PROVIDER_SERVER}; see README setup instructions"
        )
    opts = {
        "format": "worstaudio", "outtmpl": template,
        "noplaylist": True, "quiet": True, "no_warnings": True, "retries": 0,
        "fragment_retries": 0, "concurrent_fragment_downloads": 1,
        "extractor_args": {
            "youtubepot-bgutilscript": {"server_home": [str(settings.POT_PROVIDER_SERVER)]},
        },
        "postprocessors": [{"key": "FFmpegExtractAudio", "preferredcodec": "m4a"}],
    }
    try:
        with YoutubeDL(opts) as ydl:
            ydl.download([video.url])
    except DownloadError as exc:
        if throttling_message(str(exc)):
            raise DownloadBlocked(f"YouTube throttling/blocking: {exc}") from exc
        raise RuntimeError(f"audio download failed: {exc}") from exc
    output = existing_audio(video.video_id)
    if output is None:
        raise RuntimeError("yt-dlp reported success but no audio file was created")
    return output


def existing_audio(video_id: str) -> Path | None:
    """Return a finished download; yt-dlp's `.part` and `.ytdl` leftovers are not audio."""
    candidates = sorted(path for path in settings.TEMP_DIR.glob(f"{video_id}.*")
                        if path.is_file() and path.suffix not in (".part", ".ytdl"))
    return candidates[0] if candidates else None


def remove_audio(video_id: str) -> None:
    for path in settings.TEMP_DIR.glob(f"{video_id}.*"):
        path.unlink(missing_ok=True)


def parse_iso_duration(value: str) -> int:
    """Seconds in a YouTube `contentDetails.duration` such as PT1H2M3S; 0 when unreadable."""
    match = re.fullmatch(r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?", value or "")
    if not match:
        return 0
    days, hours, minutes, seconds = (int(part or 0) for part in match.groups())
    return days * 86400 + hours * 3600 + minutes * 60 + seconds


class YouTubeClient:
    def __init__(self, client_secret: Path, token: Path, interactive: bool = False) -> None:
        from googleapiclient.discovery import build

        from .auth import AuthRequired, load_credentials

        scopes = ["https://www.googleapis.com/auth/youtube"]
        try:
            # --auth always takes a fresh grant: a token issued while the consent screen was in
            # Testing keeps its 7-day expiry even after the app is published.
            # The account chooser is forced so the podcast's brand channel can be picked.
            creds = load_credentials(token, client_secret, scopes,
                                     interactive=interactive, force=interactive,
                                     prompt="select_account consent")
        except AuthRequired as exc:
            raise ReauthRequired(
                f"YouTube authorization needed ({exc}). A person must run: "
                f"{COMMAND} --auth"
            ) from exc
        except Exception as exc:
            raise ApiUnavailable(f"YouTube authentication failed: {exc}") from exc
        self.api = build("youtube", "v3", credentials=creds, cache_discovery=False)

    def ownership_problem(self, channel_id: str) -> str | None:
        """Explain why this grant cannot edit the channel's videos, or None when it can.

        `channels.list(mine=True)` is not a usable test: it names the account's default
        channel even when the grant also owns the podcast channel. `fileDetails` is only
        served to a video's owner, so reading it for the newest upload is.
        """
        if not channel_id:
            return None
        channels = self.api.channels().list(part="contentDetails", id=channel_id).execute()
        if not channels.get("items"):
            return f"YOUTUBE_CHANNEL_ID {channel_id} does not exist."
        uploads = channels["items"][0]["contentDetails"]["relatedPlaylists"]["uploads"]
        latest = self.api.playlistItems().list(
            part="contentDetails", playlistId=uploads, maxResults=1).execute().get("items", [])
        if not latest:
            return None
        video_id = latest[0]["contentDetails"]["videoId"]
        try:
            self.api.videos().list(part="fileDetails", id=video_id).execute()
        except Exception as exc:
            if "403" in str(exc) and "quota" not in str(exc).lower():
                return f"This grant does not own channel {channel_id} (video {video_id})."
            raise
        return None

    def metadata(self, video_ids: list[str]) -> dict[str, dict[str, Any]]:
        """Map each video ID to its `snippet` and published `duration` in seconds."""
        if not video_ids:
            return {}
        try:
            response = self.api.videos().list(
                part="snippet,contentDetails", id=",".join(video_ids)).execute()
        except Exception as exc:
            raise classify_api_error(exc) from exc
        return {item["id"]: {
            "snippet": item["snippet"],
            "duration": parse_iso_duration(item.get("contentDetails", {}).get("duration", "")),
        } for item in response.get("items", [])}

    def update_description(self, video_id: str, snippet: dict[str, Any], description: str) -> None:
        preserved = {key: snippet[key] for key in (
            "title", "categoryId", "tags", "defaultLanguage", "defaultAudioLanguage") if key in snippet}
        preserved["description"] = description
        try:
            self.api.videos().update(part="snippet", body={"id": video_id, "snippet": preserved}).execute()
        except Exception as exc:
            raise classify_api_error(exc) from exc


def classify_api_error(exc: Exception) -> Exception:
    text = str(exc).lower()
    grant_signals = ("unauthorized", "invalid credentials", "invalid_grant", "insufficient permission", "401")
    if any(signal in text for signal in grant_signals):
        return ReauthRequired(f"YouTube rejected the saved grant ({exc}). A person must run: {COMMAND} --auth")
    quota_signals = ("quotaexceeded", "dailylimitexceeded", "ratelimitexceeded", "rate limit")
    if any(signal in text for signal in quota_signals):
        return ApiUnavailable(f"YouTube API unavailable: {exc}")
    return RuntimeError(f"YouTube update failed: {exc}")
