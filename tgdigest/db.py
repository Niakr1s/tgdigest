"""SQLite storage layer: channels (with fetch freshness), posts (raw), date-indexed ranges."""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from typing import Sequence

from .config import ConfigError

SCHEMA = """
CREATE TABLE IF NOT EXISTS channels (
    tg_id           INTEGER PRIMARY KEY,          -- Telegram channel/chat id
    username        TEXT,                         -- bare username, NULL for private chats
    title           TEXT,
    alias           TEXT,                         -- user-chosen spec token (`-a` at subscribe time); NULL until assigned — never auto-generated anymore
    whole_channel   INTEGER NOT NULL DEFAULT 1,   -- legacy enrollment flag: every stored channel is enrolled whole since v0.40 (topic-only shells are gone — the migration deletes any leftovers)
    added_at        TEXT NOT NULL DEFAULT (datetime('now')),
    last_fetched_at TEXT,                         -- ISO-8601 UTC of the most recent successful fetch
    disabled        INTEGER NOT NULL DEFAULT 0    -- v0.51 read-time visibility gate: default-all summarize skips the scope entirely, explicit view/summarize targets bypass with narration; fetch/update NEVER consult it — store-all philosophy keeps toggling instantly lossless
);
CREATE INDEX IF NOT EXISTS idx_channels_username ON channels(username);

CREATE TABLE IF NOT EXISTS posts (
    id            INTEGER PRIMARY KEY,
    channel_tg_id INTEGER NOT NULL REFERENCES channels(tg_id) ON DELETE CASCADE,
    message_id    INTEGER NOT NULL,
    date          TEXT NOT NULL,            -- ISO-8601 UTC timestamp
    text          TEXT NOT NULL DEFAULT '', -- post text or media caption
    reply_to_msg_id INTEGER,                -- parent message id (forum reply-chain link); NULL = top-level/general
    thread_id     INTEGER,                  -- forum topic this post belongs to; NULL = no topic
    sender_id     INTEGER,                  -- peer id of the poster (users table cache); NULL = unresolved/not fetched yet
    UNIQUE(channel_tg_id, message_id)
);
CREATE INDEX IF NOT EXISTS idx_posts_channel_date ON posts(channel_tg_id, date);

-- Forum-topic metadata for group chats ("channels with subchats"). Titles are cached here so
-- digests/view stay pure-DB; populated by fetch-time enumeration/thread stamping and listed by
-- `tgdigest telegram subs` (every forum download refreshes the cache via _stamp_threads).
CREATE TABLE IF NOT EXISTS topics (
    tg_id       INTEGER NOT NULL REFERENCES channels(tg_id) ON DELETE CASCADE,
    topic_id    INTEGER NOT NULL,           -- the anchor iter_messages(reply_to=...) accepts
    title       TEXT,
    top_message INTEGER,
    closed      INTEGER NOT NULL DEFAULT 0,
    fetched_at  TEXT,                       -- ISO-8601 UTC of the last live enumeration
    PRIMARY KEY (tg_id, topic_id)
);

-- Forum-topic enable/disable state (v0.40): individually-subscribed topics are gone — a channel is
-- subscribed WHOLE and its topics are all enabled unless listed here. One row per DISABLED topic;
-- absence means enabled, so legacy channels need no backfill. v0.49 store-all: this is a READ-TIME
-- flag only (view/summarize skip disabled topics' posts; everything is imported regardless), and the
-- `telegram subs -e` edit mode toggles it at any later point (v0.52, folded into subs in v0.54); FK-cascaded with the channel like
-- everything else.
CREATE TABLE IF NOT EXISTS disabled_topics (
    tg_id     INTEGER NOT NULL REFERENCES channels(tg_id) ON DELETE CASCADE,
    topic_id  INTEGER NOT NULL,           -- forum-topic anchor — the same id posts carry as thread_id
    added_at  TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (tg_id, topic_id)         -- one row per disabled topic of a channel
);
-- History: `topic_subs` (individually-subscribed topics with their own aliases) existed until v0.40;
-- _migrate drops it on legacy databases together with the topic-only shells that existed for it.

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

-- 2ch board subscriptions — the parallel provider to `channels`. One row is one subscription of
-- EITHER kind: a thread SERIES (board code + case-insensitive subject filter matched against live
-- thread listings; every numbered thread matching it accumulates as ONE digest scope — a rollover is
-- just another match appearing) or a single-thread WATCH (`thread_num` set; the tracked numbered
-- thread IS the whole subscription). Per-thread lifecycle state lives in `board_threads` below; this
-- table keeps no per-thread bookkeeping of its own. Watch rows store subject_filter = str(thread_num)
-- as a sentinel, so pair-form spec resolution (BOARD/THREAD-NUM) keeps working through the same
-- lookup, and a partial unique index allows at most one watch per numbered thread per board.
-- The alias is USER-CHOSEN (`-a` at subscribe time — nothing is generated anymore) and unique within
-- the BOARD namespace only: telegram tokens never reserve against boards and vice versa (the two
-- providers keep separate pools; a token may exist on both without collision).
CREATE TABLE IF NOT EXISTS board_channels (
    id              INTEGER PRIMARY KEY,          -- surrogate key; FK target for board_posts
    board           TEXT NOT NULL,                -- 2ch board code ("s", "wrk", …) — the spec prefix before the first "/"
    subject_filter  TEXT NOT NULL,                -- series: user-supplied regex (matched case-insensitively against thread subjects), stored verbatim; watch: str(thread_num) sentinel
    thread_num      INTEGER,                      -- single-thread watch: the tracked numbered thread; NULL for every series row
    alias           TEXT NOT NULL UNIQUE,         -- user-chosen token (`-a`); unique within the board namespace only — telegram aliases never reserve against it
    added_at        TEXT NOT NULL DEFAULT (datetime('now')),
    last_fetched_at TEXT,                         -- ISO-8601 UTC of the most recent successful board fetch
    disabled        INTEGER NOT NULL DEFAULT 0,   -- v0.51 read-time visibility gate — same semantics as channels.disabled: default-all summarize skips, explicit targets bypass with narration, fetch/update never consult it (a WATCH's thread flag lives on its own row; entity-level gating alone decides)
    UNIQUE(board, subject_filter)                 -- re-subscribing the exact same pair is detected before any network work
);

-- Board posts: one row per 2ch post. `post_num` is api2ch's board-wide unique monotonic id — it
-- doubles as the digest citation anchor (the Telegram message_id analog, so #<num> mentions and
-- ### <id> headings work verbatim). `thread_num` records which numbered thread a post came from:
-- series provenance across roll-overs, and per-thread catch-up watermarks stay derivable from here
-- (MAX(post_num) GROUP BY thread_num — no cursor column is ever stored); lifecycle state lives in
-- `board_threads` below. File-only posts store text '' — excluded from LLM prompts but counted in
-- headers, rule 7's board analog. No FK beyond channel_id: a vanished thread takes nothing with it;
-- stored posts always survive.
CREATE TABLE IF NOT EXISTS board_posts (
    id          INTEGER PRIMARY KEY,
    channel_id  INTEGER NOT NULL REFERENCES board_channels(id) ON DELETE CASCADE,
    thread_num  INTEGER NOT NULL,        -- numbered thread this post belongs to (provenance)
    post_num    INTEGER NOT NULL,        -- board-wide unique post number — citation id + watermark source
    date        TEXT NOT NULL,           -- ISO-8601 UTC timestamp
    text        TEXT NOT NULL DEFAULT '',-- body text ('' for file-only posts)
    UNIQUE(channel_id, post_num)         -- overlapping catch-up windows dedupe via INSERT OR IGNORE
);
CREATE INDEX IF NOT EXISTS idx_board_posts_channel_date ON board_posts(channel_id, date);

-- Thread lifecycle registry for board subscriptions: one row per numbered thread associated with a
-- subscription. `active` is decided purely by live-listing membership — listed threads are polled
-- for new posts, vanished ones freeze (stored history stays fully digestible) and reactivate if they
-- ever reappear in a listing. `subject` caches the listing summary's title verbatim ('' falls back to
-- #<num> in labels); `created_ts` is the OP post's time — the ordering key for view/digest thread
-- sections, NOT the thread number (rollover order can disagree with numbering). No cursors here:
-- watermarks remain derived from board_posts alone. Legacy databases backfill one optimistic row per
-- stored thread on open (see _migrate).
CREATE TABLE IF NOT EXISTS board_threads (
    channel_id  INTEGER NOT NULL REFERENCES board_channels(id) ON DELETE CASCADE,
    thread_num  INTEGER NOT NULL,        -- api2ch thread number — provenance + API handle only
    subject     TEXT NOT NULL DEFAULT '',-- cached thread title from the listing; refreshed when seen live
    created_ts  TEXT NOT NULL,           -- ISO-8601 UTC of the OP post (thread "newness" key)
    active      INTEGER NOT NULL DEFAULT 1,  -- 1 = seen in a live listing → polled; 0 = frozen history
    disabled    INTEGER NOT NULL DEFAULT 0,  -- v0.51 read-time gate: excluded from series view/digest grouping (hidden-count annotation); no bypass at thread granularity — only the subscription-level flag has one
    UNIQUE(channel_id, thread_num)       -- one lifecycle row per thread per subscription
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
    if "whole_channel" not in cols:
        # Existing rows were all whole-channel subscriptions under the old regime — DEFAULT 1 enrolls them.
        conn.execute("ALTER TABLE channels ADD COLUMN whole_channel INTEGER NOT NULL DEFAULT 1")
    # v0.51 visibility gates: additive on both providers and on board thread lifecycle — every
    # existing row lands visible (DEFAULT 0), so migration never changes any current behavior.
    if "disabled" not in cols:
        conn.execute("ALTER TABLE channels ADD COLUMN disabled INTEGER NOT NULL DEFAULT 0")
    post_cols = {row["name"] for row in conn.execute("PRAGMA table_info(posts)")}
    if "reply_to_msg_id" not in post_cols:
        conn.execute("ALTER TABLE posts ADD COLUMN reply_to_msg_id INTEGER")
    if "thread_id" not in post_cols:
        conn.execute("ALTER TABLE posts ADD COLUMN thread_id INTEGER")
    if "sender_id" not in post_cols:
        conn.execute("ALTER TABLE posts ADD COLUMN sender_id INTEGER")
    topic_cols = {row["name"] for row in conn.execute("PRAGMA table_info(topics)")}
    # v0.49: topics.alias is GONE — individually-subscribed topics died with v0.40 and nothing has
    # read or written this column since v0.31, so fresh databases no longer carry it and legacy ones
    # drop it here (guarded by the column's PRESENCE). Any index still sitting on the column (the
    # LLM-era idx_topics_alias) must go first: SQLite blocks DROP COLUMN on indexed columns, and an
    # index over a dead token column has no reason to survive. Column drops need SQLite >= 3.35 —
    # checked only where a drop is actually owed, same pattern as the raw_json removals below.
    if "alias" in topic_cols:
        if sqlite3.sqlite_version_info < (3, 35):
            raise ConfigError(
                f"removing the legacy topics.alias column needs SQLite >= 3.35 (found "
                f"{sqlite3.sqlite_version}) — upgrade Python or your system SQLite and re-run"
            )
        for idx in conn.execute("PRAGMA index_list(topics)").fetchall():   # fetchall FIRST: an open cursor would hold the read lock and block the DDL below
            idx_name = str(idx["name"])
            idx_cols = {str(r["name"]) for r in conn.execute(f'PRAGMA index_info("{idx_name}")')}
            if "alias" in idx_cols:
                conn.execute(f'DROP INDEX IF EXISTS "{idx_name}"')
        conn.execute("ALTER TABLE topics DROP COLUMN alias")
    # Watch support lives here for the same reason (legacy board_channels may predate the column).
    # The partial unique index allows at most ONE watch per numbered thread per board; NULLs (every
    # series row) never collide, so series semantics are untouched. Idempotent on every open.
    bc_cols = {row["name"] for row in conn.execute("PRAGMA table_info(board_channels)")}
    if "thread_num" not in bc_cols:
        conn.execute("ALTER TABLE board_channels ADD COLUMN thread_num INTEGER")
    if "disabled" not in bc_cols:
        conn.execute("ALTER TABLE board_channels ADD COLUMN disabled INTEGER NOT NULL DEFAULT 0")
    bt_cols = {row["name"] for row in conn.execute("PRAGMA table_info(board_threads)")}
    if "disabled" not in bt_cols:
        # Lifecycle rows may not exist yet on very old DBs (backfill below runs after); the column
        # itself is owed by SCHEMA either way.
        conn.execute("ALTER TABLE board_threads ADD COLUMN disabled INTEGER NOT NULL DEFAULT 0")
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_board_watch ON board_channels(board, thread_num) WHERE thread_num IS NOT NULL"
    )
    # Thread index lives here (not in SCHEMA): on legacy databases the column is added by the
    # ALTERs above, so an index created earlier would reference a missing column. Idempotent.
    conn.execute("CREATE INDEX IF NOT EXISTS idx_posts_thread ON posts(channel_tg_id, thread_id)")
    # Channel-alias uniqueness lives here for the same reason (the column may not exist yet on
    # legacy DBs). Partial unique index: NULL aliases never collide (SQLite treats them as
    # distinct), and a channel alias is globally unique so `-c <alias>` resolves to exactly one
    # channel. The old topics.alias index of the LLM regime is NOT recreated — topic subscriptions
    # died with v0.40 entirely; whatever orphan indexes legacy databases still carry are dropped by
    # the v0.49 topics.alias migration above (a DROP COLUMN on an indexed column requires it).
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_channels_alias ON channels(alias) WHERE alias IS NOT NULL")
    # v0.40 removal of individually-subscribed forum topics: on a legacy DB's first open under this
    # version the topic_subs store goes away together with every topic-only shell row that existed
    # for it — shells cascade their stored posts/topics with them (channels you subscribed per-topic
    # are re-added whole by hand; written digests in out/ are untouched). Guarded by the table's
    # PRESENCE, so it can never run twice and fresh databases skip it entirely. The v0.31 manual-alias
    # wipe this block replaces already ran on every live database years ago — generated aliases that
    # somehow survive on a straggler DB are valid tokens now and simply stay.
    if "topic_subs" in {row["name"] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}:
        conn.execute("DROP TABLE topic_subs")
        conn.execute("DELETE FROM channels WHERE whole_channel = 0")   # FK ON DELETE CASCADE takes posts/topics/disabled_topics with it

    # v0.40: the raw payload columns are gone — they duplicated what structured columns already
    # store and bloated every database. posts.raw_json fed rule 14's post_author seeding fallback,
    # so ONE last pass mines every still-uncached sender's display-name snapshot into the users
    # cache BEFORE the column drops (INSERT OR IGNORE — cached RPC identities always win; senders
    # with no snapshot at all contribute nothing and stay retryable); fresh download-time capture
    # keeps working from live messages alone. board_posts.raw_json was never read by anything.
    # Column drops need SQLite >= 3.35 — checked only where a drop is actually owed, so fresh
    # databases (schema without the column) carry no version requirement at all.
    post_cols = {row["name"] for row in conn.execute("PRAGMA table_info(posts)")}
    if "raw_json" in post_cols:
        if sqlite3.sqlite_version_info < (3, 35):
            raise ConfigError(
                f"removing the legacy posts.raw_json column needs SQLite >= 3.35 (found "
                f"{sqlite3.sqlite_version}) — upgrade Python or your system SQLite and re-run"
            )
        conn.execute(
            """
            INSERT OR IGNORE INTO users (tg_id, first_name, fetched_at)
            SELECT sender_id, MAX(json_extract(raw_json, '$.post_author')), strftime('%Y-%m-%dT%H:%M:%SZ', 'now')
            FROM posts
            WHERE sender_id IS NOT NULL AND raw_json IS NOT NULL AND json_valid(raw_json)
            GROUP BY sender_id
            HAVING MAX(json_extract(raw_json, '$.post_author')) IS NOT NULL
            """
        )
        conn.execute("ALTER TABLE posts DROP COLUMN raw_json")
    board_cols = {row["name"] for row in conn.execute("PRAGMA table_info(board_posts)")}
    if "raw_json" in board_cols:
        if sqlite3.sqlite_version_info < (3, 35):
            raise ConfigError(
                f"removing the legacy board_posts.raw_json column needs SQLite >= 3.35 (found "
                f"{sqlite3.sqlite_version}) — upgrade Python or your system SQLite and re-run"
            )
        conn.execute("ALTER TABLE board_posts DROP COLUMN raw_json")
    # Seed board_threads for databases created before the lifecycle table existed: one row per thread
    # already stored under a subscription — subject '' until the next listing pass refreshes it from
    # ThreadSummary.subject, OP time derived as MIN(post date), optimistic active=1 that the first sync
    # corrects. INSERT OR IGNORE + explicit commit (this is DML; nothing else in _migrate commits):
    # rows the fetch layer adopts later — with real subjects/timestamps — are never overwritten, and
    # re-running on every open stays a harmless no-op once all stored threads have their row.
    conn.execute(
        """
        INSERT OR IGNORE INTO board_threads (channel_id, thread_num, subject, created_ts, active)
        SELECT channel_id, thread_num, '', MIN(date), 1 FROM board_posts GROUP BY channel_id, thread_num
        """
    )
    conn.commit()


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

    def add_channel(self, tg_id: int, username: str | None, title: str | None, *, whole: bool = True) -> None:
        """Upsert a channel's metadata row. Every stored channel is enrolled WHOLE since v0.40 (the
        `whole` flag is a legacy-schema vestige — topic-only shells were migrated away); the DO UPDATE
        branch never touches whole_channel or alias, so re-running an upsert can't flip enrollment or
        rename anything."""
        self._conn.execute(
            """
            INSERT INTO channels (tg_id, username, title, whole_channel) VALUES (?, ?, ?, ?)
            ON CONFLICT(tg_id) DO UPDATE SET
                username = excluded.username,
                title    = COALESCE(excluded.title, channels.title)
            """,
            (tg_id, username or None, title or None, 1 if whole else 0),
        )
        self._conn.commit()

    def set_channel_whole(self, tg_id: int, whole: bool) -> None:
        """Set the legacy enrollment flag — every live row is already 1 (v0.40), so this only serves
        subscribe's rollback restore and defensive normalization."""
        self._conn.execute(
            "UPDATE channels SET whole_channel = ? WHERE tg_id = ?", (1 if whole else 0, tg_id)
        )
        self._conn.commit()

    def channel_whole(self, tg_id: int) -> bool | None:
        """The whole-channel enrollment flag — None when the channel isn't stored at all."""
        row = self._conn.execute("SELECT whole_channel FROM channels WHERE tg_id = ?", (tg_id,)).fetchone()
        return None if row is None else bool(row["whole_channel"])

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
                   c.whole_channel,
                   c.disabled,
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

    def set_channel_disabled(self, tg_id: int, disabled: bool) -> None:
        """Flip one channel's v0.51 visibility gate — read-time only: default-all summarize skips the
        scope entirely and explicit view/summarize targets narrate their bypass on stderr; fetch/update
        never consult it, so every post stays stored either way (toggling is instantly lossless)."""
        self._conn.execute("UPDATE channels SET disabled = ? WHERE tg_id = ?", (1 if disabled else 0, tg_id))
        self._conn.commit()

    def remove_channel(self, tg_id: int) -> bool:
        """Delete a channel row; its posts go with it via FK cascade (foreign_keys = ON).

        Returns True if the channel existed.
        """
        cur = self._conn.execute("DELETE FROM channels WHERE tg_id = ?", (tg_id,))
        self._conn.commit()
        return cur.rowcount > 0

    # -- posts ------------------------------------------------------------------

    def channel_exists(self, tg_id: int) -> bool:
        """Whether a channels row exists — the engine-level 'stored or not' backstop (update_channel)."""
        return self._conn.execute("SELECT 1 FROM channels WHERE tg_id = ?", (tg_id,)).fetchone() is not None

    def max_message_id(self, tg_id: int) -> int:
        row = self._conn.execute(
            "SELECT COALESCE(MAX(message_id), 0) AS m FROM posts WHERE channel_tg_id = ?",
            (tg_id,),
        ).fetchone()
        return int(row["m"])

    def insert_posts(self, tg_id: int, items: Sequence[tuple[int, str, str]]) -> int:
        """Insert (message_id, date_iso, text) tuples; skip duplicates.

        Returns the number of rows actually inserted.
        """
        before = self._conn.total_changes
        self._conn.executemany(
            "INSERT OR IGNORE INTO posts (channel_tg_id, message_id, date, text) VALUES (?, ?, ?, ?)",
            [(tg_id, mid, date_iso, text) for mid, date_iso, text in items],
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

    def posts_before(self, tg_id: int, end_iso: str, limit: int, thread_id: int | None = None) -> list[sqlite3.Row]:
        """The last `limit` posts strictly before `end_iso` (UTC ISO string), oldest first —
        the summarizer's pre-window context. `thread_id` restricts to one forum topic (same
        semantics as posts_in_range). limit <= 0 returns []."""
        if limit <= 0:
            return []
        sql = ("SELECT message_id, date, text, sender_id, thread_id, reply_to_msg_id FROM posts "
               "WHERE channel_tg_id = ? AND date < ?")
        params: list = [tg_id, end_iso]
        if thread_id is not None:
            sql += " AND thread_id = ?"
            params.append(thread_id)
        rows = self._conn.execute(sql + " ORDER BY message_id DESC LIMIT ?", [*params, limit]).fetchall()
        rows.reverse()  # newest-first fetch -> oldest-first display, like posts_in_range
        return rows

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

        The legacy `topics.alias` column died with v0.49 (inert since v0.31; migrated away on first
        open), and the disabled_topics table is deliberately NOT touched here: re-enumeration
        refreshes titles only, so a vanished topic keeps its disable state and stored history intact.
        """
        self._conn.execute("DELETE FROM topics WHERE tg_id = ?", (tg_id,))
        self._conn.executemany(
            "INSERT INTO topics (tg_id, topic_id, title, top_message, closed, fetched_at) VALUES (?, ?, ?, ?, ?, ?)",
            [(tg_id, tid, title, top, 1 if closed else 0, fetched_at) for tid, title, top, closed, fetched_at in topics],
        )
        self._conn.commit()

    def list_topics(self, tg_id: int) -> list[sqlite3.Row]:
        """Cached topic rows (topic_id, title, top_message, closed, fetched_at), by id."""
        return self._conn.execute(
            "SELECT topic_id, title, top_message, closed, fetched_at FROM topics WHERE tg_id = ? ORDER BY topic_id",
            (tg_id,),
        ).fetchall()

    def topic_title(self, tg_id: int, topic_id: int) -> str | None:
        row = self._conn.execute(
            "SELECT title FROM topics WHERE tg_id = ? AND topic_id = ?", (tg_id, topic_id),
        ).fetchone()
        return row["title"] if row else None

    def topic_post_counts(self, tg_id: int) -> dict[int, int]:
        """Stored-post count per thread stamp for one channel ({topic_id: n})."""
        rows = self._conn.execute(
            "SELECT thread_id, COUNT(*) AS n FROM posts WHERE channel_tg_id = ? AND thread_id IS NOT NULL GROUP BY thread_id",
            (tg_id,),
        ).fetchall()
        return {int(r["thread_id"]): int(r["n"]) for r in rows}

    # -- forum-topic enable/disable -----------------------------------------------------

    def set_disabled_topics(self, tg_id: int, topic_ids: Sequence[int]) -> None:
        """Replace one channel's disabled-topic list (atomic delete+insert), exactly like
        replace_topics for the metadata cache. Absence of a row means ENABLED — an empty sequence
        stores nothing and every topic stays in scope."""
        self._conn.execute("DELETE FROM disabled_topics WHERE tg_id = ?", (tg_id,))
        self._conn.executemany(
            "INSERT OR IGNORE INTO disabled_topics (tg_id, topic_id) VALUES (?, ?)",
            [(tg_id, int(t)) for t in topic_ids],
        )
        self._conn.commit()

    def disabled_topic_ids(self, tg_id: int) -> set[int]:
        """The channel's disabled forum topics — the fetch layer skips their posts before insert,
        composite specs refuse them, and the subscriptions listing marks them `[ ]`. Empty set =
        everything enabled (every legacy channel lands here for free)."""
        rows = self._conn.execute("SELECT topic_id FROM disabled_topics WHERE tg_id = ?", (tg_id,)).fetchall()
        return {int(r["topic_id"]) for r in rows}

    def topic_watermark(self, tg_id: int, thread_id: int) -> int:
        """Per-topic catch-up watermark derived from stored posts (MAX message id under that thread
        stamp, 0 when nothing is stored yet) — the telegram analog of board_thread_watermarks; no
        cursor column is ever written."""
        row = self._conn.execute(
            "SELECT COALESCE(MAX(message_id), 0) AS m FROM posts WHERE channel_tg_id = ? AND thread_id = ?",
            (tg_id, thread_id),
        ).fetchone()
        return int(row["m"])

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

    # -- 2ch board subscriptions --------------------------------------------------

    def add_board_subscription(self, board: str, subject_filter: str, alias: str, *, thread_num: int | None = None) -> int:
        """Insert a board subscription; returns its row id.

        Series rows pass no thread_num (NULL — listing reconciliation decides their scope). Watch
        rows carry the tracked numbered thread AND store it as the subject_filter sentinel
        (`str(thread_num)`), so pair-form resolution reaches them through the same lookup; the
        partial unique index allows only one watch per board+thread.

        The UNIQUE(board, subject_filter) and unique-alias constraints are backstops only — the
        subscribe flow looks for an existing match first (re-subscribing is idempotent), and the
        alias's cross-provider uniqueness against Telegram channel aliases is code-checked at
        assignment (a DB index cannot span two tables).
        """
        cur = self._conn.execute(
            "INSERT INTO board_channels (board, subject_filter, alias, thread_num) VALUES (?, ?, ?, ?)",
            (board, subject_filter, alias, thread_num),
        )
        self._conn.commit()
        return int(cur.lastrowid)

    def find_board_channel(self, board: str, subject_filter: str) -> sqlite3.Row | None:
        """Exact (board, filter) lookup — the re-subscribe idempotency check."""
        return self._conn.execute(
            "SELECT * FROM board_channels WHERE board = ? AND subject_filter = ?",
            (board, subject_filter),
        ).fetchone()

    def board_channel_by_alias(self, alias: str) -> sqlite3.Row | None:
        """Lookup by spec token — aliases are unique within the table by constraint."""
        return self._conn.execute(
            "SELECT * FROM board_channels WHERE alias = ?", (alias,),
        ).fetchone()

    def list_board_channels(self) -> list[sqlite3.Row]:
        """Subscription inventory with post stats — mirrors list_channels for the listing surface."""
        return self._conn.execute(
            """
            SELECT b.id, b.board, b.subject_filter, b.thread_num, b.alias, b.added_at, b.last_fetched_at,
                   b.disabled,
                   COUNT(p.id) AS post_count, MAX(p.date) AS latest_post
            FROM board_channels b
            LEFT JOIN board_posts p ON p.channel_id = b.id
            GROUP BY b.id
            ORDER BY COALESCE(b.alias, b.board || '/' || b.subject_filter), b.id
            """
        ).fetchall()

    def touch_board_fetched(self, channel_id: int, when_iso: str) -> None:
        """Record the time of a successful board fetch (even if nothing new arrived)."""
        self._conn.execute(
            "UPDATE board_channels SET last_fetched_at = ? WHERE id = ?",
            (when_iso, channel_id),
        )
        self._conn.commit()

    def set_board_channel_disabled(self, channel_id: int, disabled: bool) -> None:
        """Flip one subscription's v0.51 visibility gate — the board twin of set_channel_disabled,
        read-time only and never consulted by fetch/update. For a watch this entity flag alone decides
        (its tracked thread has no separate gating); for a series it gates the whole scope."""
        self._conn.execute(
            "UPDATE board_channels SET disabled = ? WHERE id = ?",
            (1 if disabled else 0, channel_id),
        )
        self._conn.commit()

    def remove_board_channel(self, channel_id: int) -> bool:
        """Delete a subscription; its posts go with it via FK cascade. Returns True if it existed."""
        cur = self._conn.execute("DELETE FROM board_channels WHERE id = ?", (channel_id,))
        self._conn.commit()
        return cur.rowcount > 0

    # -- board posts ---------------------------------------------------------------

    def add_board_posts(self, channel_id: int, items: Sequence[tuple[int, int, str, str]]) -> int:
        """Insert (thread_num, post_num, date_iso, text) tuples; skip duplicates.

        Returns the number of rows actually inserted — INSERT OR IGNORE keeps overlapping catch-up
        windows harmless, exactly like insert_posts for Telegram channels.
        """
        before = self._conn.total_changes
        self._conn.executemany(
            "INSERT OR IGNORE INTO board_posts (channel_id, thread_num, post_num, date, text) "
            "VALUES (?, ?, ?, ?, ?)",
            [(channel_id, thr, num, date_iso, text) for thr, num, date_iso, text in items],
        )
        self._conn.commit()
        return self._conn.total_changes - before

    def board_thread_watermarks(self, channel_id: int) -> dict[int, int]:
        """{thread_num: MAX(post_num)} per stored thread — the tracked-thread set and each one's
        catch-up cursor in a single pure-DB query. Empty when nothing is stored yet."""
        rows = self._conn.execute(
            "SELECT thread_num, MAX(post_num) AS m FROM board_posts WHERE channel_id = ? GROUP BY thread_num",
            (channel_id,),
        ).fetchall()
        return {int(r["thread_num"]): int(r["m"]) for r in rows}

    def thread_first_post_date(self, channel_id: int, thread_num: int) -> str | None:
        """MIN(date) over one thread's stored posts (ISO-UTC string), or None when nothing is stored.

        The same derivation as the legacy lifecycle backfill — it serves watch adoption (a missing row's
        OP time must never be "now" while real post evidence exists) and the sync heal gate that detects
        an optimistic adoption stamped NOW for a thread whose posts are plainly older."""
        row = self._conn.execute(
            "SELECT MIN(date) AS d FROM board_posts WHERE channel_id = ? AND thread_num = ?",
            (channel_id, thread_num),
        ).fetchone()
        return str(row["d"]) if row is not None and row["d"] is not None else None

    def board_posts_in_range(self, channel_id: int, start_iso: str, end_iso: str, thread_num: int | None = None) -> list[sqlite3.Row]:
        """Posts with start_iso <= date < end_iso (UTC ISO strings), oldest first by post_num —
        the same half-open window contract as posts_in_range. `thread_num` restricts to one
        thread (the unified `-c alias/<thread_num>` scope); None means the whole subscription."""
        sql = ("SELECT thread_num, post_num, date, text FROM board_posts "
               "WHERE channel_id = ? AND date >= ? AND date < ?")
        params: list = [channel_id, start_iso, end_iso]
        if thread_num is not None:
            sql += " AND thread_num = ?"
            params.append(thread_num)
        return self._conn.execute(sql + " ORDER BY post_num", params).fetchall()

    def board_posts_before(self, channel_id: int, end_iso: str, limit: int, thread_num: int | None = None) -> list[sqlite3.Row]:
        """The last `limit` posts strictly before `end_iso`, oldest first by post_num — the
        summarizer's pre-window context (board analog of posts_before). `thread_num` restricts
        to one thread. limit <= 0 returns []."""
        if limit <= 0:
            return []
        sql = ("SELECT thread_num, post_num, date, text FROM board_posts "
               "WHERE channel_id = ? AND date < ?")
        params: list = [channel_id, end_iso]
        if thread_num is not None:
            sql += " AND thread_num = ?"
            params.append(thread_num)
        rows = self._conn.execute(sql + " ORDER BY post_num DESC LIMIT ?", [*params, limit]).fetchall()
        rows.reverse()
        return rows

    def board_posts(self, channel_id: int) -> list[sqlite3.Row]:
        """Every stored post of one subscription, oldest first by post_num — the `board view` source.

        Rows carry thread_num alongside post_num/date/text; renderers shape post_num into their
        message_id slot at the call site (boards have no senders or replies to attribute).
        """
        return self._conn.execute(
            "SELECT thread_num, post_num, date, text FROM board_posts WHERE channel_id = ? ORDER BY post_num",
            (channel_id,),
        ).fetchall()

    # -- board thread lifecycle -------------------------------------------------------

    def adopt_board_thread(self, channel_id: int, thread_num: int, subject: str, created_ts: str) -> None:
        """Upsert one lifecycle row from a live listing entry — adoption of a new match, or metadata
        refresh of an already-tracked one. Seeing a thread in the listing IS the listed ⇒ active rule:
        an existing row keeps its history, gets its cached subject/OP time refreshed and is ensured
        active (a deactivated thread reappearing resumes polling). An empty live subject never erases
        an already-cached title."""
        self._conn.execute(
            """
            INSERT INTO board_threads (channel_id, thread_num, subject, created_ts, active)
            VALUES (?, ?, ?, ?, 1)
            ON CONFLICT(channel_id, thread_num) DO UPDATE SET
                subject    = COALESCE(NULLIF(excluded.subject, ''), board_threads.subject),
                created_ts = excluded.created_ts,
                active     = 1
            """,
            (channel_id, thread_num, subject, created_ts),
        )
        self._conn.commit()

    def set_board_thread_active(self, channel_id: int, thread_num: int, active: bool) -> None:
        """Flip one thread's lifecycle flag — deactivation when a listing pass no longer contains it."""
        self._conn.execute(
            "UPDATE board_threads SET active = ? WHERE channel_id = ? AND thread_num = ?",
            (1 if active else 0, channel_id, thread_num),
        )
        self._conn.commit()

    def set_board_thread_disabled(self, channel_id: int, thread_num: int, disabled: bool) -> None:
        """Flip one tracked thread's v0.51 read-time gate — excluded from the series' view/digest
        grouping with a hidden-count annotation (no bypass at thread granularity; only the
        subscription-level flag has one). Independent of `active`: frozen AND filtered shows both."""
        self._conn.execute(
            "UPDATE board_threads SET disabled = ? WHERE channel_id = ? AND thread_num = ?",
            (1 if disabled else 0, channel_id, thread_num),
        )
        self._conn.commit()

    def list_board_threads(self, channel_id: int, *, include_inactive: bool = True) -> list[sqlite3.Row]:
        """Lifecycle rows of one subscription ordered by OP time ascending (thread number breaks ties) —
        the ordering key for thread-grouped view/digest output and the `board subs` listing."""
        sql = "SELECT * FROM board_threads WHERE channel_id = ?"
        if not include_inactive:
            sql += " AND active = 1"
        return self._conn.execute(sql + " ORDER BY created_ts, thread_num", (channel_id,)).fetchall()

    # -- retention pruning (`tgdigest cleanup`) ------------------------------------------

    def prune_older_than(self, cutoff_iso: str, *, apply: bool = True) -> dict[str, int]:
        """Retention sweep for `tgdigest cleanup`: delete posts STRICTLY older than *cutoff_iso* (UTC ISO text)
        from both providers in ONE transaction — telegram `posts` and board `board_posts` — then evict every
        board thread lifecycle record left with zero stored posts.

        With apply=False nothing is written: the same counts come back for a dry-run preview instead — its
        eviction count means records that WOULD be emptied by the prune (no post at/after the cutoff), not
        ones already empty. Bookmarks/watermarks derive from remaining posts, so emptied scopes re-derive on
        their next fetch (window bootstrap / watermark-less full-fetch top-up). Subscriptions, tokens,
        users/topics caches and digests already written in out/ are never touched here."""
        counts: dict[str, int] = {}
        if apply:
            counts["posts"] = self._conn.execute("DELETE FROM posts WHERE date < ?", (cutoff_iso,)).rowcount
            counts["board_posts"] = self._conn.execute(
                "DELETE FROM board_posts WHERE date < ?", (cutoff_iso,)).rowcount
            # a lifecycle record is empty once no stored post carries its (channel_id, thread_num) pair —
            # old posts are gone by now, so plain NOT EXISTS matches exactly the records emptied above
            counts["thread_records"] = self._conn.execute(
                "DELETE FROM board_threads WHERE NOT EXISTS ("
                "SELECT 1 FROM board_posts bp WHERE bp.channel_id = board_threads.channel_id "
                "AND bp.thread_num = board_threads.thread_num)").rowcount
            self._conn.commit()   # one transaction for the whole sweep — all-or-nothing across providers
        else:
            counts["posts"] = self._conn.execute(
                "SELECT COUNT(*) FROM posts WHERE date < ?", (cutoff_iso,)).fetchone()[0]
            counts["board_posts"] = self._conn.execute(
                "SELECT COUNT(*) FROM board_posts WHERE date < ?", (cutoff_iso,)).fetchone()[0]
            # preview parity: evicted-after == records whose every post falls strictly before the cutoff
            counts["thread_records"] = self._conn.execute(
                "SELECT COUNT(*) FROM board_threads bt WHERE NOT EXISTS ("
                "SELECT 1 FROM board_posts bp WHERE bp.channel_id = bt.channel_id "
                "AND bp.thread_num = bt.thread_num AND bp.date >= ?)", (cutoff_iso,)).fetchone()[0]
        return counts
