package store

import (
	"path/filepath"
	"testing"
	"time"
)

// base is a fixed reference instant; every test date derives from it so assertions are exact.
var base = time.Date(2026, 12, 15, 12, 0, 0, 0, time.UTC)

func newStore(t *testing.T) *Store {
	t.Helper()
	s, err := Open(filepath.Join(t.TempDir(), "tgdigest.db"))
	if err != nil {
		t.Fatalf("Open: %v", err)
	}
	t.Cleanup(func() { s.Close() })
	return s
}

func strp(s string) *string { return &s }
func i64p(v int64) *int64   { return &v }

// deref renders nullable pointers for readable failures ("<nil>" vs value).
func deref(s *string) string {
	if s == nil {
		return "<nil>"
	}
	return *s
}

func derefI(p *int64) int64 {
	if p == nil {
		return -1 // no valid Telegram id is ever -1; safe sentinel for test output
	}
	return *p
}

func addPosts(t *testing.T, s *Store, tgID int64, items ...PostInsert) {
	t.Helper()
	if _, err := s.InsertPosts(tgID, items); err != nil {
		t.Fatalf("InsertPosts: %v", err)
	}
}

func TestOpenCreatesSchemaNestedDirAndReopen(t *testing.T) {
	dir := t.TempDir()
	nested := filepath.Join(dir, "a", "b", "deep.db") // parent dirs must be created like the Python open_db did
	s, err := Open(nested)
	if err != nil {
		t.Fatalf("Open nested: %v", err)
	}
	if chans, err := s.ListChannels(); err != nil || len(chans) != 0 {
		t.Errorf("fresh store channels = %v (%v)", chans, err)
	}
	if err := s.AddChannel(1, "chan1", "One"); err != nil {
		t.Fatal(err)
	}
	addPosts(t, s, 1, PostInsert{MessageID: 7, Date: base, Text: "x"})
	if err := s.Close(); err != nil {
		t.Fatalf("close: %v", err)
	}

	s2, err := Open(nested) // reopen: CREATE IF NOT EXISTS is a no-op over existing tables; data must survive
	if err != nil {
		t.Fatalf("reopen: %v", err)
	}
	defer s2.Close()
	chans, err := s2.ListChannels()
	if err != nil || len(chans) != 1 || chans[0].PostCount != 1 {
		t.Errorf("after reopen = %+v (%v)", chans, err)
	}
	posts, err := s2.ChannelPosts(1, nil)
	if err != nil || len(posts) != 1 || posts[0].Text != "x" {
		t.Errorf("post did not survive reopen: %v (%v)", posts, err)
	}
	if got, err := s2.ChannelPosts(42, nil); err != nil || len(got) != 0 { // unknown channel: clean empty result
		t.Errorf("unknown channel query = %v (%v)", got, err)
	}
}

func TestAddChannelUpsertAndTouch(t *testing.T) {
	s := newStore(t)
	if err := s.AddChannel(100, "durov", "Durov Channel"); err != nil {
		t.Fatalf("add: %v", err)
	}

	chans, _ := s.ListChannels()
	if len(chans) != 1 || deref(chans[0].Username) != "durov" || deref(chans[0].Title) != "Durov Channel" {
		t.Fatalf("after first add = %+v", chans)
	}
	if chans[0].LastFetchedAt != nil {
		t.Error("last_fetched_at should start NULL")
	}

	// Conflict update: username always overwritten, title updated when non-empty.
	if err := s.AddChannel(100, "durov2", "New Title"); err != nil {
		t.Fatalf("re-add: %v", err)
	}
	chans, _ = s.ListChannels()
	if deref(chans[0].Username) != "durov2" || deref(chans[0].Title) != "New Title" {
		t.Errorf("after re-add = %+v", chans[0])
	}

	// Empty title means NULL on the way in -> COALESCE keeps the stored one.
	if err := s.AddChannel(100, "durov3", ""); err != nil {
		t.Fatalf("re-add empty title: %v", err)
	}
	chans, _ = s.ListChannels()
	if deref(chans[0].Username) != "durov3" || deref(chans[0].Title) != "New Title" {
		t.Errorf("empty-title re-add = %+v", chans[0])
	}

	// Empty username is NOT protected by COALESCE — it clears the column (inherited upsert quirk),
	// while the non-empty title replaces as usual.
	if err := s.AddChannel(100, "", "Still here"); err != nil {
		t.Fatalf("re-add empty username: %v", err)
	}
	chans, _ = s.ListChannels()
	if chans[0].Username != nil || deref(chans[0].Title) != "Still here" {
		t.Errorf("empty-username re-add: username=%q title=%q", deref(chans[0].Username), deref(chans[0].Title))
	}

	if err := s.TouchFetched(100); err != nil {
		t.Fatalf("touch: %v", err)
	}
	chans, _ = s.ListChannels()
	if chans[0].LastFetchedAt == nil || !chans[0].LastFetchedAt.After(base.Add(-time.Hour)) {
		t.Errorf("last_fetched_at not stamped: %v", chans[0].LastFetchedAt)
	}
}

func TestRemoveChannelCascadesPostsAndTopics(t *testing.T) {
	s := newStore(t)
	if err := s.AddChannel(7, "chan7", "Seven"); err != nil {
		t.Fatal(err)
	}
	addPosts(t, s, 7, PostInsert{MessageID: 1, Date: base, Text: "a"}, PostInsert{MessageID: 2, Date: base, Text: "b"})
	top := int64(11)
	if err := s.ReplaceTopics(7, []TopicInsert{{TopicID: 3, Title: "T", TopMessage: &top, FetchedAt: base}}); err != nil {
		t.Fatal(err)
	}

	gone, err := s.RemoveChannel(7)
	if err != nil || !gone {
		t.Fatalf("remove existing = %v (%v)", gone, err)
	}
	// FK cascade (foreign_keys pragma via DSN): posts and topics must have gone with the channel.
	if posts, _ := s.ChannelPosts(7, nil); len(posts) != 0 {
		t.Errorf("posts survived cascade: %d", len(posts))
	}
	if tops, _ := s.ListTopics(7); len(tops) != 0 {
		t.Errorf("topics survived cascade: %d", len(tops))
	}
	if counts, _ := s.TopicPostCounts(7); len(counts) != 0 {
		t.Errorf("post counts survived cascade: %v", counts)
	}

	gone, err = s.RemoveChannel(7) // second removal: nothing to delete
	if err != nil || gone {
		t.Errorf("remove unknown = %v (%v), want false", gone, err)
	}
}

func TestListChannelsOrderingAndStats(t *testing.T) {
	s := newStore(t)
	for _, c := range []struct {
		id       int64
		username string
		title    string
	}{
		{1, "zeta", ""},
		{2, "beta", ""},
		{5, "", "AaTitle"},
	} {
		if err := s.AddChannel(c.id, c.username, c.title); err != nil {
			t.Fatal(err)
		}
	}
	addPosts(t, s, 1, PostInsert{MessageID: 1, Date: base.Add(-48 * time.Hour), Text: "old"},
		PostInsert{MessageID: 2, Date: base.Add(-24 * time.Hour), Text: "new"})
	addPosts(t, s, 5, PostInsert{MessageID: 9, Date: base, Text: "five"})
	if err := s.TouchFetched(2); err != nil {
		t.Fatal(err)
	}

	chans, err := s.ListChannels()
	if err != nil {
		t.Fatalf("list: %v", err)
	}
	// ORDER BY COALESCE(title, username): "AaTitle" < "beta" < "zeta" in SQLite's binary collation.
	wantIDs := []int64{5, 2, 1}
	if len(chans) != len(wantIDs) {
		t.Fatalf("channels = %d rows (%+v), want %d", len(chans), chans, len(wantIDs))
	}
	for i := range chans {
		if chans[i].TgID != wantIDs[i] {
			got := make([]int64, len(chans))
			for j, c := range chans {
				got[j] = c.TgID
			}
			t.Fatalf("order = %v, want ids %v", got, wantIDs)
		}
	}
	if chans[0].PostCount != 1 || !chans[0].LatestPost.Equal(base) {
		t.Errorf("channel 5 stats = count %d latest %v", chans[0].PostCount, chans[0].LatestPost)
	}
	if chans[1].LastFetchedAt == nil {
		t.Error("touched channel should show last_fetched_at")
	}
	if chans[2].PostCount != 2 || !chans[2].LatestPost.Equal(base.Add(-24*time.Hour)) {
		t.Errorf("channel 1 stats = count %d latest %v", chans[2].PostCount, chans[2].LatestPost)
	}
	for _, c := range chans {
		if c.TgID != 2 && c.LastFetchedAt != nil {
			t.Errorf("untouched channel %d has last_fetched_at", c.TgID)
		}
	}
}

func TestInsertPostsDedupeAndBookmark(t *testing.T) {
	s := newStore(t)
	if err := s.AddChannel(9, "chan9", "Nine"); err != nil { // posts FK-cascade from channels: seed first
		t.Fatal(err)
	}

	n, err := s.InsertPosts(9, []PostInsert{
		{MessageID: 5, Date: base.Add(-time.Hour), Text: "five"},
		{MessageID: 2, Date: base.Add(-2 * time.Hour), Text: "two"},
	})
	if err != nil || n != 2 {
		t.Fatalf("first insert = %d (%v)", n, err)
	}
	m, err := s.MaxMessageID(9)
	if err != nil || m != 5 {
		t.Errorf("bookmark = %d (%v), want 5", m, err)
	}

	// Exact re-run: idempotent upsert — zero new rows.
	n, err = s.InsertPosts(9, []PostInsert{
		{MessageID: 5, Date: base.Add(-time.Hour), Text: "five"},
		{MessageID: 2, Date: base.Add(-2 * time.Hour), Text: "two"},
	})
	if err != nil || n != 0 {
		t.Errorf("re-insert = %d (%v), want 0", n, err)
	}

	// Mixed batch counts only the new row; duplicates within ONE batch also collapse.
	n, err = s.InsertPosts(9, []PostInsert{
		{MessageID: 2, Date: base.Add(-2 * time.Hour), Text: "two"},
		{MessageID: 7, Date: base, Text: "seven-a"},
		{MessageID: 7, Date: base, Text: "seven-b"}, // same message id twice in one batch -> ignored
	})
	if err != nil || n != 1 {
		t.Errorf("mixed insert = %d (%v), want 1", n, err)
	}
	m, _ = s.MaxMessageID(9)
	if m != 7 {
		t.Errorf("bookmark after mixed = %d, want 7", m)
	}

	n, err = s.InsertPosts(9, nil) // empty batch: clean no-op
	if err != nil || n != 0 {
		t.Errorf("empty insert = %d (%v)", n, err)
	}

	// Unknown channel bookmark is 0, not an error.
	m, err = s.MaxMessageID(12345)
	if err != nil || m != 0 {
		t.Errorf("unknown bookmark = %d (%v), want 0", m, err)
	}

	posts, _ := s.ChannelPosts(9, nil)
	if len(posts) != 3 { // m2 kept its FIRST text; the batch duplicate never landed
		t.Fatalf("stored posts = %d, want 3", len(posts))
	}
	for _, p := range posts {
		if p.MessageID == 7 && p.Text != "seven-a" {
			t.Errorf("duplicate within batch overwrote: text = %q", p.Text)
		}
	}
}

func TestPostsInRangeHalfOpenAndOrder(t *testing.T) {
	s := newStore(t)
	if err := s.AddChannel(9, "chan9", "Nine"); err != nil {
		t.Fatal(err)
	}
	// Insert out of message-id order to pin ORDER BY message_id, not insertion or date luck.
	addPosts(t, s, 9,
		PostInsert{MessageID: 4, Date: base.Add(24 * time.Hour), Text: "at-end"},
		PostInsert{MessageID: 2, Date: base.Add(-24 * time.Hour), Text: "at-start"},
		PostInsert{MessageID: 1, Date: base.Add(-72 * time.Hour), Text: "before-window"},
		PostInsert{MessageID: 3, Date: base, Text: "inside"},
	)

	got, err := s.PostsInRange(9, base.Add(-24*time.Hour), base.Add(24*time.Hour), nil)
	if err != nil {
		t.Fatalf("range: %v", err)
	}
	if len(got) != 2 || got[0].MessageID != 2 || got[1].MessageID != 3 {
		t.Fatalf("half-open window = %+v, want ids [2 3]", got)
	}
	if !got[1].Date.Equal(base) || got[1].Text != "inside" { // unix-second round-trip is exact here
		t.Errorf("row round-trip = %v / %q", got[1].Date, got[1].Text)
	}

	wide, _ := s.PostsInRange(9, base.Add(-96*time.Hour), base.Add(48*time.Hour), nil)
	if len(wide) != 4 {
		t.Errorf("wide window = %d posts, want 4", len(wide))
	}
	for i := 1; i < len(wide); i++ {
		if wide[i].MessageID <= wide[i-1].MessageID {
			t.Errorf("not ordered by message id: %+v", wide)
		}
	}
}

func TestThreadFilteringAndPostCounts(t *testing.T) {
	s := newStore(t)
	if err := s.AddChannel(9, "chan9", "Nine"); err != nil {
		t.Fatal(err)
	}
	addPosts(t, s, 9,
		PostInsert{MessageID: 1, Date: base, Text: "topic7-a"},
		PostInsert{MessageID: 2, Date: base, Text: "topic8"},
		PostInsert{MessageID: 3, Date: base, Text: "no-topic"},
	)
	if n, err := s.RecordThreadInfo(9, []ThreadStamp{
		{MessageID: 1, ThreadID: i64p(7)},
		{MessageID: 2, ThreadID: i64p(8)},
	}); err != nil || n != 2 {
		t.Fatalf("stamp threads = %d (%v)", n, err)
	}

	all, _ := s.PostsInRange(9, base.Add(-time.Hour), base.Add(time.Hour), nil) // whole channel: NULL stamps included
	if len(all) != 3 {
		t.Errorf("whole-channel range = %d posts, want 3", len(all))
	}
	only7, _ := s.PostsInRange(9, base.Add(-time.Hour), base.Add(time.Hour), i64p(7))
	if len(only7) != 1 || only7[0].MessageID != 1 { // posts without that stamp are excluded, NULL included nowhere
		t.Errorf("topic-7 range = %+v", only7)
	}

	chanPosts, _ := s.ChannelPosts(9, nil)
	if len(chanPosts) != 3 {
		t.Errorf("ChannelPosts whole = %d, want 3", len(chanPosts))
	}
	t8, _ := s.ChannelPosts(9, i64p(8))
	if len(t8) != 1 || t8[0].MessageID != 2 {
		t.Errorf("ChannelPosts topic-8 = %+v", t8)
	}

	counts, err := s.TopicPostCounts(9)
	if err != nil {
		t.Fatalf("counts: %v", err)
	}
	if len(counts) != 2 || counts[7] != 1 || counts[8] != 1 { // the NULL stamp gets no entry
		t.Errorf("topic post counts = %v", counts)
	}
}

func TestReplaceTopicsCarriesAliasesAndDropsVanished(t *testing.T) {
	s := newStore(t)
	if err := s.AddChannel(4, "chan4", "Four"); err != nil { // topics FK-cascade from channels too
		t.Fatal(err)
	}
	top := int64(999)
	seed := []TopicInsert{
		{TopicID: 1, Title: "General", TopMessage: &top, Closed: false, FetchedAt: base},
		{TopicID: 2, Title: "Dev", FetchedAt: base},
	}
	if err := s.ReplaceTopics(4, seed); err != nil {
		t.Fatalf("seed topics: %v", err)
	}
	if err := s.SetTopicAlias(4, 1, "gen"); err != nil {
		t.Fatal(err)
	}
	if err := s.SetTopicAlias(4, 2, "dev"); err != nil {
		t.Fatal(err)
	}

	// t2 vanishes; t3 arrives. Enumerating must never erase the generated alias of a survivor.
	repl := []TopicInsert{
		{TopicID: 1, Title: "General", TopMessage: &top, Closed: true, FetchedAt: base.Add(time.Hour)},
		{TopicID: 3, Title: "Archived", FetchedAt: base.Add(time.Hour)},
	}
	if err := s.ReplaceTopics(4, repl); err != nil {
		t.Fatalf("replace topics: %v", err)
	}

	rows, _ := s.ListTopics(4)
	if len(rows) != 2 || rows[0].TopicID != 1 || rows[1].TopicID != 3 {
		t.Fatalf("list after replace = %+v", rows)
	}
	if deref(rows[0].Alias) != "gen" { // carried across the DELETE+INSERT
		t.Errorf("survivor alias lost: %q", deref(rows[0].Alias))
	}
	if rows[1].Alias != nil {
		t.Errorf("new topic should start without an alias, got %q", deref(rows[1].Alias))
	}
	if !rows[0].Closed || rows[1].Closed { // 0/1 integer -> bool scan conversion
		t.Errorf("closed flags = %v/%v", rows[0].Closed, rows[1].Closed)
	}
	if derefI(rows[0].TopMessage) != 999 || rows[0].FetchedAt == nil || !rows[0].FetchedAt.Equal(base.Add(time.Hour)) {
		t.Errorf("row round-trip = %+v", rows[0])
	}

	title, _ := s.TopicTitle(4, 1)
	if deref(title) != "General" {
		t.Errorf("topic title = %q", deref(title))
	}
	gone, err := s.TopicTitle(4, 2) // vanished topic: clean nil, not an error
	if err != nil || gone != nil {
		t.Errorf("vanished topic title = %v (%v)", deref(gone), err)
	}
	a3, err := s.TopicAlias(4, 3)
	if err != nil || a3 != nil {
		t.Errorf("new topic alias = %v (%v)", deref(a3), err)
	}
	tid, err := s.TopicIDForAlias(4, "gen")
	if err != nil || derefI(tid) != 1 {
		t.Errorf("alias lookup = %v (%v)", derefI(tid), err)
	}
	dev, err := s.TopicIDForAlias(4, "dev") // t2's alias vanished with the topic
	if err != nil || dev != nil {
		t.Errorf("vanished alias lookup = %d (%v), want nil", derefI(dev), err)
	}
}

func TestTopicAliasUniquenessWithinChannel(t *testing.T) {
	s := newStore(t)
	for _, id := range []int64{1, 2} {
		if err := s.AddChannel(id, "", ""); err != nil {
			t.Fatal(err)
		}
		if err := s.ReplaceTopics(id, []TopicInsert{{TopicID: 1, FetchedAt: base}, {TopicID: 2, FetchedAt: base}}); err != nil {
			t.Fatal(err)
		}
	}

	if err := s.SetTopicAlias(1, 1, "news"); err != nil {
		t.Fatalf("first alias: %v", err)
	}
	if err := s.SetTopicAlias(1, 2, "news"); err == nil { // duplicate WITHIN one channel -> constraint error
		t.Error("same-channel duplicate topic alias accepted")
	}
	if err := s.SetTopicAlias(2, 1, "news"); err != nil { // same token in ANOTHER channel is fine (uniqueness is per tg_id)
		t.Errorf("cross-channel reuse rejected: %v", err)
	}

	// Clearing frees the token inside the channel: evict t1's "news", then the duplicate assignment works.
	if err := s.SetTopicAlias(1, 1, ""); err != nil { // "" clears to NULL
		t.Fatalf("clear: %v", err)
	}
	if a, _ := s.TopicAlias(1, 1); a != nil {
		t.Errorf("cleared alias should read NULL, got %q", deref(a))
	}
	if err := s.SetTopicAlias(1, 2, "news"); err != nil { // unique within channel 1 again now
		t.Errorf("assign after eviction rejected: %v", err)
	}

	// Unknown topic: the UPDATE matches nothing — a clean no-op, not an error.
	if err := s.SetTopicAlias(1, 99, "ghost"); err != nil {
		t.Errorf("unknown-topic set-alias errored: %v", err)
	}
}

func TestChannelAliasUniquenessAndClearing(t *testing.T) {
	s := newStore(t)
	for _, id := range []int64{1, 2, 3} {
		if err := s.AddChannel(id, "", ""); err != nil {
			t.Fatal(err)
		}
	}

	if err := s.SetChannelAlias(1, "news"); err != nil {
		t.Fatalf("first alias: %v", err)
	}
	if err := s.SetChannelAlias(2, "news"); err == nil { // channel aliases are GLOBALLY unique
		t.Error("duplicate global channel alias accepted")
	}
	a3, err := s.ChannelAlias(3) // NULL aliases never collide (partial index excludes them)
	if err != nil || a3 != nil {
		t.Errorf("unset alias = %v (%v)", deref(a3), err)
	}
	unknown, err := s.ChannelAlias(999) // unknown channel: same clean nil answer
	if err != nil || unknown != nil {
		t.Errorf("unknown-channel alias = %v (%v)", deref(unknown), err)
	}

	if err := s.SetChannelAlias(1, ""); err != nil { // evict to NULL...
		t.Fatalf("clear: %v", err)
	}
	if err := s.SetChannelAlias(2, "news"); err != nil { // ...so the token can be re-taken
		t.Errorf("re-take after clear rejected: %v", err)
	}
}

func TestRecordThreadInfoSemantics(t *testing.T) {
	s := newStore(t)
	if err := s.AddChannel(9, "chan9", "Nine"); err != nil { // posts FK-cascade from channels: seed first
		t.Fatal(err)
	}
	addPosts(t, s, 9,
		PostInsert{MessageID: 1, Date: base}, PostInsert{MessageID: 2, Date: base}, PostInsert{MessageID: 3, Date: base})

	step := func(stamps []ThreadStamp, want int) map[int64]PostLink {
		t.Helper()
		n, err := s.RecordThreadInfo(9, stamps)
		if err != nil {
			t.Fatalf("record: %v", err)
		}
		if n != want {
			t.Errorf("changed rows = %d, want %d (stamps %+v)", n, want, stamps)
		}
		links, err := s.PostLinks(9, []int64{1, 2, 3})
		if err != nil {
			t.Fatal(err)
		}
		return links
	}

	// Fresh stamp: reply set, thread added.
	links := step([]ThreadStamp{{MessageID: 1, ReplyToMsgID: i64p(5)}}, 1)
	if derefI(links[1].ReplyToMsgID) != 5 || links[1].ThreadID != nil {
		t.Errorf("after first stamp = %+v", links[1])
	}

	// Identical re-stamp touches nothing — the count means "newly stamped/healed".
	step([]ThreadStamp{{MessageID: 1, ReplyToMsgID: i64p(5)}}, 0)

	// Both fields move.
	links = step([]ThreadStamp{{MessageID: 1, ReplyToMsgID: i64p(6), ThreadID: i64p(7)}}, 1)
	if derefI(links[1].ReplyToMsgID) != 6 || derefI(links[1].ThreadID) != 7 {
		t.Errorf("after both stamp = %+v", links[1])
	}

	// thread_id is COALESCE-additive: a nil fresh value must NOT erase the stored 7, while reply always
	// takes the fresh download (here unchanged -> row skipped entirely... it changes below).
	step([]ThreadStamp{{MessageID: 1, ReplyToMsgID: i64p(7), ThreadID: nil}}, 1) // reply moves 6->7; thread stays
	reloaded, err := s.PostLinks(9, []int64{1})
	if err != nil {
		t.Fatalf("reload links: %v", err)
	}
	if derefI(reloaded[1].ThreadID) != 7 {
		t.Errorf("thread stamp erased by nil fresh value: %+v", reloaded[1])
	}

	// NULL-vs-NULL no-op on an untouched post: the null-safe WHERE skips it (and exercises nil binding).
	step([]ThreadStamp{{MessageID: 2, ReplyToMsgID: nil, ThreadID: nil}}, 0)

	// reply_to_msg_id overwritten fresh INCLUDING to NULL ("no parent" from Telegram); thread still kept.
	links = step([]ThreadStamp{{MessageID: 1, ReplyToMsgID: nil, ThreadID: nil}}, 1)
	if links[1].ReplyToMsgID != nil || derefI(links[1].ThreadID) != 7 {
		t.Errorf("fresh-NULL reply stamp = %+v", links[1])
	}

	// Ids absent from the DB are simply missing from the map.
	links, _ = s.PostLinks(9, []int64{999})
	if len(links) != 0 {
		t.Errorf("unknown id returned rows: %+v", links)
	}
}

func TestCacheSendersNeverRefreshes(t *testing.T) {
	s := newStore(t)

	n, err := s.CacheSenders([]UserInsert{{TgID: 10, Username: "olduser", FirstName: "Old", FetchedAt: base}})
	if err != nil || n != 1 {
		t.Fatalf("first cache = %d (%v)", n, err)
	}
	rows, _ := s.SenderRows([]int64{10})
	u := rows[10]
	if deref(u.Username) != "olduser" || deref(u.FirstName) != "Old" {
		t.Errorf("cached row = %+v", u)
	}
	if u.LastName != nil || u.Title != nil { // "" fields stored as SQL NULL (sentinel rule)
		t.Errorf("empty text should be NULL: last=%q title=%q", deref(u.LastName), deref(u.Title))
	}

	// Cache-once: a later resolution with different names is IGNORED — accepted staleness keeps repeat
	// fetches at zero extra RPCs.
	n, err = s.CacheSenders([]UserInsert{{TgID: 10, Username: "newuser", FirstName: "New", FetchedAt: base.Add(time.Hour)}})
	if err != nil || n != 0 {
		t.Errorf("re-cache inserted %d rows (%v), want 0", n, err)
	}
	rows, _ = s.SenderRows([]int64{10})
	if deref(rows[10].Username) != "olduser" {
		t.Errorf("cached identity was refreshed: %q", deref(rows[10].Username))
	}

	n, err = s.CacheSenders(nil) // nil/empty batches are clean no-ops
	if err != nil || n != 0 {
		t.Errorf("nil cache = %d (%v)", n, err)
	}

	found, err := s.CachedSenderIDs([]int64{10, 999})
	if err != nil {
		t.Fatal(err)
	}
	if !found[10] || found[999] {
		t.Errorf("cached ids = %v", found)
	}
}

func TestRecordSendersHealAndSkip(t *testing.T) {
	s := newStore(t)
	if err := s.AddChannel(9, "chan9", "Nine"); err != nil { // posts FK-cascade from channels: seed first
		t.Fatal(err)
	}
	addPosts(t, s, 9,
		PostInsert{MessageID: 1, Date: base}, PostInsert{MessageID: 2, Date: base}, PostInsert{MessageID: 3, Date: base})

	// Legacy rows carry NULL sender; stamping heals them. No users-table rows exist — stamps must not
	// depend on the identity cache (no FK by design).
	n, err := s.RecordSenders(9, []SenderStamp{{MessageID: 1, SenderID: 101}, {MessageID: 2, SenderID: 102}})
	if err != nil || n != 2 {
		t.Fatalf("heal stamps = %d (%v), want 2", n, err)
	}

	// Identical re-stamp is skipped — window re-fetches cost zero writes.
	n, _ = s.RecordSenders(9, []SenderStamp{{MessageID: 1, SenderID: 101}, {MessageID: 2, SenderID: 102}})
	if n != 0 {
		t.Errorf("identical re-stamp changed %d rows, want 0", n)
	}

	// A genuinely different sender overwrites (sender_id is immutable per message upstream).
	n, _ = s.RecordSenders(9, []SenderStamp{{MessageID: 1, SenderID: 201}})
	if n != 1 {
		t.Errorf("changed stamp affected %d rows, want 1", n)
	}

	posts, _ := s.ChannelPosts(9, nil)
	byID := map[int64]PostRow{}
	for _, p := range posts {
		byID[p.MessageID] = p
	}
	if derefI(byID[1].SenderID) != 201 || derefI(byID[2].SenderID) != 102 || byID[3].SenderID != nil {
		t.Errorf("final senders = 1:%d 2:%d 3:%v", derefI(byID[1].SenderID), derefI(byID[2].SenderID), byID[3].SenderID)
	}

	rows, _ := s.SenderRows([]int64{101, 102}) // senders need not be cached for stamps to land
	if len(rows) != 0 {
		t.Errorf("unexpected sender rows: %+v", rows)
	}
	n, err = s.RecordSenders(9, nil)
	if err != nil || n != 0 {
		t.Errorf("nil stamp batch = %d (%v)", n, err)
	}
}

func TestChunkedQueriesOverLimit(t *testing.T) {
	s := newStore(t)
	if err := s.AddChannel(9, "chan9", "Nine"); err != nil {
		t.Fatal(err)
	}

	const count = 501 // one more than inQueryChunk: forces the chunk loop on every IN-query below
	ids := make([]int64, 0, count)
	batch := make([]PostInsert, 0, count)
	for i := int64(1); i <= count; i++ {
		ids = append(ids, i)
		batch = append(batch, PostInsert{MessageID: i, Date: base.Add(time.Duration(i) * time.Second), Text: "p"})
	}
	addPosts(t, s, 9, batch...)

	// Links on chunk-boundary ids prove the loop stitches results across chunks.
	if _, err := s.RecordThreadInfo(9, []ThreadStamp{
		{MessageID: 1, ReplyToMsgID: i64p(2)},
		{MessageID: count, ThreadID: i64p(7)},
	}); err != nil {
		t.Fatal(err)
	}
	links, err := s.PostLinks(9, ids)
	if err != nil {
		t.Fatalf("post links: %v", err)
	}
	if len(links) != count {
		t.Errorf("link map size = %d, want %d (chunking lost rows)", len(links), count)
	}
	if derefI(links[1].ReplyToMsgID) != 2 || links[1].ThreadID != nil {
		t.Errorf("first-chunk link wrong: %+v", links[1])
	}
	// id 501 lands in the SECOND chunk (ids 501.. are past the 500 boundary) — its stamp must survive.
	if derefI(links[count].ThreadID) != 7 || links[count].ReplyToMsgID != nil {
		t.Errorf("last-chunk stamp lost: %+v", links[count])
	}

	// Zero values are filtered like the Python falsy check did.
	mini, _ := s.PostLinks(9, []int64{0, 3})
	if len(mini) != 1 {
		t.Errorf("zero-filtered lookup = %+v, want only id 3", mini)
	}

	// Same chunking on the users side.
	users := make([]UserInsert, 0, count)
	for i := int64(1); i <= count; i++ {
		users = append(users, UserInsert{TgID: i, Username: "u", FetchedAt: base})
	}
	n, err := s.CacheSenders(users)
	if err != nil || n != count {
		t.Fatalf("cache %d users = %d (%v)", count, n, err)
	}
	found, err := s.CachedSenderIDs(ids)
	if err != nil || len(found) != count {
		t.Errorf("cached ids found = %d (%v), want %d", len(found), err, count)
	}
	srows, err := s.SenderRows(ids)
	if err != nil || len(srows) != count {
		t.Errorf("sender rows = %d (%v), want %d", len(srows), err, count)
	}
	for i := int64(1); i <= count; i++ {
		if !found[i] {
			t.Fatalf("id %d missing from cached set", i)
		}
	}
}
