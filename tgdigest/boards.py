"""2ch board fetching via api2ch — thread-series subscriptions.

A subscription tracks one board plus a subject filter: every numbered thread whose title matches
the (case-insensitive) regex belongs to that ONE digest scope, so perекат roll-overs need no extra
machinery — a new matching thread number is simply discovered and adopted by the next sync, while
active older threads keep being polled past their watermarks. Threads that vanish from listings
freeze (stored history stays fully digestible but they are never polled again) and reactivate if
they ever reappear; freeze keys off LISTING MEMBERSHIP by thread number, not regex re-matching — a
tracked thread whose title drifts away from the filter keeps polling.

Contract notes (verified against api2ch 2.1 docs/source):

- `threads(board)` lists summaries; listings can repeat entries, so they are deduped by thread num.
- `thread(board, num)` returns one full numbered thread (op + replies) via `.posts`.
- `posts_after(board, thread, num)` has an INCLUSIVE cursor and the docs do not promise strict
  per-thread scoping ("board IDs greater than or equal to num"), so every returned post is
  attributed defensively by its parent_id — the owning numbered thread (opener: its own num) — and
  foreign posts are skipped. Re-delivered boundary posts dedupe on insert anyway.
- Dead/vanished threads surface as Api2chHTTPError(404) or upstream -31 ("missing post or absent
  thread via after"): warn-and-skip per thread; stored history always survives (rule-13 spirit).

No proxy is configured for boards: [telegram].proxy is Telegram-only traffic (rule 2), and the
api2ch client talks to public mirrors directly. api_id/api_hash do not exist here either — this is
the anonymous read API, so `login` has no board counterpart.
"""

from __future__ import annotations

import datetime as dt
import json
import re
import sys
from dataclasses import dataclass, field

from .aliases import username_alias, valid_alias
from .config import ConfigError
from .db import Store

# Board code as api2ch accepts it on the wire ([a-z0-9_]+); specs are normalized to lowercase.
_BOARD_RE = re.compile(r"[a-z0-9_]+")

@dataclass
class BoardSyncResult:
    """Outcome of one sync pass over a board subscription (initial or catch-up — same code path)."""

    channel_id: int
    board: str
    subject_filter: str
    alias: str
    matched_threads: int = 0                            # distinct matching numbered threads in this listing
    adopted_threads: list[int] = field(default_factory=list)  # lifecycle rows created this pass (previously untracked matches), ascending
    deactivated: list[int] = field(default_factory=list)      # tracked threads absent from the listing → frozen history, ascending
    reactivated: list[int] = field(default_factory=list)      # previously-frozen threads seen back in the listing → polling resumes, ascending
    new_posts: int = 0


def parse_board_spec(spec: object) -> tuple[str, str]:
    """Split a `-c` board spec into (board_code, subject_filter).

    Form is BOARD/SUBJECT-FILTER — e.g. `s/GNULinux thread`. The split happens at the FIRST "/", so
    titles containing slashes survive intact; everything after it becomes the filter, stored as-is
    apart from surrounding whitespace (no case folding, no sanitizing — the regex content is the
    user's verbatim). Garbage inputs are clean ConfigErrors (exit 2) before any network or storage
    work: missing separator, empty parts, illegal board code, or a filter that does not compile
    as a regex. A "#" anywhere is ordinary regex text — there is no per-thread anchoring syntax at
    all; matching threads are adopted automatically, which is the whole point of series specs.
    """
    s = str(spec).strip()
    if "/" not in s:
        raise ConfigError(
            f"invalid board spec {spec!r} — expected BOARD/SUBJECT-FILTER, e.g. 's/GNULinux thread'"
        )
    board, _, subject = s.partition("/")
    board = board.strip().lower()
    subject = subject.strip()
    if not board or not subject:
        raise ConfigError(
            f"invalid board spec {spec!r} — both BOARD and SUBJECT-FILTER must be non-empty "
            "(e.g. 's/GNULinux thread')"
        )
    if not _BOARD_RE.fullmatch(board):
        raise ConfigError(
            f"invalid board code {board!r} in spec {spec!r} — boards are [a-z0-9_] tokens "
            "like 's', 'wrk' or 'ai'"
        )
    try:
        re.compile(subject)  # syntax check only; sync-time compiles add re.IGNORECASE
    except re.error as exc:
        raise ConfigError(f"subject filter in {spec!r} is not a valid regex ({exc})") from None
    return board, subject


def validate_board_code(spec: object) -> str:
    """Bare board-code check for surfaces that take only the code (`board list --board`).

    Same normalization and validation as parse_board_spec's board slot — trim, lowercase, reject
    anything outside [a-z0-9_]+ with a clean ConfigError (exit 2) BEFORE any network work."""
    code = str(spec or "").strip().lower()
    if not _BOARD_RE.fullmatch(code):
        raise ConfigError(
            f"invalid board code {spec!r} — boards are [a-z0-9_] tokens like 's', 'wrk' or 'ai'"
        )
    return code


def thread_url(board: str, thread_num: int) -> str:
    """Browser URL of one numbered thread — derived locally via api2ch's link model, never fetched.

    Display-time only and deliberately NOT stored: the URL is a pure function of board + thread num
    over the library's mirror base, so a derived copy can never go stale and listings work for
    threads that were never fetched (or even listed)."""
    from api2ch.links import ThreadLink  # lazy per repo convention

    return ThreadLink(board, int(thread_num)).url()


def _reserved_aliases(store: Store) -> set[str]:
    """Tokens a new board alias must not squat on.

    Stored channel aliases plus the canonical lowercase form of every stored username (rule-15
    reservation — an alias equal to a handle would be shadowed by it in spec resolution) and all
    existing board aliases. Cross-provider uniqueness is enforced HERE in code because no DB index
    can span two tables; topic aliases are per-channel-scoped and never collide with these tokens.
    """
    taken: set[str] = set()
    for r in store.list_channels():
        if r["alias"]:
            taken.add(str(r["alias"]).lower())
        u = username_alias(r["username"])
        if u:
            taken.add(u)
    for b in store.list_board_channels():
        if b["alias"]:
            taken.add(str(b["alias"]).lower())
    return taken


def board_slug(board: str, subject_filter: str, taken: set[str]) -> str:
    """Deterministic alias for a new subscription: '<board>_<sanitized-filter>'.

    Sanitizing lowercases and maps every run of non-alphanumerics to '_', trimming the edges;
    filters with no ASCII alphanumerics (common — Russian thread titles) fall back to
    '<board>_series'. The result satisfies the shared ALIAS_RE shape, stays within 40 chars and is
    unique against `taken`, which grows as aliases are accepted within one run; collisions get
    numeric suffixes (_2, _3 …) in deterministic order. Like the Telegram fill pass, titles reserve
    nothing beyond their sanitized form.
    """
    core = re.sub(r"[^a-z0-9]+", "_", subject_filter.lower()).strip("_")
    base = f"{board}_{core}" if core else f"{board}_series"
    cand = base[:40].rstrip("_")
    if not valid_alias(cand):  # practically unreachable (board prefix guarantees the shape)
        raise ConfigError(
            f"could not derive a usable alias for {board}/{subject_filter!r} — use a filter with "
            "some ASCII letters/digits, or a board code of at least two characters"
        )
    n = 2
    while cand in taken:
        suffix = f"_{n}"
        cand = base[: 40 - len(suffix)] + suffix
        n += 1
    return cand


def create_board_client():
    """Construct the api2ch async client. Import kept lazy per repo convention; no credentials and
    no proxy — board traffic is public and [telegram].proxy never applies to other providers."""
    from api2ch import Api2chAsync  # lazy heavy dep

    return Api2chAsync()


def _iso_utc(epoch: int) -> str:
    """ISO-8601 UTC of an epoch timestamp — the same storage shape as Telegram's _iso_utc."""
    return dt.datetime.fromtimestamp(int(epoch), tz=dt.timezone.utc).isoformat()


def _summary_meta(summary) -> tuple[str, str]:
    """(subject, OP-time ISO-UTC) from a live listing summary — cached verbatim into board_threads.

    ThreadSummary.timestamp is the thread's creation epoch; an empty subject falls through to
    adopt_board_thread's COALESCE guard (a blank title in one pass never erases an already-cached
    name). Duck-typed getattr keeps fake clients honest without a protocol class.
    """
    subject = str(getattr(summary, "subject", "") or "")
    ts = getattr(summary, "timestamp", None)
    created = _iso_utc(ts) if ts is not None else dt.datetime.now(dt.timezone.utc).isoformat()
    return subject, created


def _post_items(posts, expected_owner: int) -> list[tuple[int, int, str, str, str | None]]:
    """Shape api2ch Post objects into board_posts insert tuples for ONE numbered thread.

    Attribution is uniform across both fetch paths: a post contributes only when its parent_id —
    the owning thread number (opener: its own num; reply: the root it belongs to) — equals
    `expected_owner`, so full-thread fetches and after-polls that leaked beyond their scope store
    exactly the queried thread's posts. text is the plain body ('' for file-only posts: stored and
    counted, never prompted — rule 7's board analog); raw_json keeps a best-effort model dump like
    Telegram's _raw_json (None when serialization fails).
    """
    items: list[tuple[int, int, str, str, str | None]] = []
    for p in posts or []:
        if int(p.parent_id) != expected_owner:  # defensive attribution; foreign/stray posts skipped
            continue
        try:
            raw = json.dumps(p.model_dump(mode="json"), default=str, ensure_ascii=False)
        except Exception:  # noqa: BLE001 — raw payload is best-effort
            raw = None
        items.append((expected_owner, int(p.num), _iso_utc(p.timestamp), p.body_text or "", raw))
    return items


def _is_dead_thread(exc: BaseException) -> bool:
    """True for the SDK's 'this thread no longer exists' signals.

    HTTP 404 on the static res/ route (missing board/thread JSON) and upstream -31 (missing post or
    absent thread via after) both mean the numbered thread is gone; -3 is accepted too even though
    our routes never hit it, so a future SDK change cannot turn a dead thread into a hard failure.
    Anything else propagates — silent tolerance is reserved for genuine absence, not for transport
    or validation problems the user must see.
    """
    from api2ch import Api2chHTTPError, Api2chUpstreamError  # lazy per convention

    if isinstance(exc, Api2chHTTPError):
        return exc.code == 404
    if isinstance(exc, Api2chUpstreamError):
        return getattr(exc, "code", None) in (-3, -31)
    return False


async def sync_board(client, store: Store, row) -> BoardSyncResult:
    """One lifecycle-aware catch-up / initial-sync pass over a stored subscription.

    Listing membership decides everything — listed ⇒ active:

    1. list the board and collect every numbered thread's summary, deduped by num (listings can
       repeat entries); the subset whose subject matches the regex is what gets adopted;
    2. adopt every MATCHING thread not yet tracked as ACTIVE with a full `thread()` fetch — all of
       its available posts — caching listing metadata (subject + OP time) into board_threads;
       vanished threads warn-and-skip so one dead rollover cannot sink the run, and get no lifecycle
       row at all (there is nothing to freeze later);
    3. tracked threads still in the listing stay active: cached subject/OP time refresh from their
       summary (a reappearing frozen thread is reactivated here), then poll via
       `posts_after(board, thread, watermark)` — the stored watermark is passed AS-IS: the cursor is
       inclusive and INSERT OR IGNORE dedupes any re-delivered boundary post; foreign-owner posts
       are skipped by _post_items' attribution rule. A tracked thread without a watermark (empty or
       all-foreign first fetch) gets a full-thread top-up instead of an impossible poll. Freeze keys
       off listing MEMBERSHIP by number, not regex re-matching: a tracked thread whose title drifts
       away from the filter is still polled;
    4. tracked threads ABSENT from the listing are deactivated — frozen: never polled again (zero
       network work for them on later passes), stored history stays fully digestible;
    5. stamp last_fetched_at even when nothing new arrived — same freshness contract as Telegram.

    A failure of the listing itself propagates to the caller (per-subscription ERROR line and, for
    subscribe, a rollback); per-thread failures are tolerated inside the pass. Note that a
    successful but EMPTY listing freezes everything it tracks — membership absence is the only
    freeze signal, which is exactly what listed ⇒ active promises.
    """
    board = str(row["board"])
    cid = int(row["id"])
    subject_filter = str(row["subject_filter"])
    pattern = re.compile(subject_filter, re.IGNORECASE)  # validated at parse/insert time

    listing = await client.threads(board)
    summaries: dict[int, object] = {}  # {thread_num: first-seen summary} — dedupes repeated entries by construction
    matched: set[int] = set()
    for summary in getattr(listing, "threads", None) or []:
        num = int(summary.num)
        if num not in summaries:
            summaries[num] = summary
        if pattern.search(str(getattr(summary, "subject", "") or "")):
            matched.add(num)

    tracked = store.board_thread_watermarks(cid)  # {thread_num: MAX(post_num)} — pure derivation from posts
    lifecycle = {int(r["thread_num"]): r for r in store.list_board_threads(cid)}  # includes inactive; pass-start snapshot

    adopted: list[int] = []
    deactivated: list[int] = []
    reactivated: list[int] = []
    new_posts = 0

    # -- adopt every matching thread not yet tracked, ascending (deterministic output) --------
    for num in sorted(matched - set(lifecycle)):
        try:
            resp = await client.thread(board, num)
        except Exception as exc:  # noqa: BLE001 — dead threads are tolerated, everything else surfaces
            if _is_dead_thread(exc):
                print(
                    f"warning: thread #{num} on board {board} is gone ({exc}) — skipped; "
                    "no lifecycle row stored",
                    file=sys.stderr,
                    flush=True,
                )
                continue
            raise
        new_posts += store.add_board_posts(cid, _post_items(resp.posts, num))
        subject, created = _summary_meta(summaries[num])
        store.adopt_board_thread(cid, num, subject, created)  # active=1: listed ⇒ polled from now on
        adopted.append(num)

    # -- lifecycle bookkeeping + polling for the threads we already track ----------------------
    for tnum in sorted(lifecycle):
        summary = summaries.get(tnum)
        if summary is None:
            # vanished from the listing → freeze. History stays digestible; never polled again.
            if int(lifecycle[tnum]["active"]):
                store.set_board_thread_active(cid, tnum, False)
                deactivated.append(tnum)
            continue

        subject, created = _summary_meta(summary)
        was_inactive = not int(lifecycle[tnum]["active"])
        store.adopt_board_thread(cid, tnum, subject, created)  # refresh metadata; ensures active (reactivation)
        if was_inactive:
            reactivated.append(tnum)

        wm = tracked.get(tnum)
        try:
            if wm is None:
                # no stored posts yet — a poll would be meaningless; top up with a full fetch instead
                resp = await client.thread(board, tnum)
                items = _post_items(resp.posts, tnum)
            else:
                resp = await client.posts_after(board, tnum, wm)
                items = _post_items(resp.posts, tnum)
        except Exception as exc:  # noqa: BLE001 — same tolerance as adoption
            if _is_dead_thread(exc):
                print(
                    f"warning: thread #{tnum} on board {board} is gone ({exc}) — polling skipped; "
                    "stored history kept",
                    file=sys.stderr,
                    flush=True,
                )
                continue
            raise
        if items:
            new_posts += store.add_board_posts(cid, items)

    store.touch_board_fetched(cid, dt.datetime.now(dt.timezone.utc).isoformat())
    return BoardSyncResult(
        channel_id=cid, board=board, subject_filter=subject_filter, alias=str(row["alias"]),
        matched_threads=len(matched), adopted_threads=adopted, new_posts=new_posts,
        deactivated=deactivated, reactivated=reactivated,
    )


async def subscribe_boards(client, store: Store, specs: list[str]) -> tuple[list[BoardSyncResult], int]:
    """Add thread-series subscriptions and run their first sync pass.

    Every spec is parsed — and its regex validated — before ANY storage or network work: one bad
    spec subscribes nothing at all, mirroring channels --remove's validate-all-first atomicity.
    Re-subscribing an existing (board, filter) pair is idempotent: the stored alias is reported and
    no fetch happens for it. A sync failure rolls its subscription back so `subscribe` stays a
    working retry path; per-spec failures print ERROR lines and continue with the others. Zero
    matches still STORE the subscription plus a stderr warning — later syncs adopt new numbered
    threads automatically, which is exactly what the rollover model promises.
    """
    parsed = [parse_board_spec(s) for s in specs]  # ConfigError → exit 2 before any work

    results: list[BoardSyncResult] = []
    failures = 0
    taken = _reserved_aliases(store)
    seen: set[tuple[str, str]] = set()
    for board, subject in parsed:
        if (board, subject) in seen:
            continue  # duplicate spec within one run — first occurrence wins (like _run_targets)
        seen.add((board, subject))

        existing = store.find_board_channel(board, subject)
        if existing is not None:
            print(
                f"  {board}/{subject} already subscribed as {existing['alias']} — skipping", flush=True
            )
            continue

        alias = board_slug(board, subject, taken)
        taken.add(alias)  # same-run uniqueness, like the fill pass's accepted-aliases rule
        cid = store.add_board_subscription(board, subject, alias)
        print(f"Subscribing {board}/{subject} ...", flush=True)
        try:
            row = store.find_board_channel(board, subject)
            result = await sync_board(client, store, row)
        except Exception as exc:  # noqa: BLE001 — one bad subscription cannot abort the run
            failures += 1
            store.remove_board_channel(cid)  # roll back: a failed first pass must stay retryable
            print(f"ERROR subscribing {board}/{subject}: {exc} (nothing stored)", file=sys.stderr, flush=True)
            continue

        if result.matched_threads == 0:
            print(
                f"warning: no threads match '{subject}' on board {board} yet — subscription stored; "
                "later syncs adopt new numbered threads",
                file=sys.stderr,
                flush=True,
            )
        print(
            f"  {alias}: adopted {len(result.adopted_threads)} thread(s), +{result.new_posts} post(s)",
            flush=True,
        )
        results.append(result)
    return results, failures
