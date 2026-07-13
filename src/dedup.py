"""Deduplication helper for crawl-X.

Stores tweet/post IDs that have already been crawled in a local SQLite
database so that subsequent crawl runs can skip them.

Usage:
    from src.dedup import DedupDB

    db = DedupDB()                          # opens data/seen_ids.db
    db.is_seen("1234567890")                # -> True / False
    db.mark_seen(["111", "222"], query="openai lang:vi")
    print(db.count())                       # total unique IDs stored
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DEDUP_DB = ROOT / "data" / "seen_ids.db"

_DDL = """
CREATE TABLE IF NOT EXISTS seen_posts (
    id          TEXT PRIMARY KEY,
    query       TEXT,
    crawled_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_seen_posts_crawled_at ON seen_posts (crawled_at);
"""


class DedupDB:
    """Thread-safe SQLite-backed dedup store."""

    def __init__(self, db_path: Path = DEFAULT_DEDUP_DB) -> None:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self._db_path = db_path
        # check_same_thread=False: connection used from one thread at a time
        # via explicit lock inside callers.
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.executescript(_DDL)
        self._conn.commit()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def is_seen(self, tweet_id: str) -> bool:
        """Return True if *tweet_id* is already in the database."""
        cur = self._conn.execute(
            "SELECT 1 FROM seen_posts WHERE id = ? LIMIT 1", (tweet_id,)
        )
        return cur.fetchone() is not None

    def are_seen(self, tweet_ids: Iterable[str]) -> set[str]:
        """Return the subset of *tweet_ids* that are already stored."""
        ids = list(tweet_ids)
        if not ids:
            return set()
        placeholders = ",".join("?" * len(ids))
        cur = self._conn.execute(
            f"SELECT id FROM seen_posts WHERE id IN ({placeholders})", ids
        )
        return {row[0] for row in cur.fetchall()}

    def mark_seen(
        self,
        tweet_ids: Iterable[str],
        *,
        query: str = "",
    ) -> int:
        """Insert *tweet_ids* (ignoring duplicates). Returns count inserted."""
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        rows = [(tid, query, now) for tid in tweet_ids if tid]
        if not rows:
            return 0
        self._conn.executemany(
            "INSERT OR IGNORE INTO seen_posts (id, query, crawled_at) VALUES (?, ?, ?)",
            rows,
        )
        self._conn.commit()
        return len(rows)

    def count(self) -> int:
        """Total number of unique IDs stored."""
        cur = self._conn.execute("SELECT COUNT(*) FROM seen_posts")
        row = cur.fetchone()
        return row[0] if row else 0

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> "DedupDB":
        return self

    def __exit__(self, *args: object) -> None:
        self.close()
