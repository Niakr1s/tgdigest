"""SQLite storage layer: channels, posts (raw), and per-channel digest watermarks."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Sequence

SCHEMA = """
CREATE TABLE IF NOT EXISTS channels (
    tg_id     INTEGER PRIMARY KEY,          -- Telegram channel/chat id
    username  TEXT,                         -- bare username, NULL for private chats
    title     TEXT,
    added_at  TEXT NOT NULL DEFAULT (datetime('now'))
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

CREATE TABLE IF NOT EXISTS digest_state (
    channel_tg_id          INTEGER PRIMARY KEY REFERENCES channels(tg_id) ON DELETE CASCADE,
    last_digest_message_id INTEGER NOT NULL DEFAULT 0,
    updated_at             TEXT NOT NULL DEFAULT (datetime('now'))
);
"""


def open_db(path: str | Path) -> sqlite3.Connection:
    path = Path(path)
    if path.parent and str(path.parent) != ".":
        path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA)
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

    def list_channels(self) -> list[sqlite3.Row]:
        return self._conn.execute(
            """
            SELECT c.tg_id,
                   c.username,
                   c.title,
                   COUNT(p.id)                       AS post_count,
                   COALESCE(d.last_digest_message_id, 0) AS digested_upto,
                   d.updated_at                      AS last_digest_at
            FROM channels c
            LEFT JOIN posts p        ON p.channel_tg_id = c.tg_id
            LEFT JOIN digest_state d ON d.channel_tg_id = c.tg_id
            GROUP BY c.tg_id
            ORDER BY COALESCE(c.title, c.username), c.tg_id
            """
        ).fetchall()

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

    def pending_posts(self, tg_id: int, after_message_id: int) -> list[sqlite3.Row]:
        """Posts newer than the watermark, oldest first."""
        return self._conn.execute(
            "SELECT message_id, date, text FROM posts "
            "WHERE channel_tg_id = ? AND message_id > ? ORDER BY message_id",
            (tg_id, after_message_id),
        ).fetchall()

    # -- digest watermark ---------------------------------------------------------

    def get_watermark(self, tg_id: int) -> int:
        row = self._conn.execute(
            "SELECT COALESCE(last_digest_message_id, 0) AS w FROM digest_state WHERE channel_tg_id = ?",
            (tg_id,),
        ).fetchone()
        return int(row["w"]) if row else 0

    def set_watermark(self, tg_id: int, message_id: int) -> None:
        self._conn.execute(
            """
            INSERT INTO digest_state (channel_tg_id, last_digest_message_id, updated_at)
            VALUES (?, ?, datetime('now'))
            ON CONFLICT(channel_tg_id) DO UPDATE SET
                last_digest_message_id = excluded.last_digest_message_id,
                updated_at             = excluded.updated_at
            """,
            (tg_id, message_id),
        )
        self._conn.commit()
