# AGENTS.md — guidance for coding agents working on tgdigest

tgdigest is a Python CLI that downloads posts from providers you don't own today (public Telegram
channels via your own account; 2ch board thread series via api2ch) and summarizes them into Markdown
digests with a local llama.cpp server. Pipeline: provider fetch → SQLite → one LLM pass per scope
per period.

## Commands

```bash
# environment — always use the repo venv, deps installed editable
.venv/bin/python -m pip install -e .          # after dependency changes
.venv/bin/tgdigest --help                     # CLI entry point

# manual verification (no automated test suite is committed; see Testing below)
.venv/bin/tgdigest telegram channels
.venv/bin/tgdigest telegram summarize --yesterday -c <channel>
```

CLI surface — provider namespaces: every command lives under its provider's namespace. Two providers
today: `tgdigest telegram ...` (the full channel set below) and `tgdigest board ...` (2ch boards —
thread-SERIES subscriptions AND single-thread WATCHES; nested leaf set
`subscribe`/`update`/`view`/`summarize`/`subscriptions`; the unregistered `channels` name is still
rejected by argparse outright — watches landed as `-s/--single` on subscribe, not a separate leaf). Nested subparsers reuse dest="command" (argparse overwrites the group name
with the leaf as parsing descends) while `set_defaults(provider=...)` stamps the provider next to it,
so dispatch knows both — namespaces can never collide on shared leaf names. The
restructure was a clean cut: bare top-level forms are gone (argparse rejects them, exit 2); the top
level keeps only --version/--config until cross-provider commands arrive. Within `telegram`:
`login`, `fetch [-c SPEC]... [--limit N]` (window import),
`update [-c SPEC]...` (uncapped catch-up of stored channels),
`topics -c SPEC` (repeatable, required; live forum-topic listing + title cache, stored
channels only — unknown spec is a clean error before any network work; lists each topic's
alias and an example `CHANNEL/TOPIC_ALIAS` target),
`view [-c SPEC]... [-M|--markdown]` (repeatable; print stored text posts to stdout — media-only
skipped but counted, blank line between posts in plain mode — interior blank lines within one
message collapse on every surface (view, prompt, digest tails), `### <id>` headings per post
with -M (same renderer the digest tail appends); pure-DB, never fetches),
`summarize <time selectors> [-c SPEC]... [--merged] [-f|--force]` (every selector — `--today`,
`--yesterday`, `--day D`, `--last-days N`, `--from D --to D`, `--last-week`, `--week YYYY-Www`,
`--month YYYY-MM`, `--last-month` — adds its days to one union, at least one required; default
writes one digest per selected day; `--merged` writes ONE rolling digest per scope as
`<channel_alias>[_t<topic>]_merged.md` — fixed name, no date (contiguous selection only; the header
states which window it covers). Targets are caught up from Telegram before digesting (one catch-up
per channel covers every selected day); scopes whose output file already exists are skipped
outright — no fetch, no LLM call — unless -f regenerates/overwrites them),
`aliases [--fill] [-c SPEC]...` (pure-DB listing of stored channels/topics and their spec
aliases; `--fill` assigns the missing ones — deterministic username aliases plus one batched
LLM call for title-derived names),
`channels [--remove SPEC]...`. A SPEC is a username, t.me link, numeric id **or stored alias**
(rule 15); specs for `view`/`summarize` may additionally carry a `/TOPIC_ID` or `/TOPIC_ALIAS`
suffix to scope to one forum topic; t.me URLs keep legacy path-stripping (no collision).
`fetch`/`update`/`topics`/`channels --remove`/`aliases` reject the topic suffix with a clean
exit-2 error — those commands work on whole channels. Within `board`: `subscribe -m SPEC ... -s THREAD ...`
— two spec KINDS under one validate-all-first contract (at least one flag required; neither → clean exit 2
naming both). `-m/--multi` takes thread-SERIES specs: BOARD/SUBJECT-FILTER (`s/GNULinux thread`, quoted:
titles contain spaces), split at the FIRST `/`; board code must be `[a-z0-9_]+`, the subject filter is
stored verbatim and matched case-insensitively as a regex against live thread subjects. Every series spec
is parsed/regex-checked before ANY storage or network work (one bad spec → exit 2, nothing subscribed);
there is NO per-thread addressing syntax inside a series filter — a literal `#` anywhere in it is just
ordinary regex text. `-s/--single` takes single-thread WATCH specs: a full 2ch thread URL
(`https://2ch.su/s/res/3754911.html`; current AND historical mirrors via api2ch's own link parser, an
optional `#post` anchor accepted and IGNORED — the watch covers the whole thread) or BOARD/THREAD-NUM
(`s/3754911`: positive integer only, leading zeros/signs/non-digits rejected, never guessed). Watch specs
are parsed in the same pre-work pass. Thread lifecycle is explicit: threads seen in a listing are
tracked-and-polled; ones that vanish freeze (history stays digestible, zero further polls) and reactivate
if they ever reappear (freeze keys off listing MEMBERSHIP by thread number, not regex re-matching — a
title drifting away from the filter keeps polling). WATCHES skip listing reconciliation entirely (a watched
thread may legitimately never appear in a board's top-of-board listing): sync polls its watermark as-is and
genuine death (404/-3/-31) freezes it TERMINALLY with a warning — history stays digestible, no reactivation
path.
Subscribing a series stores the pair, assigns a deterministic slug alias and runs one sync pass;
re-subscribing an existing pair just reports its stored alias. Zero matches still store + warn (later syncs
adopt new numbered threads); a failed first pass rolls the subscription back so `subscribe` stays retryable —
per-spec failures print ERROR lines, continue with the others, and exit 1 if anything failed. A watch add is
retryable BY CONSTRUCTION instead: it fetches the thread FIRST (a dead/404 thread stores NOTHING, no rollback
machinery needed), then registers the row (`thread_num` set + `subject_filter = str(thread_num)` sentinel so
pair-form lookups reach it through find_board_channel; a partial unique index allows one watch per board+
thread, series NULLs never collide), seeds its lifecycle row from the response's own `.title` + opener-post
timestamp (no listing entry exists for a watch), and freezes immediately if the thread reports `is_closed`.
Re-watching an existing thread reports its stored alias. Cross-kind pair collisions (a series whose filter
text equals a watched number on the same board) are clean per-spec ERRORs in BOTH directions, rejected
before any network work — the UNIQUE(board, subject_filter) backstop would reject the insert anyway.
Targets on view/summarize are KIND-ADDRESSED: `-m/--multi` takes stored SERIES aliases and
`-s/--single` takes watch specs (stored watch alias, 2ch thread URL or BOARD/THREAD-NUM); the two mix
freely and dedupe on channel id. Wrong-kind inputs are strict ConfigErrors naming the right flag in
BOTH directions before any output (`-m s_424242` → "target it with -s", `-s <series alias>` → "-m");
the pair form no longer addresses series here (pairs/URLs are watch territory), and bare `board view`
is a clean rc-2 naming both flags — argparse can't jointly require two optional flags, so the runtime
guard mirrors subscribe's. `update`/`subscriptions --remove` stay GENERIC (`-c`: alias or pair, either
kind reaches through the sentinel). `view [-M]` is the pure-DB sibling of Telegram's (unknown spec →
exit 2 before any output; file-only posts skipped but counted; NO author segment anywhere — 2ch hides
reliable authorship). Output is thread-grouped: one section per numbered thread ordered by OP-post
datetime (`--- Thread: <subject> (#<num>) ---` separators plain / `## ...` H2s with -M, bare `#<num>`
when no subject is cached), each chronological inside — threads never mixed. Resolvers: cli's
`_resolve_series_target`/`_resolve_watch_target` (generic `_resolve_board_row` keeps serving update/remove).
`update [-c SPEC]...` is the board sibling of Telegram's update: stored subscriptions only (default:
every one; an unknown spec is a clean exit-2 pointing at subscribe — never an implicit first sync);
per-pass failures print ERROR lines and continue with the others, exit 1 if anything failed.
`list --board CODE` is live thread discovery for ONE board — code validated `[a-z0-9_]+` before any
network work (exit 2), exactly one listing call, everything currently listed printed oldest-OP-first
(the namespace-wide ordering key, never the thread number) with subject, post count, system-local
OP/last-hit stamps and the thread's browser URL; repeated listing entries dedupe by num and an empty
listing prints an honest note. URLs derive display-time from board + number (`boards.thread_url`,
api2ch link model — nothing stored, so a mirror change can't stale it); this leaf touches no DB at
all, and `subscriptions` thread lines end with the same derived URL.
`summarize <time selectors> [-m SERIES-ALIAS]... [-s WATCH]... [--merged] [-f]` mirrors Telegram's
orchestration minus topics (same kind-addressed targets as view; NO targets = every stored subscription,
unchanged default): targets resolve in ONE pass (aliases never change, no deferred slots),
unknown ones are ERROR + exit-1 failures (never auto-subscribed), each subscription is synced once for
the whole selection while ANY selected period still lacks its file, a sync failure skips that series
rather than digesting stale data, and the skip-if-exists/`-f` gate uses `<alias>_<period>.md` under
out/<label>/ (or `<alias>_merged.md` at the out/ root with `--merged`). Prompt and tail are grouped
exactly like view (same OP-datetime section order) and the header states `- Threads in period: N`.
`subscriptions [--all] [--remove SPEC]...` lists subscriptions with post counts + freshness plus one
indented thread line per tracked thread under each alias (OP-time order; active only by default,
`--all` adds frozen ones marked `[inactive]`) and removes atomically (all specs validated first;
posts AND lifecycle rows cascade; written digests are never touched). Boards have no `login` counterpart (anonymous read
API), need no credentials, and `[telegram].proxy` never applies to board traffic. A board SPEC for
view/summarize/update/subscriptions is a stored alias or the BOARD/SUBJECT-FILTER pair — there are no topic slots.

## Architecture map

- `tgdigest/periods.py` — pure day-set period resolution (`resolve_periods(args) -> list[Period]`): every
  selector contributes calendar days to one deduped union; split mode returns daily Periods,
  `--merged` requires a contiguous selection and returns one Period whose label takes its natural
  form (date / ISO week / `YYYY-MM` month / `<start>_<end>` range) — which surface in headers/
  descriptions only: the rolling `_merged.md` name carries no period (rule 6); completeness rules
  are per
  selector; local timezone. No I/O; keep it that way (all logic takes an injectable `now`).
- `tgdigest/db.py` — SQLite schema + additive migrations (`_migrate` runs on every open; new columns must be added there, never by editing SCHEMA alone for existing DBs). Forum support lives here too: `posts.thread_id`/`posts.reply_to_msg_id`, a cached `topics` table (FK-cascaded to channels), and thread-filtered range queries. Sender attribution lives here as well: `posts.sender_id` (no FK — unresolvable senders must never orphan posts) and the global `users` cache (tg_id, username/first_name/last_name/title, fetched_at); `cache_senders` is INSERT-OR-IGNORE-only (never refreshes), `record_senders` overwrites-fresh with null-safe skip so its count means "newly stamped/healed". Spec aliases live here too: `channels.alias` + partial unique index `idx_channels_alias` (global uniqueness, NULLs never collide) and `topics.alias` + `idx_topics_alias ON topics(tg_id, alias)` (unique within one channel); accessors `channel_alias`/`set_channel_alias`/`topic_alias`/`topic_id_for_alias`/`set_topic_alias`, and `replace_topics` carries existing topic aliases across its DELETE+INSERT so enumeration never erases generated names (a vanished topic takes its alias with it). The second provider gets parallel additive tables, Telegram schema untouched: `board_channels` (id PK, board + subject_filter verbatim under UNIQUE(board, filter), alias TEXT NOT NULL UNIQUE carrying the subscribe-time slug, added_at/last_fetched_at) plus the watch support — a nullable `thread_num` column (additive migration; legacy DBs get it on open alongside partial unique index `idx_board_watch ON board_channels(board, thread_num) WHERE thread_num IS NOT NULL`: one watch per board+thread, series NULLs never collide). A WATCH row stores `subject_filter = str(thread_num)` as a sentinel so pair-form resolution (find_board_channel) reaches it through the same lookup; `add_board_subscription` takes an optional keyword-only `thread_num`, and every inventory query carries the column. `board_posts` (channel_id FK CASCADE, thread_num provenance, post_num board-wide = citation id AND watermark source, date ISO-UTC, text default '' for file-only posts, raw_json best-effort, UNIQUE(channel_id, post_num) so overlapping catch-up windows dedupe on insert). Watermarks still derive from posts alone (`board_thread_watermarks`: MAX(post_num) GROUP BY thread_num — no cursor column is ever stored); thread *lifecycle* state lives in `board_threads` (channel FK CASCADE, UNIQUE(channel_id, thread_num)): cached listing `subject`, OP-post `created_ts` — the view/digest ordering key, never the thread number — and an `active` flag decided purely by live-listing membership (listed ⇒ polled; vanished ⇒ frozen-but-digestible history; reappearing ⇒ reactivated). Legacy DBs backfill one optimistic active row per stored thread on open (`subject=''`, OP time = MIN(post date)) via INSERT OR IGNORE, so fetch-layer-adopted rows are never overwritten. Accessors: `adopt_board_thread`/`set_board_thread_active`/`list_board_threads`. `add_board_posts` returns exact inserted counts; range queries are half-open like Telegram's. Cross-provider alias uniqueness (board aliases vs channel aliases/usernames) CANNOT be a DB index spanning two tables — it is enforced in code at subscribe time (`boards._reserved_aliases`).
- `tgdigest/aliases.py` — channel & topic spec aliases (rule 15): `ALIAS_RE` (`[a-z0-9_]`, 2–40),
  `valid_alias`/`username_alias` (the deterministic username form, refused-not-mangled on odd
  input) and `fill_missing(store, settings=None, tg_ids=None)` — two passes: (1) deterministic
  whole-DB repair forcing every username'd channel to alias == its lowercase username, evicting
  any generated squatter first; (2) one batched LLM call (lazy `digest._chat`, stubbable in tests)
  naming username-less channels and topics from their titles. Candidates are validated in code and
  rejected against the reserved set (all stored usernames + existing/same-run-accepted channel
  aliases — **titles reserve nothing**; topic uniqueness is per-channel) — rejections warn on
  stderr and leave the entity NULL for a retry. Never raises: LLM failure lands in
  `FillReport.llm_error`; `settings=None` means deterministic-only (zero LLM calls). Steady state
  costs nothing — only NULLs are ever queued. `FillReport.channel_names` maps tg_id → alias
  assigned this run (display-only), and `alias_suffix()` is the shared stdout decoration so every
  surface can render username-less channels as `id <n> (<alias>)` / `tg<n> (<alias>)`.
- `tgdigest/fetch.py` — Telethon client with two download modes: window import (`fetch_channel`: newest `fetch_limit` posts, no bookmark) and uncapped catch-up (`update_channel`: everything above the stored `min_id` bookmark). Numeric specs are ambiguous in Telegram (Telethon reads a bare int as PeerUser only), so `resolve_channel` probes user → `PeerChannel` → `PeerChat` and normalize maps the external `-100…` supergroup form to its internal peer id; all failures are clean ConfigErrors. Freshness tracking via `last_fetched_at`. Forum extras: `parse_channel_topic`/`reject_topic_suffixes` (spec surface — the topic slot is a numeric id **or** an alias token), `enumerate_forum_topics` (paginated `GetForumTopicsRequest`; RPCError ⇒ not a forum, zero behavior change elsewhere), and `_stamp_threads` — thread attribution from reply chains resolved locally per batch + DB fallback (`post_links`), cached topic metadata via `replace_topics`. Reply links (`reply_to_msg_id`) are recorded on **every** channel (generic Telegram metadata feeding the `author → #target` rendering); only *thread* stamps are forum-gated, and `_stamp_threads` still no-ops its topic work for non-forums. Sender extras: every downloaded message is stamped with its `sender_id` (`record_senders`, heals legacy NULLs on window re-fetch) and unknown poster ids are resolved by `_resolve_senders` — batched `GetUsersRequest` (≤200 peers/RPC, lazy import), cache-miss-only queries, INSERT-OR-IGNORE results; a failing chunk warns on stderr, leaves the id uncached for retry, and never fails the download. Alias extras: both download modes end with `_fill_aliases` → scoped `aliases.fill_missing` (best-effort sibling of sender resolution — an unreachable LLM only warns, never sinks the download), reported as `FetchResult.aliases_filled` plus `alias_name` (this channel's own freshly assigned alias). Display: `_run_targets` labels numeric targets with their stored alias (`id <n> (<alias>)`; a never-stored channel's opener stays honestly bare) and result lines re-read the alias AFTER the worker, so a brand-new raw-id fetch shows its just-assigned name with `· aliases filled: <name>` — channel names only, topics skipped by design; username'd channels keep bare `@username` lines bit-for-bit.
- `tgdigest/boards.py` — 2ch board fetching via api2ch (lazy import, anonymous read API — no credentials, no proxy; `[telegram].proxy` is Telegram-only by rule 2). Specs: `parse_board_spec` splits at the first `/` (lowercased board code `[a-z0-9_]+`, subject verbatim), rejecting only structural garbage (missing separator/empty parts/bad board code/uncompilable regex) before any work — no thread-anchor syntax exists; a `#` in the filter is plain regex text. `parse_watch_spec` parses single-thread WATCH specs into `(board, thread_num)` from either form — a full 2ch URL (lazy `api2ch.links.parse_link`: current + historical mirrors recognized, an optional `#post` anchor accepted and DROPPED since the watch covers the whole thread; unparseable host ⇒ None ⇒ falls through) or BOARD/THREAD-NUM (`[1-9][0-9]*` — leading zeros/signs/non-digits rejected, never guessed); garbage is a clean ConfigError naming BOTH accepted forms before any work. Bare-code surfaces get `validate_board_code` (same shape check, clean ConfigError), and `thread_url(board, num)` derives browser URLs display-time via api2ch's ThreadLink model — never stored, works for never-fetched threads too. Aliases: `board_slug` derives `<board>_<sanitized-filter>` deterministically (`<board>_series` fallback for non-ASCII filters, 40-char cap, `_2`/`_3` collision suffixes against a taken set = stored channel aliases + canonical username forms + existing board aliases); no LLM fill pass — `aliases --fill` stays telegram-only. Sync: one subscription is ONE accumulating scope — every numbered thread matching the case-insensitive regex belongs to it, so перекат roll-overs need no machinery: `sync_board` lists (`threads(board)`, summaries deduped by num since listings repeat), adopts untracked matches ascending via full `thread(num)` fetches registering each in `board_threads` (cached subject + OP time from `ThreadSummary.timestamp`; `_summary_meta`), then reconciles tracked threads against the listing: still-listed ones refresh their cached metadata and poll via `posts_after(board, tnum, watermark)` passing the stored watermark AS-IS; vanished ones are deactivated (`set_board_thread_active`, never polled again — absence is the freeze signal); reappearing frozen threads reactivate + resume at their stored watermark. A tracked thread without a derivable watermark (all-stray first fetch) tops up via a full `thread()` fetch instead of polling None. The result reports `deactivated`/`reactivated` nums for narration — the cursor is inclusive and per-thread scoping isn't promised, so every post is attributed defensively by `parent_id == owning thread num` (`_post_items`: foreign/stray posts skipped, boundary re-delivery dedupes on insert) — text '' for file-only posts (stored/counted, never prompted: rule 7's board analog), raw_json best-effort None. Dead threads surface as Api2chHTTPError(404)/upstream -3/-31 → warn-and-skip so one vanished rollover can't sink the run; everything else propagates (tolerance is reserved for genuine absence). `last_fetched_at` stamps even on no-op passes. WATCHES dispatch away from all of that: `sync_board` checks `row["thread_num"]` first and routes to `_sync_watch` — NO listing reconciliation at all (a watched thread may legitimately never appear in a top-of-board listing, so membership signals would freeze it wrongly): poll `posts_after(board, num, watermark)` passing the stored watermark AS-IS (inclusive cursor + insert-dedupe handle boundary re-delivery), adopt a missing lifecycle row optimistically, and treat death signals as TERMINAL — warn on stderr + `set_board_thread_active(False)`, history stays digestible, later passes do zero network work for it but still stamp freshness; closed/frozen watches short-circuit the same way. `_watch_meta(resp, num)` seeds the lifecycle row from the full-thread response itself (`.title` as subject, opener-post timestamp = the post whose `num == thread_num`, first post as fallback) because no listing entry exists for a watch. `subscribe_boards(client, store, specs, *, watch_specs=None)` = parse-all-first across BOTH kinds (one bad spec of either kind → exit 2, nothing subscribed), idempotent skip of existing pairs AND re-watches (stored alias reported, zero network), deterministic slug assignment off the same taken set, series first-sync-or-rollback per spec (a failed pass removes its row so `subscribe` stays retryable), zero-match stores + warns, ERROR lines continue past failures. Watch adds are fetch-first: `client.thread(board, num)` BEFORE any insert — a dead/404 thread stores NOTHING (retryable by construction, no rollback machinery) with an ERROR line; success registers the row (`thread_num` + str(num) sentinel filter), stores posts, seeds the lifecycle via `_watch_meta`, and freezes immediately when the response reports `is_closed` (warning on stderr). Cross-kind pair collisions are clean per-spec ERRORs in both directions before any fetch: a series whose filter text equals a watched number (or vice versa) hits UNIQUE(board, subject_filter) anyway — the code check just makes the message honest. Client lifecycle (`create_board_client`, close) lives in the CLI — `_board_subscribe_async` for subscribe and `_board_sync_phase` for update + summarize's catch-up (both await `close()` in finally, lazy factory with an ImportError→ConfigError hint) — keeping boards.py injectable for tests. `sync_board` is reused verbatim by every call path: a subscription synced during update/summarize adopts roll-overs and polls watermarks exactly like subscribe's first pass.
- `tgdigest/digest.py` — LLM call + Markdown output: system prompt is built per run by `_summarize_system_prompt(language)` — base rules plus one language directive from `[digest].language` (`auto` default → match the majority language of the posts; explicit name like `"russian"` → translate everything into it, capitalized on embed, stored value untouched). Header (gains `- Topic:` for topic-scoped runs, `- Topics in period:` for whole-channel forum runs), summary body passed through **verbatim as the model wrote it** except `#<id>` mention linkification (`_md_links` — every citation becomes an in-file anchor `[#42](#42)`; no external URLs ever, rule 9), and an always-appended `## Posts (<N>)` section — **every** text post of the period, rendered by `posts_markdown` (the same renderer `_cmd_view -M` prints: bare-`### <id>` heading + italic author·reply·timestamp line; topic-grouped H2 sections on forum-shaped whole-channel runs). One pass per scope per period. Prompt post lines carry the author as `[#id | label(<tg id>) | timestamp]` via the shared `author_label` helper (username > full name > channel title > `unknown(<id>)`; NULL sender_id omits the segment; a stored reply adds `→ #<target>` after the author — markdown surfaces wrap the target in an anchor link (rule 9)) — same helper feeds the tail/`-M` italics and `view`. Topic-root chains are hidden at render time (`_display_reply`: a post whose `reply_to_msg_id == thread_id` is Telegram's bookkeeping link to its own topic, not a reply — no arrow on any surface; storage untouched). Whole-channel runs on forum-shaped rows group the prompt through `forum_sections` (shared with `_cmd_view`: stamp-driven, NULL bucket first, topics ordered by earliest post, titles from the cached `topics` table with `#<tid>` fallback); the system prompt tells the model to keep threads distinct plus a substance-over-labels rule (bullets carry key facts/claims in tight sentences — gist without opening any citation). Plain channels and topic-scoped runs stay flat/unchanged. Topic digests filter rows by `thread_id`; output files follow the alias contract (rule 9/15) — `<channel_alias>[_t<topic_alias>]_<period>.md` inside `out/<period.label>/` for daily digests (the writer mkdirs that path's parent; `_merged.md` stays flat at the out/ root), with bare-username/tg<id> and `_t<topicid>` fallbacks, resolved from DB state at write time; citations/headings work verbatim inside them (ids are group-wide unique). Progress output is stdout-only and flushed: `[scope]` lines for no-posts/textless periods, the pre-LLM `N text post(s) — generating digest ...`, and the written path; the `- Generated:` header stamp renders system-local like every other timestamp surface. `output_path()` exposes the alias-contract filename publicly for the CLI's skip gate; whose `merged=True` resolves the rolling `_merged.md` name shared by writer and gate for
`--merged` scopes; `_collapse_blank_lines` normalizes post bodies render-time (interior blank lines drop everywhere: prompt, plain view, `-M`, tails — storage untouched). The language directive is shared via `_language_rule(language, subject=...)`: Telegram keeps the default `"channel's"` wording byte-identical while boards embed `"thread series'"`. Board sibling writer: `BOARD_SUMMARIZE_SYSTEM_PROMPT` (same writing/substance/citation rules; posts are ONE continuing conversation across roll-overs and carry NO author field — 2ch exposes no reliable authorship, never invent speakers; grouped runs also carry the keep-each-thread-distinct rule), `_board_posts_user_content` (alias header + per-thread sections sharing view's structure, each chronological `[#post_id | timestamp]` lines — the renderers' sender/reply key-presence guards drop the author segment with zero renderer surgery since `board_post_rows` shapes stored rows as `{message_id: post_num, thread_num, date, text}`), and `summarize_board(settings, store, row, period, *, merged)` reusing `_chat` verbatim — the summary body keeps plain mention linkification (`_md_links`) while its tail renders through `posts_markdown(..., linkify=_board_md_links)`, so 2ch `>>` reply refs become `>>[#<id>](#<id>)` anchors in markdown surfaces only (rule 9); header stats count file-only posts in the range but prompt only text ones (rule 7's board analog) and gain `- Threads in period: N`. The scope line is kind-aware: series rows keep `- Board series: … threads matching <filter>`, watch rows (`thread_num` set) print `- Board thread: watched 2ch /<board>/<num>` instead — everything else (grouping, tails, gate, filename contract `<alias>_<period>.md`) is reused verbatim because a watch's alias already encodes board+number. Empty/textless periods print a message and return None. The shared section builder is `board_sections(rows, meta)`: groups shaped rows by thread number ordered by OP datetime (registry `created_ts`; bare-`#<num>` fallback for uncached subjects; defensive first-post-date ordering when a lifecycle row is missing) — view and digest surfaces both use it so they can never disagree; `posts_markdown` grew a `section_heading` parameter whose default keeps Telegram forum output byte-identical while boards pass `""` (their labels already carry the word "Thread:"). `board_output_path(settings, alias, period, *, merged)` is the gate/writer name source: `<alias>_<period.label>.md` under out/<label>/, `<alias>_merged.md` at the out/ root — no fallback chain, board aliases are non-NULL deterministic slugs (rule 15's board form).
- `tgdigest/cli.py` — argparse wiring, provider dispatch (`_run_telegram` / `_run_board`; the board namespace carries subscribe/update/list/view/summarize/subscriptions — `_cmd_board_list` + `_print_board_listing` (live discovery: one listing call, oldest-OP-first table with display-time URLs, validate-before-network exit 2) and `_cmd_board_view` (pure-DB sibling of Telegram's view via `digest.board_post_rows`, thread-grouped through `digest.board_sections`), `_cmd_board_subscriptions` (per-thread listing with `--all` freeze markers + atomic `--remove` cascading posts AND lifecycle rows; the retired `channels` name stays reserved — argparse rejects it) and `update`'s dispatch, which reuses `_board_sync_phase` for stored-only catch-up (unknown spec → exit 2 before any client is created), plus `_run_board_summarize`: targets resolve in ONE pass through the kind-addressed resolvers (`_resolve_series_target` for `-m`, `_resolve_watch_target` for `-s`; wrong-kind/garbage → ConfigError exit 2 before any work, unknown spec → ERROR + counted failure; no targets = every stored row), the skip gate consults `digest.board_output_path` so gate and writer never disagree, `_board_sync_phase` catch-up queues a subscription only while SOME selected period still lacks its file (one pass for the whole selection, per-row failures print ERROR lines and exclude it from `synced`, un-syncable rows are skipped at digest time rather than digested stale), Done line counts written/skipped/errors), `_print_period_opener` shared by both namespaces' summarize openers, `_run_summarize` orchestration (loops a multi-day selection chronologically, skipping each
period's scopes whose digest file exists unless `-f` — via the shared `digest.output_path`, so gate and writer can never disagree on names — then catch up the remaining targets once per channel for the whole selection and digest;
targets dedupe on `(tg_id, topic)` for every period; under `--merged` gate and writer share the
fixed `_merged.md` name instead of a period label), `_cmd_topics`, `_cmd_aliases`/`_print_alias_listing`, composite-spec parsing in view/summarize. Channel specs resolve through `_snapshot`/`_resolve_row` — id map first, then username, then the alias map (rule 15); anything handed to Telethon live (`update`, `topics`, summarize's refresh phase) is rewritten to stored usernames/ids, since aliases are a database-side spec surface only. Topic slots resolve after any refresh re-snapshot, so topics enumerated — and aliased — by this very run's catch-up are reachable in the same invocation; view treats an unknown topic alias as a clean exit-2 error before any output, summarize skips it like an unknown channel (exit 1). `_cmd_view` groups forum-shaped whole-channel output by thread stamp via `digest.forum_sections` ("No topic" first, topics by earliest post; plain `--- Topic: ... ---` separators / `-M` H2 headings). Username-less channels show their stored alias next to numeric ids on every stdout label (`aliases.alias_suffix`: view/remove headers `tg<n> (<alias>)`, topics listing `<title> (<id>) (<alias>)`) — digest scope labels stay title-first, so a bare `tg<id>` scope can never have an alias (rule 15), and unknown specs stay numeric.
- `tgdigest/config.py` — XDG-aware discovery (`--config` > `$TGDIGEST_CONFIG` > ./config.toml project-local > ~/.config/tgdigest/config.toml); credentials file ([paths].credentials, default ~/.config/tgdigest/credentials.toml) with TGDIGEST_API_ID/HASH env overrides — api_id/api_hash never live in the config (leftovers are a migration error); db/session default to ~/.local/share/tgdigest/. Proxy parsing. Telegram-only concerns.

## Hard rules — do not break these

These were deliberate design decisions; changing any of them is a product decision, not a refactor.

1. **User session, never the Bot API.** The whole point is reading channels the user doesn't own. Do not add bot-based fetching.
2. **Proxy applies to Telegram traffic only** — never route llama.cpp calls through it.
3. **No client-side response truncation.** `max_tokens <= 0` means omit the parameter entirely (server generates until done). Never chunk/map-reduce prompts; the user runs a ~250k-context server. If the server itself truncates (`finish_reason == "length"`), warn on stderr — don't silently cope.
4. **Periods are local-timezone half-open windows** `[start_local, end_local)` of aware midnights, converted to UTC only for DB queries. Never store or compare naive datetimes; never assume UTC is "local".
5. **Weeks and months must be complete.** An in-progress or future ISO week (or calendar month) is an
error naming its completion date — never a partial digest. `--week` strictly requires the year
(`2026-W50`); bare numbers are rejected with guidance, never guessed against "the current year";
`--month YYYY-MM` mirrors both rules (a bare month number gets the same year-required guidance).
Plain days stay permissive: today may be selected, exactly like `--today` always was.
6. **At least one time selector; selectors compose.** `summarize` must never guess a default window,
but every selector now *adds days* to one union (overlaps dedupe) instead of fighting over
exclusivity — `--yesterday --last-days 7` is simply the last 7 complete days. Default granularity
is per-day (one digest per selected day); `--merged` collapses the selection into ONE rolling
digest per scope — `<channel_alias>[_t<topic>]_merged.md`, a fixed artifact with no date in the
name, governed by exactly the same skip-if-exists/`-f` contract as daily files (rule 9). The
selection must be contiguous (a gap is a clean error, never a silently widened window); which
window it covers is stated in its header.
7. **Textless posts stay in SQLite but never reach the LLM prompt.** Media-only posts are stored (they count in headers) but filtered before prompting.
8. **Two download modes with distinct contracts — don't blur them.** `fetch` = *window*: always the newest N posts (`--limit`, else `[digest].fetch_limit`; 0 = unlimited) regardless of stored state; it's how channels get added, and re-runs are idempotent upserts. `update` = *catch-up*: everything newer than a channel's bookmark, uncapped, **stored channels only** — an unknown spec is a clean error pointing at `telegram fetch -c`, never an implicit full-history pull. Summarize **catches up everything it digests**: a scope whose output file already exists is skipped outright — no fetch, no LLM call — unless `-f`/`--force` asks for regeneration (an existing digest is a user artifact; rule 9). Every remaining resolved known target gets an uncapped catch-up (never a window import), once per
channel for the whole multi-day selection, before its digests are built, and the run narrates itself on stdout (`Period:`/`Periods:` opener, `Catching up …` phase lines from the fetch layer, then a flushed pre-LLM `[scope] N text post(s) — generating digest ...` line so long model calls are never silent); a target whose refresh fails is skipped with an error and its stored data is left undigested. Unknown specs are still never auto-imported (clean hint → `telegram fetch -c`). The completeness invariant is what makes the blanket catch-up cheap to trust: ids are monotonic, so one successful *catch-up* at/after a period's end ⇒ that period complete — scoped by import depth (a channel's history starts at its first fetch window; full backfill = `telegram fetch --limit 0` or remove + re-fetch). Don't weaken any of this (window stays an explicit import op; catch-ups are never capped).
9. **Deterministic, idempotent output.** `out/<period>/<channel>_YYYY-MM-DD.md` for days — one subdirectory per period label
(split-mode labels are plain dates, so this reads as a folder per day; filenames keep their period suffix so they stay
meaningful when copied out of the folder) — plus the rolling `<channel_alias>[_t<topic>]_merged.md` under `--merged`, which stays at the
`out/` root (a rolling artifact has no date and therefore no day folder; fixed name, refreshed only via `-f`, window stated in its header,
rule 6), written once
per period + scope — later runs skip that day's scope whose file already exists (no fetch, no LLM call) and only `-f` regenerates/overwrites it — `<channel>` is the stored alias when one exists (rule 15; username'd channels carry their username as alias), falling back to bare-username/tg<id> exactly as before, and topic-scoped runs insert a `_t<topic_alias>` infix (`_t<topicid>` for topics without an alias) so two topics of one channel never collide (rules 13/15). File parts resolve from DB state at write time; old files linger as user artifacts when naming changes. The file contents depend only on period + DB state: header stats, the summary body **verbatim as the model wrote it** except `#<id>` mention linkification (see below), and — always, regardless of citations — a `## Posts (<N>)` tail holding **every** text post of the period in `view -M` shape (`posts_markdown`, shared with `_cmd_view`: bare-`### <id>` heading + italic author·reply·timestamp line each — author omitted for legacy NULL-sender rows; topic-grouped H2 sections on forum-shaped whole-channel runs, oldest-first order within groups). Post bodies render with interior empty/whitespace-only lines removed (`_collapse_blank_lines`, shared by `post_line` and `_markdown_block`, so prompt, plain view, `-M` and tails agree; storage keeps the original text — this is render-time only). **Markdown surfaces linkify mention refs**: `digest._md_links` turns bare `#<id>` tokens into clickable in-file anchors `[#<id>](#<id>)` pointing at each post's own `### <id>` heading — applied to the digest summary body, the appended posts tail and `view -M`. Bracket-form refs `[#42]` collapse to exactly that one link (no nested brackets), grouped citations link per token, URL fragments (`page#123`) are guarded by a lookbehind, and topic section labels (`## Topic: … (#501)`) plus the bare headings stay bare — those are topic ids/structure, not message mentions. Ungated by design: out-of-period/invented/media-only refs become inert anchors rather than staying bare (resolution is viewer-dependent; local previews slug numeric headings plainly). **Board markdown surfaces additionally wrap 2ch reply refs**: `digest._board_md_links` turns `>><post id>` into `>>[#<id>](#<id>)` — one combined single pass with the mention alternatives so generated brackets never nest; it runs only on board `-M` view and digest tails (via `posts_markdown`'s `linkify` hook, defaulting to `_md_links` so Telegram stays byte-identical), while board summary bodies, prompts and plain view keep refs raw. Prompt lines and plain `view` never carry link syntax; storage untouched; no external URLs are ever generated — never ask the LLM to write them. Username-less channels work identically. Re-runs with different model output still yield identical tails — determinism has no citation-dependent caveat at all (linkification is a deterministic transform). Empty period → message, no file, exit 0.
10. **Errors are clean, never tracebacks.** Config/network/period problems surface as `error: ...` on stderr with exit code 2 (`ConfigError`, `ConnectionFailedError`, `PeriodError`). Per-channel failures during summarize skip that channel and continue others (exit 1 if anything failed).
11. **Secrets never get committed and stay owner-only.** Config discovery is `--config` > `$TGDIGEST_CONFIG` > `./config.toml` (project-local override) > `~/.config/tgdigest/config.toml` (XDG default); the config file carries no credentials — api_id/api_hash live in a separate credentials file (`[paths].credentials`, default `~/.config/tgdigest/credentials.toml`; group/world-readable perms warn on stderr, we never chmod the user's own file) with `TGDIGEST_API_ID` / `TGDIGEST_API_HASH` env overrides (env wins). Leftover `[telegram].api_id/api_hash` in the config is a migration error, not a silent fallback. State defaults to `~/.local/share/tgdigest/`: the session file gets chmod 600 enforced at client creation/auth and the DB opens owner-only (both dirs created on demand). Gitignore (`config.toml`, `tgdigest.session*`, `tgdigest.db*`, `out/`) keeps repo-local copies uncommittable — never print live config or credential contents in output or logs.
12. **Channel removal is atomic and cascade-backed**: `channels --remove SPEC` validates *all* specs before deleting anything (one unknown spec → exit 2, zero removals); deletion relies on the posts FK cascade (`Store.remove_channel`). Never delete files in `out/` as part of removal — written digests are user artifacts.
13. **Forum topics are stamped automatically and scoped by numeric topic id.** Detection is the entity's `.forum` flag; a `GetForumTopicsRequest` RPCError means "plain channel" ⇒ zero behavior change there (bit-for-bit). Thread attribution resolves reply chains *locally* (current batch first, then stored `reply_to_msg_id`/`thread_id` via `post_links`) — never per-topic RPC scans. The anchor is `ForumTopic.id`, **not** its top message id (`iter_messages(ent, reply_to=<topic_id>)` works; anchoring on top_message gives RPCError 400 TOPIC_ID_INVALID). There is deliberately no `chan/general` pseudo-spec: the NULL-thread bucket appears only in whole-channel view/digest, as its own leading "No topic" section. Whole-channel view/digest of forum-shaped data (stored posts carry thread stamps) is **topic-grouped** — one section per topic ordered by earliest post, titles from the cached `topics` table with `#<tid>` fallback — and the prompt tells the model to keep threads distinct; no hint is printed anymore. Grouping is stamp-driven and pure-DB: non-forum channels get bit-for-bit flat output everywhere. Topic-suffixed specs exist for `view`/`summarize` only — channel-level commands reject them cleanly (rule 10's exit-2 style). Persisted semantics: `reply_to_msg_id` always overwritten fresh, `thread_id` COALESCE-additive only (a run that can't resolve a chain never erases an earlier stamp); `thread_id` has **no FK** to `topics` — deleted topics must not orphan stored posts. Closed topics keep their history and stay digestible.
14. **Sender attribution is cache-once, stale-by-design, best-effort.** Every downloaded message gets its poster's peer id stamped (`posts.sender_id`, overwrite-fresh; window re-fetches heal legacy NULLs); identities are resolved only for ids missing from the global `users` table via batched `GetUsersRequest` (≤200 peers/RPC) and inserted INSERT-OR-IGNORE — **never refreshed**, so renames/deletions on Telegram's side are accepted staleness that keeps repeat fetches at zero extra RPCs. Label priority: username > full name > channel/chat title > `unknown(<id>)`; a NULL `sender_id` (legacy row) omits the author segment everywhere (prompt line, posts-tail/`-M` italic, plain view). Reply attribution rides on it: a stored `reply_to_msg_id` renders as bare `author → #<target>` in prompt lines and plain view, while markdown surfaces (`-M`, digest tail) wrap the target as an anchor link (`→ [#<target>](#<target>)` — rule 9); forum thread-root chains (`reply_to_msg_id == thread_id`) are hidden at render time since that link is Telegram's bookkeeping to the topic itself, not a reply; legacy rows without an author drop it too. Deleted accounts just show whatever name was resolved ("Deleted Account" flows through the generic path — no special marker). Channel-as-sender (broadcast channels) is displayed like any author and never suppressed; the system prompt tells the model not to over-read it. Resolution failure warns on stderr, leaves ids uncached for next-run retry, and must never sink the download. No FK from `posts.sender_id` → `users`: deleted/unresolvable senders must never orphan posts (same rationale as thread_id).
15. **Spec aliases are short lowercase tokens, username-authoritative, LLM-generated only where deterministic naming is impossible.** An alias is `[a-z0-9_]`, 2–40 chars, stored in `channels.alias` (globally unique — partial index) or `topics.alias` (unique within its channel). A channel with a Telegram username **always** carries its lowercased username as alias; that is authoritative and deterministic — generated aliases yield to it: a squatter holding such a string is evicted to NULL and regenerated on the next fill pass. Username-less channels and topics get concise English names from their titles via ONE batched LLM call (`aliases.fill_missing`, reusing `digest._chat`); candidates are validated in code (never trusted raw) and rejected only against reserved tokens — any stored username (an alias equal to a handle would be shadowed by it in spec resolution) or an existing / same-run-accepted channel alias; **titles reserve nothing**, so an entity can take its own title's obvious lowercase form. Rejection leaves the entity NULL with a stderr warning naming what holds the token, retryable by re-running `--fill`. The generation prompt carries that taken-name context itself — every stored username and channel alias plus each pending channel's in-use topic aliases — with the uniqueness rules stated in the system prompt (channel aliases globally unique; topic aliases exclusive within their own channel only, cross-channel reuse allowed), so proposals avoid collisions up front; code-side validation remains the backstop. Fill is additive repair: it never renames what already works. Aliases resolve everywhere specs are accepted (`-c <alias>`, `CHANNEL/TOPIC_ALIAS` in view/summarize), after numeric-id and username forms — every existing spec keeps working bit-for-bit; aliases are a database-side surface only (live Telethon calls always get stored usernames/ids). Digest filenames use them (rule 9); headers/display labels stay username/title-based. Auto-population hooks into both download modes best-effort: an unreachable LLM warns on stderr and never sinks the download (same contract as sender resolution), steady state costs zero extra calls since only NULLs are queued. `aliases --fill` with scope validates ALL specs before any work (one unknown → exit 2, nothing filled); its LLM failure is a clean exit-2 error after listing current state. Entities without titles can never be named — they stay NULL until a title exists. Display contract: every human-facing surface appends the stored alias next to numeric ids for username-less channels (`id <n> (alias)` / `tg<n> (alias)`, via the shared `aliases.alias_suffix`), so progress output and headers never need a DB lookup; `@username` lines stay bare (the username IS the alias); fetch/update result lines name what the run just assigned (`· aliases filled: <name>` — channel names only, topics skipped); unknown specs stay numeric because no alias can exist for them.

## Conventions

- Python 3.14 dev venv; `requires-python >= 3.11` is the declared floor (api2ch declares 3.11+) — stdlib-first beyond that (no extra deps without strong reason). Type hints throughout; `from __future__ import annotations` at module top.
- **Version lives exactly once**: `tgdigest.__version__` in `tgdigest/__init__.py`; `pyproject.toml` declares it dynamic (`[tool.setuptools.dynamic] version = {attr = ...}`) and must never hardcode a number — the smoke suite's packaging guard fails if one creeps back. Bump `__init__.py` only: `tgdigest --version` is current immediately; `pip install -e .` refreshes installed dist metadata whenever you care. **Semver policy (bumped by the agent, no separate ask)**: every feature adds a minor bump (`0.24.0` → `0.25.0`), every bugfix a patch bump — same commit or immediately after it lands.
- Lazy imports for heavy/optional deps (telethon, openai, api2ch) inside functions — keeps startup fast and unit-testable paths dependency-free.
- DB migrations are additive and idempotent (`CREATE INDEX IF NOT EXISTS`, `PRAGMA table_info` checks in `_migrate`). Orphaned old tables (e.g. legacy `digest_state`) are left harmless — don't delete user data as a side effect of a refactor.
- **UTC lives in the DB only; every user-facing timestamp renders system-local** — channels-table
  columns via `cli._fmt_ts`, digest post stamps and the `- Generated:` header line alike. Never print a
  raw stored value (one UTC leak once made a correct behavior look broken).
- User-facing strings: terse, actionable, mention the fix ("is your proxy ... running?", "the year is required, e.g. --week 2026-W50").

## Testing

The end-to-end smoke harness lives in-repo at `tests/smoke.py`; run it with
`.venv/bin/python tests/smoke.py` from the repo root. It is self-contained and offline:
it creates its own fresh scratch dir (auto-removed on exit), writes a minimal throwaway
`config.toml` into it with every `[paths]` key pinned inside the scratch dir and Telegram
credentials supplied via env vars (the real home is never read or written), chdirs there, and
stubs all network/LLM access — no pytest needed, plain asserts throughout. Coverage:
day-set selection semantics (union + dedupe across selectors, zero-selector rejection), day/week/
month boundaries incl. year-edge weeks and the January roll-back of `--last-month`, completeness
rejections for weeks *and* months (`--month` mirrors `--week`: in-progress/future rejected naming
the end date, bare numbers get year-required guidance), `--last-days` expansion ending yesterday +
cap validation, `--from/--to` pair/order/future/span-cap guards, merged-mode labels (natural
ISO-week/month forms vs the `<start>_<end>` range) and contiguity-gap rejection,
range-query boundaries (start inclusive / end exclusive), legacy-schema migration,
single-pass digest + overwrite idempotency (incl. a wording pin keeping the substance-over-labels prompt rule from silently vanishing), summarizer output-language pins (`[digest].language` parse — blank falls back to `auto`, non-string is a clean ConfigError; stub-captured system prompts prove auto appends the majority-language rule to the untouched base while an explicit name swaps in the capitalized translation rule), always-appended posts tail (every period post in the
file regardless of citations — uncited ones included now; citation-independent determinism pinned by
comparing tails across different stubbed model outputs; summary body passes through with mention linkification — paren/bracket/grouped/invented refs pinned to their anchor forms, bracket collapse without nesting, URL-fragment guard units, bare headings + topic labels stay unlinked, username-less channels work with plain `### <id>` headings and zero external URLs),
textless-post skipping, proxy parsing, config discovery order (cwd project-local beats the XDG
default; missing-everywhere / bad --config / bad $TGDIGEST_CONFIG errors name their candidates),
credentials-file loading with env-var precedence + world-readable warning + leftover-[telegram]
api_id/api_hash migration error, owner-only session/DB hardening under a fake XDG home,
unreachable-LLM/proxy error paths, LLM request shape (`max_tokens` omission), CLI
end-to-end flows (provider namespaces pinned — every command nested under `telegram` and the bare
legacy forms rejected with argparse exit 2; always-on catch-up with stdout progress pins — Period line / phase lines /
pre-LLM digest line, default-skip of existing digest files (no fetch/LLM, file untouched) + `-f` overwrite
regeneration + mixed run fetching only the digested targets, multi-day split runs (one catch-up
for the whole window, network-free backfill re-run over existing files) and the `--merged` rolling
`<chan>_merged.md` artifact (fixed name at the out/ root, skip-if-exists + `-f` refresh; per-period
day-folder layout pinned for daily digests — parent dir == out/<label>, gate recognizes nested files), unrefreshable-channel skip, dead fetch phase
leaves stored posts undigested,
channel removal atomicity, the alias-keyed channels listing — token column without TITLE,
@username/tg<id> fallbacks for unfilled rows, one-line fill-hint footer), and download-mode semantics with a fake Telethon client
(window fetch → `min_id=0` unbounded + exact limit; catch-up → `min_id=bookmark`, `limit=None`;
`--limit 0` → unlimited; unknown channel in update → clean error), spec resolution (numeric peer probing user/channel/chat, `-100…` external ids, DM rejection, no-entity errors without Telethon dumps), view output/pipe
safety (oldest-first, inter-post blank-line separators + interior-blank-line collapsing pinned across plain view / -M / digest tail / prompt, media-only skip note, `-M` mode's bare `### <id>` headings
with verbatim passthrough and no separators but linkified reply anchors, spec dedupe, validate-all-first,
`| head` on a large channel exits cleanly — BrokenPipeError is swallowed), and forum-topic
support (composite-spec parsing incl. t.me URL non-collision and `/topic` garbage rejection;
suffix rejection on fetch/update/topics/channels --remove → exit 2 before any network work;
legacy-DB migration of the thread columns; fake-Telethon topic enumeration + reply-chain stamping
with DB-fallback resolution; two topics in one period → two `_t<id>` files with zero
cross-contamination and no shared citations; NULL-thread posts excluded from topic digests but
included whole-channel; whole-channel forum view/digest are topic-grouped ("No topic" first, topics by earliest post — pinned section order in both surfaces); `topics` command
validates stored-only then caches titles + post counts), and sender attribution (stamp/heal/no-op
counts via `record_senders`; cache-once — INSERT-OR-IGNORE never refreshes, re-fetch = zero extra
GetUsers RPCs, partial queries hit only missing ids, >200-id chunking, shared sender across two
chats resolved once globally; resolution failure warns on stderr, stays uncached, retries next run;
label pins incl. username/full-name/title/`unknown(<id>)`/"Deleted Account"/NULL-omission; digest
prompt + posts-tail and view plain/-M author shapes for stamped/unresolved/legacy rows; reply
attribution (bare `author → #target` in prompt/plain view vs anchor links on `-M`/markdown surfaces, topic-root chains hidden via
`reply_to_msg_id == thread_id`, orphan targets linkified as inert anchors by design, NULL-sender rows drop it, non-forum channels record replies but
never thread stamps); legacy-DB migration of `posts.sender_id`). Alias coverage: charset/length
pins and username→alias sanitization; legacy-DB migration of both alias columns + partial unique
indexes (channel-global vs topic-within-channel uniqueness enforced at the storage layer);
`fill_missing` on isolated fresh DBs — one batched LLM call with `<key>\t<title>` prompt lines,
username==alias eviction priority (generated squatter cleared for its username owner), reservation
rejections naming their holder (username/alias duplicates, charset garbage, same-run topic dupes)
warning to stderr and staying NULL, own-title candidates accepted without a warning (titles never
reserve — the self-title collision regression stays pinned), prompt carries taken-name context
(usernames/aliases + per-channel topic lists) with uniqueness rules, cross-channel topic alias reuse
accepted at generation time while an intra-channel dupe is rejected naming its holder; scoped generation with whole-DB deterministic repair, `llm_error`
contract, alias survival across `replace_topics`; resolver precedence (numeric → username →
alias) + eviction after fill; view via bare/composite aliases incl. unknown-topic-alias exit 2
before any output; digest filename shapes (`<channel_alias>[_t<topic_alias>]_<period>.md` with
bare-username/`tg<id>`/`_t<topicid>` fallbacks) and CLI composite summarize + lenient
unknown-alias skip (exit 1); `aliases` CLI listing, scoped `--fill`, validate-all-first,
suffix rejection, llm_error exit 2; fetch-hook best-effort contract — broken LLM warns but the
download stays intact, deterministic username alias lands anyway, steady state = zero extra calls;
alias-next-to-id stdout pins (bare opener + named result line with `· aliases filled:` name for a
raw-id fetch of a new channel, alias on both lines of a stored update, view/remove/topics headers
carrying it, `@username` surfaces bit-for-bit unchanged and segment-free). 2ch board coverage: storage
backstops (UNIQUE spec pair + UNIQUE alias, INSERT-OR-IGNORE dedupe counts = exact inserts), derived
watermarks across two threads of one series, half-open ranges ordered by post_num ACROSS threads,
LEFT-JOIN listing zeros for never-fetched subs, FK-cascade removal honesty, legacy-DB table creation;
thread lifecycle registry (adopt/deactivate/reactivate upserts with the empty-subject cache guard,
OP-time ordering beating thread numbers as the sort key, legacy-DB backfill seeding one optimistic row
per stored thread with idempotent reopen); and the hermetic fetch layer (fake async api2ch client —
zero network): spec parsing rejections (missing separator/empty parts/bad board code/uncompilable
regex; a literal `#` is ordinary regex text — no per-thread anchoring syntax exists anymore, escaped
`\#` filters pass), first-`/` split keeping slashes+spaces in titles, deterministic slugs (`_series`
fallback for non-ASCII, `_2`/`_3` collision order) with cross-provider reservations (channel alias +
canonical username form squatting the base forces a suffix), foreign-parent_id attribution skip on both
fetch paths, raw_json best-effort None on serialization failure, listing dedupe + ascending adoption
regardless of listing order, watermark-as-is `posts_after` call shapes with boundary re-delivery
deduping on insert, lifecycle churn (vanish ⇒ frozen with zero further polls, reappear ⇒ resumed at the
stored watermark, a title drifting away from the filter keeps polling), dead-thread warn-and-skip (real
`Api2chUpstreamError(code=-31)` / `Api2chHTTPError(code=404)`) vs strict propagation of everything else
(500 surfaces), no-op pass still stamps freshness; subscribe flows on fresh DBs — validate-all-first
with zero storage/network, zero-match warn-and-store, idempotent re-subscribe skip with unchanged call
log, failed first sync rolled back (retryable) while other specs continue, intra-run duplicate specs
collapsing; CLI namespace end-to-end (boardcfg pinning its own paths): argparse exit-2 guards on the
bare namespace, view-without-specs AND the retired `channels` leaf, subscribe success path (Done line,
adopted/post counts, rows visible to a fresh reader, client `close()` awaited), failure path (exit 1,
ERROR line, rollback, honest Done count) — stub factory restored in finally every time; `update`
end-to-end on a seeded series (freeze/resume narration with exact call shapes, resume at the frozen
watermark, alias+pair spec dedupe into one pass, empty-DB honest note with zero client creation,
unknown-spec exit 2 before any network work); `subscriptions` listing pins (alias header rows + OP-time
indented thread lines, active-only default hiding frozen threads, `--all` markers with bare-number
fallback for uncached subjects) and atomic removal through it (posts AND lifecycle rows cascade; only
that subscription's data goes; written digests survive removal as user artifacts). Board digest
integration end-to-end: kind-addressed targets — `-m` series aliases / `-s` watch specs (alias, pair AND
URL forms resolving to the same row), bare `board view` rc-2 naming both flags (runtime guard, not
argparse), wrong-kind pins in BOTH directions (`-m <watch>` → names -s, `-s <series alias>` → names -m),
pair syntax under `-m` is guidance exit 2; `view` plain/-M rendering thread-grouped (`--- Thread: <subject> (#<num>) ---`
separators / H2 headings in OP-datetime order regardless of thread numbers, bare-`#<num>` labels on a
subject-less seed, frozen threads' history still visible, file-only posts skipped but counted and never
opening empty sections, two-segment no-author entries, italic system-local stamps, empty-subscription
note, unknown specs exit 2 before any output); `summarize` single-pass digests with catch-up-
once-for-the-whole-selection narration, prompt/system/header/tail pins (nameless-conversation rules +
the keep-each-thread-distinct rule for grouped runs, `thread series'` language directive, alias header,
grouped-by-thread section structure identical to view, `[#id | ts]` post lines, `- Threads in period: N`
header stat, file-only exclusion, half-open window boundaries, citation linkification + `>>` reply-ref
wrapping on tails/`-M` only — bodies, prompts and plain view keep refs raw, single-pass no-nesting pin), skip-gate
zero-network pin (factory never touched when every file exists) + untouched artifacts, `-f`
regeneration, unknown-spec leniency (ERROR + exit 1, never auto-subscribed, zero network), un-syncable
subscription ERROR path with client still closed, empty-period honest skip without an LLM call, the
rolling `_merged.md` artifact at the out/ root with its own skip-if-exists contract. Single-thread WATCH
coverage: thread_num column + partial unique index (legacy-DB migration rejects a second watch on the same
board+thread while series NULLs never collide); parse_watch_spec pins (pair form, URL forms across mirrors,
`#post` anchors ignored, garbage rejections naming both accepted shapes); fetch-first retryable adds (exactly
one full-thread fetch and zero listing calls at add time, `.title`/opener-timestamp lifecycle seeds with the
subject cache guard, `is_closed` freeze-at-add + a later pass doing zero network work for it), idempotent
re-watch via the pair form, dead-thread adds storing NOTHING while other specs continue, cross-kind pair
collisions rejected per-spec in BOTH directions before any fetch; watermark-as-is polling with boundary
re-delivery dedupe, terminal death-freeze (history kept, freshness stamped on no-op passes) vs strict
propagation of non-absence errors; subscribe-without-flags exit 2 naming both `-m/--multi` and `-s/--single`;
and the watch digest end-to-end — alias-addressed view/summarize, `Board thread:` header variant REPLACING
the series line, `<alias>_<period>.md` filename contract verbatim under its day folder, file-only counting,
skip-gate/-f parity with series, subscriptions listing (thread line + derived URL, no `[inactive]` marker on
a live watch) and atomic removal cascading posts AND lifecycle rows while the written digest survives.

Keep new coverage inside `tests/smoke.py`'s section style (fresh scratch state per run — never
depend on leftover artifacts); pure logic (`periods.py`, `db.py`, config parsing) stays
unit-testable without network or LLM, as the harness already relies on.
When changing period/output/refresh logic, re-verify at least: boundary inclusivity, union
dedupe/sort order and merged-contiguity rules, week/month-completeness rejection messages, and that unknown specs trigger zero network work (every
known summarize target always catches up).

## Git

Repo is on `main`. Commit messages: imperative subject line; explain *why* for design-level
changes. Never stage ignored files (`git status` should stay clean of secrets).
