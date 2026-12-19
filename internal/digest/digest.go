// Package digest generates Markdown digests from stored posts via a local
// llama.cpp server (OpenAI-compatible API). It is the Go counterpart of
// tgdigest/digest.py: one pass per scope per period, header + verbatim model
// body + always-appended posts tail. The render helpers here are shared with
// the CLI's view command so every surface attributes posts identically.
package digest

import (
	"context"
	"fmt"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"time"

	"tgdigest/internal/config"
	"tgdigest/internal/periods"
	"tgdigest/internal/store"
)

// SummarizeSystemPrompt is the generation contract handed to the model. The prompt IS behavior —
// digest shape depends on it, so keep it byte-for-byte aligned with the Python original. Go raw
// strings cannot contain backticks, hence the "`" joins around each inline-code span; the rendered
// constant carries the same characters as Python's triple-quoted original (no trailing newline).
const SummarizeSystemPrompt = `You are a news-digest assistant. You receive posts from one Telegram channel (usually in
chronological order), each formatted as:

[#<message_id> | <author>[ → #<replied message id>] | <YYYY-MM-DD HH:MM local>]
   (the author field may be absent; the ` + "`" + `→ #id` + "`" + ` part appears when the post replies to another)
<post text>

The author appears as ` + "`" + `<name>(<telegram id>)` + "`" + ` — a username, display name, or channel
title. In broadcast channels every post is written by the channel itself; do not treat
that repetition as multiple speakers. Rows without an author are legacy entries with no
attribution recorded. ` + "`" + `→ #<id>` + "`" + ` means this message is a direct reply to that message id:
use it to recognize continuations of one discussion (a question and its answers) even when
they sit apart in the stream; the replied-to post itself may not be included.

Write a concise Markdown digest for a reader who has not seen the channel and
wants to know what happened. Rules:
- Group related posts under short thematic headings (## heading) or as bullets;
  if the posts are unrelated one-liners, keep them as bullets grouped loosely by topic.
- When posts arrive in ` + "`" + `--- Topic: ... ---` + "`" + ` sections, the channel is a forum group with
  threaded discussions ("topics"/subchats): organize the digest around those threads —
  one heading per topic when there are several — and never blend unrelated topics into
  a single narrative. The "No topic" section holds posts that belong to no thread; cover
  them alongside whichever section fits best, or as their own short group. Sections are
  ordered chronologically by first post, and posts within each are chronological.
- Lead with the most important items; be factual — do not invent anything that is
  not in the posts.
- Reference message ids sparingly in parentheses like (#123) so readers can locate
  a post later; cite plain ids only — never write URLs yourself. Every cited id has
  its own ` + "`" + `### <id>` + "`" + ` heading in the posts section appended after your digest.
- Never include a list of the posts: every post of the period is appended
  programmatically after your digest anyway. Your output is thematic
  headings and bullets only.
- Ignore pure advertising/noise beyond at most one summary line.
- Output only Markdown body text: no top-level title, no preamble.`

// ScopeOpts carries the optional scoping knobs of one digest run (Python's keyword args).
type ScopeOpts struct {
	ThreadID   *int64  // forum topic to scope to (nil = whole channel)
	TopicTitle *string // cached topic title for scoped headers/labels ("#<tid>" fallback)
	Merged     bool    // rolling `<scope>_merged.md` artifact instead of a period label (rule 6)
}

// OutputPath resolves one scope's digest file path — the alias contract (rules 9/15). Shared by
// the writer below and the CLI's skip-if-exists gate so both always agree on names: channel part
// is the stored alias when present (bare username / tg<id> fallback), topic infix prefers the topic
// alias (`_t<topicid>` otherwise). All parts resolve from DB state at call time. merged=true swaps
// the period label for the fixed rolling suffix `_merged.md` — one artifact per scope with no date
// in its name; which window it covers is stated in its header (rule 6).
func OutputPath(settings config.Settings, st *store.Store, tgID int64, username *string, threadID *int64, period periods.Period, merged bool) (string, error) {
	base := ""
	if alias, err := st.ChannelAlias(tgID); err != nil {
		return "", err
	} else if alias != nil && *alias != "" {
		base = *alias
	} else if username != nil && *username != "" {
		base = *username
	} else {
		base = fmt.Sprintf("tg%d", tgID)
	}

	topicInfix := ""
	if threadID != nil {
		tAlias, err := st.TopicAlias(tgID, *threadID)
		if err != nil {
			return "", err
		}
		if tAlias != nil && *tAlias != "" {
			topicInfix = "_t" + *tAlias
		} else {
			topicInfix = fmt.Sprintf("_t%d", *threadID)
		}
	}

	suffix := period.Label
	if merged {
		suffix = "merged"
	}
	return filepath.Join(settings.Paths.OutDir, base+topicInfix+"_"+suffix+".md"), nil
}

// SummarizeChannel writes a Markdown digest of one channel's posts within period and returns the
// written path ("" when the period is empty or textless — message printed, no file, exit-0 surface).
//
// threadID scoping keeps NULL-thread "general" posts out and gives the file its `_t<topic>` infix;
// whole-channel runs on forum-shaped data send a topic-grouped prompt (NULL bucket first, topics by
// earliest post) and say how many threads the digest covers. The file always ends with a
// `## Posts (<N>)` section: every text post of the period in view -M shape — determinism has no
// citation-dependent caveat at all (rule 9). The summary body passes through verbatim; nothing is
// linkified programmatically.
func SummarizeChannel(ctx context.Context, settings config.Settings, st *store.Store, tgID int64, username, title *string, period periods.Period, opts ScopeOpts) (string, error) {
	label := fmt.Sprintf("tg%d", tgID)
	if username != nil && *username != "" {
		label = "@" + *username
	}
	displayTitle := label
	if title != nil && *title != "" { // Python's `title or label`: empty falls back, verbatim otherwise
		displayTitle = *title
	}

	var topicDisp string
	hasTopic := opts.ThreadID != nil
	if hasTopic {
		topicDisp = fmt.Sprintf("#%d", *opts.ThreadID)
		if opts.TopicTitle != nil && *opts.TopicTitle != "" {
			topicDisp = *opts.TopicTitle
		}
	}
	scopeLabel := displayTitle
	if hasTopic {
		scopeLabel = displayTitle + " / " + topicDisp
	}

	rows, err := st.PostsInRange(tgID, period.StartUTC(), period.EndUTC(), opts.ThreadID)
	if err != nil {
		return "", err
	}
	if len(rows) == 0 {
		fmt.Printf("[%s] no posts in period (%s)\n", scopeLabel, period.Description)
		return "", nil
	}

	rowsWithText := make([]store.PostRow, 0, len(rows))
	for _, r := range rows {
		if strings.TrimSpace(r.Text) != "" {
			rowsWithText = append(rowsWithText, r)
		}
	}
	skippedEmpty := len(rows) - len(rowsWithText)
	if len(rowsWithText) == 0 {
		fmt.Printf("[%s] %d post(s) in period, none with text — nothing to summarize\n", scopeLabel, len(rows))
		return "", nil
	}

	// Resolve author identities once per run (pure-DB cache lookups; no network here). Unresolved
	// senders simply render unknown(<id>) in prompt lines and tail entries. Posts authored by the
	// host chat itself (broadcast channels, anonymous admins) get its stored identity instead — fetch
	// never sends that id to GetUsers, so it is absent from the users cache by design. Collected over
	// ALL rows of the period (Python parity): the lookup is a cheap pure-DB read and the injection
	// condition below keys on the channel's own presence among them.
	idSet := make(map[int64]bool)
	for _, r := range rows {
		if r.SenderID != nil {
			idSet[*r.SenderID] = true
		}
	}
	senders := make(map[int64]store.UserRow)
	if len(idSet) > 0 {
		cached, err := st.SenderRows(sortedKeys(idSet))
		if err != nil {
			return "", err
		}
		senders = cached
		if idSet[tgID] { // channel-as-sender: identity already lives in channels, no RPC possible or needed
			row := store.UserRow{Title: title}
			if username != nil && *username != "" {
				u := *username
				row.Username = &u
			}
			senders[tgID] = row
		}
	}

	// Forum-shaped whole-channel runs group the prompt by topic stamp — the same structure view
	// prints (NULL bucket first, then topics ordered by earliest post). Titles come from the cached
	// topics table; uncached/deleted topics fall back to `#<tid>`. Topic-scoped runs stay flat, and
	// plain channels get sections=nil → bit-for-bit unchanged output. Everything here is pure-DB.
	var sections []ForumSection
	nTopics := 0
	if opts.ThreadID == nil {
		topicRows, err := st.ListTopics(tgID)
		if err != nil {
			return "", err
		}
		titles := make(map[int64]string, len(topicRows))
		for _, t := range topicRows {
			if t.Title != nil {
				titles[t.TopicID] = *t.Title
			}
		}
		sections = ForumSections(rowsWithText, titles)
		seenTopic := make(map[int64]bool)
		for _, r := range rowsWithText {
			if r.ThreadID != nil && !seenTopic[*r.ThreadID] {
				seenTopic[*r.ThreadID] = true
				nTopics++
			}
		}
	}

	// Progress line before the (slow) model call — without it a run looks silent exactly while the
	// LLM is working. stdout info; errors keep going to stderr (rule 10).
	fmt.Printf("[%s] %d text post(s) — generating digest ...\n", scopeLabel, len(rowsWithText))

	body, err := Chat(ctx, settings, SummarizeSystemPrompt,
		PostsUserContent(scopeLabel, rowsWithText, settings.Digest.PerPostCharLimit, senders, sections))
	if err != nil {
		return "", err
	}
	// Summary body passes through as the model wrote it — no post-processing. Citations are bare
	// `#<id>` refs by convention; every in-period text post has its own `### <id>` heading in the
	// appended posts section below for readers to jump to, but nothing is linkified programmatically.

	// Generation stamp renders system-local like every other timestamp surface — the header even
	// declares "times shown in {tz}", so a UTC stamp here would contradict its own document.
	runNow := time.Now()

	var channelLine string
	if username != nil && *username != "" {
		channelLine = fmt.Sprintf("- Channel: [@%s](https://t.me/%s) (Telegram id %d)", *username, *username, tgID)
	} else {
		channelLine = fmt.Sprintf("- Channel: private chat, Telegram id %d", tgID)
	}
	topicLine := ""
	if hasTopic {
		topicLine = "- Topic: " + topicDisp + "\n"
	}
	topicsLine := "" // whole-channel forum runs say how many threads the digest covers (NULL bucket isn't a topic)
	if nTopics > 0 {
		topicsLine = fmt.Sprintf("- Topics in period: %d\n", nTopics)
	}
	skippedPart := ""
	if skippedEmpty > 0 {
		skippedPart = fmt.Sprintf(", skipped %d without text", skippedEmpty)
	}

	header := fmt.Sprintf("# %s — digest\n\n%s\n%s%s- Posts in period: %d (message ids %d–%d)%s\n"+
		"- Period: %s · times shown in %s\n"+
		"- Generated: %s · model `%s`\n\n---\n\n",
		displayTitle, channelLine, topicLine, topicsLine,
		len(rows), rows[0].MessageID, rows[len(rows)-1].MessageID, skippedPart,
		period.Description, period.TZLabel,
		runNow.Format("2006-01-02 15:04"), settings.LLM.Model)

	// The digest always ends with the full posts section for this period — the same markdown
	// rendering view -M prints (topic-grouped on forum-shaped whole-channel runs), so citations
	// resolve against it and re-runs are deterministic.
	postsSection := fmt.Sprintf("## Posts (%d)\n\n", len(rowsWithText)) + PostsMarkdown(rowsWithText, senders, sections)
	text := header + strings.TrimRight(body, " \t\r\n") + "\n\n---\n\n" + postsSection + "\n"

	outDir := settings.Paths.OutDir
	if err := os.MkdirAll(outDir, 0o755); err != nil {
		return "", fmt.Errorf("cannot create output directory %s: %w", outDir, err)
	}
	path, err := OutputPath(settings, st, tgID, username, opts.ThreadID, period, opts.Merged)
	if err != nil {
		return "", err
	}
	if err := os.WriteFile(path, []byte(text), 0o644); err != nil {
		return "", fmt.Errorf("cannot write digest %s: %w", path, err)
	}

	fmt.Printf("[%s] digest written to %s\n", scopeLabel, path)
	return path, nil
}

// sortedKeys returns the map's ids in ascending order — deterministic input for the cache lookup.
func sortedKeys(m map[int64]bool) []int64 {
	out := make([]int64, 0, len(m))
	for k := range m {
		out = append(out, k)
	}
	sort.Slice(out, func(i, j int) bool { return out[i] < out[j] })
	return out
}
