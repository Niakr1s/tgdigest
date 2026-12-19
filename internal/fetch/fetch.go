// Package fetch orchestrates downloads: window imports (`fetch`), uncapped
// catch-ups (`update`) and the multi-target runners the CLI drives. It is the
// Go counterpart of tgdigest/fetch.py — same modes, same bookmarks, same
// narration lines, same best-effort contracts for forum stamping and sender
// attribution.
package fetch

import (
	"context"
	"fmt"
	"os"
	"sort"
	"time"

	"tgdigest/internal/aliases"
	"tgdigest/internal/config"
	"tgdigest/internal/store"
	"tgdigest/internal/tgclient"
)

// chatFn supplies the batched LLM generation call for the post-download alias fill (rule 15's
// best-effort hook). nil disables title-based naming — deterministic username aliases still land,
// since pass 1 is pure-DB. The CLI sets this once at startup with the digest layer's llama.cpp
// client; tests stub/reset it directly. This mirrors Python's lazy `digest._chat` import seam:
// heavy dependency stays out of the fetch path and testable without it.
var chatFn aliases.ChatFunc

// SetChat installs the LLM seam used by the alias fill hook (nil = deterministic-only fill).
func SetChat(fn aliases.ChatFunc) { chatFn = fn }

// fillAliases is the best-effort sibling of sender resolution: a scoped FillMissing after one
// channel's download. An unreachable LLM only warns — it never sinks a download, and untouched
// NULLs simply retry on the next run or `tgdigest aliases --fill`. Returns channels+topics filled;
// evictions and rejected candidates are repair accounting, not this channel's wins (Python's
// _fill_aliases counts exactly the same two fields).
func fillAliases(ctx context.Context, st *store.Store, tgID int64) int {
	report, err := aliases.FillMissing(ctx, st, []int64{tgID}, chatFn)
	if err != nil { // FillMissing is built not to raise on LLM trouble; only storage failures land here
		fmt.Fprintf(os.Stderr, "warning: alias fill failed (%v) — run `tgdigest aliases --fill` later\n", err)
		return 0
	}
	if report.LLMError != "" {
		fmt.Fprintf(os.Stderr, "warning: aliases could not be generated (%s) — posts are stored fine; "+
			"retry later with `tgdigest aliases --fill`\n", report.LLMError)
	}
	return report.ChannelsFilled + report.TopicsFilled
}

// Result is one channel's outcome of a download run (FetchResult in Python).
type Result struct {
	TgID          int64
	Username      string // "" when the channel has no username
	Title         string
	NewPosts      int
	ForumTopics   int // topics cached for this run (0 when the chat is not a forum)
	ThreadStamped int // posts mapped to a topic during this run
	SendersCached int // sender identities newly added to the users cache this run
	AliasesFilled int // spec aliases assigned during/after this run — wired with the alias layer
}

// worker is one per-channel download function; runTargets feeds it every target.
type worker func(ctx context.Context, api tgclient.RPC, st *store.Store, settings config.Settings, spec tgclient.ChannelSpec) (Result, error)

// FetchChannel window-imports one channel: the newest fetch_limit posts
// (0 = unlimited), regardless of what is already stored. Upserts dedupe, so
// re-runs are safe idempotent imports — the contract rule 8 keeps distinct
// from catch-up.
func FetchChannel(ctx context.Context, api tgclient.RPC, st *store.Store, settings config.Settings, spec tgclient.ChannelSpec) (Result, error) {
	ent, err := tgclient.ResolveChannel(ctx, api, spec)
	if err != nil {
		return Result{}, err
	}
	if err := st.AddChannel(ent.TgID, ent.Username, ent.Title); err != nil {
		return Result{}, err
	}
	opts := tgclient.DownloadOptions{Limit: int(settings.Digest.FetchLimit)} // 0 = unlimited window
	newPosts, topicsCached, stamped, sendersCached, err := downloadNewer(ctx, api, st, ent, opts)
	if err != nil {
		return Result{}, err
	}
	return Result{
		TgID: ent.TgID, Username: ent.Username, Title: ent.Title,
		NewPosts: newPosts, ForumTopics: topicsCached, ThreadStamped: stamped, SendersCached: sendersCached,
		AliasesFilled: fillAliases(ctx, st, ent.TgID), // best-effort hook; never fails the import
	}, nil
}

// UpdateChannel catches one stored channel up: every post newer than its bookmark, uncapped.
// An unknown or empty channel is a clean ConfigError pointing at `fetch` — never an implicit
// full-history pull (rule 8).
func UpdateChannel(ctx context.Context, api tgclient.RPC, st *store.Store, settings config.Settings, spec tgclient.ChannelSpec) (Result, error) {
	ent, err := tgclient.ResolveChannel(ctx, api, spec)
	if err != nil {
		return Result{}, err
	}
	tgID := ent.TgID

	existingMax, err := st.MaxMessageID(tgID)
	if err != nil {
		return Result{}, err
	}
	if existingMax <= 0 {
		label := fmt.Sprintf("id %d", tgID)
		if ent.Username != "" {
			label = "@" + ent.Username
		}
		return Result{}, &config.ConfigError{Msg: fmt.Sprintf(
			"channel %s has no stored posts — import a window first with "+
				"`tgdigest fetch -c <spec>` (update only catches up channels you already have)", label)}
	}

	newPosts, topicsCached, stamped, sendersCached, err := downloadNewer(ctx, api, st, ent, tgclient.DownloadOptions{MinID: existingMax})
	if err != nil {
		return Result{}, err
	}
	return Result{
		TgID: tgID, Username: ent.Username, Title: ent.Title,
		NewPosts: newPosts, ForumTopics: topicsCached, ThreadStamped: stamped, SendersCached: sendersCached,
		AliasesFilled: fillAliases(ctx, st, tgID), // best-effort hook; never fails the catch-up
	}, nil
}

// downloadNewer pulls messages, upserts them, stamps fetch time; forum posts get their topic
// stamped and every post its sender recorded. Returns the four counters of Result (minus identity).
func downloadNewer(ctx context.Context, api tgclient.RPC, st *store.Store, ent *tgclient.Entity, opts tgclient.DownloadOptions) (newPosts, topicsCached, stamped, sendersCached int, err error) {
	items, err := tgclient.DownloadMessages(ctx, api, ent.InputPeer(), opts)
	if err != nil {
		return 0, 0, 0, 0, err
	}
	sort.Slice(items, func(i, j int) bool { return items[i].MessageID < items[j].MessageID })

	inserts := make([]store.PostInsert, 0, len(items))
	for _, it := range items {
		// RawJSON stays empty → SQL NULL: the Python side archived msg.to_dict() dumps that nothing read.
		inserts = append(inserts, store.PostInsert{MessageID: it.MessageID, Date: it.Date, Text: it.Text})
	}
	if newPosts, err = st.InsertPosts(ent.TgID, inserts); err != nil {
		return 0, 0, 0, 0, err
	}

	if topicsCached, stamped, err = stampThreads(ctx, api, st, ent, items); err != nil {
		return newPosts, topicsCached, stamped, 0, err
	}

	// Stamp every downloaded message — including rows stored by earlier runs (heals NULL senders on
	// window re-fetch) and the host channel's own posts — then resolve names only for ids never seen
	// before. gotd peers carry internal ids, so Python's -100… sender normalization has nothing to do
	// here; identity resolution excludes the host chat instead: broadcast-channel posts (and
	// anonymous-admin forum posts) are authored by the channel itself, GetUsers cannot fetch channel
	// peers at all, and its identity already lives in the channels table for renderers to inject.
	if len(items) > 0 {
		if _, err := st.RecordSenders(ent.TgID, senderStampsAll(items)); err != nil {
			return newPosts, topicsCached, stamped, 0, err
		}
		uniq := make(map[int64]bool)
		for _, it := range items {
			if it.SenderID != nil && *it.SenderID != ent.TgID {
				uniq[*it.SenderID] = true
			}
		}
		if sendersCached, err = resolveSenders(ctx, api, st, sortedUnique(uniq)); err != nil {
			return newPosts, topicsCached, stamped, 0, err
		}
	}

	// Record fetch time even when nothing new arrived — summarize() uses this to decide whether a
	// channel's data can be trusted for a past period.
	if err := st.TouchFetched(ent.TgID); err != nil {
		return newPosts, topicsCached, stamped, sendersCached, err
	}
	return newPosts, topicsCached, stamped, sendersCached, nil
}

// senderStampsAll stamps sender_id for every message that has one — including the host channel's own
// posts (broadcast rows); only identity resolution skips them, below. history.go already maps absent
// or zero senders to nil, so every non-nil SenderID here is a real peer id.
func senderStampsAll(items []tgclient.Item) []store.SenderStamp {
	stamps := make([]store.SenderStamp, 0, len(items))
	for _, it := range items {
		if it.SenderID != nil {
			stamps = append(stamps, store.SenderStamp{MessageID: it.MessageID, SenderID: *it.SenderID})
		}
	}
	return stamps
}

func sortedUnique(set map[int64]bool) []int64 {
	out := make([]int64, 0, len(set))
	for id := range set {
		out = append(out, id)
	}
	sort.Slice(out, func(i, j int) bool { return out[i] < out[j] })
	return out
}

// resolveSenders caches display identities for ids missing from the users cache; returns the count
// newly added. Only misses are queried (GetUsers takes ≤200 peers per call), cached rows are never
// refreshed, and a failing chunk warns on stderr inside tgclient — attribution must never sink the
// download (rule 14).
func resolveSenders(ctx context.Context, api tgclient.RPC, st *store.Store, ids []int64) (int, error) {
	if len(ids) == 0 {
		return 0, nil
	}
	known, err := st.CachedSenderIDs(ids)
	if err != nil {
		return 0, err
	}
	missing := make([]int64, 0, len(ids))
	for _, id := range ids { // already sorted+unique; preserve order for deterministic RPC chunks
		if !known[id] {
			missing = append(missing, id)
		}
	}
	if len(missing) == 0 {
		return 0, nil
	}

	identities, err := tgclient.ResolveSenderIdentities(ctx, api, missing)
	if err != nil {
		return 0, err // context trouble only: chunk failures warn-and-continue inside
	}
	now := time.Now().UTC()
	rows := make([]store.UserInsert, 0, len(identities))
	for _, idn := range identities {
		rows = append(rows, store.UserInsert{
			TgID: idn.TgID, Username: idn.Username, FirstName: idn.FirstName,
			LastName: idn.LastName, Title: idn.Title, FetchedAt: now,
		})
	}
	return st.CacheSenders(rows)
}

// CacheForumTopics enumerates a forum group's topics live and refreshes their cached metadata
// (titles, top messages, closed flags) in one pass. Returns nil when the chat is not a forum —
// only server RPC errors mean that; transport/local problems propagate so callers decide whether
// they are fatal. Shared by fetch-time thread stamping and the `topics` command so both paths
// cache identically (mirrors Python's fetch.cache_forum_topics).
func CacheForumTopics(ctx context.Context, api tgclient.RPC, st *store.Store, ent *tgclient.Entity) ([]tgclient.Topic, error) {
	topics, err := tgclient.EnumerateForumTopics(ctx, api, ent.InputPeer())
	if err != nil || topics == nil {
		return nil, err
	}
	now := time.Now().UTC()
	rows := make([]store.TopicInsert, 0, len(topics))
	for _, t := range topics {
		rows = append(rows, store.TopicInsert{TopicID: t.ID, Title: t.Title, TopMessage: t.TopMessage, Closed: t.Closed, FetchedAt: now})
	}
	if err := st.ReplaceTopics(ent.TgID, rows); err != nil {
		return nil, err
	}
	return topics, nil
}

// stampThreads attributes forum-topic membership to the posts just downloaded. No-op for non-forums;
// resolution is local — a post's thread follows its reply chain up until an ancestor points at a topic
// id (every message in a topic chains there). Chain links come from this batch first, then from stored
// rows, so incremental catch-ups resolve across runs too. Unresolvable posts stay NULL — the "no
// topic" bucket that only whole-channel digests include (rule 13).
func stampThreads(ctx context.Context, api tgclient.RPC, st *store.Store, ent *tgclient.Entity, items []tgclient.Item) (topicsCached, stamped int, err error) {
	if len(items) == 0 {
		return 0, 0, nil // nothing downloaded: no stamping and no topic re-cache this run
	}

	if !ent.Forum {
		// Reply links are generic Telegram metadata: record them on every channel (view/summarizer
		// render `author → #target` for replies). Thread attribution stays forum-only — passing a nil
		// thread is COALESCE-additive, so non-forum posts never gain a topic membership and the stamp
		// count keeps its "posts mapped to a topic" meaning (always 0 here).
		stamps := make([]store.ThreadStamp, 0, len(items))
		for _, it := range items {
			stamps = append(stamps, store.ThreadStamp{MessageID: it.MessageID, ReplyToMsgID: it.ReplyTo})
		}
		if _, err := st.RecordThreadInfo(ent.TgID, stamps); err != nil {
			return 0, 0, err
		}
		return 0, 0, nil
	}

	topics, err := CacheForumTopics(ctx, api, st, ent)
	if err != nil {
		return 0, 0, err // network problem: fail loudly rather than silently skip stamping
	}
	if topics == nil {
		fmt.Fprintf(os.Stderr, "warning: id %d looks like a forum but its topics could not be listed — posts stored without thread stamps\n", ent.TgID)
		return 0, 0, nil
	}

	topicIDs := make(map[int64]bool, len(topics))
	for _, t := range topics {
		topicIDs[t.ID] = true
	}

	batchReplies := make(map[int64]int64, len(items))
	for _, it := range items {
		if it.ReplyTo != nil {
			batchReplies[it.MessageID] = *it.ReplyTo
		}
	}

	// Cross-run fallback: chain links this run did not download itself. Queried lazily (and memoized)
	// so arbitrarily deep chains resolve with as few round-trips to SQLite as possible.
	type linkEntry struct {
		link  store.PostLink
		found bool
	}
	var dbErr error
	links := make(map[int64]linkEntry)
	storedLink := func(mid int64) (store.PostLink, bool) {
		if e, ok := links[mid]; ok {
			return e.link, e.found
		}
		m, err := st.PostLinks(ent.TgID, []int64{mid})
		if err != nil {
			dbErr = err
			return store.PostLink{}, false
		}
		e := linkEntry{}
		if l, ok := m[mid]; ok {
			e.link, e.found = l, true
		}
		links[mid] = e
		return e.link, e.found
	}

	// Walk a reply chain up until an ancestor points at a topic id (or the trail dies). Message ids
	// start at 1, so 0 stands in for "no link". Depth guard against corrupt/cyclic data. Declared
	// before threadOf, which memoizes it.
	walkChain := func(start int64) *int64 {
		cur := start
		seen := make(map[int64]bool, 8)
		for cur != 0 && len(seen) < 100 {
			if topicIDs[cur] {
				v := cur
				return &v
			}
			if seen[cur] {
				break // cyclic data: stop rather than spin
			}
			seen[cur] = true
			if rep, ok := batchReplies[cur]; ok {
				cur = rep
				continue
			}
			link, found := storedLink(cur)
			if !found {
				break // ancestor not stored (or deleted) — leave this post without a topic stamp
			}
			if link.ThreadID != nil {
				return link.ThreadID // ancestor already attributed in an earlier run
			}
			if link.ReplyToMsgID == nil {
				cur = 0
			} else {
				cur = *link.ReplyToMsgID
			}
		}
		return nil
	}

	memo := make(map[int64]*int64)
	threadOf := func(replyTo int64) *int64 {
		if v, ok := memo[replyTo]; ok {
			return v
		}
		result := walkChain(replyTo)
		memo[replyTo] = result // nil results are cached too: a dead trail stays dead within the run
		return result
	}

	stamps := make([]store.ThreadStamp, 0, len(items))
	for _, it := range items {
		var thread *int64
		if it.ReplyTo != nil {
			thread = threadOf(*it.ReplyTo)
		}
		stamps = append(stamps, store.ThreadStamp{MessageID: it.MessageID, ReplyToMsgID: it.ReplyTo, ThreadID: thread})
	}
	if dbErr != nil {
		return 0, 0, dbErr
	}

	stampedCount, err := st.RecordThreadInfo(ent.TgID, stamps)
	return len(topics), stampedCount, err
}

// FetchAll window-imports every targeted channel (newest fetch_limit posts each). Per-channel errors
// are printed and skipped so one bad channel cannot abort the run; nil specs mean all stored channels.
func FetchAll(ctx context.Context, api tgclient.RPC, st *store.Store, settings config.Settings, specs []string) ([]Result, int, error) {
	return runTargets(ctx, api, st, settings, specs, FetchChannel, "Fetching")
}

// UpdateAll catches every stored channel up to now (uncapped). Unknown channels error per-target.
func UpdateAll(ctx context.Context, api tgclient.RPC, st *store.Store, settings config.Settings, specs []string) ([]Result, int, error) {
	return runTargets(ctx, api, st, settings, specs, UpdateChannel, "Updating")
}

// runTargets runs one per-channel download function over the targets, narrating each on stdout and
// counting failures without aborting — the exit-code taxonomy lives in the CLI layer.
func runTargets(ctx context.Context, api tgclient.RPC, st *store.Store, settings config.Settings, specs []string, w worker, verb string) ([]Result, int, error) {
	var targets []tgclient.ChannelSpec
	if len(specs) > 0 {
		for _, s := range specs {
			spec, err := tgclient.NormalizeChannelSpec(s)
			if err != nil {
				return nil, 0, err // bad spec is fatal config trouble (exit-2 surface), like Python's list comp
			}
			targets = append(targets, spec)
		}
	} else {
		rows, err := st.ListChannels()
		if err != nil {
			return nil, 0, err
		}
		for _, r := range rows {
			if r.Username != nil && *r.Username != "" {
				targets = append(targets, tgclient.ChannelSpec{Username: *r.Username})
			} else {
				targets = append(targets, tgclient.ChannelSpec{Numeric: true, ID: r.TgID})
			}
		}
	}

	results := make([]Result, 0, len(targets))
	failures := 0
	seen := make(map[tgclient.ChannelSpec]bool)
	for _, target := range targets {
		if seen[target] {
			continue // dedupe on the normalized spec: "durov", "@durov" and "-100<id>" forms collapse
		}
		seen[target] = true
		fmt.Printf("%s %s ...\n", verb, target.String())
		result, err := w(ctx, api, st, settings, target)
		if err != nil {
			failures++
			fmt.Fprintf(os.Stderr, "ERROR %s: %v\n", target.String(), err)
			continue
		}
		results = append(results, result)
		name := fmt.Sprintf("id %d", result.TgID)
		if result.Username != "" {
			name = "@" + result.Username
		}
		line := fmt.Sprintf("  %s: +%d new post(s)", name, result.NewPosts)
		if result.ForumTopics > 0 || result.ThreadStamped > 0 {
			line += fmt.Sprintf(" · forum: %d topic(s), %d post(s) stamped", result.ForumTopics, result.ThreadStamped)
		}
		if result.SendersCached > 0 {
			line += fmt.Sprintf(" · senders: %d resolved", result.SendersCached)
		}
		if result.AliasesFilled > 0 {
			line += fmt.Sprintf(" · aliases: %d", result.AliasesFilled)
		}
		fmt.Println(line)
	}
	return results, failures, nil
}
