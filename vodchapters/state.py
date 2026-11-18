"""Per-episode progress, durable after every stage."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from .settings import Video


# Only outcomes are stored. How far an unfinished episode has got is read from its files:
# a transcript or chapters file that exists is reused.
STATUSES = ("pending", "completed", "failed", "blocked")


class State:
    def __init__(self, path: Path, readonly: bool = False) -> None:
        if readonly:
            # No schema changes and no writes: used by commands that only report.
            self.db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            self.db.row_factory = sqlite3.Row
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.execute(
            """CREATE TABLE IF NOT EXISTS episodes (
                video_id TEXT PRIMARY KEY,
                title TEXT,
                published_at INTEGER,
                status TEXT NOT NULL DEFAULT 'pending',
                last_stage TEXT NOT NULL DEFAULT 'pending',
                error TEXT,
                updated_at TEXT NOT NULL
            )"""
        )
        self.db.commit()

    def upsert_video(self, video: Video) -> None:
        self.db.execute(
            """INSERT INTO episodes(video_id,title,published_at,status,last_stage,error,updated_at)
               VALUES(?,?,?,'pending','pending',NULL,?)
               ON CONFLICT(video_id) DO UPDATE SET title=excluded.title,
                 published_at=excluded.published_at""",
            (video.video_id, video.title, video.timestamp, now()),
        )

    def save(self, video_id: str, status: str, stage: str, error: str | None = None) -> None:
        """Record where an episode stands: `status` is one of STATUSES, `stage` the pipeline
        stage it had reached (transcript, chapters, publish), which for a failure is where it broke."""
        if status not in STATUSES:
            raise ValueError(f"unknown status {status!r}")
        self.db.execute(
            "UPDATE episodes SET status=?,last_stage=?,error=?,updated_at=? WHERE video_id=?",
            (status, stage, error, now(), video_id),
        )
        self.db.commit()  # Deliberately durable after every episode.

    def status(self, video_id: str) -> str:
        row = self.db.execute("SELECT status FROM episodes WHERE video_id=?", (video_id,)).fetchone()
        return str(row[0]) if row else "pending"

    def stored(self, video_id: str) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM episodes WHERE video_id=?", (video_id,)).fetchone()

    def rows(self) -> list[sqlite3.Row]:
        return self.db.execute(
            "SELECT * FROM episodes ORDER BY published_at DESC, updated_at DESC").fetchall()

    def commit_discovery(self) -> None:
        self.db.commit()

    def close(self) -> None:
        self.db.close()


def now() -> str:
    return datetime.now(timezone.utc).isoformat()
