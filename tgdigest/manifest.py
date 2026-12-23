"""Subscription manifests — JSON export/import of the stored subscription set between databases.

v0.42 introduced the transfer story (`tgdigest export PATH` / `tgdigest import PATH`); v0.43 slimmed
the format to its irreducible minimum (format_version 2). The manifest carries IDENTITY + visibility
state — telegram channels under tg_id + token (+ disabled-topic state when non-empty, + the channel's
v0.51 FILTERED flag), board series/watches under their natural keys (board+filter / watch number —
never the surrogate id; a filtered subscription carries its flag too, and a filtered SERIES additionally
lists its filtered thread numbers). What deliberately does NOT travel:

- posts/history, the users cache, forum-topic caches and board lifecycle rows — all re-derive on first
  fetch/catch-up (watermarks derive from stored posts alone); an imported series' `disabled_threads`
  are the ONE exception: they materialize as placeholder lifecycle rows (empty subject, import-time OP
  stamp) inside the same transaction, because thread-level filter state has no other carrier — the first
  sync's metadata refresh fills subject/OP time in place and never touches the flag;
- registration/freshness stamps (`added_at`/`last_fetched_at`) — they describe the SOURCE machine and
  nothing gates on them (catch-up resumes from post-derived watermarks, never timestamps), so imported
  rows land with DB defaults instead: added now, fetched "never" until first sync.

Format v3 (since this version): marker `tgdigest-subs` + integer format_version, then one list per
provider. NULL values are OMITTED keys — absent username/title/alias means None (legacy tokenless rows
export as little as `{"tg_id": …}`), an empty disabled_topics is omitted too (absence = all enabled);
watch rows carry only thread_num because their subject_filter sentinel is a pure function of it
(`str(thread_num)`), rebuilt at import rather than dragged along. v0.51's filters follow the same
omission rule: `"disabled": true` appears ONLY on filtered entities (absent/false = visible) and
`"disabled_threads"` only on filtered series with at least one such thread — a watch's thread flag is
redundant with its entity flag, so it never travels. Serialization has NO volatile fields at all:
channels sorted by tg_id, subs by alias, fixed key order inside every entry, indent=2 + ensure_ascii=False
+ trailing newline — the same store always serializes to byte-identical output. Import accepts format
v3 ONLY; older or newer files fail cleanly naming the re-export fix.

Import semantics — ATOMIC MERGE (rule 12's all-or-nothing pattern applied to migration): every entry is
validated (shape, version guard, internal duplicates) and collision-checked against the target store
BEFORE any write; entities whose identity already exists are skipped and reported ("already stored",
never patched); a token or pair held by a DIFFERENT entity aborts the whole import with zero residue.
The insert phase runs as plain statements in ONE transaction — rollback leaves the database exactly as
it was. The two alias namespaces stay disjoint here too (rule 15): telegram tokens never collide against
board tokens and vice versa.
"""

from __future__ import annotations

import datetime as dt
import json
import re
from typing import Any

from .aliases import reserved_tokens, valid_alias
from .boards import describe_subscription
from .config import ConfigError
from .db import Store

FORMAT_MARKER = "tgdigest-subs"
CURRENT_FORMAT_VERSION = 3

# Same shape as boards.validate_board_code — but checked VERBATIM here (no trim/lowercase): a
# manifest stores values exactly as the source database holds them, and import must not silently
# normalize what export promised to carry.
_BOARD_CODE_RE = re.compile(r"[a-z0-9_]+")


def build_manifest(store: Store) -> dict[str, Any]:
    """Serialize the store's subscriptions into the manifest dict — pure read, zero writes.

    Omission rules keep the file minimal: NULL values are absent keys (absent username/title/alias =
    None; an empty disabled_topics is omitted = all enabled), and watch rows carry thread_num only —
    their subject_filter sentinel is str(thread_num), rebuilt at import time. v0.51 filters follow the
    same rule: `"disabled": true` appears ONLY on filtered entities, and a filtered SERIES additionally
    lists its sorted `disabled_threads` (a watch's thread flag is redundant with its entity flag — it
    never travels). Deterministic with no volatile fields: the same store always serializes to
    byte-identical output.
    """
    channels = []
    for r in sorted(store.list_channels(), key=lambda row: int(row["tg_id"])):
        entry: dict[str, Any] = {"tg_id": int(r["tg_id"])}
        if r["username"]:
            entry["username"] = str(r["username"])
        if r["title"]:
            entry["title"] = str(r["title"])
        if r["alias"]:
            entry["alias"] = str(r["alias"])
        disabled_topics = sorted(store.disabled_topic_ids(int(r["tg_id"])))
        if disabled_topics:   # absence means all enabled — an empty list is dead weight
            entry["disabled_topics"] = disabled_topics
        if int(r["disabled"]):   # v0.51 entity visibility gate — absent/false = visible
            entry["disabled"] = True
        channels.append(entry)

    subs = []
    for r in sorted(store.list_board_channels(), key=lambda row: str(row["alias"])):
        thread_num = None if r["thread_num"] is None else int(r["thread_num"])
        entry: dict[str, Any] = {"board": str(r["board"])}
        if thread_num is None:
            # series identity — the user's regex filter, verbatim (a '#' inside it is plain text)
            entry["subject_filter"] = str(r["subject_filter"])
        else:
            # watch — sentinel omitted; str(thread_num) IS the stored filter, a pure function
            entry["thread_num"] = thread_num
        entry["alias"] = str(r["alias"])   # NOT NULL by schema — every board row carries one
        if int(r["disabled"]):   # v0.51 entity visibility gate — absent/false = visible
            entry["disabled"] = True
        if thread_num is None:
            # filtered threads ride along whenever there are any (the series' own flag state is
            # irrelevant here — thread-level filtering applies even to a VISIBLE subscription);
            # sorted + present-only keeps the byte-determinism contract intact. WATCHES never list
            # them: their entity flag alone decides, so nothing redundant travels.
            filtered_threads = sorted(
                int(t["thread_num"])
                for t in store.list_board_threads(int(r["id"]))
                if int(t["disabled"])
            )
            if filtered_threads:
                entry["disabled_threads"] = filtered_threads
        subs.append(entry)

    return {
        "format": FORMAT_MARKER,
        "format_version": CURRENT_FORMAT_VERSION,
        "telegram": {"channels": channels},
        "boards": {"subscriptions": subs},
    }


def dumps_manifest(data: dict[str, Any]) -> str:
    """Canonical serialization — the ONE writer shape both surfaces must agree on.

    Dict insertion order is the file's key order (fixed by build_manifest), so equal manifests
    serialize to equal bytes. ensure_ascii=False keeps non-Latin metadata readable instead of
    \\uXXXX soup.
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
    scope = entry.get("subject_filter") or (f"thread #{int(entry['thread_num'])}" if entry.get("thread_num") is not None else "?")
    return f"board subscription '{entry.get('alias')}' ({entry.get('board')}/{scope})"


def _require_str(value: object, what: str) -> str:
    if not isinstance(value, str) or not value:
        raise ConfigError(f"{what} must be a non-empty string (found {value!r})")
    return value


def _optional_str(value: object, what: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ConfigError(f"{what} must be a string or absent/null (found {value!r})")
    return value


def _require_pos_int(value: object, what: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ConfigError(f"{what} must be a positive integer (found {value!r})")
    return int(value)


def _optional_bool(value: object, what: str) -> bool:
    """v0.51's filter flags: absent means visible (False); anything present must be a real JSON
    boolean — export only ever writes `true`, but hand-edited files may carry an explicit false."""
    if value is None:
        return False
    if not isinstance(value, bool):
        raise ConfigError(f"{what} must be a boolean or absent (found {value!r})")
    return value


def _thread_num_list(value: object, what: str) -> list[int]:
    """A `disabled_threads` list — positive integers, no duplicates; order is never enforced here
    (import materializes them sorted, exactly like export writes them)."""
    if not isinstance(value, list) or any(
        isinstance(t, bool) or not isinstance(t, int) or t <= 0 for t in value
    ):
        raise ConfigError(f"{what} must be a list of positive integers (found {value!r})")
    if len(set(value)) != len(value):
        raise ConfigError(f"{what} lists the same thread twice ({value!r})")
    return [int(t) for t in value]


def _section(data: dict[str, Any], provider: str, key: str) -> list[Any]:
    sec = data.get(provider)
    if not isinstance(sec, dict) or not isinstance(sec.get(key), list):
        raise ConfigError(f"manifest is missing its '{provider}'.'{key}' list")
    return sec[key]


def validate_manifest(data: dict[str, Any]) -> None:
    """Structural validation of a parsed manifest — no DB access; raises ConfigError on first defect.

    Only `tg_id` is required per telegram channel — every other field defaults when absent (absent
    username/title/alias = NULL; absent disabled_topics = all enabled). Board subscriptions require
    board + alias plus their identity fields: series carry subject_filter, watches carry thread_num
    (both spellings accepted — a hand-edited file carrying both must agree on the sentinel). Unknown
    extra keys are ignored; only format v2 is accepted, older/newer files name the re-export fix.
    """
    if data.get("format") != FORMAT_MARKER:
        raise ConfigError(
            f"not a tgdigest subs manifest — expected 'format': {FORMAT_MARKER!r} "
            f"(found {data.get('format')!r})"
        )
    version = data.get("format_version")
    if isinstance(version, bool) or not isinstance(version, int) or version != CURRENT_FORMAT_VERSION:
        raise ConfigError(
            f"manifest format_version {version!r} is not supported — this tgdigest writes and reads "
            f"format v{CURRENT_FORMAT_VERSION} only; re-export the file with `tgdigest export <path>`"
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
        if username is not None and username.startswith("@"):
            raise ConfigError(f"{label}: usernames are stored bare — drop the @ prefix (found {username!r})")
        _optional_str(ch.get("title"), f"{label}: title")
        alias = ch.get("alias")
        if alias is not None and not valid_alias(alias):
            raise ConfigError(
                f"{label}: invalid alias {alias!r} — tokens are [a-z0-9_], 2–40 chars (or absent for "
                "legacy tokenless rows)"
            )
        disabled = ch.get("disabled_topics", [])
        if not isinstance(disabled, list) or any(
            isinstance(t, bool) or not isinstance(t, int) or t <= 0 for t in disabled
        ):
            raise ConfigError(f"{label}: disabled_topics must be a list of positive integers (found {disabled!r})")
        if len(set(disabled)) != len(disabled):
            raise ConfigError(f"{label}: disabled_topics lists the same topic twice ({disabled!r})")
        _optional_bool(ch.get("disabled"), f"{label}: disabled")   # v0.51 entity visibility gate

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
    seen_pairs: dict[tuple[str, str], str] = {}   # (board, sentinel-or-filter) -> entry label
    for i, s in enumerate(_section(data, "boards", "subscriptions")):
        if not isinstance(s, dict):
            raise ConfigError(f"boards.subscriptions[{i}] must be an object")
        board = _require_str(s.get("board"), f"boards.subscriptions[{i}].board")
        if not _BOARD_CODE_RE.fullmatch(board):
            raise ConfigError(f"boards.subscriptions[{i}]: invalid board code {board!r} — boards are [a-z0-9_] tokens like 's', 'wrk'")
        thread_num = s.get("thread_num")
        subject_filter = s.get("subject_filter")
        if thread_num is not None:
            thread_num = _require_pos_int(thread_num, f"boards.subscriptions[{i}].thread_num")
            # watch sentinel invariant for hand-edited files carrying BOTH fields — export omits the
            # filter (it's str(thread_num), a pure function); drift means the entry no longer describes
            # a subscription shape this database could ever hold
            if subject_filter is not None and subject_filter != str(thread_num):
                raise ConfigError(
                    f"watch rows store their thread number as the filter sentinel — expected "
                    f"{str(thread_num)!r}, found {subject_filter!r}"
                )
        else:
            subject_filter = _require_str(subject_filter, f"boards.subscriptions[{i}].subject_filter")
        alias = _require_str(s.get("alias"), f"boards.subscriptions[{i}].alias")   # NOT NULL by schema
        if not valid_alias(alias):
            raise ConfigError(f"board subscription '{alias}': invalid token — [a-z0-9_], 2–40 chars")
        label = _entry_label("board", s)
        _optional_bool(s.get("disabled"), f"{label}: disabled")   # v0.51 entity visibility gate
        if "disabled_threads" in s:
            # thread-level filter state exists for SERIES only — a watch's single tracked thread has
            # no granularity below the subscription, so its flag rides on `disabled` alone
            if thread_num is not None:
                raise ConfigError(
                    f"{label}: disabled_threads belongs to series rows only — a watch's visibility "
                    "is decided by its 'disabled' flag alone"
                )
            _thread_num_list(s["disabled_threads"], f"{label}: disabled_threads")

        pair = (board, str(thread_num) if thread_num is not None else subject_filter)
        if alias in seen_aliases:
            raise ConfigError(f"manifest board token {alias!r} is claimed twice — by {seen_aliases[alias]} and by {label}")
        seen_aliases.setdefault(alias, label)
        if pair in seen_pairs:
            raise ConfigError(f"manifest lists the same subscription twice — {seen_pairs[pair]} and {label} ({board}/{pair[1]})")
        seen_pairs.setdefault(pair, label)


# --- apply (collision-checked, single transaction) ------------------------------------------------

def apply_manifest(store: Store, data: dict[str, Any]) -> tuple[int, int, int, int]:
    """Validate + collision-check + insert in ONE transaction; returns (tg_inserted, tg_skipped, bd_inserted, bd_skipped).

    Two phases, both complete before a single write lands:

    1. identity/collision pass — an entry whose entity already exists under its natural key is
       SKIPPED ("already stored", never patched); otherwise every token the manifest wants is checked
       against the target's reservations (telegram pool via `reserved_tokens` labels; board alias via
       the unique constraint, pair via find_board_channel with watch sentinels rebuilt from thread_num)
       and a DIFFERENT holder aborts everything rc-2 naming it. Same-entity existence short-circuits
       before collision checks, so a row never collides with its own reservations.
    2. write phase — plain INSERTs on one connection (no committing accessors involved), committed once
       at the end; any failure rolls the whole thing back, leaving zero residue. The timestamp columns
       are not part of the manifest: imported rows land with DB defaults (added_at = insert time,
       last_fetched_at NULL — "never fetched" until first sync on this machine).

    Board thread uniqueness needs no extra check: sentinel rebuilding makes two watches on one
    board+thread share a pair key, which the pair-uniqueness pass already rejects.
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
            bool(ch.get("disabled")),   # v0.51 entity visibility gate — absent = visible
        ))

    # --- phase 1b: boards -------------------------------------------------------------------------
    bd_plan: list[tuple] = []
    bd_skipped = 0
    for s in data["boards"]["subscriptions"]:
        board, alias = s["board"], s["alias"]
        thread_num = s.get("thread_num")
        subject_filter = s.get("subject_filter")
        if thread_num is not None and subject_filter is None:
            subject_filter = str(thread_num)   # sentinel rebuilt — a pure function of the watch number, never guessed from anything else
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
            board, subject_filter, thread_num, alias,
            bool(s.get("disabled")),   # v0.51 entity visibility gate — absent = visible
            sorted(int(t) for t in s.get("disabled_threads", [])) if thread_num is None else [],   # series-only placeholder carriers
        ))

    # --- phase 2: one transaction ------------------------------------------------------------------
    try:
        for tg_id, username, title, alias, disabled_topics, entity_disabled in tg_plan:
            conn.execute(
                "INSERT INTO channels (tg_id, username, title, alias, disabled) VALUES (?, ?, ?, ?, ?)",
                (tg_id, username, title, alias, 1 if entity_disabled else 0),   # added_at defaults to now; last_fetched_at stays NULL
            )
            for tid in disabled_topics:
                conn.execute(
                    "INSERT OR IGNORE INTO disabled_topics (tg_id, topic_id) VALUES (?, ?)",
                    (tg_id, tid),
                )
        for board, subject_filter, thread_num, alias, entity_disabled, disabled_threads in bd_plan:
            cur = conn.execute(
                "INSERT INTO board_channels (board, subject_filter, thread_num, alias, disabled) VALUES (?, ?, ?, ?, ?)",
                (board, subject_filter, thread_num, alias, 1 if entity_disabled else 0),
            )
            if disabled_threads:
                # The manifest's ONLY carrier for thread-level filter state: placeholder lifecycle
                # rows (empty subject, import-time OP stamp — the first sync's metadata refresh fills
                # both in place and its ON CONFLICT branch never touches `disabled`, so an imported
                # thread filter survives healing). INSERT OR IGNORE keeps a re-imported pair harmless.
                now_iso = dt.datetime.now(dt.timezone.utc).isoformat()
                for tn in disabled_threads:
                    conn.execute(
                        "INSERT OR IGNORE INTO board_threads (channel_id, thread_num, subject, created_ts, active, disabled) "
                        "VALUES (?, ?, '', ?, 1, 1)",
                        (cur.lastrowid, tn, now_iso),
                    )
        conn.commit()
    except Exception as exc:  # noqa: BLE001 — any write failure must leave zero residue, cleanly
        conn.rollback()
        raise ConfigError(f"import failed — nothing was written: {exc}") from exc

    return len(tg_plan), tg_skipped, len(bd_plan), bd_skipped