"""Spec alias tokens: shape validation and shared stdout decoration.

Aliases are short, lowercase, human-friendly names for `-c` specs — [a-z0-9_], 2–40 chars —
accepted everywhere a username or id is (and forum topics as `<channel>/<topic>` composites).
Since v0.31 they are ALWAYS user-chosen: `--alias/-a` at subscribe time, never generated. The
rules live in AGENTS.md rule 15:

- A channel with a Telegram username always carries its lowercased username as alias — that form is
  authoritative and deterministic; an explicit `-a` for it must match (or be omitted).
- Everything else takes the token the user supplies at subscribe time. The Telegram pool (channel
  aliases ∪ individually-subscribed topic aliases) is globally unique, enforced in code at add time
  (no index can span two tables); the board namespace is separate — the same token may exist on
  both providers without collision.

What remains here is deliberately small: the canonical shape check (`valid_alias`), the username →
alias sanitization used when a channel row already carries its handle, and `alias_suffix`, the one
stdout decoration every surface shares so numeric ids read as `id <n> (<alias>)`.
"""

from __future__ import annotations

import re

# The canonical alias shape: lowercase letters/digits/underscores, 2–40 chars. Underscores are
# kept (Telegram usernames may contain them and `foo_bar` stays readable), everything else is
# refused — no transliteration mangles, no punctuation surprises in filenames or specs.
ALIAS_RE = re.compile(r"[a-z0-9_]{2,40}")


def valid_alias(candidate: object) -> bool:
    """True when `candidate` is a usable alias token (lowercase [a-z0-9_], 2–40 chars)."""
    return isinstance(candidate, str) and ALIAS_RE.fullmatch(candidate) is not None


def alias_suffix(alias: str | None) -> str:
    """Shared stdout decoration: the stored alias in parens (` (name)`), empty when there is none.

    Every human-facing surface appends this after a numeric id so `id 1335406616 (socks_factory)`
    reads without a DB lookup; username'd channels keep their bare `@username` form (the alias IS
    the username — rule 15), so no suffix is ever built for them here.
    """
    return f" ({alias})" if alias else ""


def username_alias(username: str | None) -> str | None:
    """The deterministic alias a channel with this username should carry — the lowercase username.

    Usernames are Telegram-constrained to letters/digits/underscores (case-insensitive), so the
    sanitized form differs from the stored handle only by case. Anything unexpected is refused
    rather than mangled: the entity simply stays without an alias.
    """
    if not username:
        return None
    candidate = str(username).strip().lower()
    return candidate if ALIAS_RE.fullmatch(candidate) else None