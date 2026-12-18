"""Telegram fetching via Telethon (MTProto user session).

The Bot API cannot read arbitrary channels, so tgdigest logs in with a regular
account (api_id/api_hash from https://my.telegram.org) and reads channel history
incrementally using stored message ids.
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

    Idempotent: already-normalized ints pass through unchanged (summarize() normalizes
    specs up front and hands them to the fetch phase, which normalizes again).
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
    """Resolve a channel spec to a Channel/Chat entity."""
    from telethon.tl.types import Channel, Chat

    entity = await client.get_entity(spec)
    if not isinstance(entity, (Channel, Chat)):
        raise ConfigError(f"{spec!r} resolved to {type(entity).__name__}, not a channel/chat")
    return entity


async def fetch_channel(client, store: Store, settings: Settings, spec: int | str) -> FetchResult:
    """Fetch new posts for one channel and upsert them into the database."""
    entity = await resolve_channel(client, spec)
    tg_id = int(entity.id)
    username = getattr(entity, "username", None)
    title = getattr(entity, "title", None)
    store.add_channel(tg_id, username, title)

    existing_max = store.max_message_id(tg_id)
    items: list[tuple[int, str, str, str | None]] = []
    async for msg in client.iter_messages(
        entity, min_id=existing_max, limit=settings.digest.fetch_limit
    ):
        if getattr(msg, "id", None) is None:  # defensive: skip non-message items
            continue
        items.append((int(msg.id), _iso_utc(getattr(msg, "date", None)), _message_text(msg), _raw_json(msg)))

    items.sort(key=lambda t: t[0])
    new = store.insert_posts(tg_id, items) if items else 0
    # Record fetch time even when nothing new arrived — summarize() uses this to
    # decide whether a channel's data can be trusted for a past period.
    store.touch_fetched(tg_id, _iso_utc(dt.datetime.now(dt.timezone.utc)))
    return FetchResult(tg_id=tg_id, username=username, title=title, new_posts=new)


async def fetch_all(
    client, store: Store, settings: Settings, specs: list[str] | None
) -> tuple[list[FetchResult], int]:
    """Fetch every targeted channel. Returns (results, failure_count).

    Per-channel errors are printed and skipped so one bad channel cannot abort the run.
    """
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
        print(f"Fetching {label} ...", flush=True)
        try:
            result = await fetch_channel(client, store, settings, target)
        except Exception as exc:  # noqa: BLE001 — report and continue with other channels
            failures += 1
            print(f"ERROR fetching {label}: {exc}", file=sys.stderr, flush=True)
            continue
        results.append(result)
        name = f"@{result.username}" if result.username else f"id {result.tg_id}"
        print(f"  {name}: +{result.new_posts} new post(s)", flush=True)
    return results, failures
