package aliases

import (
	"context"
	"errors"
	"io"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"tgdigest/internal/store"
)

func newStore(t *testing.T) *store.Store {
	t.Helper()
	st, err := store.Open(filepath.Join(t.TempDir(), "tgdigest.db"))
	if err != nil {
		t.Fatalf("open: %v", err)
	}
	t.Cleanup(func() { st.Close() })
	return st
}

func strPtr(s string) *string { return &s }

// seedChannel adds/updates a channel row (empty username/title store as NULL, like production).
func seedChannel(t *testing.T, st *store.Store, tgID int64, username, title string) {
	t.Helper()
	if err := st.AddChannel(tgID, username, title); err != nil {
		t.Fatalf("seed channel %d: %v", tgID, err)
	}
}

// seedTopics replaces one channel's cached topic list (the store's contract is whole-list replace).
func seedTopics(t *testing.T, st *store.Store, tgID int64, topics ...store.TopicInsert) {
	t.Helper()
	for i := range topics {
		topics[i].TopMessage = nil
	}
	if err := st.ReplaceTopics(tgID, topics); err != nil {
		t.Fatalf("seed topics %d: %v", tgID, err)
	}
}

// captureStderr redirects os.Stderr for the duration of fn and returns what was written.
func captureStderr(t *testing.T, fn func()) string {
	t.Helper()
	old := os.Stderr
	r, w, _ := os.Pipe()
	os.Stderr = w
	fn()
	w.Close()
	os.Stderr = old
	out, err := io.ReadAll(r)
	if err != nil {
		t.Fatalf("read stderr pipe: %v", err)
	}
	return string(out)
}

func aliasOf(t *testing.T, st *store.Store, tgID int64) string {
	t.Helper()
	v, err := st.ChannelAlias(tgID)
	if err != nil {
		t.Fatalf("channel alias %d: %v", tgID, err)
	}
	if v == nil {
		return ""
	}
	return *v
}

func topicAliasOf(t *testing.T, st *store.Store, tgID, topicID int64) string {
	t.Helper()
	v, err := st.TopicAlias(tgID, topicID)
	if err != nil {
		t.Fatalf("topic alias %d/%d: %v", tgID, topicID, err)
	}
	if v == nil {
		return ""
	}
	return *v
}

// staticChat answers every queued entity line ("<key>\t<title>") from the canned map; keys with an
// empty answer deliberately offer nothing for that entity (rejection path). Lines without a tab are
// prompt-context sections and pass through unanswered.
func staticChat(answers map[string]string) ChatFunc {
	return func(_ context.Context, _, content string) (string, error) {
		var lines []string
		for _, line := range strings.Split(content, "\n") {
			key, _, ok := strings.Cut(line, "\t")
			if !ok {
				continue
			}
			key = strings.TrimSpace(key)
			if ans, has := answers[key]; has && ans != "" {
				lines = append(lines, key+"="+ans)
			} else if has { // explicit empty answer => nothing offered for this entity
				lines = append(lines, key)
			}
		}
		return strings.Join(lines, "\n") + "\n", nil
	}
}

func forbiddenChat(t *testing.T) ChatFunc {
	t.Helper()
	return func(_ context.Context, _, _ string) (string, error) {
		t.Error("chat must not be called for this fill")
		return "", errors.New("unexpected chat call")
	}
}

// ---------------------------------------------------------------------------
// token validation
// ---------------------------------------------------------------------------

func TestValidAliasCharsetAndLength(t *testing.T) {
	good := []string{"ab", "a_b_c", "chan123", strings.Repeat("x", 40)}
	for _, s := range good {
		if !ValidAlias(s) {
			t.Errorf("%q should be valid", s)
		}
	}
	bad := []string{"", "a", "A", "chan!", "chan space", "café", strings.Repeat("y", 41)}
	for _, s := range bad {
		if ValidAlias(s) {
			t.Errorf("%q should be invalid", s)
		}
	}
}

func TestUsernameAliasIsLowercaseAndRefusesGarbage(t *testing.T) {
	if got, ok := UsernameAlias(strPtr("MyChannel")); !ok || got != "mychannel" {
		t.Errorf("UsernameAlias(MyChannel) = %q/%v", got, ok)
	}
	if _, ok := UsernameAlias(nil); ok {
		t.Error("nil username must not yield an alias")
	}
	if _, ok := UsernameAlias(strPtr("")); ok {
		t.Error("empty username must not yield an alias")
	}
	// A malformed handle (a future Telegram change away) stays unaliased — refused, never mangled.
	for _, weird := range []string{"a b", "x!", "ç"} {
		if got, ok := UsernameAlias(strPtr(weird)); ok {
			t.Errorf("unexpected alias %q for handle %q", got, weird)
		}
	}
}

// ---------------------------------------------------------------------------
// pass 1: username == alias + eviction priority (whole-DB, zero LLM calls)
// ---------------------------------------------------------------------------

func TestFillUsernameChannelsWithoutLLM(t *testing.T) {
	st := newStore(t)
	seedChannel(t, st, 100, "durov", "Durov")
	seedChannel(t, st, 200, "", "No Handle News") // pass-2 territory; chat nil => stays NULL

	report, err := FillMissing(context.Background(), st, []int64{100}, nil) // nil chat = deterministic-only
	if err != nil {
		t.Fatalf("fill: %v", err)
	}
	if got := aliasOf(t, st, 100); got != "durov" {
		t.Errorf("alias = %q, want durov", got)
	}
	if got := aliasOf(t, st, 200); got != "" {
		t.Errorf("unscoped username-less channel got alias %q (scope was tg100)", got)
	}
	if report.ChannelsFilled != 1 || report.TopicsFilled != 0 || report.Evicted != 0 || report.Invalid != 0 || report.LLMError != "" {
		t.Errorf("report = %+v", report)
	}
}

func TestEvictionClearsGeneratedSquatter(t *testing.T) {
	st := newStore(t)
	seedChannel(t, st, 100, "", "Old Title")   // username-less owner of a generated alias
	seedChannel(t, st, 200, "newowner", "New") // the handle's true owner arrives later

	// Simulate the earlier generation: tg100 squatting on the token.
	if err := st.SetChannelAlias(100, "newowner"); err != nil {
		t.Fatal(err)
	}

	var rep FillReport
	stderrOut := captureStderr(t, func() {
		r, err := FillMissing(context.Background(), st, []int64{200}, forbiddenChat(t))
		if err != nil {
			t.Fatalf("fill: %v", err)
		}
		rep = r
	})

	if rep.Evicted != 1 || rep.ChannelsFilled != 1 {
		t.Errorf("report = %+v, want evicted=1 filled=1 (squatter cleared for its username owner)", rep)
	}
	if got := aliasOf(t, st, 200); got != "newowner" {
		t.Errorf("username owner alias = %q, want newowner", got)
	}
	if got := aliasOf(t, st, 100); got != "" {
		t.Errorf("squatter kept alias %q after eviction — must be NULL for regeneration", got)
	}
	if stderrOut != "" { // clean eviction: no warning expected (the squatter has no username claim)
		t.Errorf("unexpected stderr noise: %q", stderrOut)
	}
}

func TestCollisionWarningForTwoHandles(t *testing.T) {
	st := newStore(t)
	// Two usernames differing only by case cannot both own one token; the defensive branch warns
	// instead of fighting (the uniqueness index would explode otherwise). Synthetic, but pinned.
	seedChannel(t, st, 100, "DupUser", "")
	seedChannel(t, st, 200, "dupuser", "")
	if err := st.SetChannelAlias(100, "dupuser"); err != nil {
		t.Fatal(err) // tg100 legitimately owns the lowercase token already
	}

	var rep FillReport
	stderrOut := captureStderr(t, func() {
		r, err := FillMissing(context.Background(), st, []int64{200}, forbiddenChat(t))
		if err != nil {
			t.Fatalf("fill: %v", err)
		}
		rep = r
	})

	if !strings.Contains(stderrOut, "expected unique usernames") {
		t.Errorf("collision warning missing: %q", stderrOut)
	}
	if got := aliasOf(t, st, 100); got != "dupuser" {
		t.Errorf("legitimate owner lost its alias: %q", got)
	}
	if got := aliasOf(t, st, 200); got != "" {
		t.Errorf("colliding channel was force-assigned %q — must stay NULL", got)
	}
	if rep.ChannelsFilled != 0 || rep.Evicted != 0 {
		t.Errorf("report = %+v, want no fills/evictions on collision", rep)
	}
}

// ---------------------------------------------------------------------------
// pass 2: generated names, reservation rejections, retry guidance
// ---------------------------------------------------------------------------

func TestGeneratedNamesOneBatchedCall(t *testing.T) {
	st := newStore(t)
	seedChannel(t, st, 100, "", "V2Ray News")
	seedChannel(t, st, 300, "", "Socks Factory Digest") // second pending entity: still ONE call

	calls := 0
	var sysPrompt, content string
	chat := func(_ context.Context, sys, c string) (string, error) {
		calls++
		sysPrompt, content = sys, c
		return "ch-100=v2ray_news\n" + "ch-300=socks_factory_digest\n", nil
	}

	report, err := FillMissing(context.Background(), st, []int64{100, 300}, chat)
	if err != nil {
		t.Fatalf("fill: %v", err)
	}
	if calls != 1 {
		t.Errorf("chat calls = %d, want exactly one batched call", calls)
	}
	if report.ChannelsFilled != 2 || report.LLMError != "" {
		t.Errorf("report = %+v", report)
	}
	if got := aliasOf(t, st, 100); got != "v2ray_news" {
		t.Errorf("tg100 alias = %q", got)
	}
	if got := aliasOf(t, st, 300); got != "socks_factory_digest" {
		t.Errorf("tg300 alias = %q", got)
	}

	// Prompt shape: the pinned system contract + "<key>\t<title>" entity lines.
	if sysPrompt != AliasSystemPrompt {
		t.Error("system prompt drifted from the pinned constant")
	}
	for _, want := range []string{"ch-100\tV2Ray News", "ch-300\tSocks Factory Digest"} {
		if !strings.Contains(content, want) {
			t.Errorf("prompt content missing %q:\n%s", want, content)
		}
	}
}

func TestRejectionNamesItsHolderAndStaysNULL(t *testing.T) {
	st := newStore(t)
	seedChannel(t, st, 100, "durov", "Durov")   // handle: reserved token (reserved even pre-pass-1)
	seedChannel(t, st, 200, "", "Shadow Durov") // offered exactly the colliding name

	chat := staticChat(map[string]string{"ch-200": "durov"})

	var rep FillReport
	stderrOut := captureStderr(t, func() {
		r, err := FillMissing(context.Background(), st, []int64{100, 200}, chat)
		if err != nil {
			t.Fatalf("fill: %v", err)
		}
		rep = r
	})

	if got := aliasOf(t, st, 200); got != "" {
		t.Errorf("rejected candidate landed as alias %q (must stay NULL)", got)
	}
	if rep.Invalid != 1 || rep.ChannelsFilled != 1 { // durov lands via pass 1; tg200 rejected
		t.Errorf("report = %+v", rep)
	}
	for _, want := range []string{"already taken", "username @durov"} {
		if !strings.Contains(stderrOut, want) {
			t.Errorf("stderr missing %q: %q", want, stderrOut)
		}
	}
	if !strings.Contains(stderrOut, "--fill") {
		t.Error("rejection warning must point at the retry command")
	}
}

func TestOwnTitleCandidateAccepted(t *testing.T) {
	st := newStore(t)
	seedChannel(t, st, 100, "", "V2rayNG") // titles reserve nothing: its own lowercase form is legal

	var report FillReport
	stderrOut := captureStderr(t, func() {
		r, err := FillMissing(context.Background(), st, []int64{100}, staticChat(map[string]string{"ch-100": "v2rayng"}))
		if err != nil {
			t.Fatalf("fill: %v", err)
		}
		report = r
	})

	if got := aliasOf(t, st, 100); got != "v2rayng" {
		t.Errorf("own-title candidate rejected: alias=%q report=%+v", got, report)
	}
	if report.Invalid != 0 || stderrOut != "" { // self-title collision must warn about nothing
		t.Errorf("self-title regression: report=%+v stderr=%q", report, stderrOut)
	}
}

// ---------------------------------------------------------------------------
// topic aliases: per-channel uniqueness, cross-channel reuse allowed
// ---------------------------------------------------------------------------

func TestTopicAliasRulesPerChannelAndAcross(t *testing.T) {
	st := newStore(t)
	seedChannel(t, st, 100, "", "Forum One")
	seedChannel(t, st, 200, "", "Forum Two")
	seedTopics(t, st, 100,
		store.TopicInsert{TopicID: 1, Title: "General Talk"},
		store.TopicInsert{TopicID: 2, Title: "Dev Chat"})
	seedTopics(t, st, 200, store.TopicInsert{TopicID: 3, Title: "General Talk"})

	// One batched call names both channels and all three topics. The model reuses "shared_name"
	// across two DIFFERENT channels (allowed) while tg100's own two topics stay distinct.
	var report FillReport
	stderrOut := captureStderr(t, func() {
		r, err := FillMissing(context.Background(), st, []int64{100, 200}, staticChat(map[string]string{
			"ch-100":   "forum_one",
			"ch-200":   "forum_two",
			"tp-100-1": "shared_name", // cross-channel reuse target
			"tp-100-2": "dev_chat",
			"tp-200-3": "shared_name", // same token, different channel namespace: must succeed
		}))
		if err != nil {
			t.Fatalf("fill: %v", err)
		}
		report = r
	})

	if got := topicAliasOf(t, st, 100, 1); got != "shared_name" {
		t.Errorf("tg100 topic 1 alias = %q", got)
	}
	if got := topicAliasOf(t, st, 100, 2); got != "dev_chat" {
		t.Errorf("tg100 topic 2 alias = %q", got)
	}
	if got := topicAliasOf(t, st, 200, 3); got != "shared_name" {
		t.Errorf("cross-channel reuse rejected: tg200 topic 3 alias = %q", got)
	}
	if report.TopicsFilled != 3 || report.Invalid != 0 || stderrOut != "" {
		t.Errorf("report=%+v stderr=%q, want a clean 3/0 fill", report, stderrOut)
	}

	// Steady state: everything aliased now => zero LLM calls even with a chat stub wired.
	calls := 0
	r2, err := FillMissing(context.Background(), st, []int64{100, 200}, func(_ context.Context, _, _ string) (string, error) {
		calls++
		return "", errors.New("should never be called")
	})
	if err != nil || calls != 0 || r2.TopicsFilled != 0 {
		t.Errorf("steady state: report=%+v err=%v calls=%d", r2, err, calls)
	}
}

func TestIntraChannelTopicDupeRejected(t *testing.T) {
	st := newStore(t)
	seedChannel(t, st, 100, "", "Forum One")
	seedTopics(t, st, 100,
		store.TopicInsert{TopicID: 1, Title: "A"},
		store.TopicInsert{TopicID: 2, Title: "B"})

	// The model answers with the same alias for both topics of one channel.
	chat := func(_ context.Context, _, _ string) (string, error) {
		return "ch-100=forum_one\n" + "tp-100-1=same_name\n" + "tp-100-2=same_name\n", nil
	}

	var rep FillReport
	stderrOut := captureStderr(t, func() {
		r, err := FillMissing(context.Background(), st, []int64{100}, chat)
		if err != nil {
			t.Fatalf("fill: %v", err)
		}
		rep = r
	})

	if got := topicAliasOf(t, st, 100, 1); got != "same_name" {
		t.Errorf("first topic lost its alias: %q", got)
	}
	if got := topicAliasOf(t, st, 100, 2); got != "" {
		t.Errorf("intra-channel dupe was accepted: %q", got)
	}
	if rep.TopicsFilled != 1 || rep.Invalid != 1 || rep.ChannelsFilled != 1 {
		t.Errorf("report = %+v, want topics 1/invalid 1/channels 1", rep)
	}
	for _, want := range []string{"topic #2", "already taken", "new this-run alias of topic #1"} {
		if !strings.Contains(stderrOut, want) {
			t.Errorf("stderr missing %q (holder must be named): %q", want, stderrOut)
		}
	}
}

// ---------------------------------------------------------------------------
// LLM failure contract + skipping rules
// ---------------------------------------------------------------------------

func TestLLMErrorLandsInReportNotPanic(t *testing.T) {
	st := newStore(t)
	seedChannel(t, st, 100, "", "Nameless")

	rep, err := FillMissing(context.Background(), st, []int64{100}, func(_ context.Context, _, _ string) (string, error) {
		return "", errors.New("llama.cpp: connection refused")
	})
	if err != nil {
		t.Fatalf("fill must never raise on LLM trouble: %v", err)
	}
	if rep.LLMError == "" || !strings.Contains(rep.LLMError, "connection refused") {
		t.Errorf("LLMError = %q, want the failure described", rep.LLMError)
	}
	if got := aliasOf(t, st, 100); got != "" {
		t.Errorf("alias assigned despite LLM failure: %q", got)
	}
	if rep.ChannelsFilled != 0 || rep.Invalid != 0 {
		t.Errorf("report = %+v, want zero accounting on hard failure", rep)
	}
}

func TestSteadyStateCostsNothing(t *testing.T) {
	st := newStore(t)
	seedChannel(t, st, 100, "durov", "Durov")
	if err := st.SetChannelAlias(100, "durov"); err != nil {
		t.Fatal(err)
	}

	report, err := FillMissing(context.Background(), st, []int64{100}, forbiddenChat(t))
	if err != nil || report.ChannelsFilled != 0 || report.Evicted != 0 {
		t.Fatalf("steady state: report=%+v err=%v", report, err)
	}
}

func TestUntitledEntitiesSkipped(t *testing.T) {
	st := newStore(t)
	seedChannel(t, st, 100, "", "") // no username, no title: nothing to name from
	seedChannel(t, st, 200, "Forum", "Forum Channel")
	seedTopics(t, st, 200, store.TopicInsert{TopicID: 5, Title: ""}) // untitled topic: unnameable too

	report, err := FillMissing(context.Background(), st, nil, forbiddenChat(t))
	if err != nil {
		t.Fatalf("fill: %v", err)
	}
	if report.TopicsFilled != 0 || report.Invalid != 0 || report.ChannelsFilled != 1 {
		t.Errorf("report = %+v, want only tg200's username alias; queued entities stay zero", report)
	}
	if got := aliasOf(t, st, 200); got != "forum" {
		t.Errorf("username channel alias = %q, want forum (pass 1)", got)
	}
	if got := topicAliasOf(t, st, 200, 5); got != "" {
		t.Errorf("untitled topic got alias %q — must stay NULL", got)
	}
}

// ---------------------------------------------------------------------------
// prompt content pins (taken-name context + entity line shapes)
// ---------------------------------------------------------------------------

func TestPromptCarriesTakenNamesAndTopicLists(t *testing.T) {
	st := newStore(t)
	seedChannel(t, st, 100, "durov", "Durov") // username -> reserved + listed (and aliased by pass 1)
	seedChannel(t, st, 200, "", "Existing News")
	if err := st.SetChannelAlias(200, "old_name"); err != nil {
		t.Fatal(err) // existing alias must reach the prompt as taken context
	}
	seedChannel(t, st, 300, "OtherForum", "Other Forum")
	// tg300 gets an in-use topic alias AND a pending one: its channel line appears because it has
	// a pending topic (the prompt lists per-channel aliases only for channels with pending topics).
	seedTopics(t, st, 300,
		store.TopicInsert{TopicID: 1, Title: "Talks"},
		store.TopicInsert{TopicID: 2, Title: "Dev Talks"})
	if err := st.SetTopicAlias(300, 1, "talks"); err != nil {
		t.Fatal(err)
	}
	seedChannel(t, st, 400, "", "Pending Forum")
	seedTopics(t, st, 400, store.TopicInsert{TopicID: 2, Title: "New Topic"})

	calls := 0
	var content string
	chat := func(_ context.Context, _, c string) (string, error) {
		calls++
		content = c
		return "", nil // nothing offered: every queued entity rejects cleanly; the prompt is what we pin
	}
	var report FillReport
	stderrOut := captureStderr(t, func() {
		r, err := FillMissing(context.Background(), st, []int64{300, 400}, chat)
		if err != nil {
			t.Fatalf("fill: %v", err)
		}
		report = r
	})

	for _, want := range []string{
		"Taken usernames (never use as an alias):\ndurov", // sorted list; pass-1 aliases land below too
		"old_name",             // existing channel alias listed globally
		"  Other Forum: talks", // per-channel in-use topic aliases (pending channel)
		"tp-300-2\tDev Talks (forum topic of Other Forum)",
		"ch-400\tPending Forum",
		"tp-400-2\tNew Topic (forum topic of Pending Forum)",
	} {
		if !strings.Contains(content, want) {
			t.Errorf("prompt missing %q:\n%s", want, content)
		}
	}
	if calls != 1 {
		t.Errorf("chat calls = %d, want one batched call", calls)
	}
	// Queue: ch-400 + tp-300-2 + tp-400-2 (tg300's already-aliased topic never queues); nothing is
	// offered back, so all three reject. Pass 1 lands durov + otherforum as channel aliases.
	if report.TopicsFilled != 0 || report.Invalid != 3 || report.ChannelsFilled != 2 {
		t.Errorf("report = %+v", report)
	}
	_ = stderrOut // rejection warnings expected here; their wording is pinned by the other tests
}
