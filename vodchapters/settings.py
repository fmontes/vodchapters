"""Paths, constants, and the errors shared by every module."""

from __future__ import annotations

import os
import shlex
import sys
import warnings
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

# Google's client warns about the Python version on every run; keep stderr for real problems.
warnings.filterwarnings("ignore", category=FutureWarning, module=r"google\..*")

# The project folder: .env, the prompt, the schema, and data/ live beside the package.
ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")


def env_path(name: str, default: Path) -> Path:
    """A path setting; relative values are relative to the project, not the current directory."""
    value = Path(os.environ.get(name) or default).expanduser()
    return (value if value.is_absolute() else ROOT / value).resolve()


# How to invoke this tool again, valid from any directory; used in hints to the caller.
COMMAND = shlex.join([sys.executable, "-m", "vodchapters"])
DATA_DIR = env_path("CHAPTERS_DATA_DIR", ROOT / "data")
TRANSCRIPTS_DIR = DATA_DIR / "transcripts"
RESTREAM_TRANSCRIPTS_DIR = TRANSCRIPTS_DIR / "restream"
CHAPTERS_DIR = DATA_DIR / "chapters"
TEMP_DIR = DATA_DIR / "tmp"
STATE_DB = DATA_DIR / "state.sqlite3"
# Episode masters downloaded from Restream, kept outside git because they are large binaries.
RECORDINGS_DIR = env_path("RESTREAM_RECORDINGS_DIR", DATA_DIR / "recordings")
SCHEMA_PATH = ROOT / "chapter_schema.json"
PROMPT_PATH = env_path("CHAPTER_PROMPT_PATH", ROOT / "CHAPTER_PROMPT.md")
POT_PROVIDER_SERVER = env_path(
    "YTDLP_POT_PROVIDER_SERVER", ROOT / "vendor" / "bgutil-ytdlp-pot-provider" / "server")
CHAPTER_HEADING = "CHAPTERS"
MIN_CHAPTER_SECONDS = 10  # YouTube's documented minimum chapter length.
# Restream records pre-roll that is sometimes cut from the upload. A published video this
# much shorter than its transcript means every chapter would land late.
MAX_TRIM_GAP_SECONDS = 60

# Exit codes are part of the interface for unattended callers.
EXIT_OK = 0
EXIT_FAILED = 2   # At least one episode failed, or the run could not start.
EXIT_REAUTH = 3   # A person must run --auth.
EXIT_BLOCKED = 4  # Throttling, quota, or a transcript still being prepared; retry later.


class StopRun(Exception):
    """Infrastructure condition for which the whole run must stop."""


class DownloadBlocked(StopRun):
    pass


class ApiUnavailable(StopRun):
    pass


class ReauthRequired(StopRun):
    """The YouTube grant is gone; only an interactive `--auth` run can restore it."""


class EpisodeProblem(Exception):
    """An episode failure that knows what the caller should do next."""

    def __init__(self, message: str, next_action: str) -> None:
        super().__init__(message)
        self.next_action = next_action


class TranscriptPending(Exception):
    """Restream is still transcribing the recording; the transcript is minutes away."""


@dataclass(frozen=True)
class Video:
    video_id: str
    title: str
    timestamp: int
    url: str


def prepare_dirs() -> None:
    for path in (TRANSCRIPTS_DIR, RESTREAM_TRANSCRIPTS_DIR, CHAPTERS_DIR, TEMP_DIR):
        path.mkdir(parents=True, exist_ok=True)
