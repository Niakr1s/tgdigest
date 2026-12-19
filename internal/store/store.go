// Package store is tgdigest's SQLite storage layer.
//
// Ported semantically from tgdigest/db.py with Go-native internals: a fresh schema with no legacy
// migration path, timestamps stored as INTEGER Unix seconds in UTC (parsed to time.Time at the row
// boundary), typed row structs instead of sqlite3.Row dicts, and batch writes wrapped in
// transactions. The driver is modernc.org/sqlite — pure Go, no cgo — so the CLI stays a statically
// linked CGO_ENABLED=0 binary. Foreign keys are enabled per-connection via DSN pragma; channel
// removal relies on ON DELETE CASCADE for posts/topics.
//
// Store-wide sentinel rule: optional TEXT columns take "" to mean SQL NULL on write (aliases, titles,
// usernames, raw_json); reads return *string with nil = NULL. Nullable INTEGER columns keep *int64 —
// there is no safe zero sentinel for ids.
package store

import (
	"database/sql"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"time"

	_ "modernc.org/sqlite" // driver registration ("sqlite")
)

const inQueryChunk = 500 // keep IN-list parameter counts well under SQLite's variable limit

var schemaStatements = []string{
	`CREATE TABLE IF NOT EXISTS channels (
	    tg_id           INTEGER PRIMARY KEY, -- Telegram channel/chat id
	    username        TEXT,                -- bare username, NULL for private chats
	    title           TEXT,
	    alias           TEXT,                -- short lowercase spec name; = username when one exists, else LLM-generated
	    added_at        INTEGER NOT NULL,    -- Unix seconds UTC
	    last_fetched_at INTEGER              -- Unix seconds UTC of the most recent successful fetch
	)`,
	`CREATE INDEX IF NOT EXISTS idx_channels_username ON channels(username)`,

	`CREATE TABLE IF NOT EXISTS posts (
	    id              INTEGER PRIMARY KEY,
	    channel_tg_id   INTEGER NOT NULL REFERENCES channels(tg_id) ON DELETE CASCADE,
	    message_id      INTEGER NOT NULL,
	    date            INTEGER NOT NULL,    -- Unix seconds UTC of the post
	    text            TEXT NOT NULL DEFAULT '', -- post text or media caption
	    raw_json        TEXT,                -- full Telegram payload, kept for future use
	    reply_to_msg_id INTEGER,             -- parent message id (forum reply-chain link); NULL = top-level/general
	    thread_id       INTEGER,             -- forum topic this post belongs to; NULL = no topic
	    sender_id       INTEGER,             -- peer id of the poster (users cache); NULL = unresolved/not fetched yet
	    UNIQUE(channel_tg_id, message_id)
	)`,
	`CREATE INDEX IF NOT EXISTS idx_posts_channel_date ON posts(channel_tg_id, date)`,
	// thread index separate from the table DDL's concerns; idempotent and cheap on fresh DBs too.
	`CREATE INDEX IF NOT EXISTS idx_posts_thread ON posts(channel_tg_id, thread_id)`,

	// Forum-topic metadata for group chats ("channels with subchats"). Titles are cached here so
	// digests/view stay pure-DB; populated by fetch (thread stamping) and the topics command.
	`CREATE TABLE IF NOT EXISTS topics (
	    tg_id       INTEGER NOT NULL REFERENCES channels(tg_id) ON DELETE CASCADE,
	    topic_id    INTEGER NOT NULL, -- the anchor iter_messages(reply_to=...) accepts
	    title       TEXT,
	    alias       TEXT,             -- short lowercase spec name, unique within its channel; LLM-generated
	    top_message INTEGER,
	    closed      INTEGER NOT NULL DEFAULT 0,
	    fetched_at  INTEGER           -- Unix seconds UTC of the last live enumeration
	)`,

	// Sender identities resolved from message metadata via GetUsers. Global cache: senders are
	// Telegram entities shared across chats, so one row per peer id serves every channel. Rows are
	// cached once and never refreshed (stale by design — keeps repeat fetches at zero extra RPCs);
	// posts with NULL sender_id simply render without an author segment. No FK from posts.sender_id:
	// a deleted or unresolvable sender must never orphan stored posts (same rationale as thread_id).
	`CREATE TABLE IF NOT EXISTS users (
	    tg_id       INTEGER PRIMARY KEY, -- the peer id exactly as it appears in messages.sender_id
	    username    TEXT,                -- bare handle without @; may be freed and reused after deletion
	    first_name  TEXT,
	    last_name   TEXT,
	    title       TEXT,                -- channel/chat title when the sender is not a plain user
	    fetched_at  INTEGER              -- Unix seconds UTC when this identity was resolved
	)`,

	// Partial unique indexes: NULL aliases never collide (SQLite treats them as distinct), and a
	// channel alias is globally unique so `-c <alias>` resolves to exactly one channel, while a topic
	// alias only needs uniqueness within its own group.
	`CREATE UNIQUE INDEX IF NOT EXISTS idx_channels_alias ON channels(alias) WHERE alias IS NOT NULL`,
	`CREATE UNIQUE INDEX IF NOT EXISTS idx_topics_alias ON topics(tg_id, alias) WHERE alias IS NOT NULL`,
}

// Store is a handle on one database file. Safe for sequential use; concurrent writers are serialized
// by the single-connection pool.
type Store struct{ db *sql.DB }

// Open opens (creating if needed) the database at path and ensures the schema. Parent directories are
// created as needed, mirroring how the CLI points --db wherever the user likes.
func Open(path string) (*Store, error) {
	if dir := filepath.Dir(path); dir != "" && dir != "." {
		if err := os.MkdirAll(dir, 0o755); err != nil {
			return nil, fmt.Errorf("cannot create database directory %s: %w", dir, err)
		}
	}
	db, err := sql.Open("sqlite", path+"?_pragma=foreign_keys(1)")
	if err != nil {
		return nil, fmt.Errorf("cannot open database %s: %w", path, err)
	}
	// One connection serializes writers (SQLite allows one anyway) and keeps the FK pragma plus busy
	// behavior predictable once later stages fetch channels in parallel.
	db.SetMaxOpenConns(1)
	if err := db.Ping(); err != nil {
		db.Close()
		return nil, fmt.Errorf("cannot open database %s: %w", path, err)
	}
	for _, stmt := range schemaStatements {
		if _, err := db.Exec(stmt); err != nil {
			db.Close()
			return nil, fmt.Errorf("cannot initialize schema in %s: %w", path, err)
		}
	}
	return &Store{db: db}, nil
}

func (s *Store) Close() error { return s.db.Close() }

// inTx runs fn inside a transaction — commit on success, rollback otherwise. Batch writes go through
// here so partial batches never linger.
func (s *Store) inTx(fn func(tx *sql.Tx) error) error {
	tx, err := s.db.Begin()
	if err != nil {
		return fmt.Errorf("begin transaction: %w", err)
	}
	defer tx.Rollback() // no-op once committed
	if err := fn(tx); err != nil {
		return err
	}
	if err := tx.Commit(); err != nil {
		return fmt.Errorf("commit transaction: %w", err)
	}
	return nil
}

// --- helpers -------------------------------------------------------------------

func unix(t time.Time) int64     { return t.UTC().Unix() }
func fromUnix(v int64) time.Time { return time.Unix(v, 0).UTC() }
func optInt(v *int64) any {
	if v == nil {
		return nil
	}
	return *v
}
func nullText(s string) any {
	if s == "" {
		return nil
	}
	return s
}

// Scan-side converters: nullable columns go through sql.Null* shadows and convert here, so row
// structs expose plain pointers (nil = SQL NULL) without leaning on reflection in database/sql.
func sp(v sql.NullString) *string {
	if !v.Valid {
		return nil
	}
	s := v.String
	return &s
}

func ip(v sql.NullInt64) *int64 {
	if !v.Valid {
		return nil
	}
	i := v.Int64
	return &i
}

func optTime(v sql.NullInt64) *time.Time {
	if !v.Valid {
		return nil
	}
	t := fromUnix(v.Int64)
	return &t
}

// idChunks splits ids into slices of at most n, dropping zero values (never a real Telegram id —
// the Python falsy filter did the same for sender lookups).
func idChunks(ids []int64, n int) [][]int64 {
	clean := make([]int64, 0, len(ids))
	for _, id := range ids {
		if id != 0 {
			clean = append(clean, id)
		}
	}
	var out [][]int64
	for i := 0; i < len(clean); i += n {
		out = append(out, clean[i:min(i+n, len(clean))])
	}
	return out
}

func placeholders(n int) string { return strings.Repeat("?,", n-1) + "?" }

// --- channels ------------------------------------------------------------------

// AddChannel inserts or updates a channel. Username is always overwritten on conflict ("" clears it);
// title only fills in when the new value is non-empty (COALESCE). added_at is stamped once, at insert.
func (s *Store) AddChannel(tgID int64, username, title string) error {
	_, err := s.db.Exec(
		`INSERT INTO channels (tg_id, username, title, added_at) VALUES (?, ?, ?, ?)
		 ON CONFLICT(tg_id) DO UPDATE SET
		    username = excluded.username,
		    title    = COALESCE(excluded.title, channels.title)`,
		tgID, nullText(username), nullText(title), time.Now().Unix(),
	)
	if err != nil {
		return fmt.Errorf("cannot add channel %d: %w", tgID, err)
	}
	return nil
}

// TouchFetched records the time of a successful fetch (even if nothing new arrived).
func (s *Store) TouchFetched(tgID int64) error {
	if _, err := s.db.Exec(`UPDATE channels SET last_fetched_at = ? WHERE tg_id = ?`, time.Now().Unix(), tgID); err != nil {
		return fmt.Errorf("cannot mark channel %d fetched: %w", tgID, err)
	}
	return nil
}

// ChannelRow is one row of ListChannels.
type ChannelRow struct {
	TgID          int64
	Username      *string
	Title         *string
	Alias         *string
	PostCount     int64
	LatestPost    *time.Time // nil when the channel has no posts yet
	LastFetchedAt *time.Time
}

// ListChannels returns every stored channel with post statistics, ordered by display name then id.
func (s *Store) ListChannels() ([]ChannelRow, error) {
	rows, err := s.db.Query(`
		SELECT c.tg_id, c.username, c.title, c.alias,
		       COUNT(p.id), MAX(p.date), c.last_fetched_at
		FROM channels c
		LEFT JOIN posts p ON p.channel_tg_id = c.tg_id
		GROUP BY c.tg_id
		ORDER BY COALESCE(c.title, c.username), c.tg_id`)
	if err != nil {
		return nil, fmt.Errorf("list channels: %w", err)
	}
	defer rows.Close()
	var out []ChannelRow
	for rows.Next() {
		var (
			c                      ChannelRow
			username, title, alias sql.NullString
			latest, fetched        sql.NullInt64
		)
		if err := rows.Scan(&c.TgID, &username, &title, &alias, &c.PostCount, &latest, &fetched); err != nil {
			return nil, fmt.Errorf("scan channel: %w", err)
		}
		c.Username, c.Title, c.Alias = sp(username), sp(title), sp(alias)
		c.LatestPost = optTime(latest)
		c.LastFetchedAt = optTime(fetched)
		out = append(out, c)
	}
	if err := rows.Err(); err != nil {
		return nil, fmt.Errorf("list channels: %w", err)
	}
	return out, nil
}

// ChannelAlias returns the channel's spec alias, or nil when unset/unknown.
func (s *Store) ChannelAlias(tgID int64) (*string, error) {
	var v sql.NullString
	err := s.db.QueryRow(`SELECT alias FROM channels WHERE tg_id = ?`, tgID).Scan(&v)
	if err == sql.ErrNoRows {
		return nil, nil // unknown channel: same answer as a NULL alias
	}
	if err != nil {
		return nil, fmt.Errorf("channel alias %d: %w", tgID, err)
	}
	return sp(v), nil
}

// SetChannelAlias assigns or clears ("" clears to NULL) a channel's spec alias. The partial unique
// index rejects duplicates — callers evict/validate first; a constraint error here means a bug upstream.
func (s *Store) SetChannelAlias(tgID int64, alias string) error {
	if _, err := s.db.Exec(`UPDATE channels SET alias = ? WHERE tg_id = ?`, nullText(alias), tgID); err != nil {
		return fmt.Errorf("set channel alias: %w", err)
	}
	return nil
}

// RemoveChannel deletes a channel row; its posts and topics go with it via FK cascade. Returns whether
// the channel existed. Written digest files are never touched — they are user artifacts.
func (s *Store) RemoveChannel(tgID int64) (bool, error) {
	res, err := s.db.Exec(`DELETE FROM channels WHERE tg_id = ?`, tgID)
	if err != nil {
		return false, fmt.Errorf("remove channel %d: %w", tgID, err)
	}
	n, err := res.RowsAffected()
	if err != nil {
		return false, fmt.Errorf("remove channel %d: %w", tgID, err)
	}
	return n > 0, nil
}

// --- posts -----------------------------------------------------------------------

// PostInsert is one post pending storage. Text keeps "" as empty text (the column is NOT NULL); only
// RawJSON treats "" as SQL NULL.
type PostInsert struct {
	MessageID int64
	Date      time.Time // stored as Unix seconds UTC
	Text      string
	RawJSON   string // "" stores SQL NULL
}

// InsertPosts inserts posts, skipping duplicates; returns the number of rows actually inserted.
func (s *Store) InsertPosts(tgID int64, items []PostInsert) (int, error) {
	if len(items) == 0 {
		return 0, nil
	}
	inserted := 0
	err := s.inTx(func(tx *sql.Tx) error {
		stmt, err := tx.Prepare(`INSERT OR IGNORE INTO posts
			(channel_tg_id, message_id, date, text, raw_json) VALUES (?, ?, ?, ?, ?)`)
		if err != nil {
			return fmt.Errorf("prepare insert: %w", err)
		}
		defer stmt.Close()
		for _, it := range items {
			res, err := stmt.Exec(tgID, it.MessageID, unix(it.Date), it.Text, nullText(it.RawJSON))
			if err != nil {
				return fmt.Errorf("insert post %d: %w", it.MessageID, err)
			}
			n, _ := res.RowsAffected()
			inserted += int(n)
		}
		return nil
	})
	if err != nil {
		return 0, err
	}
	return inserted, nil
}

// MaxMessageID returns the channel's highest stored message id — the catch-up bookmark (0 when empty).
func (s *Store) MaxMessageID(tgID int64) (int64, error) {
	var m int64 // COALESCE guarantees non-NULL even for unknown channels
	if err := s.db.QueryRow(`SELECT COALESCE(MAX(message_id), 0) FROM posts WHERE channel_tg_id = ?`, tgID).Scan(&m); err != nil {
		return 0, fmt.Errorf("max message id %d: %w", tgID, err)
	}
	return m, nil
}

// PostRow is one stored post. Date is UTC; the nullable columns keep NULL meaning NULL.
type PostRow struct {
	MessageID    int64
	Date         time.Time
	Text         string
	SenderID     *int64
	ThreadID     *int64
	ReplyToMsgID *int64
}

// PostsInRange returns posts with start <= date < end (half-open), ordered by message id. threadID
// restricts to one forum topic — posts without that stamp are excluded; nil means the whole channel,
// which includes untopic'd posts. Rows carry thread_id so callers can group results without another query.
func (s *Store) PostsInRange(tgID int64, start, end time.Time, threadID *int64) ([]PostRow, error) {
	q := `SELECT message_id, date, text, sender_id, thread_id, reply_to_msg_id
	      FROM posts WHERE channel_tg_id = ? AND date >= ? AND date < ?`
	args := []any{tgID, unix(start), unix(end)}
	if threadID != nil {
		q += ` AND thread_id = ?`
		args = append(args, *threadID)
	}
	return s.queryPosts(q+` ORDER BY message_id`, args...)
}

// ChannelPosts returns every stored post of one channel (optionally one forum topic), oldest first —
// the view command's source.
func (s *Store) ChannelPosts(tgID int64, threadID *int64) ([]PostRow, error) {
	q := `SELECT message_id, date, text, sender_id, thread_id, reply_to_msg_id FROM posts WHERE channel_tg_id = ?`
	args := []any{tgID}
	if threadID != nil {
		q += ` AND thread_id = ?`
		args = append(args, *threadID)
	}
	return s.queryPosts(q+` ORDER BY message_id`, args...)
}

func (s *Store) queryPosts(query string, args ...any) ([]PostRow, error) {
	rows, err := s.db.Query(query, args...)
	if err != nil {
		return nil, fmt.Errorf("query posts: %w", err)
	}
	defer rows.Close()
	var out []PostRow
	for rows.Next() {
		var (
			p                       PostRow
			d                       int64
			sender, thread, replyTo sql.NullInt64
		)
		if err := rows.Scan(&p.MessageID, &d, &p.Text, &sender, &thread, &replyTo); err != nil {
			return nil, fmt.Errorf("scan post: %w", err)
		}
		p.Date = fromUnix(d)
		p.SenderID, p.ThreadID, p.ReplyToMsgID = ip(sender), ip(thread), ip(replyTo)
		out = append(out, p)
	}
	if err := rows.Err(); err != nil {
		return nil, fmt.Errorf("query posts: %w", err)
	}
	return out, nil
}

// --- forum topics ------------------------------------------------------------------

// TopicInsert is one cached topic row pending replacement. Title "" stores SQL NULL; a nil TopMessage
// stores SQL NULL.
type TopicInsert struct {
	TopicID    int64
	Title      string
	TopMessage *int64
	Closed     bool
	FetchedAt  time.Time // Unix seconds UTC of the live enumeration
}

// ReplaceTopics atomically replaces one channel's cached topic metadata (DELETE+INSERT in one tx).
// Post thread stamps are deliberately NOT cleaned up here: a deleted/renamed topic keeps its posts'
// historical stamp, which simply matches no live topic anymore — thread_id has no FK to this table by
// design. Generated aliases ride across the replace via the old-rows map; a vanished topic takes its
// alias with it, which is exactly right since an alias only ever resolves inside this channel.
func (s *Store) ReplaceTopics(tgID int64, items []TopicInsert) error {
	return s.inTx(func(tx *sql.Tx) error {
		old := map[int64]string{}
		rows, err := tx.Query(`SELECT topic_id, alias FROM topics WHERE tg_id = ? AND alias IS NOT NULL`, tgID)
		if err != nil {
			return fmt.Errorf("read old topic aliases: %w", err)
		}
		for rows.Next() { // fully consume + close before mutating: one shared connection underneath
			var tid int64
			var alias *string
			if err := rows.Scan(&tid, &alias); err != nil {
				rows.Close()
				return fmt.Errorf("scan old topic alias: %w", err)
			}
			if alias != nil {
				old[tid] = *alias
			}
		}
		if err := rows.Err(); err != nil {
			rows.Close()
			return fmt.Errorf("read old topic aliases: %w", err)
		}
		rows.Close()

		if _, err := tx.Exec(`DELETE FROM topics WHERE tg_id = ?`, tgID); err != nil {
			return fmt.Errorf("clear topics %d: %w", tgID, err)
		}
		stmt, err := tx.Prepare(`INSERT INTO topics
			(tg_id, topic_id, title, alias, top_message, closed, fetched_at) VALUES (?, ?, ?, ?, ?, ?, ?)`)
		if err != nil {
			return fmt.Errorf("prepare topic insert: %w", err)
		}
		defer stmt.Close()
		for _, it := range items {
			closed := int64(0)
			if it.Closed {
				closed = 1
			}
			if _, err := stmt.Exec(tgID, it.TopicID, nullText(it.Title), nullText(old[it.TopicID]),
				optInt(it.TopMessage), closed, unix(it.FetchedAt)); err != nil {
				return fmt.Errorf("insert topic %d: %w", it.TopicID, err)
			}
		}
		return nil
	})
}

// TopicRow is one cached topic. Closed arrives as SQLite's 0/1 integer and converts here.
type TopicRow struct {
	TopicID    int64
	Title      *string
	Alias      *string
	TopMessage *int64
	Closed     bool
	FetchedAt  *time.Time
}

// ListTopics returns the cached topic rows of one channel, ordered by topic id.
func (s *Store) ListTopics(tgID int64) ([]TopicRow, error) {
	rows, err := s.db.Query(`SELECT topic_id, title, alias, top_message, closed, fetched_at
		FROM topics WHERE tg_id = ? ORDER BY topic_id`, tgID)
	if err != nil {
		return nil, fmt.Errorf("list topics %d: %w", tgID, err)
	}
	defer rows.Close()
	var out []TopicRow
	for rows.Next() {
		var (
			t                   TopicRow
			title, alias        sql.NullString
			topMessage, fetched sql.NullInt64
			closed              int64
		)
		if err := rows.Scan(&t.TopicID, &title, &alias, &topMessage, &closed, &fetched); err != nil {
			return nil, fmt.Errorf("scan topic: %w", err)
		}
		t.Title, t.Alias = sp(title), sp(alias)
		t.TopMessage = ip(topMessage)
		t.Closed = closed != 0
		t.FetchedAt = optTime(fetched)
		out = append(out, t)
	}
	if err := rows.Err(); err != nil {
		return nil, fmt.Errorf("list topics %d: %w", tgID, err)
	}
	return out, nil
}

// TopicTitle returns one topic's cached title, or nil (unknown topic or NULL title).
func (s *Store) TopicTitle(tgID, topicID int64) (*string, error) {
	var v sql.NullString
	err := s.db.QueryRow(`SELECT title FROM topics WHERE tg_id = ? AND topic_id = ?`, tgID, topicID).Scan(&v)
	if err == sql.ErrNoRows {
		return nil, nil
	}
	if err != nil {
		return nil, fmt.Errorf("topic title %d/%d: %w", tgID, topicID, err)
	}
	return sp(v), nil
}

// TopicAlias returns one topic's spec alias, or nil.
func (s *Store) TopicAlias(tgID, topicID int64) (*string, error) {
	var v sql.NullString
	err := s.db.QueryRow(`SELECT alias FROM topics WHERE tg_id = ? AND topic_id = ?`, tgID, topicID).Scan(&v)
	if err == sql.ErrNoRows {
		return nil, nil
	}
	if err != nil {
		return nil, fmt.Errorf("topic alias %d/%d: %w", tgID, topicID, err)
	}
	return sp(v), nil
}

// TopicIDForAlias is the reverse lookup for CHANNEL/TOPIC_ALIAS specs — the numeric anchor inside one
// channel. Aliases are unique only within a channel; scoping by tg_id keeps two channels' "news" apart.
func (s *Store) TopicIDForAlias(tgID int64, alias string) (*int64, error) {
	var v sql.NullInt64
	err := s.db.QueryRow(`SELECT topic_id FROM topics WHERE tg_id = ? AND alias = ?`, tgID, alias).Scan(&v)
	if err == sql.ErrNoRows {
		return nil, nil
	}
	if err != nil {
		return nil, fmt.Errorf("topic id for alias %d/%s: %w", tgID, alias, err)
	}
	return ip(v), nil
}

// SetTopicAlias assigns or clears ("" clears to NULL) a cached topic's spec alias. Uniqueness within
// the channel is enforced by the partial index; callers evict/validate first.
func (s *Store) SetTopicAlias(tgID, topicID int64, alias string) error {
	if _, err := s.db.Exec(`UPDATE topics SET alias = ? WHERE tg_id = ? AND topic_id = ?`,
		nullText(alias), tgID, topicID); err != nil {
		return fmt.Errorf("set topic alias: %w", err)
	}
	return nil
}

// TopicPostCounts returns the stored-post count per thread stamp for one channel (only non-NULL stamps).
func (s *Store) TopicPostCounts(tgID int64) (map[int64]int64, error) {
	rows, err := s.db.Query(`SELECT thread_id, COUNT(*) FROM posts
		WHERE channel_tg_id = ? AND thread_id IS NOT NULL GROUP BY thread_id`, tgID)
	if err != nil {
		return nil, fmt.Errorf("topic post counts %d: %w", tgID, err)
	}
	defer rows.Close()
	out := map[int64]int64{}
	for rows.Next() {
		var tid, n int64
		if err := rows.Scan(&tid, &n); err != nil {
			return nil, fmt.Errorf("scan topic post count: %w", err)
		}
		out[tid] = n
	}
	if err := rows.Err(); err != nil {
		return nil, fmt.Errorf("topic post counts %d: %w", tgID, err)
	}
	return out, nil
}

// PostLink is the stored reply/thread pair for one message.
type PostLink struct {
	ReplyToMsgID *int64
	ThreadID     *int64
}

// PostLinks returns (reply_to_msg_id, thread_id) for given stored message ids — the cross-run fallback
// for forum reply-chain resolution. Ids not present in the DB are simply absent from the map.
func (s *Store) PostLinks(tgID int64, messageIDs []int64) (map[int64]PostLink, error) {
	out := map[int64]PostLink{}
	for _, chunk := range idChunks(messageIDs, inQueryChunk) {
		q := `SELECT message_id, reply_to_msg_id, thread_id FROM posts
		      WHERE channel_tg_id = ? AND message_id IN (` + placeholders(len(chunk)) + `)`
		args := append([]any{tgID}, toArgs(chunk)...)
		rows, err := s.db.Query(q, args...)
		if err != nil {
			return nil, fmt.Errorf("post links %d: %w", tgID, err)
		}
		for rows.Next() {
			var (
				mid             int64
				replyTo, thread sql.NullInt64
			)
			if err := rows.Scan(&mid, &replyTo, &thread); err != nil {
				rows.Close()
				return nil, fmt.Errorf("scan post link: %w", err)
			}
			out[mid] = PostLink{ReplyToMsgID: ip(replyTo), ThreadID: ip(thread)}
		}
		if err := rows.Err(); err != nil {
			rows.Close()
			return nil, fmt.Errorf("post links %d: %w", tgID, err)
		}
		rows.Close()
	}
	return out, nil
}

// ThreadStamp is one post's freshly downloaded reply/thread link. The two pointers have DIFFERENT
// semantics — reply_to_msg_id always overwrites with the fresh value (nil = "no parent" clears it),
// while thread_id is COALESCE-additive only: nil means "this run could not resolve the chain", which
// must never erase an earlier stamp. Topic membership is immutable; a topic-less re-fetch keeps history.
type ThreadStamp struct {
	MessageID    int64
	ReplyToMsgID *int64
	ThreadID     *int64
}

// RecordThreadInfo persists reply-chain links and resolved forum topics for downloaded posts, and
// returns rows changed — the null-safe WHERE skips rows already carrying exactly these values, so the
// count means "newly stamped/healed".
func (s *Store) RecordThreadInfo(tgID int64, stamps []ThreadStamp) (int, error) {
	if len(stamps) == 0 {
		return 0, nil
	}
	changed := 0
	err := s.inTx(func(tx *sql.Tx) error {
		stmt, err := tx.Prepare(`UPDATE posts SET reply_to_msg_id = ?, thread_id = COALESCE(?, thread_id)
			WHERE channel_tg_id = ? AND message_id = ?
			AND (reply_to_msg_id IS NOT ? OR (thread_id IS NULL AND ? IS NOT NULL))`)
		if err != nil {
			return fmt.Errorf("prepare stamp: %w", err)
		}
		defer stmt.Close()
		for _, st := range stamps {
			rep, thr := optInt(st.ReplyToMsgID), optInt(st.ThreadID)
			res, err := stmt.Exec(rep, thr, tgID, st.MessageID, rep, thr)
			if err != nil {
				return fmt.Errorf("stamp post %d: %w", st.MessageID, err)
			}
			n, _ := res.RowsAffected()
			changed += int(n)
		}
		return nil
	})
	if err != nil {
		return 0, err
	}
	return changed, nil
}

// --- senders -------------------------------------------------------------------------

// UserInsert is one resolved sender identity. Text fields use the "" = SQL NULL sentinel; empty names
// simply fall through to the unknown(<id>) label fallback at render time.
type UserInsert struct {
	TgID      int64
	Username  string
	FirstName string
	LastName  string
	Title     string
	FetchedAt time.Time // Unix seconds UTC of resolution
}

// CacheSenders inserts resolved sender identities; existing rows are never touched (cache-once by
// design: a cached handle survives later renames/deletions — accepted staleness that keeps repeat
// fetches at zero extra RPCs). Returns the number of newly inserted rows. There is deliberately no
// "deleted" marker: label logic only needs the names the API returned ("Deleted Account" flows through
// the generic path).
func (s *Store) CacheSenders(users []UserInsert) (int, error) {
	if len(users) == 0 {
		return 0, nil
	}
	inserted := 0
	err := s.inTx(func(tx *sql.Tx) error {
		stmt, err := tx.Prepare(`INSERT OR IGNORE INTO users (tg_id, username, first_name, last_name, title, fetched_at)
			VALUES (?, ?, ?, ?, ?, ?)`)
		if err != nil {
			return fmt.Errorf("prepare user insert: %w", err)
		}
		defer stmt.Close()
		for _, u := range users {
			res, err := stmt.Exec(u.TgID, nullText(u.Username), nullText(u.FirstName),
				nullText(u.LastName), nullText(u.Title), unix(u.FetchedAt))
			if err != nil {
				return fmt.Errorf("cache user %d: %w", u.TgID, err)
			}
			n, _ := res.RowsAffected()
			inserted += int(n)
		}
		return nil
	})
	if err != nil {
		return 0, err
	}
	return inserted, nil
}

// CachedSenderIDs reports which of the given peer ids already have a cached identity (chunked IN-query;
// absent from the map = not cached).
func (s *Store) CachedSenderIDs(ids []int64) (map[int64]bool, error) {
	found := map[int64]bool{}
	for _, chunk := range idChunks(ids, inQueryChunk) {
		q := `SELECT tg_id FROM users WHERE tg_id IN (` + placeholders(len(chunk)) + `)`
		rows, err := s.db.Query(q, toArgs(chunk)...)
		if err != nil {
			return nil, fmt.Errorf("cached sender ids: %w", err)
		}
		for rows.Next() {
			var id int64
			if err := rows.Scan(&id); err != nil {
				rows.Close()
				return nil, fmt.Errorf("scan cached sender id: %w", err)
			}
			found[id] = true
		}
		if err := rows.Err(); err != nil {
			rows.Close()
			return nil, fmt.Errorf("cached sender ids: %w", err)
		}
		rows.Close()
	}
	return found, nil
}

// UserRow is a cached identity without its id (the map key carries that).
type UserRow struct {
	Username  *string
	FirstName *string
	LastName  *string
	Title     *string
}

// SenderRows returns the cached identities for the given peer ids — the read-time source for author
// labels. Ids without a cache row are absent from the map.
func (s *Store) SenderRows(ids []int64) (map[int64]UserRow, error) {
	out := map[int64]UserRow{}
	for _, chunk := range idChunks(ids, inQueryChunk) {
		q := `SELECT tg_id, username, first_name, last_name, title FROM users WHERE tg_id IN (` +
			placeholders(len(chunk)) + `)`
		rows, err := s.db.Query(q, toArgs(chunk)...)
		if err != nil {
			return nil, fmt.Errorf("sender rows: %w", err)
		}
		for rows.Next() {
			var (
				id                           int64
				username, first, last, title sql.NullString
			)
			if err := rows.Scan(&id, &username, &first, &last, &title); err != nil {
				rows.Close()
				return nil, fmt.Errorf("scan sender row: %w", err)
			}
			out[id] = UserRow{Username: sp(username), FirstName: sp(first), LastName: sp(last), Title: sp(title)}
		}
		if err := rows.Err(); err != nil {
			rows.Close()
			return nil, fmt.Errorf("sender rows: %w", err)
		}
		rows.Close()
	}
	return out, nil
}

// SenderStamp stamps one post's poster. sender_id is immutable per message on Telegram's side, so this
// is a plain overwrite; the null-safe WHERE skips identical values — window re-fetches heal legacy NULL
// senders in one pass without touching unchanged rows.
type SenderStamp struct {
	MessageID int64
	SenderID  int64
}

// RecordSenders stamps posts.sender_id from freshly downloaded messages and returns rows changed
// (newly stamped/healed).
func (s *Store) RecordSenders(tgID int64, senders []SenderStamp) (int, error) {
	if len(senders) == 0 {
		return 0, nil
	}
	changed := 0
	err := s.inTx(func(tx *sql.Tx) error {
		stmt, err := tx.Prepare(`UPDATE posts SET sender_id = ? WHERE channel_tg_id = ? AND message_id = ? AND sender_id IS NOT ?`)
		if err != nil {
			return fmt.Errorf("prepare sender stamp: %w", err)
		}
		defer stmt.Close()
		for _, st := range senders {
			res, err := stmt.Exec(st.SenderID, tgID, st.MessageID, st.SenderID)
			if err != nil {
				return fmt.Errorf("stamp sender of post %d: %w", st.MessageID, err)
			}
			n, _ := res.RowsAffected()
			changed += int(n)
		}
		return nil
	})
	if err != nil {
		return 0, err
	}
	return changed, nil
}

func toArgs(ids []int64) []any {
	out := make([]any, len(ids))
	for i, id := range ids {
		out[i] = id
	}
	return out
}
