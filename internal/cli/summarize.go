package cli

import (
	"context"
	"fmt"
	"strconv"

	"tgdigest/internal/config"
	"tgdigest/internal/digest"
	"tgdigest/internal/fetch"
	"tgdigest/internal/periods"
	"tgdigest/internal/store"
	"tgdigest/internal/tgclient"
)

// summarizeCatchUp is the refresh seam of `summarize`: one uncapped catch-up per channel for the
// whole selection (rule 8 — ids are monotonic, so one successful catch-up at/after a period's end
// makes every selected day complete). Production wires a live client; tests swap it to stay
// offline. It returns the set of tg_ids that refreshed successfully — targets whose channel never
// made it into that set are skipped rather than digested from partial data.
var summarizeCatchUp = func(ctx context.Context, settings *config.Settings, st *store.Store, specs []string) (map[int64]bool, error) {
	client, err := startClient(ctx, *settings)
	if err != nil {
		return nil, err
	}
	defer client.Close()
	results, _, uerr := fetch.UpdateAll(ctx, client.API(), st, *settings, specs)
	if uerr != nil {
		return nil, uerr // fatal spec trouble only; per-channel failures were narrated inside UpdateAll
	}
	refreshed := make(map[int64]bool, len(results))
	for _, r := range results {
		refreshed[r.TgID] = true
	}
	return refreshed, nil
}

// cmdSummarize writes Markdown digests for a selection of days; targets are caught up from
// Telegram before digesting. Time selectors combine — each adds its days to one union (overlaps
// dedupe); at least one is required (rule 6). Default granularity: one digest per selected day,
// chronological; --merged collapses a contiguous selection into ONE rolling digest per scope.
func cmdSummarize(ctx context.Context, argv []string) (int, error) {
	fs := newFlagSet("summarize", "write Markdown digests for a selection of days; targets are caught up "+
		"from Telegram before digesting. Time selectors combine — each adds its days to the selection, "+
		"overlaps dedupe; at least one is required. Default: one digest per day")
	var cfgPath string
	var channels repeatableFlag
	var today, yesterday, merged, force bool
	var dayStr, lastDays, fromStr, toStr string
	fs.StringVar(&cfgPath, "config", "", "config file path (default: ./config.json)")
	fs.Var(&channels, "c", channelFlagHelp)
	fs.Var(&channels, "channel", channelFlagHelp)
	fs.BoolVar(&today, "today", false, "add today's posts (local time)")
	fs.BoolVar(&yesterday, "yesterday", false, "add yesterday's posts (local time)")
	fs.StringVar(&dayStr, "day", "", "add one specific day, e.g. 2026-12-18")
	fs.StringVar(&lastDays, "last-days", "", fmt.Sprintf("add the last N complete days (yesterday back to today-N; 1–%d)", periods.LastDaysCap))
	fs.StringVar(&fromStr, "from", "", "range start (pair with --to)")
	fs.StringVar(&toStr, "to", "", "range end, inclusive (pair with --from)")
	fs.BoolVar(&merged, "merged", false, "write ONE rolling digest per scope as <channel_alias>[_t<topic>]_merged.md instead of "+
		"one file per day (selection must be contiguous; fixed name with no date — the header shows which window it covers, and -f refreshes an existing one)")
	fs.BoolVar(&force, "f", false, "regenerate digests even when the output file already exists (default: targets whose digest file is present are skipped)")
	fs.BoolVar(&force, "force", false, "same as -f")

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

		sel := periods.Selection{
			Today:     today,
			Yesterday: yesterday,
			Day:       dayStr,
			LastDays:  lastDays,
			RangeFrom: fromStr,
			RangeTo:   toStr,
			Merged:    merged,
		}
		return runSummarize(ctx, settings, st, sel, force, channels)
	})
}

// parsedSpec is one -c argument split into its channel part and optional topic slot.
type parsedSpec struct {
	chanText string // raw channel portion as typed (the fetch hint in error lines uses it verbatim)
	slot     *tgclient.TopicSlot
}

// runSummarize resolves the day selection into periods, catches up the targets that will actually
// be digested, then digests them — one pass per scope per period. A scope whose output file already
// exists is skipped outright for that period (no fetch, no LLM call) unless -f asks for
// regeneration: an existing digest is a user artifact (rule 9). The existence gate runs twice —
// once before the catch-up queue is built, once at write time after any refresh re-snapshot — so a
// default run can never overwrite anything without -f, including scopes whose topic alias this
// very run's catch-up assigned. Refreshing is always channel-level: one catch-up covers every spec
// of that group (targets dedupe on (channel, resolved topic id)).
func runSummarize(ctx context.Context, settings *config.Settings, st *store.Store, sel periods.Selection, force bool, specs []string) (int, error) {
	ps, err := periods.Resolve(sel, nil)
	if err != nil {
		return 0, err // PeriodError → exit 2 with the completion-date guidance
	}
	if len(ps) == 1 {
		outLine("Period: " + ps[0].Description)
	} else {
		outLine(fmt.Sprintf("Periods: %d selected day(s): %s – %s", len(ps), ps[0].Label, ps[len(ps)-1].Label))
	}

	// Split specs into (channel part, topic slot); garbage dies as a clean ConfigError (exit 2).
	var parsed []parsedSpec
	for _, raw := range specs {
		chanPart, slot, perr := tgclient.ParseChannelTopic(raw)
		if perr != nil {
			return 0, perr
		}
		parsed = append(parsed, parsedSpec{chanText: chanPart, slot: slot})
	}

	// -- Pre-refresh gate: queue only the channels that still owe at least one period -----------
	ix1, err := snapshot(st)
	if err != nil {
		return 0, err
	}
	var toFetch []string // live specs handed to the catch-up phase (usernames/ids — never aliases)
	refreshTargets := make(map[int64]bool)

	allPeriodsExist := func(row store.ChannelRow, tid *int64) bool {
		for _, pe := range ps {
			path, oerr := digest.OutputPath(*settings, st, row.TgID, row.Username, tid, pe, sel.Merged)
			if oerr != nil {
				return false // unresolvable name right now: keep the scope in the work set
			}
			if !pathExists(path) {
				return false
			}
		}
		return true
	}

	if len(parsed) > 0 {
		queued := make(map[int64]bool) // one catch-up per channel covers all of its topic specs
		for _, p := range parsed {
			spec, nerr := tgclient.NormalizeChannelSpec(p.chanText)
			if nerr != nil {
				return 0, nerr
			}
			row := ix1.resolve(spec)
			if row == nil {
				continue // unknown channels are never auto-imported — the digest loop reports them with a hint
			}
			tid, definite, derr := resolveSlot(st, row.TgID, p.slot)
			if derr != nil {
				return 0, derr
			}
			if definite && !force && allPeriodsExist(*row, tid) {
				continue // every selected day already digested — exclude the scope from all work
			}
			if queued[row.TgID] {
				continue
			}
			queued[row.TgID] = true
			toFetch = append(toFetch, liveSpec(*row)) // uncapped catch-up for every scope that will digest
			refreshTargets[row.TgID] = true
		}
	} else {
		for _, row := range ix1.rows {
			if !force && allPeriodsExist(row, nil) {
				continue // every selected day already digested — nothing to fetch or regenerate
			}
			toFetch = append(toFetch, liveSpec(row))
			refreshTargets[row.TgID] = true
		}
	}

	// -- Catch-up phase: one failure mode is fatal-to-the-phase only; stored data stays undigested -
	refreshed := make(map[int64]bool)
	if len(toFetch) > 0 {
		outLine(fmt.Sprintf("Catching up %d channel(s) from Telegram before summarizing ...", len(toFetch)))
		got, cerr := summarizeCatchUp(ctx, settings, st, toFetch)
		if cerr != nil {
			// e.g. missing credentials / proxy down; keep going with what is stored — unrefreshable
			// channels are skipped below rather than digested from possibly stale data.
			outErrf("ERROR catching up %d channel(s): %v — check credentials/proxy or run "+
				"`tgdigest update`/`tgdigest fetch` first; unrefreshable channels will be skipped\n", len(toFetch), cerr)
		} else {
			refreshed = got
		}
	}

	// -- Re-read the DB after any refresh and resolve final targets ------------------------------
	ix2, err := snapshot(st)
	if err != nil {
		return 0, err
	}
	type digestTarget struct {
		row store.ChannelRow
		tid *int64 // resolved topic anchor (aliases resolved HERE, not at parse time, so topics
		// enumerated — and aliased — by this very run's catch-up are reachable in one invocation)
	}
	var targets []digestTarget
	seenScopes := make(map[scopeKey]bool)
	addTarget := func(row store.ChannelRow, tid *int64) {
		key := scopeKey{tgID: row.TgID}
		if tid != nil {
			key.hasTopic = true
			key.topicID = *tid
		}
		if seenScopes[key] {
			return // order preserved; duplicates collapse
		}
		seenScopes[key] = true
		targets = append(targets, digestTarget{row: row, tid: tid})
	}

	digested, skipped, failures := 0, 0, 0

	if len(parsed) > 0 {
		for _, p := range parsed {
			spec, nerr := tgclient.NormalizeChannelSpec(p.chanText)
			if nerr != nil {
				return 0, nerr
			}
			row := ix2.resolve(spec)
			if row == nil { // unknown target counts as a failure → exit 1 like any other skip
				failures++
				outErrf("ERROR %s: not in the database — skipping. Import it first with `tgdigest fetch -c %s`\n",
					spec.String(), p.chanText)
				continue
			}
			tid, _, derr := resolveSlot(st, row.TgID, p.slot)
			if derr != nil {
				return 0, derr
			}
			if p.slot != nil && !p.slot.Numeric && tid == nil {
				failures++ // an alias this run's refresh could not resolve — clean skip with the listing hint
				outErrf("ERROR %s: no topic with alias '%s' in that channel — skipping "+
					"(list topics and their aliases with `tgdigest topics -c %s`)\n", p.chanText, p.slot.Alias, p.chanText)
				continue
			}
			addTarget(*row, tid)
		}
	} else {
		for _, row := range ix2.rows {
			addTarget(row, nil)
		}
	}

	// -- Digest loop: chronological periods × resolved targets -----------------------------------
	for _, pe := range ps {
		for _, t := range targets {
			// Existence gate again at write time (covers scopes deferred at queueing), so the rolling
			// `_merged.md` name gates exactly like a period-dated one.
			if !force {
				existing, oerr := digest.OutputPath(*settings, st, t.row.TgID, t.row.Username, t.tid, pe, sel.Merged)
				if oerr != nil {
					return 0, oerr
				}
				if pathExists(existing) {
					skipped++
					outLine(fmt.Sprintf("[%s] %s exists — skipping (-f to regenerate)", displayTitle(t.row), existing))
					continue
				}
			}
			if refreshTargets[t.row.TgID] && !refreshed[t.row.TgID] {
				failures++
				outErrf("ERROR @%s: needs a Telegram refresh before summarizing but the refresh failed — "+
					"skipping (re-run after fixing credentials/proxy)\n", atUser(t.row))
				continue
			}

			var topicTitle *string
			if t.tid != nil {
				topicTitle, err = st.TopicTitle(t.row.TgID, *t.tid)
				if err != nil {
					return 0, err
				}
			}
			path, serr := digest.SummarizeChannel(ctx, *settings, st, t.row.TgID, t.row.Username, t.row.Title, pe,
				digest.ScopeOpts{ThreadID: t.tid, TopicTitle: topicTitle, Merged: sel.Merged})
			if serr != nil { // keep going with other targets (rule 8's per-channel skip contract)
				failures++
				specDisp := "@" + atUser(t.row)
				if t.tid != nil {
					specDisp += "/" + strconv.FormatInt(*t.tid, 10)
				}
				outErrf("ERROR digesting %s: %v\n", specDisp, serr)
				continue
			}
			if path != "" {
				digested++
			}
		}
	}

	done := fmt.Sprintf("Done: %d digest(s) written", digested)
	if skipped > 0 {
		done += fmt.Sprintf(", %d skipped (digest exists)", skipped)
	}
	outLine(done + fmt.Sprintf(", %d error(s).", failures))
	return rcFromFailures(failures), nil
}

// resolveSlot turns a spec's topic slot into its numeric anchor. Numeric ids pass through
// unvalidated (an empty scope just prints a note downstream); aliases resolve via the store and
// report `definite=false` when they cannot — an unresolved alias defers to post-refresh resolution
// instead of dropping the scope from the work set.
func resolveSlot(st *store.Store, tgID int64, slot *tgclient.TopicSlot) (tid *int64, definite bool, err error) {
	if slot == nil {
		return nil, true, nil
	}
	if slot.Numeric {
		v := slot.ID
		return &v, true, nil
	}
	a, aerr := st.TopicIDForAlias(tgID, slot.Alias)
	if aerr != nil {
		return nil, false, aerr
	}
	if a == nil {
		return nil, false, nil // unresolved alias -> defer to post-refresh resolution
	}
	return a, true, nil
}

// displayTitle is the skip-gate's bracket label: stored title when present, else @username/tg<id>.
func displayTitle(row store.ChannelRow) string {
	if row.Title != nil && *row.Title != "" {
		return *row.Title
	}
	return label(row)
}

// atUser renders a channel for the refresh-failure and digest-error lines exactly as the old CLI
// did: "@" + username when there is one, "@" + the bare id otherwise (a Python f-string quirk kept
// verbatim — narration parity outranks prettiness here).
func atUser(row store.ChannelRow) string {
	if row.Username != nil && *row.Username != "" {
		return *row.Username
	}
	return strconv.FormatInt(row.TgID, 10)
}
