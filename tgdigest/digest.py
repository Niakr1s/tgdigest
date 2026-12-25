"""LLM digest generation against an OpenAI-compatible local server (llama.cpp)."""

from __future__ import annotations

import datetime as dt
import re
import sys
from pathlib import Path

from .boards import DEFAULT_BOARD_PROVIDER
from .config import ConfigError, Settings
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
- Give each heading or bullet real substance, not just a label: state what actually
  happened in the posts it covers — key facts, claims and decisions, naming people when
  that matters — so a reader gets the gist without opening any citation. Keep each point
  tight (a sentence or two); the full posts are appended below anyway.
- Reference message ids sparingly in parentheses like (#123) so readers can locate
  a post later; cite plain ids only — never write URLs yourself. Anchor links are
  added to your citations programmatically afterwards, and every cited id has its
  own `### <id>` heading in the posts section appended after your digest.
- Never include a list of the posts: every post of the period is appended
  programmatically after your digest anyway. Your output is thematic
  headings and bullets only.
- Ignore pure advertising/noise beyond at most one summary line.
- Output only Markdown body text: no top-level title, no preamble."""


BOARD_SUMMARIZE_SYSTEM_PROMPT = """\
You are a news-digest assistant. You receive posts from one 2ch board thread series — a numbered
discussion whose threads roll over into new ones as they age, so the stream may span several
consecutive numbered threads. It is ONE continuing conversation, not separate topics: follow it
chronologically and never treat a rollover as a change of subject. Each post is formatted as:

[#<post_id> | <YYYY-MM-DD HH:MM local>]
<post text>

2ch does not expose reliable authorship — names are obscured and the same signature can belong to
different users — so posts carry no author field; never invent, infer or attribute speakers. Post
ids are board-wide numbers unique across the series.

Write a concise Markdown digest for a reader who has not seen the thread series and wants to know
what happened. Rules:
- The posts arrive grouped into per-thread sections because a series rolls over into new numbered
  threads; follow the conversation across them in order, but keep each thread's discussion
  recognizable — never merge exchanges from two different threads into one point.
- Group related posts under short thematic headings (## heading) or as bullets;
  if the posts are unrelated one-liners, keep them as bullets grouped loosely by topic.
- Lead with the most important items; be factual — do not invent anything that is
  not in the posts.
- Give each heading or bullet real substance, not just a label: state what actually
  happened in the posts it covers — key facts, claims and decisions, naming people when
  that matters — so a reader gets the gist without opening any citation. Keep each point
  tight (a sentence or two); the full posts are appended below anyway.
- Reference message ids sparingly in parentheses like (#123) so readers can locate
  a post later; cite plain ids only — never write URLs yourself. Anchor links are
  added to your citations programmatically afterwards, and every cited id has its
  own `### <id>` heading in the posts section appended after your digest.
- Never include a list of the posts: every post of the period is appended
  programmatically after your digest anyway. Your output is thematic
  headings and bullets only.
- Ignore pure advertising/noise beyond at most one summary line.
- Output only Markdown body text: no top-level title, no preamble."""


def _language_rule(language: str, subject: str = "channel's") -> str:
    """The language directive appended to every summarizer system prompt (telegram + boards).

    `"auto"` (the default, `[digest].language`) tells the model to match the majority language of
    the posts — explicit beats hoping, and it holds for mixed-language streams too; an explicit
    natural-language name (`"russian"`, ...) asks for a translation into it. The stored value is
    untouched — only the embedded form is capitalized so `russian` reads as `Russian` mid-sentence.
    `subject` names what the posts came from in the auto rule ("channel's" / "thread series'");
    the default keeps the Telegram wording byte-identical to before boards existed.
    """
    lang = language.strip() or "auto"
    if lang.lower() == "auto":
        return ("- Write in the same language as the majority of the posts above — match the "
                f"{subject} dominant language, headings and bullets included.")
    name = lang[:1].upper() + lang[1:]
    return (f"- Write the entire digest in {name}, translated from the posts — headings and "
            "bullets included; proper nouns may stay original where no established translation exists.")


def _tts_variant(base: str, *, kind: str) -> str:
    """The --tts form of a summarizer prompt: spoken plain prose only — no header, no posts
    section, no headings/bullets/ids/citations/URLs/markdown (none of it reads aloud). Derived
    from the full-digest base by swapping the intro, grouping, substance, citation and output
    bullets; a missing pattern means the base prompt drifted and the swap would silently leave
    a stale promise in place."""
    if kind == "telegram":
        intro_old = ("Write a concise Markdown digest for a reader who has not seen the channel and\n"
                     "wants to know what happened. Rules:")
        intro_new = ("Write a spoken narration for a listener who has not seen the channel and\n"
                     "wants to know what happened. Output plain prose paragraphs only — no headings,\n"
                     "bullets, lists, markdown, message ids, citations, links or URLs. Use short,\n"
                     "complete sentences that read naturally aloud; paraphrase the posts, never quote\n"
                     "them verbatim. Rules:")
        group_old = ("- When posts arrive in `--- Topic: ... ---` sections, the channel is a forum group with\n"
                     "  threaded discussions (\"topics\"/subchats): organize the digest around those threads —\n"
                     "  one heading per topic when there are several — and never blend unrelated topics into\n"
                     "  a single narrative. The \"No topic\" section holds posts that belong to no thread; cover\n"
                     "  them alongside whichever section fits best, or as their own short group. Sections are\n"
                     "  ordered chronologically by first post, and posts within each are chronological.")
        group_new = ("- When posts arrive in `--- Topic: ... ---` sections, the channel is a forum group with\n"
                     "  threaded discussions (\"topics\"/subchats): narrate each topic in turn, in the order\n"
                     "  given, and never blend unrelated topics into one passage. The \"No topic\" section\n"
                     "  holds posts that belong to no thread; cover them alongside whichever topic fits\n"
                     "  best, or as their own passage.")
    else:
        intro_old = ("Write a concise Markdown digest for a reader who has not seen the thread series and wants to know\n"
                     "what happened. Rules:")
        intro_new = ("Write a spoken narration for a listener who has not seen the thread series and\n"
                     "wants to know what happened. Output plain prose paragraphs only — no headings,\n"
                     "bullets, lists, markdown, post ids, citations, links or URLs. Use short, complete\n"
                     "sentences that read naturally aloud; paraphrase the posts, never quote them\n"
                     "verbatim. Rules:")
        group_old = ("- The posts arrive grouped into per-thread sections because a series rolls over into new numbered\n"
                     "  threads; follow the conversation across them in order, but keep each thread's discussion\n"
                     "  recognizable — never merge exchanges from two different threads into one point.")
        group_new = ("- The posts arrive grouped into per-thread sections because a series rolls over into new numbered\n"
                     "  threads; narrate the conversation across them in order, keeping each thread's discussion\n"
                     "  recognizable — never merge exchanges from two different threads into one passage.")
    pairs = [
        (intro_old, intro_new),
        (group_old, group_new),
        ("the full posts are appended below anyway.",
         "no posts section is appended — the narration itself must carry the facts."),
        ("- Reference message ids sparingly in parentheses like (#123) so readers can locate\n"
         "  a post later; cite plain ids only — never write URLs yourself. Anchor links are\n"
         "  added to your citations programmatically afterwards, and every cited id has its\n"
         "  own `### <id>` heading in the posts section appended after your digest.",
         "- Do NOT cite message ids with (#123), write links or URLs — no posts section will be\n"
         "  appended, and ids do not read aloud. Paraphrase the facts in plain sentences instead."),
        ("- Never include a list of the posts: every post of the period is appended\n"
         "  programmatically after your digest anyway.",
         "- Never include a list of the posts: no posts section is appended."),
        ("- Output only Markdown body text: no top-level title, no preamble.",
         "- Open with one short spoken lead-in sentence naming the window and the source explicitly\n"
         "  — the channel name or thread/series, from the Window/Channel/Thread series lines above\n"
         "  (do not only say 'for the last hour' — always name where it is from), e.g. a 'news for\n"
         "  the last hour' style opener — then narrate. Output only plain prose paragraphs,\n"
         "  separated by blank lines: no top-level title, no preamble beyond that lead-in, no\n"
         "  markdown, no headings or bullets."),
    ]
    text = base
    for old, new in pairs:
        if old not in text:
            raise RuntimeError(f"tts prompt template drifted — expected bullet not found: {old[:60]!r}")
        text = text.replace(old, new)
    return text


def _summarize_system_prompt(language: str, *, tts: bool = False) -> str:
    """The Telegram summarizer system prompt with its final rule pinned to the output language."""
    base = SUMMARIZE_SYSTEM_PROMPT if not tts else _tts_variant(SUMMARIZE_SYSTEM_PROMPT, kind="telegram")
    return base + "\n" + _language_rule(language)


def _board_summarize_system_prompt(language: str, *, tts: bool = False) -> str:
    """The board (2ch thread series) variant — same writing/substance/citation rules, no-author
    data shape instead of channel authors and forum topics."""
    base = BOARD_SUMMARIZE_SYSTEM_PROMPT if not tts else _tts_variant(BOARD_SUMMARIZE_SYSTEM_PROMPT, kind="board")
    return base + "\n" + _language_rule(language, subject="thread series'")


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
    than the fetch window)."""
    return row["reply_to_msg_id"] if "reply_to_msg_id" in row.keys() else None


def _display_reply(row):
    """The reply target to *show* for a row, or None.

    Forum thread roots chain to their own topic (`reply_to_msg_id == thread_id` — that link is how
    topics get resolved, not a real post-to-post reply), so those render as ordinary posts with no
    arrow. Real replies (including orphans whose target isn't stored) always show `→ #<target>`."""
    reply = _row_reply_to(row)
    if reply is None:
        return None
    thread = _row_thread_id(row)
    return None if thread is not None and int(reply) == int(thread) else reply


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


def _collapse_blank_lines(text: str) -> str:
    """Remove empty and whitespace-only lines inside one message body.

    Telegram messages carry blank-line spacing between their own paragraphs; every surface that
    renders a post (`post_line` for the prompt/plain view, `_markdown_block` for `-M`/digest tails)
    passes text through here so each message stays visually one block. Line structure is preserved —
    only fully empty lines drop. Structural separators *between* posts are added by callers and
    unaffected; storage keeps the original text verbatim (this is render-time only).
    """
    return "\n".join(line for line in text.split("\n") if line.strip())


# Bare `#<id>` message mentions, guarded so URL fragments (`page#123`, t.me/c/… links) and
# id-glued words stay untouched: the lookbehind refuses a match when the token is preceded by
# alphanumerics, underscore, `#` or `/`. The bracket alternative catches exact `[#42]` citations
# (the model's own ref style) so they collapse into one clean link instead of nesting brackets;
# grouped citations like `(#3, #4)` simply link per token. Single sub pass — generated links are
# never rescanned.
_MD_MENTION_RE = re.compile(r"\[#(\d+)\]|(?<![0-9A-Za-z_/#])#(\d+)")


def _md_links(text: str) -> str:
    """Linkify bare `#<id>` mentions for markdown surfaces (rule 9).

    Every mention becomes a clickable in-file anchor `[#42](#42)` that jumps to the post's own
    `### 42` heading; bracket-form refs `[#42]` become exactly that, without nested brackets.
    Ungated by design: invented/out-of-period refs become inert links rather than staying bare —
    resolution depends on the reader's viewer (local previews slug numeric headings plainly;
    GitHub rewrites them, so anchors there won't jump). Render-time only: prompts and plain view
    never see link syntax, storage is untouched. No external URLs are ever generated.
    """
    return _MD_MENTION_RE.sub(lambda m: f"[#{m.group(1) or m.group(2)}](#{m.group(1) or m.group(2)})", text)


# 2ch plain text writes reply references as `>><post id>`; markdown surfaces wrap them into
# clickable anchors just like Telegram replies — `>>[#123](#123)`. One combined single pass with
# the mention alternatives above: a second pass over already-generated links would re-linkify
# inside their brackets and nest (`[#..`), which is exactly what the bracket-collapse rule forbids,
# so both token forms must share one sub. Boards opt in via posts_markdown's linkify hook;
# Telegram surfaces never carry >> refs and keep _md_links byte-identical.
_BOARD_MD_LINK_RE = re.compile(r">>(\d+)|" + _MD_MENTION_RE.pattern)


def _board_md_links(text: str) -> str:
    """Board markdown-surface linkification (rule 9's board analog): `>><id>` reply refs become
    `>>[#<id>](#<id>)` anchors pointing at that post's own `### <id>` heading; mention forms behave
    exactly like `_md_links`. Orphan/out-of-period refs stay inert by design — resolution is
    viewer-dependent. Render-time only: prompts, plain view and storage never see link syntax."""

    def repl(m):
        if m.group(1) is not None:
            return f">>[#{m.group(1)}](#{m.group(1)})"
        num = m.group(2) or m.group(3)
        return f"[#{num}](#{num})"

    return _BOARD_MD_LINK_RE.sub(repl, text)


def post_line(row, per_post_char_limit: int, senders=None) -> str:
    """One entry line: `[#id | author | timestamp]` (+ text). The author segment is omitted for
    legacy NULL-sender rows; unresolved stamped senders show `unknown(<id>)`. `senders` maps peer
    ids to users-cache rows (Store.sender_rows); pass None when attribution is unavailable."""
    # collapse interior blank lines first so truncation counts visible content, not paragraph gaps
    text = _collapse_blank_lines(row["text"] or "").strip()
    if per_post_char_limit > 0 and len(text) > per_post_char_limit:
        text = text[:per_post_char_limit].rstrip() + " …[truncated]"
    parts = [f"#{row['message_id']}"]
    sid = _row_sender_id(row)
    label = author_label((senders or {}).get(sid), sid) if sid is not None else None
    if label:
        # reply attribution rides on the author segment (`author → #target`); topic-root chains are
        # hidden (_display_reply), and legacy rows without an author keep their bit-for-bit shape,
        # same NULL-omission principle as sender_id
        reply = _display_reply(row)
        parts.append(f"{label} → #{reply}" if reply is not None else label)
    parts.append(_format_date(row["date"]))
    return f"[{' | '.join(parts)}]\n{text}"


def _posts_user_content(channel_label: str, rows, per_post_char_limit: int, senders=None, sections=None, window: str | None = None, context=None) -> str:
    """Prompt body. Flat (plain channel / single-topic run): `Channel:` header + chronological
    lines. Forum-shaped whole-channel runs pass `sections` from forum_sections() and get the same
    topic-grouped structure `view` prints — NULL bucket first, then topics by earliest post.
    `window` (the period description, --tts only) adds a `Window:` line so the spoken lead-in
    can name the time window; non-tts prompts keep their header byte-identical. `context` (the
    last pre-window text posts) is prepended as a clearly-marked background section the model
    must use only to understand replies — never summarize or cite it (quote briefly, in full
    mode, when an in-window post replies to one; paraphrase in --tts)."""
    prefix = ""
    if context:
        prefix = ("Context (posts before the window — background only: use them to understand replies "
                  "and references, do not summarize or cite them; quote briefly when an in-window post "
                  "replies to one):\n\n"
                  + "\n\n".join(post_line(r, per_post_char_limit, senders) for r in context) + "\n\n")
    if not sections:
        header = f"Channel: {channel_label}\nPosts ({len(rows)}), chronological:\n\n"
        if window:
            header = f"Window: {window}\n" + header
        return prefix + header + "\n\n".join(post_line(r, per_post_char_limit, senders) for r in rows)
    header = (
        f"Channel: {channel_label}\nPosts ({len(rows)}), grouped by forum topic — sections below,"
        " each chronological (posts with no topic stamp first):\n\n"
    )
    if window:
        header = f"Window: {window}\n" + header
    blocks = [f"--- Topic: {label} ---\n" + "\n\n".join(post_line(r, per_post_char_limit, senders) for r in grp) for label, grp in sections]
    return prefix + header + "\n\n".join(blocks)


def _markdown_block(r, senders, linkify=None) -> str:
    """One `-M`-style post entry: bare `### <id>` heading (post structure — digests keep them as
    plain anchors readers can search/jump to by id), an italic author·timestamp line with real
    replies rendered as a linkified anchor (`→ [#<target>](#<target>)`; topic-root chains hidden
    via _display_reply); author omitted entirely for legacy NULL-sender rows — then the post text
    with interior blank lines collapsed (`_collapse_blank_lines`, same normalization the prompt and
    plain view use) and its reference tokens linkified by `linkify` (default `_md_links`, rule 9;
    board surfaces pass `_board_md_links`, which also wraps `>><id>` reply refs). No truncation
    (per_post_char_limit is a prompt knob)."""
    mid = int(r["message_id"])
    sid = _row_sender_id(r)
    lab = author_label((senders or {}).get(sid), sid) if sid is not None else None
    reply = _display_reply(r)
    who = f"{lab} → [#{reply}](#{reply})" if (lab and reply is not None) else lab
    stamp = f"{who} · {_format_date(r['date'])}" if who else _format_date(r["date"])
    body = (linkify or _md_links)(_collapse_blank_lines(r["text"] or "").strip())
    return f"### {mid}\n\n*{stamp}*\n\n{body}"


def posts_markdown(rows, senders=None, sections=None, section_heading: str = "Topic", linkify=None) -> str:
    """Markdown rendering of post rows — the single renderer shared by `view -M` and the digest's
    appended posts section, so both surfaces are structurally identical.

    Flat (plain channel / topic-scoped): entries oldest-first. Grouped runs pass `sections` (Telegram
    from forum_sections(), boards from board_sections()) and get an H2 heading above each group —
    the same grouping their prompt uses. Reply targets and body mentions are linkified anchors by
    default (`_md_links`, rule 9); `linkify` swaps that transform per provider — boards pass
    `_board_md_links`, which additionally wraps `>><id>` reply refs in one combined single pass so
    generated brackets never nest (Telegram's default keeps its output byte-identical). Section
    labels keep bare ids (`## Topic: <title> (#<tid>)` — a topic id is not a message id, and board
    `## Thread: ...` labels stay raw for the same reason). `section_heading` names the kind prepended
    to labels; Telegram's default keeps forum output byte-identical, while boards pass "" because
    their labels already carry the word ("Thread: ...")."""
    if not sections:
        return "\n\n".join(_markdown_block(r, senders, linkify) for r in rows)

    def heading(lab: str) -> str:
        return f"## {section_heading}: {lab}" if section_heading else f"## {lab}"

    parts = [heading(lab) + "\n\n" + "\n\n".join(_markdown_block(r, senders, linkify) for r in grp) for lab, grp in sections]
    return "\n\n".join(parts)


def output_path(settings: Settings, store: Store, tg_id: int, username: str | None,
                thread_id: int | None, period: Period, *, merged: bool = False) -> Path:
    """Resolve one scope's digest file path — the alias contract (rules 9/15).

    Shared by the writer below and the CLI's skip-if-exists gate so both always agree on names.
    Every telegram digest filename carries the `telegram_` provider prefix — the token namespaces
    of the two providers are deliberately separate (rule 15), so identical tokens must never
    collide in the shared out/ tree. All parts resolve from DB state at call time:

    - channel part: the stored alias ONLY — since v0.41 filenames never fall back to a username or
      `tg<id>`. A row carrying neither (a legacy leftover) is refused with a clean ConfigError naming
      the fix (`telegram sub -c <spec> -a <token>`): digests are write surfaces, and an unnameable
      scope must never guess a filename. Read-only listings keep showing bare numeric ids honestly;
    - topic part: a forum-topic scope keeps the `_t<topic_id>` infix so two topics of one channel
      never collide (individually-subscribed topic aliases died with v0.40 — every topic digest is
      anchored to its channel).

    Daily digests live in a per-period subdirectory of out/ — `out/<period.label>/<name>.md`;
    split-mode labels are plain dates, so that reads as one folder per day. Filenames keep the
    period suffix too, staying meaningful when copied out of the folder.

    `merged=True` swaps the period label for the fixed rolling suffix `_merged.md` and stays at
    the out/ root — a rolling artifact has no date and therefore no day folder; which window it
    covers is stated in the header (rule 6). Files written before a naming change are never renamed
    or removed — they linger as user artifacts while gates only recognize new names.
    """
    base = store.channel_alias(tg_id)
    if not base:
        ident = f"@{username}" if username else f"id {tg_id}"
        raise ConfigError(
            f"channel {ident} has no stored alias — digest filenames are alias-only since v0.41; "
            f"assign one with `tgdigest telegram sub -c <spec> -a <token>`"
        )
    suffix = "merged" if merged else period.label
    if thread_id is not None:
        name = f"telegram_{base}_t{thread_id}_{suffix}.md"
    else:
        name = f"telegram_{base}_{suffix}.md"
    directory = settings.paths.out_dir if merged else settings.paths.out_dir / period.label
    return directory / name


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
    merged: bool = False,
    tts: bool = False,
    write_file: bool = True,
    to_stdout: bool = False,
) -> tuple[str, Path | None] | None:
    """Build a Markdown digest of one channel's posts within `period` (and write it to a file
    unless `write_file=False`).

    Returns `(text, path)` — the rendered digest text and the written file path (`None` when
    `write_file=False`, e.g. stdout-only runs), or `None` on an empty period. The caller prints
    `text` when the CLI's `--stdout` mode is in effect; with `write_file=False` the alias-only
    filename contract does not apply (no file is named), so tokenless legacy rows digest fine.

    When `thread_id` is set the digest covers only that forum topic's posts (NULL-thread
    "general" posts stay out); its file carries the channel-anchored `_t<topic_id>` infix so two
    topics of one channel never collide. Message ids are unique group-wide, so bare citation refs
    (`(#123)`) locate entries inside topic digests too.

    The file name follows the alias contract under the `telegram_` provider prefix:
    `telegram_<channel_alias>_<period>.md` — alias ONLY since v0.41 (no username/tg<id> fallbacks;
    an unnameable legacy row is a clean ConfigError naming the fix), resolved from DB state at write time.

    Whole-channel runs on forum-shaped data (stored posts carry thread stamps) send the prompt
    grouped by topic — NULL bucket first, then topics ordered by earliest post — and tell the
    model to keep threads distinct; plain channels get the flat chronological prompt unchanged.
    v0.49 store-all: disabled topics' posts ARE stored but hidden here at read time (whole-channel
    surfaces only) — a period whose posts are all inside disabled topics prints an honest note and
    writes nothing; topic-scoped runs include whatever is targeted regardless of state.

    By default the digest ends with a `## Posts (<N>)` section: every text post of the period rendered
    in `view -M` shape (same shared renderer, same topic grouping), each under its own `### <id>`
    heading. `tts=True` (--tts) omits the header and that section entirely and switches the system
    prompt to spoken plain prose (no ids/citations/URLs), and the body is not linkified.

    `merged=True` (the `--merged` CLI mode) writes under the fixed rolling name
    `telegram_<scope>_merged.md` instead of a period label: one artifact per scope with no date in its
    name, governed by the same skip-if-exists/`-f` contract as daily files. Which window it
    covers is stated in its `- Period:` header line.
    """
    def note(msg: str) -> None:
        # Narration goes to stderr in --stdout mode so stdout carries digest text only.
        print(msg, file=sys.stderr if to_stdout else None, flush=True)

    # v0.49 ALIAS-LED flip: every label surface of a telegram digest leads with the stored TOKEN —
    # the same chain cli._tg_token uses (alias > @username > bare numeric id), mirroring board
    # digests' alias-led stdout/H1/prompt contract and the handle-first display rule. Titles no longer
    # lead any summarize surface (they live on in `view`/listings, where entity naming is the point);
    # `title` stays in the signature for caller compatibility but no label reads it anymore.
    token = store.channel_alias(tg_id) or (f"@{username}" if username else str(tg_id))
    topic_disp = (topic_title or f"#{thread_id}") if thread_id is not None else None
    scope_label = f"{token} / {topic_disp}" if topic_disp else token

    rows = store.posts_in_range(tg_id, period.start_utc.isoformat(), period.end_utc.isoformat(), thread_id=thread_id)
    # v0.49 read-time exclusion: whole-channel runs hide posts stamped into disabled topics (store-all
    # architecture — nothing is ever filtered at import). Topic-scoped runs are untouched; the CLI
    # narrates an explicit target on a disabled topic before calling in here.
    excluded = 0
    if thread_id is None and rows:
        disabled = store.disabled_topic_ids(tg_id)
        if disabled:
            kept_rows = [r for r in rows if _row_thread_id(r) not in disabled]
            excluded = len(rows) - len(kept_rows)
            rows = kept_rows
    if not rows:
        if excluded:
            note(f"[{scope_label}] {excluded} post(s) in period, all inside disabled topic(s) — "
                 f"enable them (`tgdigest telegram subs -e -c <spec>`) to digest them")
        else:
            note(f"[{scope_label}] no posts in period ({period.description})")
        return None

    rows_with_text = [r for r in rows if (r["text"] or "").strip()]
    skipped_empty = len(rows) - len(rows_with_text)
    if not rows_with_text:
        note(f"[{scope_label}] {len(rows)} post(s) in period, none with text — nothing to summarize")
        return None

    # Pre-window context (v0.61): the last clamp(in-range text posts, context_min, context_max)
    # stored text posts before the window, for understanding replies/references only — never
    # summarized, cited or tailed. Catch-up already stores them from prior syncs, so this is
    # pure-DB; an empty result (first run) just digests without context. Disabled topics are
    # excluded whole-channel, like rows.
    context: list = []
    if settings.digest.context_max > 0:
        context_limit = max(settings.digest.context_min, min(len(rows_with_text), settings.digest.context_max))
        raw_context = store.posts_before(tg_id, period.start_utc.isoformat(),
                                         context_limit, thread_id=thread_id)
        if thread_id is None:
            disabled = store.disabled_topic_ids(tg_id)
            if disabled:
                raw_context = [r for r in raw_context if _row_thread_id(r) not in disabled]
        context = [r for r in raw_context if (r["text"] or "").strip()]

    # Resolve the target path HERE rather than at write time (when a file is written): since v0.41
    # filenames are alias-only, so a tokenless scope is refused before any LLM call can burn model
    # tokens on output that could never be written. The shared helper keeps this writer and the CLI's
    # skip gate in agreement on names (daily digests under out/<period.label>/, --merged scopes at its
    # root). Stdout-only runs name no file, so no alias is needed there.
    path = output_path(settings, store, tg_id, username, thread_id, period, merged=merged) if write_file else None

    # Resolve author identities once per run (pure-DB cache lookups; no network here). Unresolved
    # senders simply render unknown(<id>) in prompt lines and tail entries. Posts authored by
    # the host chat itself (broadcast channels, anonymous admins) get its stored identity instead —
    # fetch never sends that id to GetUsers, so it is absent from the users cache by design.
    sender_ids = {sid for r in (*rows, *context) if (sid := _row_sender_id(r)) is not None}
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

    # Progress line before the (slow) model call — without it a run looks silent exactly while
    # the LLM is working. Narration (stderr in --stdout mode); errors keep going to stderr (rule 10).
    note(f"[{scope_label}] {len(rows_with_text)} text post(s) — generating digest ...")

    body = _chat(
        settings,
        _summarize_system_prompt(settings.digest.language, tts=tts),
        _posts_user_content(scope_label, rows_with_text, settings.digest.per_post_char_limit, senders, sections,
            window=period.description if tts else None, context=context or None),
    )
    if not tts:
        # Summary body passes through as the model wrote it — except mention linkification: bare
        # `#<id>` citations become clickable in-file anchors (`_md_links`, rule 9). Every in-period
        # text post has a `### <id>` heading in the appended posts section below for readers to jump
        # to; invented/out-of-period refs turn into inert links rather than staying bare. No URLs
        # and no external links are ever generated, and the transform is deterministic — tails stay
        # citation-independent (see rule 9). Without the posts section anchors would dangle, so
        # --tts bodies stay verbatim (no tail to anchor into).
        body = _md_links(body)

    # -- write output file ------------------------------------------------------
    # Generation stamp renders in system-local time: the database stores UTC only, every
    # user-facing surface converts — and the header even declares "times shown in {tz}", so a
    # UTC stamp here would contradict its own document.
    run_now = dt.datetime.now().astimezone()

    if username:
        channel_line = f"- Channel: [@{username}](https://t.me/{username}) (Telegram id {tg_id})"
    else:
        channel_line = f"- Channel: private chat, Telegram id {tg_id}"
    topic_line = f"- Topic: {topic_disp}\n" if thread_id is not None else ""
    # whole-channel forum runs say how many threads the digest covers (NULL-bucket posts aren't a topic)
    topics_line = f"- Topics in period: {n_topics}\n" if n_topics else ""

    header = (
        f"# {token} — digest\n\n"
        f"{channel_line}\n"
        + topic_line
        + topics_line
        + f"- Posts in period: {len(rows)} "
        f"(message ids {rows[0]['message_id']}–{rows[-1]['message_id']})"
        + (f", skipped {skipped_empty} without text" if skipped_empty else "")
        + (f", {len(context)} context post(s) before window" if context else "")
        + f"\n- Period: {period.description} · times shown in {period.tz_label}\n"
        f"- Generated: {run_now:%Y-%m-%d %H:%M} · model `{settings.llm.model}`\n\n---\n\n"
    )
    if not tts:
        # The digest ends with the full posts section for this period — the same markdown
        # rendering `view -M` prints (topic-grouped on forum-shaped whole-channel runs), so
        # citations resolve against it and re-runs are deterministic: contents depend only on the
        # period and DB state, never on which ids the model happened to cite.
        posts_section = f"## Posts ({len(rows_with_text)})\n\n" + posts_markdown(rows_with_text, senders, sections)
        text = header + body.rstrip() + "\n\n---\n\n" + posts_section + "\n"
    else:
        text = body.rstrip() + "\n"  # --tts: no header, no posts section — spoken prose only
    if write_file:
        # File naming follows the alias contract (rule 9) — `path` was resolved up front (before the
        # LLM call) via the shared helper, so the CLI's skip-if-exists gate and this writer can never
        # disagree on the target name.
        assert path is not None
        path.parent.mkdir(parents=True, exist_ok=True)  # creates the day folder (or plain out/ for merged)
        path.write_text(text, encoding="utf-8")
        note(f"[{scope_label}] digest written to {path}")
    return text, path


# --- board provider: 2ch thread-series digests -------------------------------------------------------

def board_post_rows(rows) -> list[dict]:
    """Shape stored 2ch rows into the renderers' row contract — zero renderer surgery.

    `post_num` (board-wide unique per series) flows in as `message_id`, so citations, `### <id>`
    headings and anchor links are board post ids verbatim; `thread_num` rides along for section
    grouping (`board_sections`). The shaped dicts deliberately carry NO sender/reply keys:
    `_row_sender_id`/`_display_reply` guard on key presence and drop the author segment everywhere
    (rule 14's NULL-sender omission), which is exactly the nameless shape boards need — 2ch exposes
    no reliable authorship. Rows arrive ordered by post_num (both source queries)."""
    return [
        {"message_id": int(r["post_num"]), "thread_num": int(r["thread_num"]), "date": r["date"], "text": r["text"] or ""}
        for r in rows
    ]


def board_sections(rows, meta=None) -> list[tuple[str, list]]:
    """Ordered display sections for one series' rows: [(label, rows), ...] — the thread-grouped
    structure shared by `board view` and `summarize_board`.

    Posts group by thread number; threads order by OP-post datetime ascending (the registry's
    `created_ts`, never the thread number) with the thread number breaking ties — rows arrive
    oldest-first by post num within a thread, so each section stays chronological like flat output.
    `meta` maps thread numbers to `(subject, created_ts)` from the board_threads registry
    (store.list_board_threads); labels are `Thread: <subject> (#<num>)` with subjects verbatim and a
    bare `#<num>` fallback when no subject is cached. A thread missing from meta orders defensively
    by its first stored post's date. Empty input yields []."""
    if not rows:
        return []
    meta = meta or {}
    by_thread: dict[int, list] = {}
    for r in rows:
        by_thread.setdefault(int(r["thread_num"]), []).append(r)

    def sort_key(num: int):
        entry = meta.get(num)
        if entry and entry[1]:
            return (str(entry[1]), num)  # registry OP time — the ordering key, ISO-UTC so string sort is chronological
        return (str(by_thread[num][0].get("date") or ""), num)  # defensive: no lifecycle row, order by first stored post

    sections = []
    for num in sorted(by_thread, key=sort_key):
        entry = meta.get(num)
        subject = str(entry[0] or "").strip() if entry else ""
        sections.append((f"Thread: {subject} (#{num})" if subject else f"#{num}", by_thread[num]))
    return sections


def _board_posts_user_content(alias: str, rows: list[dict], per_post_char_limit: int, sections=None, window: str | None = None, context=None) -> str:
    """Board prompt body — series header plus the same per-thread sections `board view` prints.

    Thread-series posts are ONE continuing conversation across roll-overs (the system prompt says
    so), but presentation is grouped exactly like the view: OP-datetime-ordered thread sections,
    each chronological inside. Post lines stay author-less (`[#<post_id> | <timestamp>]`) — 2ch
    exposes no reliable authorship. The flat fallback only serves rows without thread attribution.
    `window` (the period description, --tts only) adds a `Window:` line for the spoken lead-in.
    `context` (last pre-window text posts, shaped like rows) is prepended as a clearly-marked
    background section — understand replies only, never summarize or cite it."""
    prefix = ""
    if context:
        prefix = ("Context (posts before the window — background only: use them to understand replies "
                  "and references, do not summarize or cite them):\n\n"
                  + "\n\n".join(post_line(r, per_post_char_limit) for r in context) + "\n\n")
    if not sections:
        header = f"Thread series: {alias}\nPosts ({len(rows)}), chronological:\n\n"
        if window:
            header = f"Window: {window}\n" + header
        return prefix + header + "\n\n".join(post_line(r, per_post_char_limit) for r in rows)
    header = (
        f"Thread series: {alias}\nPosts ({len(rows)}), grouped by thread — sections below,"
        " each chronological:\n\n"
    )
    if window:
        header = f"Window: {window}\n" + header
    blocks = [f"--- {lab} ---\n" + "\n\n".join(post_line(r, per_post_char_limit) for r in grp) for lab, grp in sections]
    return prefix + header + "\n\n".join(blocks)


def board_output_path(
    settings: Settings, alias: str, period: Period, *,
    merged: bool = False, source: str = DEFAULT_BOARD_PROVIDER,
) -> Path:
    """Resolve one subscription's digest file path — the shared gate/writer name source.

    Board analog of `output_path`: daily files land under
    `out/<period.label>/board_<source>_<alias>_<label>.md`, `--merged` scopes use the fixed rolling
    `board_<source>_<alias>_merged.md` at the out/ root. The source segment makes artifacts
    self-describing detached from any DB — a copied `board_2ch_g_thread.md` says what it is — and keeps
    future imageboards (`board_4chan_…`) collision-free even under one shared alias pool. It defaults to
    boards.DEFAULT_BOARD_PROVIDER ('2ch': every stored row today), so gate/writer callers pass nothing
    until rows carry their own source column. Unlike Telegram, board aliases are NOT NULL and immutable
    after subscribe (user-chosen `-a` tokens), so there is no username/tg<id>/topic fallback chain —
    the alias IS the file part."""
    name = f"board_{source}_{alias}_{'merged' if merged else period.label}.md"
    directory = settings.paths.out_dir if merged else settings.paths.out_dir / period.label
    return directory / name


def summarize_board(
    settings: Settings, store: Store, row, period: Period, *, merged: bool = False,
    tts: bool = False, write_file: bool = True, to_stdout: bool = False,
) -> tuple[str, Path | None] | None:
    """Build a Markdown digest of one board subscription's posts within `period` (and write it
    to a file unless `write_file=False`). Returns `(text, path)` — rendered text and the written
    file path (`None` when `write_file=False`), or `None` when nothing could be digested.

    Board sibling of `summarize_channel`, same contracts: header stats (post-id range from the
    board-wide post nums, file-only posts counted-but-not-prompted per rule 7), summary body passed
    through verbatim except citation linkification (`_md_links` — anchors point at each cited post's
    own `### <id>` heading in the appended tail; no external URLs are ever generated), and the
    `## Posts (<N>)` section rendered by the shared `posts_markdown` — rows shaped via
    `board_post_rows`, so entries carry bare headings + italic timestamps with NO author segment.
    `tts=True` (--tts) omits the header and tail, switches the prompt to spoken plain prose,
    and leaves the body un-linkified (anchors would dangle).

    Presentation is thread-grouped like `board view`: posts split into per-thread sections ordered
    by OP-post datetime (the board_threads registry, never the thread number), both in the prompt
    and in the tail; frozen threads' history digests exactly like active ones. The header states how
    many threads are represented in the period. v0.51 read-time exclusion (SERIES only): posts stamped
    into FILTERED threads stay stored but never reach prompt or tail — counted and annotated instead,
    with an honest no-file note when every post of the period sits inside filtered threads; watch rows
    carry no thread-level gate (their entity flag alone decides).

    The model prompt is the board system prompt (`_board_summarize_system_prompt`) with the same
    `[digest].language` directive as Telegram; progress lines match the Telegram shape so both
    namespaces narrate identically."""
    def note(msg: str) -> None:
        # Narration goes to stderr in --stdout mode so stdout carries digest text only.
        print(msg, file=sys.stderr if to_stdout else None, flush=True)

    alias = str(row["alias"])
    rows = store.board_posts_in_range(int(row["id"]), period.start_utc.isoformat(), period.end_utc.isoformat())
    if not rows:
        note(f"[{alias}] no posts in period ({period.description})")
        return None

    # v0.51 read-time exclusion (SERIES only): filtered threads' posts stay stored but drop out of
    # prompt and tail before anything else counts them — the hidden tally annotates stdout and header.
    hidden = 0
    if row["thread_num"] is None:
        filt = {int(t["thread_num"]) for t in store.list_board_threads(int(row["id"])) if int(t["disabled"])}
        if filt:
            visible_rows = [r for r in rows if int(r["thread_num"]) not in filt]
            hidden = len(rows) - len(visible_rows)
            rows = visible_rows

    if not rows:
        note(f"[{alias}] all {hidden} post(s) in period sit in filtered thread(s) — nothing to summarize")
        return None

    kept = [r for r in rows if (r["text"] or "").strip()]  # file-only posts count in the header, never reach the prompt (rule 7)
    skipped_empty = len(rows) - len(kept)
    if not kept:
        note(f"[{alias}] {len(rows)} post(s) in period, none with text — nothing to summarize")
        return None

    # Pre-window context (v0.61): last clamp(in-range text posts, context_min, context_max)
    # stored text posts before the window, for understanding replies only — never summarized,
    # cited or tailed. Filtered threads are excluded whole-series, like rows; watches have no
    # thread-level gate, like rows.
    context: list = []
    if settings.digest.context_max > 0:
        context_limit = max(settings.digest.context_min, min(len(kept), settings.digest.context_max))
        raw_context = store.board_posts_before(int(row["id"]), period.start_utc.isoformat(),
                                               context_limit)
        if row["thread_num"] is None:
            filt = {int(t["thread_num"]) for t in store.list_board_threads(int(row["id"])) if int(t["disabled"])}
            if filt:
                raw_context = [r for r in raw_context if int(r["thread_num"]) not in filt]
        context = board_post_rows([r for r in raw_context if (r["text"] or "").strip()])

    shaped = board_post_rows(kept)
    meta = {int(t["thread_num"]): (str(t["subject"] or ""), str(t["created_ts"] or "")) for t in store.list_board_threads(int(row["id"]))}
    sections = board_sections(shaped, meta)  # OP-datetime order — the same structure view prints and subscriptions lists by
    hidden_note = f" ({hidden} post(s) hidden in filtered thread(s))" if hidden else ""
    note(f"[{alias}] {len(kept)} text post(s) — generating digest ...{hidden_note}")

    body = _chat(
        settings,
        _board_summarize_system_prompt(settings.digest.language, tts=tts),
        _board_posts_user_content(alias, shaped, settings.digest.per_post_char_limit, sections,
            window=period.description if tts else None, context=context or None),
    )
    if not tts:
        # Same linkification contract as Telegram digests (rule 9): bare `#<id>` refs become in-file
        # anchors; invented/out-of-period refs stay inert rather than bare. Deterministic — tails never
        # depend on which ids the model cited. Board-specific: 2ch's `>>` reply form is deliberately NOT
        # wrapped here — wrapping applies to markdown surfaces only (view -M + the posts tail below), so
        # a quoted ref in the summary body stays verbatim. --tts leaves the body verbatim.
        body = _md_links(body)

    run_now = dt.datetime.now().astimezone()  # system-local stamp, like every other timestamp surface
    threads_in_period = len({int(r["thread_num"]) for r in rows})  # header stats count everything stored — file-only activity included
    if row["thread_num"] is not None:
        # Watch subscription: one tracked numbered thread IS the whole scope — no regex, no roll-overs.
        series_line = (
            f"- Board thread: watched 2ch /{row['board']}/{int(row['thread_num'])} "
            "(single-thread subscription; full history in period below)\n"
        )
    else:
        series_line = (
            f"- Board series: 2ch /{row['board']}/ · threads matching `{row['subject_filter']}` "
            "(all matching numbered threads, roll-overs included)\n"
        )
    header = (
        f"# {alias} — digest\n\n"
        + series_line
        + f"- Posts in period: {len(rows)} (post ids {shaped[0]['message_id']}–{shaped[-1]['message_id']})"
        + (f", skipped {skipped_empty} without text" if skipped_empty else "")
        + (f", {hidden} hidden in filtered thread(s)" if hidden else "")
        + (f", {len(context)} context post(s) before window" if context else "")
        + f"\n- Threads in period: {threads_in_period}\n"
        + f"- Period: {period.description} · times shown in {period.tz_label}\n"
        f"- Generated: {run_now:%Y-%m-%d %H:%M} · model `{settings.llm.model}`\n\n---\n\n"
    )
    if not tts:
        posts_section = f"## Posts ({len(kept)})\n\n" + posts_markdown(shaped, sections=sections, section_heading="", linkify=_board_md_links)
        text = header + body.rstrip() + "\n\n---\n\n" + posts_section + "\n"
    else:
        text = body.rstrip() + "\n"  # --tts: no header, no posts section — spoken prose only

    path = None
    if write_file:
        path = board_output_path(settings, alias, period, merged=merged)  # source defaults to '2ch'; rows carry their own once a second imageboard lands (AGENTS design note)
        path.parent.mkdir(parents=True, exist_ok=True)  # creates the day folder (or plain out/ for merged)
        path.write_text(text, encoding="utf-8")
        note(f"[{alias}] digest written to {path}")
    return text, path
