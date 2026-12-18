"""SQLite storage layer: channels (with fetch freshness), posts (raw), date-indexed ranges."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Sequence

SCHEMA = """
CREATE TABLE IF NOT EXISTS channels (
    tg_id           INTEGER PRIMARY KEY,          -- Telegram channel/chat id
    username        TEXT,                         -- bare username, NULL for private chats
    title           TEXT,
    added_at        TEXT NOT NULL DEFAULT (datetime('now')),
    last_fetched_at TEXT                          -- ISO-8601 UTC of the most recent successful fetch
);
CREATE INDEX IF NOT EXISTS idx_channels_username ON channels(username);

CREATE TABLE IF NOT EXISTS posts (
    id            INTEGER PRIMARY KEY,
    channel_tg_id INTEGER NOT NULL REFERENCES channels(tg_id) ON DELETE CASCADE,
    message_id    INTEGER NOT NULL,
    date          TEXT NOT NULL,            -- ISO-8601 UTC timestamp
    text          TEXT NOT NULL DEFAULT '', -- post text or media caption
    raw_json      TEXT,                     -- full Telegram payload, for future use
    UNIQUE(channel_tg_id, message_id)
);
CREATE INDEX IF NOT EXISTS idx_posts_channel_date ON posts(channel_tg_id, date);

-- The old digest_state (watermark) table was removed when summarize() moved to
-- time-period selection; existing databases may still contain it as a harmless orphan.
"""


def _migrate(conn: sqlite3.Connection) -> None:
    """Additive migrations for databases created by older versions."""
    cols = {row["name"] for row in conn.execute("PRAGMA table_info(channels)")}
    if "last_fetched_at" not in cols:
        conn.execute("ALTER TABLE channels ADD COLUMN last_fetched_at TEXT")


def open_db(path: str | Path) -> sqlite3.Connection:
    path = Path(path)
    if path.parent and str(path.parent) != ".":
        path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA)
    _migrate(conn)
    return conn


class Store:
    """Thin wrapper around the SQLite connection. Usable as a context manager."""

    def __init__(self, path: str | Path):
        self._conn = open_db(path)

    @property
    def conn(self) -> sqlite3.Connection:
        return self._conn

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    # -- channels ---------------------------------------------------------------

    def add_channel(self, tg_id: int, username: str | None, title: str | None) -> None:
        self._conn.execute(
            """
            INSERT INTO channels (tg_id, username, title) VALUES (?, ?, ?)
            ON CONFLICT(tg_id) DO UPDATE SET
                username = excluded.username,
                title    = COALESCE(excluded.title, channels.title)
            """,
            (tg_id, username or None, title or None),
        )
        self._conn.commit()

    def touch_fetched(self, tg_id: int, when_iso: str) -> None:
        """Record the time of a successful fetch (even if nothing new arrived)."""
        self._conn.execute(
            "UPDATE channels SET last_fetched_at = ? WHERE tg_id = ?",
            (when_iso, tg_id),
        )
        self._conn.commit()

    def list_channels(self) -> list[sqlite3.Row]:
        return self._conn.execute(
            """
            SELECT c.tg_id,
                   c.username,
                   c.title,
                   COUNT(p.id)  AS post_count,
                   MAX(p.date)  AS latest_post,
                   c.last_fetched_at
            FROM channels c
            LEFT JOIN posts p ON p.channel_tg_id = c.tg_id
            GROUP BY c.tg_id
            ORDER BY COALESCE(c.title, c.username), c.tg_id
            """
        ).fetchall()

    def remove_channel(self, tg_id: int) -> bool:
        """Delete a channel row; its posts go with it via FK cascade (foreign_keys = ON).

        Returns True if the channel existed.
        """
        cur = self._conn.execute("DELETE FROM channels WHERE tg_id = ?", (tg_id,))
        self._conn.commit()
        return cur.rowcount > 0

    # -- posts ------------------------------------------------------------------

    def max_message_id(self, tg_id: int) -> int:
        row = self._conn.execute(
            "SELECT COALESCE(MAX(message_id), 0) AS m FROM posts WHERE channel_tg_id = ?",
            (tg_id,),
        ).fetchone()
        return int(row["m"])

    def insert_posts(self, tg_id: int, items: Sequence[tuple[int, str, str, str | None]]) -> int:
        """Insert (message_id, date_iso, text, raw_json) tuples; skip duplicates.

        Returns the number of rows actually inserted.
        """
        before = self._conn.total_changes
        self._conn.executemany(
            "INSERT OR IGNORE INTO posts (channel_tg_id, message_id, date, text, raw_json) "
            "VALUES (?, ?, ?, ?, ?)",
            [(tg_id, mid, date_iso, text, raw) for mid, date_iso, text, raw in items],
        )
        self._conn.commit()
        return self._conn.total_changes - before

    def posts_in_range(self, tg_id: int, start_iso: str, end_iso: str) -> list[sqlite3.Row]:
        """Posts with start_iso <= date < end_iso (UTC ISO strings), oldest first."""
        return self._conn.execute(
            "SELECT message_id, date, text FROM posts "
            "WHERE channel_tg_id = ? AND date >= ? AND date < ? ORDER BY message_id",
            (tg_id, start_iso, end_iso),
        ).fetchall()

    def channel_posts(self, tg_id: int) -> list[sqlite3.Row]:
        """Every stored post of one channel, oldest first — the `view` command's source."""
        return self._conn.execute(
            "SELECT message_id, date, text FROM posts "
            "WHERE channel_tg_id = ? ORDER BY message_id",
            (tg_id,),
        ).fetchall()
