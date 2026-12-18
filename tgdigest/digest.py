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
You are a news-digest assistant. You receive posts from one Telegram channel in
chronological order, each formatted as:

[#<message_id> | <YYYY-MM-DD HH:MM local>]
<post text>

Write a concise Markdown digest for a reader who has not seen the channel and
wants to know what happened. Rules:
- Group related posts under short thematic headings (## heading) or as bullets;
  if the posts are unrelated one-liners, keep them as bullets grouped loosely by topic.
- Lead with the most important items; be factual — do not invent anything that is
  not in the posts.
- Reference message ids sparingly in parentheses like (#123) so readers can locate
  a post later; cite plain ids only — links to the original posts are added
  automatically afterwards, so never write URLs yourself.
- Never include a list of the posts or an appendix section: the verbatim source
  posts are appended programmatically after your digest. Your output is thematic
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


def post_line(row, per_post_char_limit: int) -> str:
    text = (row["text"] or "").strip()
    if per_post_char_limit > 0 and len(text) > per_post_char_limit:
        text = text[:per_post_char_limit].rstrip() + " …[truncated]"
    return f"[#{row['message_id']} | {_format_date(row['date'])}]\n{text}"


def _posts_user_content(channel_label: str, rows, per_post_char_limit: int) -> str:
    header = f"Channel: {channel_label}\nPosts ({len(rows)}), chronological:\n\n"
    body = "\n\n".join(post_line(r, per_post_char_limit) for r in rows)
    return header + body


# Citations like (#123), [#123], or grouped "(#123, #456)" in LLM output. First alternative
# grabs whole parenthesized id groups (one or more ids); the second grabs single bracketed/
# parenthesized refs with a matching-pair check in _linkify_refs.
_REF_RE = re.compile(r"\((#\d+(?:\s*,\s*#\d+)*)\)|([\(\[])#(\d+)([\)\]])")


def _cited_ids(body: str) -> set[int]:
    """Ids appearing in well-formed citations `(#123)` / `[#123]` / groups in raw LLM output.

    Accepts exactly what _linkify_refs links — mismatched delimiters like `(#4]` don't count
    as mentions. Call on the body *before* linkification: a citation is what earns a post
    its appendix entry, so both derive from this one extraction.
    """
    cited: set[int] = set()
    for m in _REF_RE.finditer(body):
        group = m.group(1)
        if group:  # "(#123, #456)" — every id in the group counts as mentioned
            cited.update(int(tok.strip().lstrip("#")) for tok in group.split(","))
            continue
        open_d, close_d = m.group(2), m.group(4)
        if (open_d, close_d) not in (("(", ")"), ("[", "]")):  # mismatched junk like "(#1]"
            continue
        cited.add(int(m.group(3)))
    return cited


def _linkify_refs(body: str, valid_ids: set[int]) -> str:
    """Deterministically turn id citations into in-file anchor links.

    Links point at the appendix heading for that post (`### <id>` — a bare-digit heading
    slugs to exactly `#<id>` in every GFM renderer, so the fragment can't drift), and
    clicking a reference jumps to the post's text inside this same file: no external URLs,
    and username-less channels get clickable refs too. The caller passes exactly the ids
    that have an appendix entry (cited-and-in-period), so every link is guaranteed to
    resolve; anything else (invented, out-of-period, media-only) stays verbatim-bare, even
    inside groups. Single re.sub pass, so generated links are never rescanned.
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


def _posts_appendix(cited_rows, total_text_posts: int) -> str:
    """Full text of the posts *cited in the summary*, oldest first — the digest's source appendix.

    Posts the model didn't cite get no entry by design (the summary is the product; uncited
    full texts would bloat it). Each entry is a `### <id>` heading (the anchor citations link
    to), an italic timestamp line, then the verbatim text. No truncation (per_post_char_limit
    is a prompt knob) and no media-only posts (they never reach the LLM either).
    """
    blocks = []
    for r in cited_rows:
        mid = int(r["message_id"])
        blocks.append(f"### {mid}\n\n*{_format_date(r['date'])}*\n\n{(r['text'] or '').strip()}")
    return f"## Cited Posts ({len(cited_rows)} of {total_text_posts})\n\n" + "\n\n".join(blocks)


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
    same channel never collide. Everything else — citations, cited-only appendix, anchors —
    works verbatim: message ids are unique group-wide, so links resolve inside topic digests too.

    Re-running overwrites the same file. The appendix holds only the posts cited in the
    summary — which ones those are depends on this run's model output, so re-runs can yield
    different appendix contents even for identical stored data. Returns the written path,
    or None when there was nothing to summarize.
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

    body = _chat(
        settings,
        SUMMARIZE_SYSTEM_PROMPT,
        _posts_user_content(scope_label, rows_with_text, settings.digest.per_post_char_limit),
    )
    # only posts the model actually cited earn an appendix entry; links point at exactly those
    cited_ids = _cited_ids(body) & {int(r["message_id"]) for r in rows_with_text}
    body = _linkify_refs(body, cited_ids)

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

    header = (
        f"# {display_title} — digest\n\n"
        f"{channel_line}\n"
        + topic_line
        + f"- Posts in period: {len(rows)} "
        f"(message ids {rows[0]['message_id']}–{rows[-1]['message_id']})"
        + (f", skipped {skipped_empty} without text" if skipped_empty else "")
        + f"\n- Period: {period.description} · times shown in {period.tz_label}\n"
        f"- Generated: {run_now:%Y-%m-%d %H:%M} UTC · model `{settings.llm.model}`\n\n---\n\n"
    )
    if cited_ids:
        cited_rows = [r for r in rows_with_text if int(r["message_id"]) in cited_ids]
        appendix = _posts_appendix(cited_rows, len(rows_with_text))
        text = header + body.rstrip() + "\n\n---\n\n" + appendix + "\n"
    else:
        print(f"[{scope_label}] summary cites no post ids — appendix omitted")
        text = header + body.rstrip() + "\n"
    path.write_text(text, encoding="utf-8")

    print(f"[{scope_label}] digest written to {path}")
    return path
