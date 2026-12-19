package fetch

import (
	"context"
	"errors"
	"io"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/gotd/td/tg"
	"github.com/gotd/td/tgerr"

	"tgdigest/internal/aliases"
	"tgdigest/internal/config"
	"tgdigest/internal/store"
	"tgdigest/internal/tgclient"
)

// ---------------------------------------------------------------------------
// harness
// ---------------------------------------------------------------------------

var _ tgclient.RPC = (*fakeAPI)(nil)

type fakeAPI struct {
	resolve  func(ctx context.Context, req *tg.ContactsResolveUsernameRequest) (*tg.ContactsResolvedPeer, error)
	history  func(ctx context.Context, req *tg.MessagesGetHistoryRequest) (tg.MessagesMessagesClass, error)
	topics   func(ctx context.Context, req *tg.MessagesGetForumTopicsRequest) (*tg.MessagesForumTopics, error)
	users    func(ctx context.Context, id []tg.InputUserClass) ([]tg.UserClass, error)
	chansFn  func(ctx context.Context, id []tg.InputChannelClass) (tg.MessagesChatsClass, error)
	chatsFn2 func(ctx context.Context, id []int64) (tg.MessagesChatsClass, error)
}

func (f *fakeAPI) MessagesGetHistory(ctx context.Context, req *tg.MessagesGetHistoryRequest) (tg.MessagesMessagesClass, error) {
	if f.history == nil {
		return nil, errors.New("fake: unexpected history call")
	}
	return f.history(ctx, req)
}
func (f *fakeAPI) MessagesGetForumTopics(ctx context.Context, req *tg.MessagesGetForumTopicsRequest) (*tg.MessagesForumTopics, error) {
	if f.topics == nil {
		return nil, errors.New("fake: unexpected topics call")
	}
	return f.topics(ctx, req)
}
func (f *fakeAPI) UsersGetUsers(ctx context.Context, id []tg.InputUserClass) ([]tg.UserClass, error) {
	if f.users == nil {
		return nil, errors.New("fake: unexpected users call")
	}
	return f.users(ctx, id)
}
func (f *fakeAPI) ContactsResolveUsername(ctx context.Context, req *tg.ContactsResolveUsernameRequest) (*tg.ContactsResolvedPeer, error) {
	if f.resolve == nil {
		return nil, errors.New("fake: unexpected resolve call")
	}
	return f.resolve(ctx, req)
}
func (f *fakeAPI) ChannelsGetChannels(ctx context.Context, id []tg.InputChannelClass) (tg.MessagesChatsClass, error) {
	if f.chansFn == nil {
		return nil, errors.New("fake: unexpected channels call")
	}
	return f.chansFn(ctx, id)
}
func (f *fakeAPI) MessagesGetChats(ctx context.Context, id []int64) (tg.MessagesChatsClass, error) {
	if f.chatsFn2 == nil {
		return nil, errors.New("fake: unexpected chats call")
	}
	return f.chatsFn2(ctx, id)
}

func newStore(t *testing.T) *store.Store {
	t.Helper()
	st, err := store.Open(filepath.Join(t.TempDir(), "tgdigest.db"))
	if err != nil {
		t.Fatalf("open store: %v", err)
	}
	t.Cleanup(func() { st.Close() })
	return st
}

func settingsWith(limit int64) config.Settings {
	return config.Settings{Digest: config.DigestSettings{FetchLimit: limit}}
}

// resolvedPeer builds the contacts.resolve payload for one channel entity.
func resolvedPeer(id int64, username, title string, forum bool) *tg.ContactsResolvedPeer {
	return &tg.ContactsResolvedPeer{
		Peer:  &tg.PeerChannel{ChannelID: id},
		Chats: []tg.ChatClass{&tg.Channel{ID: id, Username: username, Title: title, Forum: forum, AccessHash: 7}},
	}
}

func stubResolveUsername(f *fakeAPI, id int64, username, title string, forum bool) {
	f.resolve = func(_ context.Context, req *tg.ContactsResolveUsernameRequest) (*tg.ContactsResolvedPeer, error) {
		if req.Username != username {
			return nil, errors.New("fake: unexpected username " + req.Username)
		}
		return resolvedPeer(id, username, title, forum), nil
	}
}

// descendingHistory stubs an exclusive-offset server: cursor 0 starts at topID and returns up to
// 100 messages with ids < cursor afterwards (the same convention tgclient's own tests pin).
func descendingHistory(topID int64, count int) func(ctx context.Context, req *tg.MessagesGetHistoryRequest) (tg.MessagesMessagesClass, error) {
	remaining := count
	return func(_ context.Context, req *tg.MessagesGetHistoryRequest) (tg.MessagesMessagesClass, error) {
		start := topID
		if req.OffsetID > 0 {
			start = int64(req.OffsetID) - 1
		}
		n := min(100, remaining)
		if n > int(start) {
			n = max(0, int(start))
		}
		remaining -= n
		msgs := make([]tg.MessageClass, 0, n)
		for i := 0; i < n; i++ {
			id := start - int64(i)
			// No FromID: sender-specific behavior is covered by the dedicated tests below.
			m := &tg.Message{ID: int(id), Date: int(1_700_000_000 + id), Message: "post"}
			msgs = append(msgs, m)
		}
		return &tg.MessagesMessages{Messages: msgs}, nil
	}
}

// msg builds one wire message with an optional reply (TL flag bit 4 set so the getter reports it).
func msg(id int64, replyTo *int64, sender tg.PeerClass) *tg.Message {
	m := &tg.Message{ID: int(id), Date: int(1_700_000_000 + id), Message: "post", FromID: sender}
	if replyTo != nil {
		m.ReplyTo = &tg.MessageReplyHeader{Flags: 1 << 4, ReplyToMsgID: int(*replyTo)}
	}
	return m
}

func historyOf(msgs ...*tg.Message) func(ctx context.Context, req *tg.MessagesGetHistoryRequest) (tg.MessagesMessagesClass, error) {
	calls := 0
	return func(_ context.Context, _ *tg.MessagesGetHistoryRequest) (tg.MessagesMessagesClass, error) {
		calls++
		if calls == 1 {
			classes := make([]tg.MessageClass, 0, len(msgs))
			for _, m := range msgs {
				classes = append(classes, m)
			}
			return &tg.MessagesMessages{Messages: classes}, nil
		}
		return &tg.MessagesMessages{}, nil // empty second page ends the walk (pinned tgclient behavior)
	}
}

func topicPage(ids ...int64) *tg.MessagesForumTopics {
	out := &tg.MessagesForumTopics{}
	for _, id := range ids {
		out.Topics = append(out.Topics, &tg.ForumTopic{ID: int(id), Title: "topic"})
	}
	out.Count = len(ids)
	return out
}

// captureStd runs fn with os.Stdout/os.Stderr redirected to pipes; returns what was written.
func captureStd(t *testing.T, fn func()) (stdout, stderr string) {
	t.Helper()
	oldOut, oldErr := os.Stdout, os.Stderr
	or, ow, _ := os.Pipe()
	errR, errW, _ := os.Pipe()
	os.Stdout, os.Stderr = ow, errW
	fn()
	ow.Close()
	errW.Close()
	os.Stdout, os.Stderr = oldOut, oldErr
	outBytes, _ := io.ReadAll(or)
	errBytes, _ := io.ReadAll(errR)
	return string(outBytes), string(errBytes)
}

func postsOf(t *testing.T, st *store.Store, tgID int64) map[int64]store.PostRow {
	t.Helper()
	rows, err := st.ChannelPosts(tgID, nil)
	if err != nil {
		t.Fatalf("channel posts: %v", err)
	}
	out := make(map[int64]store.PostRow, len(rows))
	for _, r := range rows {
		out[r.MessageID] = r
	}
	return out
}

func stubUsersEmpty(f *fakeAPI) {
	f.users = func(_ context.Context, _ []tg.InputUserClass) ([]tg.UserClass, error) { return nil, nil }
}

func ip(v int64) *int64 { return &v }

// ---------------------------------------------------------------------------
// window import / catch-up contracts
// ---------------------------------------------------------------------------

func TestFetchChannelWindowImport(t *testing.T) {
	st := newStore(t)
	api := &fakeAPI{}
	stubResolveUsername(api, 555, "socksfactory", "Socks Factory", false)

	var gotPeer tg.InputPeerClass
	api.history = func(_ context.Context, req *tg.MessagesGetHistoryRequest) (tg.MessagesMessagesClass, error) {
		gotPeer = req.Peer
		return descendingHistory(300, 250)(context.Background(), req)
	}

	res, err := FetchChannel(context.Background(), api, st, settingsWith(100), tgclient.ChannelSpec{Username: "socksfactory"})
	if err != nil {
		t.Fatalf("fetch: %v", err)
	}
	if res.TgID != 555 || res.Username != "socksfactory" || res.Title != "Socks Factory" {
		t.Errorf("result identity = %+v", res)
	}
	if res.NewPosts != 100 {
		t.Errorf("new posts = %d, want the window's 100 (ids 300..201)", res.NewPosts)
	}
	ipc, ok := gotPeer.(*tg.InputPeerChannel)
	if !ok || ipc.ChannelID != 555 {
		t.Errorf("history peer = %T %+v", gotPeer, gotPeer)
	}

	posts := postsOf(t, st, 555)
	if len(posts) != 100 {
		t.Fatalf("stored = %d, want 100", len(posts))
	}
	for _, id := range []int64{201, 300} {
		if _, ok := posts[id]; !ok {
			t.Errorf("boundary post %d missing (window is newest-first trimmed)", id)
		}
	}
	if _, ok := posts[200]; ok {
		t.Error("post 200 outside the window leaked in")
	}

	rows, _ := st.ListChannels()
	if len(rows) != 1 || rows[0].Username == nil || *rows[0].Username != "socksfactory" || rows[0].LastFetchedAt == nil {
		t.Errorf("channel row = %+v (want username + fetch stamp)", rows)
	}
}

func TestFetchChannelUnlimitedWhenLimitZero(t *testing.T) {
	st := newStore(t)
	api := &fakeAPI{}
	stubResolveUsername(api, 555, "chan", "Chan", false)
	api.history = descendingHistory(250, 250)

	res, err := FetchChannel(context.Background(), api, st, settingsWith(0), tgclient.ChannelSpec{Username: "chan"})
	if err != nil || res.NewPosts != 250 {
		t.Errorf("unlimited window = %d posts (%v), want the full 250", res.NewPosts, err)
	}
}

func TestUpdateChannelEmptyIsCleanError(t *testing.T) {
	st := newStore(t)
	api := &fakeAPI{}
	stubResolveUsername(api, 555, "socksfactory", "Socks Factory", false)
	historyCalls := 0
	api.history = func(ctx context.Context, req *tg.MessagesGetHistoryRequest) (tg.MessagesMessagesClass, error) {
		historyCalls++
		return descendingHistory(300, 10)(ctx, req)
	}

	_, err := UpdateChannel(context.Background(), api, st, settingsWith(0), tgclient.ChannelSpec{Username: "socksfactory"})
	if err == nil || !config.IsConfigError(err) {
		t.Fatalf("empty catch-up = %v, want ConfigError", err)
	}
	msg := err.Error()
	for _, want := range []string{"has no stored posts", "`tgdigest fetch -c <spec>`"} {
		if !strings.Contains(msg, want) {
			t.Errorf("message missing %q: %q", want, msg)
		}
	}
	if historyCalls != 0 {
		t.Error("download attempted before the bookmark check")
	}
}

func TestUpdateChannelBookmarkCutoff(t *testing.T) {
	st := newStore(t)
	if err := st.AddChannel(555, "", "Chan"); err != nil { // posts FK-cascade from channels, as in production
		t.Fatal(err)
	}
	// earlier window import: ids 1..500 stored
	items := make([]store.PostInsert, 0, 500)
	for id := int64(1); id <= 500; id++ {
		items = append(items, store.PostInsert{MessageID: id, Date: time.Unix(1_700_000_000+id, 0), Text: "old"})
	}
	if _, err := st.InsertPosts(555, items); err != nil {
		t.Fatal(err)
	}

	api := &fakeAPI{}
	stubResolveUsername(api, 555, "socksfactory", "Socks Factory", false)
	api.history = descendingHistory(600, 600) // server holds ids up to 600

	res, err := UpdateChannel(context.Background(), api, st, settingsWith(0), tgclient.ChannelSpec{Username: "socksfactory"})
	if err != nil {
		t.Fatalf("update: %v", err)
	}
	if res.NewPosts != 100 { // strictly newer than the bookmark: 501..600
		t.Errorf("catch-up = %d new posts, want 100 (ids 501..600)", res.NewPosts)
	}
	maxID, _ := st.MaxMessageID(555)
	if maxID != 600 {
		t.Errorf("bookmark now %d, want 600", maxID)
	}
	posts := postsOf(t, st, 555)
	if len(posts) != 600 {
		t.Errorf("stored = %d rows, want the untouched 1..500 plus catch-up 501..600", len(posts))
	}
	if _, ok := posts[500]; !ok {
		t.Error("pre-bookmark post 500 was touched")
	}
}

// ---------------------------------------------------------------------------
// forum stamping
// ---------------------------------------------------------------------------

func TestFetchForumStampingBatchChain(t *testing.T) {
	st := newStore(t)
	api := &fakeAPI{}
	stubResolveUsername(api, 555, "forum", "Forum Group", true)
	stubUsersEmpty(api) // senders are not this test's subject; keep the run silent
	api.topics = func(_ context.Context, _ *tg.MessagesGetForumTopicsRequest) (*tg.MessagesForumTopics, error) {
		return topicPage(900, 850), nil
	}
	user := &tg.PeerUser{UserID: 42}
	r11, r12 := int64(900), int64(11)
	// Pages arrive newest-first (ids strictly descending), like the real server.
	api.history = historyOf(
		msg(12, &r12, user), // two hops through this batch: 12 -> 11 -> 900
		msg(11, &r11, user), // direct chain link to the topic root
		msg(10, nil, user),  // plain post: no chain -> NULL topic
	)

	res, err := FetchChannel(context.Background(), api, st, settingsWith(0), tgclient.ChannelSpec{Username: "forum"})
	if err != nil {
		t.Fatalf("fetch: %v", err)
	}
	if res.ForumTopics != 2 || res.ThreadStamped != 2 {
		t.Errorf("result = topics %d stamped %d, want 2/2 (post 10 stays in the NULL bucket)", res.ForumTopics, res.ThreadStamped)
	}

	posts := postsOf(t, st, 555)
	if len(posts) != 3 {
		t.Fatalf("stored = %d, want 3", len(posts))
	}
	if posts[10].ThreadID != nil {
		t.Errorf("post 10 thread = %v, want NULL", *posts[10].ThreadID)
	}
	for _, id := range []int64{11, 12} {
		if posts[id].ThreadID == nil || *posts[id].ThreadID != 900 {
			t.Errorf("post %d thread = %v, want 900", id, posts[id].ThreadID)
		}
		if posts[id].ReplyToMsgID == nil {
			t.Errorf("post %d reply link lost", id)
		}
	}

	topics, _ := st.ListTopics(555) // ordered by topic id, per the store contract
	if len(topics) != 2 || topics[0].TopicID != 850 || topics[1].TopicID != 900 {
		t.Errorf("cached topics = %+v", topics)
	}
}

func TestStampThreadsCrossRunFallback(t *testing.T) {
	st := newStore(t)
	if err := st.AddChannel(555, "", "Forum Group"); err != nil { // posts FK-cascade from channels
		t.Fatal(err)
	}
	// Earlier run stored two ancestors: one with an unresolved chain link, one already attributed.
	if _, err := st.InsertPosts(555, []store.PostInsert{
		{MessageID: 7, Date: time.Unix(1_700_000_007, 0), Text: "a"},
		{MessageID: 8, Date: time.Unix(1_700_000_008, 0), Text: "b"},
	}); err != nil {
		t.Fatal(err)
	}
	if _, err := st.RecordThreadInfo(555, []store.ThreadStamp{
		{MessageID: 7, ReplyToMsgID: ip(900)}, // chain link pointing at a topic, thread unresolved then
		{MessageID: 8, ThreadID: ip(850)},     // attributed in an earlier run
	}); err != nil {
		t.Fatal(err)
	}

	api := &fakeAPI{}
	stubResolveUsername(api, 555, "forum", "Forum Group", true)
	stubUsersEmpty(api) // senders are not this test's subject; keep the run silent
	api.topics = func(_ context.Context, _ *tg.MessagesGetForumTopicsRequest) (*tg.MessagesForumTopics, error) {
		return topicPage(900, 850), nil
	}
	r7, r8 := int64(7), int64(8)
	api.history = historyOf(msg(21, &r8, &tg.PeerUser{UserID: 1}), msg(20, &r7, &tg.PeerUser{UserID: 1}))

	res, err := FetchChannel(context.Background(), api, st, settingsWith(0), tgclient.ChannelSpec{Username: "forum"})
	if err != nil {
		t.Fatalf("fetch: %v", err)
	}
	if res.ThreadStamped != 2 {
		t.Errorf("stamped = %d, want both fallback-resolved posts", res.ThreadStamped)
	}
	posts := postsOf(t, st, 555)
	if posts[20].ThreadID == nil || *posts[20].ThreadID != 900 {
		t.Errorf("post 20 thread = %v, want 900 via the stored chain link", posts[20].ThreadID)
	}
	if posts[21].ThreadID == nil || *posts[21].ThreadID != 850 {
		t.Errorf("post 21 thread = %v, want 850 from the ancestor's existing stamp", posts[21].ThreadID)
	}
}

func TestNonForumRecordsRepliesWithoutThreads(t *testing.T) {
	st := newStore(t)
	api := &fakeAPI{}
	stubResolveUsername(api, 555, "plain", "Plain Channel", false) // .forum unset: no topic RPC allowed
	stubUsersEmpty(api)                                            // senders are not this test's subject; keep the run silent
	topicsCalls := 0
	api.topics = func(_ context.Context, _ *tg.MessagesGetForumTopicsRequest) (*tg.MessagesForumTopics, error) {
		topicsCalls++
		return nil, errors.New("must not be called for a non-forum")
	}
	user := &tg.PeerUser{UserID: 42}
	r5 := int64(5)
	api.history = historyOf(msg(2, &r5, user), msg(1, nil, user))

	res, err := FetchChannel(context.Background(), api, st, settingsWith(0), tgclient.ChannelSpec{Username: "plain"})
	if err != nil {
		t.Fatalf("fetch: %v", err)
	}
	if res.ForumTopics != 0 || res.ThreadStamped != 0 || topicsCalls != 0 {
		t.Errorf("non-forum run = %+v (topic calls %d), want zero stamping and no RPC", res, topicsCalls)
	}
	posts := postsOf(t, st, 555)
	if posts[2].ReplyToMsgID == nil || *posts[2].ReplyToMsgID != 5 {
		t.Errorf("reply link not recorded: %+v", posts[2])
	}
	if posts[1].ThreadID != nil || posts[2].ThreadID != nil {
		t.Error("non-forum posts gained a thread stamp")
	}
}

func TestForumEnumRPCErrorWarnsButStores(t *testing.T) {
	st := newStore(t)
	api := &fakeAPI{}
	stubResolveUsername(api, 555, "forum", "Forum Group", true)
	stubUsersEmpty(api) // the sender phase still runs after the warning path; keep it silent
	api.topics = func(_ context.Context, _ *tg.MessagesGetForumTopicsRequest) (*tg.MessagesForumTopics, error) {
		return nil, tgerr.New(400, "CHANNEL_PRIVATE") // server says: no topics here
	}
	api.history = historyOf(msg(1, nil, &tg.PeerUser{UserID: 42}))

	var captured string
	oldErr := os.Stderr
	r, w, _ := os.Pipe()
	os.Stderr = w
	res, err := FetchChannel(context.Background(), api, st, settingsWith(0), tgclient.ChannelSpec{Username: "forum"})
	w.Close()
	os.Stderr = oldErr
	note, _ := io.ReadAll(r)
	captured = string(note)

	if err != nil {
		t.Fatalf("RPC-error enumeration must not fail the fetch: %v", err)
	}
	if res.ForumTopics != 0 || res.ThreadStamped != 0 {
		t.Errorf("result = %+v, want no topic accounting", res)
	}
	if !strings.Contains(captured, "looks like a forum but its topics could not be listed") {
		t.Errorf("stderr warning missing: %q", captured)
	}
	if len(postsOf(t, st, 555)) != 1 {
		t.Error("posts must still be stored when topic listing fails")
	}
}

func TestForumEnumNetworkErrorFailsLoudly(t *testing.T) {
	st := newStore(t)
	api := &fakeAPI{}
	stubResolveUsername(api, 555, "forum", "Forum Group", true)
	api.topics = func(_ context.Context, _ *tg.MessagesGetForumTopicsRequest) (*tg.MessagesForumTopics, error) {
		return nil, errors.New("connection reset") // transport failure: not a "not a forum" answer
	}
	api.history = historyOf(msg(1, nil, &tg.PeerUser{UserID: 42}))

	if _, err := FetchChannel(context.Background(), api, st, settingsWith(0), tgclient.ChannelSpec{Username: "forum"}); err == nil {
		t.Fatal("network failure during topic enumeration was swallowed")
	}
}

// ---------------------------------------------------------------------------
// senders
// ---------------------------------------------------------------------------

func TestSendersCacheOnceAndHostExcluded(t *testing.T) {
	st := newStore(t)
	api := &fakeAPI{}
	stubResolveUsername(api, 555, "broadcast", "Broadcast Channel", false)

	userCalls := 0
	var requested [][]int64
	api.users = func(_ context.Context, id []tg.InputUserClass) ([]tg.UserClass, error) {
		userCalls++
		chunk := make([]int64, 0, len(id))
		for _, p := range id {
			chunk = append(chunk, p.(*tg.InputUser).UserID)
		}
		requested = append(requested, chunk)
		out := make([]tg.UserClass, 0, len(id))
		for _, c := range chunk {
			if c == 42 {
				out = append(out, &tg.User{ID: 42, Username: "alice"})
			}
		}
		return out, nil
	}

	user := &tg.PeerUser{UserID: 42}
	host := &tg.PeerChannel{ChannelID: 555} // broadcast rows: the channel itself is the author
	api.history = historyOf(msg(2, nil, host), msg(1, nil, user))

	spec := tgclient.ChannelSpec{Username: "broadcast"}
	res1, err := FetchChannel(context.Background(), api, st, settingsWith(0), spec)
	if err != nil {
		t.Fatalf("first fetch: %v", err)
	}
	if res1.SendersCached != 1 {
		t.Errorf("run 1 senders = %d, want only user 42 (host channel excluded from resolution)", res1.SendersCached)
	}
	if len(requested) != 1 || len(requested[0]) != 1 || requested[0][0] != 42 {
		t.Errorf("resolved ids = %v, want exactly [42]", requested)
	}

	// host-channel authorship is still stamped on the post (renderers join it from channels)
	posts := postsOf(t, st, 555)
	if posts[2].SenderID == nil || *posts[2].SenderID != 555 {
		t.Errorf("post 2 sender = %v, want the host channel id", posts[2].SenderID)
	}

	res2, err := FetchChannel(context.Background(), api, st, settingsWith(0), spec) // window re-fetch
	if err != nil {
		t.Fatalf("second fetch: %v", err)
	}
	if res2.SendersCached != 0 || userCalls != 1 {
		t.Errorf("cache-once broken: run 2 resolved %d with %d total users calls (want 0/1)", res2.SendersCached, userCalls)
	}
	if res2.NewPosts != 0 {
		t.Errorf("re-fetch inserted %d posts, want 0 (idempotent upserts)", res2.NewPosts)
	}
}

// ---------------------------------------------------------------------------
// multi-target runner: narration, dedupe, per-target failures
// ---------------------------------------------------------------------------

func TestRunTargetsNarrationDedupeAndFailures(t *testing.T) {
	st := newStore(t)
	api := &fakeAPI{}
	stubResolveUsername(api, 555, "socksfactory", "Socks Factory", false)
	api.history = historyOf(msg(2, nil, &tg.PeerUser{UserID: 43}), msg(1, nil, &tg.PeerUser{UserID: 42}))
	api.users = func(_ context.Context, id []tg.InputUserClass) ([]tg.UserClass, error) {
		out := make([]tg.UserClass, 0, len(id))
		for _, p := range id {
			out = append(out, &tg.User{ID: p.(*tg.InputUser).UserID})
		}
		return out, nil
	}

	var results []Result
	var failures int
	var runErr error
	stdout, stderr := captureStd(t, func() {
		results, failures, runErr = FetchAll(context.Background(), api, st, settingsWith(0),
			[]string{"socksfactory", "@socksfactory"}) // both normalize to the same target: one run
	})
	if runErr != nil || failures != 0 {
		t.Fatalf("run = (%d failures, %v)", failures, runErr)
	}
	if len(results) != 1 || results[0].NewPosts != 2 || results[0].SendersCached != 2 {
		t.Errorf("results = %+v", results)
	}
	wantOut := "Fetching @socksfactory ...\n  @socksfactory: +2 new post(s) · senders: 2 resolved · aliases: 1\n"
	if stdout != wantOut {
		t.Errorf("stdout = %q, want %q", stdout, wantOut)
	}
	if stderr != "" {
		t.Errorf("stderr = %q, want clean", stderr)
	}
}

func TestRunTargetsSkipsFailuresAndReportsThem(t *testing.T) {
	st := newStore(t)
	api := &fakeAPI{}
	stubResolveUsername(api, 555, "good", "Good Channel", false)
	api.history = historyOf(msg(1, nil, &tg.PeerUser{UserID: 42}))

	var results []Result
	var failures int
	stdout, stderr := captureStd(t, func() {
		results, failures, _ = FetchAll(context.Background(), api, st, settingsWith(0),
			[]string{"good", "ghost"}) // ghost has no resolve stub -> clean per-target failure
	})
	if failures != 1 || len(results) != 1 {
		t.Fatalf("failures = %d results = %+v, want 1/1", failures, results)
	}
	if !strings.Contains(stderr, "ERROR @ghost:") {
		t.Errorf("stderr missing ERROR line: %q", stderr)
	}
	if !strings.HasPrefix(stdout, "Fetching @good ...\n") || !strings.Contains(stdout, "  @good: +1 new post(s)") {
		t.Errorf("stdout = %q", stdout)
	}
}

func TestRunTargetsDefaultToStoredChannels(t *testing.T) {
	st := newStore(t)
	if err := st.AddChannel(555, "socksfactory", "Socks Factory"); err != nil {
		t.Fatal(err)
	}
	if _, err := st.InsertPosts(555, []store.PostInsert{{MessageID: 1, Date: time.Unix(1_700_000_001, 0), Text: "x"}}); err != nil {
		t.Fatal(err)
	}

	api := &fakeAPI{}
	stubResolveUsername(api, 555, "socksfactory", "Socks Factory", false)
	api.history = historyOf() // nothing new on the wire

	var results []Result
	stdout, _ := captureStd(t, func() {
		results, _, _ = FetchAll(context.Background(), api, st, settingsWith(0), nil)
	})
	if len(results) != 1 || results[0].NewPosts != 0 {
		t.Fatalf("default run = %+v", results)
	}
	if stdout != "Fetching @socksfactory ...\n  @socksfactory: +0 new post(s) · aliases: 1\n" {
		t.Errorf("stdout = %q", stdout)
	}
}

func TestRunTargetsBadSpecIsFatalBeforeAnyOutput(t *testing.T) {
	st := newStore(t)
	api := &fakeAPI{} // any RPC would be a fake failure; normalization must die first

	var failures int
	var runErr error
	stdout, _ := captureStd(t, func() {
		_, failures, runErr = FetchAll(context.Background(), api, st, settingsWith(0), []string{"@"})
	})
	if runErr == nil || !config.IsConfigError(runErr) || failures != 0 {
		t.Errorf("bad spec = (%v, %d), want fatal ConfigError", runErr, failures)
	}
	if stdout != "" {
		t.Errorf("narration leaked before validation: %q", stdout)
	}
}

// ---------------------------------------------------------------------------
// alias fill hook (best-effort sibling of sender resolution)
// ---------------------------------------------------------------------------

// useChat installs the package's LLM seam for one test and restores it afterwards.
func useChat(t *testing.T, fn aliases.ChatFunc) {
	t.Helper()
	old := chatFn
	chatFn = fn
	t.Cleanup(func() { chatFn = old })
}

// stubProbeChannel makes the numeric-spec channel probe (probe 2) hit for id with this title.
func stubProbeChannel(f *fakeAPI, id int64, title string) {
	f.chansFn = func(_ context.Context, req []tg.InputChannelClass) (tg.MessagesChatsClass, error) {
		for _, c := range req {
			if ic, ok := c.(*tg.InputChannel); ok && ic.ChannelID == id {
				return &tg.MessagesChats{Chats: []tg.ChatClass{&tg.Channel{ID: id, Title: title, AccessHash: 7}}}, nil
			}
		}
		return nil, errors.New("fake: unexpected channel probe")
	}
}

func TestFillHookNamesUsernamelessChannel(t *testing.T) {
	st := newStore(t)
	api := &fakeAPI{}
	stubProbeChannel(api, 555, "Nameless News") // numeric spec, no username on the wire
	api.history = historyOf(msg(1, nil, nil))   // sender-free post: keeps this test about aliases

	calls := 0
	var content string
	useChat(t, func(_ context.Context, _, c string) (string, error) {
		calls++
		content = c
		return "ch-555=nameless_news\n", nil
	})

	var res Result
	var runErr error
	_, stderr := captureStd(t, func() {
		res, runErr = FetchChannel(context.Background(), api, st, settingsWith(0), tgclient.ChannelSpec{Numeric: true, ID: 555})
	})
	if runErr != nil {
		t.Fatalf("fetch: %v", runErr)
	}
	if res.AliasesFilled != 1 || calls != 1 {
		t.Errorf("result = %+v (chat calls %d), want 1 alias from one batched call", res, calls)
	}
	if !strings.Contains(content, "ch-555\tNameless News") {
		t.Errorf("prompt entity line missing:\n%s", content)
	}
	got, _ := st.ChannelAlias(555)
	if got == nil || *got != "nameless_news" {
		t.Errorf("stored alias = %v, want nameless_news", got)
	}
	if stderr != "" {
		t.Errorf("unexpected stderr: %q", stderr)
	}

	// Steady state: the alias exists now => zero generation calls on re-fetch.
	calls = 0
	res2, err := FetchChannel(context.Background(), api, st, settingsWith(0), tgclient.ChannelSpec{Numeric: true, ID: 555})
	if err != nil || res2.AliasesFilled != 0 || calls != 0 {
		t.Errorf("steady state = %+v (calls %d, err %v), want 0/0", res2, calls, err)
	}
}

func TestFillHookBrokenLLMWarnsButDownloadSurvives(t *testing.T) {
	st := newStore(t)
	api := &fakeAPI{}
	stubProbeChannel(api, 555, "Nameless News")
	api.history = historyOf(msg(1, nil, nil))

	useChat(t, func(_ context.Context, _, _ string) (string, error) {
		return "", errors.New("llama.cpp: connection refused")
	})

	var res Result
	var runErr error
	_, stderr := captureStd(t, func() {
		res, runErr = FetchChannel(context.Background(), api, st, settingsWith(0), tgclient.ChannelSpec{Numeric: true, ID: 555})
	})

	if runErr != nil { // an unreachable LLM must never sink the download
		t.Fatalf("fetch failed on broken alias fill: %v", runErr)
	}
	if res.NewPosts != 1 || res.AliasesFilled != 0 {
		t.Errorf("result = %+v, want the post stored and no aliases counted", res)
	}
	for _, want := range []string{"aliases could not be generated", "connection refused", "--fill"} {
		if !strings.Contains(stderr, want) {
			t.Errorf("stderr missing %q: %q", want, stderr)
		}
	}
	got, _ := st.ChannelAlias(555)
	if got != nil {
		t.Errorf("alias assigned despite LLM failure: %q", *got)
	}
	if len(postsOf(t, st, 555)) != 1 {
		t.Error("posts must survive a failed alias fill")
	}
}
