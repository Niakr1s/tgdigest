"""LLM digest generation against an OpenAI-compatible local server (llama.cpp)."""

from __future__ import annotations

import datetime as dt
import sys
from pathlib import Path

from .config import Settings
from .db import Store

SUMMARIZE_SYSTEM_PROMPT = """\
You are a news-digest assistant. You receive posts from one Telegram channel in
chronological order, each formatted as:

[#<message_id> | <YYYY-MM-DD HH:MM UTC>]
<post text>

Write a concise Markdown digest for a reader who has not seen the channel and
wants to know what happened. Rules:
- Group related posts under short thematic headings (## heading) or as bullets;
  if the posts are unrelated one-liners, keep them as bullets grouped loosely by topic.
- Lead with the most important items; be factual — do not invent anything that is
  not in the posts.
- Reference message ids sparingly in parentheses like (#123) so readers can locate
  a post later.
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
    try:
        return dt.datetime.fromisoformat(iso).strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return iso


def post_line(row, per_post_char_limit: int) -> str:
    text = (row["text"] or "").strip()
    if per_post_char_limit > 0 and len(text) > per_post_char_limit:
        text = text[:per_post_char_limit].rstrip() + " …[truncated]"
    return f"[#{row['message_id']} | {_format_date(row['date'])}]\n{text}"


def _posts_user_content(channel_label: str, rows, per_post_char_limit: int) -> str:
    header = f"Channel: {channel_label}\nNew posts ({len(rows)}), chronological:\n\n"
    body = "\n\n".join(post_line(r, per_post_char_limit) for r in rows)
    return header + body


def digest_channel(
    settings: Settings, store: Store, tg_id: int, username: str | None, title: str | None
) -> Path | None:
    """Summarize all posts newer than the channel watermark and write a Markdown file.

    Single-pass: one prompt per channel containing every pending post (bounded by
    fetch_limit at download time). Returns the written path, or None when there was
    nothing new to digest. The watermark only advances after a successful write, so
    failed runs retry cleanly.
    """
    label = f"@{username}" if username else f"tg{tg_id}"
    display_title = title or label

    pending = store.pending_posts(tg_id, store.get_watermark(tg_id))
    if not pending:
        print(f"[{display_title}] no new posts since last digest")
        return None

    max_id = int(pending[-1]["message_id"])
    period_start = _format_date(pending[0]["date"])
    period_end = _format_date(pending[-1]["date"])

    rows_with_text = [r for r in pending if (r["text"] or "").strip()]
    skipped_empty = len(pending) - len(rows_with_text)
    if not rows_with_text:
        store.set_watermark(tg_id, max_id)
        print(f"[{display_title}] {len(pending)} new post(s), none with text — nothing to summarize")
        return None

    body = _chat(
        settings,
        SUMMARIZE_SYSTEM_PROMPT,
        _posts_user_content(display_title, rows_with_text, settings.digest.per_post_char_limit),
    )

    # -- write output file ------------------------------------------------------
    run_now = dt.datetime.now(dt.timezone.utc)
    out_dir = settings.paths.out_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    file_name = f"{username or 'tg' + str(tg_id)}_{run_now:%Y-%m-%d}.md"
    path = out_dir / file_name

    if username:
        channel_line = f"- Channel: [@{username}](https://t.me/{username}) (Telegram id {tg_id})"
    else:
        channel_line = f"- Channel: private chat, Telegram id {tg_id}"

    header = (
        f"# {display_title} — new posts digest\n\n"
        f"{channel_line}\n"
        f"- New posts summarized: {len(rows_with_text)} "
        f"(message ids {pending[0]['message_id']}–{max_id})"
        + (f", skipped {skipped_empty} without text" if skipped_empty else "")
        + f"\n- Period covered: {period_start} → {period_end} UTC\n"
        f"- Generated: {run_now:%Y-%m-%d %H:%M} UTC · model `{settings.llm.model}`\n\n---\n\n"
    )
    path.write_text(header + body.rstrip() + "\n", encoding="utf-8")

    store.set_watermark(tg_id, max_id)
    print(f"[{display_title}] digest written to {path}")
    return path
