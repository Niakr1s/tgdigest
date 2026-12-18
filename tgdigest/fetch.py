"""Telegram fetching via Telethon (MTProto user session).

The Bot API cannot read arbitrary channels, so tgdigest logs in with a regular
account (api_id/api_hash from https://my.telegram.org). Two download modes:

- window   (`tgdigest fetch`): the newest `fetch_limit` posts of each target channel —
  whether it is stored already or not. Upserts dedupe, so re-runs are safe.
  `--limit 0` means an unlimited window (full history import).
- catch-up (`tgdigest update`): every post newer than the channel's stored bookmark,
  uncapped. Message ids are monotonic, so one successful catch-up made at/after a
  period's end guarantees that period is complete — provided the channel's initial
  import reached back far enough (window depth decides that; see README).
"""

from __future__ import annotations

import datetime as dt
import json
import sys
from dataclasses import dataclass

from .config import ConfigError, Settings
from .db import Store


@dataclass
class FetchResult:
    tg_id: int
    username: str | None
    title: str | None
    new_posts: int


def normalize_channel_spec(spec: int | str) -> int | str:
    """Accept `@username`, `https://t.me/username` or a numeric id; return a usable spec.

    Idempotent: already-normalized ints pass through unchanged (the CLI normalizes
    specs up front and the fetch phase may normalize again). The external `-100<id>`
    supergroup form shown by clients/exports becomes its internal peer-id int, so it
    behaves exactly like a plain numeric channel id everywhere downstream.
    """
    if isinstance(spec, int):
        return spec
    s = str(spec).strip()
    for prefix in ("https://t.me/", "http://t.me/"):
        if s.startswith(prefix):
            s = s[len(prefix) :]
    # tolerate trailing path segments (e.g. t.me/name/123) and stray "@"
    s = s.strip("/").split("/")[0].lstrip("@")
    if not s:
        raise ConfigError(f"invalid channel spec: {spec!r}")
    if s.startswith("-100") and s[4:].isdigit():  # external supergroup id -> internal peer id
        return int(s[4:])
    if s.isdigit():
        return int(s)
    return s


def _iso_utc(value: dt.datetime | None) -> str:
    if value is None:
        value = dt.datetime.now(dt.timezone.utc)
    if value.tzinfo is None:
        value = value.replace(tzinfo=dt.timezone.utc)
    return value.astimezone(dt.timezone.utc).isoformat()


def _message_text(msg) -> str:
    # Telethon's .text covers both plain messages and media captions.
    return getattr(msg, "text", None) or ""


def _raw_json(msg) -> str | None:
    try:
        return json.dumps(msg.to_dict(), default=str, ensure_ascii=False)
    except Exception:  # noqa: BLE001 — raw payload is best-effort
        return None


class ConnectionFailedError(Exception):
    """Telegram cannot be reached — network or proxy problem."""


async def create_client(settings: Settings):
    """Create (but do not connect) a Telethon client. Import kept lazy."""
    from telethon import TelegramClient

    tg = settings.telegram
    if not tg.configured:
        raise ConfigError(
            "telegram api_id/api_hash missing — set [telegram].api_id and "
            "[telegram].api_hash in the config, or TGDIGEST_API_ID / TGDIGEST_API_HASH"
        )
    kwargs = {"proxy": tg.proxy} if tg.proxy else {}
    return TelegramClient(str(tg.session), tg.api_id, tg.api_hash, **kwargs)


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


async def _download_newer(client, entity, store: Store, tg_id: int, *, min_id: int | None, limit: int | None) -> int:
    """Pull messages via iter_messages, upsert them, stamp fetch time. Returns new-post count."""
    items: list[tuple[int, str, str, str | None]] = []
    # Telethon compares message ids against min_id locally and does NOT accept None;
    # 0 is its "no lower bound" sentinel (message ids start at 1). limit=None means
    # unlimited (RequestIter normalizes it to infinity), which we rely on for the
    # full-history import path.
    async for msg in client.iter_messages(entity, min_id=min_id or 0, limit=limit):
        if getattr(msg, "id", None) is None:  # defensive: skip non-message items
            continue
        items.append((int(msg.id), _iso_utc(getattr(msg, "date", None)), _message_text(msg), _raw_json(msg)))

    items.sort(key=lambda t: t[0])
    new = store.insert_posts(tg_id, items) if items else 0
    # Record fetch time even when nothing new arrived — summarize() uses this to
    # decide whether a channel's data can be trusted for a past period.
    store.touch_fetched(tg_id, _iso_utc(dt.datetime.now(dt.timezone.utc)))
    return new


async def fetch_channel(client, store: Store, settings: Settings, spec: int | str) -> FetchResult:
    """Window import: the newest `fetch_limit` posts of one channel (0 = unlimited),
    regardless of what is already stored."""
    entity = await resolve_channel(client, spec)
    tg_id = int(entity.id)
    username = getattr(entity, "username", None)
    title = getattr(entity, "title", None)
    store.add_channel(tg_id, username, title)

    limit = settings.digest.fetch_limit  # 0 means unlimited window
    new = await _download_newer(client, entity, store, tg_id, min_id=None, limit=limit if limit > 0 else None)
    return FetchResult(tg_id=tg_id, username=username, title=title, new_posts=new)


async def update_channel(client, store: Store, settings: Settings, spec: int | str) -> FetchResult:
    """Catch-up: every post newer than the channel's stored bookmark, uncapped.

    The channel must already be in the database; an unknown (or empty) channel is a
    clean ConfigError pointing at `fetch`, never an implicit full-history pull.
    """
    entity = await resolve_channel(client, spec)
    tg_id = int(entity.id)
    username = getattr(entity, "username", None)
    title = getattr(entity, "title", None)

    existing_max = store.max_message_id(tg_id)
    if existing_max <= 0:
        label = f"@{username}" if username else f"id {tg_id}"
        raise ConfigError(
            f"channel {label} has no stored posts — import a window first with "
            f"`tgdigest fetch -c <spec>` (update only catches up channels you already have)"
        )

    new = await _download_newer(client, entity, store, tg_id, min_id=existing_max, limit=None)
    return FetchResult(tg_id=tg_id, username=username, title=title, new_posts=new)


async def _run_targets(client, store: Store, settings: Settings, specs: list[str] | None, worker, verb: str):
    """Run one per-channel download function over the targets. Per-channel errors are
    printed and skipped so one bad channel cannot abort the run."""
    if specs:
        targets: list[int | str] = [normalize_channel_spec(s) for s in specs]
    else:
        rows = store.list_channels()
        targets = [(r["username"] or r["tg_id"]) for r in rows]

    results: list[FetchResult] = []
    failures = 0
    seen: set[int | str] = set()
    for target in targets:
        if target in seen:
            continue
        seen.add(target)
        label = f"@{target}" if isinstance(target, str) else f"id {target}"
        print(f"{verb} {label} ...", flush=True)
        try:
            result = await worker(client, store, settings, target)
        except Exception as exc:  # noqa: BLE001 — report and continue with other channels
            failures += 1
            print(f"ERROR {label}: {exc}", file=sys.stderr, flush=True)
            continue
        results.append(result)
        name = f"@{result.username}" if result.username else f"id {result.tg_id}"
        print(f"  {name}: +{result.new_posts} new post(s)", flush=True)
    return results, failures


async def fetch_all(client, store: Store, settings: Settings, specs: list[str] | None) -> tuple[list[FetchResult], int]:
    """Window-import every targeted channel (newest `fetch_limit` posts each)."""
    return await _run_targets(client, store, settings, specs, fetch_channel, "Fetching")


async def update_all(client, store: Store, settings: Settings, specs: list[str] | None) -> tuple[list[FetchResult], int]:
    """Catch every stored channel up to now (uncapped). Unknown channels error per-target."""
    return await _run_targets(client, store, settings, specs, update_channel, "Updating")
