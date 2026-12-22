"""Spec alias tokens: shape validation and shared stdout decoration.

Aliases are short, lowercase, human-friendly names for `-c` specs — [a-z0-9_], 2–40 chars —
accepted everywhere a username or id is (and forum topics as `<channel>/<topic>` composites). The
rules live in AGENTS.md rule 15; since v0.41 there are exactly TWO assignment sources and nothing
else:

- the explicit `-a` flag at subscribe time, or — when it's omitted — a token typed into the stdin
  prompt (`cli._prompt_alias`, whose loops reject shape/collision problems naming their holder). An
  EMPTY prompt input adopts the channel's own @username (lowercased) when it has one;
- never generated otherwise. A token MAY equal the channel's own @username — that clash rule died
  with v0.41, and both spec forms (`@name` and bare `name`) then reach the same row.

The Telegram pool (channel aliases ∪ stored usernames) is globally unique across ENTITIES, enforced
in code at add time: one entity's own reservations never block its re-enrollment
(`reserved_tokens(store, except_tg_id=...)`), but another entity holding the string always does. The
board namespace is separate — the same token may exist on both providers without collision.

What remains here is deliberately small: the canonical shape check (`valid_alias`), the pool map
(`reserved_tokens`) and `alias_suffix`, the stdout decoration that lets numeric ids read as
`id <n> (<alias>)`.
"""

from __future__ import annotations

import re

from .db import Store

# The canonical alias shape: lowercase letters/digits/underscores, 2–40 chars. Underscores are
# kept (Telegram usernames may contain them and `foo_bar` stays readable), everything else is
# refused — no transliteration mangles, no punctuation surprises in filenames or specs.
ALIAS_RE = re.compile(r"[a-z0-9_]{2,40}")


def reserved_tokens(store: Store, *, except_tg_id: int | None = None) -> dict[str, str]:
    """Every token already spoken for in the Telegram namespace, mapped to a holder label.

    The pool has two sources, globally unique against each other (enforced at subscribe time — no
    single index can span them):

    - stored usernames — `@name` is its own addressing space (usernames are specs only with the @
      prefix since v0.39), so a token equal to ANOTHER entity's handle must never be assigned: it
      would blur the two spaces and shadow bare-token lookups;
    - channel aliases (`channels.alias`) — every typeable handle in resolution (v0.40 removed
      individually-subscribed topics, whose alias tokens were the pool's third source).

    `except_tg_id` excludes one channel's OWN reservations from the pool: since v0.41 a channel may
    adopt its own @username as its token, and that reservation can never count as a collision for
    the row making it (another entity holding the string still rejects — only self is exempt).

    Labels are human-readable diagnostics for collision errors ("already taken — it is ...").
    """
    reserved: dict[str, str] = {}
    for r in store.list_channels():
        tg = int(r["tg_id"])
        if except_tg_id is not None and tg == except_tg_id:
            continue
        ident = f"@{r['username']}" if r["username"] else (r["title"] or f"id {tg}")
        if r["username"]:
            reserved.setdefault(str(r["username"]).lower(), f"the @username handle of @{r['username']}")
        if r["alias"]:
            reserved.setdefault(str(r["alias"]), f"the channel alias of {ident}")
    return reserved


def valid_alias(candidate: object) -> bool:
    """True when `candidate` is a usable alias token (lowercase [a-z0-9_], 2–40 chars)."""
    return isinstance(candidate, str) and ALIAS_RE.fullmatch(candidate) is not None


def alias_suffix(alias: str | None) -> str:
    """Shared stdout decoration: the stored alias in parens (` (name)`), empty when there is none.

    Every human-facing surface appends this after a numeric id so `id 1335406616 (socks_factory)`
    reads without a DB lookup; since v0.39 handles ARE aliases everywhere, the parens form only
    decorates bare numeric ids — @username survives solely as the legacy fallback for rows that
    predate mandatory user-chosen tokens."""
    return f" ({alias})" if alias else ""