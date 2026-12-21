"""Command line interface — provider namespaces plus two global commands. Every targeted command
lives under its provider (`tgdigest telegram ...`, `tgdigest board ...`); the top level spans both
with `update` and `summarize` — no specifiers, always everything stored. Dispatch carries the
provider next to the leaf command; the global leaves carry none (that absence is how they route)."""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import os
import sys
from collections.abc import Callable

from . import __version__
from .aliases import alias_username_clash, reserved_tokens, valid_alias
from .config import ConfigError, Settings, load_settings
from .db import Store
from .boards import BOARD_PROVIDERS, DEFAULT_BOARD_PROVIDER, parse_board_spec, parse_watch_spec, thread_url, validate_board_code
from .fetch import (
    ConnectionFailedError,
    normalize_channel_spec,
    parse_channel_topic,
)
from .periods import LAST_DAYS_CAP, PeriodError, resolve_periods


def _add_time_selectors(p: argparse.ArgumentParser) -> None:
    """The shared time-selector surface of every `summarize` leaf (telegram + boards).

    Each selector adds its days to one union (overlaps dedupe); at least one is required — enforced
    by periods.resolve_periods, which reads the same dest names on either parser. Kept identical
    across providers so period semantics can never drift between them."""
    p.add_argument("--today", action="store_true", help="add today's posts (local time)")
    p.add_argument("--yesterday", action="store_true", help="add yesterday's posts (local time)")
    p.add_argument("--day", metavar="YYYY-MM-DD", help="add one specific day, e.g. 2026-12-18")
    p.add_argument(
        "--last-days", type=int, metavar="N",
        help=f"add the last N complete days, ending yesterday (1–{LAST_DAYS_CAP})",
    )
    p.add_argument("--from", dest="range_from", metavar="YYYY-MM-DD", help="range start (pair with --to)")
    p.add_argument("--to", dest="range_to", metavar="YYYY-MM-DD", help="range end, inclusive (pair with --from)")
    p.add_argument("--last-week", action="store_true", help="add the most recent complete ISO week (Mon–Sun, local time)")
    p.add_argument("--week", metavar="YYYY-Www", help="add a specific completed ISO week, year required, e.g. 2026-W50")
    p.add_argument("--month", metavar="YYYY-MM", help="add a specific completed calendar month, e.g. 2026-11")
    p.add_argument("--last-month", action="store_true", help="add the previous calendar month (always complete)")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tgdigest",
        description="Download posts from Telegram channels and 2ch boards; summarize them into "
                    "Markdown digests with a local LLM.",
    )
    parser.add_argument("--version", action="version", version=f"tgdigest {__version__}")
    # --config is accepted HERE too (before the command); argparse's shared-namespace semantics give
    # the precedence for free — a leaf parses last, so its own --config wins when both are given.
    parser.add_argument(
        "--config", metavar="PATH",
        help="config file path — same flag lives on every command; here it applies to whichever runs "
             "(a command's own --config wins over this one). Discovery otherwise: $TGDIGEST_CONFIG, "
             "then ./config.toml, then ~/.config/tgdigest/config.toml",
    )
    # required=False so a BARE invocation reaches main() with args.command None and prints the
    # namespace help with rc 0 (exploration-friendly); invalid choices still die in argparse, exit 2.
    sub = parser.add_subparsers(dest="command", required=False)

    cfg = argparse.ArgumentParser(add_help=False)
    # SUPPRESS is load-bearing here, not cosmetic: a leaf default of None would CLOBBER a top-level
    # --config (the subparser's namespace wins the merge for every dest it defines). Suppressed means
    # "only present when the flag was actually given", so precedence falls out exactly right:
    # leaf value > top-level value > $TGDIGEST_CONFIG > ./config.toml > XDG default.
    cfg.add_argument(
        "--config", metavar="PATH", default=argparse.SUPPRESS,
        help="config file path (discovery order: this flag, then $TGDIGEST_CONFIG, then ./config.toml, "
             "then ~/.config/tgdigest/config.toml)",
    )

    common = argparse.ArgumentParser(add_help=False, parents=[cfg])
    common.add_argument(
        "-c", "--channel", action="append", metavar="SPEC",
        help="target channel (numeric id, stored alias, @username or t.me link — usernames need the "
             "@ prefix), repeatable; default: every stored scope. CHANNEL/TOPIC_ID / CHANNEL/TOPIC_ALIAS "
             "scopes one forum topic (a bare token may be a subscribed topic alias on its own)",
    )

    # Provider namespace: targeted telegram commands all live under
    # `tgdigest telegram ...`. The nested subparsers reuse dest="command" — argparse overwrites
    # the group name with the leaf command as parsing descends — while set_defaults(provider=...)
    # survives alongside it, so dispatch knows BOTH the provider and the leaf: future namespaces
    # (board ...) can never collide on shared leaf names. A bare `telegram` prints this namespace's
    # help and exits 0 (main() intercepts the missing leaf command); the top level keeps --version,
    # its own --config plus the global leaves inserted above.
    # Global (cross-provider) commands: top-level leaves with NO target specifiers by design —
    # `update` catches up everything stored, `summarize` digests everything stored over one period
    # selection, `subscriptions` lists everything stored read-only. Removal stays in the provider
    # namespaces, where bare tokens are unambiguous (the two alias pools are disjoint). They carry no
    # provider stamp; the namespaces below do, and that difference is exactly how _run() routes them.
    # Provider-specific targeted forms keep living in their namespaces — these three just span them.
    sub.add_parser(
        "update", parents=[cfg],
        help="catch up EVERY stored subscription (telegram channels/topics + board series/watches) — "
             "no targets, everything",
    )
    gsum = sub.add_parser(
        "summarize", parents=[cfg],
        help="write Markdown digests for EVERY stored scope of both providers over a selection of "
             "days; each is caught up/synced from its provider before digesting. Time selectors "
             "combine — each adds its days to the selection, overlaps dedupe; at least one is required",
    )
    _add_time_selectors(gsum)
    gsum.add_argument(
        "--merged", action="store_true",
        help="write ONE rolling digest per scope as telegram_<scope>_merged.md / "
             "board_2ch_<alias>_merged.md instead of one file per day (selection must be contiguous; "
             "fixed names with no date — the headers show which window they cover, and -f refreshes "
             "existing ones)",
    )
    gsum.add_argument(
        "-f", "--force", action="store_true",
        help="regenerate digests even when the output file already exists "
             "(default: scopes whose digest file is present are skipped)",
    )

    gsub = sub.add_parser(
        "subscriptions", parents=[cfg],
        help="list EVERY stored subscription of both providers in one pass — telegram first, board "
             "second; read-only (removal stays in the provider namespaces)",
    )
    gsub.add_argument(
        "--all", action="store_true", dest="show_all",
        help="include inactive (frozen) board threads in the listing — default shows active ones only "
              "(the telegram side has no frozen concept and is unaffected)",
    )

    tg = sub.add_parser(
        "telegram",
        help="Telegram provider: login, subscribe, fetch, update, subscriptions, view, summarize",
    )
    tg.set_defaults(provider="telegram")
    tg_sub = tg.add_subparsers(dest="command", required=False, metavar="COMMAND")   # bare -> namespace help, rc 0 (main() intercepts)

    tg_sub.add_parser("login", parents=[cfg], help="create or refresh the Telegram session")

    fetch = tg_sub.add_parser(
        "fetch", parents=[common],
        help="window refresh: re-download the newest posts of each STORED channel into the database "
             "(size = --limit or [digest].fetch_limit; 0 = unlimited). New channels are added with `subscribe`",
    )
    fetch.add_argument("--limit", type=int, metavar="N",
                       help="how many newest posts per channel for this run (overrides [digest].fetch_limit; 0 = unlimited)")

    tg_sub.add_parser(
        "update", parents=[common],
        help="catch-up: download every post missing since each stored channel's last sync — uncapped. "
             "Channels not in the database fail with a hint (add one first with `telegram subscribe -c ... -a <alias>`)",
    )

    subsc = tg_sub.add_parser(
        "subscribe", parents=[cfg],
        help="register one entity under a user-chosen alias and import its first window — exactly "
              "one spec flag per invocation: `-c CHANNEL` (whole channel) or `-t CHANNEL/TOPIC_ID` "
              "(one forum topic). Aliases are never generated or adopted; `-a` is optional on paper — "
              "omitting it prompts on stdin. A channel's token must differ from its own @username. "
              "Re-registering an enrolled entity just reports its stored token",
    )
    subsc.add_argument(
        "-c", "--channel", metavar="SPEC", dest="chan_spec",
        help="whole-channel spec (numeric id, stored alias, @username or t.me link — usernames need "
             "the @ prefix); also enrolls topic-only shells created by `-t` and assigns tokens to "
             "legacy rows without one",
    )
    subsc.add_argument(
        "-t", "--topic", metavar="CHANNEL/TOPIC_ID", dest="topic_spec",
        help="subscribe one forum topic individually (NUMERIC topic id required — cached ids appear "
             "in `tgdigest telegram subscriptions` once the group has been fetched); a parent channel "
             "that isn't stored yet becomes a metadata-only shell, enrolled whole later by `subscribe -c`",
    )
    subsc.add_argument(
        "-a", "--alias", metavar="ALIAS", dest="alias",
        help="spec token [a-z0-9_], 2–40 chars, unique across the whole telegram namespace (channels "
              "AND subscribed topics share one pool) — optional on paper: omitting it prompts on stdin; "
              "for a channel the token must differ from its own @username",
    )
    subsc.add_argument(
        "--limit", type=int, metavar="N",
        help="first window import depth for this subscription (overrides [digest].fetch_limit; 0 = unlimited)",
    )

    view = tg_sub.add_parser(
        "view", parents=[cfg],
        help="print a channel's stored text posts to stdout, oldest first "
             "(media-only posts are skipped but counted; read-only — never fetches)",
    )
    view.add_argument(
        "-c", "--channel", action="append", required=True, metavar="SPEC",
        help="channel to view (numeric id, stored alias, @username or t.me link — usernames need the "
             "@ prefix; CHANNEL/TOPIC_ID /CHANNEL/TOPIC_ALIAS scope one forum topic), repeatable; "
             "at least one required",
    )
    view.add_argument(
        "-M", "--markdown", action="store_true",
        help="render as Markdown (H1 channel header, '### <id>' post headings with italic "
             "timestamp) for glow/less; post text is passed through verbatim, never escaped",
    )

    summarize = tg_sub.add_parser(
        "summarize", parents=[common],
        help="write Markdown digests for a selection of days; targets are caught up "
             "from Telegram before digesting. Time selectors combine — each adds its days to the "
             "selection, overlaps dedupe; at least one is required. Default: one digest per day",
    )
    _add_time_selectors(summarize)
    summarize.add_argument(
        "--merged", action="store_true",
        help="write ONE rolling digest per scope as telegram_<scope>_merged.md instead of "
             "one file per day (selection must be contiguous; fixed name with no date — the header "
             "shows which window it covers, and -f refreshes an existing one)",
    )
    summarize.add_argument(
        "-f", "--force", action="store_true",
        help="regenerate digests even when the output file already exists "
             "(default: targets whose digest file is present are skipped)",
    )

    tsub = tg_sub.add_parser(
        "subscriptions", parents=[cfg],
        help="list stored subscriptions with post counts and freshness — enrolled channels (every topic "
             "of a forum group nested under it) plus each individually-subscribed topic as its own row; "
             "--remove deletes one. Pure DB, never fetches",
    )
    tsub.add_argument(
        "--remove", action="append", metavar="SPEC", dest="remove",
        help="delete a stored subscription (repeatable). A plain CHANNEL spec removes the whole channel "
             "with its posts; CHANNEL/TOPIC_ID, CHANNEL/TOPIC_ALIAS or a subscribed topic's own alias "
             "removes just that topic subscription — its posts stay under an enrolled parent, and a "
             "topic-only shell left with no subscriptions is removed too. All specs are validated "
             "first: one unknown spec removes nothing at all",
    )
    tsub.add_argument(
        "--dry-run", action="store_true",
        help="with --remove: report what WOULD be deleted without deleting anything (the same atomic "
             "validation runs first; storage stays untouched)",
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
    # a same-dest leaf-visible default would clobber it through the subparser merge: the --config lesson
    # from v0.36 in reverse. Validation-only until adapters exist: every stored row is 2ch today, so the
    # value flows nowhere observable — new sources wire it into per-row dispatch when they land.
    bd.add_argument(
        "-p", "--provider", dest="source", metavar="PROVIDER", choices=BOARD_PROVIDERS,
        default=DEFAULT_BOARD_PROVIDER,
        help="board provider to work against — '2ch' is the only source with an adapter so far "
             "(the default); more imageboards register over time",
    )
    bd_sub = bd.add_subparsers(dest="command", required=False, metavar="COMMAND")   # bare -> namespace help, rc 0 (main() intercepts)

    bsub = bd_sub.add_parser(
        "subscribe", parents=[cfg],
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
        "update", parents=[cfg],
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
        "list", parents=[cfg],
        help="live listing of one board's current threads — subject, post count, OP and last-hit times "
             "(system-local) and browser URL, oldest OP first; discovery only, never stores anything",
    )
    bl.add_argument(
        "--board", required=True, dest="board_code", metavar="CODE",
        help="board code like 's' or 'ai' ([a-z0-9_]+); validated before any network work",
    )

    bview = bd_sub.add_parser(
        "view", parents=[cfg],
        help="print a subscription's stored text posts to stdout, grouped by thread (threads ordered "
             "by OP-post datetime, oldest first within each) — file-only posts are skipped but counted; "
             "read-only, never fetches. Targets are kind-addressed: -m for series aliases, -s for watches",
    )
    bview.add_argument(
        "-m", "--multi", action="append", dest="multis", metavar="SERIES-ALIAS",
        help="thread-series target — a stored SERIES alias (see `board subscriptions`) — repeatable; "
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

    bsum = bd_sub.add_parser(
        "summarize", parents=[cfg],
        help="write Markdown digests for a selection of days; subscriptions are synced from the "
             "board before digesting. Time selectors combine — each adds its days to the selection, "
             "overlaps dedupe; at least one is required. Default: one digest per day",
    )
    _add_time_selectors(bsum)
    bsum.add_argument(
        "--merged", action="store_true",
        help="write ONE rolling digest per subscription as board_2ch_<alias>_merged.md instead of one "
             "file per day (selection must be contiguous; fixed name with no date — the header shows "
             "which window it covers, and -f refreshes an existing one)",
    )
    bsum.add_argument(
        "-f", "--force", action="store_true",
        help="regenerate digests even when the output file already exists "
             "(default: subscriptions whose digest file is present are skipped)",
    )
    bsum.add_argument(
        "-m", "--multi", action="append", dest="multis", metavar="SERIES-ALIAS",
        help="thread-series target — a stored SERIES alias (see `board subscriptions`) — repeatable. "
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
        "subscriptions", parents=[cfg],
        help="list subscriptions with post counts, freshness and the threads under each; "
             "--remove deletes one",
    )
    bus.add_argument(
        "--all", action="store_true", dest="show_all",
        help="include inactive (frozen) threads in the listing — default shows active ones only",
    )
    bus.add_argument(
        "--remove", action="append", metavar="SPEC", dest="remove",
        help="delete a subscription together with its posts and thread rows (repeatable). All specs "
             "are validated first — an unknown spec removes nothing at all. Written digests in out/ "
             "are user artifacts and are never touched",
    )
    bus.add_argument(
        "--dry-run", action="store_true",
        help="with --remove: report what WOULD be deleted without deleting anything (the same atomic "
             "validation runs first; subscription, posts and thread rows stay untouched)",
    )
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


def _print_period_opener(periods) -> None:
    """The shared Period/Periods opener line for summarize runs (telegram + boards)."""
    if len(periods) == 1:
        print(f"Period: {periods[0].description}", flush=True)
    else:
        print(
            f"Periods: {len(periods)} selected day(s): "
            f"{periods[0].label} – {periods[-1].label}",
            flush=True,
        )


def _tg_token(row) -> str:
    """Typeable spec token of a stored channel row — the same fallback chain every surface uses:
    the user-chosen alias when there is one (since v0.39 it IS the handle; only rows predating
    mandatory tokens may lack it), else @username / tg<id>. Topic-only shells use it too: hidden as
    scopes, still parents."""
    return str(row["alias"]) if row["alias"] else (f"@{row['username']}" if row["username"] else f"tg{row['tg_id']}")


def _remove_tg_subs(store: Store, specs: list[str], *, dry_run: bool = False) -> None:
    """Delete subscriptions — whole channels and individually-subscribed topics alike.

    Every spec is validated before a single row is touched (one unknown → nothing removed at all), so
    removals stay atomic (rule 12). A plain channel spec removes the whole channel with its posts;
    `CHANNEL/TOPIC_ID`, `CHANNEL/TOPIC_ALIAS` or a bare subscribed topic's own alias removes just that
    one subscription — its posts stay stored under the parent. Topic-only shells exist only while their
    topics are subscribed: the last removal of a shell's subscriptions sweeps the shell away too (its
    history cascades with it) and says so explicitly. `dry_run` performs the identical validation, then
    reports each planned action prefixed 'Would remove' — nothing is deleted."""
    by_id, by_user, by_alias = _snapshot(store)
    channels: dict[int, object] = {}         # tg_id -> row; whole-channel targets dedupe across spec forms
    topics: set[tuple[int, int]] = set()     # (tg_id, topic_id); subscription-only targets dedupe likewise
    unknown: list[str] = []

    for raw in specs:
        s = str(raw).strip()
        chan_part, tid = parse_channel_topic(s)  # ConfigError on garbage — exit 2 before anything is removed
        row = _resolve_row(normalize_channel_spec(chan_part), by_id, by_user, by_alias)
        if tid is None:
            if row is not None:                   # bare channel spec (id/username resolved ahead of alias)
                channels[int(row["tg_id"])] = row
                continue
            sub = store.topic_sub_by_alias(s.lower())  # a token matching no channel may be an individually-subscribed topic alias on its own — the pool is globally unique (rule 15)
            if sub is not None:
                topics.add((int(sub["tg_id"]), int(sub["topic_id"])))
                continue
            unknown.append(s)
            continue

        # composite form — the parent must resolve, and carry exactly this one topic subscription
        if row is None:
            unknown.append(s)
            continue
        tg = int(row["tg_id"])
        label = _tg_token(row)
        if isinstance(tid, int):
            if store.topic_sub(tg, tid) is None:
                raise ConfigError(
                    f"topic #{tid} of {label} is not an individually-subscribed topic — subscribe it first "
                    f"(`telegram subscribe -t {label}/{tid} -a <alias>`), or drop the whole channel with a "
                    f"plain spec (that removes every topic at once)"
                )
            topics.add((tg, tid))
        else:  # alias slot — globally unique in the telegram namespace; wrong parent names its owner honestly
            sub = store.topic_sub_by_alias(tid)
            if sub is None:
                raise ConfigError(
                    f"no individually-subscribed topic with alias {tid!r} — see "
                    f"`tgdigest telegram subscriptions` for what is stored"
                )
            owner_tg = int(sub["tg_id"])
            if owner_tg != tg:
                owner = by_id.get(owner_tg)
                olabel = _tg_token(owner) if owner is not None else f"id {owner_tg}"
                raise ConfigError(f"topic alias {tid!r} belongs to {olabel}, not {label}")
            topics.add((owner_tg, int(sub["topic_id"])))

    if unknown:
        raise ConfigError(
            f"no such stored subscription(s): {', '.join(sorted(set(unknown)))} — nothing removed "
            "(see `tgdigest telegram subscriptions` for what is stored)"
        )
    clash = channels.keys() & {tg for tg, _ in topics}
    if clash:
        names = ", ".join(sorted(_tg_token(channels[tg]) for tg in clash))
        raise ConfigError(
            f"{names}: both the whole channel and one of its topic subscriptions were given — pick one "
            "(a plain spec removes every topic at once)"
        )

    channels_map = {int(r["tg_id"]): r for r in store.list_channels()}  # post counts + shell detection, read once before any delete
    subs_before = {(int(s["tg_id"]), int(s["topic_id"])) for s in store.list_topic_subs()}
    gone: set[tuple[int, int]] = set()

    for tg_id in sorted(channels):               # whole-channel removal cascades posts/topics/subscriptions (FK ON DELETE CASCADE)
        row = channels[tg_id]
        label = _tg_token(row)                   # the token IS the handle since v0.39 (alias > @username > tg<id>)
        if not dry_run:
            store.remove_channel(tg_id)
        verb = "Would remove" if dry_run else "Removed"
        print(f"{verb} {label} ({row['post_count']} post(s))")

    for tg_id, topic_id in sorted(topics):
        sub = store.topic_sub(tg_id, topic_id)   # validation proved it exists; the re-read feeds the report line
        parent = channels_map.get(tg_id)
        plabel = _tg_token(parent) if parent is not None else f"tg{tg_id}"
        alias = str(sub["alias"])
        verb = "Would remove" if dry_run else "Removed"
        if not dry_run:
            store.remove_topic_sub(tg_id, topic_id)
        gone.add((tg_id, topic_id))
        shell_leftover = (parent is not None and not int(parent["whole_channel"])
                          and not any(t2 == tg_id for t2, _ in subs_before - gone))
        if shell_leftover:
            if not dry_run:
                store.remove_channel(tg_id)      # the shell existed only for its subscriptions — none left
            print(f"{verb} subscription {alias} ({plabel}/{topic_id})")
            tail = "would be removed too" if dry_run else "removed too"
            print(f"  topic-only shell {plabel} had no subscriptions left — {tail} (cascade; "
                  f"written digests in out/ are untouched)")
        else:
            n = store.topic_post_counts(tg_id).get(topic_id, 0)
            print(f"{verb} subscription {alias} ({plabel}/{topic_id}) — its {n} post(s) stay stored under {plabel}")

    if dry_run:
        print("Dry run — nothing removed")


def _ellipsis(text: str, width: int = 48) -> str:
    """Truncate a title for table cells with a visible marker — never cuts silently mid-word.

    Cell widths are computed from the rendered text itself, so a truncated cell keeps the table aligned;
    total length stays <= width (the ellipsis replaces the last character)."""
    return text if len(text) <= width else text[:width - 1] + "…"


def _cmd_subscriptions(
    settings: Settings, remove_specs: list[str] | None = None, *, dry_run: bool = False
) -> int:
    """Subscription inventory in the shape of `board subscriptions`, plus atomic removal (`--remove`).

    Pure DB — never fetches. One header row per scope, alias-sorted: enrolled whole channels, and each
    individually-subscribed topic promoted to its own top-level row under its user-chosen token (targetable
    as a bare `-c <alias>` or the composite in its title cell). Topic-only shells are parents, not scopes —
    hidden. Unsubscribed topics of an enrolled forum group nest under it as indented lines: their ids come
    from the fetch-time enumeration cache (every forum download refreshes titles via _stamp_threads)
    unioned with thread stamps on stored posts, so closed/vanished topics stay targetable too."""
    if dry_run and not remove_specs:
        raise ConfigError("--dry-run needs at least one --remove SPEC — nothing to preview")

    with Store(settings.paths.db) as store:
        if remove_specs:
            _remove_tg_subs(store, remove_specs, dry_run=dry_run)

        channels = {int(r["tg_id"]): r for r in store.list_channels()}
        subscribed_by_parent: dict[int, set[int]] = {}
        entries: list[dict] = []
        for s in store.list_topic_subs():
            tg = int(s["tg_id"])
            subscribed_by_parent.setdefault(tg, set()).add(int(s["topic_id"]))
            parent = channels.get(tg)
            plabel = _tg_token(parent) if parent is not None else f"tg{tg}"
            title = _ellipsis(str(s["topic_title"] or f"#{int(s['topic_id'])}"))
            entries.append({
                "token": str(s["alias"]),
                "title": f"{title} — {plabel}/{int(s['topic_id'])}",
                "posts": int(s["post_count"]),
                "latest": s["latest_post"],
                "fetched": parent["last_fetched_at"] if parent is not None else None,
                "tg": tg, "forum": False,
            })
        for r in channels.values():
            if not int(r["whole_channel"]):
                continue  # shells are hidden scopes — their subscribed topics already got promoted rows
            entries.append({
                "token": _tg_token(r),
                "title": _ellipsis(r["title"]) if r["title"] else "—",
                "posts": int(r["post_count"]),
                "latest": r["latest_post"],
                "fetched": r["last_fetched_at"],
                "tg": int(r["tg_id"]), "forum": True,
            })
        entries.sort(key=lambda e: str(e["token"]).lower())

        if not entries:
            print("No subscriptions stored yet. Add one with e.g.:  tgdigest telegram subscribe -c @username -a <alias>")
            print("or an individual forum topic:                     tgdigest telegram subscribe -t CHANNEL/TOPIC_ID -a <alias>")
            return 0

        tok_w = max(len(str(e["token"])) for e in entries) + 2
        title_w = max(len(str(e["title"])) for e in entries) + 2
        print(f"{'ALIAS':<{tok_w}} {'TITLE':<{title_w}} {'POSTS':>6}  {'LATEST POST':>16}  LAST FETCH")
        for e in entries:
            latest = _fmt_ts(e["latest"])
            fetched = _fmt_ts(e["fetched"]) if e["fetched"] else "never"
            print(f"{e['token']:<{tok_w}} {str(e['title']):<{title_w}} {e['posts']:>6}  {latest:>16}  {fetched}")
            if not e["forum"]:
                continue
            tg = int(e["tg"])
            cached = {int(t["topic_id"]): t for t in store.list_topics(tg)}
            counts = store.topic_post_counts(tg)  # every stored thread stamp — incl. ones the live cache no longer knows
            known = set(cached) | set(counts)
            # actionable first: topics with stored posts lead (count desc), empties follow by id —
            # same rows and target hints as before, just scannable in one screenful
            unsub = sorted(known - subscribed_by_parent.get(tg, set()), key=lambda t: (-counts.get(t, 0), t))
            for tid in unsub:
                t = cached.get(tid)
                bits = [f"#{tid}"]
                if t is not None and t["title"]:
                    bits.append(_ellipsis(str(t["title"])))
                if t is not None and int(t["closed"]):
                    bits.append("[closed]")
                bits.append(f"{counts.get(tid, 0)} post(s)")
                print(f"    {' · '.join(bits)} — target -c {e['token']}/{tid}")
            if known and not unsub:
                print("    (all cached topics are individually subscribed — each listed under its own alias)")
    return 0


def _check_alias_token(alias: str, reserved: dict[str, str], what: str, *, username: str | None = None) -> None:
    """Shape + telegram-namespace-pool validation for a user-chosen token — clean rc-2 on any problem.

    Order matters since v0.39: shape first, then the channel's OWN @username (a dedicated clash error —
    `aliases.alias_username_clash` — because the rule is about this entity's handle, not pool ownership),
    then the pool (aliases.reserved_tokens), which holds stored usernames, channel aliases and
    subscribed-topic aliases; every one of them shadows or collides with a bare token in resolution, so
    none may be reused. `username` is passed when the entity being registered is known live or stored —
    the prompt loops reject equality inside their loop rather than accepting-then-failing. Called BEFORE
    any network work wherever possible, keeping subscribe's validate-all-first contract."""
    if not valid_alias(alias):
        raise ConfigError(
            f"invalid alias {alias!r} for {what} — aliases are [a-z0-9_], 2–40 chars "
            "(lowercase letters, digits and underscores)"
        )
    if username is not None and alias.lower() == str(username).lower():
        raise ConfigError(alias_username_clash(alias, str(username)))
    holder = reserved.get(alias.lower())
    if holder:
        raise ConfigError(f"alias {alias!r} is already taken in the telegram namespace — it is {holder}")


def _prompt_alias(what: str, check: Callable[[str], None]) -> str:
    """Ask stdin for a user-chosen spec token (rule 15's interactive path) and return it.

    Loops until the input passes `check` — shape, username-clash (when the entity's own @username is
    known) and namespace-pool validation, each rejection naming its holder in its error; every rejection
    is printed on stderr and re-asks. EOF/Ctrl-C degrades honestly to a clean rc-2 ("pass `-a <alias>`
    explicitly"), so scripts and cron never hang on an unanswered prompt; piped input works like any
    stdin reader (no TTY gate)."""
    while True:
        try:
            raw = input(f"no spec token for {what} — enter one ([a-z0-9_], 2–40 chars): ").strip()
        except (EOFError, KeyboardInterrupt):
            raise ConfigError("no alias entered — pass `-a <alias>` explicitly") from None
        try:
            check(raw)
        except ConfigError as exc:
            print(f"  {exc} — try again", file=sys.stderr, flush=True)
            continue
        return raw


def _cmd_subscribe(settings: Settings, store: Store, args: argparse.Namespace) -> int:
    """`subscribe`: register one entity under a user-chosen alias and import its first window.

    Exactly one spec flag per invocation (argparse cannot enforce exclusivity of two optionals — the
    runtime guard mirrors board subscribe's). `-a` is optional on paper since v0.39: omitting it prompts
    on stdin (`_prompt_alias`) before any network work for channels, and nothing is ever generated or
    adopted — a channel's token must DIFFER from its own @username, enforced locally at zero network for
    stored rows and post-resolution inside fetch.subscribe_channel for brand-new ones. Everything the
    database already knows is validated BEFORE any network work: token shape, namespace collisions and
    self-equality against the row's username. Re-registering an enrolled entity is a pure report — zero
    network, zero writes (the old canonical-token repair died with adoption). State-changing runs roll
    their storage back exactly on import failure (fetch.subscribe_* keeps the pre-call state), so
    subscribe stays retryable; the first window obeys rule 8's semantics (--limit or [digest].fetch_limit)."""
    chan_raw = getattr(args, "chan_spec", None)
    topic_raw = getattr(args, "topic_spec", None)
    if bool(chan_raw) == bool(topic_raw):
        raise ConfigError(
            "subscribe needs exactly one spec flag: `-c CHANNEL` for a whole channel or "
            "`-t CHANNEL/TOPIC_ID` for one forum topic (one entity per invocation)"
        )
    settings = _with_limit(settings, getattr(args, "limit", None))  # validates --limit >= 0; None keeps [digest].fetch_limit
    alias_raw = str(getattr(args, "alias") or "").strip()
    if chan_raw is not None:
        return _subscribe_channel_cli(settings, store, str(chan_raw), alias_raw)
    return _subscribe_topic_cli(settings, store, str(topic_raw), alias_raw)


def _subscribe_channel_cli(settings: Settings, store: Store, raw_chan: str, alias_raw: str) -> int:
    """Whole-channel add/re-enroll path. Stored rows short-circuit to a report when already enrolled;
    everything else assigns the token and runs the first window import (with rollback). `-a` is never
    adopted or generated since v0.39: an omitted one prompts on stdin before any network work, and a
    token equal to the channel's own @username is refused — locally at zero network for stored rows,
    post-resolution inside fetch.subscribe_channel for brand-new ones (whose username-ness is only known
    live). Grandfathered legacy rows keep whatever token they carry; re-enrolling under it assigns
    nothing new and stays silent."""
    spec = normalize_channel_spec(raw_chan)  # ConfigError on garbage specs — exit 2, zero network; @name/t.me links mark the username space
    by_id, by_user, by_alias = _snapshot(store)
    row = _resolve_row(spec, by_id, by_user, by_alias)   # a bare token equal to a stored @username raises here (rc-2, names both forms)

    if row is not None:
        tg_id = int(row["tg_id"])
        uname_l = str(row["username"]).lower() if row["username"] else None
        label = f"@{row['username']}" if row["username"] else (row["title"] or f"id {tg_id}")
        stored = str(row["alias"]) if row["alias"] else None
        enrolled = bool(stored) and bool(row["whole_channel"])
        if stored and alias_raw == stored:
            # Under the row's own already-stored token — nothing new is assigned, so the clash rule
            # (which binds NEW assignments) stays silent; grandfathered rows land here by design.
            if enrolled:
                print(f"  {label}: already subscribed as {stored}")   # re-registration report — zero network, zero writes
                return 0
        elif alias_raw:
            if not valid_alias(alias_raw):
                raise ConfigError(f"invalid alias {alias_raw!r} — aliases are [a-z0-9_], 2–40 chars")
            if uname_l and alias_raw.lower() == uname_l:
                raise ConfigError(alias_username_clash(alias_raw, str(row["username"])))
            if stored:
                # An explicit token differing from the stored one — there is no rename surface.
                raise ConfigError(
                    f"channel {label} is already subscribed as {stored!r} — `-a` must match it, or be omitted"
                )
        elif enrolled:
            # Omitted -a on an enrolled row: pure report — no prompt, no repair write (canonical adoption died in v0.39).
            print(f"  {label}: already subscribed as {stored}")
            return 0

        # State-changing path: token assignment and/or whole-channel enrollment (+ first window import).
        if not alias_raw:
            if stored is None:
                # Nothing stored under and nothing derivable: ask before any network work (rule 15's
                # interactive path); the loop rejects tokens equal to this row's own @username inside itself.
                alias_raw = _prompt_alias(
                    f"channel {label}",
                    lambda a: _check_alias_token(a, reserved_tokens(store), f"channel {label}", username=uname_l),
                )
            # else: rare legacy state — enroll whole under the row's own existing token as-is.
        elif stored is None:
            # Fresh user-chosen token on a row without one must clear the whole namespace pool.
            _check_alias_token(alias_raw, reserved_tokens(store), f"channel {label}", username=uname_l)
        # Hand Telethon something resolvable live — never an alias string (database-side surface only).
        return _run_subscribe_async(settings, store, chan_spec=(row["username"] or tg_id),
                                    alias=(alias_raw or stored), what=label)

    # Brand-new channel: nothing stored yet. An explicit -a is shape+pool validated up front (zero network);
    # the username-clash rule can only be enforced post-resolution — fetch.subscribe_channel refuses equal
    # tokens there before any write (clean rc-2, nothing stored by construction). An omitted one defers to
    # that same point: the prompt callback receives the resolved @username so its loop rejects equality too.
    raw_label = str(raw_chan).strip()
    if alias_raw:
        _check_alias_token(alias_raw, reserved_tokens(store), f"new channel {raw_label!r}")
        prompt = None
    else:
        def prompt(username) -> str:
            return _prompt_alias(f"new channel {raw_label!r}",
                                 lambda a: _check_alias_token(a, reserved_tokens(store),
                                                              f"new channel {raw_label!r}", username=username))

    return _run_subscribe_async(settings, store, chan_spec=spec, alias=alias_raw or None, what=raw_label,
                                alias_prompt=prompt)


def _subscribe_topic_cli(settings: Settings, store: Store, raw_topic: str, alias_raw: str) -> int:
    """Single-topic add path. Numeric ids only (the alias is assigned here — `-a` or the stdin prompt,
    never parsed from the target); an existing subscription reports its token with zero network;
    otherwise the parent may become a metadata-only shell before the anchored first import."""
    chan_part, tslot = parse_channel_topic(raw_topic)  # ConfigError on garbage — exit 2; URL non-collision preserved
    if not isinstance(tslot, int):
        raise ConfigError(
            f"topic subscription needs a NUMERIC topic id — {raw_topic!r} doesn't carry one. "
            "Cached topic ids appear in `tgdigest telegram subscriptions` once a group has been "
            "fetched; the spec alias is assigned here with `-a`, never parsed from the target"
        )
    spec = normalize_channel_spec(chan_part)
    by_id, by_user, by_alias = _snapshot(store)
    row = _resolve_row(spec, by_id, by_user, by_alias)
    tg_id = int(row["tg_id"]) if row is not None else None
    what = f"topic #{tslot} of {str(raw_topic).strip()}"

    existing = store.topic_sub(tg_id, tslot) if tg_id is not None else None
    if existing is not None:  # idempotent re-subscribe — stored token reported, zero network, zero writes
        want = str(existing["alias"])
        if alias_raw and alias_raw != want:
            raise ConfigError(f"topic #{tslot} is already subscribed as {want!r} — `-a` must match it, or be omitted")
        print(f"  topic #{tslot}: already subscribed as {want}")
        return 0

    if alias_raw:
        _check_alias_token(alias_raw, reserved_tokens(store), what)
    else:
        # Topics have no derivable token — ask before any network work (rule 15's interactive path).
        alias_raw = _prompt_alias(what, lambda a: _check_alias_token(a, reserved_tokens(store), what))
    # Stored parent → its username/peer id (aliases are database-side only); new parent → probe the raw spec.
    live = (row["username"] or tg_id) if row is not None else spec
    return _run_subscribe_async(settings, store, chan_spec=live, alias=alias_raw, topic_id=tslot, what=what)


def _run_subscribe_async(settings: Settings, store: Store, *, chan_spec: int | str, alias: str | None,
                         what: str, topic_id: int | None = None,
                         alias_prompt: Callable[[str | None], str] | None = None) -> int:
    """Client lifecycle for `subscribe` lives here (same pattern as board subscribe). Storage and the
    first window import run inside fetch.subscribe_*; a channel's token decision happens there — right
    after live resolution, where its username is first known — via the `alias_prompt(username)` callback
    (the interactive stdin prompt), which must return a token differing from that @username. An import
    failure has already rolled back to the exact pre-call state there, so it surfaces as ERROR + exit 1
    while ConfigErrors stay clean rc-2."""
    from .fetch import start_client, subscribe_channel, subscribe_topic

    async def run():
        client = await start_client(settings)
        try:
            if topic_id is None:
                return await subscribe_channel(client, store, settings, chan_spec, alias=alias,
                                               alias_prompt=alias_prompt)
            return await subscribe_topic(client, store, settings, chan_spec, topic_id, alias=alias)
        finally:
            await client.disconnect()

    print(f"Subscribing {what} ...", flush=True)
    try:
        res = asyncio.run(run())
    except ConfigError:
        raise  # resolution/username-clash failures stay clean rc-2 errors — nothing was stored by construction
    except Exception as exc:  # noqa: BLE001 — network/import failure; rollback already happened inside fetch.subscribe_*
        print(f"ERROR subscribing {what}: {exc} — nothing was stored; fix the problem and re-run",
              file=sys.stderr, flush=True)
        return 1

    name = f"@{res.username}" if res.username else (res.title or f"id {res.tg_id}")
    if res.topic_id is not None:
        line = f"  topic #{res.topic_id} of {name}: alias {res.alias}, +{res.new_posts} new post(s)"
    else:
        line = f"  {name}: alias {res.alias}, +{res.new_posts} new post(s)"
    if res.forum_topics or res.thread_stamped:
        line += f" · forum: {res.forum_topics} topic(s), {res.thread_stamped} post(s) stamped"
    print(line, flush=True)
    return 0


def _with_limit(settings: Settings, limit: int | None) -> Settings:
    if limit is None:
        return settings
    if limit < 0:
        raise ConfigError("--limit must be >= 0 (0 = unlimited window)")
    from dataclasses import replace

    return replace(settings, digest=replace(settings.digest, fetch_limit=limit))


def _cmd_view(store: Store, specs: list[str], markdown: bool = False) -> int:
    """Print stored posts to stdout — pure-DB, never touches the network.

    All specs are validated first (unknown spec → ConfigError before any output),
    like `update` and `subscriptions --remove`. Specs may carry a `/TOPIC_ID` or `/TOPIC_ALIAS`
    suffix to scope the view to one forum topic; targets dedupe on (channel, resolved topic id).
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
    # values are channel rows, insertion order preserved for output order. Topic slots arrive as
    # numeric ids or subscription aliases — the latter resolve through topic_subs here (unknown or
    # misattributed alias is a clean error like an unknown channel, raised before any output). A
    # bare token that matches no channel may be a subscribed topic alias on its own: the Telegram
    # alias pool is globally unique, so it can never be ambiguous.
    targets: dict[tuple[int, int | None], object] = {}
    unknown: list[str] = []
    bad_topics: list[str] = []
    for raw in specs:
        chan_part, tslot = parse_channel_topic(raw)  # ConfigError on garbage specs propagates (exit 2)
        spec = normalize_channel_spec(chan_part)
        row = _resolve_row(spec, by_id, by_user, by_alias)
        if row is None:
            if tslot is None and isinstance(spec, str):
                sub = store.topic_sub_by_alias(spec.strip().lstrip("@").lower())
                if sub is not None:  # bare topic-alias spec — its channel row comes from the id map
                    owner = by_id.get(int(sub["tg_id"]))
                    targets.setdefault((int(sub["tg_id"]), int(sub["topic_id"])), owner)
                    continue
            unknown.append(str(raw).strip())
            continue
        tg = int(row["tg_id"])
        tid: int | None = None
        if tslot is not None:
            if isinstance(tslot, int):
                tid = tslot  # numeric topic ids need no existence check (empty scope just prints a note)
            else:
                tid, err = _topic_anchor(store, tg, tslot, by_id)
                if tid is None:
                    bad_topics.append(f"{raw.strip()} — {err}")
                    continue
        targets.setdefault((tg, tid), row)
    if unknown or bad_topics:
        problems = []
        if unknown:
            problems.append(f"not in the database: {', '.join(sorted(set(unknown)))}")
        problems.extend(bad_topics)
        raise ConfigError(
            f"{'; '.join(problems)} — nothing shown. "
            "Add one first with `tgdigest telegram subscribe -c <spec> -a <alias>`; individually-subscribed "
            "topic aliases and their composite targets are listed by `tgdigest telegram subscriptions`"
        )

    for (tg_id, tid), row in targets.items():
        # Header label priority stored alias > @username > bare tg<id>: since v0.39 the user-chosen
        # token IS the handle (-c addresses it directly), so when an alias exists it leads alone —
        # @username is only the legacy fallback for rows predating mandatory tokens.
        if row["alias"]:
            label = str(row["alias"])
        elif row["username"]:
            label = f"@{row['username']}"
        else:
            label = f"tg{tg_id}"
        title = f" ({row['title']})" if row["title"] else ""
        scope = ""
        if tid is not None:
            tname = store.topic_title(tg_id, tid)
            scope = f" · topic {tname}" if tname else f" · topic #{tid}"
        rows = store.channel_posts(tg_id, thread_id=tid)
        kept = [r for r in rows if (r["text"] or "").strip()]
        skipped = len(rows) - len(kept)

        if not kept:
            note = "no posts stored" if not rows else f"no text posts stored ({skipped} media-only)"
            print(f"{label}{title}{scope} — {note}")
            print()
            continue

        head = f"{label}{title}{scope} — {len(kept)} post(s), oldest first"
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


async def _fetch_phase(settings: Settings, store: Store, specs: list | None, *, mode: str = "window"):
    """One client lifecycle around `fetch_all`/`update_all`. Targets are plain live specs (username/
    peer id) or `(spec, tid)` tuples — a tuple anchors that ONE refresh to a single forum topic."""
    from .fetch import fetch_all, start_client, update_all

    client = await start_client(settings)
    try:
        if mode == "catchup":
            return await update_all(client, store, settings, specs)
        return await fetch_all(client, store, settings, specs)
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


def _topic_anchor(store: Store, tg_id: int, alias: str, by_id: dict) -> tuple[int | None, str | None]:
    """Resolve a composite spec's `<channel>/<topic_alias>` slot against the topic_subs store.

    Topic aliases are globally unique within the Telegram namespace (channels ∪ subscribed topics),
    so a mismatched channel part is an honest error naming the owner rather than a silent not-found.
    Returns (numeric anchor | None, human-readable error | None).
    """
    sub = store.topic_sub_by_alias(alias)
    if sub is None:
        return None, (
            f"no individually-subscribed topic with alias {alias!r} — subscribe one with "
            f"`tgdigest telegram subscribe -t <CHANNEL>/<topic_id> -a <alias>`"
        )
    owner = int(sub["tg_id"])
    if owner != tg_id:
        row = by_id.get(owner)
        label = f"@{row['username']}" if row is not None and row["username"] else f"id {owner}"
        return None, f"topic alias {alias!r} belongs to {label}, not this channel"
    return int(sub["topic_id"]), None


def _refresh_tasks(store: Store, specs: list[str]) -> tuple[list[tuple[int | str, int | None]], list[str]]:
    """Resolve download-refresh targets — the same naming `view`/`summarize` accept — into tasks.

    Stored-only and BEFORE any network work: every spec must name a stored channel (or bare
    subscribed topic alias); unknown ones come back in `unknown` for the caller's rc-2 error. A
    `CHANNEL/TOPIC` composite becomes an anchored task for that ONE topic — numeric ids pass through
    unvalidated, the alias form resolves via `_topic_anchor` (a broken slot is a clean ConfigError,
    naming its owner when it exists elsewhere). With no specs at all, default-all enumerates every
    enrolled whole channel plus one anchored task per individually-subscribed topic of each SHELL —
    shells are never pulled whole. Returns (tasks, unknown): tasks are `(live_spec, tid | None)`
    tuples whose live_spec is a username or peer id Telethon can resolve (never an alias string).
    """
    by_id, by_user, by_alias = _snapshot(store)

    def live(row) -> int | str:
        return row["username"] or int(row["tg_id"])

    tasks: list[tuple[int | str, int | None]] = []
    unknown: list[str] = []

    if not specs:
        # Default-all: enrolled channels refresh whole (their topics ride along — one catch-up per
        # channel covers every scope); shells contribute only their individually-subscribed topics.
        for r in by_id.values():
            if r["whole_channel"]:
                tasks.append((live(r), None))
        for s in store.list_topic_subs():
            owner = by_id.get(int(s["tg_id"]))  # FK-backed: the parent always exists
            if owner is not None and not owner["whole_channel"]:
                tasks.append((live(owner), int(s["topic_id"])))
        return tasks, unknown

    seen: set[tuple[int | str, int | None]] = set()
    for raw in specs:
        chan_part, tslot = parse_channel_topic(raw)  # garbage slots raise ConfigError (exit 2)
        spec = normalize_channel_spec(chan_part)     # ditto for garbage channel forms
        row = _resolve_row(spec, by_id, by_user, by_alias)
        if row is None:
            # A bare token that matches no channel may still be a subscribed topic alias on its own
            # (the Telegram alias pool is globally unique — never ambiguous). Composites never fall
            # back this way: their channel part simply doesn't exist.
            sub = (
                store.topic_sub_by_alias(str(spec).strip().lstrip("@").lower())
                if tslot is None and isinstance(spec, str) else None
            )
            owner = by_id.get(int(sub["tg_id"])) if sub is not None else None
            if owner is None:
                unknown.append(str(raw).strip())
                continue
            task = (live(owner), int(sub["topic_id"]))
        elif tslot is None:
            task = (live(row), None)
        elif isinstance(tslot, int):
            task = (live(row), tslot)  # numeric ids pass through unvalidated, as in summarize
        else:
            tid, err = _topic_anchor(store, int(row["tg_id"]), tslot, by_id)
            if tid is None:
                raise ConfigError(err)  # validate-all-first: a broken slot aborts before any network work
            task = (live(row), tid)
        if task not in seen:
            seen.add(task)
            tasks.append(task)
    return tasks, unknown


def _run_summarize(settings: Settings, store: Store, args: argparse.Namespace) -> int:
    """Resolve the day selection into periods, catch up the targets that will actually be digested, then digest them.

    Every time selector contributes days to one union; by default each selected day gets its own
    digest (chronological), and `--merged` collapses a contiguous selection into ONE rolling digest
    per scope under the fixed name `telegram_<scope>_merged.md` — one artifact with no date in its name,
    governed by exactly the same skip-if-exists/`-f` contract as daily files. Which window it covers
    is stated in its header.
    A scope whose output file already exists is skipped outright for that period — no fetch, no LLM
    call — unless `-f`/`--force` asks for regeneration: an existing digest is a user artifact (rule
    9). A channel enters the catch-up plan only while *some* of its scopes still has a missing file
    for *some* selected period; one successful uncapped whole-channel catch-up then guarantees complete
    stored data for every selected day (message ids are monotonic). A channel whose needs are
    exclusively individually-subscribed topics instead gets ONE ANCHORED task per topic — resuming at
    that topic's own watermark, so a topic-only subscription never drags the rest of the chat in. A
    refresh failure skips its scope(s): summarizing partial data would be misleading. Gating is
    task-granular — one failed anchored task costs only its own topic scope, never a sibling's.

    Specs may carry a `/TOPIC_ID` or `/TOPIC_ALIAS` suffix to digest a single forum topic
    (thread-filtered); the alias form resolves through the durable topic_subs store, and a bare
    token that matches no channel may be a subscribed topic alias on its own (the Telegram alias
    pool is globally unique — never ambiguous). Targets dedupe on (channel, resolved topic id), so
    the same group can be digested whole and per-topic in one run. Channel specs accept stored
    aliases too (rule 15) — resolved after username/numeric forms. Refreshes match each scope's need:
    an enrolled channel is caught up whole once (covering every spec of that group), while a topic
    scope without whole enrollment refreshes ANCHORED to its own topic. Whole-channel digests of forum-shaped data get a
    topic-grouped prompt (see summarize_channel); there is deliberately no `chan/general`
    pseudo-spec: NULL-thread posts only appear here, as the leading "No topic" section. With no
    specs at all, EVERY stored scope is digested: enrolled whole channels plus each individually
    subscribed topic — topic-only shells contribute their topics but are never pulled whole.
    """
    from .digest import output_path, summarize_channel

    periods = resolve_periods(args)
    merged = bool(getattr(args, "merged", False))
    _print_period_opener(periods)
    force = bool(getattr(args, "force", False))
    # split specs into (channel part, topic slot | None); garbage specs raise ConfigError → exit 2.
    # The slot is a numeric topic id (int), an alias token (str), or None for whole-channel runs.
    parsed: list[tuple[int | str, int | str | None]] = [parse_channel_topic(s) for s in (getattr(args, "channel", None) or [])]
    explicit_specs = [normalize_channel_spec(chan) for chan, _tid in parsed]

    by_id, by_user, by_alias = _snapshot(store)

    # Scopes whose digest file already exists are skipped outright for that period — no fetch, no LLM
    # call — unless -f. A channel stays in the catch-up queue while ANY of its scopes still lacks a
    # file for ANY selected period (multi-day backfill digests only the missing days). Topic alias
    # slots resolve against topic_subs here and again after refresh; both agree because subscriptions
    # are durable rows that nothing in a fetch run can create or change. Under `--merged` the same
    # gate checks each scope's fixed `_merged.md` rolling file instead of period-dated ones.
    # Catch-up plan keyed by channel: which scopes still need a refresh (None = the whole channel,
    # an int = one forum topic). Materialized below into fetch-phase tasks once every scope is seen.
    needs: dict[int, set[int | None]] = {}
    live_of: dict[int, int | str] = {}  # tg_id -> spec Telethon can resolve live (never an alias)

    def queue_channel(row, tid: int | None) -> None:
        """Skip-gate one scope; record its channel for catch-up while anything is missing."""
        tg_id = int(row["tg_id"])
        if not force and all(
            output_path(settings, store, tg_id, row["username"], tid, pe, merged=merged).exists()
            for pe in periods
        ):
            return              # every selected day already digested — this scope needs no work
        needs.setdefault(tg_id, set()).add(tid)
        live_of[tg_id] = row["username"] or tg_id

    if explicit_specs:
        for (_chan, tslot), spec in zip(parsed, explicit_specs):
            row = _resolve_row(spec, by_id, by_user, by_alias)
            tid: int | None = None
            broken = False
            if row is None:
                # Unknown channels are never auto-imported (the digest loop reports them with a
                # hint), but a bare token may still be a subscribed topic alias — queue the parent
                # channel for catch-up exactly like the composite form does below.
                sub = (
                    store.topic_sub_by_alias(str(spec).strip().lstrip("@").lower())
                    if tslot is None and isinstance(spec, str) else None
                )
                owner = by_id.get(int(sub["tg_id"])) if sub is not None else None
                if owner is None:
                    continue
                row = owner
                tid = int(sub["topic_id"])
            elif tslot is not None:
                if isinstance(tslot, int):
                    tid = tslot  # numeric ids pass through unvalidated (as in the digest loop)
                else:
                    tid, _err = _topic_anchor(store, int(row["tg_id"]), tslot, by_id)
                    broken = tid is None  # the digest loop re-resolves and reports it with exit-1 leniency
            if not broken:
                queue_channel(row, tid)
    else:
        # Default: every stored scope — enrolled whole channels plus each individually-subscribed
        # topic. Topic-only shells (whole_channel=0) contribute only their topics, never a
        # whole-channel pull; an enrolled channel's whole catch-up covers its subscribed topics too.
        for r in by_id.values():
            if r["whole_channel"]:
                queue_channel(r, None)
        for s in store.list_topic_subs():
            owner = by_id.get(int(s["tg_id"]))  # FK-backed: the parent always exists
            if owner is not None:
                queue_channel(owner, int(s["topic_id"]))

    # Materialize the plan: a whole-channel need collapses to ONE plain-spec catch-up that covers
    # every topic scope of that channel; otherwise each topic gets its own ANCHORED task resuming at
    # its watermark — subscribing one topic never drags the rest of the chat in. Plain specs keep
    # the legacy shape (`_run_targets` accepts both); tuples anchor a single forum topic.
    to_fetch: list = []
    for tg_id, tids in needs.items():
        if None in tids:
            to_fetch.append(live_of[tg_id])
        else:
            to_fetch.extend((live_of[tg_id], tid) for tid in sorted(tids))

    refreshed: set[tuple[int, int | None]] = set()  # successful (tg_id, anchor) pairs — task-granular
    if to_fetch:
        print(f"Catching up {len(to_fetch)} target(s) from Telegram before summarizing ...", flush=True)
        try:
            results, _fetch_failures = asyncio.run(_fetch_phase(settings, store, to_fetch, mode="catchup"))
            for res in results:
                refreshed.add((int(res.tg_id), getattr(res, "thread_id", None)))
        except Exception as exc:  # noqa: BLE001 — e.g. missing credentials / proxy down; keep going with fresh channels
            print(
                f"ERROR catching up {len(to_fetch)} target(s): {exc} — check credentials/proxy "
                "or run `tgdigest telegram update`/`tgdigest telegram fetch` first; unrefreshable channels will be skipped",
                file=sys.stderr,
            )

    # Re-read the DB after any refresh (channel metadata can change during a fetch) and resolve the
    # final targets: (tg_id, resolved topic id) -> row. Topic alias slots re-resolve through the same
    # durable topic_subs store the queue side used — subscriptions never appear or vanish mid-run.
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
                # A bare token that matches no channel may still be a subscribed topic alias.
                sub = (
                    store.topic_sub_by_alias(str(spec).strip().lstrip("@").lower())
                    if tslot is None and isinstance(spec, str) else None
                )
                owner = by_id2.get(int(sub["tg_id"])) if sub is not None else None
                if owner is not None:
                    add_target((int(sub["tg_id"]), int(sub["topic_id"])), owner)
                    continue
                failures += 1  # unknown target counts as a failure → exit 1 like any other skip
                spec_label = f"@{spec}" if isinstance(spec, str) else f"id {spec}"
                print(
                    f"ERROR {spec_label}: not in the database — skipping. "
                    f"Subscribe it first with `tgdigest telegram subscribe -c {chan_spec} -a <alias>`",
                    file=sys.stderr,
                )
                continue
            tg = int(row["tg_id"])
            tid: int | None = None
            if tslot is not None:
                if isinstance(tslot, int):
                    tid = tslot  # numeric ids pass through unvalidated (as before) — empty scope prints a note
                else:
                    tid, err = _topic_anchor(store, tg, tslot, by_id2)
                    if tid is None:
                        failures += 1
                        print(f"ERROR {chan_spec}: {err} — skipping", file=sys.stderr)
                        continue
            add_target((tg, tid), row)
    else:
        # Default enumeration mirrors the queue side: enrolled whole channels first (stored order),
        # then every individually-subscribed topic scope. Shells contribute only their topics.
        for row in by_id2.values():
            if row["whole_channel"]:
                add_target((int(row["tg_id"]), None), row)
        for s in store.list_topic_subs():
            owner = by_id2.get(int(s["tg_id"]))  # FK-backed: the parent always exists
            if owner is not None:
                add_target((int(s["tg_id"]), int(s["topic_id"])), owner)

    for period in periods:  # chronological; split mode yields one period per selected day
        for tg_id, tid, row in targets:
            # Existence gate again at write time, per period: a channel enters catch-up when ANY of
            # its scopes misses ANY period, so each scope's own file still gets its individual check —
            # a default run never overwrites anything without -f, and the rolling `_merged.md` name
            # gates exactly like a period-dated one.
            if not force:
                existing = output_path(settings, store, tg_id, row["username"], tid, period, merged=merged)
                if existing.exists():
                    skipped += 1
                    display = row["title"] or (f"@{row['username']}" if row["username"] else f"tg{tg_id}")
                    print(f"[{display}] {existing} exists — skipping (-f to regenerate)", flush=True)
                    continue
            if tg_id in needs and (tg_id, None) not in refreshed and (tg_id, tid) not in refreshed:
                failures += 1
                scope_disp = f"@{row['username'] or tg_id}" + (f"/{tid}" if tid is not None else "")
                print(
                    f"ERROR {scope_disp}: needs a Telegram refresh before summarizing "
                    "but the refresh failed — skipping (re-run after fixing credentials/proxy)",
                    file=sys.stderr,
                )
                continue
            try:
                topic_title = store.topic_title(tg_id, tid) if tid is not None else None
                path = summarize_channel(
                    settings, store, tg_id, row["username"], row["title"], period,
                    thread_id=tid, topic_title=topic_title, merged=merged,
                )
                if path:
                    digested += 1
            except Exception as exc:  # noqa: BLE001 — keep going with other targets
                failures += 1
                spec_disp = f"@{row['username'] or tg_id}" + (f"/{tid}" if tid is not None else "")
                print(f"ERROR digesting {spec_disp}: {exc}", file=sys.stderr)

    done = f"Done: {digested} digest(s) written"
    if skipped:
        done += f", {skipped} skipped (digest exists)"
    print(done + f", {failures} error(s).")
    return 1 if failures else 0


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
                "-m takes stored SERIES aliases (see `tgdigest board subscriptions`)"
            )
        raise ConfigError(
            f"-m takes a stored SERIES alias, not {s!r}: the BOARD/SUBJECT-FILTER pair form no longer "
            "addresses series in view/summarize — find the alias in `tgdigest board subscriptions`, "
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
    """One kind-aware spec rendering shared by the `board subscriptions` cells and board view headers.

    Series show their subject filter verbatim; WATCHES store their thread number as a sentinel
    filter, so theirs carries an explicit [watch] marker — otherwise `s/3754911` is indistinguishable
    from a series whose filter text happens to be digits (both are real variants in the wild)."""
    spec = f"{row['board']}/{row['subject_filter']}"
    return spec if row["thread_num"] is None else f"{spec} [watch]"


def _cmd_board_view(store: Store, multis: list[str], singles: list[str], markdown: bool = False) -> int:
    """Print a subscription's stored posts to stdout — pure-DB, never touches the network.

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
    Blank lines inside one post collapse on every surface (render-time only)."""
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
            "Subscribe one first with `tgdigest board subscribe -m BOARD/SUBJECT-FILTER -a <alias>` "
            "(series) or `-s 2ch thread URL / BOARD/THREAD-NUM -a <alias>` (watch)"
        )

    for row in targets.values():
        cid = int(row["id"])
        label = f"{row['alias']} ({_board_spec_cell(row)})"   # kind-aware — watch rows show [watch]
        rows = store.board_posts(cid)
        kept = [r for r in rows if (r["text"] or "").strip()]
        skipped = len(rows) - len(kept)

        if not kept:
            note = "no posts stored" if not rows else f"no text posts stored ({skipped} file-only)"
            print(f"{label} — {note}")
            print()
            continue

        head = f"{label} — {len(kept)} post(s), oldest first"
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


def _cmd_board_subscriptions(
    settings: Settings, remove_specs: list[str] | None = None, show_all: bool = False,
    *, dry_run: bool = False,
) -> int:
    """Subscription inventory with per-thread detail, plus atomic removal.

    One header row per subscription (alias-sorted, carrying spec + post count + latest post + last
    fetch), followed by indented thread lines sorted by OP time — the same key view/digest sections
    use, never the thread number. Active threads only by default; `--all` adds frozen ones marked
    `[inactive]`. Each thread line ends with its browser URL (derived display-time from board +
    number via api2ch's link model — nothing is stored, so a mirror change can't stale it).
    Unlike Telegram channels a board subscription always carries its deterministic
    alias (assigned at subscribe time, never NULL), so there is no fill-hint footer here. `--remove`
    validates ALL specs before deleting anything — one unknown spec removes nothing at all — and
    relies on the FK cascade for posts AND thread rows; written digests in out/ are user artifacts
    and are never touched (rule 12). `--dry-run` runs the identical validation, then reports each
    planned removal prefixed 'Would remove' — subscription, posts and thread rows all stay put."""
    if dry_run and not remove_specs:
        raise ConfigError("--dry-run needs at least one --remove SPEC — nothing to preview")

    def spec(r) -> str:
        return _board_spec_cell(r)   # kind-aware cell — watch rows carry the [watch] marker here too

    with Store(settings.paths.db) as store:
        rows = store.list_board_channels()
        if remove_specs:
            by_alias = {str(r["alias"]).lower(): r for r in rows}
            pairs = {(r["board"], r["subject_filter"]): r for r in rows}
            targets: dict[int, object] = {}  # channel_id -> enriched row (dedupes alias/pair duplicates)
            unknown: list[str] = []
            for raw in remove_specs:
                s = str(raw).strip()
                if "/" not in s:
                    row = by_alias.get(s.lower())
                else:
                    board, subject = parse_board_spec(s)  # ConfigError on garbage (exit 2, nothing removed)
                    row = pairs.get((board, subject))
                if row is None:
                    unknown.append(str(raw).strip())
                else:
                    targets[int(row["id"])] = row
            if unknown:
                raise ConfigError(
                    f"no such stored board subscription(s): {', '.join(sorted(set(unknown)))} — nothing removed "
                    "(see `tgdigest board subscriptions` for what is stored)"
                )
            for cid, row in targets.items():
                if not dry_run:
                    store.remove_board_channel(cid)  # posts + thread rows cascade (FK ON DELETE CASCADE)
                verb = "Would remove" if dry_run else "Removed"   # kind-aware identity — watch rows carry [watch] like every other surface
                print(
                    f"{verb} {spec(row)} (alias {row['alias']}) "
                    f"— {row['post_count']} post(s)"
                )
            if dry_run:
                print("Dry run — nothing removed")
            else:
                rows = store.list_board_channels()  # re-read AFTER removals so the table reflects current state

        if not rows:
            print("No board subscriptions stored yet. Add one with e.g.:  tgdigest board subscribe -m 's/GNULinux thread' -a <alias>")
            return 0

        alias_w = max(len(str(r["alias"])) for r in rows) + 2
        spec_w = max(len(spec(r)) for r in rows) + 2
        print(f"{'ALIAS':<{alias_w}} {'SPEC':<{spec_w}} {'POSTS':>6}  {'LATEST POST':>16}  LAST FETCH")
        for r in rows:
            latest = _fmt_ts(r["latest_post"])
            fetched = _fmt_ts(r["last_fetched_at"]) if r["last_fetched_at"] else "never"
            print(f"{str(r['alias']):<{alias_w}} {spec(r):<{spec_w}} {r['post_count']:>6}  {latest:>16}  {fetched}")
            # per-thread lines under their subscription, OP-time ascending (thread number never orders)
            counts: dict[int, int] = {}
            for p in store.board_posts(int(r["id"])):
                counts[int(p["thread_num"])] = counts.get(int(p["thread_num"]), 0) + 1
            threads = store.list_board_threads(int(r["id"]), include_inactive=show_all)
            for t in threads:
                mark = "" if int(t["active"]) else " [inactive]"   # freeze marker rides right after the number
                subject = str(t["subject"]).strip()   # empty subject falls back to the bare number — no duplicate token
                tail = f" · {subject}" if subject else ""
                url = thread_url(str(r["board"]), int(t["thread_num"]))  # display-time derivation — never stored, can't stale
                print(
                    f"    #{t['thread_num']}{mark}{tail} · op {_fmt_ts(t['created_ts'])} · "
                    f"{counts.get(int(t['thread_num']), 0)} post(s) · {url}"
                )
            if not threads and not show_all:
                print("    (no active threads)")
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


async def _board_sync_phase(store: Store, rows) -> set[int]:
    """One async catch-up phase for `board summarize` — client lifecycle mirrors subscribe's.

    Each queued subscription gets exactly ONE sync pass covering the whole multi-day selection (ids
    are monotonic per thread, so one successful pass after a period's end makes that period complete).
    Per-subscription failures print ERROR lines and continue with the others — an unrefreshable
    subscription is simply left out of `synced` and skipped at digest time rather than digested from
    stale data. The client is closed in finally even when a pass fails."""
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
            # Same phrasing as `board subscribe`'s result line, so board sync narration is uniform;
            # lifecycle churn (freeze/reactivate) only shows up when there IS churn.
            line = f"  {res.alias}: adopted {len(res.adopted_threads)} thread(s), +{res.new_posts} post(s)"
            if res.deactivated:
                line += f", froze {len(res.deactivated)}"
            if res.reactivated:
                line += f", resumed {len(res.reactivated)}"
            print(line, flush=True)
    finally:
        await client.close()
    return synced


def _run_board_summarize(settings: Settings, store: Store, args: argparse.Namespace) -> int:
    """Resolve the day selection into periods, sync subscriptions that will actually be digested, then digest them.

    Board sibling of `_run_summarize` with the same contracts: every selector contributes days to one
    union; by default each selected day gets its own digest (chronological) under out/<label>/, and
    `--merged` collapses a contiguous selection into ONE rolling `board_2ch_<alias>_merged.md` per subscription.
    A scope whose output file already exists is skipped outright for that period — no sync, no LLM call —
    unless `-f` asks for regeneration (an existing digest is a user artifact). Unlike Telegram there are
    no topic slots and aliases never change after subscribe, so kind-addressed targets (`-m` series /
    `-s` watch; none given = every stored subscription) resolve in ONE pass: unknown ones
    report ERROR lines immediately and count as failures (never auto-subscribed), known ones queue for
    catch-up while ANY selected period still lacks their file. One successful uncapped sync per
    subscription then covers the whole window; a subscription whose sync fails is skipped — summarizing
    stale or partial data would be misleading."""
    from .digest import board_output_path, summarize_board

    periods = resolve_periods(args)
    merged = bool(getattr(args, "merged", False))
    _print_period_opener(periods)
    force = bool(getattr(args, "force", False))

    # Resolve ALL targets first (garbage/wrong-kind syntax raises ConfigError → exit 2 before any work);
    # targets dedupe on channel id so one subscription reached through several forms collapses to a single scope.
    # Kind-addressed: -m takes series aliases, -s watch aliases/pairs/URLs; no targets = every stored row
    # (unchanged default — the blanket catch-up contract covers all of them). Unknown specs stay lenient
    # here (ERROR line + counted failure), exactly like before.
    candidates: list[object] = []
    seen_ids: set[int] = set()
    failures = 0
    multis = getattr(args, "multis", None) or []
    singles = getattr(args, "singles", None) or []
    if multis or singles:
        for resolver, raws in ((_resolve_series_target, multis), (_resolve_watch_target, singles)):
            for raw in raws:
                row = resolver(store, str(raw))
                if row is None:
                    failures += 1
                    print(
                        f"ERROR {str(raw).strip()}: not a stored board subscription — skipping. "
                        "Subscribe it first with `tgdigest board subscribe -m BOARD/SUBJECT-FILTER -a <alias>` "
                        "(series) or `-s 2ch thread URL / BOARD/THREAD-NUM -a <alias>` (watch)",
                        file=sys.stderr,
                    )
                    continue
                cid = int(row["id"])
                if cid not in seen_ids:
                    seen_ids.add(cid)
                    candidates.append(row)
    else:
        candidates = list(store.list_board_channels())

    # Skip gate: a subscription is caught up only while SOME selected period still lacks its digest
    # file (multi-day backfill syncs once and digests only the missing days). Board aliases are fixed,
    # so every path is definite here — no deferred resolution like Telegram's topic slots.
    to_sync = []
    for row in candidates:
        if not force and all(
            board_output_path(settings, str(row["alias"]), pe, merged=merged).exists() for pe in periods
        ):
            continue  # every selected day already digested — nothing to sync or regenerate
        to_sync.append(row)

    synced_ids: set[int] = set()
    if to_sync:
        print(f"Catching up {len(to_sync)} subscription(s) from the board before summarizing ...", flush=True)
        try:
            synced_ids = asyncio.run(_board_sync_phase(store, to_sync))
        except Exception as exc:  # noqa: BLE001 — e.g. missing api2ch / mirror down; skip unrefreshable ones
            print(
                f"ERROR catching up {len(to_sync)} subscription(s) from the board: {exc} — "
                "check network/mirror access; unrefreshable subscriptions will be skipped",
                file=sys.stderr,
            )
    sync_queued = {int(r["id"]) for r in to_sync}

    digested = 0
    skipped = 0
    for period in periods:  # chronological; split mode yields one period per selected day
        for row in candidates:
            cid = int(row["id"])
            alias = str(row["alias"])
            existing = board_output_path(settings, alias, period, merged=merged)
            if not force and existing.exists():
                skipped += 1
                print(f"[{alias}] {existing} exists — skipping (-f to regenerate)", flush=True)
                continue
            if cid in sync_queued and cid not in synced_ids:
                failures += 1
                print(
                    f"ERROR {alias}: needs a board sync before summarizing but it failed — skipping "
                    "(re-run after fixing the mirror/network problem)",
                    file=sys.stderr,
                )
                continue
            try:
                path = summarize_board(settings, store, row, period, merged=merged)
                if path:
                    digested += 1
            except Exception as exc:  # noqa: BLE001 — keep going with other targets
                failures += 1
                print(f"ERROR digesting {alias}: {exc}", file=sys.stderr)

    done = f"Done: {digested} digest(s) written"
    if skipped:
        done += f", {skipped} skipped (digest exists)"
    print(done + f", {failures} error(s).")
    return 1 if failures else 0


# --- global (cross-provider) commands --------------------------------------------------

def _run_global(settings: Settings, args: argparse.Namespace) -> int:
    """Dispatch for the three top-level leaves — no provider stamp by construction."""
    if args.command == "update":
        return _global_update(settings)
    if args.command == "summarize":
        return _global_summarize(settings, args)
    if args.command == "subscriptions":
        return _global_subscriptions(settings, show_all=getattr(args, "show_all", False))
    raise ConfigError(f"unknown global command {args.command!r}")  # argparse guards this; defensive only


def _global_update(settings: Settings) -> int:
    """Catch up EVERYTHING stored — telegram channels/topics plus board series/watches — in one pass.

    No specifiers by design: the telegram phase is `_refresh_tasks(store, [])` default-all (enrolled
    whole channels + each shell's individually-subscribed topics) with an uncapped catch-up; the
    board phase syncs every stored subscription. The phases are INDEPENDENT — a total failure of one
    prints an ERROR line and the other still runs (the same leniency `_run_summarize` already applies
    to its fetch phase): `tgdigest update` always does as much as it can and reports the rest."""
    with Store(settings.paths.db) as store:
        tg_tasks, _unknown = _refresh_tasks(store, [])  # default-all; no specs => unknown is always []
        bd_rows = list(store.list_board_channels())
        if not tg_tasks and not bd_rows:
            print(
                "Nothing stored yet — nothing to update. Add subscriptions with:  "
                "tgdigest telegram subscribe -c @username -a <alias>   or   "
                "tgdigest board subscribe -m 's/GNULinux thread' -a <alias>",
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
    with Store(settings.paths.db) as store:
        print("Telegram:", flush=True)
        rc_tg = _run_summarize(settings, store, args)
        print()  # breathing room between the two providers' output on one screenful
        print("Board subscriptions:", flush=True)
        rc_bd = _run_board_summarize(settings, store, args)
    return 1 if (rc_tg or rc_bd) else 0


def _global_subscriptions(settings: Settings, *, show_all: bool = False) -> int:
    """Aggregate inventory: BOTH providers' subscription listings in one pass — telegram first, board second.

    Read-only by design: no `--remove` at the top level, because the alias pools are disjoint namespaces
    (rule 15) — a bare token can legitimately name subscriptions on both providers, so cross-provider
    removal would be ambiguous; kind-specific removal stays in the provider leaves where specs are
    unambiguous. Each section prints bit-for-bit what that provider's own `subscriptions` command
    prints (pure DB, zero network), under the same phase banners as `_global_update`; empty stores yield
    each provider's honest "not yet stored" note. `--all` passes through to the BOARD side only — frozen
    threads marked `[inactive]`; telegram has no frozen concept and is unaffected."""
    print("Telegram:", flush=True)
    tg_rc = _cmd_subscriptions(settings)
    print()  # breathing room between the two providers' output on one screenful
    print("Board subscriptions:", flush=True)
    bd_rc = _cmd_board_subscriptions(settings, show_all=show_all)
    return max(tg_rc, bd_rc)  # pure listings — a nonzero rc from either side still surfaces


def _run(args: argparse.Namespace) -> int:
    settings = load_settings(getattr(args, "config", None))
    # Provider dispatch: each namespace stamps its own `provider` via set_defaults while the leaf
    # command overwrites args.command as parsing descends — both are known here. Every provider gets
    # its own branch and same-named leaves across namespaces can never collide.
    provider = getattr(args, "provider", None)
    if provider == "telegram":
        return _run_telegram(settings, args)
    if provider == "board":
        return _run_board(settings, args)
    return _run_global(settings, args)  # top-level update/summarize/subscriptions — no provider stamp by construction


def _run_telegram(settings: Settings, args: argparse.Namespace) -> int:
    """Dispatch for the telegram namespace — args.command is the leaf name (login/fetch/...)."""

    if args.command == "subscriptions":
        # opens its own Store (like board subscriptions — remove+list share one connection there too)
        return _cmd_subscriptions(
            settings, getattr(args, "remove", None), dry_run=getattr(args, "dry_run", False)
        )

    if args.command == "login":
        asyncio.run(_login_async(settings))
        return 0

    with Store(settings.paths.db) as store:
        if args.command == "view":
            specs = getattr(args, "channel", None) or []
            if not specs:  # required=True normally guarantees this; belt-and-braces
                raise ConfigError("no channel given — use `tgdigest telegram view -c <spec>`")
            return _cmd_view(store, specs, markdown=getattr(args, "markdown", False))

        if args.command == "fetch":
            specs = getattr(args, "channel", None) or []
            settings = _with_limit(settings, getattr(args, "limit", None))
            if not specs and not store.list_channels():
                print("No channels stored yet — add one with:  tgdigest telegram subscribe -c @username -a <alias>")
                return 0
            # Stored-only refresh in view/summarize naming (composites anchor ONE topic); resolved
            # before any network work. Unknown specs are never imported here — subscribe adds.
            tasks, unknown = _refresh_tasks(store, specs)
            if unknown:
                raise ConfigError(
                    f"not in the database: {', '.join(sorted(set(unknown)))} — nothing fetched. "
                    "Add one first with `tgdigest telegram subscribe -c <spec> -a <alias>` "
                    "(fetch only re-imports stored channels)"
                )
            _, failures = asyncio.run(_fetch_phase(settings, store, tasks, mode="window"))
            print(f"Done: {failures} error(s).")
            return 1 if failures else 0

        if args.command == "update":
            specs = getattr(args, "channel", None) or []
            if not specs and not store.list_channels():
                print("No channels stored yet — nothing to update. Add one with:  tgdigest telegram subscribe -c @username -a <alias>")
                return 0
            # Same contract as fetch: stored-only, composite-aware, resolved before any network work.
            tasks, unknown = _refresh_tasks(store, specs)
            if unknown:
                raise ConfigError(
                    f"not in the database: {', '.join(sorted(set(unknown)))} — nothing updated. "
                    "Add one first with `tgdigest telegram subscribe -c <spec> -a <alias>` "
                    "(update only catches up stored channels)"
                )
            _, failures = asyncio.run(_fetch_phase(settings, store, tasks, mode="catchup"))
            print(f"Done: {failures} error(s).")
            return 1 if failures else 0

        if args.command == "subscribe":
            return _cmd_subscribe(settings, store, args)

        # summarize (default command path)
        return _run_summarize(settings, store, args)


def _run_board(settings: Settings, args: argparse.Namespace) -> int:
    """Dispatch for the board namespace — args.command is the leaf name (subscribe/update/list/view/summarize/subscriptions).

    Boards have no login counterpart (api2ch is an anonymous read API), and [telegram].proxy never
    applies to board traffic; the api2ch client talks to public mirrors directly. Spec resolution,
    skip gates and error shapes mirror the telegram leaves so both namespaces behave identically."""
    cmd = args.command

    if cmd == "subscribe":
        # One entity per invocation (mirrors `telegram subscribe`): exactly one of -m/-s plus a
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
                print("No board subscriptions stored yet — nothing to update. Add one with:  tgdigest board subscribe -m 's/GNULinux thread' -a <alias>")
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
                        "Subscribe one first with `tgdigest board subscribe -m BOARD/SUBJECT-FILTER -a <alias>` "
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

    if cmd == "subscriptions":
        # opens its own Store (like its telegram sibling — remove+list share one connection)
        return _cmd_board_subscriptions(
            settings, getattr(args, "remove", None), show_all=getattr(args, "show_all", False),
            dry_run=getattr(args, "dry_run", False),
        )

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
            return _cmd_board_view(store, multis, singles, markdown=getattr(args, "markdown", False))

    if cmd == "list":
        # live discovery — validated before any network work (exit 2), no DB involved at all
        board_code = validate_board_code(getattr(args, "board_code", ""))
        return _cmd_board_list(board_code)

    # summarize (default command path — every leaf is explicitly dispatched above; this is the fall-through)
    with Store(settings.paths.db) as store:
        return _run_board_summarize(settings, store, args)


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
    """`board subscribe`: register ONE subscription under a user-chosen alias and run its first pass.

    Exactly one spec flag per invocation (argparse cannot enforce exclusivity of two optionals — the
    runtime guard mirrors telegram subscribe's; aliases pair unambiguously with the entity they name).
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
            "board subscribe needs exactly one spec flag: `-m BOARD/SUBJECT-FILTER` for a thread "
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
    """Client lifecycle for a `board subscribe` add (mirrors telegram's `_run_subscribe_async`).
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
