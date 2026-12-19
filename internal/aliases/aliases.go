// Package aliases assigns channel & topic spec aliases: short, lowercase,
// human-friendly names for `-c` specs. The rules live in AGENTS.md rule 15:
// username == alias is authoritative and deterministic (generated aliases yield
// to it); everything else gets a concise English name from its title via ONE
// batched LLM call whose candidates are validated in code — never trusted raw.
//
// The chat seam is injected (ChatFunc): the CLI wires it with the digest
// layer's llama.cpp client, tests stub it directly, and nil means
// deterministic-only fill with zero LLM calls. There are no new config keys,
// and the proxy rule is untouched — this is llama.cpp traffic, direct like
// every other LLM call (rule 2).
package aliases

import (
	"context"
	"fmt"
	"os"
	"slices"
	"sort"
	"strings"

	"tgdigest/internal/store"
)

// ChatFunc is one batched generation call: system prompt + user content in,
// raw model text out. Errors are the caller's to classify — FillMissing never
// lets one escape as a panic or a fatal (it lands in FillReport.LLMError).
type ChatFunc func(ctx context.Context, systemPrompt, userContent string) (string, error)

// FillReport is the outcome of one FillMissing run.
type FillReport struct {
	ChannelsFilled int    // channel aliases assigned this run (username-derived or generated)
	TopicsFilled   int    // topic aliases assigned this run
	Evicted        int    // generated aliases cleared to make room for a username owner
	Invalid        int    // entities whose LLM candidate failed validation/collision checks
	LLMError       string // set when generation was attempted but the call failed ("" = clean)
}

// ValidAlias reports whether candidate is a usable alias token: lowercase
// letters/digits/underscores, 2–40 chars. Underscores are kept (Telegram
// usernames may contain them); everything else is refused — no transliteration
// mangles, no punctuation surprises in filenames or specs.
func ValidAlias(candidate string) bool {
	if len(candidate) < 2 || len(candidate) > 40 {
		return false
	}
	for i := 0; i < len(candidate); i++ {
		c := candidate[i]
		if !(c >= 'a' && c <= 'z' || c >= '0' && c <= '9' || c == '_') {
			return false
		}
	}
	return true
}

// UsernameAlias is the deterministic alias a channel with this username should
// carry — the lowercase username. Usernames are Telegram-constrained to
// letters/digits/underscores (case-insensitive), so the sanitized form differs
// from the stored handle only by case. Anything unexpected is refused rather
// than mangled: the entity simply stays without an alias. Returns ("", false)
// for nil/empty/invalid input.
func UsernameAlias(username *string) (string, bool) {
	if username == nil || *username == "" {
		return "", false
	}
	candidate := strings.ToLower(strings.TrimSpace(*username))
	if !ValidAlias(candidate) {
		return "", false
	}
	return candidate, true
}

// AliasSystemPrompt is the generation contract handed to the model. Byte-for-byte
// parity with the Python original: the prompt IS behavior — proposals depend on it.
const AliasSystemPrompt = `You name Telegram channels and forum topics for a digest tool's command-line specs.
The input begins with sections listing names that are already taken, then one line per entity to
name as "<key>\t<title>"; titles may be in any language (often Russian). For every entity line,
propose one short English alias following these rules strictly:
- lowercase letters, digits and underscores only ([a-z0-9_]); 2 to 40 characters;
- concise: prefer 1–3 words joined by underscores, e.g. subscriptions, dev_news, socks_factory;
- translate the title's meaning into English — do not transliterate it;
- never use spaces, #, @ or any character outside [a-z0-9_];
- NEVER propose a name listed as taken in the input — those are spoken for and get rejected;
- channel aliases must be globally unique: avoid every taken username and channel alias, and do
  not give two channels the same name within your answer;
- topic aliases are exclusive WITHIN their own channel only — topics of different channels MAY
  share a name. For each topic line, avoid its own channel's listed in-use aliases plus any taken
  username or channel alias, and do not repeat a name you give to another topic of the same
  channel within your answer. Reusing one name across different channels is allowed.
Answer format: exactly one line per entity key, as "<key>=<alias>". No explanations, no extra lines.`

func warn(message string) { fmt.Fprintf(os.Stderr, "warning: %s\n", message) }

// FillMissing assigns missing aliases and returns a report; it never raises on
// LLM trouble (failures land in LLMError) — only genuine storage failures come
// back as error. Two passes:
//
//  1. Deterministic (pure-DB, whole database even when scoped): every username'd
//     channel is forced to alias == its lowercase username, evicting any generated
//     squatter first — the username == alias priority. In steady state it touches
//     nothing.
//  2. LLM-generated (scoped to tgIDs when given, nil chat skips it entirely):
//     queued entities without aliases — username-less channels with a title, and
//     topics with a title — go into ONE batched call whose prompt lists every taken
//     username/alias plus each pending channel's in-use topic aliases. Candidates
//     are checked against the reserved tokens (all stored usernames + existing
//     channel aliases, plus names accepted earlier in this same run) and per-channel
//     topic uniqueness; titles reserve nothing — an entity may take its own title's
//     obvious lowercase form. Rejections leave entities NULL with a stderr warning
//     naming what holds the token, retryable by re-running the fill. Entities
//     without a title are skipped — there is nothing to name them after.
func FillMissing(ctx context.Context, st *store.Store, tgIDs []int64, chat ChatFunc) (FillReport, error) {
	var report FillReport

	rows, err := st.ListChannels()
	if err != nil {
		return report, fmt.Errorf("list channels: %w", err)
	}
	scoped := make(map[int64]bool, len(tgIDs))
	for _, t := range tgIDs {
		scoped[t] = true
	}

	// -- pass 1: username == alias (authoritative; whole-DB invariant repair) ----
	type holder struct {
		tgID     int64
		username string // "" when the channel has no username
	}
	byAlias := make(map[string]holder)
	sortedRows := slices.Clone(rows)
	sort.Slice(sortedRows, func(i, j int) bool { return sortedRows[i].TgID < sortedRows[j].TgID })
	for _, r := range sortedRows {
		if r.Alias != nil && *r.Alias != "" {
			byAlias[*r.Alias] = holder{tgID: r.TgID, username: deref(r.Username)}
		}
	}

	for _, row := range sortedRows {
		want, ok := UsernameAlias(row.Username)
		if !ok || (row.Alias != nil && *row.Alias == want) {
			continue // no username (pass 2 territory) or already correct
		}
		h, exists := byAlias[want]
		if exists && h.tgID != row.TgID {
			if h.username != "" {
				// Two username'd channels claiming one string cannot happen on Telegram's side;
				// warn instead of fighting it — the uniqueness index would explode otherwise.
				warn(fmt.Sprintf("alias %q is held by @%s and @%s wants it too — skipping (expected unique usernames)",
					want, h.username, deref(row.Username)))
				continue
			}
			if err := st.SetChannelAlias(h.tgID, ""); err != nil { // evict the generated squatter
				return report, fmt.Errorf("evict alias %q from tg%d: %w", want, h.tgID, err)
			}
			delete(byAlias, want)
			report.Evicted++
		}
		if err := st.SetChannelAlias(row.TgID, want); err != nil {
			// Unique-index violation here means a logic bug upstream; never crash a fill run.
			warn(fmt.Sprintf("could not assign alias %q to tg%d (%v)", want, row.TgID, err))
			continue
		}
		byAlias[want] = holder{tgID: row.TgID, username: deref(row.Username)}
		report.ChannelsFilled++
	}

	// -- reservations + pending queues -------------------------------------------
	// Re-read after pass 1 (it may have rewritten aliases this run) so reservation/queueing see
	// current state. One pass over all stored channels: usernames and existing channel aliases
	// become globally reserved tokens, each mapped to a human-readable source for diagnostics.
	// Titles deliberately reserve NOTHING — naming an entity after its own title is the whole
	// point of generation (the old self-title reservation made trivially-titled entities such as
	// "v2rayNG" permanently unnameable). Topic aliases reserve only within their own channel;
	// the generation queue and per-channel bookkeeping are scoped to tgIDs when given.
	rows, err = st.ListChannels()
	if err != nil {
		return report, fmt.Errorf("list channels: %w", err)
	}

	reserved := make(map[string]string) // token -> what holds it (diagnostic source)
	takenUsernames := make([]string, 0) // prompt context — handles never reusable as aliases
	takenAliases := make([]string, 0)   // prompt context — existing channel aliases (global namespace)

	type chanPending struct {
		tgID  int64
		key   string
		title string
	}
	type topicPending struct {
		tgID    int64
		topicID int64
		key     string
		title   string
	}
	chanList := make([]chanPending, 0)
	topicList := make([]topicPending, 0)
	tpTaken := make(map[int64]map[string]string) // per-channel stored topic aliases -> source
	chanDisp := make(map[int64]string)           // context label for the prompt's topic lines

	for _, r := range rows {
		tg := r.TgID
		title := strings.TrimSpace(deref(r.Title))
		username := deref(r.Username)
		switch {
		case title != "":
			chanDisp[tg] = title
		case username != "":
			chanDisp[tg] = "@" + username
		default:
			chanDisp[tg] = fmt.Sprintf("id %d", tg)
		}

		if username != "" {
			// usernames are spoken for even before pass 1 lands them as aliases — an alias equal
			// to a handle would be shadowed by it in spec resolution (numeric > username > alias)
			lower := strings.ToLower(username)
			if _, ok := reserved[lower]; !ok {
				reserved[lower] = "username @" + username
			}
			takenUsernames = append(takenUsernames, lower)
		}
		if r.Alias != nil && *r.Alias != "" {
			// kept aliases are spoken for too — generation never squats on them
			if _, ok := reserved[*r.Alias]; !ok {
				reserved[*r.Alias] = "existing alias of " + chanDisp[tg]
			}
			takenAliases = append(takenAliases, *r.Alias)
		}

		trows, err := st.ListTopics(tg)
		if err != nil {
			return report, fmt.Errorf("list topics %d: %w", tg, err)
		}
		for _, t := range trows {
			if t.Alias != nil && *t.Alias != "" {
				if tpTaken[tg] == nil {
					tpTaken[tg] = make(map[string]string)
				}
				tpTaken[tg][*t.Alias] = fmt.Sprintf("existing alias of topic #%d", t.TopicID)
			}
		}

		if len(tgIDs) > 0 && !scoped[tg] {
			continue
		}
		if username == "" && (r.Alias == nil || *r.Alias == "") && title != "" {
			// nothing to name without a title — skipped, re-queued once one exists
			chanList = append(chanList, chanPending{tgID: tg, key: fmt.Sprintf("ch-%d", tg), title: title})
		}
		for _, t := range trows {
			if t.Alias == nil || *t.Alias == "" {
				ttitle := strings.TrimSpace(deref(t.Title))
				if ttitle != "" { // untitled topics cannot be named — skipped until a title is cached
					topicList = append(topicList, topicPending{tgID: tg, topicID: t.TopicID,
						key: fmt.Sprintf("tp-%d-%d", tg, t.TopicID), title: ttitle})
				}
			}
		}
	}

	if chat == nil || (len(chanList) == 0 && len(topicList) == 0) {
		return report, nil // deterministic-only fill requested, or everything already has an alias — zero LLM calls
	}

	// Context first: everything already spoken for, so proposals avoid the collisions that
	// code-side validation would otherwise reject. The per-channel topic lists cover exactly the
	// channels with pending topics; "(none)" keeps the shape predictable. Topic aliases are only
	// exclusive WITHIN a channel — the system prompt says cross-channel reuse is allowed.
	takenUsernames = dedupSorted(takenUsernames)
	takenAliases = dedupSorted(takenAliases)

	contextLines := []string{
		"Taken usernames (never use as an alias):",
		joinOrNone(takenUsernames),
		"Taken channel aliases (globally unique — never reuse):",
		joinOrNone(takenAliases),
		"Topic aliases in use per channel (unique within that channel only, may repeat across channels):",
	}
	topicChanIDs := make([]int64, 0, len(topicList))
	seenChan := make(map[int64]bool)
	for _, p := range topicList {
		if !seenChan[p.tgID] {
			seenChan[p.tgID] = true
			topicChanIDs = append(topicChanIDs, p.tgID)
		}
	}
	sort.Slice(topicChanIDs, func(i, j int) bool { return topicChanIDs[i] < topicChanIDs[j] })
	for _, tg := range topicChanIDs {
		used := make([]string, 0, len(tpTaken[tg]))
		for alias := range tpTaken[tg] {
			used = append(used, alias)
		}
		contextLines = append(contextLines, "  "+chanDisp[tg]+": "+joinOrNone(dedupSorted(used)))
	}

	entityLines := make([]string, 0, len(chanList)+len(topicList))
	for _, p := range chanList {
		entityLines = append(entityLines, p.key+"\t"+p.title)
	}
	for _, p := range topicList {
		entityLines = append(entityLines, fmt.Sprintf("%s\t%s (forum topic of %s)", p.key, p.title, chanDisp[p.tgID]))
	}

	raw, cerr := chat(ctx, AliasSystemPrompt, strings.Join(contextLines, "\n")+"\n\n"+strings.Join(entityLines, "\n"))
	if cerr != nil {
		report.LLMError = cerr.Error() // best-effort contract: never raise out of a fill run
		return report, nil
	}

	offered := make(map[string]string)
	for _, line := range strings.Split(raw, "\n") {
		key, value, ok := strings.Cut(line, "=") // Python's partition("="): no separator => skipped
		if ok {
			offered[strings.TrimSpace(key)] = strings.ToLower(strings.TrimSpace(value))
		}
	}

	reject := func(label, reason string) {
		report.Invalid++
		warn(fmt.Sprintf("no alias for %s (%s) — retry with `tgdigest aliases --fill`", label, reason))
	}

	// Channels first: they draw from the global reservations and add their accepted names to them
	// before topics are checked, so a generated topic can never squat on a fresh channel name.
	for _, p := range chanList {
		cand := offered[p.key]
		label := "channel " + chanDisp[p.tgID]
		switch {
		case cand == "":
			reject(label, "the model returned nothing for it")
		case !ValidAlias(cand):
			reject(label, fmt.Sprintf("%q is not [a-z0-9_] of 2–40 chars", cand))
		default:
			if src, ok := reserved[cand]; ok {
				reject(label, fmt.Sprintf("%q is already taken — %s", cand, src))
				continue
			}
			if err := st.SetChannelAlias(p.tgID, cand); err != nil {
				reject(label, fmt.Sprintf("assignment failed (%v)", err)) // reservation check makes this impossible single-process; guard anyway
				continue
			}
			reserved[cand] = "new this-run alias of " + chanDisp[p.tgID]
			report.ChannelsFilled++
		}
	}

	for _, p := range topicList {
		cand := offered[p.key]
		// Per-channel uniqueness + every global rule: reserved holds the stored usernames/aliases plus
		// channel aliases accepted earlier *in this same run* — a topic may never squat on those; its
		// own channel's stored/same-run topic aliases are checked too (same namespace).
		label := fmt.Sprintf("topic #%d of %s", p.topicID, chanDisp[p.tgID])
		switch {
		case cand == "":
			reject(label, "the model returned nothing for it")
		case !ValidAlias(cand):
			reject(label, fmt.Sprintf("%q is not [a-z0-9_] of 2–40 chars", cand))
		default:
			src, ok := tpTaken[p.tgID][cand]
			if !ok {
				src, ok = reserved[cand]
			}
			if ok {
				reject(label, fmt.Sprintf("%q is already taken — %s", cand, src))
				continue
			}
			if err := st.SetTopicAlias(p.tgID, p.topicID, cand); err != nil {
				reject(label, fmt.Sprintf("assignment failed (%v)", err)) // two topics of one channel claiming the same name
				continue
			}
			if tpTaken[p.tgID] == nil {
				tpTaken[p.tgID] = make(map[string]string)
			}
			tpTaken[p.tgID][cand] = fmt.Sprintf("new this-run alias of topic #%d", p.topicID)
			report.TopicsFilled++
		}
	}

	return report, nil
}

func deref(s *string) string {
	if s == nil {
		return ""
	}
	return *s
}

func dedupSorted(in []string) []string {
	out := slices.Clone(in)
	slices.Sort(out)
	return slices.Compact(out)
}

func joinOrNone(items []string) string {
	if len(items) == 0 {
		return "(none)"
	}
	return strings.Join(items, ", ")
}
