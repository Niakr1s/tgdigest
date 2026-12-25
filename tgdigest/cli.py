"""Command line interface — provider namespaces plus global commands. Every targeted command
lives under its provider (`tgdigest telegram ...`, `tgdigest board ...`); the top level spans both
with its global leaves — `update`/`summarize`/`subs` over everything stored, and `export`/`import`
moving the whole subscription set between databases as one JSON manifest. Dispatch carries the
provider next to the leaf command; the global leaves carry none (that absence is how they route)."""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import os
import re
import sqlite3
import sys
from collections.abc import Callable

from . import __version__
from .aliases import reserved_tokens, valid_alias
from .config import ConfigError, Settings, load_settings
from .db import Store
from .boards import BOARD_PROVIDERS, DEFAULT_BOARD_PROVIDER, parse_board_spec, parse_watch_spec, thread_url, validate_board_code
from .fetch import (
    ConnectionFailedError,
    normalize_channel_spec,
    parse_channel_topic,
)
from .manifest import apply_manifest, build_manifest, read_manifest_file, write_manifest_file
from .periods import PeriodError, resolve_periods

# v0.41 leaf rename: `sub`/`subs` are the canonical spellings; the old long names keep working as
# HIDDEN aliases (injected into each subparser action's _name_parser_map by _build_parser — never
# rendered in help). A typed alias lands in args.command verbatim, so main() maps it back here
# before dispatch: comparisons only ever know one spelling.
_LEGACY_COMMANDS = {"subscribe": "sub", "subscriptions": "subs"}

# v0.46: every TGDIGEST_* environment override gets EXACTLY ONE entry here, rendered into the top-level
# help's epilog (`tgdigest -h`). The smoke suite scans library sources for TGDIGEST_* literals and fails on
# drift — a new env var without an entry (or a stale one) cannot ship silently. Keep descriptions terse:
# name what config key it beats and any special value semantics inline; precedence is always env > file.
_ENV_VARS: tuple[tuple[str, str], ...] = (
    ("TGDIGEST_CONFIG", "config file path — beats ./config.toml and the XDG default"),
    ("TGDIGEST_DB", "SQLite store path — overrides [paths].db"),
    ("TGDIGEST_OUT_DIR", "digest output directory — overrides [paths].out_dir (cwd-relative 'out' by default)"),
    ("TGDIGEST_SESSION", "Telegram session file path — overrides [paths].session"),
    ("TGDIGEST_CREDENTIALS", "credentials file path — overrides [paths].credentials (redirects which file is read)"),
    ("TGDIGEST_FETCH_LIMIT", "window depth for telegram sub/fetch + update's bootstrap; overrides [digest].fetch_limit; 0 = unlimited"),
    ("TGDIGEST_PROXY", "proxy override for Telegram traffic only — never routed through the LLM server"),
    ("TGDIGEST_API_ID", "telegram api_id (integer) — overrides the credentials file"),
    ("TGDIGEST_API_HASH", "telegram api_hash — overrides the credentials file"),
    ("TGDIGEST_LLM_BASE_URL", "llm server URL — overrides [llm].base_url"),
    ("TGDIGEST_MODEL", "model name — overrides [llm].model"),
)


def _env_epilog() -> str:
    """Render the env-var reference for the top-level help (the raw formatter keeps the columns)."""
    width = max(len(name) for name, _ in _ENV_VARS) + 2
    rows = "\n".join(f"  {name:<{width}}{desc}" for name, desc in _ENV_VARS)
    return "environment variables (each overrides its config key for one run):\n" + rows


# `tgdigest cleanup` retention window — 30 days by default (v0.47), overridable per run with
# --keep-days N. The cutoff is computed UTC-aware and compared against the ISO-UTC text format every
# date column stores, strictly older than it.
CLEANUP_RETENTION_DAYS = 30


def _add_time_selectors(p: argparse.ArgumentParser) -> None:
    """The shared time-selector surface of every `summarize` leaf (telegram + boards).

    Exactly ONE selector per run — enforced by periods.resolve_periods, which reads the same dest
    names on either parser. Kept identical across providers so period semantics can never drift
    between them. `--last-*` counts take any N >= 1 (no caps); `--today`/`--yesterday` are
    shortcuts for the current and previous calendar day."""
    p.add_argument("--today", action="store_true", help="today's posts (local time)")
    p.add_argument("--yesterday", action="store_true", help="yesterday's posts (local time) — same as --last-days 1")
    p.add_argument("--day", metavar="YYYY-MM-DD", help="one specific day, e.g. 2026-12-18")
    p.add_argument("--week", metavar="YYYY-Www", help="one specific completed ISO week, year required, e.g. 2026-W50")
    p.add_argument("--month", metavar="YYYY-MM", help="one specific completed calendar month, e.g. 2026-11")
    p.add_argument(
        "--range", nargs=2, metavar=("FROM", "TO"),
        help="inclusive day range, e.g. --range 2026-12-14 2026-12-15 (neither date in the future)",
    )
    p.add_argument(
        "--last-hours", type=int, metavar="N",
        help="one rolling window of the last N hours ending now (N >= 1)",
    )
    p.add_argument(
        "--last-days", type=int, metavar="N",
        help="the last N complete days, ending yesterday (N >= 1)",
    )
    p.add_argument(
        "--last-weeks", type=int, metavar="N",
        help="the last N complete ISO weeks (Mon–Sun, local time; N >= 1)",
    )
    p.add_argument(
        "--last-months", type=int, metavar="N",
        help="the last N complete calendar months (N >= 1)",
    )


def _add_output_flags(p: argparse.ArgumentParser) -> None:
    """The shared output surface of every `summarize` leaf (telegram + boards + global).

    `--stdout` prints each digest's full text to stdout (in addition to the file, unless
    `--no-file`); `--no-file` suppresses the file write and implies `--stdout`; `--tts` switches
    to spoken plain-prose output (stdout only, no header, no history, no ids/citations/URLs)."""
    p.add_argument(
        "--stdout", action="store_true",
        help="print each digest's full text to stdout as it is generated (one after another, "
             "separated by ---); progress narration moves to stderr so stdout stays pipe-clean. "
             "The file is still written unless --no-file is given",
    )
    p.add_argument(
        "--no-file", action="store_true", dest="no_file",
        help="do not write digest files — implies --stdout (digests print to stdout only); "
             "the skip-if-exists gate is bypassed since there is no file to check",
    )
    p.add_argument(
        "--tts", action="store_true",
        help="spoken plain-prose digest for text-to-speech: stdout only (implies --no-file), "
             "no header, no `## Posts` history, no ids/citations/URLs/markdown — the system "
             "prompt asks for short spoken sentences instead",
    )


def _summarize_output_flags(args: argparse.Namespace) -> tuple[bool, bool, bool]:
    """Resolved `(stdout_mode, write_file, tts)` for a summarize run.

    `--no-file` implies `--stdout` (a digest with nowhere to go would be discarded); `--tts`
    implies both (spoken output is meant to be piped, not filed). When `stdout_mode` is set,
    orchestration narration goes to stderr so stdout carries digest text only. Missing
    attributes (unit-test namespaces) read as the defaults."""
    no_file = bool(getattr(args, "no_file", False))
    tts = bool(getattr(args, "tts", False))
    return bool(getattr(args, "stdout", False) or no_file or tts), not no_file and not tts, tts


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tgdigest",
        description="Download posts from Telegram channels and 2ch boards; summarize them into "
                    "Markdown digests with a local LLM.",
        formatter_class=argparse.RawDescriptionHelpFormatter,   # the epilog's aligned columns stay aligned
        epilog=_env_epilog(),
    )
    parser.add_argument("--version", action="version", version=f"tgdigest {__version__}")
    # required=False so a BARE invocation reaches main() with args.command None and prints the
    # namespace help with rc 0 (exploration-friendly); invalid choices still die in argparse, exit 2.
    # metavar="COMMAND" keeps the usage line from enumerating choices — load-bearing since v0.41:
    # hidden leaf aliases (sub/subscribe, subs/subscriptions) live in _name_parser_map and would
    # otherwise leak into the `{...}` listing. Namespaces already use the same metavar.
    sub = parser.add_subparsers(dest="command", required=False, metavar="COMMAND")

    # v0.57: the shared `cfg` parent parser (the --config flag) is GONE from every path — config comes
    # from $TGDIGEST_CONFIG, then ./config.toml, then the XDG default (config.load_settings owns the
    # chain). With one flag-less discovery source there is nothing for a leaf-vs-top-level namespace
    # merge to arbitrate anymore.

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "-c", "--channel", action="append", metavar="SPEC",
        help="target channel (numeric id, stored alias, @username or t.me link — usernames need the "
             "@ prefix), repeatable; default: every stored scope. CHANNEL/TOPIC_ID scopes one forum topic",
    )

    # Provider namespace: targeted telegram commands all live under
    # `tgdigest telegram ...`. The nested subparsers reuse dest="command" — argparse overwrites
    # the group name with the leaf command as parsing descends — while set_defaults(provider=...)
    # survives alongside it, so dispatch knows BOTH the provider and the leaf: future namespaces
    # (board ...) can never collide on shared leaf names. A bare `telegram` prints this namespace's
    # help and exits 0 (main() intercepts the missing leaf command); the top level keeps --version
    # plus the global leaves inserted above.
    # Global (cross-provider) commands: top-level leaves with NO target specifiers by design —
    # `update` catches up everything stored, `summarize` digests everything stored over one period
    # selection, `subs` lists everything stored read-only, and `export`/`import` move the whole
    # subscription set between databases as one JSON manifest. Removal stays in the provider
    # namespaces, where bare tokens are unambiguous (the two alias pools are disjoint). They carry no
    # provider stamp; the namespaces below do, and that difference is exactly how _run() routes them.
    sub.add_parser(
        "update",
        help="catch up EVERY stored subscription (telegram channels + board series/watches) — "
             "no targets, everything",
    )
    gsum = sub.add_parser(
        "summarize",
        help="write Markdown digests for EVERY stored scope of both providers over a selection of "
             "days; each is caught up/synced from its provider before digesting. Exactly one time "
             "selector per run",
    )
    _add_time_selectors(gsum)
    gsum.add_argument(
        "-f", "--force", action="store_true",
        help="regenerate digests even when the output file already exists "
             "(default: scopes whose digest file is present are skipped)",
    )
    _add_output_flags(gsum)

    gsub = sub.add_parser(
        "subs",
        help="list EVERY stored subscription of both providers in one pass — telegram first, board "
             "second; read-only (removal stays in the provider namespaces)",
    )
    gsub.add_argument(
        "--all", action="store_true", dest="show_all",
        help="include inactive (frozen) board threads in the listing — default shows active ones only "
              "(the telegram side has no frozen concept and is unaffected)",
    )

    gexp = sub.add_parser(
        "export",
        help="write a JSON manifest of EVERY stored subscription to PATH — telegram channels and board "
              "series/watches with their tokens and disabled-topic state. Posts/history are NOT "
              "included: they re-download per subscription on the target machine (`import` first, "
              "then `update`)",
    )
    gexp.add_argument("path", metavar="PATH", help="manifest file to write")

    gimp = sub.add_parser(
        "import",
        help="merge a manifest written by `export` into this database — everything is validated and "
              "collision-checked BEFORE any write; subscriptions already stored are skipped (never "
              "patched), and a token/pair held by a different holder aborts the whole import with "
              "zero writes",
    )
    gimp.add_argument("path", metavar="PATH", help="manifest file to read")

    gclean = sub.add_parser(
        "cleanup",
        help="remove posts older than the retention window from the database — telegram and board in one "
             "pure-DB pass (zero network). Emptied board thread records are evicted; a thread that "
             "reappears is re-adopted fresh. Digests already written in out/ are never touched",
    )
    gclean.add_argument(
        "--keep-days", type=int, metavar="N", default=CLEANUP_RETENTION_DAYS,
        help=f"retention window in days (default {CLEANUP_RETENTION_DAYS}); posts strictly older "
             "than N days are pruned",
    )
    gclean.add_argument(
        "--dry-run", action="store_true", dest="dry_run",
        help="preview the exact prune counts with zero storage writes",
    )

    tg = sub.add_parser(
        "telegram",
        help="Telegram provider: login, sub, unsub, fetch, update, subs, view, summarize",
    )
    tg.set_defaults(provider="telegram")
    tg_sub = tg.add_subparsers(dest="command", required=False, metavar="COMMAND")   # bare -> namespace help, rc 0 (main() intercepts)

    tg_sub.add_parser("login", help="create or refresh the Telegram session")

    fetch = tg_sub.add_parser(
        "fetch", parents=[common],
        help="window refresh: re-download the newest posts of each STORED channel into the database "
             "(depth = [digest].fetch_limit, override via TGDIGEST_FETCH_LIMIT; 0 = unlimited). "
             "New channels are added with `sub`",
    )

    tg_sub.add_parser(
        "update", parents=[common],
        help="catch-up: download every post missing since each stored channel's last sync — uncapped. "
             "Channels not in the database fail with a hint (add one first with `telegram sub -c ... -a <alias>`)",
    )

    subsc = tg_sub.add_parser(
        "sub",
        help="register one channel under a user-chosen alias and import its first window. Forum groups "
               "enroll whole — every topic starts enabled; toggle the channel (@) or topics afterwards "
               "with `telegram subs -e -c <spec>`. Aliases are user-chosen, never generated; `-a` is "
               "optional on paper — omitting it prompts on stdin (blank adopts the channel's own "
               "@username when it has one). A token equal to ANOTHER entity's username/alias stays "
               "refused. Re-registering an enrolled entity just reports its stored token. First-window "
               "depth comes from [digest].fetch_limit (TGDIGEST_FETCH_LIMIT override; 0 = unlimited)",
    )
    subsc.add_argument(
        "-c", "--channel", metavar="SPEC", dest="chan_spec", required=True,
        help="whole-channel spec (numeric id, stored alias, @username or t.me link — usernames need "
             "the @ prefix); also assigns tokens to legacy rows without one",
    )
    subsc.add_argument(
        "-a", "--alias", metavar="ALIAS", dest="alias",
        help="spec token [a-z0-9_], 2–40 chars, unique across the whole telegram namespace — optional "
             "on paper: omitting it prompts on stdin (blank input adopts a channel's own @username)",
    )

    view = tg_sub.add_parser(
        "view",
        help="print a channel's stored text posts to stdout, oldest first "
             "(media-only posts are skipped but counted; read-only — never fetches)",
    )
    view.add_argument(
        "-c", "--channel", action="append", required=True, metavar="SPEC",
        help="channel to view (numeric id, stored alias, @username or t.me link — usernames need the "
             "@ prefix; CHANNEL/TOPIC_ID scopes one forum topic), repeatable; at least one required",
    )
    view.add_argument(
        "-M", "--markdown", action="store_true",
        help="render as Markdown (H1 channel header, '### <id>' post headings with italic "
             "timestamp) for glow/less; post text is passed through verbatim, never escaped",
    )
    _add_time_selectors(view)  # exactly one selector: only posts in that window are shown (no selector = all stored posts)

    summarize = tg_sub.add_parser(
        "summarize", parents=[common],
        help="write Markdown digests for a selection of days; targets are caught up "
             "from Telegram before digesting. Exactly one time selector per run; one digest per day",
    )
    _add_time_selectors(summarize)
    summarize.add_argument(
        "-f", "--force", action="store_true",
        help="regenerate digests even when the output file already exists "
             "(default: targets whose digest file is present are skipped)",
    )
    _add_output_flags(summarize)

    tsub = tg_sub.add_parser(
        "subs",
        help="list stored subscriptions with post counts and freshness — every channel, with all of "
             "its forum topics nested underneath marked [x] enabled / [ ] disabled. Pure DB listing; "
             "removal lives in `telegram unsub`. With -e the SAME listing becomes editable: type "
             "positions/ranges to toggle channels (no -c) or one channel's whole entity (@) plus its "
             "topics (-c SPEC). Each entry flips instantly, no confirmation — everything stays stored, "
             "so flipping back is lossless",
    )
    tsub.add_argument(
        "-e", "--edit", action="store_true", dest="edit",
        help="interactive visibility-filter mode (v0.54: the old `telegram filters` leaf folded in here) — "
             "the listing gains position numbers and a single prompt toggles what it names; plain `subs` "
             "stays read-only and byte-identical",
    )
    tsub.add_argument(
        "-c", "--channel", metavar="SPEC", dest="chan_spec", default=None,
        help="with -e: ONE channel to manage — numeric id, stored alias, @username or t.me link (whole "
             "channel only; CHANNEL/TOPIC_ID composites are refused), listed with every topic under it. "
             "OMIT for the bare all-channels toggle (pure DB). Requires -e",
    )

    tg_unsub = tg_sub.add_parser(
        "unsub",
        help="delete stored subscriptions atomically — every spec is validated BEFORE anything is "
              "deleted (one unknown spec removes nothing at all). A plain CHANNEL spec removes the "
              "whole channel with its posts and topics; written digests in out/ are user artifacts "
              "and are never touched. Pure DB, zero network",
    )
    tg_unsub.add_argument(
        "-c", "--channel", action="append", metavar="SPEC", dest="specs", required=True,
        help="subscription to remove (numeric id, stored alias, @username or t.me link — usernames "
              "need the @ prefix), repeatable; dedupes across spec forms of one channel. Composite "
              "CHANNEL/TOPIC_ID specs are refused: topic-level removal died with v0.40",
    )
    tg_unsub.add_argument(
        "--dry-run", action="store_true",
        help="report what WOULD be deleted without deleting anything (the same atomic validation "
             "runs first; storage stays untouched)",
    )

    # Board provider namespace (2ch thread series via api2ch) — same dest="command" reuse and
    # set_defaults(provider=...) stamping as telegram, so leaf names can never collide across providers.
    bd = sub.add_parser(
        "board",
        help="2ch boards provider: subscribe to numbered-thread series and keep them current",
    )
    bd.set_defaults(provider="board")
    # Board source selection at the NAMESPACE level (`tgdigest board -p 2ch list ...`): argparse validates
    # against boards.BOARD_PROVIDERS, so an unregistered provider dies rc 2 before any work. dest is
    # deliberately NOT "provider" — that name carries the routing stamp set just above (set_defaults), and
    # a same-dest leaf-visible default would clobber it through the subparser merge: the dest-name
    # collision hazard v0.36 taught, in reverse. Validation-only until adapters exist: every stored row is 2ch today, so the
    # value flows nowhere observable — new sources wire it into per-row dispatch when they land.
    bd.add_argument(
        "-p", "--provider", dest="source", metavar="PROVIDER", choices=BOARD_PROVIDERS,
        default=DEFAULT_BOARD_PROVIDER,
        help="board provider to work against — '2ch' is the only source with an adapter so far "
             "(the default); more imageboards register over time",
    )
    bd_sub = bd.add_subparsers(dest="command", required=False, metavar="COMMAND")   # bare -> namespace help, rc 0 (main() intercepts)

    bsub = bd_sub.add_parser(
        "sub",
        help="add one subscription under a user-chosen alias and run its first pass — exactly one spec "
             "flag per invocation: `-m BOARD/SUBJECT-FILTER` for a thread SERIES (filter matched "
             "case-insensitively against live thread titles — every matching numbered thread, including "
             "future roll-overs, belongs to that one scope) or `-s THREAD` for a single-thread WATCH "
             "(a 2ch thread URL or BOARD/THREAD-NUM). Nothing is ever generated: omit `-a` and you're "
             "prompted on stdin; re-subscribing an existing subscription just reports its token",
    )
    bsub.add_argument(
        "-m", "--multi", dest="multi", metavar="BOARD/SUBJECT-FILTER",
        help="thread-series spec like 's/GNULinux thread' (quote it — titles contain spaces); "
             "the filter is a case-insensitive regex matched against thread subjects — a '#' in it "
             "is ordinary regex text, and every matching numbered thread belongs to the series",
    )
    bsub.add_argument(
        "-s", "--single", dest="single", metavar="THREAD",
        help="single-thread watch: a full 2ch URL ('https://2ch.su/s/res/3754911.html', mirror and "
             "'#post' anchor accepted — the anchor is ignored) or BOARD/THREAD-NUM ('s/3754911'); "
             "the watched thread becomes its own subscription with its own digest stream",
    )
    bsub.add_argument(
        "-a", "--alias", metavar="ALIAS", dest="alias",
        help="spec token [a-z0-9_], 2–40 chars, unique across the board namespace (series and watches "
             "share one pool; telegram aliases are a separate namespace and never collide) — optional: "
             "omitting it prompts for a new subscription's token on stdin; re-subscribing an existing "
             "subscription takes `-a` only to confirm its stored token",
    )

    bub = bd_sub.add_parser(
        "update",
        help="catch up stored subscriptions from the board: refresh threads that are still listed, "
             "freeze ones that vanished (history stays digestible), adopt new matches (roll-overs). "
             "Default: every stored subscription",
    )
    bub.add_argument(
        "-c", "--spec", action="append", dest="specs", metavar="SPEC",
        help="subscription spec — stored alias or BOARD/SUBJECT-FILTER pair — repeatable; "
             "default: every stored subscription. Unknown specs are a clean error before any network work",
    )

    bl = bd_sub.add_parser(
        "list",
        help="live listing of one board's current threads — subject, post count, OP and last-hit times "
             "(system-local) and browser URL, oldest OP first; discovery only, never stores anything",
    )
    bl.add_argument(
        "board_code", metavar="CODE",
        help="board code like 's' or 'ai' ([a-z0-9_]+); validated before any network work",
    )

    bview = bd_sub.add_parser(
        "view",
        help="print a subscription's stored text posts to stdout, grouped by thread (threads ordered "
             "by OP-post datetime, oldest first within each) — file-only posts are skipped but counted; "
             "read-only, never fetches. Targets are kind-addressed: -m for series aliases, -s for watches",
    )
    bview.add_argument(
        "-m", "--multi", action="append", dest="multis", metavar="SERIES-ALIAS",
        help="thread-series target — a stored SERIES alias (see `board subs`) — repeatable; "
             "at least one -m or -s is required. Pair/URL syntax does NOT address series here: it "
             "belongs to single-thread watches (-s)",
    )
    bview.add_argument(
        "-s", "--single", action="append", dest="singles", metavar="WATCH",
        help="single-thread watch target — a stored WATCH alias, a 2ch thread URL or BOARD/THREAD-NUM "
             "('s/3754911') — repeatable; mixes with -m freely",
    )
    bview.add_argument(
        "-M", "--markdown", action="store_true",
        help="render as Markdown ('### <id>' post headings with italic timestamp, same shape digest "
             "tails use) for glow/less; post text is passed through verbatim, never escaped",
    )
    _add_time_selectors(bview)  # exactly one selector: only posts in that window are shown (no selector = all stored posts)

    bsum = bd_sub.add_parser(
        "summarize",
        help="write Markdown digests for a selection of days; subscriptions are synced from the "
             "board before digesting. Exactly one time selector per run; one digest per day",
    )
    _add_time_selectors(bsum)
    bsum.add_argument(
        "-f", "--force", action="store_true",
        help="regenerate digests even when the output file already exists "
             "(default: subscriptions whose digest file is present are skipped)",
    )
    _add_output_flags(bsum)
    bsum.add_argument(
        "-m", "--multi", action="append", dest="multis", metavar="SERIES-ALIAS",
        help="thread-series target — a stored SERIES alias (see `board subs`) — repeatable. "
             "Default (no -m/-s): every subscription stored in the database. Unknown specs are skipped "
             "with an error, never auto-subscribed; pair/URL syntax does NOT address series here (-s)",
    )
    bsum.add_argument(
        "-s", "--single", action="append", dest="singles", metavar="WATCH",
        help="single-thread watch target — a stored WATCH alias, a 2ch thread URL or BOARD/THREAD-NUM "
             "('s/3754911') — repeatable; mixes with -m freely",
    )

    bus = bd_sub.add_parser(
        # The `channels` name stays RESERVED for future single-thread subscription work — it is
        # deliberately not registered here, so `board channels` dies in argparse (exit 2).
        "subs",
        help="list subscriptions with post counts, freshness and the threads under each; removal lives "
             "in `board unsub`. With -e the SAME listing becomes editable: type positions/ranges to "
             "toggle subscriptions (no target) or one's whole entity (@) plus its threads (-m/-s). "
             "Each entry flips instantly, no confirmation — everything stays stored and keeps syncing",
    )
    bus.add_argument(
        "--all", action="store_true", dest="show_all",
        help="include inactive (frozen) threads in the listing — default shows active ones only "
             "(meaningless with -e: edit mode always lists every known thread, frozen marked [inactive])",
    )
    bus.add_argument(
        "-e", "--edit", action="store_true", dest="edit",
        help="interactive visibility-filter mode (v0.56: the board twin of `telegram subs -e`) — the "
             "listing gains position numbers and a single prompt toggles what it names; plain `subs` "
             "stays read-only and byte-identical",
    )
    bus.add_argument(
        "-m", "--multi", action="append", dest="multis", metavar="SERIES-ALIAS",
        help="with -e: ONE thread series to manage — its stored alias (see `board subs`), listed with "
             "the entity [@] row plus every known thread. Requires -e; give exactly one of -m/-s",
    )
    bus.add_argument(
        "-s", "--single", action="append", dest="singles", metavar="WATCH",
        help="with -e: ONE watch to manage — stored watch alias, 2ch URL or BOARD/THREAD-NUM (entity "
             "filter only; watches have no per-thread toggles). Requires -e; give exactly one of -m/-s",
    )

    bunsub = bd_sub.add_parser(
        "unsub",
        help="delete subscriptions atomically — every spec is validated BEFORE anything is deleted "
              "(one unknown spec removes nothing at all). Targets are kind-addressed like view: -m "
              "for series aliases, -s for watch specs (stored watch alias, 2ch URL or BOARD/THREAD-"
              "NUM). Posts and thread rows cascade with the subscription; written digests in out/ "
              "are user artifacts and are never touched. Pure DB, zero network",
    )
    bunsub.add_argument(
        "-m", "--multi", action="append", dest="multis", metavar="SERIES-ALIAS",
        help="thread-series target — a stored SERIES alias (see `board subs`), repeatable; pair/URL "
              "syntax does NOT address series here (-s)",
    )
    bunsub.add_argument(
        "-s", "--single", action="append", dest="singles", metavar="WATCH",
        help="single-thread watch target — a stored WATCH alias, a 2ch thread URL or BOARD/THREAD-"
              "NUM ('s/3754911'), repeatable; mixes with -m freely",
    )
    bunsub.add_argument(
        "--dry-run", action="store_true",
        help="report what WOULD be deleted without deleting anything (the same atomic validation "
             "runs first; subscription, posts and thread rows stay untouched)",
    )
    # Hidden legacy aliases (v0.41): the old long leaf names keep parsing but never appear in help —
    # injected straight into _name_parser_map after registration, so argparse treats them as ordinary
    # choices while `--help` only ever lists the canonical short forms. main() normalizes a typed
    # alias back to its canonical spelling before dispatch (_LEGACY_COMMANDS). The native
    # add_subparsers(aliases=...) kwarg renders "(subscriptions)" inline in help and deprecated=True
    # prints warnings, which is exactly what we're avoiding here.
    for action in (sub, tg_sub, bd_sub):
        for old, new in _LEGACY_COMMANDS.items():
            if new in action._name_parser_map:
                action._name_parser_map[old] = action._name_parser_map[new]

    # Namespace parsers travel with the top one so main() can print THEIR help for bare namespace
    # invocations (`tgdigest telegram` / `tgdigest board`) — nothing else constructs this tree.
    return parser, {"telegram": tg, "board": bd}


def _fmt_ts(value: str | None) -> str:
    """Compact 'YYYY-MM-DD HH:MM' display of a stored timestamp, in system-local time.

    The database stores UTC-aware timestamps only; every user-facing surface converts them to
    the machine's timezone (same rendering as digest post stamps). Legacy naive values are read
    as UTC; unparseable strings are shown verbatim rather than guessed at.
    """
    if not value:
        return "-"
    try:
        parsed = dt.datetime.fromisoformat(value)
    except ValueError:
        return value.replace("T", " ")[:16]
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone().strftime("%Y-%m-%d %H:%M")


def _print_period_opener(periods, *, to_stderr: bool = False) -> None:
    """The shared Period/Periods opener line for summarize runs (telegram + boards).

    Narration goes to stderr when `to_stderr` (the --stdout mode), so stdout carries digest
    text only. Selections containing a --last-hours rolling window say so instead of
    claiming every period is a day."""
    if len(periods) == 1:
        print(f"Period: {periods[0].description}", file=sys.stderr if to_stderr else None, flush=True)
    elif any(getattr(p, "hour_window", False) for p in periods):
        print(
            f"Periods: {len(periods)} selected (incl. a rolling --last-hours window): "
            f"{periods[0].label} – {periods[-1].label}",
            file=sys.stderr if to_stderr else None, flush=True,
        )
    else:
        print(
            f"Periods: {len(periods)} selected day(s): "
            f"{periods[0].label} – {periods[-1].label}",
            file=sys.stderr if to_stderr else None, flush=True,
        )


def _view_periods(args: argparse.Namespace) -> list | None:
    """Resolve a view command's optional time selector into Periods, or None when none was given.

    `view` is pure-DB and never fetches, so a selector just filters stored rows by date.
    Exactly-one-selector validation lives in resolve_periods (zero or two+ -> PeriodError, rc 2)."""
    if not any(getattr(args, name, None) for name in ("today", "yesterday")) \
            and not any(getattr(args, name, None) is not None for name in
                        ("day", "week", "month", "range", "last_hours", "last_days", "last_weeks", "last_months")):
        return None
    return resolve_periods(args)


def _in_periods(row_date: str, periods: list) -> bool:
    """Stored UTC ISO date string inside any of the selected (half-open) periods."""
    return any(p.start_utc.isoformat() <= row_date < p.end_utc.isoformat() for p in periods)


def _tg_token(row) -> str:
    """Typeable spec token of a stored channel row — the same fallback chain every surface uses:
    the user-chosen alias when there is one (since v0.39 it IS the handle; only rows predating
    mandatory tokens may lack it), else @username, else the bare numeric id (no tg prefix since
    v0.41 — read-only surfaces show it honestly; write/digest surfaces refuse such rows instead)."""
    return str(row["alias"]) if row["alias"] else (f"@{row['username']}" if row["username"] else str(row["tg_id"]))


def _remove_tg_subs(store: Store, specs: list[str], *, dry_run: bool = False) -> None:
    """Delete stored channels — whole entities only.

    Every spec is validated before a single row is touched (one unknown → nothing removed at all), so
    removals stay atomic (rule 12). A plain channel spec removes the whole channel with its posts and
    topics; individually-subscribed topic subscriptions died with v0.40, so a composite spec naming
    one topic is refused here with guidance rather than quietly widening to the whole channel.
    `dry_run` performs the identical validation, then reports each planned action prefixed 'Would
    remove' — nothing is deleted."""
    by_id, by_user, by_alias = _snapshot(store)
    channels: dict[int, object] = {}         # tg_id -> row; targets dedupe across spec forms
    unknown: list[str] = []

    for raw in specs:
        s = str(raw).strip()
        chan_part, tid = parse_channel_topic(s)  # ConfigError on garbage — exit 2 before anything is removed
        if tid is not None:
            raise ConfigError(
                f"topic-level removal ({s}) no longer exists — individually-subscribed topics died with "
                f"v0.40 (forum topic visibility is managed later by `tgdigest telegram subs -e`); a plain channel spec "
                f"removes the whole channel including all of its topics"
            )
        row = _resolve_row(normalize_channel_spec(chan_part), by_id, by_user, by_alias)
        if row is None:
            unknown.append(s)
        else:
            channels[int(row["tg_id"])] = row

    if unknown:
        raise ConfigError(
            f"no such stored subscription(s): {', '.join(sorted(set(unknown)))} — nothing removed "
            "(see `tgdigest telegram subs` for what is stored)"
        )

    for tg_id in sorted(channels):               # whole-channel removal cascades posts/topics/disabled_topics (FK ON DELETE CASCADE)
        row = channels[tg_id]
        label = _tg_token(row)                   # the token IS the handle since v0.39 (alias > @username > bare id)
        if not dry_run:
            store.remove_channel(tg_id)
        verb = "Would remove" if dry_run else "Removed"
        print(f"{verb} {label} ({row['post_count']} post(s))")

    if dry_run:
        print("Dry run — nothing removed")


def _ellipsis(text: str, width: int = 48) -> str:
    """Truncate a title for table cells with a visible marker — never cuts silently mid-word.

    Cell widths are computed from the rendered text itself, so a truncated cell keeps the table aligned;
    total length stays <= width (the ellipsis replaces the last character)."""
    return text if len(text) <= width else text[:width - 1] + "…"


def _cmd_subscriptions(settings: Settings) -> int:
    """Subscription inventory in the shape of `board subs` — pure DB, never fetches (v0.50: listing-only —
    removal lives in `telegram unsub`; topic state stays in disabled_topics via the `-e` edit mode).

    One header row per stored channel, alias-sorted; every topic of a forum group nests under it as an
    indented line marked `[x]` enabled / `[ ]` disabled (v0.40 replaced individually-subscribed topics
    with this enable/disable state). Topic ids come from the fetch-time enumeration cache (every forum
    download refreshes titles via _stamp_threads) unioned with thread stamps on stored posts, so
    closed/vanished topics stay visible too — their disable state lives in disabled_topics and survives
    re-enumeration."""
    with Store(settings.paths.db) as store:
        entries = []
        for r in store.list_channels():
            entries.append({
                "token": _tg_token(r),
                "title": _ellipsis(r["title"]) if r["title"] else "—",
                "posts": int(r["post_count"]),
                "latest": r["latest_post"],
                "fetched": r["last_fetched_at"],
                "tg": int(r["tg_id"]),
                "disabled": int(r["disabled"]),   # v0.51 entity visibility gate — header-row state marker
            })
        entries.sort(key=lambda e: str(e["token"]).lower())

        if not entries:
            print("No subscriptions stored yet. Add one with e.g.:  tgdigest telegram sub -c @username -a <alias>")
            return 0

        # v0.51 state markers: every header row leads with `[x]` visible / `[ ]` filtered — the same
        # topics-style spelling nested topic lines have used since v0.40 (marker + token read as one unit).
        toks = [f"{'[ ]' if e['disabled'] else '[x]'} {e['token']}" for e in entries]
        tok_w = max(len(t) for t in toks) + 2
        title_w = max(len(str(e["title"])) for e in entries) + 2
        print(f"{'ALIAS':<{tok_w}} {'TITLE':<{title_w}} {'POSTS':>6}  {'LATEST POST':>16}  LAST FETCH")
        for e, tokcell in zip(entries, toks):
            latest = _fmt_ts(e["latest"])
            fetched = _fmt_ts(e["fetched"]) if e["fetched"] else "never"
            print(f"{tokcell:<{tok_w}} {str(e['title']):<{title_w}} {e['posts']:>6}  {latest:>16}  {fetched}")
            tg = int(e["tg"])
            cached = {int(t["topic_id"]): t for t in store.list_topics(tg)}
            counts = store.topic_post_counts(tg)  # every stored thread stamp — incl. ones the live cache no longer knows
            known = set(cached) | set(counts)
            if not known:
                continue
            disabled = store.disabled_topic_ids(tg)
            # most-posted first, empties by id — scannable in one screenful (v0.49: disabled topics count their stored posts too)
            for tid in sorted(known, key=lambda t: (-counts.get(t, 0), t)):
                mark = "[ ]" if tid in disabled else "[x]"   # v0.40 enable/disable state
                bits = [f"{mark} #{tid}"]                    # marker + id read as one unit
                t = cached.get(tid)
                if t is not None and t["title"]:
                    bits.append(_ellipsis(str(t["title"])))
                if t is not None and int(t["closed"]):
                    bits.append("[closed]")
                bits.append(f"{counts.get(tid, 0)} post(s)")
                print("    " + " · ".join(bits))
    return 0


def _check_alias_token(alias: str, reserved: dict[str, str], what: str) -> None:
    """Shape + telegram-namespace-pool validation for a user-chosen token — clean rc-2 on any problem.

    Shape first, then the pool (aliases.reserved_tokens): stored usernames and channel aliases all
    shadow or collide with bare tokens in resolution, so none of ANOTHER entity's may be reused.
    Since v0.41 a channel's own @username is a perfectly legal token for it — self never counts as a
    collision, which is why `reserved` arrives pre-built with the row's own reservations excluded
    (`except_tg_id`) wherever the entity is already stored; another holder still rejects naming itself.
    The prompt loops re-check inside their loop rather than accepting-then-failing. Called BEFORE any
    network work wherever possible, keeping sub's validate-all-first contract."""
    if not valid_alias(alias):
        raise ConfigError(
            f"invalid alias {alias!r} for {what} — aliases are [a-z0-9_], 2–40 chars "
            "(lowercase letters, digits and underscores)"
        )
    holder = reserved.get(alias.lower())
    if holder:
        raise ConfigError(f"alias {alias!r} is already taken in the telegram namespace — it is {holder}")


def _prompt_alias(what: str, check: Callable[[str], None], *, adopt_username: str | None = None) -> str:
    """Ask stdin for a user-chosen spec token (rule 15's interactive path) and return it.

    Loops until the input passes `check` — shape and namespace-pool validation, each rejection naming
    its holder in its error; every rejection is printed on stderr and re-asks. When `adopt_username`
    is given (the entity's own @username), EMPTY input adopts it as the token — legal since v0.41 —
    lowercased to fit the canonical shape, and still cleared through `check` so a too-short username
    re-asks honestly instead of storing garbage. EOF/Ctrl-C degrades honestly to a clean rc-2 ("pass
    `-a <alias>` explicitly"), so scripts and cron never hang on an unanswered prompt; piped input
    works like any stdin reader (no TTY gate)."""
    hint = "[a-z0-9_], 2–40 chars"
    if adopt_username:
        hint += f"; empty adopts @{adopt_username}"
    while True:
        try:
            raw = input(f"no spec token for {what} — enter one ({hint}): ").strip()
        except (EOFError, KeyboardInterrupt):
            raise ConfigError("no alias entered — pass `-a <alias>` explicitly") from None
        candidate = str(adopt_username).lower() if (not raw and adopt_username) else raw
        try:
            check(candidate)
        except ConfigError as exc:
            print(f"  {exc} — try again", file=sys.stderr, flush=True)
            continue
        return candidate


# Inclusive `a..b` position range of a filters-list answer ("2..4"); single positions are plain digits.
_DISABLE_RANGE_RE = re.compile(r"(\d+)\.\.(\d+)")


def _parse_filter_selection(raw: str, n_by_pos: dict[int, int], total: int, *,
                            allow_entity: bool = True, entity_error: str | None = None,
                            noun: str = "topics", entity_word: str = "channel") -> tuple[set[int], bool]:
    """Parse a toggle-list answer into (ids to toggle, entity flip) — `subs -e`'s private grammar since
    v0.52, board-reused verbatim by `board subs -e` since v0.56. The user types LIST POSITIONS; accepted
    forms are positions and inclusive `a..b` ranges mixed with commas/spaces ("1,3 5..7"), plus — on a
    single-entity listing only (`allow_entity=True`) — a literal `@` token that flips the entity's
    visibility filter (repeats collapse to one flip). The bare all-entities listing passes
    `allow_entity=False`: there is no single entity for `@` to name, so it is garbage there pointing at
    the single-entity flags. Garbage otherwise (unknown token, out-of-range position, reversed range) is
    a clean ConfigError — callers run this BEFORE any write, so rc-2 leaves zero residue: neither
    sub-entries nor entities move. The three optional keywords carry provider-specific wording with the
    TELEGRAM defaults kept byte-identical (`entity_error` replaces the whole `@` rejection message;
    `noun` names the toggled entries in an empty-listing bound — "topics" there, "threads" on boards;
    `entity_word` appears in the garbage-token hint) so both providers share one grammar without either
    surface reading the other's vocabulary."""
    picked: set[int] = set()
    channel_flip = False
    for token in re.split(r"[,\s]+", raw):
        if not token:
            continue
        m = _DISABLE_RANGE_RE.fullmatch(token)
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            if a > b:
                raise ConfigError(f"range {token} is reversed — lower position first (a..b)")
            positions: list[int] = list(range(a, b + 1))
        elif token.isdigit():
            positions = [int(token)]
        elif token == "@":
            if not allow_entity:
                raise ConfigError(entity_error or (
                    "`@` flips ONE channel's filter — pick it with `tgdigest telegram subs -e -c <spec>` "
                    "(this listing toggles whole channels by position)"
                ))
            channel_flip = True
            continue
        else:
            hint = (f"positions like 1,3 / ranges like 2..4 / @ for the whole {entity_word}" if allow_entity
                    else "positions like 1,3 or ranges like 2..4")
            raise ConfigError(f"cannot read {token!r} as an entry — {hint}")
        for pos in positions:
            if pos < 1 or pos > total:
                bound = f"no {noun} to toggle" if total == 0 else f"1–{total}"
                raise ConfigError(f"position {pos} is out of range — {bound}")
            picked.add(n_by_pos[pos])
    return picked, channel_flip


def _cmd_filters_all(store: Store) -> int:
    """Bare `telegram subs -e` (no -c): the top-level visibility toggle over EVERY stored channel —
    v0.53's bare filters form, folded into the subs leaf in v0.54.

    Pure DB like `subs` — zero network by construction, no topics anywhere: one row per stored channel
    token-sorted exactly like `subs` lists them (`[pos] · [x]/[ ] · <token> «title» · N post(s)`), then a
    single prompt for the positions/ranges to flip. Each named channel XOR-flips its entity filter and is
    reported from the PRE-flip state; everything validates BEFORE any write, so garbage moves nothing
    (rc-2 zero residue). `@` is rejected here pointing at `-c <spec>` — there is no single entity for it
    to name in a multi-channel listing. Empty input/EOF just lists (rc 0); an empty store prints the
    honest note and stops."""
    entries = []
    for r in store.list_channels():
        entries.append({
            "token": _tg_token(r),
            "title": str(r["title"]) if r["title"] else "",
            "posts": int(r["post_count"]),
            "disabled": bool(int(r["disabled"])),
            "tg": int(r["tg_id"]),
        })
    entries.sort(key=lambda e: str(e["token"]).lower())   # same order `subs` lists them

    if not entries:
        print("No subscriptions stored yet. Add one with e.g.:  tgdigest telegram sub -c @username -a <alias>")
        return 0

    n_filtered = sum(1 for e in entries if e["disabled"])
    head = f"Stored channels — {len(entries)} total, {n_filtered} FILTERED" if n_filtered else \
           f"Stored channels — {len(entries)} total, none filtered"
    print(f"{head}:", flush=True)
    for pos, e in enumerate(entries, 1):
        mark = "[ ]" if e["disabled"] else "[x]"
        bits = [f"[{pos}]", mark, str(e["token"])]
        if e["title"]:
            bits.append(f"«{_ellipsis(e['title'])}»")
        bits.append(f"{e['posts']} post(s)")
        print("  " + " · ".join(bits), flush=True)

    try:
        raw = input("Positions (1,3) or ranges (2..4) toggle channel filters; Enter changes nothing: ").strip()
    except (EOFError, KeyboardInterrupt):
        print("No change — nothing toggled.")
        return 0
    if not raw:
        print("No change — nothing toggled.")
        return 0

    n_by_pos = {pos: e["tg"] for pos, e in enumerate(entries, 1)}
    picked, _ = _parse_filter_selection(raw, n_by_pos, len(entries), allow_entity=False)
    if not picked:                       # e.g. only `@`-less whitespace reached here — defensive
        print("No change — nothing toggled.")
        return 0

    by_tg = {e["tg"]: e for e in entries}   # PRE-flip states drive the report wording, as everywhere else
    newly_filtered: list[int] = []
    for tg in sorted(picked):
        e = by_tg[tg]
        store.set_channel_disabled(tg, not e["disabled"])   # XOR flip — instantly reversible
        state = "filtered" if not e["disabled"] else "visible"
        name = str(e["token"]) + (f" «{_ellipsis(e['title'])}»" if e["title"] else "")
        print(f"  {name} — {state}", flush=True)
        if not e["disabled"]:
            newly_filtered.append(tg)

    print(f"Toggled {len(picked)} channel(s).", flush=True)
    if newly_filtered:
        print("FILTERED channels still catch up like any other subscription; default-all summarize skips "
              "their digests until re-enabled — stored content never changes either way.")
    return 0


def _cmd_filters(settings: Settings, store: Store, chan_spec: str | None) -> int:
    """Interactive visibility-filter management for ONE stored channel — v0.52's `telegram filters`
    (renamed from v0.49's `topics`), folded into the subs leaf as `-e -c SPEC` in v0.54; that leaf died
    in argparse outright. With NO `-c` it becomes the top-level all-channels toggle instead (`_cmd_filters_all`) — no spec here, that path is
    a pure-DB listing with position/range flips and never touches the network.

    Lists the whole channel first as an [@] row (entity filter state + total stored posts), then — on
    forum groups — every live topic with its [x]/[ ] state and post count, then prompts for the entries
    to TOGGLE: positions ("1"), inclusive ranges ("2..4") or mixes thereof, plus `@` for the channel
    itself. Each named entry flips instantly (no confirmation) and is reported from the PRE-flip set;
    validation runs before ANY write, so garbage leaves zero residue — topics AND entity alike. Empty
    input or EOF just lists (rc 0).

    Plain (non-forum) channels are managed entity-only since v0.52: header + [@] row with an @-only
    prompt — no more clean refusal, exactly the shape a board counterpart will share. Store-all
    architecture note: toggling never touches stored posts — flagged content stays in SQLite and is
    hidden from whole-channel view/summarize surfaces only while flagged, so flipping back is lossless.
    Specs are whole-channel only (numeric id, stored alias, @username or t.me link); a `/TOPIC_ID`
    composite is refused rc-2 naming `view`. Unknown channels need subscribing first."""
    if chan_spec is None:                          # v0.53: bare invocation = the all-channels toggle
        return _cmd_filters_all(store)

    from .fetch import cache_forum_topics, resolve_channel, start_client

    chan_part, tslot = parse_channel_topic(chan_spec)   # garbage slots raise ConfigError (exit 2)
    if tslot is not None:
        raise ConfigError(
            "`telegram subs -e` manages whole channels only — drop the /TOPIC_ID slot "
            "(to look at one topic use `tgdigest telegram view -c <spec>/<topic>`)"
        )
    spec = normalize_channel_spec(chan_part)

    by_id, by_user, by_alias = _snapshot(store)
    row = _resolve_row(spec, by_id, by_user, by_alias)
    if row is None:
        raise ConfigError(
            f"{str(chan_spec).strip()} is not in the database — subscribe it first with "
            "`tgdigest telegram sub -c <spec> -a <alias>` (subs -e manages stored channels only)"
        )
    tg = int(row["tg_id"])
    label = _tg_token(row)
    # rule 15: aliases are a database-side surface — live Telethon calls get the stored username/id.
    live_spec = row["username"] or tg

    async def enumerate_live():
        client = await start_client(settings)
        try:
            entity = await resolve_channel(client, live_spec)
            return await cache_forum_topics(client, entity, store)   # None ⇒ not a forum
        finally:
            await client.disconnect()

    enumerated = asyncio.run(enumerate_live())
    is_forum = enumerated is not None      # v0.52: plain channels are managed entity-only now, no refusal

    channel_filtered = bool(int(row["disabled"]))     # the ENTITY filter state — PRE-flip wording below depends on it
    total_posts = int(row["post_count"])
    filtered_note = ", channel FILTERED" if channel_filtered else ""

    head = f"{'Forum group' if is_forum else 'Channel'} {label}"
    if row["title"]:
        head += f" «{row['title']}»"

    enum_by_id: dict[int, object] = {}
    cached: dict[int, object] = {}
    counts: dict[int, int] = {}
    known: list[int] = []
    if is_forum:
        # Union with anything the store already knows (cached titles ∪ stored post stamps), so closed or
        # vanished topics stay toggleable exactly like `subs` keeps them visible. Ascending by id — list
        # positions are stable, same convention as ever.
        enum_by_id = {int(t.id): t for t in enumerated}
        cached = {int(t["topic_id"]): t for t in store.list_topics(tg)}
        counts = store.topic_post_counts(tg)
        known = sorted(set(enum_by_id) | set(cached) | set(counts))

    if known:
        print(f"{head} — {len(known)} topic(s){filtered_note}:", flush=True)
    else:
        note = "no forum topics" if is_forum else "not a forum group, entity filter only"
        print(f"{head} — {note}{filtered_note}:", flush=True)

    # The entity row leads the list: `@` occupies the numeric-position slot and flips channels.disabled.
    ent_mark = "[ ]" if channel_filtered else "[x]"
    print(f"  [@] · {ent_mark} · whole channel · {total_posts} post(s)", flush=True)

    disabled = store.disabled_topic_ids(tg)
    n_by_pos: dict[int, int] = {}
    for pos, tid in enumerate(known, 1):
        n_by_pos[pos] = tid
        mark = "[ ]" if tid in disabled else "[x]"
        bits = [f"[{pos}]", mark, f"#{tid}"]
        t = enum_by_id.get(tid) or cached.get(tid)
        title = ""
        closed = False
        if t is not None:
            title = str((t["title"] if isinstance(t, dict) else getattr(t, "title", "")) or "").strip()
            closed = bool((t["closed"] if isinstance(t, dict) else getattr(t, "closed", False)))
        if title:
            bits.append(_ellipsis(title))
        if closed:
            bits.append("[closed]")
        bits.append(f"{counts.get(tid, 0)} post(s)")
        print("  " + " · ".join(bits), flush=True)

    prompt = ("Positions (1,3), ranges (2..4) or @ = whole channel; Enter changes nothing: " if known
              else "@ flips this channel's filter; Enter changes nothing: ")
    try:
        raw = input(prompt).strip()
    except (EOFError, KeyboardInterrupt):
        print("No change — nothing toggled.")
        return 0
    if not raw:
        print("No change — nothing toggled.")
        return 0

    # Everything validates BEFORE any write — garbage leaves topics AND entity exactly as they were.
    picked, flip_channel = _parse_filter_selection(raw, n_by_pos, len(known))
    new_filtered = (not channel_filtered) if flip_channel else channel_filtered
    if picked:
        store.set_disabled_topics(tg, sorted(disabled ^ picked))   # XOR flip — instantly reversible
    if flip_channel:
        store.set_channel_disabled(tg, new_filtered)

    if flip_channel:
        state = "filtered" if not channel_filtered else "visible"  # PRE-flip set wording, as topics below
        print(f"  whole channel — {state}", flush=True)
    for tid in sorted(picked):
        state = "disabled" if tid not in disabled else "enabled"   # `disabled` is the PRE-flip set: absent ⇒ it just went dark
        t = enum_by_id.get(tid) or cached.get(tid)
        title = ""
        if t is not None:
            title = str((t["title"] if isinstance(t, dict) else getattr(t, "title", "")) or "").strip()
        name = f"#{tid}" + (f" «{_ellipsis(title)}»" if title else "")
        print(f"  {name} — {state}", flush=True)

    acted: list[str] = []
    if picked:
        acted.append(f"{len(picked)} topic(s)")
    if flip_channel:
        acted.append("the channel filter")
    print(f"Toggled {' + '.join(acted)}.", flush=True)
    if flip_channel and new_filtered:
        print("FILTERED channels still catch up like any other subscription; default-all summarize skips "
              "their digests until re-enabled — stored content never changes either way.")
    elif picked:
        print("Disabled topics' posts stay stored and hidden from whole-channel view/summarize until "
              "re-enabled — run this command again to flip back.")
    return 0


def _cmd_subscribe(settings: Settings, store: Store, args: argparse.Namespace) -> int:
    """`sub`: register one channel under a user-chosen alias and import its first window.

    `-c CHANNEL` is required (argparse enforces it — the whole channel IS the only subscription entity
    since v0.40; topic state is NEVER touched here since v0.52 — every forum topic starts enabled and
    `telegram subs -e -c <spec>` toggles channels/topics later). `-a` is
    optional on paper: omitting it prompts on stdin (`_prompt_alias`) before any network work for stored
    rows, and blank input adopts a channel's own @username when it has one (legal since v0.41); nothing
    else is ever generated or derived. Everything the database already knows is validated BEFORE any
    network work: token shape and namespace collisions against OTHER entities. Re-registering an
    enrolled entity is a pure report — zero network, zero writes. State-changing runs roll their storage
    back exactly on import failure (fetch.subscribe_channel keeps the pre-call state), so sub stays
    retryable; the first window obeys rule 8's semantics ([digest].fetch_limit, overridable via TGDIGEST_FETCH_LIMIT)."""
    alias_raw = str(getattr(args, "alias") or "").strip()
    return _subscribe_channel_cli(settings, store, str(args.chan_spec), alias_raw)


def _subscribe_channel_cli(settings: Settings, store: Store, raw_chan: str, alias_raw: str) -> int:
    """Whole-channel add/re-enroll path. Stored rows short-circuit to a report when already enrolled;
    everything else assigns the token and runs the first window import (with rollback). Since v0.41 an
    omitted `-a` prompts on stdin BEFORE any network work for stored rows — blank input adopts the row's
    own @username there, and through `alias_prompt` post-resolution for brand-new channels; explicit
    tokens equal to a channel's OWN @username are accepted too (pool checks exclude the entity's own
    reservations). Another entity holding the string still rejects. Grandfathered legacy rows keep
    whatever token they carry; re-enrolling under it assigns nothing new and stays silent."""
    spec = normalize_channel_spec(raw_chan)  # ConfigError on garbage specs — exit 2, zero network; @name/t.me links mark the username space
    by_id, by_user, by_alias = _snapshot(store)
    row = _resolve_row(spec, by_id, by_user, by_alias)   # a bare token equal to a stored @username raises here (rc-2, names both forms)

    if row is not None:
        tg_id = int(row["tg_id"])
        uname_l = str(row["username"]).lower() if row["username"] else None
        label = f"@{row['username']}" if row["username"] else (row["title"] or f"id {tg_id}")
        stored = str(row["alias"]) if row["alias"] else None
        enrolled = bool(stored)   # every stored channel is whole since v0.40 (shells were migrated away)
        if stored and alias_raw == stored:
            # Under the row's own already-stored token — nothing new is assigned; grandfathered rows
            # and adopted own-username tokens both land here by design, silently.
            if enrolled:
                print(f"  {label}: already subscribed as {stored}")   # re-registration report — zero network, zero writes
                return 0
        elif alias_raw:
            if not valid_alias(alias_raw):
                raise ConfigError(f"invalid alias {alias_raw!r} — aliases are [a-z0-9_], 2–40 chars")
            if stored:
                # An explicit token differing from the stored one — there is no rename surface. (An own-
                # @username token used to be caught here as a clash; since v0.41 it simply reaches this
                # mismatch error when the row already carries a different token.)
                raise ConfigError(
                    f"channel {label} is already subscribed as {stored!r} — `-a` must match it, or be omitted"
                )
        elif enrolled:
            # Omitted -a on an enrolled row: pure report — no prompt, no repair write.
            print(f"  {label}: already subscribed as {stored}")
            return 0

        # State-changing path: token assignment and/or whole-channel enrollment (+ first window import).
        if not alias_raw:
            if stored is None:
                # Nothing stored under it: ask before any network work (rule 15's interactive path);
                # blank input adopts this row's own @username, checked through the pool EXCLUDING the
                # row's own reservations so self never reads as a collision.
                alias_raw = _prompt_alias(
                    f"channel {label}",
                    lambda a: _check_alias_token(a, reserved_tokens(store, except_tg_id=tg_id), f"channel {label}"),
                    adopt_username=uname_l,
                )
            # else: rare legacy state — enroll whole under the row's own existing token as-is.
        elif stored is None:
            # Fresh user-chosen token on a row without one must clear the pool — excluding this row's
            # own reservations (its @username may legitimately BE the token since v0.41).
            _check_alias_token(alias_raw, reserved_tokens(store, except_tg_id=tg_id), f"channel {label}")
        # Hand Telethon something resolvable live — never an alias string (database-side surface only).
        return _run_subscribe_async(settings, store, chan_spec=(row["username"] or tg_id),
                                    alias=(alias_raw or stored), what=label)

    # Brand-new channel: nothing stored yet. An explicit -a is shape+pool validated up front (zero
    # network — the entity holds no reservation of its own yet); an omitted one defers to fetch.
    # subscribe_channel's post-resolution point, where `alias_prompt` receives the resolved @username so
    # blank input can adopt it there too (the pool has nothing of this channel's to exclude).
    raw_label = str(raw_chan).strip()
    if alias_raw:
        _check_alias_token(alias_raw, reserved_tokens(store), f"new channel {raw_label!r}")
        prompt = None
    else:
        def prompt(username) -> str:
            return _prompt_alias(f"new channel {raw_label!r}",
                                 lambda a: _check_alias_token(a, reserved_tokens(store),
                                                              f"new channel {raw_label!r}"),
                                 adopt_username=username)

    return _run_subscribe_async(settings, store, chan_spec=spec, alias=alias_raw or None, what=raw_label,
                                alias_prompt=prompt)


def _run_subscribe_async(settings: Settings, store: Store, *, chan_spec: int | str, alias: str | None,
                         what: str,
                         alias_prompt: Callable[[str | None], str] | None = None) -> int:
    """Client lifecycle for `sub` lives here (same pattern as board sub). Storage and the
    first window import run inside fetch.subscribe_channel; ONE decision happens there — right after
    live resolution, where the channel's username is first known: the token via the
    `alias_prompt(username)` callback (blank stdin input adopts that @username since v0.41). Topic state
    is never consulted or written at subscribe time anymore (v0.52) — `telegram subs -e` owns it. An
    import failure has already rolled back to the exact pre-call state there, so it surfaces as ERROR +
    exit 1 while ConfigErrors stay clean rc-2."""
    from .fetch import start_client, subscribe_channel

    async def run():
        client = await start_client(settings)
        try:
            return await subscribe_channel(client, store, settings, chan_spec, alias=alias,
                                           alias_prompt=alias_prompt)
        finally:
            await client.disconnect()

    print(f"Subscribing {what} ...", flush=True)
    try:
        res = asyncio.run(run())
    except ConfigError:
        raise  # resolution/token/prompt failures stay clean rc-2 errors — nothing was stored by construction
    except Exception as exc:  # noqa: BLE001 — network/import failure; rollback already happened inside fetch.subscribe_channel
        print(f"ERROR subscribing {what}: {exc} — nothing was stored; fix the problem and re-run",
              file=sys.stderr, flush=True)
        return 1

    name = f"@{res.username}" if res.username else (res.title or f"id {res.tg_id}")
    line = f"  {name}: alias {res.alias}, +{res.new_posts} new post(s)"
    if res.forum_topics or res.thread_stamped:
        line += f" · forum: {res.forum_topics} topic(s), {res.thread_stamped} post(s) stamped"
    print(line, flush=True)
    return 0


def _cmd_view(store: Store, specs: list[str], markdown: bool = False, periods: list | None = None) -> int:
    """Print stored posts to stdout — pure-DB, never touches the network.

    `periods` (an optional time selector, exactly one) filters rows to those windows; None shows
    every stored post, as before.

    All specs are validated first (unknown spec → ConfigError before any output),
    like `update` and `subscriptions --remove`. Specs may carry a `/TOPIC_ID` suffix to scope the view
    to one forum topic — NUMERIC ids only since v0.40; v0.49 store-all: an explicit target on a DISABLED
    topic is allowed (its posts are stored) with a stderr narration, while whole-channel views hide
    disabled topics' sections at read time; targets dedupe on (channel, resolved topic id). v0.51: an
    explicit target on a FILTERED channel is likewise allowed — its posts show with a stderr bypass
    narration (filters gate digests and read surfaces, never collection).
    Media-only posts are skipped (stored but never shown, like in digests) and counted in the
    header so nothing hides silently. Channel specs resolve numeric ids first, then stored aliases;
    @username addressing requires its prefix since v0.39 (rule 15), and headers lead with the alias when one exists.

    Plain mode shares digest formatting ([#id | author | local timestamp] — author omitted on
    legacy NULL-sender rows, blank line between posts). Markdown mode adds structure for
    glow/less: an H1 channel header and a bare `### <id>` heading per post with an italic
    author·timestamp line (real replies render as linkified anchors `author → [#<target>](#<target>)` — topic-root
    chains are hidden, see digest._display_reply) — the very shape digests append as their posts
    section, via the shared digest.posts_markdown renderer; post text keeps its own markdown unescaped (channels already contain Markdown — rendering it is the point) but renders through the shared normalizer, so interior blank lines inside one message collapse on every surface. `#<id>` mentions linkify to in-file anchors
    (`digest._md_links`, rule 9); plain mode stays bare text everywhere.

    Whole-channel views of forum-shaped data are grouped by topic stamp: a "No topic" section
    first, then one section per topic ordered by earliest post (`--- Topic: <label> ---` in
    plain mode, an H2 heading in markdown). Titles come from the cached topics table (pure-DB);
    uncached topics show `#<tid>`. Non-forum channels and topic-scoped views stay flat.
    """
    from .digest import _row_sender_id, channel_sender_row, forum_sections, post_line, posts_markdown

    by_id, by_user, by_alias = _snapshot(store)
    # keyed by (tg_id, topic id) so `-c chan/5 -c chan/109` shows two scopes of one group;
    # values are channel rows, insertion order preserved for output order. Topic slots are NUMERIC
    # ids only since v0.40 (individually-subscribed topic aliases died with it); v0.49 store-all: an
    # explicit target on a DISABLED topic is ALLOWED — its posts are stored and get shown, narrated
    # on stderr so the inclusion is never silent. Whole-channel views hide disabled topics' sections
    # at read time instead.
    targets: dict[tuple[int, int | None], object] = {}
    unknown: list[str] = []
    for raw in specs:
        chan_part, tslot = parse_channel_topic(raw)  # ConfigError on garbage specs propagates (exit 2)
        spec = normalize_channel_spec(chan_part)
        row = _resolve_row(spec, by_id, by_user, by_alias)
        if row is None:
            unknown.append(str(raw).strip())
            continue
        tg = int(row["tg_id"])
        tid: int | None = tslot   # numeric ids need no existence check (empty scope just prints a note)
        if int(row["disabled"]):
            print(
                f"warning: {_tg_token(row)} is FILTERED — default-all `summarize` skips its digest; "
                f"shown here because explicitly targeted",
                file=sys.stderr,
            )
        if tid is not None and tid in store.disabled_topic_ids(tg):
            print(
                f"warning: topic #{tid} of {_tg_token(row)} is DISABLED — its posts are stored but "
                f"hidden from whole-channel surfaces; included here because explicitly targeted "
                f"(toggle state with `tgdigest telegram subs -e -c <spec>`)",
                file=sys.stderr,
            )
        targets.setdefault((tg, tid), row)
    if unknown:
        raise ConfigError(
            f"not in the database: {', '.join(sorted(set(unknown)))} — nothing shown. "
            "Add one first with `tgdigest telegram sub -c <spec> -a <alias>`; a group's topics and "
            "their enabled/disabled state are listed by `tgdigest telegram subs`"
        )

    for (tg_id, tid), row in targets.items():
        # Header label priority stored alias > @username > bare numeric id: since v0.39 the user-chosen
        # token IS the handle (-c addresses it directly), so when an alias exists it leads alone —
        # @username is only the legacy fallback for rows predating mandatory tokens, and the bare id
        # (no tg prefix since v0.41) covers rows with neither.
        if row["alias"]:
            label = str(row["alias"])
        elif row["username"]:
            label = f"@{row['username']}"
        else:
            label = str(tg_id)
        title = f" ({row['title']})" if row["title"] else ""
        scope = ""
        if tid is not None:
            tname = store.topic_title(tg_id, tid)
            scope = f" · topic {tname}" if tname else f" · topic #{tid}"
        rows = store.channel_posts(tg_id, thread_id=tid)
        if periods:
            rows = [r for r in rows if _in_periods(str(r["date"] or ""), periods)]
        # v0.49 read-time exclusion: a WHOLE-CHANNEL view hides posts stamped into disabled topics
        # (store-all — they are in SQLite); an explicitly targeted topic shows everything.
        hidden = 0
        if tid is None:
            dis = store.disabled_topic_ids(tg_id)
            if dis:
                visible_rows = [r for r in rows if (r["thread_id"] or None) not in dis]
                hidden = len(rows) - len(visible_rows)
                rows = visible_rows
        kept = [r for r in rows if (r["text"] or "").strip()]
        skipped = len(rows) - len(kept)

        if not kept:
            if periods and not rows:
                note = "no posts in the selected period"
            elif not rows:
                note = "no posts stored"
            else:
                note = f"no text posts stored ({skipped} media-only)"
            print(f"{label}{title}{scope} — {note}")
            print()
            continue

        head = f"{label}{title}{scope} — {len(kept)} post(s), oldest first"
        if hidden:
            head += f" · {hidden} post(s) hidden in disabled topic(s)"
        if skipped:
            head += f" · {skipped} media-only skipped"

        # Author identities come from the users cache only (pure-DB, never network); unresolved
        # senders render unknown(<id>), legacy NULL senders omit the author entirely. Posts whose
        # sender is the host chat itself (broadcast channels, anonymous admins) are labeled from
        # the stored channel row — fetch excludes that id from GetUsers resolution by design.
        sids = {sid for r in kept if (sid := _row_sender_id(r)) is not None}
        senders = store.sender_rows(sids) if sids else {}
        if tg_id in sids:
            senders[tg_id] = channel_sender_row(row["username"], row["title"])

        # Forum-shaped whole-channel views group posts by thread stamp — the same section order and
        # labels the summarizer prompt uses (digest.forum_sections): "No topic" first, then topics
        # ordered by earliest post. Titles come from the cached topics table (pure-DB). Non-forum
        # channels and topic-scoped views stay flat/unchanged.
        sections = None
        if tid is None:
            titles = {int(t["topic_id"]): t["title"] for t in store.list_topics(tg_id)}
            sections = forum_sections(kept, titles)

        if markdown:
            # Shared renderer with the digest's appended posts section (digest.posts_markdown):
            # bare-`### <id>` headings, italic author·reply·timestamp lines with replies as
            # linkified anchors `→ [#target](#target)`; topic groups get H2 headings. Body
            # mentions linkify too (_md_links); plain mode stays bare (rule 9).
            print(f"# {head}")
            print(posts_markdown(kept, senders, sections))  # headings delimit posts/topics; no --- separators
        else:
            if sections:
                parts = [f"--- Topic: {lab} ---\n\n" + "\n\n".join(post_line(r, 0, senders) for r in grp) for lab, grp in sections]
                body = "\n\n".join(parts)
            else:
                # post_line(row, 0, senders): no truncation — per_post_char_limit is a prompt knob, not a reading one.
                body = "\n\n".join(post_line(r, 0, senders) for r in kept)
            print(head)
            print(body)  # blank line between posts so each [#id | ...] starts fresh
        print()
    return 0


async def _login_async(settings: Settings) -> None:
    """Authentication only: create/refresh the Telegram session."""
    from .fetch import start_client

    client = await start_client(settings)  # prompts for phone/code on first run only
    try:
        me = await client.get_me()
        who = " ".join(filter(None, [me.first_name, me.last_name])) or str(me.id)
        print(f"Logged in as {who}; session saved to {settings.telegram.session}")
    finally:
        await client.disconnect()


async def _fetch_phase(settings: Settings, store: Store, specs: list | None, *, mode: str = "window", to_stderr: bool = False):
    """One client lifecycle around `fetch_all`/`update_all`. Targets are plain live specs (username/
    peer id) or `(spec, tid)` tuples — a tuple anchors that ONE refresh to a single forum topic.
    Opener/result narration goes to stderr when `to_stderr` (summarize --stdout mode only)."""
    from .fetch import fetch_all, start_client, update_all

    client = await start_client(settings)
    try:
        if mode == "catchup":
            return await update_all(client, store, settings, specs, to_stderr=to_stderr)
        return await fetch_all(client, store, settings, specs, to_stderr=to_stderr)
    finally:
        await client.disconnect()


def _snapshot(store: Store) -> tuple[dict[int, object], dict[str, object], dict[str, object]]:
    rows = store.list_channels()
    return (
        {r["tg_id"]: r for r in rows},
        {(r["username"] or "").lower(): r for r in rows},
        {(r["alias"] or "").lower(): r for r in rows if r["alias"]},
    )


def _resolve_row(spec, by_id: dict, by_user: dict, by_alias: dict):
    """Find a stored channel row for a normalized spec.

    Resolution is @-gated since v0.39 (rule 15): int specs match peer ids; an @-prefixed string (what
    normalize_channel_spec produces for `@name` and t.me links alike) matches stored usernames ONLY —
    the username space carries its own addressing prefix, so aliases never answer it. A bare token
    resolves numeric id first, then alias; a bare token equal to some stored channel's @username is a
    clean ConfigError naming both forms rather than a silent resolution (usernames are specs only with
    their prefix now). Rows grandfathered under the old canonical regime keep resolving through their
    stored token — by_alias is checked before that error, and a legacy row's alias IS its username.
    Specs are lowercased here; aliases are stored lowercase."""
    if isinstance(spec, int):
        return by_id.get(spec)
    s = str(spec).strip()
    if s.startswith("@"):
        return by_user.get(s[1:].lower())   # username space — no alias fallback by design
    bare = s.lower()
    row = None
    if bare.isdigit():
        row = by_id.get(int(bare))
    if row is not None:
        return row
    row = by_alias.get(bare)
    if row is not None:
        return row                          # grandfathered rows resolve here (their token predates the clash rule)
    if bare in by_user:
        raise ConfigError(
            f"{bare!r} is a stored channel's @username — usernames are specs only with the @ prefix "
            f"(use `-c @{by_user[bare]['username']}`); bare tokens resolve numeric ids and aliases only"
        )
    return None


def _refresh_tasks(store: Store, specs: list[str]) -> tuple[list[tuple[int | str, int | None]], list[str]]:
    """Resolve download-refresh targets — the same naming `view`/`summarize` accept — into tasks.

    Stored-only and BEFORE any network work: every spec must name a stored channel; unknown ones come
    back in `unknown` for the caller's rc-2 error. A `CHANNEL/TOPIC_ID` composite becomes an anchored
    task for that ONE topic — numeric ids pass through unvalidated (an empty scope just refreshes
    nothing new), and v0.49 store-all: a DISABLED topic is allowed with a stderr narration (its posts
    are stored either way, so the anchored catch-up simply keeps them fresh). With no specs
    at all, default-all enumerates every stored channel as one whole task (v0.40: every row is enrolled
    whole; disabled topics' posts ride along in storage and stay hidden from read-time surfaces). Returns
    (tasks, unknown): tasks are `(live_spec, tid | None)` tuples whose live_spec is a username or peer
    id Telethon can resolve (never an alias string).
    """
    by_id, by_user, by_alias = _snapshot(store)

    def live(row) -> int | str:
        return row["username"] or int(row["tg_id"])

    tasks: list[tuple[int | str, int | None]] = []
    unknown: list[str] = []

    if not specs:
        # Default-all: every stored channel refreshes whole — one catch-up per channel covers all of
        # its scopes; v0.49 store-all means disabled topics' posts ride along in storage too (they are
        # hidden at read time, never filtered at import).
        for r in by_id.values():
            tasks.append((live(r), None))
        return tasks, unknown

    seen: set[tuple[int | str, int | None]] = set()
    for raw in specs:
        chan_part, tslot = parse_channel_topic(raw)  # garbage slots raise ConfigError (exit 2)
        spec = normalize_channel_spec(chan_part)     # ditto for garbage channel forms
        row = _resolve_row(spec, by_id, by_user, by_alias)
        if row is None:
            unknown.append(str(raw).strip())   # composites never fall back this way: their channel part simply doesn't exist
            continue
        tg_id = int(row["tg_id"])
        if tslot is not None and tslot in store.disabled_topic_ids(tg_id):
            print(
                f"warning: topic #{tslot} of {_tg_token(row)} is DISABLED — its posts are stored "
                f"regardless (v0.49 store-all), so the anchored catch-up keeps them fresh; whole-channel "
                f"surfaces stay hidden until it is re-enabled (`tgdigest telegram subs -e -c <spec>`)",
                file=sys.stderr,
            )
        task = (live(row), tslot)   # numeric slots pass through unvalidated, as in summarize
        if task not in seen:
            seen.add(task)
            tasks.append(task)
    return tasks, unknown


def _run_summarize(settings: Settings, store: Store, args: argparse.Namespace, *, printed_before: int = 0) -> tuple[int, int]:
    """Resolve the day selection into periods, catch up the targets that will actually be digested, then digest them.

    Every time selector contributes days to one union; by default each selected day gets its own
    digest (chronological), one digest per selected day. Which window it covers
    is stated in its header.
    A scope whose output file already exists is skipped outright for that period — no fetch, no LLM
    call — unless `-f`/`--force` asks for regeneration: an existing digest is a user artifact (rule
    9). A channel enters the catch-up plan only while *some* of its scopes still has a missing file
    for *some* selected period; one successful uncapped whole-channel catch-up then guarantees complete
    stored data for every selected day (message ids are monotonic), and covers every topic scope of
    that group. An explicitly requested topic scope (`/TOPIC_ID`) refreshes ANCHORED to its own
    watermark instead, resuming where that topic's stored posts end — a whole-channel digest never
    drags it in the other direction. A refresh failure skips its scope(s): summarizing partial data
    would be misleading. Gating is task-granular — one failed anchored task costs only its own topic
    scope, never a sibling's.

    Specs may carry a `/TOPIC_ID` suffix to digest a single forum topic (thread-filtered); NUMERIC ids
    only since v0.40 — individually-subscribed topic aliases died with it — and v0.49 store-all: an
    explicit target on a DISABLED topic is ALLOWED (its posts are stored), narrated on stderr so the
    inclusion is never silent; whole-channel digests hide disabled topics' posts at read time instead.
    Targets dedupe on (channel, resolved topic id), so the same group can be digested whole and
    per-topic in one run. Channel specs accept stored aliases too (rule 15) — resolved after
    username/numeric forms. Whole-channel digests of forum-shaped data get a topic-grouped prompt (see
    summarize_channel); there is deliberately no `chan/general` pseudo-spec: NULL-thread posts only
    appear here, as the leading "No topic" section. With no specs at all, EVERY stored channel is
    digested whole — v0.49 store-all: disabled topics' posts ARE stored, so a whole-channel digest
    hides their sections/posts at read time instead of relying on import-time absence. The entity-level
    FILTERED flag shapes READ output only (v0.55): default-all runs still catch every filtered channel
    up — ungated, so its data never goes stale — but skip its digest (one honest stdout line each),
    while explicit targets bypass with a stderr narration.
    """
    from .digest import output_path, summarize_channel

    periods = resolve_periods(args)
    stdout_mode, write_file, tts = _summarize_output_flags(args)
    _print_period_opener(periods, to_stderr=stdout_mode)
    force = bool(getattr(args, "force", False))
    # split specs into (channel part, topic slot | None); garbage specs raise ConfigError → exit 2.
    # The slot is a NUMERIC topic id (int) or None for whole-channel runs since v0.40.
    parsed: list[tuple[int | str, int | None]] = [parse_channel_topic(s) for s in (getattr(args, "channel", None) or [])]
    explicit_specs = [normalize_channel_spec(chan) for chan, _tid in parsed]

    by_id, by_user, by_alias = _snapshot(store)

    # Scopes whose digest file already exists are skipped outright for that period — no fetch, no LLM
    # call — unless -f. A channel stays in the catch-up queue while ANY of its scopes still lacks a
    # file for ANY selected period (multi-day backfill digests only the missing days). Topic slots are
    # numeric ids passed through unvalidated on both sides of the run, so gate and digest loop always
    # agree.
    # of period-dated ones.
    # Catch-up plan keyed by channel: which scopes still need a refresh (None = the whole channel,
    # an int = one forum topic). Materialized below into fetch-phase tasks once every scope is seen.
    needs: dict[int, set[int | None]] = {}
    live_of: dict[int, int | str] = {}  # tg_id -> spec Telethon can resolve live (never an alias)
    filtered = 0   # v0.55: default-path FILTERED scopes whose DIGEST is skipped — catch-up still runs, reported once each at queue time

    def queue_channel(row, tid: int | None, *, always: bool = False) -> None:
        """Skip-gate one scope; record its channel for catch-up while anything is missing.

        `always=True` bypasses the file-existence gate (v0.55: FILTERED scopes must keep catching up
        regardless of digest state — collection never consults a filter)."""
        tg_id = int(row["tg_id"])
        # v0.41: only ALIASED scopes can ever have a digest file to skip — an unnameable legacy row
        # (no stored token) always needs work and surfaces the refusal in the digest loop itself,
        # per-target with rule 10's leniency (never here, or one bad row would sink the whole run).
        # --last-hours rolling windows and --no-file runs bypass the gate: a rolling window has no
        # stable date label, and there is no file to check when nothing is written.
        if not always and write_file and not force and store.channel_alias(tg_id) \
                and not any(getattr(pe, "hour_window", False) for pe in periods):
            if all(
                output_path(settings, store, tg_id, row["username"], tid, pe).exists()
                for pe in periods
            ):
                return              # every selected day already digested — this scope needs no work
        needs.setdefault(tg_id, set()).add(tid)
        live_of[tg_id] = row["username"] or tg_id

    if explicit_specs:
        for (_chan, tslot), spec in zip(parsed, explicit_specs):
            row = _resolve_row(spec, by_id, by_user, by_alias)
            if row is None:
                continue   # unknown channels are never auto-imported; the digest loop reports them with a hint
            tg = int(row["tg_id"])
            if int(row["disabled"]):
                print(
                    f"warning: {_tg_token(row)} is FILTERED — default-all runs still catch it up but skip "
                    f"its digest; included here because explicitly targeted",
                    file=sys.stderr,
                )
            if tslot is not None and tslot in store.disabled_topic_ids(tg):
                print(
                    f"warning: topic #{tslot} of {_tg_token(row)} is DISABLED — its posts are stored "
                    f"(v0.49 store-all) and included here because explicitly targeted; whole-channel "
                    f"digests keep hiding them until it is re-enabled (`tgdigest telegram subs -e -c <spec>`)",
                    file=sys.stderr,
                )
            queue_channel(row, tslot)   # numeric slots pass through unvalidated; None = whole channel
    else:
        # Default: every stored channel — v0.49 store-all keeps disabled topics' posts in storage;
        # summarize_channel hides them at read time for whole-channel scopes. v0.55: FILTERED channels
        # join the catch-up queue too, WITHOUT the file-existence gate (collection is unconditional);
        # only their digest is skipped, reported once each here.
        for r in by_id.values():
            if int(r["disabled"]):
                filtered += 1
                print(f"[{_tg_token(r)}] FILTERED — catching up; digest skipped",
                      file=sys.stderr if stdout_mode else None, flush=True)
                queue_channel(r, None, always=True)
            else:
                queue_channel(r, None)

    # Materialize the plan: a whole-channel need collapses to ONE plain-spec catch-up that covers
    # every topic scope of that channel; explicitly requested topic scopes refresh ANCHORED to their
    # own watermark instead — resuming where that topic's stored posts end. Plain specs keep the legacy
    # shape (`_run_targets` accepts both); tuples anchor a single forum topic.
    to_fetch: list = []
    for tg_id, tids in needs.items():
        if None in tids:
            to_fetch.append(live_of[tg_id])
        else:
            to_fetch.extend((live_of[tg_id], tid) for tid in sorted(tids))

    refreshed: set[tuple[int, int | None]] = set()  # successful (tg_id, anchor) pairs — task-granular
    if to_fetch:
        print(f"Catching up {len(to_fetch)} target(s) from Telegram before summarizing ...",
              file=sys.stderr if stdout_mode else None, flush=True)
        try:
            results, _fetch_failures = asyncio.run(_fetch_phase(settings, store, to_fetch, mode="catchup", to_stderr=stdout_mode))
            for res in results:
                refreshed.add((int(res.tg_id), getattr(res, "thread_id", None)))
        except Exception as exc:  # noqa: BLE001 — e.g. missing credentials / proxy down; keep going with fresh channels
            print(
                f"ERROR catching up {len(to_fetch)} target(s): {exc} — check credentials/proxy "
                "or run `tgdigest telegram update`/`tgdigest telegram fetch` first; unrefreshable channels will be skipped",
                file=sys.stderr,
            )

    # Re-read the DB after any refresh (channel metadata can change during a fetch) and resolve the
    # final targets: (tg_id, topic id) -> row. Numeric slots pass through unvalidated on both sides of
    # the run — disabled-topic gating already happened at queue time — so gate and digest loop agree.
    by_id2, by_user2, by_alias2 = _snapshot(store)
    targets: list[tuple[int, int | None, object]] = []  # order preserved; deduped by scope
    seen_scopes: set[tuple[int, int | None]] = set()
    digested = 0
    skipped = 0
    failures = 0

    def add_target(key: tuple[int, int | None], row) -> None:
        if key not in seen_scopes:
            seen_scopes.add(key)
            targets.append((*key, row))

    if explicit_specs:
        for (chan_spec, tslot), spec in zip(parsed, explicit_specs):
            row = _resolve_row(spec, by_id2, by_user2, by_alias2)
            if row is None:
                failures += 1  # unknown target counts as a failure → exit 1 like any other skip (never auto-imported)
                spec_label = f"@{spec}" if isinstance(spec, str) else f"id {spec}"
                print(
                    f"ERROR {spec_label}: not in the database — skipping. "
                    f"Subscribe it first with `tgdigest telegram sub -c {chan_spec} -a <alias>`",
                    file=sys.stderr,
                )
                continue
            add_target((int(row["tg_id"]), tslot), row)   # numeric slots pass through unvalidated — empty scope prints a note
    else:
        # Default enumeration mirrors the queue side: EVERY stored channel (v0.55 — FILTERED rows are
        # caught up ungated too, so they land here as well); the digest loop below skips them before
        # any LLM call, after counting a refresh failure exactly like any other scope's would be.
        for row in by_id2.values():
            add_target((int(row["tg_id"]), None), row)

    printed = printed_before  # digests already emitted to stdout (separates successive --stdout digests with ---)
    for period in periods:  # chronological; split mode yields one period per selected day
        for tg_id, tid, row in targets:
            # v0.55: a default-path FILTERED scope never digests — its one report already went out at
            # queue time. It still runs the refresh gate below (a failed catch-up counts exactly like
            # any other target's — filters are cosmetic and cut both ways), but skips the existence
            # gate too: an "exists — skipping" line would describe a digest that can never happen.
            filtered_scope = not explicit_specs and int(row["disabled"])
            # Existence gate again at write time, per period: a channel enters catch-up when ANY of
            # its scopes misses ANY period, so each scope's own file still gets its individual check —
            # a default run never overwrites anything without -f. Only ALIASED scopes gate at all (v0.41: an
            # unnameable legacy row falls through to the digest loop, which refuses it per-target).
            # --last-hours windows and --no-file runs bypass it (no stable file to check).
            if not filtered_scope and write_file and not force and store.channel_alias(tg_id) \
                    and not getattr(period, "hour_window", False):
                existing = output_path(settings, store, tg_id, row["username"], tid, period)
                if existing.exists():
                    skipped += 1
                    print(f"[{_tg_token(row)}] {existing} exists — skipping (-f to regenerate)",
                          file=sys.stderr if stdout_mode else None, flush=True)
                    continue
            if tg_id in needs and (tg_id, None) not in refreshed and (tg_id, tid) not in refreshed:
                failures += 1
                scope_disp = _tg_token(row) + (f"/{tid}" if tid is not None else "")
                print(
                    f"ERROR {scope_disp}: needs a Telegram refresh before summarizing "
                    "but the refresh failed — skipping (re-run after fixing credentials/proxy)",
                    file=sys.stderr,
                )
                continue
            if filtered_scope:
                continue   # caught up but never digested on the default path (v0.55)
            try:
                topic_title = store.topic_title(tg_id, tid) if tid is not None else None
                result = summarize_channel(
                    settings, store, tg_id, row["username"], row["title"], period,
                    thread_id=tid, topic_title=topic_title,
                    tts=tts, write_file=write_file, to_stdout=stdout_mode,
                )
                if result:
                    digested += 1
                    if stdout_mode:
                        # --tts digests start with a spoken lead-in naming window+source, so a
                        # `---` separator would only be read aloud as noise — separate by a blank
                        # line alone (the lead-in marks the new section audibly); other stdout
                        # modes keep the markdown separator.
                        if printed:
                            if not tts:
                                print("---", flush=True)
                            else:
                                print()  # blank line only — digests must not run together
                        sys.stdout.write(result[0])
                        printed += 1
            except Exception as exc:  # noqa: BLE001 — keep going with other targets
                failures += 1
                spec_disp = _tg_token(row) + (f"/{tid}" if tid is not None else "")
                print(f"ERROR digesting {spec_disp}: {exc}", file=sys.stderr)

    done = f"Done: {digested} digest(s) " + ("printed" if not write_file else
                                            ("written and printed" if stdout_mode else "written"))
    if skipped:
        done += f", {skipped} skipped (digest exists)"
    if filtered:
        done += f", {filtered} filtered"
    print(done + f", {failures} error(s).", file=sys.stderr if stdout_mode else None)
    return (1 if failures else 0), printed


# --- board commands -----------------------------------------------------------

def _resolve_board_row(store: Store, raw: str):
    """Resolve one GENERIC board spec — a stored alias or a BOARD/SUBJECT-FILTER pair — to a row, or None.

    The two accepted forms are unambiguous: aliases never contain '/', pairs always do. Garbage pair
    syntax raises ConfigError from parse_board_spec (exit 2 before any work), exactly like subscribe;
    a well-formed but unknown spec returns None for the caller to report leniently. Generic surfaces
    (`update`, `subscriptions --remove`) keep this: a pair reaches watch rows through their sentinel
    filter, an alias reaches either kind. view/summarize use the KIND-ADDRESSED resolvers below instead."""
    s = str(raw).strip()
    if "/" not in s:
        return store.board_channel_by_alias(s.lower())
    board, subject = parse_board_spec(s)  # ConfigError on malformed specs propagates (exit 2)
    return store.find_board_channel(board, subject)


def _resolve_series_target(store: Store, raw: str):
    """Resolve one `-m` target of view/summarize to a SERIES row (None = unknown spec).

    Kind-addressed surface: `-m` takes stored series ALIASES only — the BOARD/SUBJECT-FILTER pair form
    no longer addresses series here (pairs are watch territory, `-s`). A pair/URL-shaped input that names
    an EXISTING watch raises a strict wrong-kind error pointing at -s; any other pair/URL shape gets
    clean guidance instead of failing later or silently elsewhere. Wrong-kind/guidance errors are hard
    ConfigErrors (exit 2 before any output/work) — they are usage mistakes, unlike unknown specs which
    stay per-surface lenient."""
    s = str(raw).strip()
    if "/" in s or "://" in s:
        board, num = None, None
        try:
            board, num = parse_watch_spec(s)  # only to detect "that pair/URL is an existing watch"
        except ConfigError:
            pass
        wrow = store.find_board_channel(board, str(num)) if board is not None else None
        if wrow is not None and wrow["thread_num"] is not None:
            raise ConfigError(
                f"{s!r} is a single-thread watch ({wrow['alias']}, thread #{num}) — target it with -s; "
                "-m takes stored SERIES aliases (see `tgdigest board subs`)"
            )
        raise ConfigError(
            f"-m takes a stored SERIES alias, not {s!r}: the BOARD/SUBJECT-FILTER pair form no longer "
            "addresses series in view/summarize — find the alias in `tgdigest board subs`, "
            "or use -s for single-thread watches (thread URL / BOARD/THREAD-NUM)"
        )
    row = store.board_channel_by_alias(s.lower())
    if row is not None and row["thread_num"] is not None:
        raise ConfigError(
            f"{row['alias']!r} is a single-thread watch (board {row['board']} thread #{int(row['thread_num'])}) "
            f"— target it with -s; -m takes stored SERIES aliases"
        )
    return row


def _resolve_watch_target(store: Store, raw: str):
    """Resolve one `-s` target of view/summarize to a WATCH row (None = unknown spec).

    Accepted forms: a stored watch ALIAS, a full 2ch thread URL, or BOARD/THREAD-NUM — the pair/URL path
    goes through parse_watch_spec (garbage → ConfigError exit 2 naming both accepted shapes) and then
    the sentinel lookup find_board_channel(board, str(num)). Resolution prefers WATCH rows: an input
    that lands on a SERIES instead (one of its aliases, or a pair whose filter text happens to equal the
    thread number — blocked at subscribe time, reachable only in hand-edited databases) raises a strict
    wrong-kind error pointing at -m."""
    s = str(raw).strip()
    if "/" not in s and "://" not in s:
        row = store.board_channel_by_alias(s.lower())
        if row is not None and row["thread_num"] is None:
            raise ConfigError(
                f"{row['alias']!r} is a thread series — target it with -m {row['alias']}; "
                "-s takes single-thread watches (stored watch alias, 2ch URL or BOARD/THREAD-NUM)"
            )
        return row
    board, num = parse_watch_spec(s)  # ConfigError on garbage propagates (exit 2 before any work)
    row = store.find_board_channel(board, str(num))
    if row is not None and row["thread_num"] is None:
        raise ConfigError(
            f"board {board} thread #{num} belongs to series '{row['alias']}' (its filter text equals that "
            f"number) — target it with -m {row['alias']}"
        )
    return row


def _board_spec_cell(row) -> str:
    """One kind-aware spec rendering shared by the `board subs` cells and board view headers.

    Every cell carries its kind marker (v0.49: `[multi]` for series, `[single]` for watches — this
    replaced the older watch-only `[watch]` tag). WATCHES store their thread number as a sentinel
    filter, so without a marker `s/3754911` is indistinguishable from a series whose filter text
    happens to be digits (both are real variants in the wild); symmetric markers also make the kind
    legible on SERIES rows at a glance."""
    spec = f"{row['board']}/{row['subject_filter']}"
    return f"{spec} [single]" if row["thread_num"] is not None else f"{spec} [multi]"


def _cmd_board_view(store: Store, multis: list[str], singles: list[str], markdown: bool = False, periods: list | None = None) -> int:
    """Print a subscription's stored posts to stdout — pure-DB, never touches the network.

    `periods` (an optional time selector, exactly one) filters rows to those windows; None shows
    every stored post, as before.

    Board sibling of `_cmd_view`: all specs are validated first (unknown → ConfigError before any
    output), targets dedupe on channel id with insertion order preserved (-m targets ahead of -s ones;
    an alias and its pair form of one subscription collapse to a single section), and file-only posts
    (the board analog of media-only) are skipped but counted in the header so nothing hides silently.
    Targets are KIND-ADDRESSED: `_resolve_series_target` for `-m`, `_resolve_watch_target` for `-s` —
    wrong-kind inputs raise strict ConfigErrors naming the right flag before any output.
    Output is thread-grouped — one section per numbered thread ordered by OP-post datetime (never
    the thread number), each chronological inside, the same structure the digest prompt/tails use:
    `--- Thread: <subject> (#<num>) ---` separators plain / H2 headings with -M. Plain mode prints
    `[#<post_num> | <local timestamp>]` entries — no author segment ever, because 2ch exposes no
    reliable authorship; markdown mode adds an H1 head and bare `### <id>` headings with italic
    timestamps via the shared digest.posts_markdown renderer (rows shaped by digest.board_post_rows),
    which additionally wraps 2ch `>><post id>` reply refs as `>>[#<id>](#<id>)` anchors.
    Blank lines inside one post collapse on every surface (render-time only). v0.51: an explicit
    target on a FILTERED subscription is allowed with a stderr bypass narration, and SERIES threads
    marked filtered drop out of the grouping with a hidden-count annotation (no bypass at thread
    granularity; watch rows have no thread-level gate — their entity flag alone decides)."""
    from .digest import _board_md_links, board_post_rows, board_sections, post_line, posts_markdown

    targets: dict[int, object] = {}  # channel_id -> row; insertion order preserved for output order
    unknown: list[str] = []
    for resolver, raws in ((_resolve_series_target, multis), (_resolve_watch_target, singles)):
        for raw in raws or ():
            # wrong-kind inputs raise strict ConfigErrors here (exit 2 before any output); garbage watch
            # syntax propagates from parse_watch_spec inside _resolve_watch_target the same way.
            row = resolver(store, str(raw))
            if row is None:
                unknown.append(str(raw).strip())
            else:
                targets.setdefault(int(row["id"]), row)
    if unknown:
        raise ConfigError(
            f"no such stored board subscription(s): {', '.join(sorted(set(unknown)))} — nothing shown. "
            "Subscribe one first with `tgdigest board sub -m BOARD/SUBJECT-FILTER -a <alias>` "
            "(series) or `-s 2ch thread URL / BOARD/THREAD-NUM -a <alias>` (watch)"
        )

    for row in targets.values():
        cid = int(row["id"])
        label = f"{row['alias']} ({_board_spec_cell(row)})"   # kind-aware cell — carries the [single]/[multi] marker
        if int(row["disabled"]):
            print(
                f"warning: {row['alias']} is FILTERED — default-all `summarize` skips its digest; "
                f"shown here because explicitly targeted",
                file=sys.stderr,
            )
        rows = store.board_posts(cid)
        if periods:
            rows = [r for r in rows if _in_periods(str(r["date"] or ""), periods)]
        # v0.51 thread-level gate (SERIES only): posts stamped into filtered threads stay stored but
        # drop out of the grouping with a hidden-count annotation — no bypass at thread granularity.
        # Watches have no thread-level meaning: their entity flag alone decides.
        hidden = 0
        if row["thread_num"] is None:
            filt = {int(t["thread_num"]) for t in store.list_board_threads(cid) if int(t["disabled"])}
            if filt:
                visible_rows = [r for r in rows if int(r["thread_num"]) not in filt]
                hidden = len(rows) - len(visible_rows)
                rows = visible_rows
        kept = [r for r in rows if (r["text"] or "").strip()]
        skipped = len(rows) - len(kept)

        if not kept:
            if periods and not rows:
                note = "no posts in the selected period"
            elif not rows:
                note = f"all {hidden} post(s) sit in filtered thread(s)" if hidden else "no posts stored"
            else:
                note = f"no text posts stored ({skipped} file-only)"
            print(f"{label} — {note}")
            print()
            continue

        head = f"{label} — {len(kept)} post(s), oldest first"
        if hidden:
            head += f" · {hidden} post(s) hidden in filtered thread(s)"
        if skipped:
            head += f" · {skipped} file-only skipped"

        shaped = board_post_rows(kept)  # message_id = board-wide post num; thread_num drives grouping; no sender/reply keys
        meta = {int(t["thread_num"]): (str(t["subject"] or ""), str(t["created_ts"] or "")) for t in store.list_board_threads(cid)}
        sections = board_sections(shaped, meta)  # OP-datetime order — the structure digests prompt/tail with too
        if markdown:
            print(f"# {head}")
            # H2 thread headings over bare-`### <id>` entries; board linkify hook also wraps `>>` reply refs
            print(posts_markdown(shaped, sections=sections, section_heading="", linkify=_board_md_links))
        else:
            # post_line(row, 0): no truncation — per_post_char_limit is a prompt knob, not a reading one.
            parts = [f"--- {lab} ---\n\n" + "\n\n".join(post_line(r, 0) for r in grp) for lab, grp in sections]
            print(head)
            print("\n\n".join(parts))  # blank line between posts; separators delimit threads
        print()
    return 0


def _remove_board_subs(store: Store, multis, singles, *, dry_run: bool = False) -> None:
    """Delete stored subscriptions atomically (v0.50's `board unsub`).

    Every spec is validated before anything is deleted — one unknown removes nothing at all (rule 12).
    Targets are KIND-ADDRESSED like view/summarize (`_resolve_series_target` for -m, `_resolve_watch_target`
    for -s): wrong-kind inputs raise strict ConfigErrors naming the right flag before any work. Targets
    dedupe on channel id with insertion order preserved (-m ahead of -s; an alias and its pair form of one
    subscription collapse to a single removal). `dry_run` performs the identical validation, then reports
    each planned action prefixed 'Would remove' — subscription, posts and thread rows all stay put."""
    targets: dict[int, object] = {}  # channel_id -> enriched row; insertion order preserved (-m ahead of -s)
    unknown: list[str] = []
    for resolver, raws in ((_resolve_series_target, multis), (_resolve_watch_target, singles)):
        for raw in raws or ():
            # wrong-kind inputs raise strict ConfigErrors here (exit 2 before anything is deleted); garbage
            # watch syntax propagates from parse_watch_spec inside _resolve_watch_target the same way.
            row = resolver(store, str(raw))
            if row is None:
                unknown.append(str(raw).strip())
            else:
                targets.setdefault(int(row["id"]), row)
    if unknown:
        raise ConfigError(
            f"no such stored board subscription(s): {', '.join(sorted(set(unknown)))} — nothing removed "
            "(see `tgdigest board subs` for what is stored)"
        )

    # The kind-addressed resolvers return bare table rows (SELECT *); the report line needs post_count,
    # which only the listing query computes — re-read targets through it by id.
    enriched = {int(r["id"]): r for r in store.list_board_channels()}
    for cid in targets:
        row = enriched[cid]
        if not dry_run:
            store.remove_board_channel(cid)  # posts + thread rows cascade (FK ON DELETE CASCADE)
        verb = "Would remove" if dry_run else "Removed"   # kind-aware identity — every row carries its [single]/[multi] marker
        print(
            f"{verb} {_board_spec_cell(row)} (alias {row['alias']}) "
            f"— {row['post_count']} post(s)"
        )

    if dry_run:
        print("Dry run — nothing removed")


def _cmd_board_subscriptions(settings: Settings, show_all: bool = False) -> int:
    """Subscription inventory with per-thread detail — pure DB, zero network (v0.50: listing-only —
    removal lives in `board unsub`).

    One header row per subscription (alias-sorted, carrying spec + post count + latest post + last
    fetch), followed by indented thread lines sorted by OP time — the same key view/digest sections
    use, never the thread number. Active threads only by default; `--all` adds frozen ones marked
    `[inactive]`. Thread lines are pure-DB inventory (v0.49: no browser URLs here — `board list` is
    where they live), with an aligned ellipsized subject column and `op … → last …` stamps derived
    from stored posts. Unlike Telegram channels a board subscription always carries its deterministic
    alias (assigned at subscribe time, never NULL), so there is no fill-hint footer here."""
    def spec(r) -> str:
        return _board_spec_cell(r)   # kind-aware cell — every row carries its [single]/[multi] marker

    with Store(settings.paths.db) as store:
        rows = store.list_board_channels()

        if not rows:
            print("No board subscriptions stored yet. Add one with e.g.:  tgdigest board sub -m 's/GNULinux thread' -a <alias>")
            return 0

        # v0.51 state markers on header rows — `[x]` visible / `[ ]` filtered, topics-style; the
        # marker rides INSIDE the ALIAS cell so every column stays aligned across all rows.
        toks = [f"{'[ ]' if int(r['disabled']) else '[x]'} {r['alias']}" for r in rows]
        alias_w = max(len(t) for t in toks) + 2
        spec_w = max(len(spec(r)) for r in rows) + 2

        # Precompute every thread line before printing anything, so the subject column aligns across
        # ALL subscriptions (v0.49). One pass per subscription over stored posts yields both the
        # count and each thread's latest-post stamp — pure DB, no listings involved. v0.49 also drops
        # the browser URL from these lines entirely (`board list` keeps it; nothing here is clickable
        # anymore), and a missing subject renders as "—" like Telegram's title column does.
        blocks: list[tuple[object, list[tuple[int, str, str, str, str, int]]]] = []
        subj_w = 0
        for r in rows:
            counts: dict[int, int] = {}
            lasts: dict[int, str] = {}   # thread_num -> latest stored post date (ISO strings compare safely)
            for p in store.board_posts(int(r["id"])):
                tn = int(p["thread_num"])
                counts[tn] = counts.get(tn, 0) + 1
                d = str(p["date"] or "")
                if d > lasts.get(tn, ""):
                    lasts[tn] = d
            items = []
            for t in store.list_board_threads(int(r["id"]), include_inactive=show_all):
                tn = int(t["thread_num"])
                # v0.51: thread-level visibility state leads the line ([x] visible / [ ] filtered —
                # same spelling as Telegram's topic lines); the freeze marker keeps riding right
                # after the number, so a frozen AND filtered thread shows both states.
                state = "[ ]" if int(t["disabled"]) else "[x]"
                mark = "" if int(t["active"]) else " [inactive]"
                subject = _ellipsis(str(t["subject"]).strip() or "—")   # empty cached subject -> no duplicate token
                subj_w = max(subj_w, len(subject))
                items.append((tn, f"{state} #{tn}{mark}", subject, _fmt_ts(t["created_ts"]), _fmt_ts(lasts.get(tn)), counts.get(tn, 0)))
            blocks.append((r, items))

        print(f"{'ALIAS':<{alias_w}} {'SPEC':<{spec_w}} {'POSTS':>6}  {'LATEST POST':>16}  LAST FETCH")
        for (r, items), tokcell in zip(blocks, toks):
            latest = _fmt_ts(r["latest_post"])
            fetched = _fmt_ts(r["last_fetched_at"]) if r["last_fetched_at"] else "never"
            print(f"{tokcell:<{alias_w}} {spec(r):<{spec_w}} {r['post_count']:>6}  {latest:>16}  {fetched}")
            for tn, num_cell, subject, op_s, last_s, n in items:   # OP-time ascending (thread number never orders)
                print(f"    {num_cell}  {subject:<{subj_w}}  op {op_s} → last {last_s} · {n} post(s)")
            if not items and not show_all:
                print("    (no active threads)")
    return 0


_BOARD_ENTITY_ERROR_BARE = (
    "`@` flips ONE subscription's filter — pick it with `tgdigest board subs -e -m <series alias>` or "
    "`-s <watch spec>` (this listing toggles subscriptions by position)"
)


def _cmd_board_subs_edit(store: Store, spec: str | None, *, kind: str) -> int:
    """`board subs -e`: the board counterpart of telegram's `subs -e` visibility-toggle surface (v0.56).

    Kind-addressed like every other board target surface: `-m SERIES-ALIAS` resolves through
    `_resolve_series_target`, `-s WATCH` through `_resolve_watch_target` — wrong-kind inputs raise strict
    ConfigErrors naming the right flag in BOTH directions before any output, garbage pair/URL syntax
    propagates from the parsers (exit 2), unknown specs rc-2 with subscribe hints. NO spec at all is the
    bare all-subscriptions toggle (`_board_subs_toggle_all`, pure DB). The single-subscription surface
    flips `board_channels.disabled` / `board_threads.disabled` instantly and reversibly — toggling never
    touches stored posts, and COLLECTION never consults any flag (v0.55's rule-16 contract): filtered subs
    still sync/catch up on every run, only their digests skip."""
    if spec is None:
        return _board_subs_toggle_all(store)
    resolver = _resolve_series_target if kind == "series" else _resolve_watch_target
    row = resolver(store, spec)   # wrong-kind/guidance ConfigErrors propagate (exit 2 before any work)
    if row is None:
        raise ConfigError(
            f"{str(spec).strip()!r} is not a stored board {'series' if kind == 'series' else 'watch'} — "
            "`board subs -e` manages stored subscriptions only; subscribe one with "
            "`tgdigest board sub -m BOARD/SUBJECT-FILTER -a <alias>` (series) or "
            "`-s 2ch thread URL / BOARD/THREAD-NUM -a <alias>` (watch)"
        )
    return _board_subs_toggle_one(store, row)


def _board_subs_toggle_all(store: Store) -> int:
    """Bare `board subs -e` (no target): the top-level visibility toggle over EVERY stored subscription —
    the board twin of telegram's bare `-e` form.

    Pure DB like `subs` — zero network by construction: one row per stored subscription in the SAME order
    the plain listing prints (`list_board_channels`'s alias order), `[pos] · [x]/[ ] · <alias> (<spec cell>)
    · N post(s)`, then a single prompt for positions/ranges to flip. Each named sub XOR-flips its entity
    filter and is reported from the PRE-flip state; everything validates BEFORE any write, so garbage moves
    nothing (rc-2 zero residue). `@` is rejected here pointing at -m/-s — no single subscription exists in
    a multi-row listing. Empty input/EOF just lists (rc 0); an empty store prints the honest note and stops."""
    entries = [{
        "alias": str(r["alias"]),
        "spec": _board_spec_cell(r),
        "posts": int(r["post_count"]),
        "disabled": bool(int(r["disabled"])),
        "cid": int(r["id"]),
    } for r in store.list_board_channels()]

    if not entries:
        print("No board subscriptions stored yet. Add one with e.g.:  tgdigest board sub -m 's/GNULinux thread' -a <alias>")
        return 0

    n_filtered = sum(1 for e in entries if e["disabled"])
    head = f"Stored subscriptions — {len(entries)} total, {n_filtered} FILTERED" if n_filtered else \
           f"Stored subscriptions — {len(entries)} total, none filtered"
    print(f"{head}:", flush=True)
    for pos, e in enumerate(entries, 1):
        mark = "[ ]" if e["disabled"] else "[x]"
        print(f"  [{pos}] · {mark} · {e['alias']} ({e['spec']}) · {e['posts']} post(s)", flush=True)

    try:
        raw = input("Positions (1,3) or ranges (2..4) toggle subscription filters; Enter changes nothing: ").strip()
    except (EOFError, KeyboardInterrupt):
        print("No change — nothing toggled.")
        return 0
    if not raw:
        print("No change — nothing toggled.")
        return 0

    n_by_pos = {pos: e["cid"] for pos, e in enumerate(entries, 1)}
    picked, _ = _parse_filter_selection(
        raw, n_by_pos, len(entries), allow_entity=False, entity_error=_BOARD_ENTITY_ERROR_BARE)
    if not picked:                       # e.g. only `@`-less whitespace reached here — defensive
        print("No change — nothing toggled.")
        return 0

    by_cid = {e["cid"]: e for e in entries}   # PRE-flip states drive the report wording, as everywhere else
    newly_filtered: list[int] = []
    for cid in sorted(picked):
        e = by_cid[cid]
        store.set_board_channel_disabled(cid, not e["disabled"])   # XOR flip — instantly reversible
        state = "filtered" if not e["disabled"] else "visible"
        print(f"  {e['alias']} ({e['spec']}) — {state}", flush=True)
        if not e["disabled"]:
            newly_filtered.append(cid)

    print(f"Toggled {len(picked)} subscription(s).", flush=True)
    if newly_filtered:
        print("FILTERED subscriptions still sync like any other; default-all summarize skips their "
              "digests until re-enabled — stored content never changes either way.")
    return 0


def _board_subs_toggle_one(store: Store, row) -> int:
    """One subscription's `board subs -e` toggle surface — the board twin of telegram's `-e -c SPEC`.

    SERIES: leading [@] entity row (state + total posts), then every known thread — cached lifecycle rows
    UNION distinct post-stamped nums, pure DB and ascending by thread number (deterministic position
    identity; the plain listing orders threads by OP time instead, and telegram's edit mode diverges from
    its own listing order the same way) as `[pos] · [x]/[ ] · #num «subject» [inactive]? · N post(s)` —
    frozen threads stay visible and toggleable exactly like telegram keeps closed/vanished topics there.
    WATCHES manage ENTITY-ONLY (rule 16: their entity flag alone decides — the watched thread never gets a
    position, digits are honest garbage). Positions/ranges/`@` flip instantly and reversibly; validation
    runs before ANY write, so garbage leaves threads AND entity untouched. Toggling never touches stored
    posts and no collection path consults any flag (v0.55): flagged content stays in SQLite and keeps
    syncing; a post-stamped num with no lifecycle row materializes one on flip via the same derivation as
    the legacy backfill (empty subject, OP time = MIN(post date)) instead of fabricating "now"."""
    cid = int(row["id"])
    is_series = row["thread_num"] is None
    label = str(row["alias"])
    cell = _board_spec_cell(row)
    channel_filtered = bool(int(row["disabled"]))     # the ENTITY filter state — PRE-flip wording below depends on it
    filtered_note = ", subscription FILTERED" if channel_filtered else ""

    # Post totals come from stored posts directly, never the resolver's row shape (the by-alias/pair
    # lookups are plain SELECTs without inventory joins) — one pass serves both kinds.
    all_posts = store.board_posts(cid)
    total_posts = len(all_posts)

    cached: dict[int, object] = {}
    counts: dict[int, int] = {}
    known: list[int] = []
    if is_series:
        for t in store.list_board_threads(cid):       # include_inactive defaults True — frozen ones toggle too
            cached[int(t["thread_num"])] = t
        for p in all_posts:
            tn = int(p["thread_num"])
            counts[tn] = counts.get(tn, 0) + 1
        known = sorted(set(cached) | set(counts))     # ascending by thread number — stable list positions

    if not is_series:
        head = f"Watch {label} ({cell}) — no per-thread toggles, entity filter only{filtered_note}:"
    elif known:
        head = f"Series {label} ({cell}) — {len(known)} thread(s){filtered_note}:"
    else:
        head = f"Series {label} ({cell}) — no tracked threads{filtered_note}:"
    print(head, flush=True)

    # The entity row leads the list: `@` occupies the numeric-position slot and flips board_channels.disabled.
    ent_mark = "[ ]" if channel_filtered else "[x]"
    print(f"  [@] · {ent_mark} · whole subscription · {total_posts} post(s)", flush=True)

    pre_disabled: dict[int, bool] = {}
    n_by_pos: dict[int, int] = {}
    for pos, tn in enumerate(known, 1):
        n_by_pos[pos] = tn
        t = cached.get(tn)
        dis = bool(int(t["disabled"])) if t is not None else False   # absence of a lifecycle row = enabled (membership semantics)
        pre_disabled[tn] = dis
        mark = "[ ]" if dis else "[x]"
        bits = [f"[{pos}]", mark, f"#{tn}"]
        subject = str(t["subject"]).strip() if t is not None else ""
        if subject:
            bits.append(_ellipsis(subject))
        if t is not None and not int(t["active"]):
            bits.append("[inactive]")
        bits.append(f"{counts.get(tn, 0)} post(s)")
        print("  " + " · ".join(bits), flush=True)

    prompt = ("Positions (1,3), ranges (2..4) or @ = whole subscription; Enter changes nothing: " if known
              else "@ flips this subscription's filter; Enter changes nothing: ")
    try:
        raw = input(prompt).strip()
    except (EOFError, KeyboardInterrupt):
        print("No change — nothing toggled.")
        return 0
    if not raw:
        print("No change — nothing toggled.")
        return 0

    # Everything validates BEFORE any write — garbage leaves threads AND entity exactly as they were.
    picked, flip_entity = _parse_filter_selection(
        raw, n_by_pos, len(known), noun="threads", entity_word="subscription")
    new_filtered = (not channel_filtered) if flip_entity else channel_filtered

    for tn in sorted(picked):
        if tn not in cached:
            # Post-stamped-only num with no lifecycle row (hand-edited-DB territory — sync always adopts):
            # materialize one first so the flip has something to act on. set_board_thread_disabled is a bare
            # UPDATE and would silently no-op against a missing row.
            first = store.thread_first_post_date(cid, tn)
            if not first:   # unreachable by union construction (a post-stamped num always has posts); refuse clean rather than corrupt created_ts
                raise ConfigError(
                    f"thread #{tn} has no lifecycle row and no stored-post evidence — cannot toggle it")
            store.adopt_board_thread(cid, tn, "", first)
        store.set_board_thread_disabled(cid, tn, not pre_disabled[tn])   # XOR flip — instantly reversible
    if flip_entity:
        store.set_board_channel_disabled(cid, new_filtered)

    if flip_entity:
        state = "filtered" if not channel_filtered else "visible"  # PRE-flip wording, as threads below
        print(f"  whole subscription — {state}", flush=True)
    for tn in sorted(picked):
        state = "enabled" if pre_disabled[tn] else "disabled"   # the report names the NEW state: was dark ⇒ now lit, and vice versa
        t = cached.get(tn)
        subject = str(t["subject"]).strip() if t is not None else ""
        name = f"#{tn}" + (f" «{_ellipsis(subject)}»" if subject else "")
        print(f"  {name} — {state}", flush=True)

    acted: list[str] = []
    if picked:
        acted.append(f"{len(picked)} thread(s)")
    if flip_entity:
        acted.append("the subscription filter")
    print(f"Toggled {' + '.join(acted)}.", flush=True)
    if flip_entity and new_filtered:
        print("FILTERED subscriptions still sync like any other; default-all summarize skips their "
              "digests until re-enabled — stored content never changes either way.")
    elif picked:
        print("Filtered threads' posts stay stored and hidden from view/summarize grouping until "
              "re-enabled — run this command again to flip back.")
    return 0


def _print_board_listing(board_code: str, summaries) -> None:
    """Table rendering for `board list` — one row per listed thread, oldest OP first.

    Listings can repeat entries (documented api2ch behavior), so they dedupe by thread num exactly
    like sync does; the sort key is the namespace-wide one — OP-post datetime ascending, never the
    thread number (num breaks ties deterministically). Timestamps render system-local like every
    other surface, and URLs derive display-time via boards.thread_url (nothing stored, nothing to
    stale). Empty listing prints an honest note instead of a bare header."""
    seen: dict[int, object] = {}
    for s in summaries:
        seen.setdefault(int(s.num), s)
    ordered = sorted(seen.values(), key=lambda s: (int(s.timestamp), int(s.num)))
    if not ordered:
        print(f"Board {board_code}: no threads listed")
        return

    def local(epoch) -> str:  # epoch seconds → system-local wall clock, same shape as _fmt_ts output
        return dt.datetime.fromtimestamp(int(epoch)).strftime("%Y-%m-%d %H:%M")

    rows = [(s, str(s.subject or "").strip()) for s in ordered]
    num_w = max(len(str(s.num)) for s, _ in rows) + 2
    subj_w = max([len("SUBJECT")] + [len(subj) for _, subj in rows]) + 2
    print(f"Board {board_code} — {len(rows)} thread(s), oldest OP first")
    print(f"{'NUM':>{num_w}}  {'SUBJECT':<{subj_w}}  {'POSTS':>6}  {'OP':<16}  {'LAST HIT':<16}  URL")
    for s, subj in rows:
        print(
            f"{s.num:>{num_w}}  {subj:<{subj_w}}  {int(s.posts_count):>6}  "
            f"{local(s.timestamp):<16}  {local(s.lasthit):<16}  {thread_url(board_code, int(s.num))}"
        )


async def _board_listing_phase(board_code: str) -> list:
    """One listing fetch for `board list` — client lifecycle mirrors every other board surface."""
    from . import boards as bdmod

    try:
        client = bdmod.create_board_client()
    except ImportError as exc:  # api2ch missing despite the declared dependency — clean hint, no traceback
        raise ConfigError(
            f"the board provider needs the api2ch package ({exc}) — reinstall with `.venv/bin/python -m pip install -e .`"
        ) from None
    try:
        resp = await client.threads(board_code)
    except Exception as exc:  # noqa: BLE001 — mirror failure surfaces clean (rule 10), never a traceback
        raise ConfigError(f"board listing for '{board_code}' failed: {exc}") from None
    finally:
        await client.close()
    return list(resp.threads)


def _cmd_board_list(board_code: str) -> int:
    """`board list --board CODE` — live thread discovery; pure read, no DB and nothing stored."""
    summaries = asyncio.run(_board_listing_phase(board_code))
    _print_board_listing(board_code, summaries)
    return 0


async def _board_sync_phase(store: Store, rows, *, to_stderr: bool = False) -> set[int]:
    """One async catch-up phase for `board summarize` — client lifecycle mirrors subscribe's.

    Each queued subscription gets exactly ONE sync pass covering the whole multi-day selection (ids
    are monotonic per thread, so one successful pass after a period's end makes that period complete).
    Per-subscription failures print ERROR lines and continue with the others — an unrefreshable
    subscription is simply left out of `synced` and skipped at digest time rather than digested from
    stale data. The client is closed in finally even when a pass fails. Sync result lines go to
    stderr when `to_stderr` (summarize --stdout mode only)."""
    from . import boards as bdmod

    try:
        client = bdmod.create_board_client()
    except ImportError as exc:  # api2ch missing despite the declared dependency — clean hint, no traceback
        raise ConfigError(
            f"the board provider needs the api2ch package ({exc}) — reinstall with `.venv/bin/python -m pip install -e .`"
        ) from None
    synced: set[int] = set()
    try:
        for row in rows:
            try:
                res = await bdmod.sync_board(client, store, row)
            except Exception as exc:  # noqa: BLE001 — one bad subscription cannot abort the phase
                print(
                    f"ERROR syncing {row['board']}/{row['subject_filter']} ({row['alias']}): {exc}",
                    file=sys.stderr,
                    flush=True,
                )
                continue
            synced.add(int(row["id"]))
            # Same phrasing as `board sub`'s result line, so board sync narration is uniform;
            # lifecycle churn (freeze/reactivate) only shows up when there IS churn.
            line = f"  {res.alias}: adopted {len(res.adopted_threads)} thread(s), +{res.new_posts} post(s)"
            if res.deactivated:
                line += f", froze {len(res.deactivated)}"
            if res.reactivated:
                line += f", resumed {len(res.reactivated)}"
            print(line, file=sys.stderr if to_stderr else None, flush=True)
    finally:
        await client.close()
    return synced


def _run_board_summarize(settings: Settings, store: Store, args: argparse.Namespace, *, printed_before: int = 0) -> tuple[int, int]:
    """Resolve the day selection into periods, sync subscriptions that will actually be digested, then digest them.

    Board sibling of `_run_summarize` with the same contracts: every selector contributes days to one
    union; by default each selected day gets its own digest (chronological) under out/<label>/, and
    A scope whose output file already exists is skipped outright for that period — no sync, no LLM call —
    unless `-f` asks for regeneration (an existing digest is a user artifact). Unlike Telegram there are
    no topic slots and aliases never change after subscribe, so kind-addressed targets (`-m` series /
    `-s` watch; none given = every stored subscription) resolve in ONE pass: unknown ones
    report ERROR lines immediately and count as failures (never auto-subscribed), known ones queue for
    catch-up while ANY selected period still lacks their file. One successful uncapped sync per
    subscription then covers the whole window; a subscription whose sync fails is skipped — summarizing
    stale or partial data would be misleading. The entity-level FILTERED flag shapes READ output only
    (v0.55): default-all runs still SYNC every filtered subscription — ungated, so its data never goes
    stale — but skip its digest (one honest stdout line each); explicit -m/-s targets bypass with a
    stderr narration."""
    from .digest import board_output_path, summarize_board

    periods = resolve_periods(args)
    stdout_mode, write_file, tts = _summarize_output_flags(args)
    _print_period_opener(periods, to_stderr=stdout_mode)
    force = bool(getattr(args, "force", False))

    # Resolve ALL targets first (garbage/wrong-kind syntax raises ConfigError → exit 2 before any work);
    # targets dedupe on channel id so one subscription reached through several forms collapses to a single scope.
    # Kind-addressed: -m takes series aliases, -s watch aliases/pairs/URLs; no targets = every stored row
    # (unchanged default — the blanket catch-up contract covers all of them). Unknown specs stay lenient
    # here (ERROR line + counted failure), exactly like before.
    candidates: list[object] = []
    seen_ids: set[int] = set()
    failures = 0
    filtered = 0   # v0.55: default-path FILTERED subs whose DIGEST is skipped — sync still runs, reported once each below
    multis = getattr(args, "multis", None) or []
    singles = getattr(args, "singles", None) or []
    default_path = not (multis or singles)   # no targets given: every stored subscription (v0.55 collection contract)
    if multis or singles:
        for resolver, raws in ((_resolve_series_target, multis), (_resolve_watch_target, singles)):
            for raw in raws:
                row = resolver(store, str(raw))
                if row is None:
                    failures += 1
                    print(
                        f"ERROR {str(raw).strip()}: not a stored board subscription — skipping. "
                        "Subscribe it first with `tgdigest board sub -m BOARD/SUBJECT-FILTER -a <alias>` "
                        "(series) or `-s 2ch thread URL / BOARD/THREAD-NUM -a <alias>` (watch)",
                        file=sys.stderr,
                    )
                    continue
                if int(row["disabled"]):
                    print(
                        f"warning: {row['alias']} is FILTERED — default-all runs still sync it but skip "
                        f"its digest; included here because explicitly targeted",
                        file=sys.stderr,
                    )
                cid = int(row["id"])
                if cid not in seen_ids:
                    seen_ids.add(cid)
                    candidates.append(row)
    else:
        # v0.55: EVERY stored subscription joins the default enumeration — FILTERED ones still SYNC
        # (the gate below never applies to them); only their digest is skipped in the loop, reported
        # once each here (explicit -m/-s targets bypass with narration above).
        for r in store.list_board_channels():
            if int(r["disabled"]):
                filtered += 1
                print(f"[{r['alias']}] FILTERED — catching up; digest skipped",
                      file=sys.stderr if stdout_mode else None, flush=True)
            candidates.append(r)

    # Skip gate: a subscription is caught up only while SOME selected period still lacks its digest
    # file (multi-day backfill syncs once and digests only the missing days). Board aliases are fixed,
    # so every path is definite here — no deferred resolution like Telegram's topic slots. v0.55:
    # default-path FILTERED scopes bypass this gate entirely — their data keeps flowing in regardless
    # of digest state (collection never consults a filter).
    to_sync = []
    for row in candidates:
        ungated = default_path and int(row["disabled"])
        # --last-hours windows and --no-file runs bypass the gate (no stable file to check).
        if not ungated and write_file and not force \
                and not any(getattr(pe, "hour_window", False) for pe in periods) \
                and all(
            board_output_path(settings, str(row["alias"]), pe).exists() for pe in periods
        ):
            continue  # every selected day already digested — nothing to sync or regenerate
        to_sync.append(row)

    synced_ids: set[int] = set()
    if to_sync:
        print(f"Catching up {len(to_sync)} subscription(s) from the board before summarizing ...",
              file=sys.stderr if stdout_mode else None, flush=True)
        try:
            synced_ids = asyncio.run(_board_sync_phase(store, to_sync, to_stderr=stdout_mode))
        except Exception as exc:  # noqa: BLE001 — e.g. missing api2ch / mirror down; skip unrefreshable ones
            print(
                f"ERROR catching up {len(to_sync)} subscription(s) from the board: {exc} — "
                "check network/mirror access; unrefreshable subscriptions will be skipped",
                file=sys.stderr,
            )
    sync_queued = {int(r["id"]) for r in to_sync}

    digested = 0
    skipped = 0
    printed = printed_before  # digests already emitted to stdout (separates successive --stdout digests with ---)
    for period in periods:  # chronological; split mode yields one period per selected day
        for row in candidates:
            cid = int(row["id"])
            alias = str(row["alias"])
            # v0.55: a default-path FILTERED scope never digests — its one report already went out at
            # enumeration time. It still runs the sync-failure gate below (a failed catch-up counts
            # exactly like any other subscription's — filters are cosmetic and cut both ways), but
            # skips the existence gate too: an "exists — skipping" line would describe a digest that
            # can never happen. Explicit -m/-s targets bypass everything here, as always.
            filtered_scope = default_path and int(row["disabled"])
            existing = board_output_path(settings, alias, period)
            if not filtered_scope and write_file and not force \
                    and not getattr(period, "hour_window", False) and existing.exists():
                skipped += 1
                print(f"[{alias}] {existing} exists — skipping (-f to regenerate)",
                      file=sys.stderr if stdout_mode else None, flush=True)
                continue
            if cid in sync_queued and cid not in synced_ids:
                failures += 1
                print(
                    f"ERROR {alias}: needs a board sync before summarizing but it failed — skipping "
                    "(re-run after fixing the mirror/network problem)",
                    file=sys.stderr,
                )
                continue
            if filtered_scope:
                continue   # caught up but never digested on the default path (v0.55)
            try:
                result = summarize_board(
                    settings, store, row, period,
                    tts=tts, write_file=write_file, to_stdout=stdout_mode,
                )
                if result:
                    digested += 1
                    if stdout_mode:
                        # --tts digests start with a spoken lead-in naming window+source, so a
                        # `---` separator would only be read aloud as noise — separate by a blank
                        # line alone (the lead-in marks the new section audibly); other stdout
                        # modes keep the markdown separator.
                        if printed:
                            if not tts:
                                print("---", flush=True)
                            else:
                                print()  # blank line only — digests must not run together
                        sys.stdout.write(result[0])
                        printed += 1
            except Exception as exc:  # noqa: BLE001 — keep going with other targets
                failures += 1
                print(f"ERROR digesting {alias}: {exc}", file=sys.stderr)

    done = f"Done: {digested} digest(s) " + ("printed" if not write_file else
                                            ("written and printed" if stdout_mode else "written"))
    if skipped:
        done += f", {skipped} skipped (digest exists)"
    if filtered:
        done += f", {filtered} filtered"
    print(done + f", {failures} error(s).", file=sys.stderr if stdout_mode else None)
    return (1 if failures else 0), printed


# --- global (cross-provider) commands --------------------------------------------------

def _run_global(settings: Settings, args: argparse.Namespace) -> int:
    """Dispatch for the top-level global leaves — no provider stamp by construction."""
    if args.command == "update":
        return _global_update(settings)
    if args.command == "summarize":
        return _global_summarize(settings, args)
    if args.command == "subs":
        return _global_subscriptions(settings, show_all=getattr(args, "show_all", False))
    if args.command == "export":
        return _global_export(settings, args.path)
    if args.command == "import":
        return _global_import(settings, args.path)
    if args.command == "cleanup":
        return _global_cleanup(settings, dry_run=getattr(args, "dry_run", False),
                               keep_days=getattr(args, "keep_days", CLEANUP_RETENTION_DAYS))
    raise ConfigError(f"unknown global command {args.command!r}")  # argparse guards this; defensive only


def _global_update(settings: Settings) -> int:
    """Catch up EVERYTHING stored — telegram channels plus board series/watches — in one pass.

    No specifiers by design: the telegram phase is `_refresh_tasks(store, [])` default-all (every
    stored channel, whole) with an uncapped catch-up; the board phase syncs every stored subscription.
    The phases are INDEPENDENT — a total failure of one prints an ERROR line and the other still runs
    (the same leniency `_run_summarize` already applies to its fetch phase): `tgdigest update` always
    does as much as it can and reports the rest."""
    with Store(settings.paths.db) as store:
        tg_tasks, _unknown = _refresh_tasks(store, [])  # default-all; no specs => unknown is always []
        bd_rows = list(store.list_board_channels())
        if not tg_tasks and not bd_rows:
            print(
                "Nothing stored yet — nothing to update. Add subscriptions with:  "
                "tgdigest telegram sub -c @username -a <alias>   or   "
                "tgdigest board sub -m 's/GNULinux thread' -a <alias>",
                flush=True,
            )
            return 0

        errors = 0
        tg_ok = 0
        if tg_tasks:
            print("Telegram:", flush=True)
            try:
                results, failures = asyncio.run(_fetch_phase(settings, store, tg_tasks, mode="catchup"))
                tg_ok = len(results)
                errors += failures
            except Exception as exc:  # noqa: BLE001 — credentials/proxy down; the board phase still runs
                print(
                    f"ERROR catching up {len(tg_tasks)} telegram target(s): {exc} — check credentials/proxy",
                    file=sys.stderr, flush=True,
                )
                errors += len(tg_tasks)  # nothing synced when the client itself never came up
        bd_ok = 0
        if bd_rows:
            if tg_tasks:
                print()  # breathing room between the two providers' output on one screenful
            print("Board subscriptions:", flush=True)
            synced: set[int] = set()
            try:
                synced = asyncio.run(_board_sync_phase(store, bd_rows))
            except Exception as exc:  # noqa: BLE001 — mirror/client failure; the telegram results stand
                print(
                    f"ERROR updating {len(bd_rows)} subscription(s) from the board: {exc}",
                    file=sys.stderr, flush=True,
                )
            bd_ok = len(synced)
            errors += len(bd_rows) - bd_ok

        print(
            f"Done: telegram {tg_ok}/{len(tg_tasks)} target(s), "
            f"board {bd_ok}/{len(bd_rows)} subscription(s) updated, {errors} error(s)."
        )
        return 1 if errors else 0


def _global_summarize(settings: Settings, args: argparse.Namespace) -> int:
    """Digest EVERYTHING stored — both providers — over one period selection.

    The orchestrators are reused verbatim: this parser carries no target flags, so each takes its
    default-all path (every stored telegram scope; every stored board subscription) with the usual
    skip-gates, catch-up plans and leniency intact. `resolve_periods` reads the same dest names on
    either surface, so a zero-selector or incomplete week/month is a clean exit-2 PeriodError before
    any work (whichever orchestrator resolves first raises — both would). Exit 1 if either provider
    had failures."""
    stdout_mode, _write_file, _tts = _summarize_output_flags(args)
    narr = sys.stderr if stdout_mode else None
    with Store(settings.paths.db) as store:
        print("Telegram:", file=narr, flush=True)
        rc_tg, printed_tg = _run_summarize(settings, store, args)
        print(file=narr)  # breathing room between the two providers' output on one screenful
        print("Board subscriptions:", file=narr, flush=True)
        # The telegram printed count carries into the board phase so the first board digest
        # is --- -separated from the last telegram one (no stray separator if either printed none).
        rc_bd, _printed_bd = _run_board_summarize(settings, store, args, printed_before=printed_tg)
    return 1 if (rc_tg or rc_bd) else 0


def _global_subscriptions(settings: Settings, *, show_all: bool = False) -> int:
    """Aggregate inventory: BOTH providers' subscription listings in one pass — telegram first, board second.

    Read-only by design: no `--remove` at the top level, because the alias pools are disjoint namespaces
    (rule 15) — a bare token can legitimately name subscriptions on both providers, so cross-provider
    removal would be ambiguous; kind-specific removal stays in the provider leaves where specs are
    unambiguous. Each section prints bit-for-bit what that provider's own `subs` command
    prints (pure DB, zero network), under the same phase banners as `_global_update`; empty stores yield
    each provider's honest "not yet stored" note. `--all` passes through to the BOARD side only — frozen
    threads marked `[inactive]`; telegram has no frozen concept and is unaffected."""
    print("Telegram:", flush=True)
    tg_rc = _cmd_subscriptions(settings)
    print()  # breathing room between the two providers' output on one screenful
    print("Board subscriptions:", flush=True)
    bd_rc = _cmd_board_subscriptions(settings, show_all=show_all)
    return max(tg_rc, bd_rc)  # pure listings — a nonzero rc from either side still surfaces


def _global_export(settings: Settings, path: str) -> int:
    """Write the subs manifest for EVERYTHING stored — pure DB read, zero network.

    Identity + tokens only (plus telegram disabled-topic state when non-empty): posts/history, the users
    cache and board lifecycle rows deliberately don't travel — they re-derive per subscription on first
    fetch/catch-up on the target machine, and neither do registration/freshness stamps (imported rows
    land with DB defaults: added now, fetched "never" until first sync). Serialization is deterministic
    with NO volatile fields at all — the same store always writes byte-identical output."""
    with Store(settings.paths.db) as store:
        data = build_manifest(store)
    write_manifest_file(path, data)
    tg_n = len(data["telegram"]["channels"])
    bd_n = len(data["boards"]["subscriptions"])
    if not tg_n and not bd_n:
        print(f"Nothing stored yet — wrote an empty manifest to {path}.", flush=True)
        return 0
    size = os.path.getsize(path)
    print(
        f"Wrote {path}: telegram {tg_n} channel(s), board {bd_n} subscription(s) ({size} bytes). "
        "On the target machine, merge it in with:  tgdigest import <file>",
        flush=True,
    )
    return 0


def _global_import(settings: Settings, path: str) -> int:
    """Merge a subs manifest into this database — atomic all-or-nothing (rule 12's pattern).

    Everything is validated and collision-checked BEFORE any write: entities whose identity already
    exists are skipped ("already stored", never patched), a token/pair held by a DIFFERENT holder
    aborts the whole import with zero residue, and the insert phase runs in one transaction. Fresh-
    machine story: `import`, then `tgdigest update` catches up every subscription from scratch."""
    data = read_manifest_file(path)
    with Store(settings.paths.db) as store:
        tg_ins, tg_skip, bd_ins, bd_skip = apply_manifest(store, data)
    print(
        f"Imported {path}: telegram {tg_ins} channel(s), board {bd_ins} subscription(s); "
        f"already stored (skipped): telegram {tg_skip}, board {bd_skip}.",
        flush=True,
    )
    return 0


def _global_cleanup(settings: Settings, *, dry_run: bool = False, keep_days: int = CLEANUP_RETENTION_DAYS) -> int:
    """Delete posts older than `keep_days` days from BOTH providers — pure DB, zero network.

    One all-or-nothing transaction (rule 12's shape): `posts` and `board_posts` strictly older than the
    UTC cutoff are pruned, then board thread lifecycle records left with ZERO stored posts are evicted —
    a thread that reappears is simply re-adopted fresh. Emptied scopes never strand the catch-up machinery:
    bookmarks/watermarks derive from remaining posts, so a postless channel window-bootstraps on its next
    update and watermark-less board threads top up via full fetches. Subscriptions, tokens, the users cache
    and digests already written in out/ are untouched artifacts; --dry-run previews identical counts with
    zero writes (the destructive-surface house rule)."""
    if keep_days < 1:
        raise ConfigError(f"--keep-days must be at least 1 — got {keep_days}")
    cutoff = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=keep_days)).isoformat()
    try:
        with Store(settings.paths.db) as store:
            counts = store.prune_older_than(cutoff, apply=not dry_run)
    except (sqlite3.Error, OSError) as exc:  # a locked/corrupt DB file is the only realistic failure — clean rc-1, never a traceback
        print(f"ERROR cleanup: {exc}", file=sys.stderr, flush=True)
        return 1

    verb = "Would prune" if dry_run else "Pruned"
    age = f"older than {keep_days} days"
    if not counts["posts"] and not counts["board_posts"]:
        print(f"Nothing to prune — no posts {age}.", flush=True)
        return 0
    print(f"{verb} {counts['posts']} telegram post(s) {age}.", flush=True)
    print(
        f"{verb} {counts['board_posts']} board post(s) {age}, evicting "
        f"{counts['thread_records']} empty thread record(s).",
        flush=True,
    )
    if dry_run:
        print("Dry run — nothing deleted.", flush=True)
    else:
        total = counts["posts"] + counts["board_posts"]
        print(f"Done: cleanup removed {total} post row(s); digests in out/ are untouched artifacts.", flush=True)
    return 0


def _run(args: argparse.Namespace) -> int:
    settings = load_settings()   # v0.57: discovery only — $TGDIGEST_CONFIG > ./config.toml > XDG default
    # Provider dispatch: each namespace stamps its own `provider` via set_defaults while the leaf
    # command overwrites args.command as parsing descends — both are known here. Every provider gets
    # its own branch and same-named leaves across namespaces can never collide.
    provider = getattr(args, "provider", None)
    if provider == "telegram":
        return _run_telegram(settings, args)
    if provider == "board":
        return _run_board(settings, args)
    return _run_global(settings, args)  # top-level global leaves (update/summarize/subs/export/import) — no provider stamp by construction


def _run_telegram(settings: Settings, args: argparse.Namespace) -> int:
    """Dispatch for the telegram namespace — args.command is the leaf name (login/fetch/...)."""

    if args.command == "subs":
        chan_spec = getattr(args, "chan_spec", None)
        if chan_spec is not None and not getattr(args, "edit", False):
            raise ConfigError("-c/--channel needs --edit — plain `telegram subs` is a read-only listing")
        if getattr(args, "edit", False):
            # v0.54: the old `filters` leaf folded into subs -e (chan_spec None = bare all-channels toggle)
            with Store(settings.paths.db) as store:
                return _cmd_filters(settings, store, chan_spec)
        # opens its own Store (like board subs — pure DB listing, zero network)
        return _cmd_subscriptions(settings)

    if args.command == "unsub":
        specs = getattr(args, "specs", None) or []
        if not specs:  # required=True normally guarantees this; belt-and-braces for direct calls
            raise ConfigError("telegram unsub needs at least one -c SPEC — see `tgdigest telegram subs`")
        with Store(settings.paths.db) as store:
            _remove_tg_subs(store, specs, dry_run=getattr(args, "dry_run", False))
        return 0

    if args.command == "login":
        asyncio.run(_login_async(settings))
        return 0

    with Store(settings.paths.db) as store:
        if args.command == "view":
            specs = getattr(args, "channel", None) or []
            if not specs:  # required=True normally guarantees this; belt-and-braces
                raise ConfigError("no channel given — use `tgdigest telegram view -c <spec>`")
            return _cmd_view(store, specs, markdown=getattr(args, "markdown", False), periods=_view_periods(args))

        if args.command == "fetch":
            specs = getattr(args, "channel", None) or []
            if not specs and not store.list_channels():
                print("No channels stored yet — add one with:  tgdigest telegram sub -c @username -a <alias>")
                return 0
            # Stored-only refresh in view/summarize naming (composites anchor ONE topic); resolved
            # before any network work. Unknown specs are never imported here — subscribe adds.
            tasks, unknown = _refresh_tasks(store, specs)
            if unknown:
                raise ConfigError(
                    f"not in the database: {', '.join(sorted(set(unknown)))} — nothing fetched. "
                    "Add one first with `tgdigest telegram sub -c <spec> -a <alias>` "
                    "(fetch only re-imports stored channels)"
                )
            _, failures = asyncio.run(_fetch_phase(settings, store, tasks, mode="window"))
            print(f"Done: {failures} error(s).")
            return 1 if failures else 0

        if args.command == "update":
            specs = getattr(args, "channel", None) or []
            if not specs and not store.list_channels():
                print("No channels stored yet — nothing to update. Add one with:  tgdigest telegram sub -c @username -a <alias>")
                return 0
            # Same contract as fetch: stored-only, composite-aware, resolved before any network work.
            tasks, unknown = _refresh_tasks(store, specs)
            if unknown:
                raise ConfigError(
                    f"not in the database: {', '.join(sorted(set(unknown)))} — nothing updated. "
                    "Add one first with `tgdigest telegram sub -c <spec> -a <alias>` "
                    "(update only catches up stored channels)"
                )
            _, failures = asyncio.run(_fetch_phase(settings, store, tasks, mode="catchup"))
            print(f"Done: {failures} error(s).")
            return 1 if failures else 0

        if args.command == "sub":
            return _cmd_subscribe(settings, store, args)

        # summarize (default command path)
        rc, _printed = _run_summarize(settings, store, args)
        return rc


def _run_board(settings: Settings, args: argparse.Namespace) -> int:
    """Dispatch for the board namespace — args.command is the leaf name (sub/update/list/view/summarize/subs).

    Boards have no login counterpart (api2ch is an anonymous read API), and [telegram].proxy never
    applies to board traffic; the api2ch client talks to public mirrors directly. Spec resolution,
    skip gates and error shapes mirror the telegram leaves so both namespaces behave identically."""
    cmd = args.command

    if cmd == "sub":
        # One entity per invocation (mirrors `telegram sub`): exactly one of -m/-s plus a
        # user-chosen token. All DB-side validation happens before any client is created.
        with Store(settings.paths.db) as store:
            return _cmd_board_subscribe(store, args)

    if cmd == "update":
        # board sibling of telegram's update: catch up STORED subscriptions only — an unknown spec is a
        # clean exit-2 pointing at subscribe (rule 8), never an implicit first sync. Per-pass failures
        # print ERROR lines and continue with the others; exit 1 if anything failed.
        specs = getattr(args, "specs", None) or []
        with Store(settings.paths.db) as store:
            if not specs and not store.list_board_channels():
                print("No board subscriptions stored yet — nothing to update. Add one with:  tgdigest board sub -m 's/GNULinux thread' -a <alias>")
                return 0
            rows: list[object] = []
            seen_ids: set[int] = set()
            unknown: list[str] = []
            if specs:
                for raw in specs:
                    row = _resolve_board_row(store, str(raw))  # ConfigError on garbage syntax (exit 2)
                    if row is None:
                        unknown.append(str(raw).strip())
                        continue
                    cid = int(row["id"])
                    if cid not in seen_ids:  # alias + pair forms of one subscription collapse to a single pass
                        seen_ids.add(cid)
                        rows.append(row)
                if unknown:
                    raise ConfigError(
                        f"not in the database: {', '.join(sorted(set(unknown)))} — nothing updated. "
                        "Subscribe one first with `tgdigest board sub -m BOARD/SUBJECT-FILTER -a <alias>` "
                        "(update only catches up stored subscriptions)"
                    )
            else:
                rows = list(store.list_board_channels())
            try:
                synced = asyncio.run(_board_sync_phase(store, rows))
            except ConfigError:
                raise  # missing api2ch etc. stays a clean exit-2 error (rule 10)
            except Exception as exc:  # noqa: BLE001 — e.g. the mirror blew up at client creation; nothing synced
                print(
                    f"ERROR updating {len(rows)} subscription(s) from the board: {exc}",
                    file=sys.stderr,
                    flush=True,
                )
                synced = set()
        failures = len(rows) - len(synced)
        print(f"Done: {len(synced)} subscription(s) updated, {failures} error(s).")
        return 1 if failures else 0

    if cmd == "subs":
        # v0.56: `-e` folds the board twin of telegram's `subs -e` visibility toggles into this leaf —
        # kind-addressed targets (-m series alias / -s watch spec, resolvers shared with view/unsub),
        # exactly-one enforced at runtime (argparse can't do it for two optionals), all guards BEFORE any
        # work. No target = the bare all-subscriptions toggle (pure DB); no `-e` = the read-only listing.
        edit = getattr(args, "edit", False)
        multis = getattr(args, "multis", None) or []
        singles = getattr(args, "singles", None) or []
        if not edit and (multis or singles):
            raise ConfigError(
                "-m/--multi / -s/--single need --edit — plain `board subs` is a read-only listing"
            )
        if edit:
            if multis and singles:
                raise ConfigError(
                    "board subs -e manages ONE subscription — give either -m SERIES-ALIAS or "
                    "-s WATCH, not both"
                )
            for flag_name, vals in (("-m", multis), ("-s", singles)):
                if len(vals) > 1:
                    raise ConfigError(
                        f"{flag_name} was given {len(vals)} times — board subs -e manages ONE "
                        "subscription; pass exactly one target"
                    )
            with Store(settings.paths.db) as store:
                if not multis and not singles:
                    return _cmd_board_subs_edit(store, None, kind="series")   # bare all-subscriptions toggle
                spec = (multis or singles)[0]
                return _cmd_board_subs_edit(store, str(spec), kind=("series" if multis else "watch"))
        # opens its own Store (like its telegram sibling — pure DB listing, zero network)
        return _cmd_board_subscriptions(settings, show_all=getattr(args, "show_all", False))

    if cmd == "unsub":
        multis = getattr(args, "multis", None) or []
        singles = getattr(args, "singles", None) or []
        if not multis and not singles:  # argparse can't require at least one of two optional flags — mirror view/sub's guard (rule 10)
            raise ConfigError(
                "board unsub needs at least one target: -m/--multi SERIES-ALIAS and/or "
                "-s/--single WATCH (stored watch alias, 2ch thread URL or BOARD/THREAD-NUM)"
            )
        with Store(settings.paths.db) as store:
            _remove_board_subs(store, multis, singles, dry_run=getattr(args, "dry_run", False))
        return 0

    if cmd == "view":
        # argparse can't require at least one of two optional flags — mirror subscribe's guard (rule 10).
        multis = getattr(args, "multis", None) or []
        singles = getattr(args, "singles", None) or []
        if not multis and not singles:
            raise ConfigError(
                "board view needs at least one target: -m/--multi SERIES-ALIAS and/or "
                "-s/--single WATCH (stored watch alias, 2ch thread URL or BOARD/THREAD-NUM)"
            )
        with Store(settings.paths.db) as store:
            return _cmd_board_view(store, multis, singles, markdown=getattr(args, "markdown", False),
                                  periods=_view_periods(args))

    if cmd == "list":
        # live discovery — validated before any network work (exit 2), no DB involved at all
        board_code = validate_board_code(getattr(args, "board_code", ""))
        return _cmd_board_list(board_code)

    # summarize (default command path — every leaf is explicitly dispatched above; this is the fall-through)
    with Store(settings.paths.db) as store:
        rc, _printed = _run_board_summarize(settings, store, args)
        return rc


def _board_alias_check(alias_raw: str) -> None:
    """Shape validation for a user-chosen board token — clean rc-2 on any problem. Board aliases live
    in their OWN namespace (board_channels.alias UNIQUE); telegram tokens never reserve against them."""
    if not valid_alias(alias_raw):
        raise ConfigError(
            f"invalid alias {alias_raw!r} — aliases are [a-z0-9_], 2–40 chars "
            "(lowercase letters, digits and underscores)"
        )


def _check_board_token(store: Store, alias_raw: str) -> None:
    """Shape + board-namespace-pool validation for a user-chosen token — clean rc-2 on any problem.

    Series and watches share ONE pool (board_channels.alias), so a taken token names its holder via
    describe_subscription. Used by both the explicit `-a` paths and the interactive prompt's re-check."""
    from .boards import describe_subscription

    _board_alias_check(alias_raw)
    holder = store.board_channel_by_alias(alias_raw)
    if holder is not None:
        raise ConfigError(
            f"alias {alias_raw!r} is already taken in the board namespace — it belongs to "
            f"{describe_subscription(holder)}"
        )


def _cmd_board_subscribe(store: Store, args: argparse.Namespace) -> int:
    """`board sub`: register ONE subscription under a user-chosen alias and run its first pass.

    Exactly one spec flag per invocation (argparse cannot enforce exclusivity of two optionals — the
    runtime guard mirrors telegram sub's; aliases pair unambiguously with the entity they name).
    Everything the database knows is validated BEFORE any network work: spec syntax, pair ownership
    (cross-kind collisions are clean rc-2 errors), token shape and board-namespace uniqueness. An
    omitted `-a` prompts on stdin before the client exists (nothing is ever generated); when
    re-subscribing it may be omitted or must match the stored token. State-changing runs roll their
    storage back exactly on failure (the boards engine keeps the pre-call state), so subscribe stays
    retryable."""
    multi_raw = getattr(args, "multi", None)
    single_raw = getattr(args, "single", None)
    if bool(multi_raw) == bool(single_raw):  # covers both-missing and both-given
        raise ConfigError(
            "board sub needs exactly one spec flag: `-m BOARD/SUBJECT-FILTER` for a thread "
            "series or `-s THREAD` (a 2ch URL or BOARD/THREAD-NUM) for a single-thread watch — "
            "one entity per invocation"
        )
    alias_raw = str(getattr(args, "alias") or "").strip()
    if multi_raw is not None:
        return _subscribe_series_cli(store, str(multi_raw), alias_raw)
    return _subscribe_watch_cli(store, str(single_raw), alias_raw)


def _subscribe_series_cli(store: Store, raw_spec: str, alias_raw: str) -> int:
    """Whole-series add/report path. An existing pair reports its stored token with zero network; a
    fresh add validates the token against the board namespace and runs the first sync (rollback on failure)."""
    from .boards import describe_subscription, parse_board_spec

    board, subject = parse_board_spec(raw_spec)  # ConfigError on garbage — exit 2, zero network
    existing = store.find_board_channel(board, subject)
    if existing is not None:
        if existing["thread_num"] is not None:
            # A WATCH owns this pair (its sentinel filter equals the series' filter text).
            raise ConfigError(
                f"{board}/{subject} pairs with watched thread #{int(existing['thread_num'])} — that "
                f"pair is held by {describe_subscription(existing)}; nothing stored"
            )
        want = str(existing["alias"])
        if alias_raw:
            _board_alias_check(alias_raw)
            if alias_raw != want:
                raise ConfigError(
                    f"{board}/{subject} is already subscribed as {want!r} — `-a` must match it, or be omitted"
                )
        print(f"  {board}/{subject}: already subscribed as {want}")
        return 0

    if alias_raw:
        _check_board_token(store, alias_raw)
    else:
        # Nothing derivable (a regex filter with spaces doesn't tokenize safely) — ask before the client exists.
        alias_raw = _prompt_alias(f"new board series {board}/{subject}",
                                  lambda a: _check_board_token(store, a))
    return _run_board_add_async(store, board=board, subject_filter=subject, alias=alias_raw,
                                what=f"{board}/{subject}")


def _subscribe_watch_cli(store: Store, raw_spec: str, alias_raw: str) -> int:
    """Single-watch add/report path — the pure-DB validation layer around boards.subscribe_watch's
    fetch-first retryable add. Both pair forms (URL and BOARD/THREAD-NUM) reach a stored watch through
    the same sentinel lookup."""
    from .boards import describe_subscription, parse_watch_spec

    board, tnum = parse_watch_spec(raw_spec)  # ConfigError on garbage — exit 2, zero network
    sentinel = str(tnum)
    existing = store.find_board_channel(board, sentinel)
    if existing is not None:
        if existing["thread_num"] is None:
            # A SERIES owns this pair (its filter text equals the thread number).
            raise ConfigError(
                f"{board}/{tnum} pairs with a stored subscription already — it is held by "
                f"{describe_subscription(existing)}; nothing stored"
            )
        want = str(existing["alias"])
        if alias_raw:
            _board_alias_check(alias_raw)
            if alias_raw != want:
                raise ConfigError(
                    f"{board}/{tnum} is already watched as {want!r} — `-a` must match it, or be omitted"
                )
        print(f"  {board}/{tnum}: already watched as {want}")
        return 0

    if alias_raw:
        _check_board_token(store, alias_raw)
    else:
        # A watch could pre-fill from its number, but rule 15 stays strict: no generated suggestions.
        alias_raw = _prompt_alias(f"new board watch {board}/{tnum}",
                                  lambda a: _check_board_token(store, a))
    return _run_board_add_async(store, board=board, thread_num=tnum, alias=alias_raw,
                                what=f"{board}/{tnum}")


def _run_board_add_async(store: Store, *, board: str, alias: str, what: str,
                         subject_filter: str | None = None, thread_num: int | None = None) -> int:
    """Client lifecycle for a `board sub` add (mirrors telegram's `_run_subscribe_async`).
    Storage and the first pass run inside boards.subscribe_*; any failure has already rolled back to
    exactly nothing there, so it surfaces as ERROR + exit 1 while ConfigErrors stay clean rc-2."""
    from . import boards as bdmod

    try:
        client = bdmod.create_board_client()
    except ImportError as exc:  # api2ch missing despite the declared dependency — clean hint, no traceback
        raise ConfigError(
            f"the board provider needs the api2ch package ({exc}) — reinstall with `.venv/bin/python -m pip install -e .`"
        ) from None

    async def run():
        try:
            if thread_num is None:
                return await bdmod.subscribe_series(client, store, board, subject_filter, alias=alias)
            return await bdmod.subscribe_watch(client, store, board, thread_num, alias=alias)
        finally:
            await client.close()

    print(f"Subscribing {what} ...", flush=True)
    try:
        result = asyncio.run(run())
    except ConfigError:
        raise  # defensive existence backstops stay clean rc-2 — nothing was stored by construction
    except Exception as exc:  # noqa: BLE001 — network/pass failure; rollback already happened inside boards.subscribe_*
        print(f"ERROR subscribing {what}: {exc} — nothing was stored; fix the problem and re-run",
              file=sys.stderr, flush=True)
        return 1

    print(f"  {result.alias}: adopted {len(result.adopted_threads)} thread(s), +{result.new_posts} post(s)", flush=True)
    return 0


def _silence_broken_pipe() -> None:
    """Point stdout at /dev/null so no later flush can raise EPIPE again.

    A closed stdout consumer (`| head`, quitting pager) is normal for viewer commands,
    not an error — but leftover buffered output would otherwise fail on the interpreter's
    shutdown flush and print "Exception ignored while flushing sys.stdout" noise.
    """
    devnull = os.open(os.devnull, os.O_WRONLY)
    os.dup2(devnull, sys.stdout.fileno())


def main(argv: list[str] | None = None) -> int:
    parser, namespaces = _build_parser()
    args = parser.parse_args(argv)
    # Hidden-alias normalization (v0.41): a typed legacy leaf name lands in args.command verbatim —
    # fold it back to the canonical short spelling before any dispatch comparison runs.
    if getattr(args, "command", None) in _LEGACY_COMMANDS:
        args.command = _LEGACY_COMMANDS[args.command]
    if getattr(args, "command", None) is None:
        # Bare invocation (`tgdigest`, `tgdigest telegram`, `tgdigest board`): print that namespace's
        # help with rc 0 — the provider stamp picks the right parser; no command means nothing to run.
        namespaces.get(getattr(args, "provider", None), parser).print_help()
        return 0
    try:
        rc = _run(args)
    except (ConfigError, ConnectionFailedError, PeriodError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except BrokenPipeError:
        # died mid-write: the run is abandoned, exit quietly with success
        _silence_broken_pipe()
        return 0
    except KeyboardInterrupt:
        print("\ninterrupted", file=sys.stderr)
        return 130

    # Flush explicitly before interpreter shutdown does it for us. Small runs piped to a
    # reader that exits early never fail mid-write — the buffered tail is only written at
    # exit, where an uncaught EPIPE would surface as shutdown-flush noise on stderr.
    try:
        sys.stdout.flush()
    except BrokenPipeError:
        _silence_broken_pipe()
    return rc


if __name__ == "__main__":
    sys.exit(main())
