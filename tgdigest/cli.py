"""Command line interface: tgdigest login | fetch | update | topics | view | summarize | channels."""

from __future__ import annotations

import argparse
import asyncio
import os
import sys

from . import __version__
from .config import ConfigError, Settings, load_settings
from .db import Store
from .fetch import (
    ConnectionFailedError,
    normalize_channel_spec,
    parse_channel_topic,
    reject_topic_suffixes,
)
from .periods import PeriodError, resolve_period


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tgdigest",
        description="Download posts from Telegram channels and summarize them with a local LLM.",
    )
    parser.add_argument("--version", action="version", version=f"tgdigest {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    cfg = argparse.ArgumentParser(add_help=False)
    cfg.add_argument("--config", metavar="PATH", help="config file path (default: ./config.toml)")

    common = argparse.ArgumentParser(add_help=False, parents=[cfg])
    common.add_argument(
        "-c", "--channel", action="append", metavar="SPEC",
        help="target channel (@username, t.me link or numeric id), repeatable; "
             "default: all channels stored in the database. summarize also accepts "
             "CHANNEL/TOPIC_ID to digest a single forum topic",
    )

    sub.add_parser("login", parents=[cfg], help="create or refresh the Telegram session")

    fetch = sub.add_parser(
        "fetch", parents=[common],
        help="window import: download the newest posts of each target channel into the database "
             "(size = --limit or [digest].fetch_limit; 0 = unlimited)",
    )
    fetch.add_argument("--limit", type=int, metavar="N",
                       help="how many newest posts per channel for this run (overrides [digest].fetch_limit; 0 = unlimited)")

    sub.add_parser(
        "update", parents=[common],
        help="catch-up: download every post missing since each stored channel's last sync — uncapped. "
             "Channels not in the database fail with a hint (use `fetch -c` to import them first)",
    )

    topics = sub.add_parser(
        "topics", parents=[cfg],
        help="list a forum group's topics (subchats) live and cache their titles; "
             "use an id as in `summarize/view -c CHANNEL/TOPIC_ID`",
    )
    topics.add_argument(
        "-c", "--channel", action="append", required=True, metavar="SPEC",
        help="forum group to list (@username, t.me link or numeric id), repeatable; at least one required",
    )

    view = sub.add_parser(
        "view", parents=[cfg],
        help="print a channel's stored text posts to stdout, oldest first "
             "(media-only posts are skipped but counted; read-only — never fetches)",
    )
    view.add_argument(
        "-c", "--channel", action="append", required=True, metavar="SPEC",
        help="channel to view (@username, t.me link, numeric id or CHANNEL/TOPIC_ID for one "
             "forum topic), repeatable; at least one required",
    )
    view.add_argument(
        "-M", "--markdown", action="store_true",
        help="render as Markdown (H1 channel header, '### <id>' post headings with italic "
             "timestamp) for glow/less; post text is passed through verbatim, never escaped",
    )

    summarize = sub.add_parser(
        "summarize", parents=[common],
        help="write Markdown digests for a time period; channels whose data is older "
             "than the period are refreshed from Telegram first",
    )
    group = summarize.add_mutually_exclusive_group(required=True)
    group.add_argument("--today", action="store_true", help="posts from today (local time)")
    group.add_argument("--yesterday", action="store_true", help="posts from yesterday (local time)")
    group.add_argument("--day", metavar="YYYY-MM-DD", help="posts from one specific day, e.g. 2026-12-18")
    group.add_argument("--last-week", action="store_true", help="the most recent complete ISO week (Mon–Sun, local time)")
    group.add_argument("--week", metavar="YYYY-Www", help="a specific completed ISO week, year required, e.g. 2026-W50")
    summarize.add_argument(
        "--fetch", action="store_true",
        help="force-refresh target channels from Telegram even when they already look fresh",
    )

    ch = sub.add_parser(
        "channels", parents=[cfg],
        help="list stored channels with post counts and freshness info; --remove deletes one",
    )
    ch.add_argument(
        "--remove", action="append", metavar="SPEC", dest="remove",
        help="delete a channel together with its posts (repeatable). All specs are validated "
             "first — an unknown spec removes nothing at all",
    )
    return parser


def _fmt_ts(value: str | None) -> str:
    """Compact 'YYYY-MM-DD HH:MM' display for a stored ISO timestamp."""
    if not value:
        return "-"
    return value.replace("T", " ")[:16]


def _remove_channels(store: Store, specs: list[str]) -> None:
    """Delete channels and their posts (FK cascade). All specs are validated first —
    an unknown spec raises before anything is removed, so removals are atomic."""
    reject_topic_suffixes(specs, "channels --remove")  # removal always works on whole channels
    by_id, by_user = _snapshot(store)
    targets: dict[int, object] = {}  # tg_id -> row (dedupes @foo / foo / numeric id alike)
    unknown: list[str] = []
    for raw in specs:
        spec = normalize_channel_spec(raw)  # ConfigError on garbage specs propagates (exit 2)
        row = _resolve_row(spec, by_id, by_user)
        if row is None:
            unknown.append(str(raw).strip())
        else:
            targets[int(row["tg_id"])] = row
    if unknown:
        raise ConfigError(
            f"no such stored channel(s): {', '.join(sorted(set(unknown)))} — nothing removed "
            "(see `tgdigest channels` for what is stored)"
        )
    for tg_id, row in targets.items():
        store.remove_channel(tg_id)
        label = f"@{row['username']}" if row["username"] else f"tg{tg_id}"
        print(f"Removed {label} ({row['post_count']} post(s))")


def _cmd_channels(settings: Settings, remove_specs: list[str] | None = None) -> int:
    with Store(settings.paths.db) as store:
        if remove_specs:
            _remove_channels(store, remove_specs)
        rows = store.list_channels()
    if not rows:
        print("No channels stored yet. Add one with e.g.:  tgdigest fetch --channel some_channel")
        return 0

    name_w = max(len(r["username"] or f"tg{r['tg_id']}") for r in rows) + 2
    title_w = min(max((len(r["title"] or "") for r in rows), default=5), 48) + 2
    print(f"{'CHANNEL':<{name_w}} {'TITLE':<{title_w}} {'POSTS':>6}  {'LATEST POST':>16}  LAST FETCH")
    for r in rows:
        name = f"@{r['username']}" if r["username"] else f"tg{r['tg_id']}"
        title = (r["title"] or "")[:48]
        latest = _fmt_ts(r["latest_post"])
        fetched = _fmt_ts(r["last_fetched_at"]) if r["last_fetched_at"] else "never"
        print(f"{name:<{name_w}} {title:<{title_w}} {r['post_count']:>6}  {latest:>16}  {fetched}")
    return 0


def _with_limit(settings: Settings, limit: int | None) -> Settings:
    if limit is None:
        return settings
    if limit < 0:
        raise ConfigError("--limit must be >= 0 (0 = unlimited window)")
    from dataclasses import replace

    return replace(settings, digest=replace(settings.digest, fetch_limit=limit))


def _validate_update_targets(store: Store, specs: list[str]) -> None:
    """Every explicit `update` spec must name a stored channel — checked before any network work."""
    by_id, by_user = _snapshot(store)
    unknown = []
    for raw in specs:
        if _resolve_row(normalize_channel_spec(raw), by_id, by_user) is None:
            unknown.append(str(raw).strip())
    if unknown:
        raise ConfigError(
            f"not in the database: {', '.join(sorted(set(unknown)))} — nothing updated. "
            "Import one first with `tgdigest fetch -c <spec>` (update only catches up stored channels)"
        )


async def _list_topics_async(settings: Settings, store: Store, specs: list[int | str]) -> int:
    """Live-list one forum group's topics per spec and refresh their cached titles.

    Network errors for a single channel are reported but do not stop the others (like
    `fetch`/`update`); non-forum chats print a clean note instead of an error dump.
    Returns 0 when every listed channel is a forum, 1 otherwise.
    """
    from .fetch import cache_forum_topics, resolve_channel, start_client

    client = await start_client(settings)
    failures = 0
    try:
        for spec in specs:
            try:
                entity = await resolve_channel(client, spec)
            except Exception as exc:  # noqa: BLE001 — keep listing other channels
                label = f"@{spec}" if isinstance(spec, str) else f"id {spec}"
                print(f"ERROR {label}: cannot be opened: {exc}", file=sys.stderr)
                failures += 1
                continue

            name = getattr(entity, "title", None) or (f"@{entity.username}" if getattr(entity, "username", None) else str(entity.id))
            topics = await cache_forum_topics(client, entity, store)
            if topics is None:
                print(f"{name} ({entity.id}): not a forum — no topics to list")
                failures += 1
                continue

            counts = store.topic_post_counts(int(entity.id))
            width = max((len(str(t.id)) for t in topics), default=1) + 2
            print(f"{name} ({entity.id}) — {len(topics)} topic(s):")
            for t in sorted(topics, key=lambda t: int(t.id)):
                closed = " [closed]" if getattr(t, "closed", False) else ""
                n = counts.get(int(t.id), 0)
                print(f"  {str(t.id):<{width}}{(t.title or '')[:60]}{closed} — {n} stored post(s)")
            if topics:
                # example points at a real target: busiest topic first (ties -> lowest id), not enumeration order
                example = min(topics, key=lambda t: (-counts.get(int(t.id), 0), int(t.id)))
                print(f"  digest one with: summarize/view -c CHANNEL/TOPIC_ID, e.g. -c {entity.id}/{example.id}")
    finally:
        await client.disconnect()
    return 1 if failures else 0


def _cmd_topics(settings: Settings, store: Store, specs: list[str]) -> int:
    """`topics -c SPEC...`: live topic listing + DB cache. Stored channels only (like update) —
    an unknown spec is a clean error before any network work."""
    reject_topic_suffixes(specs, "topics")  # topics lists a whole group; no /TOPIC_ID here
    normalized = [normalize_channel_spec(s) for s in specs]

    by_id, by_user = _snapshot(store)
    unknown = []
    queued: set[int] = set()
    targets: list[int | str] = []
    for spec in normalized:
        row = _resolve_row(spec, by_id, by_user)
        if row is None:
            unknown.append(str(spec))
        elif int(row["tg_id"]) not in queued:  # @foo / foo / id of one channel list once
            queued.add(int(row["tg_id"]))
            targets.append(spec)
    if unknown:
        raise ConfigError(
            f"not in the database: {', '.join(sorted(set(unknown)))} — nothing listed. "
            "Import one first with `tgdigest fetch -c <spec>` (topics only lists stored channels)"
        )
    return asyncio.run(_list_topics_async(settings, store, targets))


def _cmd_view(store: Store, specs: list[str], markdown: bool = False) -> int:
    """Print stored posts to stdout — pure-DB, never touches the network.

    All specs are validated first (unknown spec → ConfigError before any output),
    like `update` and `channels --remove`. Specs may carry a `/TOPIC_ID` suffix to
    scope the view to one forum topic; targets dedupe on (channel, topic). Media-only
    posts are skipped (stored but never shown, like in digests) and counted in the
    header so nothing hides silently.

    Plain mode shares digest formatting ([#id | author | local timestamp] — author omitted on
    legacy NULL-sender rows, blank line between posts). Markdown mode adds structure for
    glow/less: an H1 channel header and a bare `### <id>` heading per post with an italic
    author·timestamp line — the same shape as digest appendix entries; post text is passed
    through verbatim (channels already contain Markdown — rendering it is the point), never escaped.

    Whole-channel views of forum-shaped data are grouped by topic stamp: a "No topic" section
    first, then one section per topic ordered by earliest post (`--- Topic: <label> ---` in
    plain mode, an H2 heading in markdown). Titles come from the cached topics table (pure-DB);
    uncached topics show `#<tid>`. Non-forum channels and topic-scoped views stay flat.
    """
    from .digest import _format_date, _row_reply_to, _row_sender_id, author_label, channel_sender_row, forum_sections, post_line

    by_id, by_user = _snapshot(store)
    # keyed by (tg_id, topic) so `-c chan/5 -c chan/109` shows two scopes of one group;
    # values are channel rows, insertion order preserved for output order
    targets: dict[tuple[int, int | None], object] = {}
    unknown: list[str] = []
    for raw in specs:
        chan_part, tid = parse_channel_topic(raw)  # ConfigError on garbage specs propagates (exit 2)
        spec = normalize_channel_spec(chan_part)
        row = _resolve_row(spec, by_id, by_user)
        if row is None:
            unknown.append(str(raw).strip())
        else:
            targets.setdefault((int(row["tg_id"]), tid), row)
    if unknown:
        raise ConfigError(
            f"not in the database: {', '.join(sorted(set(unknown)))} — nothing shown. "
            "Import one first with `tgdigest fetch -c <spec>`"
        )

    for (tg_id, tid), row in targets.items():
        label = f"@{row['username']}" if row["username"] else f"tg{tg_id}"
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
            # Same entry shape as digest appendix entries: a bare-`### <id>` heading (an
            # anchor target), an italic author·timestamp line, then verbatim text — both
            # outputs stay consistent. Topic groups get H2 headings above the entries;
            # anchors are untouched (bare-id slugs don't care about higher headings).
            # Reply attribution rides on the author (`author → [#target](#target)`): the target
            # linkifies only when that post is rendered in this same output (its `### <id>`
            # anchor exists); orphans stay bare text, mirroring prompt/plain rendering.
            kept_ids = {int(r["message_id"]) for r in kept}

            def block(r):
                sid = _row_sender_id(r)
                lab = author_label(senders.get(sid), sid) if sid is not None else None
                reply = _row_reply_to(r)
                who = lab
                if lab and reply is not None:
                    target = f"[#{reply}](#{reply})" if reply in kept_ids else f"#{reply}"
                    who = f"{lab} → {target}"
                stamp = f"{who} · {_format_date(r['date'])}" if who else _format_date(r["date"])
                return f"### {r['message_id']}\n\n*{stamp}*\n\n{(r['text'] or '').strip()}"

            print(f"# {head}")
            if sections:
                parts = [f"## Topic: {lab}\n\n" + "\n\n".join(block(r) for r in grp) for lab, grp in sections]
                print("\n\n".join(parts))  # headings delimit posts and topics; no --- separators needed
            else:
                print("\n\n".join(block(r) for r in kept))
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


async def _fetch_phase(settings: Settings, store: Store, specs: list[str] | None, *, mode: str = "window"):
    from .fetch import fetch_all, start_client, update_all

    client = await start_client(settings)
    try:
        if mode == "catchup":
            return await update_all(client, store, settings, specs)
        return await fetch_all(client, store, settings, specs)
    finally:
        await client.disconnect()


def _snapshot(store: Store) -> tuple[dict[int, object], dict[str, object]]:
    rows = store.list_channels()
    return ({r["tg_id"]: r for r in rows}, {(r["username"] or "").lower(): r for r in rows})


def _resolve_row(spec, by_id: dict, by_user: dict):
    """Find a stored channel row for a normalized spec (username str or numeric id)."""
    if isinstance(spec, int):
        return by_id.get(spec)
    s = str(spec).strip().lstrip("@").lower()
    if s in by_user:
        return by_user[s]
    return by_id.get(int(s)) if s.isdigit() else None


def _run_summarize(settings: Settings, store: Store, args: argparse.Namespace) -> int:
    """Resolve the period, refresh channels whose data may be incomplete, then digest each target.

    A channel is refreshed when it was never fetched or hasn't been fetched since the
    end of the period (message ids are monotonic, so one fetch after a period ends
    guarantees that period's posts are all stored). Channels that still need refresh
    but couldn't be refreshed are skipped — summarizing partial data would be misleading.

    Specs may carry a `/TOPIC_ID` suffix to digest a single forum topic (thread-filtered);
    targets dedupe on (channel, topic), so the same group can be digested whole and per-topic
    in one run. Refreshing is always channel-level — one catch-up covers every spec of that
    group. Whole-channel digests of forum-shaped data get a topic-grouped prompt (see
    summarize_channel); there is deliberately no `chan/general` pseudo-spec: NULL-thread posts
    only appear here, as the leading "No topic" section.
    """
    from .digest import summarize_channel
    from .periods import is_stale

    period = resolve_period(args)
    force = bool(getattr(args, "fetch", False))
    # split specs into (channel part, topic id | None); garbage specs raise ConfigError → exit 2
    parsed: list[tuple[int | str, int | None]] = [parse_channel_topic(s) for s in (getattr(args, "channel", None) or [])]
    explicit_specs = [normalize_channel_spec(chan) for chan, _tid in parsed]

    by_id, by_user = _snapshot(store)

    # Which channels need a Telegram round-trip before their data can be trusted?
    to_fetch: list = []          # specs handed to the fetch phase (catch-up mode)
    refresh_targets: set[int] = set()  # tg_ids targeted for refresh (skip candidates if they fail)
    if explicit_specs:
        queued: set[int] = set()  # one catch-up per channel covers all of its topic specs
        for spec in explicit_specs:
            row = _resolve_row(spec, by_id, by_user)
            tg_id = int(row["tg_id"]) if row is not None else None
            # Unknown channels are never auto-imported — the digest loop reports them with a hint.
            if row is None or tg_id in queued:
                continue
            queued.add(tg_id)
            if force or is_stale(row["last_fetched_at"], period.end_local):
                to_fetch.append(spec)  # forced refresh or stale data → uncapped catch-up first
                refresh_targets.add(tg_id)
    else:
        for r in by_id.values():
            if force or is_stale(r["last_fetched_at"], period.end_local):
                to_fetch.append(r["username"] or r["tg_id"])
                refresh_targets.add(int(r["tg_id"]))

    refreshed_ids: set[int] = set()
    if to_fetch:
        print(f"Catching up {len(to_fetch)} channel(s) from Telegram before summarizing ...")
        try:
            results, _fetch_failures = asyncio.run(_fetch_phase(settings, store, to_fetch, mode="catchup"))
            for res in results:
                refreshed_ids.add(int(res.tg_id))
        except Exception as exc:  # noqa: BLE001 — e.g. missing credentials / proxy down; keep going with fresh channels
            print(
                f"ERROR catching up {len(to_fetch)} channel(s): {exc} — check credentials/proxy "
                "or run `tgdigest update`/`tgdigest fetch` first; stale channels will be skipped",
                file=sys.stderr,
            )

    # Re-read the DB after any refresh and resolve final targets: (tg_id, topic) -> channel row.
    by_id2, by_user2 = _snapshot(store)
    targets: list[tuple[int, int | None, object]] = []  # order preserved; deduped by scope
    seen_scopes: set[tuple[int, int | None]] = set()
    digested = 0
    failures = 0

    def add_target(key: tuple[int, int | None], row) -> None:
        if key not in seen_scopes:
            seen_scopes.add(key)
            targets.append((*key, row))

    if explicit_specs:
        for (chan_spec, tid), spec in zip(parsed, explicit_specs):
            row = _resolve_row(spec, by_id2, by_user2)
            if row is None:
                failures += 1  # unknown target counts as a failure → exit 1 like any other skip
                spec_label = f"@{spec}" if isinstance(spec, str) else f"id {spec}"
                print(
                    f"ERROR {spec_label}: not in the database — skipping. "
                    f"Import it first with `tgdigest fetch -c {chan_spec}`",
                    file=sys.stderr,
                )
                continue
            add_target((int(row["tg_id"]), tid), row)
    else:
        for row in by_id2.values():
            add_target((int(row["tg_id"]), None), row)

    for tg_id, tid, row in targets:
        if tg_id in refresh_targets and tg_id not in refreshed_ids:
            failures += 1
            print(
                f"ERROR @{row['username'] or tg_id}: needs a Telegram refresh before summarizing "
                "but the refresh failed — skipping (re-run after fixing credentials/proxy)",
                file=sys.stderr,
            )
            continue
        try:
            topic_title = store.topic_title(tg_id, tid) if tid is not None else None
            path = summarize_channel(
                settings, store, tg_id, row["username"], row["title"], period,
                thread_id=tid, topic_title=topic_title,
            )
            if path:
                digested += 1
        except Exception as exc:  # noqa: BLE001 — keep going with other targets
            failures += 1
            spec_disp = f"@{row['username'] or tg_id}" + (f"/{tid}" if tid is not None else "")
            print(f"ERROR digesting {spec_disp}: {exc}", file=sys.stderr)

    print(f"Done: {digested} digest(s) written, {failures} error(s).")
    return 1 if failures else 0


def _run(args: argparse.Namespace) -> int:
    settings = load_settings(getattr(args, "config", None))

    if args.command == "channels":
        return _cmd_channels(settings, getattr(args, "remove", None))

    if args.command == "login":
        asyncio.run(_login_async(settings))
        return 0

    with Store(settings.paths.db) as store:
        if args.command == "view":
            specs = getattr(args, "channel", None) or []
            if not specs:  # required=True normally guarantees this; belt-and-braces
                raise ConfigError("no channel given — use `tgdigest view -c <spec>`")
            return _cmd_view(store, specs, markdown=getattr(args, "markdown", False))

        if args.command == "topics":
            specs = getattr(args, "channel", None) or []
            return _cmd_topics(settings, store, specs)

        if args.command == "fetch":
            reject_topic_suffixes(getattr(args, "channel", None) or [], "fetch")  # window import is whole-channel
            settings = _with_limit(settings, getattr(args, "limit", None))
            if not getattr(args, "channel", None) and not store.list_channels():
                print("No channels stored yet — add one with:  tgdigest fetch -c @username")
                return 0
            _, failures = asyncio.run(_fetch_phase(settings, store, args.channel, mode="window"))
            print(f"Done: {failures} error(s).")
            return 1 if failures else 0

        if args.command == "update":
            specs = getattr(args, "channel", None) or []
            reject_topic_suffixes(specs, "update")  # catch-up is whole-channel
            if not specs and not store.list_channels():
                print("No channels stored yet — nothing to update. Add one with:  tgdigest fetch -c @username")
                return 0
            if specs:
                _validate_update_targets(store, specs)  # ConfigError → exit 2 before any network work
            _, failures = asyncio.run(_fetch_phase(settings, store, specs, mode="catchup"))
            print(f"Done: {failures} error(s).")
            return 1 if failures else 0

        # summarize (default command path)
        return _run_summarize(settings, store, args)


def _silence_broken_pipe() -> None:
    """Point stdout at /dev/null so no later flush can raise EPIPE again.

    A closed stdout consumer (`| head`, quitting pager) is normal for viewer commands,
    not an error — but leftover buffered output would otherwise fail on the interpreter's
    shutdown flush and print "Exception ignored while flushing sys.stdout" noise.
    """
    devnull = os.open(os.devnull, os.O_WRONLY)
    os.dup2(devnull, sys.stdout.fileno())


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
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
