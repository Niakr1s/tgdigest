package cli

import (
	"context"
	"fmt"
	"sort"
	"strconv"
	"strings"

	"tgdigest/internal/aliases"
	"tgdigest/internal/config"
	"tgdigest/internal/digest"
	"tgdigest/internal/fetch"
	"tgdigest/internal/store"
	"tgdigest/internal/tgclient"
)

const channelFlagHelp = "target channel (@username, t.me link, numeric id or stored alias), repeatable; " +
	"default: all channels stored in the database. summarize also accepts " +
	"CHANNEL/TOPIC_ID or CHANNEL/TOPIC_ALIAS to digest a single forum topic"

// cmdLogin creates or refreshes the Telegram session — authentication only, no downloads.
func cmdLogin(ctx context.Context, argv []string) (int, error) {
	fs := newFlagSet("login", "create or refresh the Telegram session")
	var cfgPath string
	fs.StringVar(&cfgPath, "config", "", "config file path (default: ./config.json)")

	return runFlags(fs, argv, func() (int, error) {
		settings, err := loadConfig(cfgPath)
		if err != nil {
			return 0, err
		}
		client, err := startClient(ctx, *settings) // prompts for phone/code on first run only
		if err != nil {
			return 0, err
		}
		defer client.Close()

		id, first, last, err := client.Self(ctx)
		if err != nil {
			return 0, fmt.Errorf("could not read account identity: %w", err)
		}
		who := strings.TrimSpace(first + " " + last)
		if who == "" {
			who = strconv.FormatInt(id, 10) // Python falls back to the bare id when no name resolves
		}
		outLine(fmt.Sprintf("Logged in as %s; session saved to %s", who, settings.Telegram.Session))
		return 0, nil
	})
}

// cmdFetch is the window import: the newest --limit posts (else digest.fetch_limit; 0 = unlimited)
// of each target channel, regardless of stored state. This is how channels get added — unknown
// specs are resolved live and imported, never rejected.
func cmdFetch(ctx context.Context, argv []string) (int, error) {
	fs := newFlagSet("fetch", "window import: download the newest posts of each target channel into the database "+
		"(size = --limit or digest.fetch_limit; 0 = unlimited)")
	var cfgPath string
	var channels repeatableFlag
	var limit optionalInt
	fs.StringVar(&cfgPath, "config", "", "config file path (default: ./config.json)")
	fs.Var(&channels, "c", channelFlagHelp)
	fs.Var(&channels, "channel", channelFlagHelp)
	fs.Var(&limit, "limit", "how many newest posts per channel for this run (overrides digest.fetch_limit; 0 = unlimited)")

	return runFlags(fs, argv, func() (int, error) {
		settings, err := loadConfig(cfgPath)
		if err != nil {
			return 0, err
		}
		if err := tgclient.RejectTopicSuffixes(channels, "fetch"); err != nil { // window import is whole-channel
			return 0, err
		}
		if limit.set {
			if limit.val < 0 {
				return 0, &config.ConfigError{Msg: "--limit must be >= 0 (0 = unlimited window)"}
			}
			settings.Digest.FetchLimit = limit.val // _with_limit's replacement, in place
		}

		st, err := openStore(settings)
		if err != nil {
			return 0, err
		}
		defer st.Close()

		if len(channels) == 0 {
			rows, err := st.ListChannels()
			if err != nil {
				return 0, err
			}
			if len(rows) == 0 {
				outLine("No channels stored yet — add one with:  tgdigest fetch -c @username")
				return 0, nil
			}
		}

		client, err := startClient(ctx, *settings)
		if err != nil {
			return 0, err
		}
		defer client.Close()

		_, failures, err := fetch.FetchAll(ctx, client.API(), st, *settings, channels)
		if err != nil {
			return 0, err // garbage spec: fatal ConfigError before any network work happened per-target
		}
		outLine(fmt.Sprintf("Done: %d error(s).", failures))
		return rcFromFailures(failures), nil
	})
}

// cmdUpdate is the uncapped catch-up of stored channels only — an unknown spec is a clean error
// pointing at `fetch -c`, never an implicit full-history pull (rule 8).
func cmdUpdate(ctx context.Context, argv []string) (int, error) {
	fs := newFlagSet("update", "catch-up: download every post missing since each stored channel's last sync — uncapped. "+
		"Channels not in the database fail with a hint (use `fetch -c` to import them first)")
	var cfgPath string
	var channels repeatableFlag
	fs.StringVar(&cfgPath, "config", "", "config file path (default: ./config.json)")
	fs.Var(&channels, "c", channelFlagHelp)
	fs.Var(&channels, "channel", channelFlagHelp)

	return runFlags(fs, argv, func() (int, error) {
		settings, err := loadConfig(cfgPath)
		if err != nil {
			return 0, err
		}
		if err := tgclient.RejectTopicSuffixes(channels, "update"); err != nil { // catch-up is whole-channel
			return 0, err
		}

		st, err := openStore(settings)
		if err != nil {
			return 0, err
		}
		defer st.Close()

		specs := channels
		if len(specs) == 0 {
			rows, err := st.ListChannels()
			if err != nil {
				return 0, err
			}
			if len(rows) == 0 {
				outLine("No channels stored yet — nothing to update. Add one with:  tgdigest fetch -c @username")
				return 0, nil
			}
		} else {
			// Every spec must name a stored channel — checked before any network work; alias specs
			// become their stored username/id so live resolution sees familiar forms.
			targets, unknown, err := storedTargets(st, specs)
			if err != nil {
				return 0, err
			}
			if len(unknown) > 0 {
				return 0, &config.ConfigError{Msg: fmt.Sprintf(
					"not in the database: %s — nothing updated. "+
						"Import one first with `tgdigest fetch -c <spec>` (update only catches up stored channels)",
					joinSortedDedup(unknown))}
			}
			specs = targets
		}

		client, err := startClient(ctx, *settings)
		if err != nil {
			return 0, err
		}
		defer client.Close()

		_, failures, err := fetch.UpdateAll(ctx, client.API(), st, *settings, specs)
		if err != nil {
			return 0, err
		}
		outLine(fmt.Sprintf("Done: %d error(s).", failures))
		return rcFromFailures(failures), nil
	})
}

// cmdTopics live-lists one forum group's topics per spec and refreshes their cached titles.
// Stored channels only (like update); network errors for a single channel are reported but do not
// stop the others, and non-forum chats print a clean note instead of an error dump. Returns 0 when
// every listed channel is a forum, 1 otherwise.
func cmdTopics(ctx context.Context, argv []string) (int, error) {
	fs := newFlagSet("topics", "list a forum group's topics (subchats) live and cache their titles; "+
		"use an id or alias as in `summarize/view -c CHANNEL/TOPIC_ID` / `-c CHANNEL/TOPIC_ALIAS`")
	var cfgPath string
	var channels repeatableFlag
	fs.StringVar(&cfgPath, "config", "", "config file path (default: ./config.json)")
	fs.Var(&channels, "c", "forum group to list (@username, t.me link or numeric id), repeatable; at least one required")
	fs.Var(&channels, "channel", "forum group to list (@username, t.me link or numeric id), repeatable; at least one required")

	return runFlags(fs, argv, func() (int, error) {
		settings, err := loadConfig(cfgPath)
		if err != nil {
			return 0, err
		}
		specs := channels
		if len(specs) == 0 { // argparse's required=True equivalent — clean exit-2 before any network work
			return 0, &config.ConfigError{Msg: "no channel given — use `tgdigest topics -c <SPEC>`"}
		}
		if err := tgclient.RejectTopicSuffixes(specs, "topics"); err != nil { // topics lists a whole group
			return 0, err
		}

		st, err := openStore(settings)
		if err != nil {
			return 0, err
		}
		defer st.Close()

		targets, unknown, err := storedTargets(st, specs)
		if err != nil {
			return 0, err
		}
		if len(unknown) > 0 {
			return 0, &config.ConfigError{Msg: fmt.Sprintf(
				"not in the database: %s — nothing listed. "+
					"Import one first with `tgdigest fetch -c <spec>` (topics only lists stored channels)",
				joinSortedDedup(unknown))}
		}

		client, err := startClient(ctx, *settings)
		if err != nil {
			return 0, err
		}
		defer client.Close()

		failures := 0
		for _, targetText := range targets {
			spec, nerr := tgclient.NormalizeChannelSpec(targetText) // stored rows produced these; never garbage
			if nerr != nil {
				return 0, nerr
			}
			ent, rerr := tgclient.ResolveChannel(ctx, client.API(), spec)
			if rerr != nil { // keep listing other channels (Python's per-spec try/except)
				outErrf("ERROR %s: cannot be opened: %v\n", spec.String(), rerr)
				failures++
				continue
			}

			name := ent.Title
			if name == "" {
				if ent.Username != "" {
					name = "@" + ent.Username
				} else {
					name = strconv.FormatInt(ent.TgID, 10)
				}
			}
			topicsList, cerr := fetch.CacheForumTopics(ctx, client.API(), st, ent)
			if cerr != nil {
				return 0, cerr // network problem: propagate (Python let it crash the listing too)
			}
			if topicsList == nil {
				outLine(fmt.Sprintf("%s (%d): not a forum — no topics to list", name, ent.TgID))
				failures++
				continue
			}

			counts, err := st.TopicPostCounts(ent.TgID)
			if err != nil {
				return 0, err
			}
			trows, err := st.ListTopics(ent.TgID) // cached aliases make the listing actionable without a lookup
			if err != nil {
				return 0, err
			}
			talias := make(map[int64]string, len(trows))
			for _, t := range trows {
				if t.Alias != nil && *t.Alias != "" {
					talias[t.TopicID] = *t.Alias
				}
			}

			sorted := make([]tgclient.Topic, len(topicsList))
			copy(sorted, topicsList)
			sort.Slice(sorted, func(i, j int) bool { return sorted[i].ID < sorted[j].ID })

			idTexts := make([]string, 0, len(sorted))
			aliasLens := []string{"—"}
			for _, t := range sorted {
				idTexts = append(idTexts, strconv.FormatInt(t.ID, 10))
			}
			for _, a := range talias {
				aliasLens = append(aliasLens, a)
			}
			width := maxRuneLen(idTexts...) + 2
			aliasW := max(maxRuneLen(aliasLens...), 5) + 2

			outLine(fmt.Sprintf("%s (%d) — %d topic(s):", name, ent.TgID, len(sorted)))
			for _, t := range sorted {
				closed := ""
				if t.Closed {
					closed = " [closed]"
				}
				n := counts[t.ID] // missing ids simply have no stored posts yet
				a := talias[t.ID]
				if a == "" {
					a = "—"
				}
				outLine(fmt.Sprintf("  %s%s%s%s — %d stored post(s)",
					padRight(strconv.FormatInt(t.ID, 10), width), padRight(a, aliasW),
					truncateRunes(t.Title, 60), closed, n))
			}
			if len(sorted) > 0 {
				// Example points at a real target: busiest topic first (ties -> lowest id), not
				// enumeration order. Prefer the alias forms (rule 15); fall back to ids for
				// entities without one yet.
				chanTok, err := st.ChannelAlias(ent.TgID)
				if err != nil {
					return 0, err
				}
				tok := ""
				if chanTok != nil && *chanTok != "" {
					tok = *chanTok
				} else if ent.Username != "" {
					tok = ent.Username
				} else {
					tok = strconv.FormatInt(ent.TgID, 10)
				}
				example := sorted[0] // sorted ascending: first pass takes the lowest id on ties
				for _, t := range sorted[1:] {
					if counts[t.ID] > counts[example.ID] ||
						(counts[t.ID] == counts[example.ID] && t.ID < example.ID) {
						example = t
					}
				}
				topicTok := talias[example.ID]
				if topicTok == "" {
					topicTok = strconv.FormatInt(example.ID, 10)
				}
				outLine(fmt.Sprintf("  digest one with: summarize/view -c CHANNEL/TOPIC_ALIAS, e.g. -c %s/%s", tok, topicTok))
			}
		}
		return rcFromFailures(failures), nil
	})
}

// cmdView prints a channel's stored text posts to stdout — pure-DB, never touches the network.
// All specs are validated first (unknown spec → exit 2 before any output); targets dedupe on
// (channel, resolved topic id). Media-only posts are skipped but counted in the header so nothing
// hides silently. Forum-shaped whole-channel views group by thread stamp; plain channels and
// topic-scoped views stay flat.
func cmdView(ctx context.Context, argv []string) (int, error) {
	fs := newFlagSet("view", "print a channel's stored text posts to stdout, oldest first "+
		"(media-only posts are skipped but counted; read-only — never fetches)")
	var cfgPath string
	var channels repeatableFlag
	var markdown bool
	fs.StringVar(&cfgPath, "config", "", "config file path (default: ./config.json)")
	fs.Var(&channels, "c", "channel to view (@username, t.me link, numeric id, stored alias, or CHANNEL/TOPIC_ID "+
		"/CHANNEL/TOPIC_ALIAS for one forum topic), repeatable; at least one required")
	fs.Var(&channels, "channel", "channel to view (@username, t.me link, numeric id, stored alias, or CHANNEL/TOPIC_ID "+
		"/CHANNEL/TOPIC_ALIAS for one forum topic), repeatable; at least one required")
	fs.BoolVar(&markdown, "M", false, "render as Markdown (H1 channel header, `### <id>` post headings with italic "+
		"timestamp) for glow/less; post text is passed through verbatim, never escaped")
	fs.BoolVar(&markdown, "markdown", false, "render as Markdown (same as -M)")

	return runFlags(fs, argv, func() (int, error) {
		settings, err := loadConfig(cfgPath)
		if err != nil {
			return 0, err
		}
		specs := channels
		if len(specs) == 0 { // required=True normally guarantees this; belt-and-braces
			return 0, &config.ConfigError{Msg: "no channel given — use `tgdigest view -c <spec>`"}
		}

		st, err := openStore(settings)
		if err != nil {
			return 0, err
		}
		defer st.Close()

		return viewSpecs(st, specs, markdown)
	})
}

type viewTarget struct {
	row store.ChannelRow
	tid *int64 // resolved topic anchor; nil = whole channel
}

// scopeKey dedupes targets on (channel, topic); a missing topic uses hasTopic=false so whole-channel
// and topic scopes of one group never collide.
type scopeKey struct {
	tgID     int64
	hasTopic bool
	topicID  int64
}

func viewSpecs(st *store.Store, specs []string, markdown bool) (int, error) {
	ix, err := snapshot(st)
	if err != nil {
		return 0, err
	}

	var targets []viewTarget
	seen := make(map[scopeKey]bool)
	var unknown, badTopics []string
	for _, raw := range specs {
		chanPart, slot, perr := tgclient.ParseChannelTopic(raw) // ConfigError on garbage propagates (exit 2)
		if perr != nil {
			return 0, perr
		}
		spec, nerr := tgclient.NormalizeChannelSpec(chanPart)
		if nerr != nil {
			return 0, nerr
		}
		row := ix.resolve(spec)
		if row == nil {
			unknown = append(unknown, strings.TrimSpace(raw))
			continue
		}
		key := scopeKey{tgID: row.TgID}
		var tid *int64
		if slot != nil {
			if slot.Numeric {
				v := slot.ID // numeric topic ids need no existence check (empty scope just prints a note)
				tid = &v
			} else {
				a, aerr := st.TopicIDForAlias(row.TgID, slot.Alias)
				if aerr != nil {
					return 0, aerr
				}
				if a == nil { // unknown alias is a clean error like an unknown channel — before any output
					badTopics = append(badTopics, fmt.Sprintf("%s — no topic with alias '%s' in that channel",
						strings.TrimSpace(raw), slot.Alias))
					continue
				}
				tid = a
			}
			key.hasTopic = true
			key.topicID = *tid
		}
		if seen[key] {
			continue // insertion order preserved for output order; repeats collapse
		}
		seen[key] = true
		targets = append(targets, viewTarget{row: *row, tid: tid})
	}

	if len(unknown) > 0 || len(badTopics) > 0 {
		var problems []string
		if len(unknown) > 0 {
			problems = append(problems, "not in the database: "+joinSortedDedup(unknown))
		}
		problems = append(problems, badTopics...)
		return 0, &config.ConfigError{Msg: strings.Join(problems, "; ") + " — nothing shown. " +
			"Import one first with `tgdigest fetch -c <spec>`; topic aliases come from `tgdigest topics -c CHANNEL`"}
	}

	for _, t := range targets {
		if pipeBroken {
			return 0, nil // abandoned mid-write (| head): exit quietly with success
		}
		label := label(t.row)
		titleSuffix := ""
		if t.row.Title != nil && *t.row.Title != "" {
			titleSuffix = " (" + *t.row.Title + ")"
		}
		scope := ""
		if t.tid != nil {
			tname, err := st.TopicTitle(t.row.TgID, *t.tid)
			if err != nil {
				return 0, err
			}
			if tname != nil && *tname != "" {
				scope = " · topic " + *tname
			} else { // Python's truthiness: empty title falls back to the bare id too
				scope = fmt.Sprintf(" · topic #%d", *t.tid)
			}
		}

		rows, err := st.ChannelPosts(t.row.TgID, t.tid)
		if err != nil {
			return 0, err
		}
		kept := make([]store.PostRow, 0, len(rows))
		for _, r := range rows {
			if strings.TrimSpace(r.Text) != "" {
				kept = append(kept, r)
			}
		}
		skipped := len(rows) - len(kept)

		if len(kept) == 0 {
			note := "no posts stored"
			if len(rows) > 0 {
				note = fmt.Sprintf("no text posts stored (%d media-only)", skipped)
			}
			outLine(fmt.Sprintf("%s%s%s — %s", label, titleSuffix, scope, note))
			outLine("")
			continue
		}

		head := fmt.Sprintf("%s%s%s — %d post(s), oldest first", label, titleSuffix, scope, len(kept))
		if skipped > 0 {
			head += fmt.Sprintf(" · %d media-only skipped", skipped)
		}

		// Author identities come from the users cache only (pure-DB, never network); unresolved
		// senders render unknown(<id>), legacy NULL senders omit the author entirely. Posts whose
		// sender is the host chat itself (broadcast channels) are labeled from the stored channel
		// row — fetch excludes that id from GetUsers resolution by design.
		sids := make(map[int64]bool)
		for _, r := range kept {
			if r.SenderID != nil {
				sids[*r.SenderID] = true
			}
		}
		idList := sortedIDs(sids)
		senders := map[int64]store.UserRow{}
		if len(idList) > 0 {
			cached, err := st.SenderRows(idList)
			if err != nil {
				return 0, err
			}
			senders = cached
			if sids[t.row.TgID] { // channel-as-sender: identity already lives in channels (rule 14)
				senders[t.row.TgID] = digest.ChannelSenderRow(t.row.Username, t.row.Title)
			}
		}

		// Forum-shaped whole-channel views group posts by thread stamp — the same section order and
		// labels the summarizer prompt uses. Non-forum channels and topic-scoped views stay flat.
		var sections []digest.ForumSection
		if t.tid == nil {
			trows, err := st.ListTopics(t.row.TgID)
			if err != nil {
				return 0, err
			}
			titles := make(map[int64]string, len(trows))
			for _, tr := range trows {
				if tr.Title != nil {
					titles[tr.TopicID] = *tr.Title
				}
			}
			sections = digest.ForumSections(kept, titles)
		}

		if markdown {
			// Shared renderer with the digest's appended posts section: bare `### <id>` headings and
			// italic author·reply·timestamp lines; topic groups get H2 headings. Nothing is linkified.
			outLine("# " + head)
			outLine(digest.PostsMarkdown(kept, senders, sections)) // headings delimit posts/topics; no --- separators
		} else {
			var body string
			if len(sections) > 0 {
				parts := make([]string, 0, len(sections))
				for _, s := range sections {
					lines := make([]string, 0, len(s.Rows))
					for _, r := range s.Rows {
						lines = append(lines, digest.PostLine(r, 0, senders)) // no truncation: a reading surface, not a prompt knob
					}
					parts = append(parts, "--- Topic: "+s.Label+" ---\n\n"+strings.Join(lines, "\n\n"))
				}
				body = strings.Join(parts, "\n\n")
			} else {
				lines := make([]string, 0, len(kept))
				for _, r := range kept {
					lines = append(lines, digest.PostLine(r, 0, senders))
				}
				body = strings.Join(lines, "\n\n") // blank line between posts so each [#id | ...] starts fresh
			}
			outLine(head)
			outLine(body)
		}
		outLine("")
	}
	return 0, nil
}

// cmdAliases lists stored channels/topics with their spec aliases; --fill generates the missing
// ones first (deterministic username aliases + one batched LLM call). Every spec is validated
// before anything happens (unknown → exit 2, nothing filled); an unreachable LLM during fill is a
// clean exit-2 error after listing current state — what was already filled stays filled.
func cmdAliases(ctx context.Context, argv []string) (int, error) {
	fs := newFlagSet("aliases", "list stored channels/topics with their spec aliases; --fill generates the missing ones "+
		"with the local LLM (username'd channels always get their username as alias)")
	var cfgPath string
	var fill bool
	var specs repeatableFlag
	fs.StringVar(&cfgPath, "config", "", "config file path (default: ./config.json)")
	fs.BoolVar(&fill, "fill", false, "generate missing aliases via one batched LLM call, then list. Deterministic parts "+
		"(channel = its username) need no LLM; generated names are validated in code and must not duplicate stored "+
		"usernames/titles/aliases. Unreachable LLM is a clean error — what was already filled stays filled")
	fs.Var(&specs, "c", "scope to specific channel(s) (@username, t.me link, numeric id or stored alias), repeatable; "+
		"default: everything stored. Channel-level only — no /TOPIC suffixes")
	fs.Var(&specs, "channel", "scope to specific channel(s) (@username, t.me link, numeric id or stored alias), repeatable; "+
		"default: everything stored. Channel-level only — no /TOPIC suffixes")

	return runFlags(fs, argv, func() (int, error) {
		settings, err := loadConfig(cfgPath)
		if err != nil {
			return 0, err
		}
		st, err := openStore(settings)
		if err != nil {
			return 0, err
		}
		defer st.Close()

		var scoped []int64 // nil = everything stored
		if len(specs) > 0 {
			if err := tgclient.RejectTopicSuffixes(specs, "aliases"); err != nil { // channel-level command; topics are listed, not targeted
				return 0, err
			}
			ix, serr := snapshot(st)
			if serr != nil {
				return 0, serr
			}
			var unknown []string
			for _, raw := range specs {
				spec, nerr := tgclient.NormalizeChannelSpec(raw)
				if nerr != nil {
					return 0, nerr
				}
				row := ix.resolve(spec)
				if row == nil {
					unknown = append(unknown, strings.TrimSpace(raw))
					continue
				}
				scoped = append(scoped, row.TgID)
			}
			if len(unknown) > 0 { // validate all first — a partial scope fills nothing at all
				return 0, &config.ConfigError{Msg: fmt.Sprintf(
					"no such stored channel(s): %s — (see `tgdigest channels` for what is stored)",
					joinSortedDedup(unknown))}
			}
		}

		llmError := ""
		if fill {
			report, ferr := aliases.FillMissing(ctx, st, scoped, func(c context.Context, sys, user string) (string, error) {
				return digest.Chat(c, *settings, sys, user)
			})
			if ferr != nil { // genuine storage failure — the listing contract does not apply
				return 0, ferr
			}
			var parts []string
			if report.ChannelsFilled > 0 {
				parts = append(parts, fmt.Sprintf("%d channel alias(es)", report.ChannelsFilled))
			}
			if report.TopicsFilled > 0 {
				parts = append(parts, fmt.Sprintf("%d topic alias(es)", report.TopicsFilled))
			}
			if report.Evicted > 0 {
				parts = append(parts, fmt.Sprintf("%d evicted for their username owner", report.Evicted))
			}
			if report.Invalid > 0 {
				parts = append(parts, fmt.Sprintf("%d invalid (warnings above — re-run to retry)", report.Invalid))
			}
			if len(parts) > 0 {
				outLine("Filled: " + strings.Join(parts, ", "))
			} else if report.LLMError == "" {
				outLine("Nothing to fill — every stored entity already has an alias.")
			}
			llmError = report.LLMError
		}

		// Read AFTER any fill so the listing shows the new state (pass 1 may have repaired aliases too).
		rows, err := st.ListChannels()
		if err != nil {
			return 0, err
		}
		listed := rows
		if scoped != nil {
			set := make(map[int64]bool, len(scoped))
			for _, id := range scoped {
				set[id] = true
			}
			listed = make([]store.ChannelRow, 0, len(set))
			for _, r := range rows {
				if set[r.TgID] {
					listed = append(listed, r)
				}
			}
		}
		printAliasListing(st, listed)

		if llmError != "" {
			outErrf("error: LLM unavailable for the generated part of this fill — %s\n", llmError)
			return 2, nil
		}
		return 0, nil
	})
}

// printAliasListing is the pure-DB alias listing: one row per channel (identity + alias + title),
// then each forum group's topics with the CHANNEL/TOPIC_ALIAS suffix they can be targeted with.
func printAliasListing(st *store.Store, rows []store.ChannelRow) {
	if len(rows) == 0 {
		outLine("No channels stored yet. Add one with e.g.:  tgdigest fetch --channel some_channel")
		return
	}

	id := func(r store.ChannelRow) string { return label(r) }

	idents := make([]string, 0, len(rows))
	for _, r := range rows {
		idents = append(idents, id(r))
	}
	nameW := maxRuneLen(idents...) + 2 // Python: name_w = max(len(ident)) + 2 — padded to directly below
	aliasLens := make([]string, 0, len(rows))
	for _, r := range rows {
		a := "—"
		if r.Alias != nil && *r.Alias != "" {
			a = *r.Alias
		}
		aliasLens = append(aliasLens, a)
	}
	aliasW := max(maxRuneLen(aliasLens...), 5) + 2

	outLine(fmt.Sprintf("%s %s TITLE", padRight("CHANNEL", nameW), padRight("ALIAS", aliasW)))
	missing := 0
	for _, r := range rows {
		a := "—"
		if r.Alias != nil && *r.Alias != "" {
			a = *r.Alias
		} else {
			missing++
		}
		title := ""
		if r.Title != nil {
			title = truncateRunes(*r.Title, 48)
		}
		outLine(fmt.Sprintf("%s %s %s", padRight(id(r), nameW), padRight(a, aliasW), title))
	}

	for _, r := range rows {
		trows, err := st.ListTopics(r.TgID)
		if err != nil {
			outErrf("warning: could not list topics for %s: %v\n", id(r), err)
			continue
		}
		if len(trows) == 0 {
			continue
		}
		outLine("")
		outLine(fmt.Sprintf("%s — topics (target one with -c CHANNEL/TOPIC_ALIAS):", id(r)))

		tAliasLens := make([]string, 0, len(trows))
		for _, t := range trows {
			a := "—"
			if t.Alias != nil && *t.Alias != "" {
				a = *t.Alias
			} else {
				missing++
			}
			tAliasLens = append(tAliasLens, a)
		}
		tw := max(maxRuneLen(tAliasLens...), 5) + 2

		for _, t := range trows {
			a := "—"
			if t.Alias != nil && *t.Alias != "" {
				a = *t.Alias
			}
			title := ""
			if t.Title != nil {
				title = truncateRunes(*t.Title, 60)
			}
			outLine(fmt.Sprintf("  %s%s  #%d", padRight(a, tw), title, t.TopicID))
		}
	}

	if missing > 0 {
		outLine("")
		outLine(fmt.Sprintf("%d entit(y/ies) without an alias — generate with `tgdigest aliases --fill`.", missing))
	}
}

// cmdChannels lists stored channels keyed by spec token, and --remove deletes channels together
// with their posts (FK cascade). All removal specs are validated first — one unknown spec removes
// nothing at all (rule 12). Written digests in out/ are user artifacts and never touched.
func cmdChannels(ctx context.Context, argv []string) (int, error) {
	fs := newFlagSet("channels", "list stored channels with post counts and freshness info; --remove deletes one")
	var cfgPath string
	var remove repeatableFlag
	fs.StringVar(&cfgPath, "config", "", "config file path (default: ./config.json)")
	fs.Var(&remove, "remove", "delete a channel together with its posts (repeatable). All specs are validated "+
		"first — an unknown spec removes nothing at all")

	return runFlags(fs, argv, func() (int, error) {
		settings, err := loadConfig(cfgPath)
		if err != nil {
			return 0, err
		}
		st, err := openStore(settings)
		if err != nil {
			return 0, err
		}
		defer st.Close()

		var rows []store.ChannelRow
		if len(remove) > 0 {
			if err := removeChannels(st, remove); err != nil {
				return 0, err // validation happened inside, before any deletion — atomicity guaranteed there
			}
		}
		rows, err = st.ListChannels()
		if err != nil {
			return 0, err
		}

		if len(rows) == 0 {
			outLine("No channels stored yet. Add one with e.g.:  tgdigest fetch --channel some_channel")
			return 0, nil
		}

		token := func(r store.ChannelRow) string {
			if r.Alias != nil && *r.Alias != "" {
				return *r.Alias
			}
			return label(r) // @username / tg<id> typeable fallbacks; titles live in `tgdigest aliases`
		}
		tokens := make([]string, 0, len(rows))
		for _, r := range rows {
			tokens = append(tokens, token(r))
		}
		nameW := maxRuneLen(tokens...) + 2

		outLine(fmt.Sprintf("%s %s  %s  LAST FETCH", padRight("ALIAS", nameW), padLeft("POSTS", 6), padLeft("LATEST POST", 16)))
		missing := 0
		for _, r := range rows {
			latest := fmtTs(r.LatestPost) // "-" when the channel has no posts yet
			fetched := "never"
			if r.LastFetchedAt != nil {
				fetched = fmtTs(r.LastFetchedAt)
			}
			hasAlias := r.Alias != nil && *r.Alias != ""
			if !hasAlias {
				missing++
			}
			outLine(fmt.Sprintf("%s %s  %s  %s", padRight(token(r), nameW), padLeft(strconv.FormatInt(r.PostCount, 10), 6),
				padLeft(latest, 16), fetched))
		}
		if missing > 0 {
			outLine("")
			outLine(fmt.Sprintf("%d channel(s) without an alias — generate with `tgdigest aliases --fill`.", missing))
		}
		return 0, nil
	})
}

// removeChannels deletes channels and their posts (FK cascade). All specs are validated first —
// an unknown spec raises before anything is removed, so removals are atomic (rule 12).
func removeChannels(st *store.Store, specs []string) error {
	if err := tgclient.RejectTopicSuffixes(specs, "channels --remove"); err != nil { // removal always works on whole channels
		return err
	}
	ix, err := snapshot(st)
	if err != nil {
		return err
	}

	type target struct {
		tgID int64
		row  store.ChannelRow
	}
	var targets []target
	seen := make(map[int64]bool) // dedupes @foo / foo / numeric id / alias alike, insertion order kept
	var unknown []string
	for _, raw := range specs {
		spec, nerr := tgclient.NormalizeChannelSpec(raw) // ConfigError on garbage propagates (exit 2)
		if nerr != nil {
			return nerr
		}
		row := ix.resolve(spec)
		if row == nil {
			unknown = append(unknown, strings.TrimSpace(raw))
			continue
		}
		if seen[row.TgID] {
			continue
		}
		seen[row.TgID] = true
		targets = append(targets, target{tgID: row.TgID, row: *row})
	}
	if len(unknown) > 0 {
		return &config.ConfigError{Msg: fmt.Sprintf(
			"no such stored channel(s): %s — nothing removed (see `tgdigest channels` for what is stored)",
			joinSortedDedup(unknown))}
	}

	for _, t := range targets {
		if _, err := st.RemoveChannel(t.tgID); err != nil {
			return fmt.Errorf("remove channel %s: %w", label(t.row), err)
		}
		outLine(fmt.Sprintf("Removed %s (%d post(s))", label(t.row), t.row.PostCount))
	}
	return nil
}

// sortedIDs renders a set of peer ids as an ascending slice for batched store queries.
func sortedIDs(set map[int64]bool) []int64 {
	out := make([]int64, 0, len(set))
	for id := range set {
		out = append(out, id)
	}
	sort.Slice(out, func(i, j int) bool { return out[i] < out[j] })
	return out
}

// rcFromFailures is the shared exit-code tail: per-target failures make the run exit 1, never 2.
func rcFromFailures(failures int) int {
	if failures > 0 {
		return 1
	}
	return 0
}
