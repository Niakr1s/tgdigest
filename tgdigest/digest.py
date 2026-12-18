"""LLM digest generation against an OpenAI-compatible local server (llama.cpp)."""

from __future__ import annotations

import datetime as dt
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


def summarize_channel(
    settings: Settings,
    store: Store,
    tg_id: int,
    username: str | None,
    title: str | None,
    period: Period,
) -> Path | None:
    """Write a Markdown digest of one channel's posts within `period`.

    Deterministic: the post set depends only on the period and what is stored in
    the database, so re-running regenerates (overwrites) the same file. Returns
    the written path, or None when there was nothing to summarize.
    """
    label = f"@{username}" if username else f"tg{tg_id}"
    display_title = title or label

    rows = store.posts_in_range(tg_id, period.start_utc.isoformat(), period.end_utc.isoformat())
    if not rows:
        print(f"[{display_title}] no posts in period ({period.description})")
        return None

    rows_with_text = [r for r in rows if (r["text"] or "").strip()]
    skipped_empty = len(rows) - len(rows_with_text)
    if not rows_with_text:
        print(f"[{display_title}] {len(rows)} post(s) in period, none with text — nothing to summarize")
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
    path = out_dir / f"{username or 'tg' + str(tg_id)}_{period.label}.md"

    if username:
        channel_line = f"- Channel: [@{username}](https://t.me/{username}) (Telegram id {tg_id})"
    else:
        channel_line = f"- Channel: private chat, Telegram id {tg_id}"

    header = (
        f"# {display_title} — digest\n\n"
        f"{channel_line}\n"
        f"- Posts in period: {len(rows)} "
        f"(message ids {rows[0]['message_id']}–{rows[-1]['message_id']})"
        + (f", skipped {skipped_empty} without text" if skipped_empty else "")
        + f"\n- Period: {period.description} · times shown in {period.tz_label}\n"
        f"- Generated: {run_now:%Y-%m-%d %H:%M} UTC · model `{settings.llm.model}`\n\n---\n\n"
    )
    path.write_text(header + body.rstrip() + "\n", encoding="utf-8")

    print(f"[{display_title}] digest written to {path}")
    return path
