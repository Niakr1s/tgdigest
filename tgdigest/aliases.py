"""Channel & topic spec aliases: short, lowercase, human-friendly names for `-c` specs.

Numeric peer ids (`-c 2068969949`) are unfriendly in commands; an alias is a stable token —
[a-z0-9_], 2–40 chars — accepted everywhere a username or id is (and forum topics as
`CHANNEL/TOPIC_ALIAS`). The rules live in AGENTS.md rule 15:

- A channel with a Telegram username always carries its username as alias — authoritative and
  deterministic, no LLM involved. Generated aliases yield to it: when a username'd channel holds
  an alias another (username-less) channel generated for itself, the squatter is evicted to NULL
  and regenerated on the next fill pass — username == alias always wins.
- Everything else (username-less channels, forum topics) gets a concise English name from its
  title via one batched LLM call. Candidates are validated in code ([a-z0-9_], 2–40) — never
  trusted raw — and rejected when they collide with a reserved token: any stored username (an
  alias equal to someone's handle would be shadowed by it in spec resolution) or an existing /
  same-run channel alias. Titles reserve nothing — naming an entity after its own title is the
  whole point of generation; a rejection leaves the entity NULL with a stderr warning naming
  what holds the token, retryable by re-running `--fill`.
- Uniqueness: channel aliases are globally unique (a partial unique index enforces it), topic
  aliases only within their own channel. Existing aliases are kept as-is — fill adds missing ones
  and repairs username-priority violations; it never renames what already works.
- Automatic filling (the fetch/update hook) is best-effort: an unreachable LLM warns on stderr
  and never sinks the download. Steady state costs zero extra calls since only NULLs are queued.

The LLM call reuses digest._chat (lazy import, so tests can stub it); its prompt carries the
taken-name context — every stored username and channel alias plus each pending channel's in-use
topic aliases — with the uniqueness rules in the system prompt, so proposals avoid collisions up
front; code-side validation remains the backstop. No new config keys, and the proxy rule is
untouched — this is llama.cpp traffic, direct like every other LLM call.
"""

from __future__ import annotations

import re
import sqlite3
import sys
from dataclasses import dataclass, field

from .config import Settings
from .db import Store

# The canonical alias shape: lowercase letters/digits/underscores, 2–40 chars. Underscores are
# kept (Telegram usernames may contain them and `foo_bar` stays readable), everything else is
# refused — no transliteration mangles, no punctuation surprises in filenames or specs.
ALIAS_RE = re.compile(r"[a-z0-9_]{2,40}")


@dataclass
class FillReport:
    """Outcome of one fill_missing() run."""

    channels_filled: int = 0           # channel aliases assigned this run (username-derived or generated)
    topics_filled: int = 0             # topic aliases assigned this run
    evicted: int = 0                   # generated aliases cleared to make room for a username owner
    invalid: int = 0                   # entities whose LLM candidate failed validation/collision checks
    llm_error: str | None = None       # set when generation was attempted but the LLM call failed
    channel_names: dict[int, str] = field(default_factory=dict)  # tg_id -> alias assigned this run (display only)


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


ALIAS_SYSTEM_PROMPT = """\
You name Telegram channels and forum topics for a digest tool's command-line specs.
The input begins with sections listing names that are already taken, then one line per entity to
name as "<key>\t<title>"; titles may be in any language (often Russian). For every entity line,
propose one short English alias following these rules strictly:
- lowercase letters, digits and underscores only ([a-z0-9_]); 2 to 40 characters;
- concise: prefer 1–3 words joined by underscores, e.g. subscriptions, dev_news, socks_factory;
- translate the title's meaning into English — do not transliterate it;
- never use spaces, #, @ or any character outside [a-z0-9_];
- NEVER propose a name listed as taken in the input — those are spoken for and get rejected;
- channel aliases must be globally unique: avoid every taken username and channel alias, and do
  not give two channels the same name within your answer;
- topic aliases are exclusive WITHIN their own channel only — topics of different channels MAY
  share a name. For each topic line, avoid its own channel's listed in-use aliases plus any taken
  username or channel alias, and do not repeat a name you give to another topic of the same
  channel within your answer. Reusing one name across different channels is allowed.
Answer format: exactly one line per entity key, as "<key>=<alias>". No explanations, no extra lines."""


def _warn(message: str) -> None:
    print(f"warning: {message}", file=sys.stderr)


def fill_missing(
    store: Store,
    settings: Settings | None = None,
    tg_ids: list[int] | tuple[int, ...] | set[int] | None = None,
) -> FillReport:
    """Assign missing aliases; returns a report. Never raises — LLM failures land in `llm_error`.

    Two passes:

    1. Deterministic (pure-DB, whole database even when scoped): every username'd channel is
       forced to alias == its lowercase username, evicting any generated squatter first — the
       username == alias priority. This runs everywhere because it repairs a global invariant;
       in steady state it touches nothing.
    2. LLM-generated (scoped to `tg_ids` when given): queued entities without aliases —
       username-less channels with a title, and topics with a title — go into ONE batched call whose
       prompt lists every taken username/alias plus each pending channel's in-use topic aliases
       (uniqueness rules live in the system prompt), so proposals avoid collisions up front.
       With `settings=None` this pass is skipped entirely (deterministic-only fill). Candidates
       are checked against the reserved tokens (all stored usernames + existing channel aliases,
       plus names accepted earlier in this same run) plus per-channel topic uniqueness; titles
       reserve nothing — an entity may take its own title's obvious lowercase form. Rejections
       leave entities NULL with a stderr warning naming what holds the token. Entities without a
       title are skipped — there is nothing to name them after.
    """
    report = FillReport()
    rows = store.list_channels()
    scoped = {int(t) for t in tg_ids} if tg_ids is not None else None

    # -- pass 1: username == alias (authoritative; whole-DB invariant repair) ----------------
    by_alias = {r["alias"]: r for r in rows if r["alias"]}
    for row in sorted(rows, key=lambda r: int(r["tg_id"])):
        want = username_alias(row["username"])
        if not want or row["alias"] == want:
            continue  # no username (pass 2 territory) or already correct
        holder = by_alias.get(want)
        if holder is not None and int(holder["tg_id"]) != int(row["tg_id"]):
            if holder["username"]:
                # Two username'd channels claiming one string cannot happen on Telegram's side;
                # warn instead of fighting it — the uniqueness index would explode otherwise.
                _warn(
                    f"alias {want!r} is held by @{holder['username']} and @{row['username']} wants it too "
                    f"— skipping (expected unique usernames)"
                )
                continue
            store.set_channel_alias(int(holder["tg_id"]), None)  # evict the generated squatter
            del by_alias[want]
            report.evicted += 1
        try:
            store.set_channel_alias(int(row["tg_id"]), want)
        except sqlite3.IntegrityError as exc:  # unique index violation = logic bug upstream; never crash a fill run
            _warn(f"could not assign alias {want!r} to tg{row['tg_id']} ({exc})")
            continue
        by_alias[want] = row
        report.channel_names[int(row["tg_id"])] = want
        report.channels_filled += 1

    # -- reservations + pending queues ---------------------------------------------------------
    # Re-read after pass 1 (it may have rewritten aliases this run) so reservation/queueing see
    # current state. One pass over all stored channels: usernames and existing channel aliases
    # become globally reserved tokens, each mapped to a human-readable source for diagnostics.
    # Titles deliberately reserve NOTHING — naming an entity after its own title is the whole
    # point of generation (the old self-title reservation made trivially-titled entities such as
    # "v2rayNG" permanently unnameable). Topic aliases reserve only within their own channel;
    # the generation queue and per-channel bookkeeping are scoped to `tg_ids` when given.
    rows = store.list_channels()
    reserved: dict[str, str] = {}                   # token -> what holds it (diagnostic source)
    taken_usernames: set[str] = set()               # prompt context — handles never reusable as aliases
    taken_aliases: set[str] = set()                 # prompt context — existing channel aliases (global namespace)
    chan_pending: list[tuple[int, str, str]] = []   # (tg_id, key, title)
    topic_pending: list[tuple[int, int, str, str]] = []  # (tg_id, topic_id, key, title)
    tp_taken: dict[int, dict[str, str]] = {}        # per-channel stored topic aliases -> source
    chan_disp: dict[int, str] = {}                  # context label for the prompt's topic lines
    for r in rows:
        tg = int(r["tg_id"])
        title = (r["title"] or "").strip()
        if title:
            chan_disp[tg] = title
        elif r["username"]:
            chan_disp[tg] = f"@{r['username']}"
        else:
            chan_disp[tg] = f"id {tg}"
        if r["username"]:
            # usernames are spoken for even before pass 1 lands them as aliases — an alias equal
            # to a handle would be shadowed by it in spec resolution (numeric > username > alias)
            reserved.setdefault(str(r["username"]).lower(), f"username @{r['username']}")
            taken_usernames.add(str(r["username"]).lower())
        if r["alias"]:
            # kept aliases are spoken for too — generation never squats on them
            reserved.setdefault(str(r["alias"]), f"existing alias of {chan_disp[tg]}")
            taken_aliases.add(str(r["alias"]))
        trows = store.list_topics(tg)
        for t in trows:
            if t["alias"] is not None:
                tp_taken.setdefault(tg, {})[str(t["alias"])] = f"existing alias of topic #{int(t['topic_id'])}"
        if scoped is not None and tg not in scoped:
            continue
        if not r["username"] and not r["alias"]:
            if title:  # nothing to name without a title — skipped, re-queued once one exists
                chan_pending.append((tg, f"ch-{tg}", title))
        for t in trows:
            if t["alias"] is None:
                ttitle = (t["title"] or "").strip()
                if ttitle:  # untitled topics cannot be named — skipped until a title is cached
                    topic_pending.append((tg, int(t["topic_id"]), f"tp-{tg}-{int(t['topic_id'])}", ttitle))

    if settings is None or not (chan_pending or topic_pending):
        return report  # deterministic-only fill requested, or everything already has an alias — zero LLM calls

    from .digest import _chat  # lazy: keeps the heavy dep out of import time and stays stubbable

    # Context first: everything already spoken for, so proposals avoid the collisions that
    # code-side validation would otherwise reject. The per-channel topic lists cover exactly the
    # channels with pending topics; "(none)" keeps the shape predictable. Topic aliases are only
    # exclusive WITHIN a channel — the system prompt says cross-channel reuse is allowed.
    context_lines = [
        "Taken usernames (never use as an alias):",
        ", ".join(sorted(taken_usernames)) or "(none)",
        "Taken channel aliases (globally unique — never reuse):",
        ", ".join(sorted(taken_aliases)) or "(none)",
        "Topic aliases in use per channel (unique within that channel only, may repeat across channels):",
    ]
    for tg in sorted({tg for tg, _tid, _key, _title in topic_pending}):
        used = ", ".join(sorted(tp_taken.get(tg, {}))) or "(none)"
        context_lines.append(f"  {chan_disp[tg]}: {used}")
    entity_lines = [f"{key}\t{title}" for _tg, key, title in chan_pending]
    entity_lines += [
        f"{key}\t{title} (forum topic of {chan_disp[tg]})"
        for tg, _tid, key, title in topic_pending
    ]

    try:
        raw = _chat(settings, ALIAS_SYSTEM_PROMPT, "\n".join(context_lines) + "\n\n" + "\n".join(entity_lines))
    except Exception as exc:  # noqa: BLE001 — best-effort contract: never raise out of a fill run
        report.llm_error = f"{type(exc).__name__}: {exc}"
        return report

    offered: dict[str, str] = {}
    for line in raw.splitlines():
        key, sep, value = line.partition("=")
        if sep:
            offered[key.strip()] = value.strip().lower()

    def _reject(label: str, reason: str) -> None:
        report.invalid += 1
        _warn(f"no alias for {label} ({reason}) — retry with `tgdigest telegram aliases --fill`")

    # Channels first: they draw from the global reservations and add their accepted names to them
    # before topics are checked, so a generated topic can never squat on a fresh channel name.
    for tg, key, title in chan_pending:
        cand = offered.get(key)
        label = f"channel {chan_disp[tg]}"
        if not cand:
            _reject(label, "the model returned nothing for it")
        elif not ALIAS_RE.fullmatch(cand):
            _reject(label, f"{cand!r} is not [a-z0-9_] of 2–40 chars")
        elif cand in reserved:
            _reject(label, f"{cand!r} is already taken — {reserved[cand]}")
        else:
            try:
                store.set_channel_alias(tg, cand)
            except sqlite3.IntegrityError as exc:  # reservation check makes this impossible single-process; guard anyway
                _reject(label, f"assignment failed ({exc})")
            else:
                reserved[cand] = f"new this-run alias of {chan_disp[tg]}"
                report.channel_names[tg] = cand
                report.channels_filled += 1

    for tg, tid, key, title in topic_pending:
        cand = offered.get(key)
        # Per-channel uniqueness + every global rule: `reserved` holds the stored usernames/aliases
        # plus channel aliases accepted earlier *in this same run* — a topic may never squat on
        # those; its own channel's stored/same-run topic aliases are checked too (same namespace).
        label = f"topic #{tid} of {chan_disp[tg]}"
        if not cand:
            _reject(label, "the model returned nothing for it")
        elif not ALIAS_RE.fullmatch(cand):
            _reject(label, f"{cand!r} is not [a-z0-9_] of 2–40 chars")
        elif (src := tp_taken.get(tg, {}).get(cand) or reserved.get(cand)) is not None:
            _reject(label, f"{cand!r} is already taken — {src}")
        else:
            try:
                store.set_topic_alias(tg, tid, cand)
            except sqlite3.IntegrityError as exc:  # two topics of one channel claiming the same name
                _reject(label, f"assignment failed ({exc})")
            else:
                tp_taken.setdefault(tg, {})[cand] = f"new this-run alias of topic #{tid}"
                report.topics_filled += 1

    return report