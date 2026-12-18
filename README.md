# tgdigest

Download new posts from Telegram channels you don't own and summarize them into a
Markdown digest with a local LLM (llama.cpp). Incremental: each run only processes
posts newer than the last successful digest, per channel.

```
Telegram channels ──Telethon──▶ SQLite (raw posts + watermark) ──OpenAI-compatible HTTP──▶ llama.cpp ──▶ out/*.md
```

## Why a user account instead of a bot?

The Telegram Bot API cannot read arbitrary channels — a bot only sees chats it is a
member/admin of. tgdigest therefore uses an MTProto **user session** (Telethon) with
your own account credentials, which can read any channel your account can access.

## Prerequisites

1. **Python 3.10+**
2. **Telegram API credentials**: create an app at <https://my.telegram.org> →
   *API development tools* → note down `api_id` and `api_hash`.
3. **A running llama.cpp server** (any OpenAI-compatible local server works, e.g. Ollama):

   ```bash
   llama-server -m /path/to/model.gguf --host 127.0.0.1 --port 8080
   ```

   Each digest is a **single prompt per channel** containing all of its new posts
   (capped by `[digest].fetch_limit`), so your server just needs enough context to fit
   them — a few hundred typical posts take tens of thousands of tokens. tgdigest never
   truncates responses: `max_tokens` defaults to 0 (= unlimited). If the server itself
   hits its context limit you'll see an explicit warning on stderr.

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

`config.toml`, the session file and the database are git-ignored — they contain
secrets and personal data.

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

## Usage

```bash
# 1) one-time login (prompts for phone number + code; session is reused afterwards)
tgdigest login

# 2) main command — channels are registered automatically the first time you
#    reference them with -c:
tgdigest digest --channel some_public_channel

# ...or just run it for every channel already stored in the database:
tgdigest digest

# single channel only
tgdigest digest -c some_public_channel

# download without summarizing (e.g. pre-fetch on a schedule)
tgdigest fetch

# what's in the database?
tgdigest channels
```

Each run writes one Markdown file per channel with new posts:
`out/<channel>_<YYYY-MM-DD>.md`, containing a header (post count, id range, period,
model) and the LLM-written digest body.

## How incrementality works

- `posts` stores every fetched message, deduplicated by `(channel, message_id)`.
- `digest_state.last_digest_message_id` is a per-channel watermark advanced **only
  after** a digest file is written successfully — crashes or LLM failures simply get
  retried on the next run.
- On a channel's *first* run only the most recent `fetch_limit` posts (default 200)
  are pulled; raise it (`--limit` flag or config) if you want to backfill history.

## Notes & troubleshooting

- **Telegram unreachable** (connection errors/timeouts): set `[telegram].proxy` — see *Proxy* above.
- **Flood waits**: Telethon auto-sleeps for short flood-wait errors; very long ones
  abort the fetch with an error (just re-run later).
- **"LLM request failed ... is a llama.cpp server running?"** — check the server and
  `[llm].base_url` (must include `/v1`).
- **Channel not found**: you must be able to access the channel from your account
  (be a member of private ones); numeric ids only resolve for channels your session
  has seen before, prefer `@username` / t.me links.
- Digests are single-pass: one prompt per channel with all its new posts. `fetch_limit`
  caps the batch size; `[digest].per_post_char_limit` (0 = off) can truncate unusually
  long individual posts before sending. If you see "response was cut off by the server",
  raise your llama.cpp context size or lower `fetch_limit`.

## Project layout

```
tgdigest/
├── config.example.toml   # copy to config.toml
├── pyproject.toml
└── tgdigest/
    ├── cli.py            # CLI entry point (login / fetch / digest / channels)
    ├── config.py         # TOML + env-var configuration
    ├── db.py             # SQLite schema and access helpers
    ├── fetch.py          # Telethon incremental downloader
    └── digest.py         # LLM chunking, summarizing, Markdown output
```
