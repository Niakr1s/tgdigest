"""Spec alias tokens: shape validation and shared stdout decoration.

Aliases are short, lowercase, human-friendly names for `-c` specs — [a-z0-9_], 2–40 chars —
accepted everywhere a username or id is (and forum topics as `<channel>/<topic>` composites). The
rules live in AGENTS.md rule 15; since v0.39 they have exactly TWO assignment sources and nothing
else:

- the explicit `-a` flag at subscribe time, or — when it's omitted — a token typed into the stdin
  prompt (`cli._prompt_alias`, whose loops reject shape/collision problems naming their holder);
- never generated and never adopted: a channel's token must DIFFER from its own @username. Usernames
  keep their `@name` addressing space (specs only with the prefix), aliases are separate user-chosen
  handles, and rows that predate the mandatory regime simply keep whatever token they carry.

The Telegram pool (channel aliases ∪ stored usernames) is globally unique, enforced in code at add
time; the board namespace is separate — the same token may exist on both providers without collision.

What remains here is deliberately small: the canonical shape check (`valid_alias`), the pool map
(`reserved_tokens`), `alias_username_clash` — the one dedicated error text for tokens equal to their
own channel's @username, shared by every enforcing surface — and `alias_suffix`, the stdout decoration
that lets numeric ids read as `id <n> (<alias>)`.
"""

from __future__ import annotations

import re

from .db import Store

# The canonical alias shape: lowercase letters/digits/underscores, 2–40 chars. Underscores are
# kept (Telegram usernames may contain them and `foo_bar` stays readable), everything else is
# refused — no transliteration mangles, no punctuation surprises in filenames or specs.
ALIAS_RE = re.compile(r"[a-z0-9_]{2,40}")


def reserved_tokens(store: Store) -> dict[str, str]:
    """Every token already spoken for in the Telegram namespace, mapped to a holder label.

    The pool has two sources, globally unique against each other (enforced at subscribe time — no
    single index can span them):

    - stored usernames — `@name` is its own addressing space (usernames are specs only with the @
      prefix since v0.39), so a token equal to some handle must never be assigned: it would blur the
      two spaces and shadow bare-token lookups of grandfathered rows;
    - channel aliases (`channels.alias`) — every typeable handle in resolution (v0.40 removed
      individually-subscribed topics, whose alias tokens were the pool's third source).

    Labels are human-readable diagnostics for collision errors ("already taken — it is ...").
    """
    reserved: dict[str, str] = {}
    for r in store.list_channels():
        tg = int(r["tg_id"])
        ident = f"@{r['username']}" if r["username"] else (r["title"] or f"id {tg}")
        if r["username"]:
            reserved.setdefault(str(r["username"]).lower(), f"the @username handle of @{r['username']}")
        if r["alias"]:
            reserved.setdefault(str(r["alias"]), f"the channel alias of {ident}")
    return reserved


def valid_alias(candidate: object) -> bool:
    """True when `candidate` is a usable alias token (lowercase [a-z0-9_], 2–40 chars)."""
    return isinstance(candidate, str) and ALIAS_RE.fullmatch(candidate) is not None


def alias_username_clash(alias: str, username: str) -> str:
    """Dedicated error text for a token equal to its own channel's @username (rule 15 since v0.39).

    Deliberately NOT the generic pool-holder wording from `reserved_tokens`: this clash is about the
    token's relationship to THIS channel's handle, so every enforcing surface — the CLI's local stored-row
    checks and fetch.subscribe_channel's post-resolution backstop — renders it through this one builder.
    Usernames stay reachable as specs only with their @ prefix; a bare user-chosen token must be something
    else entirely."""
    return (f"alias {alias!r} must differ from the channel's @{username} — usernames are addressed "
            f"with the @ prefix (`-c @{username}`); pick a different user-chosen token")


def alias_suffix(alias: str | None) -> str:
    """Shared stdout decoration: the stored alias in parens (` (name)`), empty when there is none.

    Every human-facing surface appends this after a numeric id so `id 1335406616 (socks_factory)`
    reads without a DB lookup; since v0.39 handles ARE aliases everywhere, the parens form only
    decorates bare numeric ids — @username survives solely as the legacy fallback for rows that
    predate mandatory user-chosen tokens."""
    return f" ({alias})" if alias else ""