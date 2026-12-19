package cli

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"tgdigest/internal/config"
	"tgdigest/internal/periods"
	"tgdigest/internal/store"
)

// ---------------------------------------------------------------------------
// harness: temp env + captured stdout/stderr around one Main invocation
// ---------------------------------------------------------------------------

type testEnv struct {
	dir     string
	cfgPath string
	dbPath  string
	outDir  string
}

// newEnv builds a throwaway working dir with a minimal config.json (JSON keys per
// internal/config) and scrubs the TGDIGEST_* env overrides so ambient settings can't
// leak into a test run. Tests are sequential by design — t.Setenv forbids Parallel.
func newEnv(t *testing.T, llmBaseURL string) *testEnv {
	t.Helper()
	for _, name := range []string{"TGDIGEST_CONFIG", "TGDIGEST_API_ID", "TGDIGEST_API_HASH", "TGDIGEST_LLM_BASE_URL", "TGDIGEST_MODEL", "TGDIGEST_PROXY"} {
		t.Setenv(name, "")
	}
	dir := t.TempDir()
	outDir := filepath.Join(dir, "out")
	if err := os.MkdirAll(outDir, 0o755); err != nil {
		t.Fatal(err)
	}
	dbPath := filepath.Join(dir, "tgdigest.db")
	cfg := fmt.Sprintf(`{
  "telegram": {"api_id": 1, "api_hash": "x", "session": %q},
  "llm": {"base_url": %q, "model": "stub-model"},
  "digest": {"fetch_limit": 0},
  "paths": {"db": %q, "out_dir": %q}
}`, filepath.Join(dir, "t.session"), llmBaseURL, dbPath, outDir)
	cfgPath := filepath.Join(dir, "config.json")
	if err := os.WriteFile(cfgPath, []byte(cfg), 0o600); err != nil {
		t.Fatal(err)
	}
	return &testEnv{dir: dir, cfgPath: cfgPath, dbPath: dbPath, outDir: outDir}
}

// runCLI swaps os.Stdout/os.Stderr for pipes, runs one Main invocation and returns
// the exit code plus both streams. All narration in cli/digest/fetch resolves these
// globals at call time, so every user-facing line is captured here.
func runCLI(t *testing.T, args ...string) (int, string, string) {
	t.Helper()
	origOut, origErr := os.Stdout, os.Stderr
	r1, w1, err := os.Pipe()
	if err != nil {
		t.Fatal(err)
	}
	r2, w2, err := os.Pipe()
	if err != nil {
		t.Fatal(err)
	}
	os.Stdout, os.Stderr = w1, w2
	var wg sync.WaitGroup
	var outBuf, errBuf bytes.Buffer
	wg.Add(2)
	go func() { defer wg.Done(); io.Copy(&outBuf, r1) }()
	go func() { defer wg.Done(); io.Copy(&errBuf, r2) }()

	rc := Main(args)

	os.Stdout, os.Stderr = origOut, origErr
	w1.Close()
	w2.Close()
	wg.Wait()
	return rc, outBuf.String(), errBuf.String()
}

// seedStore opens the env's database for direct seeding (schema is created on open),
// runs fn with it and closes again — CLI invocations then see a quiescent file.
func seedStore(t *testing.T, env *testEnv, fn func(st *store.Store)) {
	t.Helper()
	st, err := store.Open(env.dbPath)
	if err != nil {
		t.Fatal(err)
	}
	fn(st)
	if err := st.Close(); err != nil {
		t.Fatal(err)
	}
}

func strPtr(s string) *string { return &s }
func i64Ptr(v int64) *int64   { return &v }

// dayPeriod resolves a past calendar day the same way the CLI does, so seeded posts
// land strictly inside the window regardless of the runner's timezone.
func dayPeriod(t *testing.T, daysAgo int) periods.Period {
	t.Helper()
	d := time.Now().AddDate(0, 0, -daysAgo).Format("2006-01-02")
	ps, err := periods.Resolve(periods.Selection{Day: d}, nil)
	if err != nil {
		t.Fatal(err)
	}
	return ps[0]
}

// stubLLM serves OpenAI-shaped completions and counts requests; content varies per
// call so regeneration can be proven by file contents, not just timestamps.
func stubLLM(t *testing.T) (url string, calls *atomic.Int32) {
	t.Helper()
	var n atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		k := n.Add(1)
		io.Copy(io.Discard, r.Body)
		fmt.Fprintf(w, `{"choices":[{"message":{"content":"summary-%d"},"finish_reason":"stop"}]}`, k)
	}))
	t.Cleanup(srv.Close)
	return srv.URL, &n
}

// swapCatchUp replaces the summarize refresh seam for one test and restores it after.
func swapCatchUp(t *testing.T, fn func(ctx context.Context, settings *config.Settings, st *store.Store, specs []string) (map[int64]bool, error)) {
	t.Helper()
	orig := summarizeCatchUp
	summarizeCatchUp = fn
	t.Cleanup(func() { summarizeCatchUp = orig })
}

// ---------------------------------------------------------------------------
// top-level surface: version, usage, unknown command, flag errors
// ---------------------------------------------------------------------------

func TestVersionUsageUnknownCommand(t *testing.T) {
	rc, out, _ := runCLI(t, "--version")
	if rc != 0 || strings.TrimSpace(out) != "tgdigest "+Version {
		t.Fatalf("--version: rc=%d out=%q", rc, out)
	}

	rc, _, errOut := runCLI(t) // no subcommand → argparse-style usage error
	if rc != 2 || !strings.Contains(errOut, "usage: tgdigest") {
		t.Fatalf("no-args: rc=%d err=%q", rc, errOut)
	}

	rc, out, _ = runCLI(t, "-h")
	if rc != 0 || !strings.Contains(out, "usage: tgdigest") {
		t.Fatalf("-h: rc=%d out=%q", rc, out)
	}

	rc, _, errOut = runCLI(t, "bogus")
	if rc != 2 || !strings.Contains(errOut, `unknown command "bogus"`) {
		t.Fatalf("unknown cmd: rc=%d err=%q", rc, errOut)
	}
}

func TestFlagParseErrorsExit2(t *testing.T) {
	env := newEnv(t, "http://127.0.0.1:9/v1")
	// Bad flag value on a subcommand → exit 2 (flag package already narrated it).
	rc, _, _ := runCLI(t, "fetch", "--config", env.cfgPath, "--limit", "abc")
	if rc != 2 {
		t.Fatalf("--limit abc: rc=%d", rc)
	}
	// Unknown flag → exit 2.
	rc, _, _ = runCLI(t, "view", "--config", env.cfgPath, "--nope")
	if rc != 2 {
		t.Fatalf("unknown flag: rc=%d", rc)
	}
}

func TestLimitValidation(t *testing.T) {
	env := newEnv(t, "http://127.0.0.1:9/v1")
	rc, _, errOut := runCLI(t, "fetch", "--config", env.cfgPath, "--limit", "-5")
	if rc != 2 || !strings.Contains(errOut, "--limit must be >= 0 (0 = unlimited window)") {
		t.Fatalf("negative limit: rc=%d err=%q", rc, errOut)
	}
	// --limit 0 is legal (unlimited window): on an empty DB the command takes the
	// no-channels path before any network work, so rc stays 0.
	rcc, _, _ := runCLI(t, "fetch", "--config", env.cfgPath, "--limit", "0")
	if rcc != 0 {
		t.Fatalf("--limit 0: rc=%d (want the empty-store early exit)", rcc)
	}
}

// ---------------------------------------------------------------------------
// topic-suffix rejection on channel-level commands — before any network work
// ---------------------------------------------------------------------------

func TestSuffixRejectionBeforeNetworkWork(t *testing.T) {
	env := newEnv(t, "http://127.0.0.1:9/v1")
	seedStore(t, env, func(st *store.Store) {
		if err := st.AddChannel(100, "newschan", "News"); err != nil {
			t.Fatal(err)
		}
	})

	cases := [][]string{
		{"fetch", "-c", "newschan/5"},
		{"update", "-c", "newschan/5"},
		{"topics", "-c", "newschan/5"},
		{"channels", "--remove", "newschan/5"},
		{"aliases", "-c", "newschan/5"},
	}
	for _, args := range cases {
		full := append([]string{args[0], "--config", env.cfgPath}, args[1:]...)
		rc, _, errOut := runCLI(t, full...)
		if rc != 2 || !strings.Contains(errOut, "works on whole channels") {
			t.Fatalf("%v: rc=%d err=%q", args, rc, errOut)
		}
	}
}

// ---------------------------------------------------------------------------
// empty-store messages and stored-only guards (update/topics), all offline
// ---------------------------------------------------------------------------

func TestEmptyStoreAndStoredOnlyGuards(t *testing.T) {
	env := newEnv(t, "http://127.0.0.1:9/v1")

	rc, out, _ := runCLI(t, "fetch", "--config", env.cfgPath)
	if rc != 0 || !strings.Contains(out, "No channels stored yet — add one with:  tgdigest fetch -c @username") {
		t.Fatalf("fetch empty: rc=%d out=%q", rc, out)
	}
	rc, out, _ = runCLI(t, "update", "--config", env.cfgPath)
	if rc != 0 || !strings.Contains(out, "No channels stored yet — nothing to update. Add one with:  tgdigest fetch -c @username") {
		t.Fatalf("update empty: rc=%d out=%q", rc, out)
	}

	seedStore(t, env, func(st *store.Store) {
		if err := st.AddChannel(100, "newschan", "News"); err != nil {
			t.Fatal(err)
		}
	})
	rc, _, errOut := runCLI(t, "update", "--config", env.cfgPath, "-c", "ghost")
	if rc != 2 || !strings.Contains(errOut, "not in the database: ghost — nothing updated.") {
		t.Fatalf("update unknown: rc=%d err=%q", rc, errOut)
	}
	rc, _, errOut = runCLI(t, "topics", "--config", env.cfgPath, "-c", "ghost")
	if rc != 2 || !strings.Contains(errOut, "not in the database: ghost — nothing listed.") {
		t.Fatalf("topics unknown: rc=%d err=%q", rc, errOut)
	}
	rc, _, errOut = runCLI(t, "topics", "--config", env.cfgPath)
	if rc != 2 || !strings.Contains(errOut, "no channel given") {
		t.Fatalf("topics no -c: rc=%d err=%q", rc, errOut)
	}
}

// ---------------------------------------------------------------------------
// channels listing + atomic removal (rule 12)
// ---------------------------------------------------------------------------

func TestChannelsListingAndRemovalAtomicity(t *testing.T) {
	env := newEnv(t, "http://127.0.0.1:9/v1")
	seedStore(t, env, func(st *store.Store) {
		if err := st.AddChannel(100, "alpha", "Alpha Chan"); err != nil {
			t.Fatal(err)
		}
		if err := st.SetChannelAlias(100, "alpha"); err != nil {
			t.Fatal(err)
		}
		n, err := st.InsertPosts(100, []store.PostInsert{
			{MessageID: 2, Date: time.Now().Add(-time.Hour), Text: "b"},
			{MessageID: 1, Date: time.Now().Add(-2 * time.Hour), Text: "a"},
		})
		if err != nil || n != 2 {
			t.Fatal(err)
		}
		if err := st.AddChannel(200, "", "Nameless"); err != nil { // no username → tg<id> fallback
			t.Fatal(err)
		}
	})

	rc, out, _ := runCLI(t, "channels", "--config", env.cfgPath)
	if rc != 0 {
		t.Fatalf("channels: rc=%d", rc)
	}
	for _, want := range []string{"ALIAS", "POSTS", "LATEST POST", "LAST FETCH", "alpha", "tg200"} {
		if !strings.Contains(out, want) {
			t.Fatalf("channels listing missing %q in:\n%s", want, out)
		}
	}
	if !strings.Contains(out, "1 channel(s) without an alias") { // only tg200 lacks one — alpha carries its username as alias
		t.Fatalf("alias footer unexpected:\n%s", out)
	}

	// Unknown spec anywhere in the list → nothing removed at all (rule 12).
	rc, _, errOut := runCLI(t, "channels", "--config", env.cfgPath, "--remove", "alpha", "--remove", "ghost")
	if rc != 2 || !strings.Contains(errOut, "no such stored channel(s): ghost — nothing removed") {
		t.Fatalf("atomic remove: rc=%d err=%q", rc, errOut)
	}
	rc, out, _ = runCLI(t, "channels", "--config", env.cfgPath)
	if !strings.Contains(out, "alpha") || !strings.Contains(out, "tg200") {
		t.Fatalf("post-abort listing changed:\n%s", out)
	}

	// Successful removal prints the count line and cascades posts away.
	rc, out, _ = runCLI(t, "channels", "--config", env.cfgPath, "--remove", "@alpha")
	if rc != 0 || !strings.Contains(out, "Removed @alpha (2 post(s))") {
		t.Fatalf("removed: rc=%d out=%q", rc, out)
	}
	rc, out, _ = runCLI(t, "channels", "--config", env.cfgPath)
	if strings.Contains(out, "alpha") || !strings.Contains(out, "tg200") {
		t.Fatalf("listing after removal:\n%s", out)
	}
}

// ---------------------------------------------------------------------------
// aliases listing + --fill against a dead LLM (deterministic pass survives)
// ---------------------------------------------------------------------------

func TestAliasesListingAndDeadLLMFill(t *testing.T) {
	env := newEnv(t, "http://127.0.0.1:9/v1") // port 9 is discard → instant ECONNREFUSED
	seedStore(t, env, func(st *store.Store) {
		if err := st.AddChannel(100, "alpha", "Alpha Chan"); err != nil {
			t.Fatal(err)
		}
		if err := st.AddChannel(200, "", "Beta Nameless"); err != nil { // title'd → queued for LLM
			t.Fatal(err)
		}
	})

	rc, out, _ := runCLI(t, "aliases", "--config", env.cfgPath)
	if rc != 0 {
		t.Fatalf("aliases listing: rc=%d", rc)
	}
	for _, want := range []string{"CHANNEL", "ALIAS", "TITLE", "@alpha", "tg200", "Beta Nameless"} {
		if !strings.Contains(out, want) {
			t.Fatalf("listing missing %q in:\n%s", want, out)
		}
	}
	if !strings.Contains(out, "2 entit(y/ies) without an alias — generate with `tgdigest aliases --fill`.") {
		t.Fatalf("missing-alias footer unexpected:\n%s", out)
	}

	// Fill: pass 1 deterministically gives alpha its username; the title'd nameless
	// channel needs the LLM, which is dead → llm_error surfaces AFTER the listing, rc 2.
	rc, out, errOut := runCLI(t, "aliases", "--config", env.cfgPath, "--fill")
	if rc != 2 {
		t.Fatalf("dead-llm fill: rc=%d", rc)
	}
	if !strings.Contains(out, "Filled: 1 channel alias(es)") {
		t.Fatalf("fill parts wording unexpected:\n%s", out)
	}
	if !strings.Contains(errOut, "error: LLM unavailable for the generated part of this fill —") {
		t.Fatalf("llm_error line missing:\n%s", errOut)
	}
	seedStore(t, env, func(st *store.Store) {
		a, err := st.ChannelAlias(100)
		if err != nil || a == nil || *a != "alpha" {
			t.Fatalf("deterministic alias not persisted: %v %v", a, err)
		}
		b, err := st.ChannelAlias(200)
		if err != nil || b != nil {
			t.Fatalf("nameless channel should stay NULL after LLM failure: %v %v", b, err)
		}
	})

	// Scoped fill validates ALL specs first — an unknown one fills nothing.
	rc, _, errOut = runCLI(t, "aliases", "--config", env.cfgPath, "--fill", "-c", "ghost")
	if rc != 2 || !strings.Contains(errOut, "no such stored channel(s): ghost") {
		t.Fatalf("scoped validate-all: rc=%d err=%q", rc, errOut)
	}
}

// ---------------------------------------------------------------------------
// view: shapes, forum grouping, media-only notes, validation before output
// ---------------------------------------------------------------------------

// Whole-channel plain view: forum-shaped → grouped sections, "No topic" first (from the text
// post without a thread stamp; media-only posts never reach sections), topics by earliest post.
func TestViewShapesGroupingValidation(t *testing.T) {
	env := newEnv(t, "http://127.0.0.1:9/v1")
	seedStore(t, env, func(st *store.Store) {
		if err := st.AddChannel(300, "forumchan", "Forum Group"); err != nil {
			t.Fatal(err)
		}
		now := time.Now().UTC()
		if err := st.ReplaceTopics(300, []store.TopicInsert{
			{TopicID: 10, Title: "Main", FetchedAt: now},
			{TopicID: 20, Title: "Dev", FetchedAt: now},
		}); err != nil {
			t.Fatal(err)
		}
		if _, err := st.InsertPosts(300, []store.PostInsert{
			{MessageID: 1, Date: now.Add(-3 * time.Hour), Text: "hello main"},
			{MessageID: 2, Date: now.Add(-2 * time.Hour), Text: ""}, // media-only — counted, never rendered
			{MessageID: 3, Date: now.Add(-time.Hour), Text: "dev talk"},
			{MessageID: 4, Date: now.Add(-30 * time.Minute), Text: "no stamp here"}, // NULL thread → No topic bucket
		}); err != nil {
			t.Fatal(err)
		}
		if _, err := st.RecordThreadInfo(300, []store.ThreadStamp{
			{MessageID: 1, ThreadID: i64Ptr(10)},
			{MessageID: 3, ThreadID: i64Ptr(20)},
		}); err != nil {
			t.Fatal(err)
		}
		if _, err := st.CacheSenders([]store.UserInsert{{TgID: 7, Username: "alice", FetchedAt: now}}); err != nil {
			t.Fatal(err)
		}
		if _, err := st.RecordSenders(300, []store.SenderStamp{{MessageID: 1, SenderID: 7}, {MessageID: 3, SenderID: 7}}); err != nil {
			t.Fatal(err)
		}
		if err := st.AddChannel(301, "mediaonly", ""); err != nil {
			t.Fatal(err)
		}
		if _, err := st.InsertPosts(301, []store.PostInsert{{MessageID: 1, Date: now, Text: ""}}); err != nil {
			t.Fatal(err)
		}
		if err := st.AddChannel(302, "emptychan", ""); err != nil {
			t.Fatal(err)
		}
	})

	// Whole-channel plain view: forum-shaped → grouped sections, "No topic" first.
	rc, out, _ := runCLI(t, "view", "--config", env.cfgPath, "-c", "forumchan")
	if rc != 0 {
		t.Fatalf("view plain: rc=%d", rc)
	}
	head := "@forumchan (Forum Group) — 3 post(s), oldest first · 1 media-only skipped"
	if !strings.Contains(out, head) {
		t.Fatalf("header missing in:\n%s", out)
	}
	iNoTopic := strings.Index(out, "--- Topic: No topic ---")
	iMain := strings.Index(out, "--- Topic: Main (#10) ---")
	iDev := strings.Index(out, "--- Topic: Dev (#20) ---")
	if iNoTopic < 0 || iMain < 0 || iDev < 0 || !(iNoTopic < iMain && iMain < iDev) {
		t.Fatalf("section order wrong (No topic=%d Main=%d Dev=%d):\n%s", iNoTopic, iMain, iDev, out)
	}
	if !strings.Contains(out, "[#1 | alice(7)") || !strings.Contains(out, "hello main") {
		t.Fatalf("post line shape wrong:\n%s", out)
	}

	// Markdown mode: H1 head + bare ### headings + ## topic groups; no plain separators.
	rc, out, _ = runCLI(t, "view", "--config", env.cfgPath, "-M", "-c", "forumchan")
	if rc != 0 {
		t.Fatalf("view -M: rc=%d", rc)
	}
	if !strings.HasPrefix(out, "# "+head+"\n") || !strings.Contains(out, "### 1") || !strings.Contains(out, "## Topic: No topic") {
		t.Fatalf("-M shape wrong:\n%s", out)
	}
	if strings.Contains(out, "--- Topic:") {
		t.Fatalf("-M must not contain plain separators:\n%s", out)
	}

	// Numeric topic scope stays flat; uncached/unknown numeric ids fall back to #<tid>.
	rc, out, _ = runCLI(t, "view", "--config", env.cfgPath, "-c", "forumchan/20")
	if rc != 0 || !strings.Contains(out, "@forumchan (Forum Group) · topic Dev — 1 post(s), oldest first") || strings.Contains(out, "--- Topic:") {
		t.Fatalf("scoped view: rc=%d out=%q", rc, out)
	}
	rc, out, _ = runCLI(t, "view", "--config", env.cfgPath, "-c", "forumchan/999")
	if rc != 0 || !strings.Contains(out, "@forumchan (Forum Group) · topic #999 — no posts stored") {
		t.Fatalf("empty numeric scope: rc=%d out=%q", rc, out)
	}

	// Media-only and empty channels get their own notes.
	rc, out, _ = runCLI(t, "view", "--config", env.cfgPath, "-c", "mediaonly")
	if rc != 0 || !strings.Contains(out, "@mediaonly — no text posts stored (1 media-only)") {
		t.Fatalf("media-only note: rc=%d out=%q", rc, out)
	}
	rc, out, _ = runCLI(t, "view", "--config", env.cfgPath, "-c", "emptychan")
	if rc != 0 || !strings.Contains(out, "@emptychan — no posts stored") {
		t.Fatalf("empty note: rc=%d out=%q", rc, out)
	}

	// Validation runs BEFORE any output: one bad spec among good ones → nothing printed.
	rc, out, errOut := runCLI(t, "view", "--config", env.cfgPath, "-c", "forumchan", "-c", "ghost")
	if rc != 2 || out != "" || !strings.Contains(errOut, "not in the database: ghost") {
		t.Fatalf("validate-before-output (unknown): rc=%d stdout=%q err=%q", rc, out, errOut)
	}
	rc, out, errOut = runCLI(t, "view", "--config", env.cfgPath, "-c", "forumchan/nope")
	if rc != 2 || out != "" || !strings.Contains(errOut, "no topic with alias 'nope'") || !strings.Contains(errOut, "nothing shown") {
		t.Fatalf("validate-before-output (bad alias): rc=%d stdout=%q err=%q", rc, out, errOut)
	}
}

// ---------------------------------------------------------------------------
// summarize: skip gate, -f regeneration, merged artifact, refresh failures,
// unknown specs, topic scoping incl. deferred alias resolution via the seam
// ---------------------------------------------------------------------------

func TestSummarizeSkipGateAndForce(t *testing.T) {
	llmURL, calls := stubLLM(t)
	env := newEnv(t, llmURL)
	per := dayPeriod(t, 3)
	day := per.Label
	var gotSpecs []string
	swapCatchUp(t, func(_ context.Context, _ *config.Settings, _ *store.Store, specs []string) (map[int64]bool, error) {
		gotSpecs = append(gotSpecs, specs...)
		return map[int64]bool{400: true}, nil
	})
	seedStore(t, env, func(st *store.Store) {
		if err := st.AddChannel(400, "newschan", "News Chan"); err != nil {
			t.Fatal(err)
		}
		start := per.StartLocal.Add(12 * time.Hour) // local noon of the window — inside it in any TZ offset
		if _, err := st.InsertPosts(400, []store.PostInsert{
			{MessageID: 1, Date: start, Text: "first"},
			{MessageID: 2, Date: start.Add(time.Minute), Text: ""}, // media-only → tail keeps text only
		}); err != nil {
			t.Fatal(err)
		}
	})

	digestPath := filepath.Join(env.outDir, "newschan_"+day+".md")

	// Run 1: catch-up once for the selection, one LLM pass, file written.
	rc, out, _ := runCLI(t, "summarize", "--config", env.cfgPath, "--day", day, "-c", "newschan")
	if rc != 0 {
		t.Fatalf("run1: rc=%d", rc)
	}
	for _, want := range []string{"Period:", "Catching up 1 channel(s) from Telegram before summarizing ...", "[News Chan] 1 text post(s) — generating digest ...", "Done: 1 digest(s) written, 0 error(s)."} {
		if !strings.Contains(out, want) {
			t.Fatalf("run1 missing %q in:\n%s", want, out)
		}
	}
	if len(gotSpecs) != 1 || gotSpecs[0] != "newschan" { // live spec = username, never an alias
		t.Fatalf("catch-up specs: %v", gotSpecs)
	}
	if calls.Load() != 1 {
		t.Fatalf("run1 LLM calls: %d", calls.Load())
	}
	content, err := os.ReadFile(digestPath)
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(content), "summary-1") || !strings.Contains(string(content), "## Posts (1)") {
		t.Fatalf("run1 digest content wrong:\n%s", content)
	}

	// Run 2: the gate excludes the scope entirely — no catch-up, no LLM, file untouched.
	gotSpecs = nil
	rc, out, _ = runCLI(t, "summarize", "--config", env.cfgPath, "--day", day, "-c", "newschan")
	if rc != 0 {
		t.Fatalf("run2: rc=%d", rc)
	}
	if len(gotSpecs) != 0 {
		t.Fatalf("run2 must not catch up: %v", gotSpecs)
	}
	if strings.Contains(out, "Catching up") {
		t.Fatalf("run2 printed catch-up line:\n%s", out)
	}
	if !strings.Contains(out, "[News Chan] "+digestPath+" exists — skipping (-f to regenerate)") ||
		!strings.Contains(out, "Done: 0 digest(s) written, 1 skipped (digest exists), 0 error(s).") {
		t.Fatalf("run2 narration wrong:\n%s", out)
	}
	if calls.Load() != 1 {
		t.Fatalf("run2 made LLM calls: %d", calls.Load())
	}
	content2, _ := os.ReadFile(digestPath)
	if !bytes.Equal(content, content2) {
		t.Fatal("run2 modified an existing digest")
	}

	// Run 3: -f regenerates — catch-up runs again and the file gets fresh model output.
	gotSpecs = nil
	rc, out, _ = runCLI(t, "summarize", "--config", env.cfgPath, "-f", "--day", day, "-c", "newschan")
	if rc != 0 {
		t.Fatalf("run3: rc=%d", rc)
	}
	if len(gotSpecs) != 1 || calls.Load() != 2 {
		t.Fatalf("run3 catchup=%v llm=%d", gotSpecs, calls.Load())
	}
	content3, _ := os.ReadFile(digestPath)
	if !strings.Contains(string(content3), "summary-2") {
		t.Fatalf("run3 did not overwrite:\n%s", content3)
	}
}

func TestSummarizeMergedArtifact(t *testing.T) {
	llmURL, calls := stubLLM(t)
	env := newEnv(t, llmURL)
	per1 := dayPeriod(t, 4) // d1 and the next day are contiguous → one merged window
	d2 := per1.StartLocal.AddDate(0, 0, 1).Format("2006-01-02")
	seedStore(t, env, func(st *store.Store) {
		if err := st.AddChannel(500, "mergechan", "Merge Chan"); err != nil {
			t.Fatal(err)
		}
		if _, err := st.InsertPosts(500, []store.PostInsert{
			{MessageID: 1, Date: per1.StartLocal.Add(6 * time.Hour), Text: "day one post"},
			{MessageID: 2, Date: per1.StartLocal.Add(30 * time.Hour), Text: "day two post"}, // inside d2's window
		}); err != nil {
			t.Fatal(err)
		}
	})
	swapCatchUp(t, func(_ context.Context, _ *config.Settings, _ *store.Store, specs []string) (map[int64]bool, error) {
		return map[int64]bool{500: true}, nil
	})

	mergedPath := filepath.Join(env.outDir, "mergechan_merged.md")
	// Repeated --day collapses to one flag in both argparse and Go — a two-day selection is the
	// --from/--to pair (inclusive, contiguous by construction).
	rc, out, _ := runCLI(t, "summarize", "--config", env.cfgPath, "--from", per1.Label, "--to", d2, "--merged", "-c", "mergechan")
	if rc != 0 {
		t.Fatalf("merged run: rc=%d out=%q", rc, out)
	}
	if _, err := os.Stat(mergedPath); err != nil {
		t.Fatalf("merged artifact missing: %v", err)
	}
	if calls.Load() != 1 {
		t.Fatalf("merged LLM calls: %d", calls.Load())
	}

	// Same skip-if-exists contract as daily files.
	rc, out, _ = runCLI(t, "summarize", "--config", env.cfgPath, "--from", per1.Label, "--to", d2, "--merged", "-c", "mergechan")
	if !strings.Contains(out, mergedPath+" exists — skipping") || calls.Load() != 1 {
		t.Fatalf("merged gate wrong: rc=%d llm=%d out=%q", rc, calls.Load(), out)
	}
	rc, _, _ = runCLI(t, "summarize", "--config", env.cfgPath, "-f", "--from", per1.Label, "--to", d2, "--merged", "-c", "mergechan")
	if calls.Load() != 2 {
		t.Fatalf("-f merged did not refresh: llm=%d", calls.Load())
	}

	// A gap under --merged is a clean PeriodError (exit 2), never a widened window. An explicit
	// far-past day plus recent --last-days leaves days missing in between.
	gapDay := time.Now().AddDate(0, 0, -6).Format("2006-01-02")
	rc, _, errOut := runCLI(t, "summarize", "--config", env.cfgPath, "--day", gapDay, "--last-days", "2", "--merged")
	if rc != 2 || !strings.Contains(errOut, "contiguous span of days") {
		t.Fatalf("merged gap: rc=%d err=%q", rc, errOut)
	}
}

func TestSummarizeRefreshFailureSkips(t *testing.T) {
	env := newEnv(t, "http://127.0.0.1:9/v1") // no LLM should ever be reached anyway
	per := dayPeriod(t, 3)
	seedStore(t, env, func(st *store.Store) {
		if err := st.AddChannel(600, "newschan", "News Chan"); err != nil {
			t.Fatal(err)
		}
		if _, err := st.InsertPosts(600, []store.PostInsert{
			{MessageID: 1, Date: per.StartLocal.Add(time.Hour), Text: "x"},
		}); err != nil {
			t.Fatal(err)
		}
	})
	swapCatchUp(t, func(_ context.Context, _ *config.Settings, _ *store.Store, _ []string) (map[int64]bool, error) {
		return nil, errors.New("boom")
	})

	rc, out, errOut := runCLI(t, "summarize", "--config", env.cfgPath, "--day", per.Label, "-c", "newschan")
	if rc != 1 {
		t.Fatalf("refresh-failure: rc=%d", rc)
	}
	if !strings.Contains(errOut, "ERROR catching up 1 channel(s): boom — check credentials/proxy") ||
		!strings.Contains(errOut, "ERROR @newschan: needs a Telegram refresh before summarizing but the refresh failed") {
		t.Fatalf("refresh-failure narration wrong:\nstdout=%q\nstderr=%q", out, errOut)
	}
	if !strings.Contains(out, "Done: 0 digest(s) written, 1 error(s).") {
		t.Fatalf("done line wrong:\n%s", out)
	}
	if _, err := os.Stat(filepath.Join(env.outDir, "newschan_"+per.Label+".md")); !os.IsNotExist(err) {
		t.Fatal("digest must not be written when the refresh failed")
	}
}

func TestSummarizeUnknownChannelAndGarbageTopic(t *testing.T) {
	env := newEnv(t, "http://127.0.0.1:9/v1")
	var called int
	swapCatchUp(t, func(_ context.Context, _ *config.Settings, _ *store.Store, specs []string) (map[int64]bool, error) {
		called += len(specs)
		return map[int64]bool{}, nil
	})

	// Unknown channel: lenient skip → exit 1 with the fetch hint; no catch-up queued.
	rc, _, errOut := runCLI(t, "summarize", "--config", env.cfgPath, "--day", dayPeriod(t, 3).Label, "-c", "ghost")
	if rc != 1 || !strings.Contains(errOut, "ERROR @ghost: not in the database — skipping. Import it first with `tgdigest fetch -c ghost`") {
		t.Fatalf("unknown channel: rc=%d err=%q", rc, errOut)
	}
	if called != 0 {
		t.Fatalf("unknown channel must queue no catch-up: %d", called)
	}

	// Garbage topic slot: exit 2 — but only AFTER the Period opener prints (order quirk).
	rc, out, errOut := runCLI(t, "summarize", "--config", env.cfgPath, "--day", dayPeriod(t, 3).Label, "-c", "newschan/##")
	if rc != 2 || !strings.Contains(out, "Period:") || errOut == "" {
		t.Fatalf("garbage topic spec: rc=%d out=%q err=%q", rc, out, errOut)
	}
}

func TestSummarizeTopicScopeAndDeferredAlias(t *testing.T) {
	llmURL, calls := stubLLM(t)
	env := newEnv(t, llmURL)
	per := dayPeriod(t, 3)
	seedStore(t, env, func(st *store.Store) {
		if err := st.AddChannel(700, "forumchan", "Forum Group"); err != nil {
			t.Fatal(err)
		}
		now := time.Now().UTC()
		if err := st.ReplaceTopics(700, []store.TopicInsert{
			{TopicID: 10, Title: "Main", FetchedAt: now},
			{TopicID: 20, FetchedAt: now}, // titleless on purpose — label falls back to #20
		}); err != nil {
			t.Fatal(err)
		}
		start := per.StartLocal.Add(6 * time.Hour)
		if _, err := st.InsertPosts(700, []store.PostInsert{
			{MessageID: 1, Date: start, Text: "main post"},
			{MessageID: 2, Date: start.Add(time.Minute), Text: "dev post"},
			{MessageID: 3, Date: start.Add(2 * time.Minute), Text: "general post"}, // NULL thread
		}); err != nil {
			t.Fatal(err)
		}
		if _, err := st.RecordThreadInfo(700, []store.ThreadStamp{
			{MessageID: 1, ThreadID: i64Ptr(10)},
			{MessageID: 2, ThreadID: i64Ptr(20)},
		}); err != nil {
			t.Fatal(err)
		}
	})

	// The seam "discovers" a topic alias mid-refresh — exactly what live enumeration +
	// fill would do. The pre-gate could not resolve it (definite=false), so the scope
	// stays in the work set and resolves from post-refresh DB state.
	swapCatchUp(t, func(_ context.Context, _ *config.Settings, st *store.Store, specs []string) (map[int64]bool, error) {
		if len(specs) != 1 || specs[0] != "forumchan" {
			return nil, fmt.Errorf("unexpected specs %v", specs)
		}
		if err := st.SetTopicAlias(700, 20, "devzone"); err != nil {
			return nil, err
		}
		return map[int64]bool{700: true}, nil
	})

	rc, out, _ := runCLI(t, "summarize", "--config", env.cfgPath, "--day", per.Label, "-c", "forumchan/devzone")
	if rc != 0 {
		t.Fatalf("deferred alias: rc=%d out=%q", rc, out)
	}
	deferredPath := filepath.Join(env.outDir, "forumchan_tdevzone_"+per.Label+".md")
	content, err := os.ReadFile(deferredPath)
	if err != nil {
		t.Fatal(err)
	}
	s := string(content)
	if !strings.Contains(s, "dev post") || strings.Contains(s, "main post") || strings.Contains(s, "general post") {
		t.Fatalf("deferred-alias digest not scoped to topic 20:\n%s", s)
	}
	if calls.Load() != 1 {
		t.Fatalf("LLM calls: %d", calls.Load())
	}

	// Numeric scope needs no alias at all and isolates its own thread.
	rc, _, _ = runCLI(t, "summarize", "--config", env.cfgPath, "--day", per.Label, "-c", "forumchan/10")
	if rc != 0 {
		t.Fatalf("numeric scope: rc=%d", rc)
	}
	numContent, err := os.ReadFile(filepath.Join(env.outDir, "forumchan_t10_"+per.Label+".md"))
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(numContent), "main post") || strings.Contains(string(numContent), "dev post") {
		t.Fatalf("numeric scope contaminated:\n%s", numContent)
	}

	// An alias that never resolves stays a clean per-target skip (exit 1), with the hint.
	rc, _, errOut := runCLI(t, "summarize", "--config", env.cfgPath, "--day", per.Label, "-c", "forumchan/missing")
	if rc != 1 || !strings.Contains(errOut, "no topic with alias 'missing' in that channel — skipping") {
		t.Fatalf("unresolved alias: rc=%d err=%q", rc, errOut)
	}
}

// ---------------------------------------------------------------------------
// multi-day selection: one catch-up for the whole window (rule 8), split mode
// ---------------------------------------------------------------------------

func TestSummarizeMultiDaySingleCatchUp(t *testing.T) {
	llmURL, calls := stubLLM(t)
	env := newEnv(t, llmURL)
	d1 := dayPeriod(t, 4).Label
	d2 := time.Now().AddDate(0, 0, -3).Format("2006-01-02")
	var catchups int
	swapCatchUp(t, func(_ context.Context, _ *config.Settings, _ *store.Store, specs []string) (map[int64]bool, error) {
		catchups++
		return map[int64]bool{800: true}, nil
	})
	seedStore(t, env, func(st *store.Store) {
		if err := st.AddChannel(800, "twoday", "Two Day"); err != nil {
			t.Fatal(err)
		}
		for _, d := range []int{4, 3} {
			per := dayPeriod(t, d)
			if _, err := st.InsertPosts(800, []store.PostInsert{
				{MessageID: int64(10 - d), Date: per.StartLocal.Add(time.Hour), Text: "post"},
			}); err != nil {
				t.Fatal(err)
			}
		}
	})

	rc, out, _ := runCLI(t, "summarize", "--config", env.cfgPath, "--from", d1, "--to", d2, "-c", "twoday")
	if rc != 0 {
		t.Fatalf("multi-day: rc=%d out=%q", rc, out)
	}
	if !strings.Contains(out, "Periods: 2 selected day(s):") {
		t.Fatalf("multi-day opener missing:\n%s", out)
	}
	if catchups != 1 {
		t.Fatalf("expected exactly one catch-up for the whole selection, got %d", catchups)
	}
	if calls.Load() != 2 { // one digest per selected day
		t.Fatalf("LLM calls: %d", calls.Load())
	}
	for _, d := range []string{d1, d2} {
		p := filepath.Join(env.outDir, "twoday_"+d+".md")
		if _, err := os.Stat(p); err != nil {
			t.Fatalf("missing digest %s: %v", p, err)
		}
	}
	if !strings.Contains(out, "Done: 2 digest(s) written, 0 error(s).") {
		t.Fatalf("done line wrong:\n%s", out)
	}

	// Re-run is network-free backfill over existing files: nothing queued at all.
	catchups = 0
	rc, out, _ = runCLI(t, "summarize", "--config", env.cfgPath, "--from", d1, "--to", d2, "-c", "twoday")
	if rc != 0 || catchups != 0 || !strings.Contains(out, "Done: 0 digest(s) written, 2 skipped (digest exists), 0 error(s).") {
		t.Fatalf("backfill re-run: rc=%d catchups=%d out=%q", rc, catchups, out)
	}
}
