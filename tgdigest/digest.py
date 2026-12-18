"""LLM digest generation against an OpenAI-compatible local server (llama.cpp)."""

from __future__ import annotations

import datetime as dt
import re
import sys
from pathlib import Path

from .config import Settings
from .db import Store
from .periods import Period

SUMMARIZE_SYSTEM_PROMPT = """\
You are a news-digest assistant. You receive posts from one Telegram channel (usually in
chronological order), each formatted as:

[#<message_id> | <author>[ → #<replied message id>] | <YYYY-MM-DD HH:MM local>]
   (the author field may be absent; the `→ #id` part appears when the post replies to another)
<post text>

The author appears as `<name>(<telegram id>)` — a username, display name, or channel
title. In broadcast channels every post is written by the channel itself; do not treat
that repetition as multiple speakers. Rows without an author are legacy entries with no
attribution recorded. `→ #<id>` means this message is a direct reply to that message id:
use it to recognize continuations of one discussion (a question and its answers) even when
they sit apart in the stream; the replied-to post itself may not be included.

Write a concise Markdown digest for a reader who has not seen the channel and
wants to know what happened. Rules:
- Group related posts under short thematic headings (## heading) or as bullets;
  if the posts are unrelated one-liners, keep them as bullets grouped loosely by topic.
- When posts arrive in `--- Topic: ... ---` sections, the channel is a forum group with
  threaded discussions ("topics"/subchats): organize the digest around those threads —
  one heading per topic when there are several — and never blend unrelated topics into
  a single narrative. The "No topic" section holds posts that belong to no thread; cover
  them alongside whichever section fits best, or as their own short group. Sections are
  ordered chronologically by first post, and posts within each are chronological.
- Lead with the most important items; be factual — do not invent anything that is
  not in the posts.
- Reference message ids sparingly in parentheses like (#123) so readers can locate
  a post later; cite plain ids only — links to the original posts are added
  automatically afterwards, so never write URLs yourself.
- Never include a list of the posts: every post of the period is appended
  programmatically after your digest anyway. Your output is thematic
  headings and bullets only.
- Ignore pure advertising/noise beyond at most one summary line.
- Output only Markdown body text: no top-level title, no preamble."""


class DigestError(Exception):
    """Raised when the LLM call fails or returns nothing usable."""


_llm_clients: dict[str, object] = {}


def _llm_client(settings: Settings):
    url = settings.llm.base_url
    client = _llm_clients.get(url)
    if client is None:
        from openai import OpenAI

        client = OpenAI(
            base_url=url,
            api_key="tgdigest",  # local servers don't check it, but the SDK requires a value
            timeout=settings.llm.timeout_seconds,
        )
        _llm_clients[url] = client
    return client


def _chat(settings: Settings, system_prompt: str, user_content: str) -> str:
    client = _llm_client(settings)
    request: dict = {
        "model": settings.llm.model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content},
        ],
        "temperature": settings.llm.temperature,
    }
    # max_tokens <= 0 means unlimited: the request omits it and the server
    # generates until done. We never truncate responses on our side.
    if settings.llm.max_tokens > 0:
        request["max_tokens"] = settings.llm.max_tokens

    try:
        response = client.chat.completions.create(**request)  # type: ignore[union-attr]
    except Exception as exc:  # noqa: BLE001 — surface a helpful message instead of a traceback
        raise DigestError(
            f"LLM request failed ({type(exc).__name__}: {exc}) — is a llama.cpp server "
            f"running at {settings.llm.base_url}?"
        ) from exc

    choice = response.choices[0]
    if getattr(choice, "finish_reason", None) == "length":
        print(
            "warning: LLM response was cut off by the server (context/token limit) — "
            "raise your llama.cpp context size or lower [digest].fetch_limit",
            file=sys.stderr,
        )
    content = (choice.message.content or "").strip()
    if not content:
        raise DigestError("LLM returned an empty response")
    return content


def _format_date(iso: str) -> str:
    """Stored UTC ISO timestamp → local-time display string."""
    try:
        value = dt.datetime.fromisoformat(iso)
    except ValueError:
        return iso
    if value.tzinfo is None:
        value = value.replace(tzinfo=dt.timezone.utc)
    return value.astimezone().strftime("%Y-%m-%d %H:%M")


def author_label(user_row, sender_id: int | None) -> str | None:
    """Render a post's poster as `name(<tg id>)` — e.g. `durov(777000)` or `Ivan Petrov(123456)`.

    Shared by the prompt lines, the digest's posts tail and `view -M`, so every surface shows the
    same attribution. Priority: username > full name > channel/chat title; unresolved peers (fetch-time
    RPC failure leaves them uncached) land in the terminal `unknown(<id>)` fallback, while a NULL
    sender_id (legacy rows stamped before this feature) returns None and callers drop the author
    segment entirely. Deleted accounts simply keep whatever name Telegram returned — cached
    identities are stale by design (see Store.cache_senders). Channel senders get the same
    treatment as users; broadcast-channel repetition is a prompt concern, not a formatting one.
    """
    if sender_id is None:
        return None
    username = first_name = last_name = title = None
    if user_row is not None:
        username, first_name, last_name, title = user_row["username"], user_row["first_name"], user_row["last_name"], user_row["title"]
    name = username or " ".join(x for x in (first_name, last_name) if x).strip() or (title or "").strip()
    return f"{name}({sender_id})" if name else f"unknown({sender_id})"


def channel_sender_row(username: str | None, title: str | None) -> dict:
    """Pseudo users-cache row for the host chat itself — broadcast-channel posts and anonymous
    forum admins are authored by their own channel/chat. GetUsers cannot fetch channel peers, but
    no RPC is needed either: the identity already lives in `channels`. Same shape `author_label`
    reads from a cached row (username wins over title, exactly like any other sender)."""
    return {"username": username, "first_name": None, "last_name": None, "title": title}


def _row_sender_id(row):
    """posts.sender_id of a queried row, or None when the row shape predates the column."""
    return row["sender_id"] if "sender_id" in row.keys() else None


def _row_thread_id(row):
    """posts.thread_id of a queried row, or None when the row shape predates the column."""
    return row["thread_id"] if "thread_id" in row.keys() else None


def _row_reply_to(row):
    """posts.reply_to_msg_id of a queried row, or None when absent/not a reply.

    The target id is shown verbatim even when it isn't stored (orphans — replied-to post older
    than the fetch window); renderers decide whether to linkify it."""
    return row["reply_to_msg_id"] if "reply_to_msg_id" in row.keys() else None


def forum_sections(rows, topic_titles=None):
    """Ordered display sections for forum-shaped rows: [(label, rows), ...], or None.

    Shared by `view` and the summarizer prompt so both surfaces show the same structure. The
    NULL-thread bucket comes first (labeled `No topic` — those posts belong to no live topic but
    whole-channel listings must not drop them), then one section per topic ordered by its earliest
    message id, keeping the reading flow chronological like flat output. Labels are `<title> (#<tid>)`
    with titles from the cached topics table (pure-DB) and `#<tid>` when uncached/deleted — the same
    fallback convention as topic-scoped specs. Returns None when no row carries a thread stamp, so
    plain channels keep bit-for-bit flat output everywhere."""
    if not any(_row_thread_id(r) is not None for r in rows):
        return None
    general = [r for r in rows if _row_thread_id(r) is None]
    by_topic: dict[int, list] = {}
    for r in rows:
        tid = _row_thread_id(r)
        if tid is not None:
            by_topic.setdefault(int(tid), []).append(r)
    # rows arrive oldest-first (both source queries ORDER BY message_id), so each group's first
    # row sets its chronological sort key
    sections = [("No topic", general)] if general else []
    titles = topic_titles or {}
    for tid, grp in sorted(by_topic.items(), key=lambda kv: int(kv[1][0]["message_id"])):
        title = titles.get(tid)
        sections.append((f"{title} (#{tid})" if title else f"#{tid}", grp))
    return sections


def post_line(row, per_post_char_limit: int, senders=None) -> str:
    """One entry line: `[#id | author | timestamp]` (+ text). The author segment is omitted for
    legacy NULL-sender rows; unresolved stamped senders show `unknown(<id>)`. `senders` maps peer
    ids to users-cache rows (Store.sender_rows); pass None when attribution is unavailable."""
    text = (row["text"] or "").strip()
    if per_post_char_limit > 0 and len(text) > per_post_char_limit:
        text = text[:per_post_char_limit].rstrip() + " …[truncated]"
    parts = [f"#{row['message_id']}"]
    sid = _row_sender_id(row)
    label = author_label((senders or {}).get(sid), sid) if sid is not None else None
    if label:
        # reply attribution rides on the author segment (`author → #target`); legacy rows without
        # an author keep their bit-for-bit shape and drop it, same NULL-omission principle as sender_id
        reply = _row_reply_to(row)
        parts.append(f"{label} → #{reply}" if reply is not None else label)
    parts.append(_format_date(row["date"]))
    return f"[{' | '.join(parts)}]\n{text}"


def _posts_user_content(channel_label: str, rows, per_post_char_limit: int, senders=None, sections=None) -> str:
    """Prompt body. Flat (plain channel / single-topic run): `Channel:` header + chronological
    lines. Forum-shaped whole-channel runs pass `sections` from forum_sections() and get the same
    topic-grouped structure `view` prints — NULL bucket first, then topics by earliest post."""
    if not sections:
        header = f"Channel: {channel_label}\nPosts ({len(rows)}), chronological:\n\n"
        return header + "\n\n".join(post_line(r, per_post_char_limit, senders) for r in rows)
    header = (
        f"Channel: {channel_label}\nPosts ({len(rows)}), grouped by forum topic — sections below,"
        " each chronological (posts with no topic stamp first):\n\n"
    )
    blocks = [f"--- Topic: {label} ---\n" + "\n\n".join(post_line(r, per_post_char_limit, senders) for r in grp) for label, grp in sections]
    return header + "\n\n".join(blocks)


# Citations like (#123), [#123], or grouped "(#123, #456)" in LLM output. First alternative
# grabs whole parenthesized id groups (one or more ids); the second grabs single bracketed/
# parenthesized refs with a matching-pair check in _linkify_refs. Citations no longer gate any
# section — every period post is appended — they only earn anchor links when their target has
# an entry in this file's posts section (all in-period text ids do, by construction).
_REF_RE = re.compile(r"\((#\d+(?:\s*,\s*#\d+)*)\)|([\(\[])#(\d+)([\)\]])")


def _linkify_refs(body: str, valid_ids: set[int]) -> str:
    """Deterministically turn id citations into in-file anchor links.

    Links point at the post heading for that message (`### <id>` — a bare-digit heading
    slugs to exactly `#<id>` in every GFM renderer, so the fragment can't drift), and
    clicking a reference jumps to the post's text inside this same file: no external URLs,
    and username-less channels get clickable refs too. The caller passes the ids that have
    an entry in the appended posts section (every in-period text post), so every link is
    guaranteed to resolve; anything else (invented, out-of-period, media-only) stays
    verbatim-bare, even inside groups. Single re.sub pass, so generated links are never rescanned.
    """

    def link(mid: int) -> str:
        return f"[#{mid}](#{mid})" if mid in valid_ids else f"#{mid}"

    def repl(m: re.Match) -> str:
        group = m.group(1)
        if group:  # "(#123, #456)" — link every known id, keep the grouping punctuation
            ids = [int(tok.strip().lstrip("#")) for tok in group.split(",")]
            return "(" + ", ".join(link(i) for i in ids) + ")"
        open_d, close_d = m.group(2), m.group(4)
        if (open_d, close_d) not in (("(", ")"), ("[", "]")):  # mismatched junk like "(#1]"
            return m.group(0)
        mid = int(m.group(3))
        if mid not in valid_ids:
            return m.group(0)  # unknown id — keep the citation exactly as written
        linked = link(mid)
        # (#123) keeps its parentheses around the link; [#123] becomes the link itself.
        return f"({linked})" if open_d == "(" else linked

    return _REF_RE.sub(repl, body)


def _markdown_block(r, senders, linked_ids) -> str:
    """One `-M`-style post entry: bare `### <id>` heading (the anchor citations link to), an
    italic author·timestamp line — reply targets render as `→ #<target>`, linkified when the
    replied post is part of the same rendered set, bare otherwise; author omitted entirely for
    legacy NULL-sender rows — then the verbatim text. No truncation (per_post_char_limit is a
    prompt knob)."""
    mid = int(r["message_id"])
    sid = _row_sender_id(r)
    lab = author_label((senders or {}).get(sid), sid) if sid is not None else None
    reply = _row_reply_to(r)
    who = lab
    if lab and reply is not None:
        target = f"[#{reply}](#{reply})" if reply in linked_ids else f"#{reply}"
        who = f"{lab} → {target}"
    stamp = f"{who} · {_format_date(r['date'])}" if who else _format_date(r["date"])
    return f"### {mid}\n\n*{stamp}*\n\n{(r['text'] or '').strip()}"


def posts_markdown(rows, senders=None, sections=None) -> str:
    """Markdown rendering of post rows — the single renderer shared by `view -M` and the digest's
    appended posts section, so both surfaces are structurally identical.

    Flat (plain channel / topic-scoped): entries oldest-first. Forum-shaped whole-channel runs
    pass `sections` from forum_sections() and get H2 topic headings above their entries (NULL
    bucket first, topics by earliest post) — the same grouping the prompt uses. Reply-target
    anchors resolve against the rendered row set itself."""
    linked_ids = {int(r["message_id"]) for r in rows}
    if not sections:
        return "\n\n".join(_markdown_block(r, senders, linked_ids) for r in rows)
    parts = [f"## Topic: {lab}\n\n" + "\n\n".join(_markdown_block(r, senders, linked_ids) for r in grp) for lab, grp in sections]
    return "\n\n".join(parts)


def summarize_channel(
    settings: Settings,
    store: Store,
    tg_id: int,
    username: str | None,
    title: str | None,
    period: Period,
    *,
    thread_id: int | None = None,
    topic_title: str | None = None,
) -> Path | None:
    """Write a Markdown digest of one channel's posts within `period`.

    When `thread_id` is set the digest covers only that forum topic's posts (NULL-thread
    "general" posts stay out), and the file gains a `_t<topicid>` infix so two topics of the
    same channel never collide. Message ids are unique group-wide, so citation links resolve
    inside topic digests too.

    Whole-channel runs on forum-shaped data (stored posts carry thread stamps) send the prompt
    grouped by topic — NULL bucket first, then topics ordered by earliest post — and tell the
    model to keep threads distinct; plain channels get the flat chronological prompt unchanged.

    The file always ends with a `## Posts (<N>)` section: every text post of the period rendered
    in `view -M` shape (same shared renderer, same topic grouping), so citation anchors resolve
    against it and re-runs are deterministic — contents depend only on period + DB state, never
    on which ids the model cited. Returns the written path, or None when there was nothing to
    summarize.
    """
    label = f"@{username}" if username else f"tg{tg_id}"
    display_title = title or label
    topic_disp = (topic_title or f"#{thread_id}") if thread_id is not None else None
    scope_label = f"{display_title} / {topic_disp}" if topic_disp else display_title

    rows = store.posts_in_range(tg_id, period.start_utc.isoformat(), period.end_utc.isoformat(), thread_id=thread_id)
    if not rows:
        print(f"[{scope_label}] no posts in period ({period.description})")
        return None

    rows_with_text = [r for r in rows if (r["text"] or "").strip()]
    skipped_empty = len(rows) - len(rows_with_text)
    if not rows_with_text:
        print(f"[{scope_label}] {len(rows)} post(s) in period, none with text — nothing to summarize")
        return None

    # Resolve author identities once per run (pure-DB cache lookups; no network here). Unresolved
    # senders simply render unknown(<id>) in prompt lines and tail entries. Posts authored by
    # the host chat itself (broadcast channels, anonymous admins) get its stored identity instead —
    # fetch never sends that id to GetUsers, so it is absent from the users cache by design.
    sender_ids = {sid for r in rows if (sid := _row_sender_id(r)) is not None}
    senders = store.sender_rows(sender_ids) if sender_ids else {}
    if tg_id in sender_ids:
        senders[tg_id] = channel_sender_row(username, title)

    # Forum-shaped whole-channel runs group the prompt by topic stamp — the same structure `view`
    # prints (NULL bucket first, then topics ordered by earliest post). Titles come from the cached
    # topics table; uncached/deleted topics fall back to `#<tid>`. Topic-scoped runs stay flat, and
    # plain channels get sections=None → bit-for-bit unchanged output. Everything here is pure-DB.
    sections = None
    n_topics = 0
    if thread_id is None:
        titles = {int(t["topic_id"]): t["title"] for t in store.list_topics(tg_id)}
        sections = forum_sections(rows_with_text, titles)
        if sections:
            n_topics = len({int(_row_thread_id(r)) for r in rows_with_text if _row_thread_id(r) is not None})

    body = _chat(
        settings,
        SUMMARIZE_SYSTEM_PROMPT,
        _posts_user_content(scope_label, rows_with_text, settings.digest.per_post_char_limit, senders, sections),
    )
    # every in-period text post gets an entry in the appended posts section below, so each of its
    # heading is a guaranteed anchor target; out-of-period/invented/media-only refs stay bare
    body = _linkify_refs(body, {int(r["message_id"]) for r in rows_with_text})

    # -- write output file ------------------------------------------------------
    run_now = dt.datetime.now(dt.timezone.utc)
    out_dir = settings.paths.out_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    base = username or f"tg{tg_id}"
    path = out_dir / f"{base}{f'_t{thread_id}' if thread_id is not None else ''}_{period.label}.md"

    if username:
        channel_line = f"- Channel: [@{username}](https://t.me/{username}) (Telegram id {tg_id})"
    else:
        channel_line = f"- Channel: private chat, Telegram id {tg_id}"
    topic_line = f"- Topic: {topic_disp}\n" if thread_id is not None else ""
    # whole-channel forum runs say how many threads the digest covers (NULL-bucket posts aren't a topic)
    topics_line = f"- Topics in period: {n_topics}\n" if n_topics else ""

    header = (
        f"# {display_title} — digest\n\n"
        f"{channel_line}\n"
        + topic_line
        + topics_line
        + f"- Posts in period: {len(rows)} "
        f"(message ids {rows[0]['message_id']}–{rows[-1]['message_id']})"
        + (f", skipped {skipped_empty} without text" if skipped_empty else "")
        + f"\n- Period: {period.description} · times shown in {period.tz_label}\n"
        f"- Generated: {run_now:%Y-%m-%d %H:%M} UTC · model `{settings.llm.model}`\n\n---\n\n"
    )
    # The digest always ends with the full posts section for this period — the same markdown
    # rendering `view -M` prints (topic-grouped on forum-shaped whole-channel runs), so citations
    # resolve against it and re-runs are deterministic: file contents depend only on the period
    # and DB state, never on which ids the model happened to cite.
    posts_section = f"## Posts ({len(rows_with_text)})\n\n" + posts_markdown(rows_with_text, senders, sections)
    text = header + body.rstrip() + "\n\n---\n\n" + posts_section + "\n"
    path.write_text(text, encoding="utf-8")

    print(f"[{scope_label}] digest written to {path}")
    return path
