"""Telegram fetching via Telethon (MTProto user session).

The Bot API cannot read arbitrary channels, so tgdigest logs in with a regular
account (api_id/api_hash from https://my.telegram.org). Both download modes work on
SUBSCRIBED channels only — adding one is `telegram sub`'s job. A CHANNEL/TOPIC
spec scopes a refresh to that ONE forum topic via Telethon's reply_to anchor:

- window   (`tgdigest telegram fetch`): the newest posts of a channel, regardless of
  what is already stored. Upserts dedupe, so re-runs are safe. Depth comes from
  [digest].fetch_limit (env override TGDIGEST_FETCH_LIMIT); `0` means an unlimited window.
- catch-up (`tgdigest telegram update`): every post newer than what is already stored —
  the whole-channel bookmark, or a CHANNEL/TOPIC spec's per-topic watermark. Message ids
  are monotonic, so one successful catch-up made at/after a period's end guarantees that
  period is complete — provided the initial import reached back far enough (window depth
  decides that; see README).
"""

from __future__ import annotations

import datetime as dt
import os
import re
import sqlite3
import sys
from collections.abc import Callable
from dataclasses import dataclass

from .aliases import alias_suffix
from .config import ConfigError, Settings
from .db import Store


@dataclass
class FetchResult:
    tg_id: int
    username: str | None
    title: str | None
    new_posts: int
    forum_topics: int = 0        # topics cached for this run (0 when the chat is not a forum)
    thread_stamped: int = 0      # posts mapped to a topic during this run
    senders_cached: int = 0      # sender identities newly added to the users cache this run (RPC-resolved or post_author-seeded)
    thread_id: int | None = None  # the ONE forum topic this refresh was anchored to (None = whole channel)


_URL_PREFIXES = ("http://", "https://")


def parse_channel_topic(spec: str) -> tuple[int | str, int | None]:
    """Split a view/summarize target into (channel_spec, topic_slot).

    Accepts every plain channel form plus `CHANNEL/TOPIC_ID` for forum groups with topics
    ("subchats"), e.g. `2068969949/10942`: the slot is a NUMERIC topic id only (returned as int;
    individually-subscribed topic aliases died with v0.40's topic subscriptions). t.me links keep
    their legacy path-stripping behavior — topics are never taken from URLs, so there is no
    collision with message links. Anything else in the slot is a clean error.
    """
    s = str(spec).strip()
    if not s.lower().startswith(_URL_PREFIXES) and "/" in s:
        chan_part, _, topic_part = s.partition("/")
        tp = topic_part.strip()
        if not chan_part or not tp.isdigit():
            raise ConfigError(
                f"invalid forum-topic spec {spec!r} — expected CHANNEL/TOPIC_ID where the topic "
                f"part is a NUMERIC id; `tgdigest telegram subs` lists a stored group's "
                f"topics with their ids and enabled/disabled state"
            )
        return chan_part, int(tp)
    return s, None


def normalize_channel_spec(spec: int | str) -> int | str:
    """Accept `@username`, `https://t.me/username` or a numeric id; return a usable spec.

    Idempotent: already-normalized ints pass through unchanged (the CLI normalizes
    specs up front and the fetch phase may normalize again). The external `-100<id>`
    supergroup form shown by clients/exports becomes its internal peer-id int, so it
    behaves exactly like a plain numeric channel id everywhere downstream.

    Since v0.39 username addressing is @-gated (rule 15): an @-prefixed token — or a t.me link, which
    names the handle explicitly — normalizes to `@username`, marking the username space; `_resolve_row`
    matches those against stored usernames ONLY. A bare lowercase token stays bare and resolves through
    numeric ids and aliases (never usernames). The marker never harms live probes: Telethon accepts both
    forms in `get_entity` (its own parser strips the prefix), so tasks handed to fetch/update keep working."""
    if isinstance(spec, int):
        return spec
    s = str(spec).strip()
    username_form = False
    for prefix in ("https://t.me/", "http://t.me/"):
        if s.startswith(prefix):
            s = s[len(prefix) :]
            username_form = True
    if s.startswith("@"):
        username_form = True
    # tolerate trailing path segments (e.g. t.me/name/123) and stray "@"
    s = s.strip("/").split("/")[0].lstrip("@")
    if not s:
        raise ConfigError(f"invalid channel spec: {spec!r}")
    if s.startswith("-100") and s[4:].isdigit():  # external supergroup id -> internal peer id
        return int(s[4:])
    if s.isdigit():
        return int(s)
    return ("@" + s) if username_form else s


def _sender_peer_id(sid: int) -> int:
    """Normalize a message sender id to the internal peer form used everywhere else.

    Telethon reports channel/megagroup senders in the external `-100…` form clients show; the
    same mapping `normalize_channel_spec` applies to specs turns it into the internal peer id, so
    host-chat exclusion, users-cache keys and renderer joins all agree with `channels.tg_id`.
    Plain user ids (and anything unexpected) pass through untouched.
    """
    if sid < 0:
        s = str(sid)
        if s.startswith("-100") and s[4:].isdigit():
            return int(s[4:])
    return sid


def _iso_utc(value: dt.datetime | None) -> str:
    if value is None:
        value = dt.datetime.now(dt.timezone.utc)
    if value.tzinfo is None:
        value = value.replace(tzinfo=dt.timezone.utc)
    return value.astimezone(dt.timezone.utc).isoformat()


def _message_text(msg) -> str:
    # Telethon's .text covers both plain messages and media captions.
    return getattr(msg, "text", None) or ""


class ConnectionFailedError(Exception):
    """Telegram cannot be reached — network or proxy problem."""


def _chmod_session(path) -> None:
    """Best-effort owner-only mode on the session file — it holds the account authorization key."""
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


async def create_client(settings: Settings):
    """Create (but do not connect) a Telethon client. Import kept lazy."""
    from telethon import TelegramClient

    tg = settings.telegram
    if not tg.configured:
        raise ConfigError(
            "telegram API credentials missing — put api_id/api_hash under [telegram] in "
            f"{settings.paths.credentials}, or export TGDIGEST_API_ID / TGDIGEST_API_HASH "
            "(create an app at https://my.telegram.org → API development tools)"
        )
    if str(tg.session.parent) not in ("", "."):  # the XDG data dir may not exist yet
        tg.session.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    kwargs = {"proxy": tg.proxy} if tg.proxy else {}
    client = TelegramClient(str(tg.session), tg.api_id, tg.api_hash, **kwargs)
    _chmod_session(tg.session)  # Telethon creates the file 0644; enforce owner-only right away
    return client


async def start_client(settings: Settings):
    """Create the client and authorize it (interactive prompt on first run only).

    Network/proxy failures are wrapped in ConnectionFailedError with a hint.
    """
    client = await create_client(settings)
    try:
        await client.start()
    except (ConnectionError, OSError) as exc:
        hint = ""
        if settings.telegram.proxy:
            scheme, host, port = settings.telegram.proxy[:3]
            hint = f" — is your proxy {scheme}://{host}:{port} running and reachable?"
        try:
            await client.disconnect()
        except Exception:  # noqa: BLE001
            pass
        raise ConnectionFailedError(
            f"Could not reach Telegram{hint} ({type(exc).__name__}: {exc})"
        ) from exc
    _chmod_session(settings.telegram.session)  # first-run auth may have just rewritten the file
    return client


async def resolve_channel(client, spec: int | str):
    """Resolve a channel/chat spec to a Channel/Chat entity.

    Numeric specs are ambiguous in Telegram — user ids, supergroup/channel peer ids and
    basic-group chat ids all look like bare integers — and Telethon only interprets an
    int as PeerUser (no channel fallback). Ints therefore probe in order: the id itself
    (user), then PeerChannel, then PeerChat; the first Channel/Chat hit wins. A User hit
    means the number is somebody's account, which we report cleanly rather than mislink.
    Failures surface as one clean ConfigError naming what was tried — never a raw
    Telethon dump.
    """
    from telethon import types
    from telethon.tl.types import Channel, Chat, User

    async def attempt(candidate) -> object | None:
        try:
            return await client.get_entity(candidate)
        except Exception:  # noqa: BLE001 — probing candidates until one resolves; the final error summarizes them all
            return None

    probes = [spec, types.PeerChannel(spec), types.PeerChat(spec)] if isinstance(spec, int) else [spec]
    is_user = False
    for probe in probes:
        entity = await attempt(probe)
        if isinstance(entity, (Channel, Chat)):
            return entity
        if isinstance(entity, User):
            is_user = True

    shown = f"id {spec}" if isinstance(spec, int) else repr(spec)
    if is_user:
        raise ConfigError(
            f"{shown} resolves to a private user account — tgdigest digests channels and "
            f"group chats, not DMs or bot chats"
        )
    if isinstance(spec, int):
        raise ConfigError(
            f"could not resolve {shown} as a channel/chat peer — check that your account has "
            f"joined the group/channel and that this number is its peer id (user ids and "
            f"message ids won't work)"
        )
    raise ConfigError(f"could not resolve {shown} — no such channel/chat is visible to your account")


async def enumerate_forum_topics(client, entity) -> list | None:
    """Live-list a forum group's topics (paginated), or None when the chat is not a forum.

    Only server RPC errors mean "not a forum"; network problems propagate so the fetch fails
    loudly instead of silently skipping stamping. The anchor for topic-scoped reads is
    ForumTopic.id — iter_messages(reply_to=<topic_id>) returns that topic's root + replies,
    while top_message is rejected by the server (TOPIC_ID_INVALID).
    """
    from telethon import functions
    from telethon.errors import RPCError

    topics: list = []
    seen_ids: set[int] = set()
    offset_topic = 0
    try:
        for _ in range(200):  # generous page cap; a short page ends the loop normally
            res = await client(functions.messages.GetForumTopicsRequest(
                peer=entity, offset_date=None, offset_id=0, offset_topic=offset_topic, limit=100,
            ))
            page = list(res.topics)
            fresh = [t for t in page if int(t.id) not in seen_ids]
            seen_ids.update(int(t.id) for t in page)
            topics.extend(fresh)
            if len(page) < 100 or not fresh:
                break  # short page, or the server repeated a page — stop rather than spin
            # topics come newest-first by top-message date; continue from the oldest seen
            offset_topic = int(page[-1].id)
    except RPCError:
        return None
    return topics


async def cache_forum_topics(client, entity, store: Store) -> list | None:
    """Enumerate a group's topics and refresh their cached metadata (titles etc.).

    Returns the topic objects, or None when the chat is not a forum (server RPC error).
    Network problems propagate — callers decide whether that is fatal. Shared by fetch-time
    thread stamping and the `topics` command so both paths cache identically.
    """
    topics = await enumerate_forum_topics(client, entity)
    if topics is None:
        return None
    now = _iso_utc(dt.datetime.now(dt.timezone.utc))
    store.replace_topics(
        int(entity.id),
        [(int(t.id), t.title, getattr(t, "top_message", None), bool(getattr(t, "closed", False)), now) for t in topics],
    )
    return topics


def _resolve_thread_stamps(store: Store, tg_id: int, items: list[tuple], topic_ids: set[int]) -> list[tuple]:
    """Pure local attribution over one batch: [(mid, reply_to, thread_id | None)] per item.

    Three layers, strongest evidence first (v0.48 — probe-verified against live forum data):

    1) WIRE ANCHOR — Telegram names the topic directly on threaded replies (`reply_to_top_id`),
       and a topic-root message carries the topic id as its own reply target. Both candidates are
       accepted ONLY when they are members of this channel's enumerated/cached topic set: live data
       shows `reply_to_top_id` can carry non-topic thread roots (official chat #831507/#831508), so a
       phantom id must never become a stamp — and the raw `forum_topic` flag proved unstable across
       probes, so it informs nothing here. With an anchor present, attribution no longer depends on
       any ancestor being stored (window limits, deletions and even our own never-store filter's id
       gaps stop mattering).
    2) CHAIN WALK — the legacy resolution: a post's thread follows its reply chain up until an
       ancestor points at a topic id. Links come from this batch first, then stored rows (via
       `post_links`), so incremental catch-ups resolve across runs too; still needed for messages
       whose header carries no valid anchor.
    3) GENERAL BUCKET — unanchored after both layers: forum-shaped chats park linkless/header-less
       posts in the FIRST-created topic (verified live on every probed group — id-1 topics carry
       exactly that traffic, matching what Telegram's own clients display). Stamp it when this
       channel's topic set contains id 1; otherwise the stamp stays NULL — graceful degradation:
       nothing is invented when no general topic can be identified. A NULL thread is the "no topic"
       bucket whole-channel digests include, and never a candidate for disabled-topic filtering."""
    batch_replies = {int(mid): rep for mid, _date, _text, rep, _top in items if rep is not None}
    # Cross-run fallback: chain links this run did not download itself. Queried lazily (and
    # memoized) so arbitrarily deep chains resolve with as few round-trips to SQLite as possible.
    links: dict[int, tuple[int | None, int | None]] = {}

    def stored_link(mid: int) -> tuple[int | None, int | None] | None:
        """(reply_to_msg_id, thread_id) of an ancestor not in this batch; None when not stored.
        Memoized so repeated chain hops cost one SQLite query per distinct ancestor."""
        if mid not in links:
            links[mid] = store.post_links(tg_id, [mid]).get(mid)
        return links[mid]

    memo: dict[int | None, int | None] = {}

    def thread_of(reply_to: int | None) -> int | None:
        """Walk a reply chain up until an ancestor points at a topic id (or the trail dies)."""
        if reply_to in memo:
            return memo[reply_to]
        result: int | None = None
        cur = reply_to
        seen: set[int] = set()
        while cur is not None and len(seen) < 100:  # depth guard against corrupt/cyclic data
            if cur in topic_ids:
                result = cur
                break
            if cur in seen:
                break
            seen.add(cur)
            if cur in batch_replies:
                cur = batch_replies[cur]
                continue
            link = stored_link(cur)
            if link is None:
                break  # ancestor not stored (or deleted) — leave this post without a topic stamp
            stored_reply, stored_thread = link
            if stored_thread is not None:
                result = stored_thread  # ancestor already attributed in an earlier run
                break
            cur = stored_reply
        memo[reply_to] = result
        return result

    # General-bucket heuristic (layer 3): id 1 is the first-created topic on every probed live forum.
    general = 1 if 1 in topic_ids else None

    out: list[tuple[int, int | None, int | None]] = []
    for mid, _d, _t, rep, top in items:
        thread = None
        for cand in (top, rep):   # layer 1 — wire anchors, accepted only as KNOWN topic ids
            if cand is not None and cand in topic_ids:
                thread = cand
                break
        if thread is None:
            thread = thread_of(rep)   # layer 2 — legacy chain walk (batch links + stored rows)
        out.append((int(mid), rep, thread if thread is not None else general))
    return out


async def _stamp_threads(client, entity, store: Store, tg_id: int, items: list[tuple], *,
                         topics: list | None = None) -> tuple[int, int]:
    """Attribute forum-topic membership to the posts just downloaded. No-op for non-forums.

    Uses `_resolve_thread_stamps` — the same resolution the disabled-topic filter runs BEFORE insert;
    see that helper for the three-layer attribution contract (wire anchors → chain walk → general
    bucket). `topics` reuses an enumeration the caller already made (the filter resolves one per batch
    whenever anything is disabled), so a run never pays for two listings; None — the hot path with
    nothing disabled — enumerates here as before. Returns (topics_cached, posts_stamped).
    """
    if not getattr(entity, "forum", False):
        # Reply links are generic Telegram metadata: record them on every channel (view/summarizer
        # render `author → #target` for replies). Thread attribution stays forum-only — passing
        # thread=None is COALESCE-additive, so non-forum posts never gain a topic membership and
        # the returned stamp count keeps its "posts mapped to a topic" meaning (always 0 here).
        store.record_thread_info(tg_id, [(int(mid), rep, None) for mid, _d, _t, rep, _top in items])
        return 0, 0

    if topics is None:
        topics = await cache_forum_topics(client, entity, store)
        if topics is None:
            print(
                f"warning: id {tg_id} looks like a forum but its topics could not be listed — "
                f"posts stored without thread stamps",
                file=sys.stderr,
            )
            return 0, 0

    stamps = _resolve_thread_stamps(store, tg_id, items, {int(t.id) for t in topics})
    stamped = store.record_thread_info(tg_id, stamps)
    return len(topics), stamped


async def _resolve_senders(client, store: Store, sender_ids, evidence=None) -> int:
    """Resolve poster peer ids to cached display identities; returns count newly added.

    Only ids missing from the users cache are queried (GetUsers takes <=200 peers per call), so
    repeat fetches of a group cost zero extra RPCs. Cached rows are never refreshed — accepted
    staleness keeps attribution cheap forever. The caller passes USER-peer ids only: channel/chat-form
    sender ids arrive in negative external form and are filtered out before this runs — querying them
    would fail structurally on every fetch and warn forever. Two best-effort layers keep one bad id
    from poisoning a batch:

    A) element isolation — Telethon resolves every id locally BEFORE the RPC goes out, so a single
       structurally dead id aborts its whole chunk; a failing chunk is retried per element instead,
       healthy siblings still cache and only true failures stay unresolved. Structural cast errors
       (TypeError/ValueError from a malformed id) are terminal silent skips — they can never succeed
       on retry, so they warn nowhere.
    B) post_author seeding — ids GetUsers cannot reach but whose fresh download carries Telegram's own
       display-name snapshot (`post_author`) are seeded from that evidence rather than left rendering
       unknown(<id>); RPC identities always win and seeds never touch cached rows. Snapshot staleness
       is accepted, same philosophy as cached renames/deletions.

    Warnings name only ids left with neither a resolution nor metadata; everything else retries on
    later fetches per rule 14's cache-once contract."""
    known = store.cached_sender_ids(sender_ids)
    missing = sorted(sid for sid in set(sender_ids) if sid not in known)
    if not missing and not evidence:
        return 0

    from telethon.tl.functions.users import GetUsersRequest  # lazy heavy dep, per convention

    now = _iso_utc(dt.datetime.now(dt.timezone.utc))
    rows: list[tuple[int, str | None, str | None, str | None, str | None, str]] = []
    resolved: set[int] = set()
    failed: list[int] = []

    def absorb(found) -> None:  # User / Channel / Chat — getattr defaults cover every entity shape
        for u in found or ():
            uid = int(u.id)
            rows.append((uid,
                         getattr(u, "username", None) or None,
                         getattr(u, "first_name", None) or None,
                         getattr(u, "last_name", None) or None,
                         getattr(u, "title", None) or None,
                         now))
            resolved.add(uid)

    for i in range(0, len(missing), 200):
        chunk = missing[i : i + 200]
        try:
            absorb(await client(GetUsersRequest(id=chunk)))
        except Exception as exc:  # noqa: BLE001 — best-effort attribution must not sink the download
            failed.extend(chunk)   # A: retried per element below; one bad id cannot poison the chunk

    stuck: list[tuple[int, str]] = []
    for sid in failed:   # each tiny RPC isolates its own culprit; healthy siblings still land above
        try:
            absorb(await client(GetUsersRequest(id=[sid])))
        except Exception as exc:  # noqa: BLE001
            if isinstance(exc, (TypeError, ValueError)):
                continue   # structural cast failure — terminal silent skip, never a warn-retry loop
            stuck.append((sid, str(exc)))

    if evidence:   # B: metadata seeds for anything still uncached — RPC identities (resolved) win above
        for sid in sorted(evidence):
            name = evidence[sid]
            if name and sid not in known and sid not in resolved:
                rows.append((sid, None, name, None, None, now))

    lost = [(sid, exc) for sid, exc in stuck if not (evidence or {}).get(sid)]
    if lost:   # seeded ids render a real name — only true unknowns deserve the warning
        shown = ", ".join(str(sid) for sid, _ in lost[:5]) + (" …" if len(lost) > 5 else "")
        print(f"warning: could not resolve {len(lost)} sender id(s): {shown} ({lost[0][1]}) — "
              f"those posts show no author name until a later fetch retries", file=sys.stderr)

    return store.cache_senders(rows) if rows else 0


async def _download_newer(client, entity, store: Store, tg_id: int, *, min_id: int | None, limit: int | None,
                          reply_to: int | None = None) -> tuple[int, int, int, int]:
    """Pull messages via iter_messages, upsert them, stamp fetch time; forum posts get their
    topic stamped and every post its sender recorded. Returns (new_posts, topics_cached,
    posts_stamped, senders_cached).

    `reply_to` scopes the download to ONE forum topic (Telethon's own reply-to anchor — the same
    id posts carry as thread_id); it is only passed when set, so whole-channel calls keep their
    exact iter_messages kwargs shape.

    v0.40 never-store filter: when the channel has DISABLED topics, thread attribution resolves per
    batch BEFORE insert and items stamped into a disabled topic are skipped entirely — they never
    reach SQLite, so view/digest cannot see them by construction. Unresolvable chains (and failed
    listings) default to stored/enabled — no silent data loss; with nothing disabled this whole
    branch is skipped and the hot path stays exactly as before."""
    raw_items: list[tuple[int, str, str, int | None, int | None]] = []  # (mid, date_iso, text, reply_to, top_id)
    # Poster peer ids kept parallel to items rather than a 5th tuple slot; messages without a sender
    # simply have no entry here. Normalized internal form for stamping — the RAW sign is recorded
    # alongside because it classifies: negative (external -100…/chat) senders are channel/chat peers
    # and must never be queried as user ids.
    sender_of: dict[int, int] = {}
    nonuser_senders: set[int] = set()                        # normalized ids that arrived in external form
    # post_author display-name snapshots keyed by normalized sender id — fresh captures of THIS
    # download only (the stored-row raw_json backfill died with the column in v0.40).
    evidence: dict[int, str] = {}
    # Telethon compares message ids against min_id locally and does NOT accept None;
    # 0 is its "no lower bound" sentinel (message ids start at 1). limit=None means
    # unlimited (RequestIter normalizes it to infinity), which we rely on for the
    # full-history import path.
    kwargs: dict = {"min_id": min_id or 0, "limit": limit}
    if reply_to is not None:
        kwargs["reply_to"] = reply_to
    async for msg in client.iter_messages(entity, **kwargs):
        if getattr(msg, "id", None) is None:  # defensive: skip non-message items
            continue
        mid = int(msg.id)
        hdr = getattr(msg, "reply_to", None)   # raw MessageReplyHeader — carries the wire topic anchors
        rep = ((getattr(hdr, "reply_to_msg_id", None) if hdr is not None else None)
               or getattr(msg, "reply_to_msg_id", None)) or None  # reply-chain link (or general chat: NULL)
        top = (getattr(hdr, "reply_to_top_id", None) if hdr is not None else None) or None  # wire topic anchor
        raw_items.append((
            mid,
            _iso_utc(getattr(msg, "date", None)),
            _message_text(msg),
            rep,
            top,
        ))
        sid = getattr(msg, "sender_id", None) or None  # 0/absent → no attribution possible
        if sid is not None:
            pid = _sender_peer_id(int(sid))
            sender_of[mid] = pid
            if int(sid) < 0:
                nonuser_senders.add(pid)   # channel/chat-form peer — stamped, never queried as a user
            pa = getattr(msg, "post_author", None)   # Telethon's own display name for signed posts
            if pa and pid != tg_id:   # the host chat renders from channels anyway — never seed it into users
                evidence[pid] = str(pa)

    raw_items.sort(key=lambda t: t[0])

    # Never-store filter (see docstring). One enumeration serves both this pass and _stamp_threads.
    disabled = store.disabled_topic_ids(tg_id) if raw_items else set()
    topics_enum: list | None = None
    kept_mids = {it[0] for it in raw_items}
    if disabled and getattr(entity, "forum", False):
        topics_enum = await cache_forum_topics(client, entity, store)   # None ⇒ listing failed — keep everything
        if topics_enum is not None:
            stamps = _resolve_thread_stamps(store, tg_id, raw_items, {int(t.id) for t in topics_enum})
            kept_mids = {it[0] for it, (_m, _r, th) in zip(raw_items, stamps) if th is None or th not in disabled}

    items = [it for it in raw_items if it[0] in kept_mids]
    new = store.insert_posts(tg_id, [(mid, date_iso, text) for mid, date_iso, text, _rep, _top in items]) if items else 0
    topics_cached, stamped = (await _stamp_threads(client, entity, store, tg_id, items, topics=topics_enum)) \
        if items else (len(topics_enum or []), 0)

    senders_cached = 0
    live_senders = {mid: pid for mid, pid in sender_of.items() if mid in kept_mids}
    if live_senders:
        # Stamp every stored message — including rows written by earlier runs (heals NULL senders on
        # window re-fetch) — then resolve names only for ids never seen before.
        store.record_senders(tg_id, list(live_senders.items()))
        # GetUsers reaches USER peers only: channel/chat-form sender ids are stamped above but never
        # queried (asking fails structurally forever and warns forever), and the host chat's own id
        # is excluded too — broadcast posts are authored by the channel itself, whose identity lives
        # in the channels table. post_author seeds still cover everyone else evidence knows about.
        candidates = ((set(live_senders.values()) - nonuser_senders) | (set(evidence) - nonuser_senders)) - {tg_id}
        if candidates or evidence:
            senders_cached = await _resolve_senders(client, store, candidates, evidence)
    # Record fetch time even when nothing new arrived — summarize() uses this to
    # decide whether a channel's data can be trusted for a past period.
    store.touch_fetched(tg_id, _iso_utc(dt.datetime.now(dt.timezone.utc)))
    return new, topics_cached, stamped, senders_cached


async def fetch_channel(client, store: Store, settings: Settings, spec: int | str, *, thread_id: int | None = None) -> FetchResult:
    """Window import: the newest `fetch_limit` posts of one channel (0 = unlimited),
    regardless of what is already stored. A `thread_id` anchors the window to ONE forum topic."""
    entity = await resolve_channel(client, spec)
    tg_id = int(entity.id)
    username = getattr(entity, "username", None)
    title = getattr(entity, "title", None)
    store.add_channel(tg_id, username, title)

    limit = settings.digest.fetch_limit  # 0 means unlimited window
    new, topics_cached, stamped, senders_cached = await _download_newer(
        client, entity, store, tg_id, min_id=None, limit=limit if limit > 0 else None, reply_to=thread_id)
    return FetchResult(tg_id=tg_id, username=username, title=title, new_posts=new, forum_topics=topics_cached, thread_stamped=stamped, senders_cached=senders_cached, thread_id=thread_id)


async def update_channel(client, store: Store, settings: Settings, spec: int | str, *, thread_id: int | None = None) -> FetchResult:
    """Catch-up: every post newer than what is already stored, uncapped — except the empty bookmark.

    Whole-channel runs resume at the channel's bookmark; a `thread_id`-scoped run resumes at that
    topic's OWN watermark (MAX message id under its thread stamp — derived from posts, never a
    cursor column). A STORED channel with zero posts (the manifest-import case) gets an explicit
    rule-8 exception instead of an error OR an uncapped pull: a WINDOW bootstrap — the newest
    `fetch_limit` posts (0 = unlimited), narrated on stdout — so an imported channel starts at the
    same depth a freshly subscribed one does and the config knob finally means "max new posts per
    run" everywhere. Every later pass is ordinary uncapped catch-up from the new bookmark. The
    topic-anchored guard stays: a topic with nothing stored yet is a clean ConfigError naming the
    window fetch to run first. Unknown specs remain a CLI-side rc-2 before any network work (plus
    this engine's channel_exists backstop), so update can never implicitly import something you
    didn't subscribe to.
    """
    entity = await resolve_channel(client, spec)
    tg_id = int(entity.id)
    username = getattr(entity, "username", None)
    title = getattr(entity, "title", None)

    if thread_id is not None:
        watermark = store.topic_watermark(tg_id, thread_id)
        if watermark <= 0:
            label = store.channel_alias(tg_id) or (f"@{username}" if username else f"id {tg_id}")
            raise ConfigError(
                f"topic #{thread_id} of channel {label} has no stored posts — import its window "
                f"first with `tgdigest telegram fetch -c <spec>` (update only catches up stored data)"
            )
        new, topics_cached, stamped, senders_cached = await _download_newer(
            client, entity, store, tg_id, min_id=watermark, limit=None, reply_to=thread_id)
        return FetchResult(tg_id=tg_id, username=username, title=title, new_posts=new, forum_topics=topics_cached, thread_stamped=stamped, senders_cached=senders_cached, thread_id=thread_id)

    if not store.channel_exists(tg_id):
        # engine-level backstop for direct calls — the CLI rejects unknown specs rc-2 before any network work
        label = f"@{username}" if username else f"id {tg_id}"
        raise ConfigError(
            f"channel {label} is not stored — import a window first with "
            f"`tgdigest telegram fetch -c <spec>` (update only catches up channels you already have)"
        )

    existing_max = store.max_message_id(tg_id)
    label = store.channel_alias(tg_id) or (f"@{username}" if username else f"id {tg_id}")

    if existing_max <= 0:
        # Empty-bookmark bootstrap (v0.44.0): newest fetch_limit posts in window shape, NOT uncapped —
        # rule 8's named exception for stored-but-postless channels; later passes are ordinary catch-up.
        limit = settings.digest.fetch_limit if settings.digest.fetch_limit > 0 else None
        scope = (f"newest {settings.digest.fetch_limit} post(s) per [digest].fetch_limit; TGDIGEST_FETCH_LIMIT=0 for full history"
                 if limit is not None else "[digest].fetch_limit = 0 — unlimited window, full history")
        print(f"{label}: no stored posts — window bootstrap ({scope})", flush=True)
        new, topics_cached, stamped, senders_cached = await _download_newer(
            client, entity, store, tg_id, min_id=None, limit=limit)
    else:
        new, topics_cached, stamped, senders_cached = await _download_newer(client, entity, store, tg_id, min_id=existing_max, limit=None)

    return FetchResult(tg_id=tg_id, username=username, title=title, new_posts=new, forum_topics=topics_cached, thread_stamped=stamped, senders_cached=senders_cached, thread_id=thread_id)


@dataclass
class SubscribeResult:
    tg_id: int
    username: str | None
    title: str | None
    alias: str                  # the stored spec token — user-chosen; blank prompt input adopts its own @username (rule 15, v0.41)
    new_posts: int = 0
    forum_topics: int = 0       # topics cached during this run's import (0 for non-forums)
    thread_stamped: int = 0     # posts mapped to a topic during this run
    disabled_topics: int = 0    # topics the user disabled at registration — their posts were never imported


def _import_limit(settings: Settings) -> int | None:
    """The window depth a subscribe first-import uses: [digest].fetch_limit (env override
    TGDIGEST_FETCH_LIMIT — applied in load_settings, so the value arrives ready here), 0 = unlimited."""
    limit = settings.digest.fetch_limit
    return limit if limit > 0 else None


async def subscribe_channel(client, store: Store, settings: Settings, spec: int | str, *,
                            alias: str | None = None,
                            alias_prompt: Callable[[str | None], str] | None = None,
                            disable_prompt: Callable[[list], set[int]] | None = None) -> SubscribeResult:
    """Register a whole-channel subscription and run its first window import.

    An explicit `alias` has already been validated by the caller for shape + namespace pool before any
    network work; what happens HERE — right after live resolution, where the channel's username is
    first known — is only the no-alias case: `alias_prompt`, called with the resolved username, supplies
    the token at exactly that moment (the CLI's interactive stdin prompt adopts a blank input as the
    channel's own @username since v0.41). With neither decider this raises cleanly: nothing is ever
    generated on its own. A token equal to the channel's OWN @username stores fine — pool checks
    exclude the entity's own reservations; only another holder collides.

    v0.40 topic scoping happens HERE, at registration time and BEFORE any write: on a forum channel
    its topics are listed live (raw enumeration — nothing cached yet) and `disable_prompt` decides
    which ones stay out of scope; the chosen ids are stored as disabled_topics rows next to the
    enrollment, so the download filter below never stores their posts at all. A garbage answer raises
    ConfigError before the first write (retryable with zero residue); a listing failure simply skips
    the prompt — every topic starts enabled and import-time stamping warns honestly if topics still
    cannot be listed. Non-forum channels skip both.

    Storage happens only after the decisions, and ANY import failure rolls the row back to its exact
    pre-call state (a created row is removed — cascading any disabled-topic rows with it; an existing
    legacy row gets its previous whole-channel enrollment, alias and disable list restored), keeping
    `sub` fully retryable — same contract as board series subscribe. ConfigErrors (resolution failures,
    missing decision inputs) raise before the first write: nothing stored by construction."""
    entity = await resolve_channel(client, spec)
    tg_id = int(entity.id)
    username = getattr(entity, "username", None)
    title = getattr(entity, "title", None)
    prior_whole = store.channel_whole(tg_id)     # None: the row does not exist yet
    prior_alias = store.channel_alias(tg_id)
    if alias is None:
        # Nothing supplied and nothing derivable otherwise (only the prompt may adopt a channel's own
        # @username since v0.41, and that decision lives with the caller): this is the interactive
        # decision point, handed the resolved username. Without a decider there is no token to store
        # under — rule 15 never generates one on its own.
        if alias_prompt is None:
            raise ConfigError(
                f"channel @{username or tg_id} has no spec token — pass `-a <token>` "
                "(user-chosen, [a-z0-9_], 2–40 chars; a token equal to the channel's own @username "
                "is legal since v0.41)"
            )
        alias = str(alias_prompt(username))
    disabled_ids: list[int] = []
    if disable_prompt is not None and getattr(entity, "forum", False):
        topics = await enumerate_forum_topics(client, entity)   # raw listing — no cache writes before enrollment
        if topics:
            picked = {int(t) for t in (disable_prompt(topics) or ())}
            known = {int(t.id) for t in topics}
            disabled_ids = sorted(picked & known)   # unknown ids simply cannot name a real topic
    prior_disabled = store.disabled_topic_ids(tg_id) if disable_prompt is not None else set()
    assigned_new_alias = False
    try:
        store.add_channel(tg_id, username, title, whole=True)  # metadata upsert (never touches alias/whole of existing rows)
        store.set_channel_whole(tg_id, True)                    # legacy rows re-enroll into whole-channel scope here
        want = alias                                            # the user's token (blank-prompt adoption happened in the caller)
        if prior_alias != want:
            try:
                store.set_channel_alias(tg_id, want)
            except sqlite3.IntegrityError as exc:  # only reachable in legacy squat states — another row holds the string
                raise ConfigError(
                    f"alias {want!r} cannot be stored for @{username or tg_id} ({exc}) — the token is "
                    "held by another entity; pick a different one"
                ) from exc
            assigned_new_alias = True
        store.set_disabled_topics(tg_id, disabled_ids)          # absence of a row means ENABLED (atomic replace)
        limit = _import_limit(settings)
        new, topics_cached, stamped, _senders = await _download_newer(
            client, entity, store, tg_id, min_id=None, limit=limit,
        )
    except Exception:
        # Roll back to the exact pre-call state so a retry starts from scratch (rule-8 window semantics).
        if prior_whole is None:
            store.remove_channel(tg_id)  # row created by this call — cascade-safe (posts/topics/disabled_topics with it)
        else:
            store.set_channel_whole(tg_id, bool(prior_whole))
            if assigned_new_alias:
                store.set_channel_alias(tg_id, prior_alias)
            store.set_disabled_topics(tg_id, sorted(prior_disabled))
        raise
    return SubscribeResult(tg_id=tg_id, username=username, title=title, alias=want, new_posts=new,
                           forum_topics=topics_cached, thread_stamped=stamped, disabled_topics=len(disabled_ids))


async def _run_targets(client, store: Store, settings: Settings, tasks, worker, verb: str):
    """Run one per-target download function over the targets. Per-target errors are printed and
    skipped so one bad target cannot abort the run.

    Targets are plain specs or `(spec, tid)` tuples — a tuple's topic id anchors that ONE refresh to
    a single forum topic (its progress label carries the `/tid` suffix). Plain-spec callers keep the
    exact legacy shape; `None` means every stored channel (whole-channel scope only)."""
    if tasks:
        targets = tasks
    else:
        rows = store.list_channels()
        targets = [(r["username"] or r["tg_id"]) for r in rows]

    results: list[FetchResult] = []
    failures = 0
    seen: set[tuple] = set()
    # stored tokens for opener labels (result lines re-read the DB after the worker, so a brand-new
    # channel's just-assigned alias shows there while its opener stays honestly bare). Since v0.39 the
    # user-chosen token IS the handle: username'd openers lead with it when one exists, numeric ones
    # keep their `id <n> (<alias>)` decoration.
    stored_rows = store.list_channels()
    aliases_by_id = {int(r["tg_id"]): r["alias"] for r in stored_rows if r["alias"]}
    aliases_by_user = {str(r["username"]).lower(): str(r["alias"])
                       for r in stored_rows if r["alias"] and r["username"]}
    for task in targets:
        spec, tid = task if isinstance(task, tuple) else (task, None)
        spec = normalize_channel_spec(spec)  # garbage specs still surface cleanly (exit 2 style)
        key = (spec, tid)
        if key in seen:
            continue
        seen.add(key)
        if isinstance(spec, int) or (isinstance(spec, str) and spec.isdigit()):
            # numeric tasks keep their `id <n> (<alias>)` opener decoration — digit-string specs included
            base = f"id {int(spec)}{alias_suffix(aliases_by_id.get(int(spec)))}"
        else:
            bare_user = spec.lstrip("@").lower()   # live specs are bare usernames; tolerate @-marked direct calls
            base = aliases_by_user.get(bare_user) or f"@{bare_user}"
        label = f"{base}/{tid}" if tid is not None else base
        print(f"{verb} {label} ...", flush=True)
        try:
            result = await worker(client, store, settings, spec, thread_id=tid)
        except Exception as exc:  # noqa: BLE001 — report and continue with other targets
            failures += 1
            print(f"ERROR {label}: {exc}", file=sys.stderr, flush=True)
            continue
        results.append(result)
        # Handles lead every result line since v0.39: the stored token IS the handle — re-read after
        # the worker so a freshly assigned name shows up here too. @username survives only as the
        # legacy fallback for rows that predate mandatory user-chosen tokens; never-stored targets
        # stay honestly numeric. Topic-scoped runs suffix `/tid`.
        stored_alias = store.channel_alias(result.tg_id)
        if stored_alias:
            name = str(stored_alias)
        elif result.username:
            name = f"@{result.username}"
        else:
            name = f"id {result.tg_id}"
        if tid is not None:
            name += f"/{tid}"
        line = f"  {name}: +{result.new_posts} new post(s)"
        if result.forum_topics or result.thread_stamped:
            line += f" · forum: {result.forum_topics} topic(s), {result.thread_stamped} post(s) stamped"
        if result.senders_cached:
            line += f" · senders: {result.senders_cached} resolved"
        print(line, flush=True)
    return results, failures


async def fetch_all(client, store: Store, settings: Settings, tasks) -> tuple[list[FetchResult], int]:
    """Window-import every targeted channel (newest `fetch_limit` posts each). Targets are plain
    specs or `(spec, topic_id)` tuples for anchored single-topic windows."""
    return await _run_targets(client, store, settings, tasks, fetch_channel, "Fetching")


async def update_all(client, store: Store, settings: Settings, tasks) -> tuple[list[FetchResult], int]:
    """Catch every stored channel up to now (uncapped). Unknown channels error per-target. A tuple's
    topic id resumes at that topic's own watermark instead of the whole-channel bookmark."""
    return await _run_targets(client, store, settings, tasks, update_channel, "Updating")
