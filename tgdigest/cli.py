"""Command line interface: tgdigest login | fetch | digest | channels."""

from __future__ import annotations

import argparse
import asyncio
import sys
from dataclasses import replace

from . import __version__
from .config import ConfigError, Settings, load_settings
from .db import Store
from .fetch import ConnectionFailedError


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tgdigest",
        description="Download new posts from Telegram channels and summarize them with a local LLM.",
    )
    parser.add_argument("--version", action="version", version=f"tgdigest {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    cfg = argparse.ArgumentParser(add_help=False)
    cfg.add_argument("--config", metavar="PATH", help="config file path (default: ./config.toml)")

    common = argparse.ArgumentParser(add_help=False, parents=[cfg])
    common.add_argument(
        "-c", "--channel", action="append", metavar="SPEC",
        help="target channel (@username, t.me link or numeric id), repeatable; "
             "default: all channels stored in the database",
    )

    sub.add_parser("login", parents=[cfg], help="create or refresh the Telegram session")

    fetch = sub.add_parser("fetch", parents=[common], help="download new posts into the database without summarizing")
    fetch.add_argument("--limit", type=int, help="max new posts per channel for this run (overrides [digest].fetch_limit)")

    digest = sub.add_parser("digest", parents=[common], help="fetch new posts and write Markdown digests (main command)")
    digest.add_argument("--limit", type=int, help="max new posts per channel for this run (overrides [digest].fetch_limit)")

    sub.add_parser("channels", parents=[cfg], help="list stored channels with post counts and digest watermarks")
    return parser


def _with_limit(settings: Settings, limit: int | None) -> Settings:
    if limit is None:
        return settings
    if limit < 1:
        raise ConfigError("--limit must be >= 1")
    return replace(settings, digest=replace(settings.digest, fetch_limit=limit))


def _cmd_channels(settings: Settings) -> int:
    with Store(settings.paths.db) as store:
        rows = store.list_channels()
    if not rows:
        print("No channels stored yet. Add one with e.g.:  tgdigest digest --channel some_channel")
        return 0

    name_w = max(len(r["username"] or f"tg{r['tg_id']}") for r in rows) + 2
    title_w = min(max((len(r["title"] or "") for r in rows), default=5), 48) + 2
    print(f"{'CHANNEL':<{name_w}} {'TITLE':<{title_w}} {'POSTS':>6}  {'DIGESTED UPTO':>13}  LAST DIGEST")
    for r in rows:
        name = f"@{r['username']}" if r["username"] else f"tg{r['tg_id']}"
        title = (r["title"] or "")[:48]
        last = r["last_digest_at"] or "never"
        print(f"{name:<{name_w}} {title:<{title_w}} {r['post_count']:>6}  {r['digested_upto']:>13}  {last}")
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


async def _fetch_phase(settings: Settings, store: Store, specs: list[str] | None):
    from .fetch import fetch_all, start_client

    client = await start_client(settings)
    try:
        return await fetch_all(client, store, settings, specs)
    finally:
        await client.disconnect()


def _run(args: argparse.Namespace) -> int:
    settings = load_settings(getattr(args, "config", None))
    settings = _with_limit(settings, getattr(args, "limit", None))

    if args.command == "channels":
        return _cmd_channels(settings)

    if args.command == "login":
        asyncio.run(_login_async(settings))
        return 0

    specs = getattr(args, "channel", None)

    with Store(settings.paths.db) as store:
        # fetch / digest: download first ...
        results, failures = asyncio.run(_fetch_phase(settings, store, specs))

        if args.command == "digest":
            from .digest import digest_channel

            if specs:
                targets = [(r.tg_id, r.username, r.title) for r in results]
            else:
                targets = [
                    (r["tg_id"], r["username"], r["title"]) for r in store.list_channels()
                ]
            digested = 0
            for tg_id, username, title in targets:
                try:
                    if digest_channel(settings, store, tg_id, username, title) is not None:
                        digested += 1
                except Exception as exc:  # noqa: BLE001 — keep going with other channels
                    failures += 1
                    label = f"@{username}" if username else f"tg{tg_id}"
                    print(f"ERROR digesting {label}: {exc}", file=sys.stderr)
            print(f"Done: {digested} digest(s) written, {failures} error(s).")

    return 1 if failures else 0


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        return _run(args)
    except (ConfigError, ConnectionFailedError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\ninterrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
