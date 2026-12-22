"""Subscription manifests — JSON export/import of the stored subscription set between databases.

v0.42 adds the transfer story: `tgdigest export PATH` writes ONE deterministic JSON file and
`tgdigest import PATH` merges it into another store. The manifest carries IDENTITY only — telegram
channel metadata + tokens + disabled-topic state, board series/watch rows under their natural keys.
Nothing heavy travels: posts/history, the users cache, forum-topic caches and board lifecycle rows
are all re-derived on first fetch/catch-up (watermarks derive from stored posts alone; forum topics
are enumerated at download time; board threads are adopted from live listings or watch responses).

Format v1 (see `build_manifest`): marker `tgdigest-subs`, integer `format_version`, generator
stamp, and one entry per subscription. Stored timestamp strings pass through VERBATIM — UTC lives in
the DB only and export never reformats or localizes them; the manifest's own `exported_at` is the
single generated stamp (injectable for reproducible serializations). Row order is deterministic —
channels by tg_id, board subs by alias — with fixed key order inside every entry, so the same store
serializes to the same bytes given the same stamp (`dumps_manifest`: indent=2, UTF-8 without
\\uXXXX escapes, trailing newline). Secrets/config are never in scope; written digests (`out/`) are
user artifacts and travel by plain file copy.

Import semantics — ATOMIC MERGE (rule 12's all-or-nothing pattern applied to migration): every entry
is validated (shape, version guard, internal duplicates) and collision-checked against the target
store BEFORE any write; entities whose identity already exists are skipped and reported ("already
stored", never patched); a token or pair held by a DIFFERENT entity aborts the whole import with
zero residue. The insert phase runs as plain statements in ONE transaction — rollback leaves the
database exactly as it was. The two alias namespaces stay separate here too (rule 15): a board
token may equal a telegram one without colliding, and cross-provider tokens are never checked
against each other.
"""

from __future__ import annotations

import datetime as dt
import json
import re
from typing import Any

from . import __version__
from .aliases import reserved_tokens, valid_alias
from .boards import describe_subscription
from .config import ConfigError
from .db import Store

FORMAT_MARKER = "tgdigest-subs"
CURRENT_FORMAT_VERSION = 1
KNOWN_FORMAT_VERSIONS = frozenset({CURRENT_FORMAT_VERSION})

# Same shape as boards.validate_board_code — but checked VERBATIM here (no trim/lowercase): a
# manifest stores values exactly as the source database holds them, and import must not silently
# normalize what export promised to carry.
_BOARD_CODE_RE = re.compile(r"[a-z0-9_]+")


def build_manifest(store: Store, *, generated_at: str | None = None) -> dict[str, Any]:
    """Serialize the store's subscriptions into the manifest dict — pure read, zero writes.

    `generated_at` stamps `exported_at` (default: now, UTC ISO); inject it for reproducible
    serializations. Everything else comes from DB state at call time; timestamps pass through
    byte-identical whatever shape they were stored in.
    """
    # Direct channel query on purpose: the listing accessor doesn't expose added_at, and export must
    # carry every stored column verbatim (whole_channel stays out — it is a legacy flag that is now
    # always 1; the inert topics.alias died with v0.40).
    channels = []
    rows = store.conn.execute(
        "SELECT tg_id, username, title, alias, added_at, last_fetched_at FROM channels ORDER BY tg_id"
    ).fetchall()
    for r in rows:
        channels.append({
            "tg_id": int(r["tg_id"]),
            "username": r["username"],
            "title": r["title"],
            "alias": r["alias"],
            # sorted so the list is deterministic regardless of row order; absence = all enabled
            "disabled_topics": sorted(store.disabled_topic_ids(int(r["tg_id"]))),
            "added_at": r["added_at"],
            "last_fetched_at": r["last_fetched_at"],
        })

    subs = []
    for r in sorted(store.list_board_channels(), key=lambda row: str(row["alias"])):
        subs.append({
            "board": r["board"],
            # watch rows keep their str(thread_num) sentinel VERBATIM — round-trip fidelity; import
            # never has to infer the kind from it (thread_num says so explicitly)
            "subject_filter": r["subject_filter"],
            "thread_num": None if r["thread_num"] is None else int(r["thread_num"]),
            "alias": r["alias"],
            "added_at": r["added_at"],
            "last_fetched_at": r["last_fetched_at"],
        })

    return {
        "format": FORMAT_MARKER,
        "format_version": CURRENT_FORMAT_VERSION,
        "generator": f"tgdigest {__version__}",
        "exported_at": generated_at if generated_at is not None else dt.datetime.now(dt.timezone.utc).isoformat(),
        "telegram": {"channels": channels},
        "boards": {"subscriptions": subs},
    }


def dumps_manifest(data: dict[str, Any]) -> str:
    """Canonical serialization — the ONE writer shape both surfaces must agree on.

    Dict insertion order is the file's key order (fixed by build_manifest / validate-side helpers),
    so equal manifests serialize to equal bytes. ensure_ascii=False keeps non-Latin metadata
    readable instead of \\uXXXX soup.
    """
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


def write_manifest_file(path: str | Any, data: dict[str, Any]) -> None:
    """Write the manifest to `path` (created/truncated); IO problems are clean ConfigErrors."""
    try:
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(dumps_manifest(data))
    except OSError as exc:
        raise ConfigError(f"cannot write manifest to {path}: {exc}") from exc


def read_manifest_file(path: str | Any) -> dict[str, Any]:
    """Read + decode a manifest file; missing/broken JSON is a clean ConfigError naming the path.

    Structural validation lives in `validate_manifest` — this only guarantees "a JSON object".
    """
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        raise ConfigError(f"manifest file not found: {path}") from None
    except OSError as exc:
        raise ConfigError(f"cannot read manifest {path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise ConfigError(f"{path} is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"{path} does not contain a manifest object — expected a JSON mapping")
    return data


# --- validation (DB-free) ------------------------------------------------------------------------

def _entry_label(kind: str, entry: dict[str, Any]) -> str:
    """Human identity of one manifest entry for error messages."""
    if kind == "channel":
        ident = f"@{entry['username']}" if entry.get("username") else (entry.get("title") or f"id {entry.get('tg_id')}")
        return f"telegram channel {ident} ({entry.get('tg_id')})"
    return f"board subscription '{entry.get('alias')}' ({entry.get('board')}/{entry.get('subject_filter')})"


def _require_str(value: object, what: str) -> str:
    if not isinstance(value, str) or not value:
        raise ConfigError(f"{what} must be a non-empty string (found {value!r})")
    return value


def _optional_str(value: object, what: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ConfigError(f"{what} must be a string or null (found {value!r})")
    return value


def _require_pos_int(value: object, what: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ConfigError(f"{what} must be a positive integer (found {value!r})")
    return int(value)


def _optional_ts(value: object, what: str) -> str | None:
    """Stored timestamps travel verbatim — only their TYPE is checked, never their shape."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ConfigError(f"{what} must be an ISO-UTC string or null (found {value!r})")
    return value


def _section(data: dict[str, Any], provider: str, key: str) -> list[Any]:
    sec = data.get(provider)
    if not isinstance(sec, dict) or not isinstance(sec.get(key), list):
        raise ConfigError(f"manifest is missing its '{provider}'.'{key}' list")
    return sec[key]


def validate_manifest(data: dict[str, Any]) -> None:
    """Structural validation of a parsed manifest — no DB access; raises ConfigError on first defect.

    Required keys are the identity carriers (`tg_id` + `added_at` per channel, everything but
    `last_fetched_at` per board sub); unknown extra keys are ignored (forward compatibility is
    governed by format_version). Value checks stay strict where a wrong value would corrupt merge
    semantics: alias shape, positive ids, watch sentinel invariant, and one globally unique token
    per entity in each provider's namespace.
    """
    if data.get("format") != FORMAT_MARKER:
        raise ConfigError(
            f"not a tgdigest subs manifest — expected 'format': {FORMAT_MARKER!r} "
            f"(found {data.get('format')!r})"
        )
    version = data.get("format_version")
    if isinstance(version, bool) or not isinstance(version, int) or version not in KNOWN_FORMAT_VERSIONS:
        raise ConfigError(
            f"manifest format_version {version!r} is unknown — this tgdigest understands "
            f"{sorted(KNOWN_FORMAT_VERSIONS)} (the file was likely written by a newer version)"
        )

    # --- telegram channels ------------------------------------------------------------------------
    seen_ids: dict[int, str] = {}          # tg_id -> entry label (duplicate rejection)
    tokens: dict[str, str] = {}            # token -> owning entry label (cross-entity collision rejection)
    for i, ch in enumerate(_section(data, "telegram", "channels")):
        if not isinstance(ch, dict):
            raise ConfigError(f"telegram.channels[{i}] must be an object")
        tg_id = _require_pos_int(ch.get("tg_id"), f"telegram.channels[{i}].tg_id")
        label = _entry_label("channel", ch)
        if tg_id in seen_ids:
            raise ConfigError(f"manifest lists telegram channel {tg_id} twice — first as {seen_ids[tg_id]}, then as {label}")
        seen_ids[tg_id] = label

        username = _optional_str(ch.get("username"), f"{label}: username")
        if username is not None:
            if username.startswith("@"):
                raise ConfigError(f"{label}: usernames are stored bare — drop the @ prefix (found {username!r})")
        title = _optional_str(ch.get("title"), f"{label}: title")
        alias = ch.get("alias")
        if alias is not None and not valid_alias(alias):
            raise ConfigError(
                f"{label}: invalid alias {alias!r} — tokens are [a-z0-9_], 2–40 chars (or null for "
                "legacy tokenless rows)"
            )
        disabled = ch.get("disabled_topics", [])
        if not isinstance(disabled, list) or any(
            isinstance(t, bool) or not isinstance(t, int) or t <= 0 for t in disabled
        ):
            raise ConfigError(f"{label}: disabled_topics must be a list of positive integers (found {disabled!r})")
        if len(set(disabled)) != len(disabled):
            raise ConfigError(f"{label}: disabled_topics lists the same topic twice ({disabled!r})")
        _require_str(ch.get("added_at"), f"{label}: added_at")          # NOT NULL identity carrier
        _optional_ts(ch.get("last_fetched_at"), f"{label}: last_fetched_at")

        # pool uniqueness WITHIN the manifest: one token per entity across aliases + usernames; an
        # entry's OWN alias equalling its own username stays legal (v0.41 self-equality), another
        # entity holding the string never is — same rule the live pool enforces at add time.
        for token in ([alias] if alias else []) + ([username.lower()] if username else []):
            holder = tokens.get(token)
            if holder is not None and holder != label:
                raise ConfigError(
                    f"manifest token {token!r} is claimed twice — by {holder} and by {label}"
                )
            tokens.setdefault(token, label)

    # --- board subscriptions ----------------------------------------------------------------------
    seen_aliases: dict[str, str] = {}       # alias -> entry label
    seen_pairs: dict[tuple[str, str], str] = {}   # (board, subject_filter) -> entry label
    for i, s in enumerate(_section(data, "boards", "subscriptions")):
        if not isinstance(s, dict):
            raise ConfigError(f"boards.subscriptions[{i}] must be an object")
        board = _require_str(s.get("board"), f"boards.subscriptions[{i}].board")
        if not _BOARD_CODE_RE.fullmatch(board):
            raise ConfigError(f"boards.subscriptions[{i}]: invalid board code {board!r} — boards are [a-z0-9_] tokens like 's', 'wrk'")
        subject_filter = _require_str(s.get("subject_filter"), f"boards.subscriptions[{i}].subject_filter")
        thread_num = s.get("thread_num")
        if thread_num is not None:
            thread_num = _require_pos_int(thread_num, f"boards.subscriptions[{i}].thread_num")
            # watch invariant: the stored row carries str(thread_num) as its filter sentinel, so a
            # hand-edited drift means the entry no longer describes a real subscription shape
            if subject_filter != str(thread_num):
                raise ConfigError(
                    f"watch rows store their thread number as the filter sentinel — expected "
                    f"{str(thread_num)!r}, found {subject_filter!r}"
                )
        alias = _require_str(s.get("alias"), f"boards.subscriptions[{i}].alias")   # NOT NULL by schema
        if not valid_alias(alias):
            raise ConfigError(f"board subscription '{alias}': invalid token — [a-z0-9_], 2–40 chars")
        label = _entry_label("board", s)
        _require_str(s.get("added_at"), f"{label}: added_at")
        _optional_ts(s.get("last_fetched_at"), f"{label}: last_fetched_at")

        if alias in seen_aliases:
            raise ConfigError(f"manifest board token {alias!r} is claimed twice — by {seen_aliases[alias]} and by {label}")
        seen_aliases.setdefault(alias, label)
        pair = (board, subject_filter)
        if pair in seen_pairs:
            raise ConfigError(f"manifest lists the same subscription twice — {seen_pairs[pair]} and {label} ({board}/{subject_filter})")
        seen_pairs.setdefault(pair, label)


# --- apply (collision-checked, single transaction) ------------------------------------------------

def apply_manifest(store: Store, data: dict[str, Any]) -> tuple[int, int, int, int]:
    """Validate + collision-check + insert in ONE transaction; returns (tg_inserted, tg_skipped, bd_inserted, bd_skipped).

    Two phases, both complete before a single write lands:

    1. identity/collision pass — an entry whose entity already exists under its natural key is
       SKIPPED ("already stored", never patched); otherwise every token the manifest wants is checked
       against the target's reservations (telegram pool via `reserved_tokens` — holder labels name the
       blocker; board alias via the unique constraint, pair via the natural-key lookup) and a
       DIFFERENT holder aborts everything with zero residue. Same-entity existence short-circuits
       before collision checks, so a row never collides with its own reservations.
    2. write phase — plain INSERTs on one connection (no committing accessors involved), committed
       once at the end; any failure rolls the whole thing back, leaving the database exactly as it was.

    Board thread uniqueness needs no extra check: the sentinel invariant validated above makes two
    watches on one board+thread share a pair key, which the pair-uniqueness pass already rejects.
    """
    validate_manifest(data)
    conn = store.conn

    # --- phase 1a: telegram ----------------------------------------------------------------------
    existing_tg = {int(r["tg_id"]) for r in conn.execute("SELECT tg_id FROM channels")}
    pool = reserved_tokens(store)   # token -> holder label; existing entities skip first, so every hit names a DIFFERENT holder
    tg_plan: list[tuple] = []
    tg_skipped = 0
    for ch in data["telegram"]["channels"]:
        tg_id = int(ch["tg_id"])
        if tg_id in existing_tg:
            tg_skipped += 1
            continue
        alias, username = ch.get("alias"), ch.get("username")
        label = _entry_label("channel", ch)
        for token in ([alias] if alias else []) + ([username.lower()] if username else []):
            holder = pool.get(token)
            if holder is not None:
                raise ConfigError(
                    f"cannot import {label}: token {token!r} is already taken — it is {holder}"
                )
        tg_plan.append((
            tg_id, username, ch.get("title"), alias,
            [int(t) for t in ch.get("disabled_topics", [])],
            _require_str(ch["added_at"], f"{label}: added_at"),
            ch.get("last_fetched_at"),
        ))

    # --- phase 1b: boards -------------------------------------------------------------------------
    bd_plan: list[tuple] = []
    bd_skipped = 0
    for s in data["boards"]["subscriptions"]:
        board, subject_filter, alias = s["board"], s["subject_filter"], s["alias"]
        label = _entry_label("board", s)
        if store.find_board_channel(board, subject_filter) is not None:
            bd_skipped += 1   # same natural key — the subscription already exists; never patched
            continue
        holder = store.board_channel_by_alias(alias)
        if holder is not None:
            raise ConfigError(
                f"cannot import board subscription '{alias}' ({board}/{subject_filter}): "
                f"the token {alias!r} is already taken — it is {describe_subscription(holder)}"
            )
        bd_plan.append((
            board, subject_filter, s.get("thread_num"), alias,
            _require_str(s["added_at"], f"{label}: added_at"),
            s.get("last_fetched_at"),
        ))

    # --- phase 2: one transaction ------------------------------------------------------------------
    try:
        for tg_id, username, title, alias, disabled, added_at, last_fetched in tg_plan:
            conn.execute(
                "INSERT INTO channels (tg_id, username, title, alias, added_at, last_fetched_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (tg_id, username, title, alias, added_at, last_fetched),
            )
            for tid in disabled:
                conn.execute(
                    "INSERT OR IGNORE INTO disabled_topics (tg_id, topic_id) VALUES (?, ?)",
                    (tg_id, tid),
                )
        for board, subject_filter, thread_num, alias, added_at, last_fetched in bd_plan:
            conn.execute(
                "INSERT INTO board_channels (board, subject_filter, thread_num, alias, added_at, last_fetched_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (board, subject_filter, thread_num, alias, added_at, last_fetched),
            )
        conn.commit()
    except Exception as exc:  # noqa: BLE001 — any write failure must leave zero residue, cleanly
        conn.rollback()
        raise ConfigError(f"import failed — nothing was written: {exc}") from exc

    return len(tg_plan), tg_skipped, len(bd_plan), bd_skipped