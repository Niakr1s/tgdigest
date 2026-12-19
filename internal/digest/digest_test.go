package digest

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"tgdigest/internal/config"
	"tgdigest/internal/periods"
	"tgdigest/internal/store"
)

// ---------------------------------------------------------------------------
// harness
// ---------------------------------------------------------------------------

func newStore(t *testing.T) *store.Store {
	t.Helper()
	st, err := store.Open(filepath.Join(t.TempDir(), "tgdigest.db"))
	if err != nil {
		t.Fatalf("open: %v", err)
	}
	t.Cleanup(func() { st.Close() })
	return st
}

func sptr(s string) *string { return &s }
func i64(v int64) *int64    { return &v }

// day returns a fixed local-day window plus the Period value digest code consumes.
func day(label string, y int, m time.Month, d int) (periods.Period, time.Time) {
	start := time.Date(y, m, d, 0, 0, 0, 0, time.Local)
	return periods.Period{
		StartLocal:  start,
		EndLocal:    start.AddDate(0, 0, 1),
		Label:       label,
		Description: fmt.Sprintf("%04d-%02d-%02d (local)", y, int(m), d),
		TZLabel:     start.Format("MST"),
	}, start
}

func seedChannelRow(t *testing.T, st *store.Store, tgID int64, username, title string) {
	t.Helper()
	if err := st.AddChannel(tgID, username, title); err != nil {
		t.Fatalf("seed channel: %v", err)
	}
}

func addPost(t *testing.T, st *store.Store, tgID int64, id int64, at time.Time, text string) {
	t.Helper()
	if _, err := st.InsertPosts(tgID, []store.PostInsert{{MessageID: id, Date: at.UTC(), Text: text}}); err != nil {
		t.Fatalf("insert post %d: %v", id, err)
	}
}

func stampSender(t *testing.T, st *store.Store, tgID int64, msgID, senderID int64) {
	t.Helper()
	if _, err := st.RecordSenders(tgID, []store.SenderStamp{{MessageID: msgID, SenderID: senderID}}); err != nil {
		t.Fatalf("stamp sender: %v", err)
	}
}

func stampThread(t *testing.T, st *store.Store, tgID int64, stamps ...store.ThreadStamp) {
	t.Helper()
	if _, err := st.RecordThreadInfo(tgID, stamps); err != nil {
		t.Fatalf("stamp threads: %v", err)
	}
}

func cacheUser(t *testing.T, st *store.Store, tgID int64, username, first, last, title string) {
	t.Helper()
	if _, err := st.CacheSenders([]store.UserInsert{{TgID: tgID, Username: username, FirstName: first, LastName: last, Title: title, FetchedAt: time.Now().UTC()}}); err != nil {
		t.Fatalf("cache user: %v", err)
	}
}

// captureStd runs fn with stdout/stderr piped; returns both streams.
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
	outB, _ := io.ReadAll(or)
	errB, _ := io.ReadAll(errR)
	return string(outB), string(errB)
}

// promptStub is a llama.cpp stand-in: it answers every completion with canned content and records
// the user-content prompts so tests can pin exactly what the model was shown.
type promptStub struct {
	url     string
	prompts []string
}

func newPromptStub(t *testing.T, content string) *promptStub {
	t.Helper()
	ps := &promptStub{}
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		raw, _ := io.ReadAll(r.Body)
		var req struct {
			Messages []struct {
				Role    string `json:"role"`
				Content string `json:"content"`
			} `json:"messages"`
		}
		if err := json.Unmarshal(raw, &req); err == nil {
			for _, m := range req.Messages {
				if m.Role == "user" {
					ps.prompts = append(ps.prompts, m.Content)
				}
			}
		}
		w.WriteHeader(http.StatusOK)
		io.WriteString(w, completionJSON(content, ""))
	}))
	t.Cleanup(srv.Close)
	ps.url = srv.URL
	return ps
}

// digestSettings points a run at the stub and a throwaway out dir.
func digestSettings(stubURL string) config.Settings {
	return config.Settings{
		LLM:    config.LLMSettings{BaseURL: stubURL, Model: "test-model", Temperature: 0.2},
		Digest: config.DigestSettings{},
		Paths:  config.PathSettings{OutDir: filepath.Join(os.TempDir(), "tgdigest-digest-test")},
	}
}

// ---------------------------------------------------------------------------
// render pins: author labels, replies, blank lines
// ---------------------------------------------------------------------------

func TestAuthorLabelPriority(t *testing.T) {
	if got := AuthorLabel(&store.UserRow{Username: sptr("alice"), FirstName: sptr("A"), LastName: sptr("B")}, 42); got != "alice(42)" {
		t.Errorf("username must win: %q", got)
	}
	if got := AuthorLabel(&store.UserRow{FirstName: sptr("Ivan"), LastName: sptr("Petrov")}, 123456); got != "Ivan Petrov(123456)" {
		t.Errorf("full name: %q", got)
	}
	if got := AuthorLabel(&store.UserRow{FirstName: sptr("Ivan")}, 7); got != "Ivan(7)" {
		t.Errorf("first name alone: %q", got)
	}
	if got := AuthorLabel(&store.UserRow{Title: sptr("Socks Factory")}, 555); got != "Socks Factory(555)" {
		t.Errorf("title fallback: %q", got)
	}
	if got := AuthorLabel(nil, 42); got != "unknown(42)" {
		t.Errorf("unresolved peer: %q", got)
	}
	if got := AuthorLabel(&store.UserRow{Username: sptr(""), FirstName: sptr("Only")}, 9); got != "Only(9)" {
		t.Errorf("empty username falls through: %q", got)
	}
	if got := AuthorLabel(&store.UserRow{}, 10); got != "unknown(10)" {
		t.Errorf("row with no names at all: %q", got)
	}
}

func TestDisplayReplyHidesTopicRootChains(t *testing.T) {
	if got := DisplayReply(nil, i64(900)); got != nil {
		t.Error("no reply => nil")
	}
	if got := DisplayReply(i64(900), i64(900)); got != nil { // thread root chaining to its own topic
		t.Errorf("topic-root chain must hide, got %v", *got)
	}
	if got := DisplayReply(i64(7), i64(900)); got == nil || *got != 7 { // real reply inside a topic
		t.Errorf("real reply lost: %v", got)
	}
	if got := DisplayReply(i64(3), nil); got == nil || *got != 3 { // orphan target on a plain channel
		t.Errorf("orphan reply lost: %v", got)
	}
}

func TestCollapseBlankLinesDropsOnlyEmptyOnes(t *testing.T) {
	in := "first\n\n   \nsecond line\nthird"
	if got := CollapseBlankLines(in); got != "first\nsecond line\nthird" {
		t.Errorf("collapse = %q", got)
	}
	if got := CollapseBlankLines(""); got != "" {
		t.Errorf("empty text = %q", got)
	}
}

func TestPostLineShapes(t *testing.T) {
	at := time.Date(2026, 12, 18, 13, 45, 0, 0, time.Local)
	senders := map[int64]store.UserRow{42: {Username: sptr("alice")}}

	// Full attribution with a real reply; interior blank lines collapse in the body.
	row := store.PostRow{MessageID: 12, Date: at.UTC(), Text: "hello\n\nworld", SenderID: i64(42), ReplyToMsgID: i64(7)}
	want := fmt.Sprintf("[#12 | alice(42) → #7 | %s]\nhello\nworld", formatDate(at))
	if got := PostLine(row, 0, senders); got != want {
		t.Errorf("post line =\n%q\nwant\n%q", got, want)
	}

	// Topic-root chains hide their arrow on the prompt surface too.
	row.ThreadID = i64(900)
	row.ReplyToMsgID = i64(900)
	if got := PostLine(row, 0, senders); !strings.Contains(got, "alice(42) |") {
		t.Errorf("topic-root arrow leaked: %q", got)
	}

	// Legacy NULL-sender rows omit the author segment entirely.
	legacy := store.PostRow{MessageID: 5, Date: at.UTC(), Text: "old"}
	if got := PostLine(legacy, 0, senders); !strings.HasPrefix(got, "[#5 | "+formatDate(at)+"]") {
		t.Errorf("legacy line = %q", got)
	}

	// Unresolved stamped sender renders unknown(<id>).
	unresolved := store.PostRow{MessageID: 6, Date: at.UTC(), Text: "x", SenderID: i64(99)}
	if got := PostLine(unresolved, 0, senders); !strings.Contains(got, "unknown(99)") {
		t.Errorf("unresolved sender = %q", got)
	}

	// Truncation counts RUNES after blank-line collapse (a Cyrillic post's limit means characters).
	cyr := store.PostRow{MessageID: 8, Date: at.UTC(), Text: "привет мир"}
	got := PostLine(cyr, 6, senders)
	if !strings.Contains(got, "привет …[truncated]") {
		t.Errorf("rune truncation = %q", got)
	}
	if strings.Contains(got, "мир") {
		t.Error("text beyond the rune limit leaked")
	}

	// No truncation at limit 0 (the default knob).
	full := PostLine(cyr, 0, senders)
	if !strings.Contains(full, "привет мир") || strings.Contains(full, "truncated") {
		t.Errorf("limit 0 must not truncate: %q", full)
	}
}

func TestMarkdownBlockShapes(t *testing.T) {
	at := time.Date(2026, 12, 18, 9, 5, 0, 0, time.Local)
	senders := map[int64]store.UserRow{42: {Username: sptr("alice")}}

	row := store.PostRow{MessageID: 12, Date: at.UTC(), Text: "body\n\nagain", SenderID: i64(42), ReplyToMsgID: i64(7)}
	want := fmt.Sprintf("### 12\n\n*alice(42) → #7 · %s*\n\nbody\nagain", formatDate(at))
	if got := MarkdownBlock(row, senders); got != want {
		t.Errorf("block =\n%q\nwant\n%q", got, want)
	}

	// NULL sender: the stamp is the bare timestamp — no author segment at all.
	legacy := store.PostRow{MessageID: 3, Date: at.UTC(), Text: "t"}
	if got := MarkdownBlock(legacy, senders); !strings.Contains(got, "*"+formatDate(at)+"*") {
		t.Errorf("legacy stamp = %q", got)
	}

	// Topic-root chains never show an arrow here either.
	rooted := store.PostRow{MessageID: 4, Date: at.UTC(), Text: "t", SenderID: i64(42), ThreadID: i64(900), ReplyToMsgID: i64(900)}
	if got := MarkdownBlock(rooted, senders); strings.Contains(got, "→") {
		t.Errorf("topic-root arrow leaked into markdown: %q", got)
	}
}

func TestForumSectionsOrderingAndFallbacks(t *testing.T) {
	rows := []store.PostRow{
		{MessageID: 1, ThreadID: i64(900)}, // t900's earliest post decides section order
		{MessageID: 2},                     // general bucket
		{MessageID: 3, ThreadID: i64(850)},
		{MessageID: 4, ThreadID: i64(900)},
	}

	if got := ForumSections([]store.PostRow{{MessageID: 1}, {MessageID: 2}}, nil); got != nil {
		t.Error("unthreaded rows must yield nil sections (bit-for-bit flat output)")
	}

	secs := ForumSections(rows, map[int64]string{900: "General"})
	if len(secs) != 3 {
		t.Fatalf("sections = %d, want 3", len(secs))
	}
	if secs[0].Label != "No topic" || len(secs[0].Rows) != 1 || secs[0].Rows[0].MessageID != 2 {
		t.Errorf("NULL bucket first: %+v", secs[0])
	}
	if secs[1].Label != "General (#900)" { // earliest post (id 1) sorts t900 ahead of t850
		t.Errorf("topic order: %q", secs[1].Label)
	}
	if len(secs[1].Rows) != 2 {
		t.Errorf("t900 rows = %d, want both posts of that topic", len(secs[1].Rows))
	}
	if secs[2].Label != "#850" { // uncached/deleted topic falls back to bare id
		t.Errorf("fallback label: %q", secs[2].Label)
	}
}

func TestPostsUserContentFlatAndGroupedHeaders(t *testing.T) {
	at := time.Date(2026, 12, 18, 10, 0, 0, 0, time.Local)
	rows := []store.PostRow{{MessageID: 1, Date: at.UTC(), Text: "a"}}

	flat := PostsUserContent("Chan", rows, 0, nil, nil)
	if !strings.HasPrefix(flat, "Channel: Chan\nPosts (1), chronological:\n\n[#1 | ") {
		t.Errorf("flat header = %q", flat[:min(60, len(flat))])
	}

	grouped := PostsUserContent("Chan", append(rows, store.PostRow{MessageID: 2, Date: at.UTC(), Text: "b", ThreadID: i64(900)}), 0, nil,
		[]ForumSection{{Label: "No topic"}, {Label: "General (#900)"}})
	for _, want := range []string{
		"Posts (2), grouped by forum topic — sections below, each chronological (posts with no topic stamp first):",
		"--- Topic: No topic ---",
		"--- Topic: General (#900) ---",
	} {
		if !strings.Contains(grouped, want) {
			t.Errorf("grouped prompt missing %q:\n%s", want, grouped)
		}
	}
}

// ---------------------------------------------------------------------------
// output path contract (rules 9/15)
// ---------------------------------------------------------------------------

func TestOutputPathAliasContract(t *testing.T) {
	st := newStore(t)
	settings := config.Settings{Paths: config.PathSettings{OutDir: "out"}}
	p, _ := day("2026-12-18", 2026, time.December, 18)

	// No alias, no username: tg<id> fallback.
	got, err := OutputPath(settings, st, 555, nil, nil, p, false)
	if err != nil || got != "out/tg555_2026-12-18.md" {
		t.Errorf("fallback = %q (%v)", got, err)
	}

	// Username fallback while no alias exists yet.
	got, _ = OutputPath(settings, st, 555, sptr("durov"), nil, p, false)
	if got != "out/durov_2026-12-18.md" {
		t.Errorf("username fallback = %q", got)
	}

	// Stored alias wins over the username.
	if err := st.AddChannel(555, "durov", "Durov"); err != nil {
		t.Fatal(err)
	}
	if err := st.SetChannelAlias(555, "chan_alias"); err != nil {
		t.Fatal(err)
	}
	got, _ = OutputPath(settings, st, 555, sptr("durov"), nil, p, false)
	if got != "out/chan_alias_2026-12-18.md" {
		t.Errorf("alias wins = %q", got)
	}

	// Topic infix: numeric fallback first, then alias preference; merged swaps the suffix entirely.
	got, _ = OutputPath(settings, st, 555, sptr("durov"), i64(900), p, false)
	if got != "out/chan_alias_t900_2026-12-18.md" {
		t.Errorf("topic numeric infix = %q", got)
	}
	if err := st.ReplaceTopics(555, []store.TopicInsert{{TopicID: 900, Title: "General"}}); err != nil {
		t.Fatal(err)
	}
	if err := st.SetTopicAlias(555, 900, "general"); err != nil {
		t.Fatal(err)
	}
	got, _ = OutputPath(settings, st, 555, sptr("durov"), i64(900), p, false)
	if got != "out/chan_alias_tgeneral_2026-12-18.md" {
		t.Errorf("topic alias infix = %q", got)
	}
	got, _ = OutputPath(settings, st, 555, sptr("durov"), i64(900), p, true)
	if got != "out/chan_alias_tgeneral_merged.md" {
		t.Errorf("merged name = %q", got)
	}
	got, _ = OutputPath(settings, st, 555, sptr("durov"), nil, p, true)
	if got != "out/chan_alias_merged.md" {
		t.Errorf("merged whole-channel name = %q", got)
	}
}

// ---------------------------------------------------------------------------
// summarize end-to-end (stubbed LLM + real SQLite)
// ---------------------------------------------------------------------------

func TestSummarizeChannelFullFileShape(t *testing.T) {
	st := newStore(t)
	p, start := day("2026-12-18", 2026, time.December, 18)
	seedChannelRow(t, st, 555, "socksfactory", "Socks Factory")

	addPost(t, st, 555, 1, start.Add(9*time.Hour), "morning news (#context)")
	stampSender(t, st, 555, 1, 42)
	cacheUser(t, st, 42, "alice", "", "", "")

	addPost(t, st, 555, 2, start.Add(10*time.Hour), "   ") // whitespace-only: counted, skipped without text
	addPost(t, st, 555, 3, start.Add(11*time.Hour), "evening wrap-up")
	// post 3 keeps a legacy NULL sender on purpose

	stub := newPromptStub(t, "## Highlights\n- the morning item (#1)\n")
	settings := digestSettings(stub.url)
	settings.Paths.OutDir = t.TempDir()

	var path string
	stdout, stderr := captureStd(t, func() {
		got, err := SummarizeChannel(context.Background(), settings, st, 555, sptr("socksfactory"), sptr("Socks Factory"), p, ScopeOpts{})
		if err != nil {
			t.Fatalf("summarize: %v", err)
		}
		path = got
	})
	if stderr != "" {
		t.Errorf("unexpected stderr: %q", stderr)
	}

	// Progress narration — exact lines (rule 8's never-silent run).
	for _, want := range []string{
		"[Socks Factory] 2 text post(s) — generating digest ...\n",
		"[Socks Factory] digest written to " + path + "\n",
	} {
		if !strings.Contains(stdout, want) {
			t.Errorf("stdout missing %q:\n%s", want, stdout)
		}
	}

	raw, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("read digest: %v", err)
	}
	text := string(raw)

	for _, want := range []string{
		"# Socks Factory — digest\n",
		"- Channel: [@socksfactory](https://t.me/socksfactory) (Telegram id 555)\n",
		"- Posts in period: 3 (message ids 1–3), skipped 1 without text\n",
		"- Period: " + p.Description + " · times shown in " + p.TZLabel + "\n",
		"· model `test-model`\n",
		"\n---\n\n",
		// Body verbatim — no post-processing, no linkification of anything.
		"## Highlights\n- the morning item (#1)\n",
		// Always-appended tail: every text post, uncited ones included (rule 9).
		"## Posts (2)\n",
		"### 1\n",
		"*alice(42) · " + formatDate(start.Add(9*time.Hour)) + "*\n",
		"morning news (#context)",
		"### 3\n",
	} {
		if !strings.Contains(text, want) {
			t.Errorf("digest missing %q:\n%s", want, text)
		}
	}
	// Legacy NULL-sender post: bare timestamp stamp, no author segment (and never unknown()).
	if strings.Contains(text, "unknown(") {
		t.Error("NULL sender must omit the author entirely")
	}

	// The prompt showed the model exactly what it should see.
	if len(stub.prompts) != 1 || !strings.Contains(stub.prompts[0], "Channel: Socks Factory\nPosts (2), chronological:") {
		t.Fatalf("prompt = %v", stub.prompts)
	}
	if !strings.Contains(stub.prompts[0], "[#1 | alice(42) | ") {
		t.Errorf("prompt author segment wrong:\n%s", stub.prompts[0])
	}
	if !strings.Contains(stub.prompts[0], "#3") || !strings.Contains(stub.prompts[0], "evening wrap-up") {
		t.Error("all text posts must reach the prompt regardless of citations (rule 7)")
	}
}

func TestSummarizeDeterminismAcrossModelOutputs(t *testing.T) {
	st := newStore(t)
	p, start := day("2026-12-18", 2026, time.December, 18)
	seedChannelRow(t, st, 555, "", "Nameless Chan") // no username: tg-id filename fallback
	addPost(t, st, 555, 1, start.Add(9*time.Hour), "one")
	addPost(t, st, 555, 2, start.Add(10*time.Hour), "two")

	outDir := t.TempDir()
	runA := func(content string) (string, string) {
		stub := newPromptStub(t, content)
		settings := digestSettings(stub.url)
		settings.Paths.OutDir = outDir
		var path string
		captureStd(t, func() {
			got, err := SummarizeChannel(context.Background(), settings, st, 555, nil, sptr("Nameless Chan"), p, ScopeOpts{})
			if err != nil {
				t.Fatalf("summarize: %v", err)
			}
			path = got
		})
		raw, _ := os.ReadFile(path)
		return string(raw), path
	}

	textA, pathA := runA("- cites (#1)\n")
	textB, pathB := runA("- invented (#999) and see https://example.com (verbatim passthrough)\n")

	if pathA != filepath.Join(outDir, "tg555_2026-12-18.md") || pathB != pathA {
		t.Errorf("paths = %q / %q", pathA, pathB)
	}
	if !strings.Contains(textB, "https://example.com") || !strings.Contains(textB, "(#999)") {
		t.Error("model-written refs/URLs must stay verbatim — zero post-processing (rule 9)")
	}
	tailA := textA[strings.Index(textA, "## Posts ("):]
	tailB := textB[strings.Index(textB, "## Posts ("):]
	if tailA != tailB {
		t.Errorf("tails differ across model outputs:\n%q\n%q", tailA, tailB)
	}
	if !strings.Contains(tailA, "### 2") { // the uncited post is in the tail anyway
		t.Error("uncited post missing from tail")
	}
	if !strings.Contains(textA, "- Channel: private chat, Telegram id 555\n") {
		t.Error("private-chat channel line wrong")
	}
}

func TestSummarizeEmptyAndTextlessPeriods(t *testing.T) {
	st := newStore(t)
	p, start := day("2026-12-18", 2026, time.December, 18)
	seedChannelRow(t, st, 555, "chan", "Chan")

	stub := newPromptStub(t, "unused — must never be called for empty periods")
	settings := digestSettings(stub.url)
	settings.Paths.OutDir = t.TempDir()

	// Empty period: message, no file, exit-0 surface (empty path + nil error).
	var got string
	stdout, _ := captureStd(t, func() {
		var err error
		got, err = SummarizeChannel(context.Background(), settings, st, 555, sptr("chan"), sptr("Chan"), p, ScopeOpts{})
		if err != nil {
			t.Fatalf("empty period: %v", err)
		}
	})
	if got != "" || !strings.Contains(stdout, "[Chan] no posts in period ("+p.Description+")") {
		t.Errorf("empty period = (%q, stdout %q)", got, stdout)
	}

	// Textless-only period: counted in stats, never prompted.
	addPost(t, st, 555, 1, start.Add(9*time.Hour), "")
	stdout2, _ := captureStd(t, func() {
		got, err := SummarizeChannel(context.Background(), settings, st, 555, sptr("chan"), sptr("Chan"), p, ScopeOpts{})
		if err != nil || got != "" {
			t.Fatalf("textless period = (%q, %v)", got, err)
		}
	})
	if !strings.Contains(stdout2, "[Chan] 1 post(s) in period, none with text — nothing to summarize") {
		t.Errorf("stdout = %q", stdout2)
	}
	if _, err := os.Stat(filepath.Join(settings.Paths.OutDir, "chan_2026-12-18.md")); !os.IsNotExist(err) {
		t.Error("no digest file may be written for a textless period")
	}
	if len(stub.prompts) != 0 {
		t.Errorf("the LLM must never see empty/textless periods: %v", stub.prompts)
	}
}

func TestSummarizeForumWholeChannelGrouping(t *testing.T) {
	st := newStore(t)
	p, start := day("2026-12-18", 2026, time.December, 18)
	seedChannelRow(t, st, 555, "forumchan", "Forum Chan")

	addPost(t, st, 555, 1, start.Add(9*time.Hour), "general chatter")               // NULL bucket
	addPost(t, st, 555, 2, start.Add(10*time.Hour), "topic nine zero zero opener")  // thread 900 (earliest post first)
	addPost(t, st, 555, 3, start.Add(11*time.Hour), "topic eight five zero opener") // thread 850
	stampThread(t, st, 555,
		store.ThreadStamp{MessageID: 2, ThreadID: i64(900)},
		store.ThreadStamp{MessageID: 3, ThreadID: i64(850)})
	if err := st.ReplaceTopics(555, []store.TopicInsert{{TopicID: 900, Title: "Main"}}); err != nil {
		t.Fatal(err) // 850 deliberately uncached => "#850" fallback label
	}

	stub := newPromptStub(t, "- digest\n")
	settings := digestSettings(stub.url)
	settings.Paths.OutDir = t.TempDir()

	captureStd(t, func() {
		if _, err := SummarizeChannel(context.Background(), settings, st, 555, sptr("forumchan"), sptr("Forum Chan"), p, ScopeOpts{}); err != nil {
			t.Fatalf("summarize: %v", err)
		}
	})

	raw, _ := os.ReadFile(filepath.Join(settings.Paths.OutDir, "forumchan_2026-12-18.md"))
	text := string(raw)

	for _, want := range []string{
		"- Topics in period: 2\n", // NULL-bucket posts are not a topic (rule 13 phrasing)
		"## Topic: No topic\n",    // grouped tail, NULL first
		"## Topic: Main (#900)\n", // titled section before the uncached one
		"## Topic: #850\n",        // bare-id fallback for the deleted/uncached topic
		"general chatter",         // nothing dropped from whole-channel runs
	} {
		if !strings.Contains(text, want) {
			t.Errorf("digest missing %q:\n%s", want, text)
		}
	}

	// Tail section order: No topic first, then topics by earliest post.
	iGeneral := strings.Index(text, "## Topic: No topic")
	i900 := strings.Index(text, "## Topic: Main (#900)")
	i850 := strings.Index(text, "## Topic: #850")
	if !(iGeneral >= 0 && iGeneral < i900 && i900 < i850) {
		t.Errorf("section order wrong: %d/%d/%d", iGeneral, i900, i850)
	}

	// The prompt carries the same grouping the tail does.
	prompt := stub.prompts[0]
	for _, want := range []string{"grouped by forum topic", "--- Topic: No topic ---", "--- Topic: Main (#900) ---", "--- Topic: #850 ---"} {
		if !strings.Contains(prompt, want) {
			t.Errorf("prompt missing %q:\n%s", want, prompt)
		}
	}
}

func TestSummarizeTopicScopedExcludesGeneralPosts(t *testing.T) {
	st := newStore(t)
	p, start := day("2026-12-18", 2026, time.December, 18)
	seedChannelRow(t, st, 555, "forumchan", "Forum Chan")

	addPost(t, st, 555, 1, start.Add(9*time.Hour), "general chatter")   // must stay OUT of the scope
	addPost(t, st, 555, 2, start.Add(10*time.Hour), "inside the topic") // thread 900
	stampThread(t, st, 555, store.ThreadStamp{MessageID: 2, ThreadID: i64(900)})

	stub := newPromptStub(t, "- scoped digest\n")
	settings := digestSettings(stub.url)
	settings.Paths.OutDir = t.TempDir()

	var path string
	stdout, _ := captureStd(t, func() {
		got, err := SummarizeChannel(context.Background(), settings, st, 555, sptr("forumchan"), sptr("Forum Chan"), p,
			ScopeOpts{ThreadID: i64(900), TopicTitle: sptr("Main")})
		if err != nil {
			t.Fatalf("summarize: %v", err)
		}
		path = got
	})

	if path != filepath.Join(settings.Paths.OutDir, "forumchan_t900_2026-12-18.md") {
		t.Errorf("scoped filename = %q (no topic alias set => numeric infix)", path)
	}
	if !strings.Contains(stdout, "[Forum Chan / Main] 1 text post(s)") {
		t.Errorf("scope label wrong:\n%s", stdout)
	}

	raw, _ := os.ReadFile(path)
	text := string(raw)
	if !strings.Contains(text, "- Topic: Main\n") {
		t.Errorf("header topic line missing:\n%s", text)
	}
	if strings.Contains(text, "general chatter") {
		t.Error("NULL-thread post leaked into a topic-scoped digest (rule 13)")
	}

	// Scoped runs stay flat/chronological — no forum grouping on this surface.
	prompt := stub.prompts[0]
	for _, want := range []string{"Posts (1), chronological:", "inside the topic"} {
		if !strings.Contains(prompt, want) {
			t.Errorf("scoped prompt missing %q:\n%s", want, prompt)
		}
	}
	if strings.Contains(prompt, "--- Topic:") {
		t.Error("topic-scoped prompts must not carry forum section markers")
	}
}

func TestSummarizeChannelAsSenderInjection(t *testing.T) {
	st := newStore(t)
	p, start := day("2026-12-18", 2026, time.December, 18)
	seedChannelRow(t, st, 555, "broadcastchan", "Broadcast Chan")

	addPost(t, st, 555, 1, start.Add(9*time.Hour), "channel-authored post")
	stampSender(t, st, 555, 1, 555) // the host chat itself: never in the users cache (fetch excludes it)

	stub := newPromptStub(t, "- body\n")
	settings := digestSettings(stub.url)
	settings.Paths.OutDir = t.TempDir()

	var path string
	captureStd(t, func() {
		got, err := SummarizeChannel(context.Background(), settings, st, 555, sptr("broadcastchan"), sptr("Broadcast Chan"), p, ScopeOpts{})
		if err != nil {
			t.Fatalf("summarize: %v", err)
		}
		path = got
	})

	raw, _ := os.ReadFile(path)
	text := string(raw)
	if !strings.Contains(text, "*broadcastchan(555) · ") { // username wins exactly like any cached sender
		t.Errorf("channel-as-sender label wrong:\n%s", text)
	}
	if strings.Contains(text, "unknown(555)") {
		t.Error("host-chat identity must come from the channels row, not unknown()")
	}
	// The prompt attributes it too — same shared helper feeds every surface.
	if !strings.Contains(stub.prompts[0], "[#1 | broadcastchan(555) | ") {
		t.Errorf("prompt author segment wrong:\n%s", stub.prompts[0])
	}
}

func TestSummarizeLLMFailureSurfacesAsError(t *testing.T) {
	st := newStore(t)
	p, start := day("2026-12-18", 2026, time.December, 18)
	seedChannelRow(t, st, 555, "chan", "Chan")
	addPost(t, st, 555, 1, start.Add(9*time.Hour), "x")

	cs := newChatServer(t, func(_ map[string]any) (int, string) { return 200, completionJSON("", "") })
	settings := digestSettings(cs.srv.URL)
	settings.Paths.OutDir = t.TempDir()

	_, err := SummarizeChannel(context.Background(), settings, st, 555, sptr("chan"), sptr("Chan"), p, ScopeOpts{})
	if err == nil || !IsDigestError(err) {
		t.Fatalf("empty model response must surface cleanly, got %v", err)
	}
	if _, statErr := os.Stat(filepath.Join(settings.Paths.OutDir, "chan_2026-12-18.md")); !os.IsNotExist(statErr) {
		t.Error("a failed generation must not leave a partial digest behind")
	}
}
