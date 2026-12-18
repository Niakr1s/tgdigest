# tgdigest

Download posts from Telegram channels you don't own and summarize them into Markdown digests with a local LLM (llama.cpp). Two independent steps: **fetch** as often as you like, **summarize** any past time period — deterministically, in your local timezone.

```
Telegram channels ──Telethon──▶ SQLite (raw posts) ──OpenAI-compatible HTTP──▶ llama.cpp ──▶ out/*.md
        fetch (run often)                summarize --yesterday / --day / --last-week / --week 2026-W50
```

## Why a user account instead of a bot?

The Telegram Bot API cannot read arbitrary channels — a bot only sees chats it is a member/admin of. tgdigest therefore uses an MTProto **user session** (Telethon) with your own account credentials, which can read any channel your account can access.

## Prerequisites

1. **Python 3.10+**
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

```bash
cp config.example.toml config.toml
# edit api_id / api_hash (or export TGDIGEST_API_ID / TGDIGEST_API_HASH)
```

`config.toml`, the session file and the database are git-ignored — they contain secrets and personal data.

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

```bash
# one-time interactive login (prompts for phone number + code; session reused afterwards)
tgdigest login

# fetch new posts as often as you like — incremental, deduplicated, cheap no-ops when nothing arrived
tgdigest fetch                       # all stored channels, e.g. from cron several times a day
tgdigest fetch -c some_channel       # or specific channels (@username, t.me link, or numeric id)

# summarize a period — once a day, on demand, whatever works for you
tgdigest summarize --yesterday                 # yesterday in your local timezone
tgdigest summarize --today                     # today so far (partial)
tgdigest summarize --day 2026-12-18            # any specific past day
tgdigest summarize --last-week                 # most recent complete Mon–Sun week
tgdigest summarize --week 2026-W50             # a specific completed ISO week (year required)

# what's stored, and how fresh?
tgdigest channels

# remove a channel you no longer care about (deletes its stored posts too)
tgdigest channels --remove some_channel     # repeatable; @username, t.me link or numeric id
```

- **No `-c` = every channel in the database.** Flags are mutually exclusive; exactly one period must be given.
- **Auto-refresh of stale channels:** before summarizing, any channel whose `last_fetched_at` is older than the end of the period (or was never fetched) is refreshed from Telegram first — message ids are monotonic, so one fetch after a period ends guarantees that period's data is complete. Fresh channels are summarized **offline**, straight from SQLite. Use `--fetch` to force a refresh even when data looks fresh.
- **Deterministic output:** the post set depends only on the period and what's in the database, so re-running overwrites the same file — `out/<channel>_2026-12-18.md`, or `out/<channel>_2026-W50.md` for weeks. Regenerate any past digest anytime.
- **Weeks are strict:** only *complete* ISO weeks (Mon–Sun) can be summarized; an in-progress/future week is rejected with the date it completes on. Days too — `--day` in the future is refused. All boundaries are local-timezone midnights (system timezone; timestamps in digests are shown local).
- **Empty periods** print a message and write no file (exit 0). Posts without text (media-only) never reach the LLM.
- **Removing channels:** `channels --remove` is atomic — every spec is validated first, so one unknown name removes *nothing* (clean error, exit 2). Removal deletes the channel's posts via SQLite cascade; digests already written in `out/` are kept as your artifacts. Re-adding a channel later starts fetching from scratch (up to `fetch_limit` per run).

## Notes & troubleshooting

- **Telegram unreachable** (connection errors/timeouts): set `[telegram].proxy` — see *Proxy* above.
- **Flood waits**: Telethon auto-sleeps for short flood-wait errors; very long ones abort with an error (just re-run later).
- **Channel not found**: your account must be able to access the channel; numeric ids only resolve for channels your session has seen before, so prefer `@username` / t.me links.
- **First-time backfill**: a single fetch run pulls at most `[digest].fetch_limit` new posts per channel (default 200). For a huge backlog, run `fetch` repeatedly or raise the limit (`--limit`) — auto-refresh before summarizing uses the same cap and won't claim more than it got.
- **"response was cut off by the server"**: your llama.cpp context is too small for that period's post volume — raise its `-c`, lower `[digest].fetch_limit` + `fetch` in smaller steps, or summarize a shorter period (e.g. `--day`).

## Project layout

```
tgdigest/
├── config.example.toml   # copy to config.toml
├── pyproject.toml
└── tgdigest/
    ├── cli.py            # CLI entry point (login / fetch / summarize / channels)
    ├── config.py         # TOML + env-var configuration
    ├── db.py             # SQLite schema, migrations, date-range queries
    ├── periods.py        # local-timezone period resolution (days, ISO weeks, completeness rules)
    ├── fetch.py          # Telethon incremental downloader + freshness tracking
    └── digest.py         # LLM call, Markdown output per period
```
