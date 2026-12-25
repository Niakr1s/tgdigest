# tgdigest

Download posts from Telegram channels you don't own (and 2ch thread series) and summarize them into Markdown digests with a local LLM (llama.cpp). Two independent steps: **import** (`telegram sub` enrolls each entity under your alias + its first window; `fetch`/`update` re-sync stored ones, run as often as you like), then **summarize** any past time period — deterministically, in your local timezone.

```
Telegram channels ──Telethon──▶ SQLite (raw posts) ──OpenAI-compatible HTTP──▶ llama.cpp ──▶ out/<date>/*.md
   sub / fetch / update        summarize --yesterday / --day / --last-weeks 1 / --week 2026-W50
```

## Why a user account instead of a bot?

The Telegram Bot API cannot read arbitrary channels — a bot only sees chats it is a member/admin of. tgdigest therefore uses an MTProto **user session** (Telethon) with your own account credentials, which can read any channel your account can access.

## Prerequisites

1. **Python 3.11+**
2. **Telegram API credentials**: create an app at <https://my.telegram.org> → *API development tools* → note down `api_id` and `api_hash`.
3. **A running llama.cpp server** (any OpenAI-compatible local server works, e.g. Ollama):

   ```bash
   llama-server -m /path/to/model.gguf --host 127.0.0.1 --port 8080
   ```

   Each digest is a **single prompt per channel** covering one time period, so your server needs enough context to fit it — tgdigest never truncates responses (`max_tokens` defaults to 0 = unlimited). If the server itself hits its context limit you'll see an explicit warning on stderr.

## Install

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e .
```

## Configure

tgdigest looks for its config in this order: `$TGDIGEST_CONFIG` → `./config.toml` in the working directory
(project-local override) → `~/.config/tgdigest/config.toml`. There is no `--config` flag — point the
environment variable at a specific file instead (`export TGDIGEST_CONFIG=/path/to/config.toml`).

```bash
mkdir -p ~/.config/tgdigest
cp config.example.toml ~/.config/tgdigest/config.toml   # tunables only — this file holds no secrets
```

Telegram API credentials (`api_id`/`api_hash` from <https://my.telegram.org> → *API development tools*)
live **outside** the config file, in a credentials file (default `~/.config/tgdigest/credentials.toml`,
overridable via `[paths].credentials`) or as environment variables — env vars win:

```bash
cat > ~/.config/tgdigest/credentials.toml <<'EOF'
[telegram]
api_id = 123456
api_hash = "your-api-hash"
EOF
chmod 600 ~/.config/tgdigest/credentials.toml
# …or skip the file entirely: export TGDIGEST_API_ID=123456 TGDIGEST_API_HASH="your-api-hash"
```

State follows the XDG base directories: database and session default to `~/.local/share/tgdigest/`
(the session is chmod 600-enforced, the DB stays owner-only), digests land in `./out`. Nothing
sensitive is ever committed — repo-local copies of config/session/db files and `out/` stay git-ignored.

## Proxy (Telegram blocked in your country?)

The proxy applies to **Telegram traffic only** — the local llama.cpp server stays direct. Set it in `config.toml` or via `TGDIGEST_PROXY`:

```toml
[telegram]
proxy = "socks5://127.0.0.1:1080"   # socks4:// and http:// also work; user:pass@ optional
```

Most common setup — a SOCKS proxy over SSH on any VPS that can reach Telegram:

```bash
ssh -D 1080 user@your-vps           # keep this running, then use tgdigest as usual
```

If Telegram is unreachable you get a clean `error: Could not reach Telegram — is your proxy ...` instead of a traceback.

## Workflow

Every command lives under its provider namespace — `telegram` for channels and forum topics, `board` for 2ch thread series (`sub`/`update`/`list`/`view`/`summarize`/`subs`; the `channels` name stays reserved on boards and the old `aliases` leaf is gone); plus six GLOBAL top-level leaves that span both providers at once — `tgdigest update`, `tgdigest summarize <time selectors>`, `tgdigest subs [--all]`, since v0.42 the transfer pair for moving everything to another machine: `tgdigest export PATH` / `tgdigest import PATH`, and since v0.47 the retention sweep `tgdigest cleanup` (examples at the end of the block below).

```bash
# one-time interactive login (prompts for phone number + code; session reused afterwards)
tgdigest telegram login

# SUB — the only way to add anything: one channel per invocation. `-a` is optional but never derived:
# omit it and you're prompted on stdin for your token (blank input adopts a known @username lowercased).
# A token MAY equal its own channel's @username; another entity holding the string still rejects.
tgdigest telegram sub -c @some_channel -a mychannel     # whole channel + first window import
tgdigest telegram sub -c 1137857399                     # no -a: you'll be prompted (blank input adopts the channel's own @username when it has one)
# Forum groups ask right here which topics to DISABLE (positions like `1,3` or ranges like `2..4`;
# empty keeps them all) — disabled topics' posts are never imported. There is no post-sub
# management surface; state lives in the `disabled_topics` table.
tgdigest board sub -m 's/GNULinux thread' -a gnulinux   # 2ch thread series (quote it — titles contain spaces)
tgdigest board sub -s 'https://2ch.su/s/res/3754911.html' -a watch424242  # single-thread watch

# FETCH — window import: the newest N posts per channel (depth = [digest].fetch_limit or TGDIGEST_FETCH_LIMIT; 0 = unlimited).
# Re-syncs STORED channels only (subscribing is what adds them); re-running just re-imports the same recent window.
tgdigest telegram fetch -c @some_channel     # refresh one stored channel — usernames take the `@` prefix (t.me links, numeric ids and aliases too)
TGDIGEST_FETCH_LIMIT=50 tgdigest telegram fetch -c mychannel  # newest 50 posts, this run only
tgdigest telegram fetch                      # re-sync every stored channel's window

# UPDATE — catch-up: everything missing since each channel's last sync, uncapped.
# Run this as often as you like (cron-friendly); it's what keeps digests complete.
tgdigest telegram update                     # all stored channels
tgdigest telegram update -c @some_channel    # or specific ones; unknown channels fail with a hint pointing at sub

# VIEW — read a channel's stored posts straight from SQLite, oldest first, to stdout.
# Pure-DB: never fetches, never summarizes. Media-only posts are skipped (counted in the header).
tgdigest telegram view -c @some_channel      # repeatable; plain text, pipe long output to `less`
tgdigest telegram view -c @some_channel --markdown | glow -w 100 | less -R   # rendered Markdown (-M)

# summarize — exactly ONE time selector per run (zero or two+ is an error). One digest per selected day.
tgdigest telegram summarize --yesterday              # yesterday in your local timezone
tgdigest telegram summarize --today                  # today so far (partial)
tgdigest telegram summarize --day 2026-12-18         # any specific past day
tgdigest telegram summarize --last-days 7            # one digest per day, last 7 complete days
tgdigest telegram summarize --range 2026-12-01 2026-12-07   # explicit inclusive day range
tgdigest telegram summarize --last-weeks 1           # the most recent complete Mon–Sun week (daily)
tgdigest telegram summarize --week 2026-W50          # a specific completed ISO week
tgdigest telegram summarize --month 2026-11          # a specific completed calendar month
tgdigest telegram summarize --last-months 1          # the previous month (always complete)
tgdigest telegram summarize --last-hours 1           # rolling window: last hour ending now (no cap on N)

# FORUM GROUPS — chats with "topics"/"subchats": target one topic by NUMERIC id. A group's cached topic
# ids show as [x]/[ ] state lines in `telegram subs` (refreshed by every download).
tgdigest telegram summarize --yesterday -c 2068969949/10942   # digest a single forum topic (numeric id)

# ALIASES — short [a-z0-9_] spec tokens, always user-chosen at add time (`-a`); blank prompt input adopts a known @username lowercased (v0.41).
tgdigest telegram view -c mychannel                  # any stored alias works wherever @username/id does

# SUBSCRIPTIONS — what's stored and how fresh: one row per channel; a forum group's topics nest underneath
# as [x]/[ ] state lines (most-posted first). Pure DB.
tgdigest telegram subs                      # header table + nested topic lines per channel
tgdigest board subs                         # the same inventory for 2ch subscriptions

# remove a subscription you no longer care about — atomic: one unknown spec removes NOTHING (exit 2)
tgdigest telegram subs --remove @some_channel       # plain spec: whole channel + its posts

# BOARDS (2ch) — two subscription kinds: a numbered-thread SERIES (-m: one board + subject filter, case-insensitive regex; every matching thread including future roll-overs belongs to that one scope) and a single-thread WATCH (-s: a 2ch thread URL or BOARD/THREAD-NUM). Each add takes exactly one spec flag plus its own `-a` token.
# Anonymous read API: no login, no credentials, no proxy. Boards have their own update/view/summarize just like Telegram.
# `-p/--provider` selects the source at namespace level (`tgdigest board -p 2ch subs`) — only `2ch` has an adapter today (the default); digest filenames embed it: out/<period>/board_2ch_<alias>_<period>.md
tgdigest board sub -m 's/GNULinux thread' -a gnulinux      # series — quote it; titles contain spaces
tgdigest board sub -s 'https://2ch.su/s/res/3754911.html' -a watch424242   # watch ONE thread (or -s s/3754911); a '#post' anchor in the URL is ignored
tgdigest board update                                # catch up every stored subscription (or -c SPEC for specific ones)
tgdigest board list s                        # live listing of current threads: subject, posts, OP/last-hit times, URL — oldest OP first
tgdigest board view -c gnulinux                      # stored posts grouped by thread, OP-datetime order (file-only skipped but counted); -c alias (optionally alias/<thread_num> for one thread)
tgdigest board summarize --yesterday                 # syncs every stored subscription, then digests them; target with -c like view, or leave it to all
tgdigest board subs                         # inventory with per-thread detail + URLs; --all also shows frozen threads
tgdigest board unsub -c gnulinux       # deletes a subscription + its posts and thread rows (atomic)

# GLOBAL — top-level leaves spanning BOTH providers; none takes a subscription-specifier flag.
tgdigest update                       # catch up every stored telegram channel AND board subscription; phases are independent (one provider failing still lets the other run), rc 1 if anything failed
tgdigest summarize --yesterday        # digest every stored scope of both providers for that period — same selector surface + -f parity as `telegram summarize`
tgdigest subs                # list everything stored, telegram first / board second; read-only (--remove stays in the provider namespaces); --all also shows frozen board threads ([inactive])
# Moving your subscriptions to another machine: export HERE → copy the file over → IMPORT there →
# `update` bootstraps every subscription: telegram channels import their newest [digest].fetch_limit posts
# (0 = unlimited) on the first pass, then catch up normally; board subscriptions sync thread-by-thread as usual.
tgdigest export subs.json             # write a JSON manifest of EVERY stored subscription — identity + tokens only (+ forum disabled-topic state when set); no posts/history, NO timestamps either (imported rows show "added now / never fetched" until first sync) — tiny, deterministic and copyable anywhere
tgdigest import subs.json             # merge that manifest into THIS database — atomic: already-stored subscriptions are skipped (never patched), and any token/pair held by a different holder aborts the whole import with zero writes (exit 2)

# CLEANUP — retention sweep, pure DB (zero network): deletes posts older than the retention window
# (default 30 days, --keep-days N overrides it) from BOTH providers in one all-or-nothing
# transaction; board thread records left with zero posts are evicted (a thread that reappears is
# simply re-adopted fresh). Subscriptions, tokens, the users cache and digests already written
# in out/ are untouched. --dry-run previews counts.
tgdigest cleanup                       # prune everything strictly older than 30 days
tgdigest cleanup --keep-days 7        # prune everything strictly older than 7 days
tgdigest cleanup --dry-run             # same counts printed as "Would prune …", nothing deleted
```

- **Sub adds; `fetch`/`update` refresh.** `telegram sub -c CHANNEL [-a <alias>]` is the only way to enroll a channel — it assigns your token and imports the first window (forum groups also ask right there which topics to disable). Omit `-a` and you're prompted on stdin for your own token (an unanswered prompt degrades to a clean error naming `-a`, so scripts never hang; empty input adopts a known @username lowercased) — nothing is ever generated, but since v0.41 a channel's token MAY equal its own @username. `fetch` always grabs the newest N posts of a STORED channel regardless of what's there (idempotent re-sync); `update` pulls every post newer than the channel's bookmark with no cap — message ids are monotonic, so one successful update after a period ends guarantees that period is complete. Typical setup: cron runs `update` several times a day; `sub -c @new_channel -a <your_token>` when adding channels.
- **`view` just reads the database.** It prints stored text posts oldest-first, one blank line between them, full text with no truncation; media-only posts are skipped but counted in the header. Each post shows its author — plain mode as `[#id | author(<tg id>) | local timestamp]`, `-M`/`--markdown` as an `H1` channel header plus a bare `### <id>` heading and an italic author·timestamp line per post (the exact rendering digests append as their posts section — one shared renderer). Posts that reply to another message carry `→ #<target id>` right after the author in plain mode and a clickable anchor `→ [#<target>](#<target>)` on markdown surfaces (`-M`, digest tails), and forum thread roots never show either (a post replying to its own topic id is Telegram's bookkeeping link, not a conversation). The summarizer receives the same reply marker so it can recognize questions-and-answers within a stream. Post text passes through (Markdown already in a post renders as-is); on markdown surfaces bare `#<id>` mentions also become clickable in-file anchors pointing at each post's own heading. It never fetches and never calls the LLM, so it works offline and instantly; to see newer posts, run `update` first.
- **Sender attribution is automatic and cheap.** Every downloaded post is stamped with its poster's peer id, and identities (username / display name / channel title) are resolved in batched `GetUsers` calls — only for senders never seen before, so repeat fetches cost zero extra RPCs. Identities are cached once and deliberately *not* refreshed: a renamed or deleted account keeps showing its originally-resolved name ("Deleted Account" included), which keeps attribution stable forever. Authors appear as `Username(<id>)` (e.g. `durov(777000)`) or `Display Name (<id>)`; unresolvable peers show `unknown(<id>)` unless Telegram's own post metadata supplies a display name — then that is seeded and rendered like any author, and posts stored before this feature (no sender recorded) simply render without an author segment until a window re-fetch (`telegram fetch -c <channel>` — prefix with `TGDIGEST_FETCH_LIMIT=0` for the full history) heals them in one pass. In broadcast channels every post is authored by the channel itself; that repetition is shown as-is and the summarizer is told not to read it as multiple speakers. Failed resolution only warns on stderr — the download succeeds, failing ids are retried individually so one bad id never blocks its batch siblings, and Telegram's own `post_author` display-name metadata seeds ids that GetUsers structurally cannot reach (captured during downloads; legacy history got one last seeding pass before the raw payload column was dropped in v0.40).
- **Import depth:** the window size of your *first* import decides how far back history goes for a channel — `update` only ever moves forward from the bookmark. Want a channel's full history? Prefix the command with `TGDIGEST_FETCH_LIMIT=0`: on `tgdigest telegram sub -c @some_channel -a <alias>` for an unlimited first window, or on `telegram fetch -c @some_channel`; `subs --remove` + subscribing again works too.
- **No `-c` = every stored channel.** Summarize with no targets digests everything stored, each channel whole; fetch/update enumerate the same set for refreshes. Summarize takes exactly one time selector (`--today`/`--yesterday`/`--day`/`--week`/`--month`/`--range`/`--last-hours`/`--last-days`/`--last-weeks`/`--last-months`) — zero or two+ is an error, and the CLI never guesses a default window. An unknown channel in `update` is a clean error, exit 2 — nothing is updated, with a hint pointing at `sub`.
- **`--tts` is spoken plain prose, stdout only:** no header, no `## Posts` history, no ids/citations/URLs/markdown — the model opens with a spoken lead-in naming the window and source. It implies `--no-file` (catch-up still runs first; narration goes to stderr, so stdout stays pipe-clean for a TTS engine).
- **Pre-window context:** the summarizer also sees the last few stored text posts *before* the window (depth = `clamp(in-range text posts, [digest].context_min, [digest].context_max)`, defaults 5/30) — background only: it resolves replies and references, is never summarized or cited, and never appears in the `## Posts` tail (the header annotates how many were used).
- **Forum groups ("topics"/"subchats"): disable what you don't want, at subscribe time.** `telegram sub -c` lists a forum group's topics ascending by id (`[n] · #tid · title · [closed]`) and asks which to DISABLE — list positions like `1,3`, inclusive ranges like `2..4`, or any mix; empty/EOF keeps them all, garbage fails cleanly before anything is stored. Disabled topics' posts are NEVER downloaded: they stay out of SQLite entirely, so view/digest exclude them by construction instead of filtering at read time. There is no post-subscribe management surface — the enabled/disabled state lives in the `disabled_topics` table and you edit it there if ever needed (re-running sub just reports your token, zero network). When `fetch`/`update` downloads a group whose chats have topics enabled, every post is automatically stamped with its topic (resolved from reply chains — no extra scans per topic). Whole-group `view` and digest runs are **topic-grouped**: posts appear under one section per topic ordered by earliest post ("No topic" first for posts that belong to no thread), and the summarizer receives that grouping too, so it keeps threads distinct instead of blending them. There is no "general" pseudo-spec — unthreaded posts only appear in the whole-group output, as its leading section. A group's cached topic ids — refreshed by every download and listed by `telegram subs` as `[x]`/`[ ]` state lines nested under the channel — tell you what to target: target one topic with `-c CHANNEL/TOPIC_ID` (numeric id only), or a digest that targets it writes `out/<period>/telegram_<channel_alias>_t<topic_id>_<period>.md` with a uniform `_t<topic_id>` infix so two topics never collide. Targeting a DISABLED topic is a clean error naming it, before any network work. Topic ids are plain numbers, shown for stored groups by `telegram subs`. Closed topics keep their history and stay digestible; non-forum channels are completely unaffected (flat chronological output, bit-for-bit as before). `fetch`/`update` accept `/TOPIC_ID` suffixes too — they anchor that ONE refresh (a window import, or a catch-up resuming at the topic's own watermark).
- **Summarize always catches up what it digests:** every target that still has a missing digest file gets caught up from Telegram before the LLM runs — enrolled channels with ONE uncapped catch-up covering all their topics and selected days; explicit topic composites get an anchored task resuming at that topic's own watermark, so a failed refresh skips only its own scope (message ids are monotonic, so one successful catch-up makes the whole window complete). A scope whose output file already exists is skipped outright with zero network calls; `-f`/`--force` regenerates and overwrites existing digests.
- **Deterministic output:** every digest filename carries its provider prefix (`telegram_…`), or provider + source for boards (`board_2ch_…` today — the source segment keeps future imageboards like `board_4chan_…` collision-free too, and says what a file is even copied out of your home) so the same alias token can never collide in the shared `out/` tree — files written before a naming change are not renamed; gates stop recognizing them and regenerate under new names alongside (one-time cost — every pre-segment board file lingers untouched). Each selected day writes its file once — `out/2026-12-18/telegram_<channel>_2026-12-18.md`, one subdirectory per period label so `out/` stays a browsable calendar of days (filenames keep their date, staying meaningful outside the folder) — and later runs skip days whose file already exists (no fetch, no LLM call); `-f` regenerates a past digest anytime. `<channel>` is the channel's stored alias — filenames are alias-only since v0.41, so a legacy row without a token gets a clean error naming `telegram sub -c <spec> -a <token>` instead of writing under a fallback name; old files linger as artifacts if naming changes. Thread-scoped digests (`-c alias/<thread_num>`) keep a uniform `_t<thread_num>` infix so two threads never collide. Contents depend only on period + database state.
- **Output language:** `[digest].language` decides what language summaries come out in. The default `auto` matches each channel's majority post language; set a natural-language name (e.g. `"russian"`) and the whole digest — headings and bullets included — is translated into it (proper nouns stay original where no established translation exists).
- **Every digest ends with a `## Posts (<N>)` section:** *all* text posts of the period rendered exactly like `view -M` — each in full (untruncated, oldest first) under its own bare `### <id>` heading followed by an italic author·timestamp line (replies render as anchor links `→ [#<target>](#<target>)`; topic-root chains are hidden). Whole-channel digests of forum groups get the same topic grouping as the prompt (`## Topic: …` sections, "No topic" first), so a digest reads as summary + complete source material. The summary body itself passes through except mention linkification — every `#123` citation becomes a clickable anchor `[#123](#123)` pointing at that post's own `### <id>` heading inside the same file; no external URLs are ever generated. The tail is citation-independent: re-running with different model output produces an identical posts section, so digest contents are fully deterministic per period + database state.
- **Weeks and months are strict:** only *complete* ISO weeks (Mon–Sun) and calendar months can be summarized; an in-progress/future one is rejected with the date it ends on. Plain days stay permissive — `--today` is allowed (partial), but a future `--day`/range end is refused. All boundaries are local-timezone midnights (system timezone; timestamps in digests are shown local).
- **Empty periods** print a message and write no file (exit 0). Posts without text (media-only) never reach the LLM.
- **Channel specs:** `@username` — usernames are addressable only with this prefix since v0.39 — a `t.me/...` link, a numeric peer id, or any stored alias (below) — for channels, public and private groups alike (any chat your account is in). Bare tokens resolve numeric ids and aliases; one equal to some channel's stored username is a clean error naming both forms rather than a guess. Group ids without usernames work too: plain numeric peer ids resolve as channel *or* basic-group peers automatically, and the `-100…` external supergroup form is accepted (`fetch -c=-100123456789` — equals-sign because argparse reads a leading dash as an option). `view`/`summarize`/`fetch`/`update` additionally accept `CHANNEL/TOPIC_ID` (numeric id only) for forum groups. DMs/bot chats are not supported.
- **Aliases:** short, lowercase `[a-z0-9_]` spec tokens (2–40 chars) so you rarely need numbers or long usernames — always YOUR choice: never generated, but since v0.41 a telegram channel's token MAY equal its own @username (explicit `-a <same-token>` is accepted and an empty prompt input adopts it lowercased); every add command takes `-a/--alias` optionally, omitting it prompts you on stdin and re-asks on invalid or taken tokens naming the holder. On Telegram, channels share ONE globally unique pool (the CLI rejects collisions before any network work, naming who holds the token); board subscriptions live in a separate namespace — the same token can exist on both providers (digest filenames carry provider prefixes, so even identical tokens never collide). Tokens work everywhere specs do — including digest filenames: whole channels write `out/2026-12-18/telegram_<channel_alias>_2026-12-18.md`, topic-scoped runs keep a uniform `_t<topic_id>` infix (`out/2026-12-18/telegram_channel_alias_t10942_2026-12-18.md`). `tgdigest telegram subs` and `tgdigest board subs` list everything stored and targetable (`tgdigest subs` prints both at once — read-only, telegram first). Handles lead every reporting surface now — view headers, fetch/update result lines and removal confirmations start with your token; numeric progress openers still carry the alias beside them (`id 1335406616 (socks_factory)`), so you rarely need to remember numbers. Re-running sub on an enrolled entity just reports its token — zero network.
- **Removing subscriptions:** `telegram subs --remove` is atomic — every spec is validated first, so one unknown name removes *nothing* (clean error, exit 2). Specs are PLAIN CHANNELS only: a channel deletes the whole subscription and its posts via SQLite cascade. Topic-level removal no longer exists (individually-subscribed topics died with v0.40) — composites get a clean error pointing at the `disabled_topics` table, which is where topic state lives now. Digests already written in `out/` are kept as your artifacts either way. Re-adding later starts fetching from scratch (window size per `fetch`). Add `--dry-run` to preview exactly what would go — same validation first, 'Would remove' lines instead of deletions, storage untouched.
- **Backup/migration (`export`/`import`, v0.42; format slimmed in v0.43).** `tgdigest export subs.json` writes one small, deterministic JSON file describing EVERY stored subscription of both providers: channel metadata + your tokens (+ forum disabled-topic state when set — the one thing re-enumeration can't recover) and board series/watches under their natural keys. Nothing else travels — not posts/history, not even registration/freshness timestamps (nothing depends on them; imported rows show "added now / never fetched" until first sync). On the target machine `tgdigest import subs.json` merges the manifest in atomically (everything validated first; subscriptions already stored are skipped rather than patched, and a token or pair held by a DIFFERENT holder aborts with zero writes), then `tgdigest update` bootstraps each subscription: telegram channels pull their newest `[digest].fetch_limit` posts on the first pass (set it to `0`, or prefix the update with `TGDIGEST_FETCH_LIMIT=0`, for unlimited depth — a one-off env prefix beats editing the config if you want the usual value kept), and every later pass is a normal uncapped catch-up; board subscriptions sync thread-by-thread. Files exported by older versions are refused with a clean "re-export" error — run `export` once more on the source machine. Digest files already written in `out/` stay your artifacts — copy them like any file if you want the new machine to have them too.
- **Retention cleanup (`cleanup`, v0.47).** `tgdigest cleanup` deletes posts strictly older than 30 days (hardcoded for now — one constant in the CLI) from both providers' SQLite tables in a single all-or-nothing transaction, then evicts every board thread record left with zero stored posts; a thread that reappears later is just re-adopted fresh. Emptied scopes never strand catch-up: bookmarks/watermarks derive from remaining posts, so a postless channel window-bootstraps on its next `update` (newest `[digest].fetch_limit` posts), and watermark-less board threads top up via full fetches — bounded churn for quiet channels, not a data-loss bug. Subscriptions, tokens, aliases, the users/topics caches and digests already written in `out/` are never touched: files remain user artifacts even though periods beyond retention can no longer be regenerated from the database (prune old stuff you've already digested, or keep it if you want future regeneration to work). `--dry-run` prints exactly what would go with zero writes.
- **Board series behave like channels once subscribed.** A thread-series subscription is one accumulating scope: every numbered thread matching the filter — including roll-overs adopted by later syncs — feeds the same digest stream, and the summarizer is told it's ONE continuing conversation across them (but each thread's discussion stays recognizable — exchanges from two different threads are never merged into one point). Threads are explicit on every surface: `board subs` lists each tracked thread under its alias with OP time and post counts (`--all` adds frozen ones, marked `[inactive]`), and `view`/digests group posts into per-thread sections ordered by OP-post datetime — never the thread number. A thread that vanishes from the board's listing freezes (history stays readable and digestible, zero further polls) and resumes where it left off if it ever reappears; `board update` is the manual catch-up for all of this. 2ch hides reliable authorship, so board posts carry **no author segment anywhere** (prompt lines are `[#id | timestamp]`); file-only posts are stored and counted but never prompted, exactly like media-only Telegram posts. On markdown surfaces (`view -M`, digest tails) 2ch's `>>123` reply refs wrap into clickable anchors `>>[#123](#123)` pointing at each post's own heading — summary bodies, prompts and plain view keep them raw. Digest files follow the same contract — `out/<period>/board_2ch_<alias>_<period>.md` (thread-scoped runs add a `_t<thread_num>` infix) — where `<alias>` is the token YOU chose at subscribe time (`-a gnulinux`). Board tokens live in their own namespace, separate from Telegram's (the same token may exist on both providers; board aliases need no LLM either — you just pick them). Sync happens before digesting (one catch-up per subscription for the whole selected window); an un-syncable series is skipped with an error rather than digested from stale data, and unknown specs are never auto-subscribed.
- **Single-thread watches are subscriptions too.** `board sub -s` takes a pasted 2ch thread URL (current or historical mirror; a `#post` anchor is accepted and ignored — the watch covers the whole thread) or `BOARD/THREAD-NUM`, plus its own user-chosen `-a` token. The add fetches the thread *first*, so a dead one stores nothing and retrying just works again; its lifecycle row (subject + OP time) comes from the thread itself, since watched threads never appear in board listings. A watch skips listing reconciliation entirely — it simply polls its own watermark — and a thread that dies freezes it *terminally* (history stays readable and digestible, zero further polls); one reported closed at add time is frozen immediately. Everything else is uniform: `update`, the skip-gated `summarize` (`out/<period>/board_2ch_<watch_alias>_<period>.md`, header line `- Board thread: watched …`), `subs` with its derived URL, and atomic `--remove`.

## Notes & troubleshooting

- **Telegram unreachable** (connection errors/timeouts): set `[telegram].proxy` — see *Proxy* above.
- **Flood waits**: Telethon auto-sleeps for short flood-wait errors; very long ones abort with an error (just re-run later).
- **Channel not found**: your account must be able to access the channel; numeric ids only resolve for channels your session has seen before, so prefer `@username` / t.me links.
- **First-time import depth**: a channel's history starts at whatever its first import window covered (`[digest].fetch_limit`, default 200, overridable per-run via `TGDIGEST_FETCH_LIMIT`). `update` never reaches below the bookmark, so for full history prefix with `TGDIGEST_FETCH_LIMIT=0`: on `telegram sub ...` or on `telegram fetch -c <channel>`.
- **"response was cut off by the server"**: your llama.cpp context is too small for that period's post volume — summarize a shorter period (e.g. `--day`), or keep posts per channel lower with smaller fetch windows.

## Project layout

```
tgdigest/
├── config.example.toml   # copy to ~/.config/tgdigest/config.toml (credentials live separately)
├── pyproject.toml
├── tests/
│   └── smoke.py          # self-contained offline end-to-end harness (.venv/bin/python tests/smoke.py)
└── tgdigest/
    ├── cli.py            # CLI entry point (global update/summarize/subs/export/import/cleanup + provider namespaces — telegram: login/sub/fetch/update/view/summarize/subs; board: sub/update/list/view/summarize/subs)
    ├── config.py         # TOML + env-var configuration
    ├── db.py             # SQLite schema, migrations, date-range queries, forum-topic stamps + disabled_topics state, sender cache, board storage
    ├── periods.py        # local-timezone period resolution (days, ISO weeks, completeness rules)
    ├── fetch.py          # Telethon downloader: subscription engines + window import (`fetch`) + uncapped catch-up (`update`), topic stamping, sender resolution
    ├── boards.py         # api2ch board sync: thread-series subscriptions + single-thread watches, rollover adoption, watermark polling, freeze/resume lifecycle
    ├── aliases.py        # spec token shape validation, the reserved-token pool (self-excluding) + numeric-id decoration (tokens are user-chosen handles; since v0.41 a channel's may equal its own @username, blank prompt input adopts it)
    └── digest.py         # LLM call + Markdown output per period — telegram channels and board thread series
```
