"""SQLite storage layer: channels (with fetch freshness), posts (raw), date-indexed ranges."""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from typing import Sequence

SCHEMA = """
CREATE TABLE IF NOT EXISTS channels (
    tg_id           INTEGER PRIMARY KEY,          -- Telegram channel/chat id
    username        TEXT,                         -- bare username, NULL for private chats
    title           TEXT,
    alias           TEXT,                         -- short lowercase spec name; = username when one exists, else LLM-generated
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
    reply_to_msg_id INTEGER,                -- parent message id (forum reply-chain link); NULL = top-level/general
    thread_id     INTEGER,                  -- forum topic this post belongs to; NULL = no topic
    sender_id     INTEGER,                  -- peer id of the poster (users table cache); NULL = unresolved/not fetched yet
    UNIQUE(channel_tg_id, message_id)
);
CREATE INDEX IF NOT EXISTS idx_posts_channel_date ON posts(channel_tg_id, date);

-- Forum-topic metadata for group chats ("channels with subchats"). Titles are cached here so
-- digests/view stay pure-DB; populated by fetch (thread stamping) and `tgdigest telegram topics`.
CREATE TABLE IF NOT EXISTS topics (
    tg_id       INTEGER NOT NULL REFERENCES channels(tg_id) ON DELETE CASCADE,
    topic_id    INTEGER NOT NULL,           -- the anchor iter_messages(reply_to=...) accepts
    title       TEXT,
    alias       TEXT,                       -- short lowercase spec name, unique within its channel; LLM-generated
    top_message INTEGER,
    closed      INTEGER NOT NULL DEFAULT 0,
    fetched_at  TEXT,                       -- ISO-8601 UTC of the last live enumeration
    PRIMARY KEY (tg_id, topic_id)
);

-- Sender identities resolved from message metadata via GetUsers. Global cache: senders are
-- Telegram entities shared across chats, so one row per peer id serves every channel. Rows are
-- cached once and never refreshed (stale by design — keeps repeat fetches at zero extra RPCs);
-- posts with NULL sender_id simply render without an author segment. No FK from posts.sender_id:
-- a deleted or unresolvable sender must never orphan stored posts (same rationale as thread_id).
CREATE TABLE IF NOT EXISTS users (
    tg_id       INTEGER PRIMARY KEY,        -- the peer id exactly as it appears in messages.sender_id
    username    TEXT,                       -- bare handle without @; may be freed and reused after deletion
    first_name  TEXT,
    last_name   TEXT,
    title       TEXT,                       -- channel/chat title when the sender is not a plain user
    fetched_at  TEXT                        -- ISO-8601 UTC when this identity was resolved
);

-- The old digest_state (watermark) table was removed when summarize() moved to
-- time-period selection; existing databases may still contain it as a harmless orphan.
"""


def _migrate(conn: sqlite3.Connection) -> None:
    """Additive migrations for databases created by older versions."""
    cols = {row["name"] for row in conn.execute("PRAGMA table_info(channels)")}
    if "last_fetched_at" not in cols:
        conn.execute("ALTER TABLE channels ADD COLUMN last_fetched_at TEXT")
    if "alias" not in cols:
        conn.execute("ALTER TABLE channels ADD COLUMN alias TEXT")
    post_cols = {row["name"] for row in conn.execute("PRAGMA table_info(posts)")}
    if "reply_to_msg_id" not in post_cols:
        conn.execute("ALTER TABLE posts ADD COLUMN reply_to_msg_id INTEGER")
    if "thread_id" not in post_cols:
        conn.execute("ALTER TABLE posts ADD COLUMN thread_id INTEGER")
    if "sender_id" not in post_cols:
        conn.execute("ALTER TABLE posts ADD COLUMN sender_id INTEGER")
    topic_cols = {row["name"] for row in conn.execute("PRAGMA table_info(topics)")}
    if "alias" not in topic_cols:
        conn.execute("ALTER TABLE topics ADD COLUMN alias TEXT")
    # Thread index lives here (not in SCHEMA): on legacy databases the column is added by the
    # ALTERs above, so an index created earlier would reference a missing column. Idempotent.
    conn.execute("CREATE INDEX IF NOT EXISTS idx_posts_thread ON posts(channel_tg_id, thread_id)")
    # Alias uniqueness lives here for the same reason (columns may not exist yet on legacy DBs).
    # Partial unique indexes: NULL aliases never collide (SQLite treats them as distinct), and a
    # channel alias is globally unique so `-c <alias>` resolves to exactly one channel, while a
    # topic alias only needs uniqueness within its own group.
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_channels_alias ON channels(alias) WHERE alias IS NOT NULL")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_topics_alias ON topics(tg_id, alias) WHERE alias IS NOT NULL")


def open_db(path: str | Path) -> sqlite3.Connection:
    path = Path(path)
    if path.parent and str(path.parent) != ".":
        # 0700 for the data dir itself; the DB file is additionally enforced owner-only below.
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    conn = sqlite3.connect(str(path))
    try:  # owner-only hardening: the DB holds personal message history (best-effort)
        os.chmod(path, 0o600)
    except OSError:
        pass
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
                   c.alias,
                   COUNT(p.id)  AS post_count,
                   MAX(p.date)  AS latest_post,
                   c.last_fetched_at
            FROM channels c
            LEFT JOIN posts p ON p.channel_tg_id = c.tg_id
            GROUP BY c.tg_id
            ORDER BY COALESCE(c.title, c.username), c.tg_id
            """
        ).fetchall()

    def channel_alias(self, tg_id: int) -> str | None:
        row = self._conn.execute("SELECT alias FROM channels WHERE tg_id = ?", (tg_id,)).fetchone()
        return row["alias"] if row else None

    def set_channel_alias(self, tg_id: int, alias: str | None) -> None:
        """Assign/clear a channel's spec alias. The partial unique index rejects duplicates —
        callers evict/validate first (see aliases.py); an IntegrityError means a bug upstream."""
        self._conn.execute("UPDATE channels SET alias = ? WHERE tg_id = ?", (alias, tg_id))
        self._conn.commit()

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

    def posts_in_range(self, tg_id: int, start_iso: str, end_iso: str, thread_id: int | None = None) -> list[sqlite3.Row]:
        """Posts with start_iso <= date < end_iso (UTC ISO strings), oldest first.

        `thread_id` restricts to one forum topic (posts without that stamp are excluded);
        None means the whole channel, which includes untopic'd posts. Rows carry thread_id so
        callers can group whole-channel results by topic without another query.
        """
        sql = "SELECT message_id, date, text, sender_id, thread_id, reply_to_msg_id FROM posts WHERE channel_tg_id = ? AND date >= ? AND date < ?"
        params: list = [tg_id, start_iso, end_iso]
        if thread_id is not None:
            sql += " AND thread_id = ?"
            params.append(thread_id)
        return self._conn.execute(sql + " ORDER BY message_id", params).fetchall()

    def channel_posts(self, tg_id: int, thread_id: int | None = None) -> list[sqlite3.Row]:
        """Every stored post of one channel (optionally one forum topic), oldest first —
        the `view` command's source."""
        sql = "SELECT message_id, date, text, sender_id, thread_id, reply_to_msg_id FROM posts WHERE channel_tg_id = ?"
        params: list = [tg_id]
        if thread_id is not None:
            sql += " AND thread_id = ?"
            params.append(thread_id)
        return self._conn.execute(sql + " ORDER BY message_id", params).fetchall()

    # -- forum topics -------------------------------------------------------------

    def replace_topics(self, tg_id: int, topics: Sequence[tuple[int, str | None, int | None, bool, str]]) -> None:
        """Replace the cached topic metadata of one channel (atomic delete+insert).

        Each item is (topic_id, title, top_message, closed, fetched_at_iso). Thread stamps on
        posts are deliberately *not* cleaned up here: a deleted/renamed topic keeps its posts'
        historical stamp, which simply matches no live topic anymore. thread_id has no FK to
        this table by design (topics come and go; stored posts must not be orphaned by that).

        Topic aliases are carried over across the replace: they were generated once (LLM or
        --fill) and enumeration must never erase them — a vanished topic takes its alias with it,
        which is exactly right since the alias only ever resolves inside this channel.
        """
        old_aliases = {
            int(r["topic_id"]): r["alias"]
            for r in self._conn.execute("SELECT topic_id, alias FROM topics WHERE tg_id = ?", (tg_id,))
            if r["alias"] is not None
        }
        self._conn.execute("DELETE FROM topics WHERE tg_id = ?", (tg_id,))
        self._conn.executemany(
            "INSERT INTO topics (tg_id, topic_id, title, alias, top_message, closed, fetched_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                (tg_id, tid, title, old_aliases.get(tid), top, 1 if closed else 0, fetched_at)
                for tid, title, top, closed, fetched_at in topics
            ],
        )
        self._conn.commit()

    def list_topics(self, tg_id: int) -> list[sqlite3.Row]:
        """Cached topic rows (topic_id, title, alias, top_message, closed, fetched_at), by id."""
        return self._conn.execute(
            "SELECT topic_id, title, alias, top_message, closed, fetched_at FROM topics WHERE tg_id = ? ORDER BY topic_id",
            (tg_id,),
        ).fetchall()

    def topic_title(self, tg_id: int, topic_id: int) -> str | None:
        row = self._conn.execute(
            "SELECT title FROM topics WHERE tg_id = ? AND topic_id = ?", (tg_id, topic_id),
        ).fetchone()
        return row["title"] if row else None

    def topic_alias(self, tg_id: int, topic_id: int) -> str | None:
        row = self._conn.execute(
            "SELECT alias FROM topics WHERE tg_id = ? AND topic_id = ?", (tg_id, topic_id),
        ).fetchone()
        return row["alias"] if row else None

    def topic_id_for_alias(self, tg_id: int, alias: str) -> int | None:
        """Reverse lookup for `CHANNEL/TOPIC_ALIAS` specs — the numeric anchor inside one channel."""
        row = self._conn.execute(
            "SELECT topic_id FROM topics WHERE tg_id = ? AND alias = ?", (tg_id, alias),
        ).fetchone()
        return int(row["topic_id"]) if row else None

    def set_topic_alias(self, tg_id: int, topic_id: int, alias: str | None) -> None:
        """Assign/clear a cached topic's spec alias (unique within the channel via partial index)."""
        self._conn.execute(
            "UPDATE topics SET alias = ? WHERE tg_id = ? AND topic_id = ?", (alias, tg_id, topic_id),
        )
        self._conn.commit()

    def topic_post_counts(self, tg_id: int) -> dict[int, int]:
        """Stored-post count per thread stamp for one channel ({topic_id: n})."""
        rows = self._conn.execute(
            "SELECT thread_id, COUNT(*) AS n FROM posts WHERE channel_tg_id = ? AND thread_id IS NOT NULL GROUP BY thread_id",
            (tg_id,),
        ).fetchall()
        return {int(r["thread_id"]): int(r["n"]) for r in rows}

    def post_links(self, tg_id: int, message_ids) -> dict[int, tuple[int | None, int | None]]:
        """(reply_to_msg_id, thread_id) for given stored message ids — the cross-run fallback
        for forum reply-chain resolution. Ids not present in the DB are simply absent."""
        result: dict[int, tuple[int | None, int | None]] = {}
        ids = [int(m) for m in message_ids]
        for i in range(0, len(ids), 500):  # chunk to stay under SQLite's variable limit
            chunk = ids[i : i + 500]
            placeholders = ",".join("?" * len(chunk))
            rows = self._conn.execute(
                f"SELECT message_id, reply_to_msg_id, thread_id FROM posts "
                f"WHERE channel_tg_id = ? AND message_id IN ({placeholders})",
                [tg_id, *chunk],
            ).fetchall()
            for r in rows:
                result[int(r["message_id"])] = (r["reply_to_msg_id"], r["thread_id"])
        return result

    def record_thread_info(self, tg_id: int, stamps: Sequence[tuple[int, int | None, int | None]]) -> int:
        """Persist reply-chain link + resolved forum topic for downloaded posts. Returns rows changed.

        Semantics: `reply_to_msg_id` always takes the freshly downloaded value; `thread_id` is
        only ever added (COALESCE) — topic membership is immutable, and a run that cannot resolve
        a chain must not erase an earlier stamp. Rows already carrying exactly these values are
        skipped by the WHERE clause so the returned count means "newly stamped/healed".
        """
        before = self._conn.total_changes
        # `IS NOT ?` is SQLite's null-safe "differs from" — rows already carrying exactly these
        # values are skipped, so the returned count means "newly stamped/healed".
        self._conn.executemany(
            "UPDATE posts SET reply_to_msg_id = ?, thread_id = COALESCE(?, thread_id) "
            "WHERE channel_tg_id = ? AND message_id = ? "
            "AND (reply_to_msg_id IS NOT ? OR (thread_id IS NULL AND ? IS NOT NULL))",
            [(rep, thr, tg_id, mid, rep, thr) for mid, rep, thr in stamps],
        )
        self._conn.commit()
        return self._conn.total_changes - before

    # -- senders -------------------------------------------------------------------

    def cache_senders(
        self, users: Sequence[tuple[int, str | None, str | None, str | None, str | None, str]]
    ) -> int:
        """Insert resolved sender identities; existing rows are never touched. Returns newly inserted count.

        Cache-once by design (skip-if-exists keeps repeat fetches at zero extra RPCs): a cached
        handle survives later renames/deletions on Telegram's side — accepted staleness. Each item
        is (tg_id, username, first_name, last_name, title, fetched_at_iso). No `deleted` column:
        label logic only needs the names the API returns ("Deleted Account" flows through the
        generic path; empty names land in the unknown(<id>) fallback).
        """
        before = self._conn.total_changes
        self._conn.executemany(
            "INSERT OR IGNORE INTO users (tg_id, username, first_name, last_name, title, fetched_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [(uid, uname, first, last, title, fetched_at) for uid, uname, first, last, title, fetched_at in users],
        )
        self._conn.commit()
        return self._conn.total_changes - before

    def cached_sender_ids(self, sender_ids) -> set[int]:
        """Which of the given peer ids already have a cached identity (chunked IN-query)."""
        found: set[int] = set()
        ids = [int(s) for s in sender_ids if s]
        for i in range(0, len(ids), 500):  # chunk to stay under SQLite's variable limit
            chunk = ids[i : i + 500]
            placeholders = ",".join("?" * len(chunk))
            rows = self._conn.execute(f"SELECT tg_id FROM users WHERE tg_id IN ({placeholders})", chunk).fetchall()
            found.update(int(r["tg_id"]) for r in rows)
        return found

    def sender_rows(self, sender_ids) -> dict[int, sqlite3.Row]:
        """Cached identity rows for the given peer ids — the read-time source for author labels."""
        result: dict[int, sqlite3.Row] = {}
        ids = [int(s) for s in sender_ids if s]
        for i in range(0, len(ids), 500):
            chunk = ids[i : i + 500]
            placeholders = ",".join("?" * len(chunk))
            rows = self._conn.execute(
                f"SELECT tg_id, username, first_name, last_name, title FROM users WHERE tg_id IN ({placeholders})",
                chunk,
            ).fetchall()
            for r in rows:
                result[int(r["tg_id"])] = r
        return result

    def record_senders(self, tg_id: int, senders: Sequence[tuple[int, int]]) -> int:
        """Stamp posts.sender_id from freshly downloaded messages. Returns rows changed (newly stamped/healed).

        sender_id is immutable per message on Telegram's side, so this is a plain overwrite; the
        null-safe WHERE skips identical values — window re-fetches heal legacy NULL senders in one
        pass without touching unchanged rows.
        """
        before = self._conn.total_changes
        self._conn.executemany(
            "UPDATE posts SET sender_id = ? WHERE channel_tg_id = ? AND message_id = ? AND sender_id IS NOT ?",
            [(sid, tg_id, mid, sid) for mid, sid in senders],
        )
        self._conn.commit()
        return self._conn.total_changes - before
