"""End-to-end smoke test for tgdigest: periods, DB ranges/migration, digest output, proxy, LLM request shape.

Self-contained: run from the repo with `.venv/bin/python tests/smoke.py`. The harness creates its
own fresh scratch directory (auto-removed on exit), writes a minimal throwaway config.toml into it,
and chdirs there — no network is ever touched (Telethon and the LLM endpoint are stubbed or
deliberately unreachable). No pytest needed; plain asserts throughout.
"""
import asyncio
import builtins
import contextlib
import datetime as dt
import io
import json
import os
import re
import sqlite3
import sys
import tempfile
from dataclasses import replace as dc_replace
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

# --- fresh per-run scratch dir: every run starts clean, artifacts die with the process ---------
_scratch = tempfile.TemporaryDirectory(prefix="tgdigest-smoke-")  # kept referenced until exit; auto-cleaned
os.chdir(_scratch.name)
# Credentials come from env vars for the whole harness run — never a real credentials file, and
# the scratch config pins [paths].credentials to an absent scratch-local path so discovery of the
# user's ~/.config/tgdigest/credentials.toml can never happen here.
os.environ["TGDIGEST_API_ID"] = "424242"
os.environ["TGDIGEST_API_HASH"] = "smoke-test-hash"
Path("config.toml").write_text("""\
[llm]
base_url = "http://127.0.0.1:9/v1"   # unreachable on purpose (tests error path)
model = "test-model"
temperature = 0.2
max_tokens = 0
timeout_seconds = 30

[digest]
per_post_char_limit = 0
fetch_limit = 50

[paths]
db = "tgdigest.db"
session = "tgdigest.session"
out_dir = "out"
credentials = "credentials.toml"     # scratch-local and absent unless a test writes it
""")

MSK = ZoneInfo("Europe/Moscow")

from tgdigest import digest as dg
from tgdigest.config import ConfigError, DigestSettings, PathSettings, Settings, TelegramSettings as TS, load_settings, parse_proxy
from tgdigest.db import Store
from tgdigest.periods import Period, PeriodError, resolve_periods

settings = load_settings("config.toml")

# sanity: heavy deps importable
from telethon import TelegramClient  # noqa: F401
from telethon.tl.types import Channel, Chat  # noqa: F401
import python_socks  # noqa: F401
import api2ch  # noqa: F401  — declared board-provider dependency must stay importable in the venv
print("PASS imports (telethon/openai/python-socks/api2ch)")

# --- packaging guard: the version has exactly one home — pyproject must derive, never hardcode --
import tomllib

with open(Path(__file__).resolve().parent.parent / "pyproject.toml", "rb") as fh:
    _proj = tomllib.load(fh)
assert "version" in _proj["project"].get("dynamic", []), "pyproject must declare dynamic version"
assert "version" not in _proj["project"], "static version key is forbidden — bump tgdigest.__version__ only"
assert _proj.get("tool", {}).get("setuptools", {}).get("dynamic", {}).get("version") == {"attr": "tgdigest.__version__"}, (
    "pyproject must read the version from tgdigest.__version__ via [tool.setuptools.dynamic]"
)
print("PASS packaging guard: pyproject derives its version from tgdigest.__version__ (single source of truth)")


def flags(**over):
    base = dict(today=False, yesterday=False, day=None, week=None, month=None, range=None,
                last_hours=None, last_days=None, last_weeks=None, last_months=None)
    base.update(over)
    return SimpleNamespace(**base)


# ---------------------------------------------------------------- periods -----
now_wed = dt.datetime(2026, 12, 16, 9, 0, tzinfo=MSK)  # Wednesday of the current ISO week
today = now_wed.date()

p_today = resolve_periods(flags(today=True), now=now_wed)[0]
assert p_today.label == today.isoformat()
assert p_today.start_local == dt.datetime(2026, 12, 16, 0, 0, tzinfo=MSK)
assert p_today.end_local == dt.datetime(2026, 12, 17, 0, 0, tzinfo=MSK)
assert p_today.tz_label == "Europe/Moscow"
print("PASS --today boundaries + label")

p_yest = resolve_periods(flags(yesterday=True), now=now_wed)[0]
assert p_yest.label == (today - dt.timedelta(days=1)).isoformat()
assert p_yest.start_local == dt.datetime(2026, 12, 15, 0, 0, tzinfo=MSK)
assert [p.label for p in resolve_periods(flags(last_days=1), now=now_wed)] == [p_yest.label],     "--yesterday is the --last-days 1 shortcut"
print("PASS --yesterday boundaries")

p_day = resolve_periods(flags(day="2026-12-10"), now=now_wed)[0]
assert p_day.label == "2026-12-10" and (p_day.end_local - p_day.start_local).days == 1
print("PASS --day explicit date")

for bad in ("2026-13-99", "hello"):
    try:
        resolve_periods(flags(day=bad), now=now_wed)
        raise AssertionError(f"--day {bad!r} should be rejected")
    except PeriodError:
        pass
try:
    resolve_periods(flags(day=(today + dt.timedelta(days=1)).isoformat()), now=now_wed)
    raise AssertionError("future --day should be rejected")
except PeriodError as exc:
    assert "future" in str(exc)
print("PASS --day rejects invalid/future dates")

# exactly one selector: zero or two+ is a clean error (no union/composition anymore)
try:
    resolve_periods(flags(), now=now_wed)
    raise AssertionError("no selector should be rejected — the CLI never guesses a window")
except PeriodError as exc:
    assert "exactly one" in str(exc), exc
for bad_args in (flags(today=True, yesterday=True), flags(day="2026-12-10", last_days=3),
                 flags(last_hours=6, yesterday=True)):
    try:
        resolve_periods(bad_args, now=now_wed)
        raise AssertionError(f"{bad_args} should be rejected (exactly one selector)")
    except PeriodError as exc:
        assert "exactly one" in str(exc), exc
print("PASS exactly-one-selector rule: zero and multiple selectors rejected")

# --last-days: complete days ending yesterday; any N >= 1 (no cap)
p_ld = resolve_periods(flags(last_days=3), now=now_wed)
assert [p.label for p in p_ld] == ["2026-12-13", "2026-12-14", "2026-12-15"], p_ld
assert len(resolve_periods(flags(last_days=200), now=now_wed)) == 200, "no cap on --last-days"
for bad_n in (0, -1, "x"):
    try:
        resolve_periods(flags(last_days=bad_n), now=now_wed)
        raise AssertionError(f"--last-days {bad_n!r} should be rejected")
    except PeriodError as exc:
        assert "--last-days" in str(exc), exc
print("PASS --last-days expansion (ends yesterday), N >= 1, no cap")

# --range: inclusive two-date form, future/order guards, no span cap
p_rng = resolve_periods(flags(range=["2026-12-14", "2026-12-15"]), now=now_wed)
assert [p.label for p in p_rng] == ["2026-12-14", "2026-12-15"]
assert len(resolve_periods(flags(range=[(today - dt.timedelta(days=399)).isoformat(), today.isoformat()]), now=now_wed)) == 400,     "no span cap on --range"
tomorrow = (today + dt.timedelta(days=1)).isoformat()
for bad_args, frag in (
    (flags(range=["2026-12-05", "2026-12-01"]), "after"),
    (flags(range=[tomorrow, tomorrow]), "future"),
    (flags(range=["2026-12-14"]), "exactly two"),
):
    try:
        resolve_periods(bad_args, now=now_wed)
        raise AssertionError(f"{bad_args} should be rejected ({frag})")
    except PeriodError as exc:
        assert frag in str(exc), f"{frag!r} not in {exc}"
print("PASS --range: inclusive expansion, future/order rejection, no span cap")

# weeks: --last-weeks expands to complete ISO weeks; --week keeps its completeness rules
this_monday = today - dt.timedelta(days=today.weekday())
last_monday = this_monday - dt.timedelta(weeks=1)
iso = last_monday.isocalendar()
week_label = f"{iso[0]}-W{iso[1]:02d}"
p_lw1 = resolve_periods(flags(last_weeks=1), now=now_wed)
assert len(p_lw1) == 7 and p_lw1[0].start_local.weekday() == 0
assert [p.label for p in p_lw1] == [(last_monday + dt.timedelta(days=i)).isoformat() for i in range(7)]
p_lw2 = resolve_periods(flags(last_weeks=2), now=now_wed)
assert len(p_lw2) == 14 and p_lw2[0].label == (last_monday - dt.timedelta(weeks=1)).isoformat()
assert resolve_periods(flags(week=week_label), now=now_wed)[0].label == last_monday.isoformat()
for variant in (f"{iso[0]}W{iso[1]:02d}", f"{iso[0]}-{iso[1]}"):
    assert resolve_periods(flags(week=variant), now=now_wed)[0].label == last_monday.isoformat()
print(f"PASS --last-weeks expansion + --week qualified forms match the last complete week ({week_label})")

try:
    resolve_periods(flags(week="50"), now=now_wed)
    raise AssertionError("bare week number should be rejected")
except PeriodError as exc:
    assert "year is required" in str(exc)
print("PASS --week bare number rejected with guidance")

cur_iso = this_monday.isocalendar()
try:
    resolve_periods(flags(week=f"{cur_iso[0]}-W{cur_iso[1]:02d}"), now=now_wed)
    raise AssertionError("in-progress week should be rejected")
except PeriodError as exc:
    assert "not completed" in str(exc)
print("PASS --week rejects incomplete (current) week")

max_weeks = dt.date(2026, 12, 28).isocalendar()[1]
try:
    resolve_periods(flags(week=f"2026-W{max_weeks + 1}"), now=now_wed)
    raise AssertionError("nonexistent week should be rejected")
except PeriodError as exc:
    assert "only" in str(exc) and str(max_weeks) in str(exc)
print(f"PASS --week rejects nonexistent week (2026 has {max_weeks} weeks)")

# months: complete-month rule mirrors weeks; --last-months expands back across months/years
p_month = resolve_periods(flags(month="2026-11"), now=now_wed)
assert len(p_month) == 30 and p_month[0].label == "2026-11-01" and p_month[-1].label == "2026-11-30", \
    f"November must expand to its 30 days: {len(p_month)}"
assert resolve_periods(flags(month="202611"), now=now_wed)[0].label == "2026-11-01"
p_lm1 = resolve_periods(flags(last_months=1), now=now_wed)
assert len(p_lm1) == 30 and p_lm1[0].label == "2026-11-01", [p.label for p in p_lm1[:1]]
p_lm2 = resolve_periods(flags(last_months=2), now=now_wed)
assert len(p_lm2) == 61 and p_lm2[0].label == "2026-10-01" and p_lm2[-1].label == "2026-11-30"
p_lm_jan = resolve_periods(flags(last_months=1), now=dt.datetime(2027, 1, 5, tzinfo=MSK))
assert len(p_lm_jan) == 31 and p_lm_jan[0].label == "2026-12-01" and p_lm_jan[-1].label == "2026-12-31"
for bad_args, frag in (
    (flags(month="2026-12"), "not ended"),               # December is still in progress on Dec 16
    (flags(month="2027-01"), "not ended"),               # future month
    (flags(month="11"), "year is required"),             # bare number guidance, like weeks
    (flags(month="2026-13"), "no such month"),
):
    try:
        resolve_periods(bad_args, now=now_wed)
        raise AssertionError(f"{bad_args} should be rejected ({frag})")
    except PeriodError as exc:
        assert frag in str(exc), f"{frag!r} not in {exc}"
print("PASS --month/--last-months: expansion, completeness, January roll-back")

# --last-hours: one rolling [now-N, now) period, N >= 1, no cap
p_h = resolve_periods(flags(last_hours=6), now=now_wed)[0]
assert p_h.label == "last-6h" and p_h.hour_window is True, p_h
assert p_h.start_local == dt.datetime(2026, 12, 16, 3, 0, tzinfo=MSK) and p_h.end_local == now_wed, p_h
assert "last 6 hours" in p_h.description and "03:00" in p_h.description and "09:00" in p_h.description, p_h
assert len(resolve_periods(flags(last_hours=1000), now=now_wed)) == 1, "no cap on --last-hours"
for bad_h in (0, -1, "x"):
    try:
        resolve_periods(flags(last_hours=bad_h), now=now_wed)
        raise AssertionError(f"--last-hours {bad_h!r} should be rejected")
    except PeriodError as exc:
        assert "--last-hours" in str(exc), exc
print("PASS --last-hours: rolling [now-N, now) window, N >= 1, no cap")

# ------------------------------------------------------- db range queries ----
store = Store(settings.paths.db)
TG = 1001
store.add_channel(TG, "testchannel", "Test Channel")
store.set_channel_alias(TG, "testchannel")   # v0.41: alias-only filenames — the adopted own-name form keeps the old file name identical
lo, hi = "2026-12-15T00:00:00+00:00", "2026-12-16T00:00:00+00:00"
store.insert_posts(TG, [
    (1, lo, "exactly at start — included"),
    (2, "2026-12-15T12:00:00+00:00", "mid-period — included"),
    (3, hi, "exactly at end — excluded"),
    (4, "2026-12-14T12:00:00+00:00", "before period — excluded"),
])
rows = store.posts_in_range(TG, lo, hi)
assert [r["message_id"] for r in rows] == [1, 2], [r["message_id"] for r in rows]
print("PASS posts_in_range boundary semantics (start inclusive, end exclusive)")

# posts_before: last N strictly-before, oldest first; limit 0 -> []
assert [r["message_id"] for r in store.posts_before(TG, lo, 10)] == [4]
assert [r["message_id"] for r in store.posts_before(TG, hi, 10)] == [1, 2, 4], \
    "strictly before hi (post #3 sits exactly at hi, excluded), message_id order like posts_in_range"
assert [r["message_id"] for r in store.posts_before(TG, hi, 1)] == [4]  # highest message_id before hi
assert store.posts_before(TG, lo, 0) == []
print("PASS posts_before: last-N strictly-before, oldest-first, limit guard")

before_changes = store.conn.total_changes
store.insert_posts(TG, [(2, "2026-12-15T12:00:00+00:00", "dup")])
assert store.conn.total_changes == before_changes  # dedupe still works
print("PASS db insert + dedupe")

store.touch_fetched(TG, "2026-12-15T21:30:00+00:00")
ch = {r["tg_id"]: r for r in store.list_channels()}[TG]
assert ch["last_fetched_at"] == "2026-12-15T21:30:00+00:00" and ch["latest_post"].startswith("2026-12-16")  # post #3's date is the max
print("PASS touch_fetched + list_channels freshness columns")

# migration: old-schema DB (no last_fetched_at, orphan digest_state) upgrades on open
old_path = Path("old_schema.db")
old = sqlite3.connect(str(old_path))
old.executescript("""
CREATE TABLE channels (tg_id INTEGER PRIMARY KEY, username TEXT, title TEXT,
                       added_at TEXT NOT NULL DEFAULT (datetime('now')));
CREATE TABLE digest_state (channel_tg_id INTEGER PRIMARY KEY, last_digest_message_id INTEGER);
INSERT INTO channels (tg_id, username) VALUES (7, 'legacy');
""")
old.commit(); old.close()
s_old = Store(old_path)
row = {r["tg_id"]: r for r in s_old.list_channels()}[7]
assert "last_fetched_at" in row.keys() and row["last_fetched_at"] is None
s_old.touch_fetched(7, "2026-12-15T21:30:00+00:00")
assert s_old.list_channels()[0]["last_fetched_at"] == "2026-12-15T21:30:00+00:00"
s_old.close(); old_path.unlink()
print("PASS schema migration on legacy database (ALTER adds last_fetched_at)")

# ------------------------------------------------------------- summarize -----
period = Period(
    start_local=dt.datetime(2026, 12, 15, 0, 0, tzinfo=MSK),   # = 2026-12-14T21:00Z .. 2026-12-15T21:00Z
    end_local=dt.datetime(2026, 12, 16, 0, 0, tzinfo=MSK),
    label="2026-12-15",
    description="Tue 2026-12-15 (test)",
    tz_label="Europe/Moscow",
)

# unreachable LLM -> friendly error, no output file written
expected_file = settings.paths.out_dir / "2026-12-15" / "telegram_testchannel_2026-12-15.md"
try:
    dg.summarize_channel(settings, store, TG, "testchannel", "Test Channel", period)
except dg.DigestError as exc:
    assert "llama.cpp server running" in str(exc), exc
else:
    raise AssertionError("expected DigestError")
assert not expected_file.exists()
print("PASS unreachable-LLM error, nothing written")

# success path with stubbed LLM — single pass, deterministic filename
real_chat = dg._chat
calls = []
def fake_chat(s, system_prompt, user_content):
    calls.append(user_content)
    return f"Digest body fragment {len(calls)}."

dg._chat = fake_chat
_, path = dg.summarize_channel(settings, store, TG, "testchannel", "Test Channel", period)
assert path == expected_file and path.is_file()
assert len(calls) == 1, f"expected exactly 1 LLM call (single-pass), got {len(calls)}"
content = path.read_text()
# v0.49 alias-led flip: the H1 leads with the stored TOKEN (alias > @username > bare id) — titles no
# longer lead any summarize surface (they stay on `view`/listings, where entity naming is the point)
for fragment in ("# testchannel — digest", "Posts in period: 2", "message ids 1–2", "Tue 2026-12-15", "Europe/Moscow", "test-model"):
    assert fragment in content, f"missing {fragment!r} in digest header/body"

# re-run regenerates (overwrites) the same file — deterministic idempotency
_, path2 = dg.summarize_channel(settings, store, TG, "testchannel", "Test Channel", period)
assert path2 == expected_file and len(calls) == 2
dg._chat = real_chat
print("PASS single-pass digest written + overwrite on re-run")

# -- digest posts tail (citation-independent, linkified mentions) -----------------------
# mention-linkification units first (pure function, rule 9): URL fragments and glued ids stay bare
assert dg._md_links("see #42 now") == "see [#42](#42) now"
assert dg._md_links("(#3, #4)") == "([#3](#3), [#4](#4))"     # grouped citations link per token
assert dg._md_links("[#7]") == "[#7](#7)"                     # bracket ref collapses — no nested brackets
_guarded = "page#123 and https://t.me/c/1/2#9 stay bare"
assert dg._md_links(_guarded) == _guarded, "URL fragments must never linkify"

def cite_chat(s, system_prompt, user_content):
    return ("Big news (#1) and bracket ref [#2]; out-of-period (#3), "
            "grouped (#3, #4) and invented (#999) refs all pass through verbatim.")

dg._chat = cite_chat
_, path3 = dg.summarize_channel(settings, store, TG, "testchannel", "Test Channel", period)
c3 = path3.read_text()
# the summary body keeps its wording but every #<id> mention becomes an in-file anchor link (rule 9):
assert "[#1](#1)" in c3, c3                        # paren ref keeps its parens around the link
assert "[#2](#2)" in c3 and "[[#2]" not in c3, c3  # bracket ref becomes exactly one clean link
assert "([#3](#3), [#4](#4))" in c3, c3            # grouped citations link per token, punctuation kept
assert "[#999](#999)" in c3, c3                    # invented refs become inert links too (ungated by design)
assert "https://t.me/testchannel/" not in c3, "digest refs must not contain external post URLs"
# tail: the digest ALWAYS ends with every period post (not just cited ones), rendered like view -M —
# `## Posts (<N>)` heading + bare `### <id>` entries (plain structure; mentions/links live in bodies)
assert "\n\n---\n\n## Posts (2)\n\n" in c3, c3
assert "### 1\n\n*2026-12-15 03:00*\n\nexactly at start — included" in c3, c3
assert "### 2\n\n*2026-12-15 15:00*" in c3 and "mid-period — included" in c3, c3
assert "\n### 999" not in c3, "no heading is ever generated for an uncited/invented id"
assert "exactly at end — excluded" not in c3, "posts section must be period-scoped"
dg._chat = real_chat
print("PASS digest posts tail: mention linkification (paren/bracket/grouped/invented), headings bare, no external URLs")

# mixed channel: media-only post counted but absent from prompt and tail; its id never rendered
TG13 = 1013
store.add_channel(TG13, "mixchan", "Mixed")
store.set_channel_alias(TG13, "mixchan")   # v0.41: digests need a token; own-name adoption keeps the old file name
store.insert_posts(TG13, [
    (1, lo, "text survives"),
    (2, "2026-12-15T06:00:00+00:00", ""),  # media-only -> skipped everywhere
])
dg._chat = cite_chat
_, p_mix = dg.summarize_channel(settings, store, TG13, "mixchan", "Mixed", period)
c_mix = p_mix.read_text()
assert "## Posts (1)" in c_mix and "text survives" in c_mix, c_mix
assert "skipped 1 without text" in c_mix, c_mix
assert "### 2" not in c_mix, "media-only post must never render as a tail heading"
assert "[#999](#999)" in c_mix and "https://t.me/mixchan/" not in c_mix, c_mix   # mentions link; no external URLs ever generated

TG14 = 1014
store.add_channel(TG14, None, "No Name")  # username-less: plain-### headings work without any public URL
store.set_channel_alias(TG14, "nonamechan")   # v0.41: filenames are alias-only — every digest scope needs its token
store.insert_posts(TG14, [(1, lo, "anon post")])
_, p_anon = dg.summarize_channel(settings, store, TG14, None, "No Name", period)
c_anon = p_anon.read_text()
assert p_anon.name == "telegram_nonamechan_2026-12-15.md" and p_anon.parent == settings.paths.out_dir / "2026-12-15", \
        f"{p_anon}: daily digests live in per-period subdirectories of out/"
assert "### 1\n\n*2026-12-15 03:00*" in c_anon, c_anon  # ref locates its heading by plain id...
assert "t.me" not in c_anon and "[#999](#999)" in c_anon, c_anon  # ...no external URLs; username-less channels get clickable refs too
dg._chat = real_chat
print("PASS media-only exclusion from tail + username-less channels (alias-named) get headings too")

# posts tail replaces the old cited-only appendix: EVERY in-period text post lands in the file
# regardless of citations (deterministic), and a run whose summary cites nothing still gets it
TGX = 1016
store.add_channel(TGX, "citechan", "Cited Chan")
store.set_channel_alias(TGX, "citechan")   # v0.41: digest needs a token; own-name adoption keeps the old file name
store.insert_posts(TGX, [
    (1, lo, "cited post text"),
    (2, "2026-12-15T06:00:00+00:00", "uncited in-period post"),
])

def cite_one_chat(s, system_prompt, user_content):
    return "Only one thing happened today (#1)."

dg._chat = cite_one_chat
_, p_cx = dg.summarize_channel(settings, store, TGX, "citechan", "Cited Chan", period)
c_cx = p_cx.read_text()
assert "## Posts (2)" in c_cx and "### 1\n\n*2026-12-15 03:00*\n\ncited post text" in c_cx, c_cx
assert "uncited in-period post" in c_cx and "### 2" in c_cx, "the tail holds every period post, cited or not"
assert "[#1](#1)" in c_cx, "citation links to its own ### heading (rule 9)"

def no_cite_chat(s, system_prompt, user_content):
    return "Nothing notable today — quiet day."

dg._chat = no_cite_chat
_, p_zero = dg.summarize_channel(settings, store, TGX, "citechan", "Cited Chan", period)
c_zero = p_zero.read_text()
assert "Nothing notable today" in c_zero and "## Posts (2)" in c_zero, c_zero
assert "### 1\n\n*2026-12-15 03:00*\n\ncited post text" in c_zero, "zero-citation run still appends the full tail"

# determinism: identical DB + different model output -> byte-identical posts section (the only
# part of a digest that used to depend on citations; header timestamps aside)
def tail_of(text):
    return text[text.index("## Posts"):]

assert tail_of(c_zero) == tail_of(c_cx), "tail must not depend on which ids the model cited"
dg._chat = real_chat
print("PASS posts tail: every period post appended, citation-independent (deterministic re-runs)")

# prompt-content guard: the substance-over-labels rule must stay in the base prompt (wording pins
# exist so a rewrite can't silently drop it)
assert "real substance, not just a label" in dg.SUMMARIZE_SYSTEM_PROMPT

# -- summarizer output language ([digest].language; "auto" default) --------------------------------
assert settings.digest.language == "auto", "harness config leaves the language at its default"
lang_p = Path("langcfg.toml")
lang_p.write_text("[digest]\nlanguage = 'english'\nfetch_limit = 50\n")
s_lang = load_settings(lang_p)
assert s_lang.digest.language == "english" and s_lang.digest.fetch_limit == 50, (s_lang.digest,)
lang_p.write_text("[digest]\nlanguage = '   '\n")  # blank -> default auto
assert load_settings(lang_p).digest.language == "auto", "blank language falls back to auto"
lang_p.write_text("[digest]\nlanguage = 42\n")              # non-string -> clean ConfigError like every other key
try:
    load_settings(lang_p)
except ConfigError as exc:
    assert "[digest].language: expected a string" in str(exc), exc
else:
    raise AssertionError("non-string language must be a config error")
# context_min/context_max: defaults 5/30; max=0 disables; min>max and negative -> clean ConfigError;
# the retired context_posts key is a migration error, never silently ignored
assert (settings.digest.context_min, settings.digest.context_max) == (5, 30)
lang_p.write_text("[digest]\ncontext_max = 0\n")
assert load_settings(lang_p).digest.context_max == 0
lang_p.write_text("[digest]\ncontext_min = 10\ncontext_max = 5\n")
try:
    load_settings(lang_p)
    raise AssertionError("context_min > context_max must be a config error")
except ConfigError as exc:
    assert "context_min" in str(exc) and "context_max" in str(exc), exc
lang_p.write_text("[digest]\ncontext_min = -1\n")
try:
    load_settings(lang_p)
    raise AssertionError("negative context_min must be a config error")
except ConfigError as exc:
    assert "context_min" in str(exc), exc
lang_p.write_text("[digest]\ncontext_posts = 10\n")
try:
    load_settings(lang_p)
    raise AssertionError("retired context_posts must be a migration error")
except ConfigError as exc:
    assert "context_posts" in str(exc) and "context_min" in str(exc), exc
lang_p.unlink()

# config.example.toml must stay in sync with the defaults: loading it must yield exactly
# DigestSettings defaults (new keys land here in the same commit — the guard fails otherwise)
ex = load_settings(Path(__file__).resolve().parent.parent / "config.example.toml")
assert ex.digest.per_post_char_limit == DigestSettings.per_post_char_limit == 0
assert ex.digest.fetch_limit == DigestSettings.fetch_limit == 200
assert ex.digest.language == DigestSettings.language == "auto"
assert (ex.digest.context_min, ex.digest.context_max) == (DigestSettings.context_min, DigestSettings.context_max) == (5, 30)
print("PASS config.example.toml in sync with DigestSettings defaults")

TG_LANG = 1025
store.add_channel(TG_LANG, "langchan", "Lang Channel")
store.set_channel_alias(TG_LANG, "langchan")   # v0.41: digest needs a token; own-name adoption keeps the old file name
store.insert_posts(TG_LANG, [(1, lo, "ein Beitrag auf Deutsch — eine Nachricht")])

sys_caps: list[str] = []
def lang_stub(s_, sys_p, user_c):
    sys_caps.append(sys_p)
    return "Body."

dg._chat = lang_stub
# default auto: the builder appends the majority-language rule to the untouched base prompt
dg.summarize_channel(settings, store, TG_LANG, "langchan", "Lang Channel", period)
auto_sys = sys_caps[-1]
assert auto_sys.startswith(dg.SUMMARIZE_SYSTEM_PROMPT), "the language rule is appended to the base prompt"
assert "same language as the majority of the posts" in auto_sys and "Write the entire digest in" not in auto_sys, auto_sys

# explicit name: translation rule instead; value stored untouched but capitalized on embed
s_ru = dc_replace(settings, digest=dc_replace(settings.digest, language="russian"))
dg.summarize_channel(s_ru, store, TG_LANG, "langchan", "Lang Channel", period)
ru_sys = sys_caps[-1]
assert "Write the entire digest in Russian," in ru_sys and "majority" not in ru_sys, ru_sys
dg._chat = real_chat
print("PASS summarizer language: auto default + explicit translation rule; config parsing (blank/non-string guards)")

# --tts writer contract (telegram): spoken plain-prose prompt, no header, no ## Posts tail,
# body not linkified; tts is stdout-only in the CLI, so here write_file=False + to_stdout=True
tts_sys: list[str] = []
def tts_stub(s_, sys_p, user_c):
    tts_sys.append(sys_p)
    return "A spoken summary citing (#1)."
dg._chat = tts_stub
tts_result = dg.summarize_channel(settings, store, TG_LANG, "langchan", "Lang Channel", period,
                                  tts=True, write_file=False, to_stdout=True)
assert tts_result is not None and tts_result[1] is None, tts_result
tts_text = tts_result[0]
assert "plain prose paragraphs only" in tts_sys[-1] and "Do NOT cite" in tts_sys[-1], tts_sys[-1]
assert "lead-in sentence naming the window and the source explicitly" in tts_sys[-1], tts_sys[-1]  # spoken header, LLM-generated
assert "appended below" not in tts_sys[-1] and "Anchor links" not in tts_sys[-1] \
    and "Output only plain prose paragraphs" in tts_sys[-1], tts_sys[-1]
# the Window: context line reaches the prompt only in tts mode (non-tts headers stay byte-identical)
_w_row = {"message_id": 1, "date": "2026-12-15T10:00:00+00:00", "text": "hi"}
assert dg._posts_user_content("chan", [_w_row], 0, window="last 1 hour: 10:33 – 11:33").startswith("Window: last 1 hour:")
assert not dg._posts_user_content("chan", [_w_row], 0).startswith("Window:")
assert "# langchan" not in tts_text and "## Posts" not in tts_text, tts_text  # no header, no history
assert "(#1)" in tts_text and "[#1](#1)" not in tts_text, tts_text  # un-linkified body

# pre-window context (v0.61): post #4 (2026-12-14) reaches the prompt as Context, never the tail;
# header annotates it. context_min/context_max default to 5/30 in the harness config.
ctx_calls: list[tuple[str, str]] = []
def ctx_stub(s_, sys_p, user_c):
    ctx_calls.append((sys_p, user_c))
    return "Ctx digest body."
dg._chat = ctx_stub
_, ctx_path = dg.summarize_channel(settings, store, TG, "testchannel", "Test Channel", period)
ctx_user = ctx_calls[-1][1]
assert ctx_user.startswith("Context (posts before the window"), ctx_user[:120]
assert "before period — excluded" in ctx_user and ctx_user.index("before period — excluded") < ctx_user.index("Channel: testchannel"), \
    "context must precede the in-window header"
ctx_content = ctx_path.read_text()
assert ", 1 context post(s) before window" in ctx_content, ctx_content.splitlines()[:10]
assert "## Posts (2)" in ctx_content and "before period — excluded" not in ctx_content, \
    "context posts must never appear in the ## Posts tail"

# clamp: context depth = clamp(in-range text posts, context_min=5, context_max=30) — 2 in range
# with 10 pre-window stored posts -> exactly 5 context lines in the prompt
def _count_context_lines(user_c: str) -> int:
    return user_c.split("Channel:")[0].count("[#")

TG_CL_MIN = 1030
store.add_channel(TG_CL_MIN, "clampmin", "Clamp Min")
store.set_channel_alias(TG_CL_MIN, "clampmin")
store.insert_posts(TG_CL_MIN, [(i, "2026-12-14T12:00:00+00:00", f"pre-window {i}") for i in range(1, 11)]
                   + [(11, lo, "in range one"), (12, "2026-12-15T12:00:00+00:00", "in range two")])
cl_calls: list[tuple[str, str]] = []
def cl_stub(s_, sys_p, user_c):
    cl_calls.append((sys_p, user_c))
    return "Clamp digest body."
dg._chat = cl_stub
dg.summarize_channel(settings, store, TG_CL_MIN, "clampmin", "Clamp Min", period, write_file=False)
assert _count_context_lines(cl_calls[-1][1]) == 5, \
    f"2 in range must floor context at context_min=5: {cl_calls[-1][1][:400]!r}"
# 40 in range with 40 pre-window stored -> exactly 30 (context_max ceiling)
TG_CL_MAX = 1031
store.add_channel(TG_CL_MAX, "clampmax", "Clamp Max")
store.set_channel_alias(TG_CL_MAX, "clampmax")
store.insert_posts(TG_CL_MAX, [(i, "2026-12-14T12:00:00+00:00", f"pre {i}") for i in range(1, 41)]
                   + [(41 + i, "2026-12-15T12:00:00+00:00", f"in {i}") for i in range(40)])
dg.summarize_channel(settings, store, TG_CL_MAX, "clampmax", "Clamp Max", period, write_file=False)
assert _count_context_lines(cl_calls[-1][1]) == 30, \
    f"40 in range must cap context at context_max=30: {cl_calls[-1][1][:400]!r}"

TG_NF = 1026
store.add_channel(TG_NF, "nofilechan", "No File Chan")
store.set_channel_alias(TG_NF, "nofilechan")
store.insert_posts(TG_NF, [(1, lo, "no-file post")])
nf_result = dg.summarize_channel(settings, store, TG_NF, "nofilechan", "No File Chan", period,
                                 write_file=False, to_stdout=True)
assert nf_result is not None and nf_result[1] is None and "# nofilechan — digest" in nf_result[0], nf_result
assert not (settings.paths.out_dir / "2026-12-15" / "telegram_nofilechan_2026-12-15.md").exists(), \
    "write_file=False must not create the digest file"
dg._chat = real_chat
print("PASS --tts writer: plain-prose prompt, no header/history, un-linkified body; write_file=False returns text only")

# empty period -> None, no file; textless posts never reach the LLM
empty_period = Period(
    start_local=dt.datetime(2026, 11, 1, 0, 0, tzinfo=MSK),
    end_local=dt.datetime(2026, 11, 2, 0, 0, tzinfo=MSK),
    label="2026-11-01", description="Sat 2026-11-01 (test)", tz_label="Europe/Moscow",
)
assert dg.summarize_channel(settings, store, TG, "testchannel", "Test Channel", empty_period) is None
TG2 = 1002
store.add_channel(TG2, "mediachannel", "Media Only")
store.insert_posts(TG2, [(1, "2026-12-15T10:00:00+00:00", "")])
assert dg.summarize_channel(settings, store, TG2, "mediachannel", "Media Only", period) is None
assert not (settings.paths.out_dir / "2026-12-15" / "telegram_mediachannel_2026-12-15.md").exists()
print("PASS empty period + textless posts skipped")

# ------------------------------------------------------------- post_line -----
full = dg.post_line({"message_id": 7, "date": "2026-12-15T10:00:00+00:00", "text": "z" * 5000}, per_post_char_limit=0)
assert "[truncated]" not in full and full.endswith("z" * 100), "limit=0 must keep text as-is"
line = dg.post_line({"message_id": 99, "date": "2026-12-15T10:00:00+00:00", "text": "y" * 5000}, per_post_char_limit=1000)
assert line.endswith("…[truncated]") and len(line) < 1200
print("PASS post truncation knob (0 = off, >0 = truncate)")

# ------------------------------------------------- channel spec parsing -----
from tgdigest.fetch import normalize_channel_spec  # noqa: E402

assert normalize_channel_spec("@durov") == "@durov", "v0.39: usernames keep their @ marker (the username space)"
assert normalize_channel_spec("https://t.me/durov/123") == "@durov", "t.me links name the handle — same space, legacy path-stripping intact"
assert normalize_channel_spec("tgchannel") == "tgchannel", "bare tokens stay bare (they resolve ids/aliases only)"
assert normalize_channel_spec("@durov") == "@durov" and normalize_channel_spec(normalize_channel_spec("@durov")) == "@durov", "idempotent"
assert normalize_channel_spec("123456") == 123456
assert normalize_channel_spec(123456) == 123456, "normalization must be idempotent (int passthrough)"
print("PASS channel spec normalization (@-gated usernames + t.me links, numeric ids, idempotency)")

# --------------------------------------------------------------- proxy -------
assert parse_proxy("") is None
assert parse_proxy("socks5://u:p@127.0.0.1:1080") == ("socks5", "127.0.0.1", 1080, True, "u", "p")
assert parse_proxy("http://proxy.local:3128") == ("http", "proxy.local", 3128, True, None, None)
for bad in ("ftp://x:21", "socks5://hostonly", "socks5://127.0.0.1:notaport"):
    try:
        parse_proxy(bad)
        raise AssertionError(f"parse_proxy should have rejected {bad!r}")
    except ConfigError:
        pass
print("PASS proxy parsing")

os.environ["TGDIGEST_PROXY"] = "socks5://127.0.0.1:1080"
try:
    s_env = load_settings("config.toml")
finally:
    del os.environ["TGDIGEST_PROXY"]
assert s_env.telegram.proxy == ("socks5", "127.0.0.1", 1080, True, None, None)
print("PASS TGDIGEST_PROXY override")

from tgdigest.fetch import ConnectionFailedError, create_client, start_client  # noqa: E402

fake_tg = Settings(telegram=TS(api_id=12345, api_hash="deadbeef", session=Path("unused.session"),
                               proxy=("socks5", "127.0.0.1", 9, True, None, None)))
assert asyncio.run(create_client(fake_tg)) is not None  # construction only, no connect
try:
    asyncio.run(start_client(fake_tg))
except ConnectionFailedError as exc:
    assert "proxy socks5://127.0.0.1:9" in str(exc), exc
    print(f"PASS unreachable-proxy friendly error: {str(exc)[:80]}...")
else:
    raise AssertionError("expected ConnectionFailedError")

# ------------------------------ config discovery + credentials layout ---------
_saved_env = {k: os.environ.get(k) for k in ("HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "TGDIGEST_CONFIG")}
_cwd_now = os.getcwd()
_home_a = Path(_scratch.name) / "fake-home-a"     # carries an XDG config; credentials stay env-only
_home_b = Path(_scratch.name) / "fake-home-b"     # empty — discovery must fail cleanly there
_cases = Path(_scratch.name) / "cases"
for _h in (_home_a, _home_b, _cases):
    _h.mkdir(parents=True, exist_ok=True)
_home_a_cfg = _home_a / ".config" / "tgdigest"
_home_a_cfg.mkdir(parents=True)
(_home_a_cfg / "config.toml").write_text("[llm]\nmodel = 'xdg-model'\n")
try:
    os.environ["HOME"] = str(_home_a)
    for _k in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "TGDIGEST_CONFIG"):
        os.environ.pop(_k, None)

    # defaults resolve under XDG (pure computation; the fake HOME keeps the real one untouched)
    ps = PathSettings()
    assert ps.db == _home_a / ".local" / "share" / "tgdigest" / "tgdigest.db", ps.db
    assert ps.credentials == _home_a_cfg / "credentials.toml", ps.credentials
    os.environ["XDG_CONFIG_HOME"] = str(_cases / "cfg")
    os.environ["XDG_DATA_HOME"] = str(_cases / "data")
    ps2 = PathSettings()
    assert ps2.db == _cases / "data" / "tgdigest" / "tgdigest.db", ps2.db
    assert ps2.credentials == _cases / "cfg" / "tgdigest" / "credentials.toml", ps2.credentials
    os.environ.pop("XDG_CONFIG_HOME")
    os.environ.pop("XDG_DATA_HOME")

    # discovery: XDG default when cwd has no config; ./config.toml wins when it does
    _empty = Path(_scratch.name) / "no-cwd-config"
    _empty.mkdir(exist_ok=True)
    os.chdir(_empty)
    s_xdg = load_settings()
    assert s_xdg.config_path.resolve() == (_home_a_cfg / "config.toml").resolve()
    assert s_xdg.llm.model == "xdg-model"
    os.chdir(_cwd_now)  # scratch root carries the harness config.toml → project-local wins
    s_local = load_settings()
    assert s_local.config_path.resolve() == Path("config.toml").resolve()

    # nowhere to be found → one clean error naming both candidates
    os.environ["HOME"] = str(_home_b)
    os.chdir(_empty)
    try:
        load_settings()
    except ConfigError as exc:
        _msg = str(exc)
        assert "./config.toml" in _msg and str(_home_b / ".config" / "tgdigest" / "config.toml") in _msg, _msg
    else:
        raise AssertionError("missing config must be a clean error")

    # explicit programmatic path / $TGDIGEST_CONFIG pointing nowhere → the error names the target
    try:
        load_settings("no-such-config.toml")
    except ConfigError as exc:
        assert "no-such-config.toml" in str(exc)
    else:
        raise AssertionError("explicit-path miss must be a clean error")
    os.environ["TGDIGEST_CONFIG"] = "also-missing.toml"
    try:
        load_settings()
    except ConfigError as exc:
        assert "also-missing.toml" in str(exc)
    else:
        raise AssertionError("TGDIGEST_CONFIG miss must be a clean error")
    os.environ.pop("TGDIGEST_CONFIG")

    # credentials file is the base; env vars override per field
    _del_env = {k: os.environ.pop(k, None) for k in ("TGDIGEST_API_ID", "TGDIGEST_API_HASH")}
    try:
        cdir = _cases / "creds"
        cdir.mkdir(exist_ok=True)
        (cdir / "config.toml").write_text('[paths]\ncredentials = "credentials.toml"\n')
        creds_p = cdir / "credentials.toml"
        creds_p.write_text('[telegram]\napi_id = 777\napi_hash = "from-file"\n')
        os.chmod(creds_p, 0o644)  # loose on purpose — the hygiene warning must fire
        err_buf = io.StringIO()
        with contextlib.redirect_stderr(err_buf):
            os.chdir(cdir)
            s_creds = load_settings("config.toml")
        assert s_creds.telegram.api_id == 777 and s_creds.telegram.api_hash == "from-file"
        assert "chmod 600" in err_buf.getvalue(), err_buf.getvalue()
        os.chmod(creds_p, 0o600)
        err_buf = io.StringIO()
        with contextlib.redirect_stderr(err_buf):
            load_settings("config.toml")
        assert not err_buf.getvalue(), "owner-only credentials must not warn"

        os.environ["TGDIGEST_API_ID"] = "999"  # env wins per field; the hash stays file-sourced
        s_env_wins = load_settings("config.toml")
        assert s_env_wins.telegram.api_id == 999 and s_env_wins.telegram.api_hash == "from-file"
        os.environ.pop("TGDIGEST_API_ID")

        # v0.46: the remaining per-field overrides behave identically — all surface in `tgdigest -h`'s env section
        os.environ["TGDIGEST_API_HASH"] = "env-hash"
        os.environ["TGDIGEST_LLM_BASE_URL"] = "http://env-win:1234"
        os.environ["TGDIGEST_MODEL"] = "env-model"
        s_env_rest = load_settings("config.toml")
        assert s_env_rest.telegram.api_hash == "env-hash", "API_HASH env must beat the credentials file"
        assert s_env_rest.llm.base_url == "http://env-win:1234", "LLM_BASE_URL env must beat [llm].base_url"
        assert s_env_rest.llm.model == "env-model", "MODEL env must beat [llm].model"
        for _k in ("TGDIGEST_API_HASH", "TGDIGEST_LLM_BASE_URL", "TGDIGEST_MODEL"):
            os.environ.pop(_k)

        # v0.49: [paths] keys get env overrides too — TGDIGEST_DB / OUT_DIR / SESSION / CREDENTIALS beat
        # config-file values; explicitly-empty = unset; credentials REDIRECT which file is actually read
        penv = _cases / "pathenv"
        penv.mkdir(exist_ok=True)
        (penv / "config.toml").write_text(
            '[paths]\ndb = "cfg-db.sqlite"\nout_dir = "cfg-out"\nsession = "cfg-session"\ncredentials = "cfg-creds.toml"\n'
        )
        (penv / "env-creds.toml").write_text('[telegram]\napi_id = 778\napi_hash = "path-env-creds"\n')
        os.chmod(penv / "env-creds.toml", 0o600)   # owner-only so no perms warning pollutes this section's stderr expectations
        os.environ["TGDIGEST_DB"] = str(penv / "env-db.sqlite")
        os.environ["TGDIGEST_OUT_DIR"] = str(penv / "env-out")
        os.environ["TGDIGEST_SESSION"] = str(penv / "env-session")
        os.environ["TGDIGEST_CREDENTIALS"] = str(penv / "env-creds.toml")
        s_pe = load_settings(str(penv / "config.toml"))
        assert s_pe.paths.db == penv / "env-db.sqlite", s_pe.paths.db
        assert s_pe.paths.out_dir == penv / "env-out" and s_pe.telegram.session == penv / "env-session", \
            (s_pe.paths.out_dir, s_pe.telegram.session)
        assert s_pe.paths.credentials == penv / "env-creds.toml" and s_pe.telegram.api_id == 778, \
            "TGDIGEST_CREDENTIALS must redirect the file actually read, not just rename it in Settings"
        os.environ["TGDIGEST_DB"] = ""   # explicit empty means unset — the config-file value applies again
        assert load_settings(str(penv / "config.toml")).paths.db == Path("cfg-db.sqlite")
        for _k in ("TGDIGEST_DB", "TGDIGEST_OUT_DIR", "TGDIGEST_SESSION", "TGDIGEST_CREDENTIALS"):
            os.environ.pop(_k)

        # [telegram].api_id left in the config file → migration error, never a silent fallback
        dep = _cases / "deprecated"
        dep.mkdir(exist_ok=True)
        (dep / "config.toml").write_text("[telegram]\napi_id = 5\n")
        try:
            load_settings(dep / "config.toml")
        except ConfigError as exc:
            assert "no longer live in the config file" in str(exc), str(exc)
        else:
            raise AssertionError("leftover [telegram].api_id must be a migration error")

        # nothing anywhere → settings still load (pure-DB commands work) but the client refuses
        bare = _cases / "bare"
        bare.mkdir(exist_ok=True)
        (bare / "config.toml").write_text("[llm]\nmodel = 'x'\n")  # no [paths] → XDG creds default, absent under fake home_b
        os.chdir(bare)
        s_bare = load_settings("config.toml")
        assert not s_bare.telegram.configured
        try:
            asyncio.run(create_client(s_bare))
        except ConfigError as exc:
            _msg = str(exc)
            assert "telegram API credentials missing" in _msg and "TGDIGEST_API_ID" in _msg, _msg
        else:
            raise AssertionError("unconfigured client must refuse cleanly")

        # owner-only hardening: nested db path gets created on demand, file comes out 0600
        dbp = _cases / "hard" / "nested" / "tgdigest.db"
        st = Store(dbp)
        try:
            assert dbp.stat().st_mode & 0o777 == 0o600, oct(dbp.stat().st_mode & 0o777)
        finally:
            st.close()

        # session hardening: Telethon creates the file 0644 — create_client enforces 0600 (offline construction only)
        sess_p = _cases / "hard" / "s.session"
        s_sess = Settings(telegram=TS(api_id=1, api_hash="x", session=sess_p))
        assert asyncio.run(create_client(s_sess)) is not None
        assert sess_p.stat().st_mode & 0o777 == 0o600, oct(sess_p.stat().st_mode & 0o777)

        print("PASS config discovery + credentials layout (XDG defaults, per-field env precedence — API_ID/HASH/LLM_BASE_URL/MODEL"
              " + [paths] DB/OUT_DIR/SESSION/CREDENTIALS overrides incl. credential-file redirection and empty=unset, hardening)")
    finally:
        os.chdir(_cwd_now)
        for _k, _v in _del_env.items():
            if _v is not None:
                os.environ[_k] = _v
finally:
    os.chdir(_cwd_now)
    for _k, _v in _saved_env.items():
        if _v is None:
            os.environ.pop(_k, None)
        else:
            os.environ[_k] = _v

# -------------------------------------------------- LLM request shape (last) --
captured = {}
def fake_create(**kw):
    captured.update(kw)
    return SimpleNamespace(choices=[SimpleNamespace(
        message=SimpleNamespace(content="body"), finish_reason="length")])

dg._llm_clients[settings.llm.base_url] = SimpleNamespace(
    chat=SimpleNamespace(completions=SimpleNamespace(create=fake_create)))

s_unlimited = dc_replace(settings, llm=dc_replace(settings.llm, max_tokens=0))
err = io.StringIO()
with contextlib.redirect_stderr(err):
    out = dg._chat(s_unlimited, "sys", "content")
assert out == "body" and "max_tokens" not in captured, "max_tokens must be omitted when unlimited"
assert "cut off by the server" in err.getvalue(), "finish_reason=length must warn on stderr"
print("PASS no max_tokens when unlimited + truncation warning")

captured.clear()
dg._chat(dc_replace(settings, llm=dc_replace(settings.llm, max_tokens=800)), "sys", "content")
assert captured.get("max_tokens") == 800
print("PASS explicit max_tokens honored when set > 0")

# ------------------------------------------------------- CLI end-to-end ------
from tgdigest import cli as cli_mod  # noqa: E402
from tgdigest.fetch import FetchResult, ConnectionFailedError  # noqa: E402

# v0.57 harness translation layer: the --config flag died in argparse on EVERY path — config now comes
# from $TGDIGEST_CONFIG (> ./config.toml > XDG). The suite's ~190 functional call sites still spell the
# legacy pair; this wrapper pops `"--config", PATH` out of argv and points TGDIGEST_CONFIG at it for
# exactly one real-main invocation, restoring any previous value afterwards. It translates spelling only —
# production itself rejects --config outright, pinned separately below against the REAL parser/entry point
# (parse_args guards + _real_cli_main), so nothing here can mask a regression that re-adds flag parsing.
_real_cli_main = cli_mod.main


def _cli_main(argv):
    argv = list(argv)
    cfg_val = None
    i = 0
    while i < len(argv):
        if argv[i] == "--config":
            assert cfg_val is None and i + 1 < len(argv), f"double/dangling --config in harness call: {argv}"
            cfg_val = argv[i + 1]
            del argv[i:i + 2]
            continue
        i += 1
    prev = os.environ.get("TGDIGEST_CONFIG")
    if cfg_val is not None:
        os.environ["TGDIGEST_CONFIG"] = str(cfg_val)
    try:
        return _real_cli_main(argv)
    finally:
        if prev is None:
            os.environ.pop("TGDIGEST_CONFIG", None)
        else:
            os.environ["TGDIGEST_CONFIG"] = prev


cli_mod.main = _cli_main

p_yest_real = resolve_periods(flags(yesterday=True))[0]  # real "now", system timezone
ylab = p_yest_real.label

fetch_calls = []
real_fetch_phase = cli_mod._fetch_phase
real_chat3 = dg._chat


async def spy_ok(settings_, store_, spec_list, **kw):
    """Catch-up runs but yields no result for any channel - as if every download failed."""
    fetch_calls.append(list(spec_list))
    return [], len(spec_list)


async def spy_raises(settings_, store_, specs, **kw):
    """Fetch phase that fails outright — like missing credentials / dead proxy."""
    fetch_calls.append(list(specs))
    raise ConnectionFailedError("Could not reach Telegram (simulated)")


async def spy_success(settings_, store_, spec_list, **kw):
    """Catch-up that succeeds for every queued target with zero new posts.

    Resolves each queued spec back to its stored row so _run_summarize's refresh
    bookkeeping sees the targets as refreshed and digestion proceeds - an offline-safe
    stand-in for a real Telegram round-trip. Tasks are plain live specs or (spec, tid)
    tuples; anchored results stamp thread_id exactly like fetch.update_channel does.
    """
    fetch_calls.append(list(spec_list))
    rows = store_.list_channels()
    by_user = {(r["username"] or "").lower(): r for r in rows if r["username"]}
    by_id = {int(r["tg_id"]): r for r in rows}
    results = []
    for s in spec_list:
        spec, tid = s if isinstance(s, tuple) else (s, None)
        row = by_user.get(str(spec).lower()) if isinstance(spec, str) else by_id.get(int(spec))
        tg = int(row["tg_id"]) if row is not None else 0
        results.append(FetchResult(
            tg_id=tg, username=row["username"] if row else None,
            title=row["title"] if row else None, new_posts=0, thread_id=tid,
        ))
    return results, 0


dg._chat = lambda s, sys_p, user_c: "CLI digest body."

try:
    # A) summarize ALWAYS catches up first - even a channel fetched seconds ago; progress lines print
    TG3 = 1003
    store.add_channel(TG3, "freshchan", "Fresh Channel")
    store.set_channel_alias(TG3, "freshchan")   # v0.41: digest needs a token; own-name adoption keeps the old file name
    store.insert_posts(TG3, [(1, p_yest_real.start_utc.isoformat(), "post inside yesterday's window")])
    store.touch_fetched(TG3, dt.datetime.now(dt.timezone.utc).isoformat())
    cli_mod._fetch_phase = spy_success
    out_bufA = io.StringIO()
    with contextlib.redirect_stdout(out_bufA):
        rc = cli_mod.main(["telegram", "summarize", "--config", "config.toml", "--yesterday", "-c", "@freshchan"])
    stdout_a = out_bufA.getvalue()
    assert rc == 0, f"expected exit 0 for fresh channel, got {rc}"
    assert fetch_calls[-1] == ["freshchan"], f"summarize must catch up even freshly fetched channels: {fetch_calls}"
    assert "Period:" in stdout_a and "Catching up" in stdout_a and "generating digest" in stdout_a, \
        f"progress lines missing (period line / catch-up phase / pre-LLM line): {stdout_a!r}"
    f3 = settings.paths.out_dir / ylab / f"telegram_freshchan_{ylab}.md"
    assert f3.is_file() and "CLI digest body." in f3.read_text(), f"missing {f3}"

    # B) catch-up yields no result for a channel (per-channel failure) -> skipped with error, rc 1, no file
    TG4 = 1004
    store.add_channel(TG4, "stalechan", None)
    cli_mod._fetch_phase = spy_ok
    err_buf = io.StringIO()
    with contextlib.redirect_stderr(err_buf):
        rc = cli_mod.main(["telegram", "summarize", "--config", "config.toml", "--yesterday", "-c", "@stalechan"])
    assert fetch_calls[-1] == ["stalechan"], f"channel must be caught up first: {fetch_calls}"
    assert rc == 1, f"expected exit 1 for unrefreshable channel, got {rc}"
    assert not (settings.paths.out_dir / ylab / f"telegram_stalechan_{ylab}.md").exists(), "no output when refresh failed"

    # C) fetch phase dies outright -> the catch-up every target needs never happened: stored posts must
    # NOT be digested; clean error, rc 1, no file (summarizing unrefreshed data would mislead)
    TG5 = 1005
    store.add_channel(TG5, "freshchan2", "Fresh Channel 2")
    store.set_channel_alias(TG5, "freshchan2")   # v0.41: digest needs a token; own-name adoption keeps the old file name
    store.insert_posts(TG5, [(7, p_yest_real.start_utc.isoformat(), "another post in window")])
    cli_mod._fetch_phase = spy_raises
    err_bufC = io.StringIO()
    with contextlib.redirect_stderr(err_bufC):
        rc = cli_mod.main(["telegram", "summarize", "--config", "config.toml", "--yesterday", "-c", "@freshchan2"])
    assert rc == 1, f"expected exit 1 when the refresh dies, got {rc}"
    assert not (settings.paths.out_dir / ylab / f"telegram_freshchan2_{ylab}.md").exists(), \
        "stored posts must NOT be digested while their catch-up failed"
    assert "credentials/proxy" in err_bufC.getvalue(), err_bufC.getvalue()

    # D) unknown explicit channel -> never touches the network; clean error, rc 1
    n_calls_before_d = len(fetch_calls)
    err_buf2 = io.StringIO()
    with contextlib.redirect_stderr(err_buf2):
        rc = cli_mod.main(["telegram", "summarize", "--config", "config.toml", "--yesterday", "-c", "nosuchchan"])
    assert rc == 1, f"expected exit 1 for unknown channel, got {rc}"
    assert "not in the database" in err_buf2.getvalue(), err_buf2.getvalue()
    assert len(fetch_calls) == n_calls_before_d, "unknown channel must not trigger a fetch phase"

    # E) -f re-run regenerates an existing digest (overwrite; different model output) — default runs skip it
    cli_mod._fetch_phase = spy_success
    dg._chat = lambda s, sys_p, user_c: "CLI digest body (again)."
    rc = cli_mod.main(["telegram", "summarize", "--config", "config.toml", "--yesterday", "-c", "@freshchan", "-f"])
    assert rc == 0 and fetch_calls[-1] == ["freshchan"], f"-f run must catch up first: {fetch_calls}"
    assert "CLI digest body (again)." in f3.read_text(), "digest regenerated on -f re-run"

    # F) subscriptions listing (the merged channels/aliases surface): header table with counts +
    # freshness. No fill has run yet here, so every row falls back to its @username/tg<id> token.
    out_buf = io.StringIO()
    with contextlib.redirect_stdout(out_buf):
        rc = cli_mod.main(["telegram", "subscriptions", "--config", "config.toml"])
    listing = out_buf.getvalue()
    assert rc == 0 and "LAST FETCH" in listing and "freshchan" in listing and "never" in listing
    header = listing.splitlines()[0]
    assert "ALIAS" in header and "TITLE" in header and "POSTS" in header, header

    # G) default re-run skips a scope whose digest file already exists - no fetch phase call at all,
    # no LLM call, file untouched; the skip is reported on stdout and counted in Done
    TG_MIX = 1099
    store.add_channel(TG_MIX, "skipmix", "Skip Mix")
    store.set_channel_alias(TG_MIX, "skipmix")   # v0.41: digest needs a token; own-name adoption keeps the old file name
    store.insert_posts(TG_MIX, [(9, p_yest_real.start_utc.isoformat(), "mixed-run post")])

    cli_mod._fetch_phase = spy_success
    dg._chat = lambda s, sys_p, user_c: "MUST NOT BE CALLED (skip run)"
    n_before_g = len(fetch_calls)
    mtime3 = f3.stat().st_mtime_ns
    body3 = f3.read_text()
    out_bufG = io.StringIO()
    with contextlib.redirect_stdout(out_bufG):
        rc = cli_mod.main(["telegram", "summarize", "--config", "config.toml", "--yesterday", "-c", "@freshchan"])
    stdout_g = out_bufG.getvalue()
    assert rc == 0, f"skip run must exit 0: {stdout_g}"
    assert len(fetch_calls) == n_before_g, \
        f"existing digest must not trigger the fetch phase: {fetch_calls[n_before_g:]}"
    assert "exists \u2014 skipping (-f to regenerate)" in stdout_g and "1 skipped (digest exists)" in stdout_g, stdout_g
    assert f3.read_text() == body3 and f3.stat().st_mtime_ns == mtime3, "skipped digest file must be untouched"

    # H) -f regenerates an existing digest: catch-up runs, model output replaces the file
    dg._chat = lambda s, sys_p, user_c: "CLI digest body (forced)."
    rc = cli_mod.main(["telegram", "summarize", "--config", "config.toml", "--yesterday", "-c", "@freshchan", "-f"])
    assert rc == 0 and fetch_calls[-1] == ["freshchan"], f"-f must catch up + regenerate: {fetch_calls}"
    assert "CLI digest body (forced)." in f3.read_text(), "-f must overwrite the existing digest"

    # I) mixed run without -f: only the missing scope catches up and digests; the existing one skips
    dg._chat = lambda s, sys_p, user_c: "CLI digest body (mixed)."
    out_bufI = io.StringIO(); err_bufI = io.StringIO()
    with contextlib.redirect_stdout(out_bufI), contextlib.redirect_stderr(err_bufI):
        rc = cli_mod.main(["telegram", "summarize", "--config", "config.toml", "--yesterday", "-c", "@freshchan", "-c", "@skipmix"])
    stdout_i = out_bufI.getvalue()
    assert rc == 0, f"mixed skip/digest run must exit 0: {stdout_i}{err_bufI.getvalue()}"
    assert fetch_calls[-1] == ["skipmix"], f"only digested targets catch up: {fetch_calls}"
    fmix = settings.paths.out_dir / ylab / f"telegram_skipmix_{ylab}.md"
    assert fmix.is_file() and "CLI digest body (mixed)." in fmix.read_text(), \
        f"{fmix} missing\nstdout: {stdout_i!r}\nstderr: {err_bufI.getvalue()!r}"
    assert "1 digest(s) written, 1 skipped (digest exists)" in stdout_i, stdout_i

    # J) multi-day selection: exactly one catch-up covers the whole window, then per-day digests;
    # a re-run with both files present skips everything with zero network work (backfill idempotence)
    TG_MULT = 1098
    yday = p_yest_real.start_local.date()              # yesterday, system-local
    d_earlier = yday - dt.timedelta(days=1)            # the day before it
    tz_sys = p_yest_real.start_local.tzinfo
    store.add_channel(TG_MULT, "multichan", "Multi Day")
    store.set_channel_alias(TG_MULT, "multichan")   # v0.41: digest needs a token; own-name adoption keeps the old file name
    for mid, day, txt in ((1, d_earlier, "post on the earlier day"), (2, yday, "post on yesterday")):
        stamp = dt.datetime.combine(day, dt.time.min, tzinfo=tz_sys).astimezone(dt.timezone.utc).isoformat()
        store.insert_posts(TG_MULT, [(mid, stamp, txt)])

    cli_mod._fetch_phase = spy_success
    dg._chat = lambda s, sys_p, user_c: "CLI digest body (multi-day)."
    n_before_j = len(fetch_calls)
    out_bufJ = io.StringIO()
    with contextlib.redirect_stdout(out_bufJ):
        rc = cli_mod.main(["telegram", "summarize", "--config", "config.toml", "--last-days", "2", "-c", "@multichan"])
    stdout_j = out_bufJ.getvalue()
    assert rc == 0 and "Periods: 2 selected day(s)" in stdout_j, f"multi-day opener missing:\n{stdout_j!r}"
    assert fetch_calls[-1] == ["multichan"] and len(fetch_calls) == n_before_j + 1, \
        f"one catch-up must cover the whole window: {fetch_calls[n_before_j:]}"
    fj1 = settings.paths.out_dir / d_earlier.isoformat() / f"telegram_multichan_{d_earlier.isoformat()}.md"
    fj2 = settings.paths.out_dir / yday.isoformat() / f"telegram_multichan_{yday.isoformat()}.md"
    assert fj1.is_file() and fj2.is_file() and "2 digest(s) written" in stdout_j, \
        f"both days must be digested: {stdout_j!r}"

    dg._chat = lambda s, sys_p, user_c: "MUST NOT BE CALLED (multi-day skip run)"
    n_after_j = len(fetch_calls)
    out_bufJ2 = io.StringIO()
    with contextlib.redirect_stdout(out_bufJ2):
        rc = cli_mod.main(["telegram", "summarize", "--config", "config.toml", "--last-days", "2", "-c", "@multichan"])
    stdout_j2 = out_bufJ2.getvalue()
    assert rc == 0 and len(fetch_calls) == n_after_j, \
        f"backfill re-run over existing files must be network-free: {fetch_calls[n_after_j:]}"
    assert "2 skipped (digest exists)" in stdout_j2, stdout_j2

    # K) --range: inclusive two-date form, one catch-up covers both days, per-day files
    dg._chat = lambda s, sys_p, user_c: "CLI digest body (range)."
    out_bufK = io.StringIO()
    with contextlib.redirect_stdout(out_bufK):
        rc = cli_mod.main(["telegram", "summarize", "--config", "config.toml", "--range",
                           d_earlier.isoformat(), yday.isoformat(), "-c", "@multichan", "-f"])
    stdout_k = out_bufK.getvalue()
    assert rc == 0 and fetch_calls[-1] == ["multichan"], f"range run must catch up once: {fetch_calls}"
    assert "Periods: 2 selected day(s)" in stdout_k, stdout_k
    fk1 = settings.paths.out_dir / d_earlier.isoformat() / f"telegram_multichan_{d_earlier.isoformat()}.md"
    fk2 = settings.paths.out_dir / yday.isoformat() / f"telegram_multichan_{yday.isoformat()}.md"
    assert fk1.is_file() and fk2.is_file(), f"--range must write per-day files: {stdout_k!r}"
    assert "CLI digest body (range)." in fk1.read_text() and "2 digest(s) written" in stdout_k, stdout_k
    assert "digest written to" in stdout_k, f"normal narration incl. the path belongs on stdout: {stdout_k!r}"

    # K2) existing per-day files without -f -> skip, zero fetch/LLM calls, files untouched
    dg._chat = lambda s, sys_p, user_c: "MUST NOT BE CALLED (range skip run)"
    n_before_k2 = len(fetch_calls)
    body_k1 = fk1.read_text()
    out_bufK2 = io.StringIO()
    with contextlib.redirect_stdout(out_bufK2):
        rc = cli_mod.main(["telegram", "summarize", "--config", "config.toml", "--range",
                           d_earlier.isoformat(), yday.isoformat(), "-c", "@multichan"])
    stdout_k2 = out_bufK2.getvalue()
    assert rc == 0 and len(fetch_calls) == n_before_k2, \
        f"existing range files must not trigger the fetch phase: {fetch_calls[n_before_k2:]}"
    assert "2 skipped (digest exists)" in stdout_k2, stdout_k2
    assert fk1.read_text() == body_k1, "skipped range file must be untouched"

    # K3) -f refreshes per-day files: catch-up runs and model output replaces them
    dg._chat = lambda s, sys_p, user_c: "CLI digest body (range forced)."
    rc = cli_mod.main(["telegram", "summarize", "--config", "config.toml", "--range",
                       d_earlier.isoformat(), yday.isoformat(), "-c", "@multichan", "-f"])
    assert rc == 0 and fetch_calls[-1] == ["multichan"], f"-f range run must catch up: {fetch_calls}"
    assert "CLI digest body (range forced)." in fk1.read_text() \
        and "CLI digest body (range forced)." in fk2.read_text(), "-f must overwrite range day files"

    # L) --last-hours: rolling window writes under out/last-<N>h/ and bypasses the skip gate —
    # a re-run regenerates (catch-up + new model output) even though the file already exists
    store.insert_posts(TG3, [(99, dt.datetime.now(dt.timezone.utc).isoformat(), "just-now post")])
    cli_mod._fetch_phase = spy_success
    dg._chat = lambda s, sys_p, user_c: "CLI digest body (last-hours)."
    out_bufL = io.StringIO()
    with contextlib.redirect_stdout(out_bufL):
        rc = cli_mod.main(["telegram", "summarize", "--config", "config.toml", "--last-hours", "2", "-c", "@freshchan"])
    fh = settings.paths.out_dir / "last-2h" / "telegram_freshchan_last-2h.md"
    assert rc == 0 and fetch_calls[-1] == ["freshchan"] and fh.is_file(), f"hour digest missing:\n{out_bufL.getvalue()!r}"
    assert "last 2 hours" in out_bufL.getvalue() and "CLI digest body (last-hours)." in fh.read_text()
    dg._chat = lambda s, sys_p, user_c: "CLI digest body (last-hours again)."
    out_bufL2 = io.StringIO()
    with contextlib.redirect_stdout(out_bufL2):
        rc = cli_mod.main(["telegram", "summarize", "--config", "config.toml", "--last-hours", "2", "-c", "@freshchan"])
    assert rc == 0 and fetch_calls[-1] == ["freshchan"], "--last-hours must bypass the skip gate"
    assert "CLI digest body (last-hours again)." in fh.read_text(), "hour digest must regenerate on re-run"

    # M) --stdout: full digest text on stdout, narration on stderr, file still written
    dg._chat = lambda s, sys_p, user_c: "CLI digest body (stdout)."
    out_bufM = io.StringIO(); err_bufM = io.StringIO()
    with contextlib.redirect_stdout(out_bufM), contextlib.redirect_stderr(err_bufM):
        rc = cli_mod.main(["telegram", "summarize", "--config", "config.toml", "--yesterday",
                           "-c", "@freshchan", "-f", "--stdout"])
    out_m, err_m = out_bufM.getvalue(), err_bufM.getvalue()
    assert rc == 0 and "# freshchan — digest" in out_m and "CLI digest body (stdout)." in out_m \
        and "## Posts" in out_m, f"stdout must carry the full digest:\n{out_m!r}"
    assert "Period: Thu" in err_m and "generating digest" in err_m \
        and "Period: Thu 2026-12-24\n" not in out_m and "generating digest" not in out_m, \
        f"narration must move to stderr (the digest header's own '- Period:' line stays):\n{out_m!r}\n---\n{err_m!r}"
    assert "Done: 1 digest(s) written and printed" in err_m, err_m
    assert "CLI digest body (stdout)." in f3.read_text(), "--stdout must not suppress the file"

    # N) --no-file implies --stdout: digest prints, file untouched (skip gate bypassed — no -f needed)
    body_before_n = fmix.read_text(); mtime_n = fmix.stat().st_mtime_ns
    dg._chat = lambda s, sys_p, user_c: "CLI digest body (no-file)."
    out_bufN = io.StringIO(); err_bufN = io.StringIO()
    with contextlib.redirect_stdout(out_bufN), contextlib.redirect_stderr(err_bufN):
        rc = cli_mod.main(["telegram", "summarize", "--config", "config.toml", "--yesterday",
                           "-c", "@skipmix", "--no-file"])
    assert rc == 0 and "CLI digest body (no-file)." in out_bufN.getvalue(), out_bufN.getvalue()
    assert "Done: 1 digest(s) printed" in err_bufN.getvalue(), err_bufN.getvalue()
    assert fmix.read_text() == body_before_n and fmix.stat().st_mtime_ns == mtime_n, \
        "--no-file must not touch the existing file"

    # O) --tts: spoken prose on stdout only — no header, no history, no file written
    #    (implies --no-file, so the existing f3 artifact must stay untouched)
    tts_sys_cli: list[str] = []
    def tts_cli_chat(s_, sys_p, user_c):
        tts_sys_cli.append(sys_p)
        return "CLI digest body (tts)."
    dg._chat = tts_cli_chat
    body_before_o = f3.read_text(); mtime_o = f3.stat().st_mtime_ns
    out_bufO = io.StringIO(); err_bufO = io.StringIO()
    with contextlib.redirect_stdout(out_bufO), contextlib.redirect_stderr(err_bufO):
        rc = cli_mod.main(["telegram", "summarize", "--config", "config.toml", "--yesterday",
                           "-c", "@freshchan", "--tts"])
    assert rc == 0 and "CLI digest body (tts)." in out_bufO.getvalue(), out_bufO.getvalue()
    assert "# freshchan — digest" not in out_bufO.getvalue() and "## Posts" not in out_bufO.getvalue(), \
        "--tts output must have no header and no posts tail"
    assert "plain prose paragraphs only" in tts_sys_cli[-1] and "Do NOT cite" in tts_sys_cli[-1], tts_sys_cli[-1]
    assert "lead-in sentence naming the window and the source explicitly" in tts_sys_cli[-1], tts_sys_cli[-1]
    assert "---" not in out_bufO.getvalue(), "--tts separates digests by lead-in, never by ---"
    assert "Done: 1 digest(s) printed" in err_bufO.getvalue(), err_bufO.getvalue()
    assert f3.read_text() == body_before_o and f3.stat().st_mtime_ns == mtime_o, \
        "--tts implies --no-file: the existing digest file must be untouched"

    # O2) the retired --no-history flag dies in argparse outright (rc 2), like other removed flags
    try:
        with contextlib.redirect_stderr(io.StringIO()):
            cli_mod.main(["telegram", "summarize", "--config", "config.toml", "--yesterday", "--no-history"])
        raise AssertionError("--no-history must be rejected by argparse")
    except SystemExit as exc:
        assert exc.code == 2, exc.code

finally:
    cli_mod._fetch_phase = real_fetch_phase
    dg._chat = real_chat3

print("PASS CLI: always-on catch-up + progress lines, unrefreshable skip, dead-fetch-phase skip,"
      " unknown channel untouched, overwrite re-run, skip-existing-files default + -f overwrite,"
      " mixed run fetches only digested targets, multi-day split (one catch-up/window + network-free"
      " backfill re-run) + --range two-date form, subscriptions list (header table with counts + freshness)")

# ------------------------------------------------- local-time display ---------
expected_local = dt.datetime.fromisoformat("2026-12-18T21:41:50+00:00").astimezone().strftime("%Y-%m-%d %H:%M")
got_local = cli_mod._fmt_ts("2026-12-18T21:41:50.211160+00:00")
assert got_local == expected_local, \
    f"stored UTC must render system-local (day-crossing case): {got_local!r} != {expected_local!r}"
assert cli_mod._fmt_ts(None) == "-" and cli_mod._fmt_ts("") == "-", "empty stamps stay '-'"
naive_expected = dt.datetime.fromisoformat("2026-12-18T21:41:50").replace(tzinfo=dt.timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M")
assert cli_mod._fmt_ts("2026-12-18T21:41:50") == naive_expected, "legacy naive stamps are read as UTC"
assert cli_mod._fmt_ts("garbage") == "garbage", "unparseable values shown verbatim, never guessed at"
print("PASS _fmt_ts renders stored timestamps system-local (UTC lives in the DB only)")

# --------------------------------------------- subscription removal (`unsub`) ----
TG6 = 1006
store.add_channel(TG6, "removable", "Removable Channel")
store.insert_posts(TG6, [(5, p_yest_real.start_utc.isoformat(), "doomed post")])

# atomicity: unknown spec mixed with a valid one -> exit 2, NOTHING removed
err_buf3 = io.StringIO()
with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err_buf3):
    rc = cli_mod.main(["telegram", "unsub", "--config", "config.toml", "-c", "@removable", "-c", "nosuchchan"])
assert rc == 2, f"expected exit 2 for unknown removal spec, got {rc}"
assert "nothing removed" in err_buf3.getvalue(), err_buf3.getvalue()
assert any(r["tg_id"] == TG6 for r in store.list_channels()), "valid channel must survive when another spec fails"

# dedupe across spec forms (@name + numeric id of same channel) -> one removal; posts cascade-delete
out_buf3 = io.StringIO()
with contextlib.redirect_stdout(out_buf3):
    rc = cli_mod.main(["telegram", "unsub", "--config", "config.toml", "-c", "@removable", "-c", str(TG6)])
assert rc == 0, f"expected exit 0, got {rc}"
assert not any(r["tg_id"] == TG6 for r in store.list_channels()), "channel row must be gone"
n_posts = store.conn.execute("SELECT COUNT(*) FROM posts WHERE channel_tg_id = ?", (TG6,)).fetchone()[0]
assert n_posts == 0, f"posts must cascade-delete via FK, {n_posts} left behind"
assert out_buf3.getvalue().count("Removed @removable") == 1, "duplicate specs must dedupe to one removal"

# numeric-id-only removal; digest files in out/ are NOT touched by removal. First give the doomed
# channel a real digest artifact (pure-DB, stubbed model) so its deletion proves written digests
# survive as user artifacts (rules 9/12).
dg_prev_chat = dg._chat
dg._chat = lambda s, sys_p, user_c: "kept body."
_, f5 = dg.summarize_channel(settings, store, TG5, "freshchan2", "Fresh Channel 2", p_yest_real)
dg._chat = dg_prev_chat
assert f5 is not None and f5.is_file(), "fixture digest must exist before removal"
with contextlib.redirect_stdout(io.StringIO()):
    rc = cli_mod.main(["telegram", "unsub", "--config", "config.toml", "-c", str(TG5)])
assert rc == 0 and not any(r["tg_id"] == TG5 for r in store.list_channels()), "numeric-id removal failed"
assert f5.is_file(), "removal must keep existing digests in out/"

print("PASS telegram unsub: atomic validation, FK cascade, spec dedupe, out/ preserved (subs --remove retired in argparse)")

# ------------------------------------------- fetch window / update catch-up ----
import tgdigest.fetch as fmod  # noqa: E402


class FakeMsg:
    def __init__(self, mid, text="post"):
        self.id = mid
        self.text = text
        self.date = dt.datetime(2026, 12, 15, 12, 0, tzinfo=dt.timezone.utc)


class FakeClient:
    """Stub Telethon client recording the iter_messages kwargs."""

    def __init__(self, messages):
        self.messages = messages
        self.calls = []

    def iter_messages(self, entity, min_id=None, limit=None, **extra):
        # reply_to rides along only for topic-scoped imports; the recorded dict keeps its exact
        # {min_id, limit} shape otherwise so earlier pins stay valid.
        self.calls.append({"min_id": min_id, "limit": limit} | extra)

        async def gen():
            for m in self.messages:
                yield m

        return gen()

    async def disconnect(self):  # telegram lifecycle verb used by the CLI's subscribe phase
        pass


def make_fake_resolve(tg_id, username="modetest", title=None):
    async def fake_resolve(client, spec):
        return SimpleNamespace(id=tg_id, username=username, title=title)
    return fake_resolve


real_resolve = fmod.resolve_channel
TG7 = 1007
s_lim3 = dc_replace(settings, digest=dc_replace(settings.digest, fetch_limit=3))

try:
    # window fetch: newest N regardless of stored state; no bookmark filter
    store.add_channel(TG7, "modetest", None)
    fmod.resolve_channel = make_fake_resolve(TG7)
    fc = FakeClient([FakeMsg(6), FakeMsg(7), FakeMsg(8)])
    res = asyncio.run(fmod.fetch_channel(fc, store, s_lim3, "modetest"))
    # Telethon's own sentinel semantics (verified against installed telethon source):
    # min_id=0 = no lower bound; limit=None = whole history. min_id must never be None
    # or the real client raises TypeError on its first message comparison.
    assert fc.calls == [{"min_id": 0, "limit": 3}], f"window fetch kwargs: {fc.calls}"
    assert res.new_posts == 3

    # limit 0 -> unlimited window (the full-history import path)
    fc0 = FakeClient([FakeMsg(9)])
    asyncio.run(fmod.fetch_channel(fc0, store, dc_replace(settings, digest=dc_replace(settings.digest, fetch_limit=0)), "modetest"))
    assert fc0.calls == [{"min_id": 0, "limit": None}], f"limit-0 window kwargs: {fc0.calls}"

    row7 = next(r for r in store.list_channels() if r["tg_id"] == TG7)
    assert row7["last_fetched_at"], "fetch must stamp last_fetched_at"
    assert store.max_message_id(TG7) == 9, "bookmark should be the newest stored id"

    # catch-up: everything above the bookmark, uncapped (4 new posts > fetch_limit of 3)
    fc2 = FakeClient([FakeMsg(10), FakeMsg(11), FakeMsg(12), FakeMsg(13)])
    res2 = asyncio.run(fmod.update_channel(fc2, store, s_lim3, "modetest"))
    assert fc2.calls == [{"min_id": 9, "limit": None}], f"catch-up kwargs: {fc2.calls}"
    assert res2.new_posts == 4, "catch-up must never be capped by fetch_limit"

    # catch-up on an unknown channel -> clean ConfigError with guidance; no implicit import
    TG8 = 1008
    fmod.resolve_channel = make_fake_resolve(TG8, username="ghost")
    try:
        asyncio.run(fmod.update_channel(FakeClient([]), store, settings, "ghost"))
        raise AssertionError("update on unknown channel should raise ConfigError")
    except ConfigError as exc:
        assert "telegram fetch -c" in str(exc), str(exc)
    assert not any(r["tg_id"] == TG8 for r in store.list_channels()), "failed update must not add a channel row"

    # stored-but-POSTLESS channel (the manifest-import case): WINDOW bootstrap — newest fetch_limit posts
    # (rule 8's named empty-state exception, v0.44.0), narrated on stdout; later passes are ordinary uncapped catch-up.
    TG_BF = 7513
    store.add_channel(TG_BF, "freshimport", None)
    fmod.resolve_channel = make_fake_resolve(TG_BF, username="freshimport")
    fc9 = FakeClient([FakeMsg(1), FakeMsg(2), FakeMsg(3), FakeMsg(4)])
    out_bf = io.StringIO()
    with contextlib.redirect_stdout(out_bf):
        res9 = asyncio.run(fmod.update_channel(fc9, store, s_lim3, "freshimport"))
    bf_note = out_bf.getvalue()
    assert fc9.calls == [{"min_id": 0, "limit": 3}], f"empty-bookmark bootstrap must be window-shaped at fetch_limit: {fc9.calls}"
    assert res9.new_posts == 4 and store.max_message_id(TG_BF) == 4
    assert "window bootstrap" in bf_note and "fetch_limit" in bf_note, f"bootstrap must narrate itself on stdout: {bf_note!r}"
    # the next pass is an ordinary catch-up off the new bookmark — never re-bootstraps, never capped
    fc9b = FakeClient([FakeMsg(5)])
    out_bf2 = io.StringIO()
    with contextlib.redirect_stdout(out_bf2):
        res9b = asyncio.run(fmod.update_channel(fc9b, store, s_lim3, "freshimport"))
    assert fc9b.calls == [{"min_id": 4, "limit": None}], f"post-bootstrap catch-up kwargs: {fc9b.calls}"
    assert res9b.new_posts == 1 and "window bootstrap" not in out_bf2.getvalue(), (res9b.new_posts, out_bf2.getvalue())

    # fetch_limit = 0 => the bootstrap becomes an UNLIMITED window (full history on demand)
    TG_BF0 = 7514
    store.add_channel(TG_BF0, "zerolimit", None)
    fmod.resolve_channel = make_fake_resolve(TG_BF0, username="zerolimit")
    fc9z = FakeClient([FakeMsg(1), FakeMsg(2)])
    out_bf0 = io.StringIO()
    s_lim0 = dc_replace(settings, digest=dc_replace(settings.digest, fetch_limit=0))
    with contextlib.redirect_stdout(out_bf0):
        asyncio.run(fmod.update_channel(fc9z, store, s_lim0, "zerolimit"))
    assert fc9z.calls == [{"min_id": 0, "limit": None}], f"fetch_limit=0 bootstrap must be uncapped: {fc9z.calls}"
    assert "unlimited window" in out_bf0.getvalue(), out_bf0.getvalue()

    # the topic-anchored guard STAYS (rule 8): a stored channel whose topic has nothing stamped yet is still a clean ConfigError
    try:
        asyncio.run(fmod.update_channel(FakeClient([]), store, s_lim3, "freshimport", thread_id=501))
        raise AssertionError("anchored update on an unstamped topic should raise ConfigError")
    except ConfigError as exc:
        assert "import its window" in str(exc) and "telegram fetch -c" in str(exc), str(exc)

    # CLI wiring: update -> catchup mode, fetch -> window mode (spy records the mode kwarg)
    modes = []

    async def spy_mode(settings_, store_, spec_list, **kw):
        modes.append(kw.get("mode"))
        return [], 0

    real_phase2 = cli_mod._fetch_phase
    cli_mod._fetch_phase = spy_mode
    with contextlib.redirect_stdout(io.StringIO()):
        rc = cli_mod.main(["telegram", "update", "--config", "config.toml", "-c", "@modetest"])
    assert rc == 0 and modes[-1] == "catchup", f"update must use catch-up mode: {modes}"
    with contextlib.redirect_stdout(io.StringIO()):
        rc = cli_mod.main(["telegram", "fetch", "--config", "config.toml", "-c", "@modetest"])
    assert rc == 0 and modes[-1] == "window", f"fetch must use window mode: {modes}"

    # update with an unknown explicit spec -> validated before any network work, exit 2
    err_buf4 = io.StringIO()
    with contextlib.redirect_stderr(err_buf4):
        rc = cli_mod.main(["telegram", "update", "--config", "config.toml", "-c", "ghostchan"])
    assert rc == 2 and "not in the database" in err_buf4.getvalue(), (rc, err_buf4.getvalue())

    # v0.45: --limit is RETIRED — argparse rejects it outright on every leaf that ever carried one,
    # and window depth has exactly ONE source now: [digest].fetch_limit, overridable per-invocation
    # via TGDIGEST_FETCH_LIMIT (env wins; 0 = unlimited). Garbage/negative env values are clean rc-2.
    err_buf5 = io.StringIO()
    try:
        with contextlib.redirect_stderr(err_buf5):
            cli_mod.main(["telegram", "fetch", "--config", "config.toml", "-c", "@modetest", "--limit", "5"])
        raise AssertionError("--limit must be rejected by argparse outright (hard removal, no hidden alias)")
    except SystemExit as exc:
        assert exc.code == 2 and "unrecognized arguments" in err_buf5.getvalue(), (exc.code, err_buf5.getvalue())

    lim_saved = os.environ.get("TGDIGEST_FETCH_LIMIT")
    try:
        os.environ["TGDIGEST_FETCH_LIMIT"] = "7"
        assert load_settings("config.toml").digest.fetch_limit == 7, \
            "TGDIGEST_FETCH_LIMIT must beat [digest].fetch_limit in the config file"
        os.environ["TGDIGEST_FETCH_LIMIT"] = "0"
        assert load_settings("config.toml").digest.fetch_limit == 0, "env value 0 (unlimited) must survive parsing"
        for bad in ("-3", "abc"):
            os.environ["TGDIGEST_FETCH_LIMIT"] = bad
            err_bad = io.StringIO()
            with contextlib.redirect_stderr(err_bad):
                rc = cli_mod.main(["telegram", "update", "--config", "config.toml", "-c", "@modetest"])
            assert rc == 2 and "TGDIGEST_FETCH_LIMIT" in err_bad.getvalue(), (bad, rc, err_bad.getvalue())
    finally:
        if lim_saved is None:
            os.environ.pop("TGDIGEST_FETCH_LIMIT", None)
        else:
            os.environ["TGDIGEST_FETCH_LIMIT"] = lim_saved
finally:
    fmod.resolve_channel = real_resolve
    cli_mod._fetch_phase = real_phase2

print("PASS fetch/update modes: window kwargs, uncapped catch-up, empty-bookmark WINDOW bootstrap at fetch_limit (stdout narration; 0 = unlimited; resume uncapped, no re-bootstrap), limit-0 import, unknown-channel + topic-guard pins, CLI wiring, --limit retired in argparse with TGDIGEST_FETCH_LIMIT as the single env knob (env beats config; garbage/negative rc 2)")

# Provider namespaces: every command now lives under `tgdigest telegram ...`; the bare top-level
# forms are a clean cut — argparse rejects each with usage + exit 2. The two GLOBAL top-level leaves (`update`, `summarize`)
# are deliberate exceptions — pinned end-to-end in the global-commands section below.
for legacy in ("login", "fetch", "topics", "view", "aliases", "channels"):
    try:
        with contextlib.redirect_stderr(io.StringIO()):
            cli_mod.main([legacy, "--config", "config.toml"])
        raise AssertionError(f"bare {legacy!r} must be gone after the namespace restructure")
    except SystemExit as exc:
        assert exc.code == 2, (legacy, exc.code)
print("PASS provider namespaces: targeted commands nested under `telegram`; bare telegram-only forms exit 2"
      " (global update/summarize pinned in the global-commands section)")

# Removed listing commands are a clean cut too: telegram aliases/channels and board aliases no longer
# exist — argparse rejects each leaf with usage + exit 2 (no deprecation shims). v0.52 renamed the
# telegram `topics` manager and v0.54 folded the resulting `filters` leaf into `telegram subs -e`,
# taking BOTH old names down the same path (pinned here as removed; the edit mode is pinned in its own
# section below); the BARE top-level forms stay rejected like every other targeted command.
for removed in (("telegram", "aliases"), ("telegram", "channels"), ("telegram", "topics"), ("telegram", "filters"), ("board", "aliases")):
    try:
        with contextlib.redirect_stderr(io.StringIO()):
            cli_mod.main([*removed, "--config", "config.toml"])
        raise AssertionError(f"`{' '.join(removed)}` must be gone after the cleanup")
    except SystemExit as exc:
        assert exc.code == 2, (removed, exc.code)
print("PASS removed commands: telegram aliases/channels/topics/filters + board aliases exit 2 at argparse")

# v0.54 guard: `-c SPEC` without `-e` is refused before any work — plain subs stays a read-only listing
err_ge = io.StringIO()
with contextlib.redirect_stderr(err_ge):
    rc_ge = cli_mod.main(["telegram", "subs", "--config", "config.toml", "-c", "topman"])
assert rc_ge == 2 and "--edit" in err_ge.getvalue(), (rc_ge, err_ge.getvalue())

# ---------------------------------------------------------- spec resolution ----
# Numeric specs are ambiguous in Telethon (a bare int is only ever PeerUser), so resolve probes
# user -> PeerChannel -> PeerChat; external "-100..." supergroup ids normalize to internal peer ids.
from telethon import types as tg_types  # noqa: E402

assert fmod.normalize_channel_spec("-1001335406616") == 1335406616  # external -> internal peer id
assert fmod.normalize_channel_spec(2001) == 2001                    # int passthrough


class ResolveClient(FakeClient):
    """Fake with get_entity keyed by candidate kind; mirrors Telethon's not-found ValueError."""

    def __init__(self, mapping, messages=()):
        super().__init__(list(messages))
        self.mapping = mapping
        self.seen = []

    async def get_entity(self, cand):
        if isinstance(cand, int):
            key = ("user", cand)
        elif isinstance(cand, tg_types.PeerChannel):
            key = ("chan", cand.channel_id)
        elif isinstance(cand, tg_types.PeerChat):
            key = ("chat", cand.chat_id)
        else:
            key = ("name", str(cand))
        self.seen.append(key)
        if key not in self.mapping:
            raise ValueError(f"Could not find the input entity for {cand}")
        return self.mapping[key]


# numeric id that is only a channel peer (the private-group repro): probes past failed PeerUser
rc_a = ResolveClient({("chan", 2001): tg_types.Channel(id=2001, title="Private Group", photo=None, date=None)},
                     messages=[FakeMsg(5)])
res_a = asyncio.run(fmod.fetch_channel(rc_a, store, settings, 2001))
assert res_a.tg_id == 2001 and rc_a.seen == [("user", 2001), ("chan", 2001)], (res_a, rc_a.seen)

# basic group: PeerChannel misses, PeerChat hits
rc_b = ResolveClient({("chat", 2002): tg_types.Chat(id=2002, title="Basic Group", photo=None, participants_count=3, date=None, version=1)},
                     messages=[FakeMsg(6)])
res_b = asyncio.run(fmod.fetch_channel(rc_b, store, settings, 2002))
assert res_b.tg_id == 2002 and rc_b.seen[:2] == [("user", 2002), ("chan", 2002)] and ("chat", 2002) in rc_b.seen

# unknown numeric id -> clean ConfigError, no Telethon doc-URL leak
try:
    asyncio.run(fmod.fetch_channel(ResolveClient({}), store, settings, 2004))
    raise AssertionError("unresolvable id should raise ConfigError")
except ConfigError as exc:
    assert "docs.telethon.dev" not in str(exc) and "channel/chat peer" in str(exc), str(exc)

# numeric id of a real user -> DM rejection with clear wording
try:
    asyncio.run(fmod.fetch_channel(ResolveClient({("user", 2005): tg_types.User(id=2005)}), store, settings, 2005))
    raise AssertionError("DM account should be rejected")
except ConfigError as exc:
    assert "private user account" in str(exc), str(exc)

# unknown username string -> clean error naming the spec
try:
    asyncio.run(fmod.fetch_channel(ResolveClient({}), store, settings, "nosuchchan"))
    raise AssertionError("unknown username should raise ConfigError")
except ConfigError as exc:
    assert "nosuchchan" in str(exc) and "docs.telethon.dev" not in str(exc), str(exc)

print("PASS spec resolution: numeric peer probing (user/channel/chat), -100 external ids, clean DM/missing-entity errors")

# ------------------------------------------------------------------------- view ----
TG9 = 1009
iso_a = dt.datetime(2026, 12, 15, 12, 0, tzinfo=dt.timezone.utc).isoformat()
store.add_channel(TG9, "titledchan", "Titled Channel")
store.insert_posts(TG9, [
    (1, iso_a, "hello world"),
    (2, iso_a, ""),                               # media-only -> skipped, counted
    (3, iso_a, "**bold** _em_ stays verbatim"),   # markdown passthrough test
])
store.add_channel(1010, "emptychan", None)

out_buf6 = io.StringIO()
with contextlib.redirect_stdout(out_buf6):
    rc = cli_mod.main(["telegram", "view", "--config", "config.toml", "-c", "@titledchan"])
assert rc == 0, f"expected exit 0, got {rc}"
s_view = out_buf6.getvalue()
assert "@titledchan (Titled Channel) — 2 post(s), oldest first · 1 media-only skipped" in s_view, s_view
assert "#1 | 2026-12-15" in s_view and "hello world" in s_view, s_view
assert "hello world\n\n[#3 |" in s_view, "posts must be separated by a blank line in plain mode"
assert "**bold** _em_ stays verbatim" in s_view, s_view
assert "(no text" not in s_view, "media-only posts must be skipped entirely, not marked"

# dedupe across spec forms (@name + numeric id of same channel) -> one section; modetest has 8 stored posts
out_buf7 = io.StringIO()
with contextlib.redirect_stdout(out_buf7):
    rc = cli_mod.main(["telegram", "view", "--config", "config.toml", "-c", "@modetest", "-c", str(TG7)])
s_view2 = out_buf7.getvalue()
assert rc == 0 and s_view2.count("post(s), oldest first") == 1, f"specs must dedupe: {s_view2}"
assert "@modetest — 8 post(s)" in s_view2, s_view2

# unknown spec mixed with a valid one -> exit 2, NOTHING printed (validate-all-first)
err_buf6 = io.StringIO()
out_buf8 = io.StringIO()
with contextlib.redirect_stdout(out_buf8), contextlib.redirect_stderr(err_buf6):
    rc = cli_mod.main(["telegram", "view", "--config", "config.toml", "-c", "@titledchan", "-c", "nosuchchan"])
assert rc == 2, f"expected exit 2 for unknown view spec, got {rc}"
assert "not in the database" in err_buf6.getvalue(), err_buf6.getvalue()
assert out_buf8.getvalue() == "", "failed validation must not print any posts"

# empty stored channel -> friendly note, exit 0
out_buf9 = io.StringIO()
with contextlib.redirect_stdout(out_buf9):
    rc = cli_mod.main(["telegram", "view", "--config", "config.toml", "-c", "@emptychan"])
assert rc == 0 and "@emptychan — no posts stored" in out_buf9.getvalue(), out_buf9.getvalue()

# missing -c -> argparse usage error, exit 2
try:
    cli_mod.main(["telegram", "view", "--config", "config.toml"])
    raise AssertionError("view without -c should fail with SystemExit(2)")
except SystemExit as exc:
    assert exc.code == 2, f"expected exit 2, got {exc.code}"

# all-media channel (incl. whitespace-only text) -> counted note, nothing else shown
TG12 = 1012
store.add_channel(TG12, "allmedia", None)
store.insert_posts(TG12, [(1, iso_a, ""), (2, iso_a, "   ")])
out_buf10 = io.StringIO()
with contextlib.redirect_stdout(out_buf10):
    rc = cli_mod.main(["telegram", "view", "--config", "config.toml", "-c", "@allmedia"])
assert rc == 0 and "@allmedia — no text posts stored (2 media-only)" in out_buf10.getvalue(), out_buf10.getvalue()

# time selectors filter stored rows (pure DB, no catch-up): --day shows only that day's posts
out_vd = io.StringIO()
with contextlib.redirect_stdout(out_vd):
    rc = cli_mod.main(["telegram", "view", "--config", "config.toml", "-c", "@testchannel", "--day", "2026-12-15"])
assert rc == 0 and "testchannel (Test Channel) — 2 post(s)" in out_vd.getvalue() \
    and "exactly at start" in out_vd.getvalue() and "mid-period" in out_vd.getvalue(), out_vd.getvalue()
assert "exactly at end" not in out_vd.getvalue() and "before period" not in out_vd.getvalue(), \
    "--day must exclude posts outside the window"
out_vd2 = io.StringIO()
with contextlib.redirect_stdout(out_vd2):
    rc = cli_mod.main(["telegram", "view", "--config", "config.toml", "-c", "@testchannel", "--day", "2026-12-14"])
assert rc == 0 and "testchannel (Test Channel) — 1 post(s)" in out_vd2.getvalue() and "before period — excluded" in out_vd2.getvalue(), \
    out_vd2.getvalue()
out_vd3 = io.StringIO()
with contextlib.redirect_stdout(out_vd3):
    rc = cli_mod.main(["telegram", "view", "--config", "config.toml", "-c", "@testchannel", "--day", "2026-12-10"])
assert rc == 0 and "testchannel (Test Channel) — no posts in the selected period" in out_vd3.getvalue(), out_vd3.getvalue()
err_vd = io.StringIO()
with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err_vd):
    rc = cli_mod.main(["telegram", "view", "--config", "config.toml", "-c", "@testchannel",
                       "--day", "2026-12-15", "--yesterday"])
assert rc == 2 and "exactly one" in err_vd.getvalue(), (rc, err_vd.getvalue())  # two selectors -> PeriodError

# markdown mode: H1 header + bare `### <id>` headings with italic timestamp lines
# (the same shared renderer digests append as their posts section), no --- separators
# (headings delimit posts), verbatim unescaped passthrough
out_md = io.StringIO()
with contextlib.redirect_stdout(out_md):
    rc = cli_mod.main(["telegram", "view", "--config", "config.toml", "-M", "-c", "@titledchan"])
s_md = out_md.getvalue()
assert rc == 0, f"expected exit 0, got {rc}"
assert s_md.startswith("# @titledchan (Titled Channel) — 2 post(s), oldest first · 1 media-only skipped"), s_md
# post 1 and 3 both at 12:00 UTC -> MSK 15:00; heading is a bare `### <id>` plain structure target
assert "### 1\n\n*2026-12-15 15:00*\n\n" in s_md and "### 3\n\n*2026-12-15 15:00*" in s_md, s_md
assert "**bold** _em_ stays verbatim" in s_md, "markdown text must pass through unescaped"
assert "---" not in s_md, "headings delimit posts; no --- separators expected"
assert "(no text" not in s_md

print("PASS view: oldest-first + blank-line spacing, media-only skip note, all-media channel, markdown structure/verbatim, spec dedupe, validate-all-first")

# Interior blank lines inside one message collapse on every shared-render surface (view plain/-M,
# digest tail + prompt); storage keeps the raw text — render-time normalization only.
TG_COLL = 1097
raw_body = "**Recipe.**\n\nSecond paragraph.\n   \nThird line"
flat_body = "**Recipe.**\nSecond paragraph.\nThird line"
store.add_channel(TG_COLL, "collapsechan", "Collapse Chan")
store.set_channel_alias(TG_COLL, "collapsechan")   # v0.41: digest needs a token; own-name adoption keeps the old file name
store.insert_posts(TG_COLL, [(1, iso_a, raw_body)])

out_cp = io.StringIO()
with contextlib.redirect_stdout(out_cp):
    rc = cli_mod.main(["telegram", "view", "--config", "config.toml", "-c", "@collapsechan"])
assert rc == 0 and flat_body in out_cp.getvalue(), out_cp.getvalue()
assert "**Recipe.**\n\n" not in out_cp.getvalue(), f"plain view must collapse interior blank lines: {out_cp.getvalue()!r}"

out_cm = io.StringIO()
with contextlib.redirect_stdout(out_cm):
    rc = cli_mod.main(["telegram", "view", "--config", "config.toml", "-M", "-c", "@collapsechan"])
assert rc == 0 and flat_body in out_cm.getvalue(), out_cm.getvalue()
assert "**Recipe.**\n\n" not in out_cm.getvalue(), f"-M view must collapse interior blank lines: {out_cm.getvalue()!r}"

# digest tail + prompt share the same normalization (post_line / _markdown_block)
captured_coll = []
prev_chat_coll = dg._chat


def chat_coll(s_, sys_p, user_c):
    captured_coll.append(user_c)
    return "Body (#1)."


dg._chat = chat_coll
_, p_coll = dg.summarize_channel(settings, store, TG_COLL, "collapsechan", "Collapse Chan", period)
dg._chat = prev_chat_coll
assert p_coll is not None and flat_body in p_coll.read_text(), f"digest tail must collapse too: {p_coll}"
assert "**Recipe.**\n\n" not in captured_coll[-1], f"prompt must carry collapsed text: {captured_coll[-1]!r}"

# storage untouched: the raw post keeps its blank lines
raw_row = store.conn.execute("SELECT text FROM posts WHERE channel_tg_id=? AND message_id=1", (TG_COLL,)).fetchone()
assert raw_row[0] == raw_body, "stored text must keep its original blank lines"

print("PASS interior-blank-line collapsing: plain view, -M, digest tail + prompt all flat; storage untouched")

# pipe safety on a big channel: `| head -1` closes the reader early — tgdigest must not traceback
import shlex  # noqa: E402
import subprocess  # noqa: E402
import sys as _sys  # noqa: E402

TG11 = 1011
store.add_channel(TG11, "bigchan", None)
# ~300KB of output guarantees the pipe buffer fills after head exits -> real BrokenPipeError path
store.insert_posts(
    TG11,
    [(i, iso_a, f"post {i} " + "y" * 1000) for i in range(1, 301)],
)
cmd = (
    f"{shlex.quote(_sys.executable)} -m tgdigest telegram view -c @bigchan | head -1; "
    "exit ${PIPESTATUS[0]}"
)
# env pins the config explicitly — v0.57 killed --config, so subprocess runs carry TGDIGEST_CONFIG
p = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True,
                   env={**os.environ, "TGDIGEST_CONFIG": "config.toml"})
assert p.returncode == 0, f"pipe-to-head exit code {p.returncode}, stderr: {p.stderr}"
assert "Traceback" not in p.stderr and "BrokenPipe" not in p.stderr, p.stderr
assert p.stdout.startswith("@bigchan"), p.stdout

print("PASS view pipe-safety: `| head -1` on a large channel exits cleanly (no BrokenPipeError traceback)")

# small output fits the OS pipe buffer entirely: writes never fail mid-run, the buffered tail
# only EPIPEs at interpreter shutdown — main() must flush explicitly and stay silent about it
TG15 = 1015
store.add_channel(TG15, "tinychan", None)
store.insert_posts(TG15, [(i, iso_a, f"tiny {i}") for i in range(1, 4)])
cmd_small = (
    f"{shlex.quote(_sys.executable)} -m tgdigest telegram view -c @tinychan | head -1; "
    "exit ${PIPESTATUS[0]}"
)
p_small = subprocess.run(["bash", "-c", cmd_small], capture_output=True, text=True,
                         env={**os.environ, "TGDIGEST_CONFIG": "config.toml"})
assert p_small.returncode == 0, f"pipe-to-head exit code {p_small.returncode}, stderr: {p_small.stderr}"
assert "Exception ignored" not in p_small.stderr and "BrokenPipe" not in p_small.stderr, p_small.stderr

print("PASS pipe-safety (small output): shutdown-flush tail silenced, no 'Exception ignored' noise")

# ---------------------------------------------------------- forum topics ----
from telethon.errors import RPCError  # noqa: E402

TG_FORUM = 3001          # private supergroup with topics ("subchats") fixture; no public link needed
TA, TB = 501, 502        # topic ids — the anchor iter_messages(reply_to=...) accepts (NOT top_message)
iso_f = dt.datetime(2026, 12, 15, 12, 0, tzinfo=dt.timezone.utc).isoformat()

# -- spec surface: composite CHANNEL/TOPIC parsing (NUMERIC id slots only since v0.40) + rejection
assert fmod.parse_channel_topic("3001/501") == ("3001", 501)
assert fmod.parse_channel_topic("@forumgroup/501") == ("@forumgroup", 501)
# t.me links keep legacy path-stripping — topics are never taken from URLs, so no collision
assert fmod.parse_channel_topic("https://t.me/durov/123") == ("https://t.me/durov/123", None)
# alias slots died with topic subscriptions (v0.40): anything non-numeric in the slot is rejected,
# and the error names the NUMERIC-id contract plus where to find a group's real ids/state
for bad in ("socksfactory/subscriptions", "ForumGroup/Sub_Topic9", "chan/", "/5", "chan/5.5",
            "chan/foo bar", "chan/x", "chan/-3", "chan/007x", "chan/foo-bar", "chan/привет"):
    try:
        fmod.parse_channel_topic(bad)
        raise AssertionError(f"parse should reject {bad!r}")
    except ConfigError as exc:
        assert "NUMERIC" in str(exc) and "subs" in str(exc), str(exc)
print("PASS forum spec parsing: CHANNEL/TOPIC_ID numeric-slot shapes, t.me non-collision, garbage rejection")


# -- legacy-DB migration: thread columns + topics table added additively; cascades intact
mig_path = Path("legacy_topics.db")
old2 = sqlite3.connect(str(mig_path))
old2.executescript("""
CREATE TABLE channels (tg_id INTEGER PRIMARY KEY, username TEXT, title TEXT,
                       added_at TEXT NOT NULL DEFAULT (datetime('now')));
CREATE TABLE posts (id INTEGER PRIMARY KEY, channel_tg_id INTEGER NOT NULL REFERENCES channels(tg_id) ON DELETE CASCADE,
                    message_id INTEGER NOT NULL, date TEXT NOT NULL, text TEXT NOT NULL DEFAULT '', raw_json TEXT,
                    UNIQUE(channel_tg_id, message_id));
INSERT INTO channels (tg_id, username) VALUES (3099, 'legacyforum');
INSERT INTO posts (channel_tg_id, message_id, date, text) VALUES (3099, 1, '2026-12-15T12:00:00+00:00', 'legacy post');
""")
old2.commit(); old2.close()
s_mig = Store(mig_path)
pcols = {r["name"] for r in s_mig.conn.execute("PRAGMA table_info(posts)")}
assert {"reply_to_msg_id", "thread_id"} <= pcols, f"migration must add thread columns: {pcols}"
ttabs = {r[0] for r in s_mig.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
assert "topics" in ttabs, "topics table must be created on legacy DBs"
assert s_mig.record_thread_info(3099, [(1, TA, None)]) == 1          # stamping works on migrated rows
s_mig.replace_topics(3099, [(TA, "Legacy topic", 1, False, iso_f)])
assert [r["topic_id"] for r in s_mig.list_topics(3099)] == [TA]
s_mig.remove_channel(3099)                                           # removal cascades posts AND topics
assert s_mig.conn.execute("SELECT COUNT(*) FROM posts WHERE channel_tg_id=3099").fetchone()[0] == 0
assert s_mig.list_topics(3099) == [], "topics must cascade-delete with the channel"
s_mig.close(); mig_path.unlink()
print("PASS legacy migration: thread columns + topics table added; cascades intact")

# -- record_thread_info semantics: fresh reply links, no-op skips, COALESCE-additive stamps
TG_TS = 3010
store.add_channel(TG_TS, "threadsem", None)
store.insert_posts(TG_TS, [(1, iso_f, "t")])


def _ts_row():
    return store.conn.execute(
        "SELECT reply_to_msg_id, thread_id FROM posts WHERE channel_tg_id=? AND message_id=1", (TG_TS,)
    ).fetchone()


assert store.record_thread_info(TG_TS, [(1, TA, None)]) == 1   # new reply link recorded
assert store.record_thread_info(TG_TS, [(1, TA, None)]) == 0   # identical values -> skipped; count = newly stamped/healed
assert store.record_thread_info(TG_TS, [(1, TA, TA)]) == 1     # thread healed onto an existing row
assert (_ts_row()["reply_to_msg_id"], _ts_row()["thread_id"]) == (TA, TA)
assert store.record_thread_info(TG_TS, [(1, TA, None)]) == 0   # a run that can't resolve never erases the stamp
assert _ts_row()["thread_id"] == TA, "COALESCE-additive: thread stamps are immutable once set"
print("PASS record_thread_info: fresh links, no-op skips, additive (non-erasing) stamps")

# -- fake Telethon pieces for forum fetching
class ForumMsg(FakeMsg):
    def __init__(self, mid, text="post", rep=None, sender_id=None, top=None):
        super().__init__(mid, text)
        self.reply_to_msg_id = rep
        if rep is not None or top is not None:
            # Raw MessageReplyHeader shape (v0.48): reply_to_top_id is the WIRE topic anchor — live
            # threaded replies carry it even when no ancestor exists in this batch or in the DB.
            self.reply_to = SimpleNamespace(reply_to_msg_id=rep, reply_to_top_id=top)
        if sender_id is not None:
            self.sender_id = sender_id


class ForumClient(FakeClient):
    """Fake client that also answers GetForumTopicsRequest (the enumeration RPC)."""

    def __init__(self, messages=(), topics=(), rpc_error=False):
        super().__init__(list(messages))
        self.topics = list(topics)
        self.rpc_error = rpc_error
        self.topic_calls = []

    async def __call__(self, request):
        self.topic_calls.append(request)
        if self.rpc_error:
            raise RPCError("400 something", "not a forum")  # any RPCError => enumerate returns None
        return SimpleNamespace(topics=self.topics)

    async def disconnect(self):
        pass


TOPICS_FIX = [
    SimpleNamespace(id=TA, title="Alpha topic", top_message=100, closed=False),
    SimpleNamespace(id=TB, title="Beta topic", top_message=200, closed=True),
]


def make_fake_entity(tg_id, username=None, title=None, forum=True):
    ent = SimpleNamespace(id=tg_id, username=username, title=title, forum=forum)

    async def fake_resolve(client, spec):
        return ent
    return fake_resolve


real_resolve_f = fmod.resolve_channel
real_start_f = getattr(fmod, "start_client", None)
real_phase_f = cli_mod._fetch_phase
real_chat_f = dg._chat
try:
    # forum fixture senders pre-cached (ForumClient only answers topic RPCs, so GetUsers would
    # fail here — resolve-once semantics are pinned in the sender section instead)
    _now_iso = dt.datetime.now(dt.timezone.utc).isoformat()
    store.cache_senders([
        (3150, "forumroot", None, None, None, _now_iso),
        (3151, "forumposter", None, None, None, _now_iso),
    ])
    # -- window fetch of a forum: topics enumerated once, threads stamped from reply chains
    fmod.resolve_channel = make_fake_entity(TG_FORUM, username="forumgroup", title="Forum Group")
    fc1 = ForumClient([
        ForumMsg(100, "alpha root", rep=TA, sender_id=3150),   # topic root: replies point AT the topic id
        ForumMsg(101, "beta reply", rep=100, sender_id=3151),  # top-level reply -> resolves through the batch chain
        ForumMsg(102, "", rep=TA),                             # media-only post inside a topic (stored, never prompted)
        ForumMsg(200, "gamma root", rep=TB, sender_id=3150),   # second topic in the same group
        ForumMsg(201, "delta general"),                        # no reply at all -> NULL-thread "general" bucket
        ForumMsg(202, "orphan reply", rep=999),                # ancestor not stored -> stays NULL (no stamp invented)
    ], topics=TOPICS_FIX)
    res1 = asyncio.run(fmod.fetch_channel(fc1, store, settings, "forumgroup"))
    assert res1.tg_id == TG_FORUM and res1.new_posts == 6
    store.set_channel_alias(TG_FORUM, "forumgroup")   # v0.41: digests need a token; own-name adoption keeps every file name identical
    threads = {r["message_id"]: r["thread_id"] for r in store.conn.execute(
        "SELECT message_id, thread_id FROM posts WHERE channel_tg_id=?", (TG_FORUM,))}
    assert threads == {100: TA, 101: TA, 102: TA, 200: TB, 201: None, 202: None}, threads
    # 5 rows changed: every reply link recorded; the general post (#201) matched no UPDATE branch
    assert res1.forum_topics == 2 and res1.thread_stamped == 5, (res1.forum_topics, res1.thread_stamped)
    tl = {r["topic_id"]: r for r in store.list_topics(TG_FORUM)}
    assert tl[TA]["title"] == "Alpha topic" and not tl[TA]["closed"] and tl[TB]["closed"] == 1
    assert tl[TA]["fetched_at"], "topic cache must record a fetch time"

    # -- catch-up across runs: chain ancestor stored earlier -> resolved via post_links fallback
    fc2 = ForumClient([ForumMsg(300, "alpha child", rep=100, sender_id=3151)], topics=TOPICS_FIX)
    res2 = asyncio.run(fmod.update_channel(fc2, store, settings, "forumgroup"))
    assert fc2.calls == [{"min_id": 202, "limit": None}], f"catch-up contract must stay intact: {fc2.calls}"
    r300 = store.conn.execute(
        "SELECT thread_id FROM posts WHERE channel_tg_id=? AND message_id=300", (TG_FORUM,)).fetchone()
    assert r300["thread_id"] == TA and res2.thread_stamped == 1, "cross-run chain resolution failed"

    # -- non-forum control: zero topic RPCs, reply links recorded (generic metadata) but NO thread stamps
    TG_PLAIN = 3002
    fmod.resolve_channel = make_fake_entity(TG_PLAIN, username="plainchan", forum=False)
    fc_plain = ForumClient([ForumMsg(1, "plain post", rep=TA)], topics=TOPICS_FIX)
    res_p = asyncio.run(fmod.fetch_channel(fc_plain, store, settings, "plainchan"))
    assert fc_plain.topic_calls == [], "non-forum must never enumerate topics"
    assert res_p.forum_topics == 0 and res_p.thread_stamped == 0, "thread stamps stay forum-only"
    pr = store.conn.execute(
        "SELECT reply_to_msg_id, thread_id FROM posts WHERE channel_tg_id=? AND message_id=1", (TG_PLAIN,)
    ).fetchone()
    assert pr["reply_to_msg_id"] == TA, "non-forum: reply links are still recorded for → #target rendering"
    assert pr["thread_id"] is None, "non-forum: thread membership must never be stamped"

    # -- forum whose topics cannot be listed: warning on stderr, posts stored unstamped, no crash
    TG_ERR = 3003
    fmod.resolve_channel = make_fake_entity(TG_ERR, username="errforum")
    fc_err = ForumClient([ForumMsg(5, "x", rep=TA)], rpc_error=True)
    err_cap = io.StringIO()
    with contextlib.redirect_stderr(err_cap):
        res_e = asyncio.run(fmod.fetch_channel(fc_err, store, settings, "errforum"))
    assert "looks like a forum" in err_cap.getvalue(), err_cap.getvalue()
    assert res_e.forum_topics == 0 and res_e.thread_stamped == 0
    assert store.conn.execute(
        "SELECT thread_id FROM posts WHERE channel_tg_id=? AND message_id=5", (TG_ERR,)
    ).fetchone()[0] is None

    # -- topic-scoped digests: separate files, isolated prompts/tails, "- Topic:" header line
    caps = []

    def make_stub(body):
        def stub(s, sys_p, user_c):
            caps.append(user_c)
            return body
        return stub

    dg._chat = make_stub("Root (#100) and child (#300).")
    _, pa = dg.summarize_channel(settings, store, TG_FORUM, "forumgroup", "Forum Group", period,
                              thread_id=TA, topic_title="Alpha topic")
    fa = settings.paths.out_dir / period.label / f"telegram_forumgroup_t{TA}_{period.label}.md"
    assert pa == fa and fa.is_file(), f"topic digest must land at {fa}"
    ca = caps[-1]
    for frag in ("alpha root", "beta reply", "alpha child"):
        assert frag in ca, f"topic A prompt missing {frag!r}"
    for frag in ("gamma root", "delta general", "orphan reply"):
        assert frag not in ca, f"topic A prompt must not leak other topics/general: {frag!r}"
    assert "--- Topic:" not in ca, "topic-scoped prompts stay flat — no section headers"
    assert "](#" not in ca, "prompts never see link syntax — linkification is render-time only"
    ta_content = fa.read_text()
    assert "- Topic: Alpha topic" in ta_content
    assert "Posts in period: 4" in ta_content and "skipped 1 without text" in ta_content
    assert "### 100" in ta_content and "### 300" in ta_content and "### 200" not in ta_content
    # flat tail holds every topic-local text post (cited or not) — the uncited #101 is included now
    assert "## Posts (3)" in ta_content, "topic tail counts topic-local text posts only"
    assert "beta reply" in ta_content and "[#100](#100)" in ta_content, "citations linkify into anchors (rule 9)"

    dg._chat = make_stub("Gamma (#200).")
    _, pb = dg.summarize_channel(settings, store, TG_FORUM, "forumgroup", "Forum Group", period,
                              thread_id=TB, topic_title="Beta topic")
    fb = settings.paths.out_dir / period.label / f"telegram_forumgroup_t{TB}_{period.label}.md"
    assert pb == fb and fb.is_file()
    for frag in ("gamma root",):
        assert frag in caps[-1]
    for frag in ("alpha root", "delta general"):
        assert frag not in caps[-1], f"topic B prompt must stay scoped: {frag!r}"
    tb_content = fb.read_text()
    assert "- Topic: Beta topic" in tb_content and "Posts in period: 1" in tb_content
    assert "### 200" in tb_content and "## Posts (1)" in tb_content

    # zero-citation re-run overwrites the same file — tail is citation-independent, so it stays;
    # uncached title -> "#id"
    dg._chat = make_stub("No refs here.")
    _, pb2 = dg.summarize_channel(settings, store, TG_FORUM, "forumgroup", "Forum Group", period, thread_id=TB)
    assert pb2 == fb and "## Posts (1)" in fb.read_text() and "- Topic: #502" in fb.read_text()

    # -- whole-channel digest of a forum: prompt grouped by topic stamp (NULL bucket first, then
    # topics ordered by earliest post), NULL-thread posts included & citable; plain channel stays flat
    dg._chat = make_stub("General (#201) plus root (#100).")
    _, pw = dg.summarize_channel(settings, store, TG_FORUM, "forumgroup", "Forum Group", period)
    fw = settings.paths.out_dir / period.label / f"telegram_forumgroup_{period.label}.md"
    assert pw == fw and fw.is_file()
    cw = caps[-1]
    for frag in ("delta general", "orphan reply", "alpha root", "gamma root"):
        assert frag in cw, f"whole-channel prompt must include every bucket: {frag!r}"
    assert "grouped by forum topic" in cw, "forum-shaped whole-channel prompt announces grouping"
    i0, ia, ib = cw.index("--- Topic: No topic ---"), cw.index("Alpha topic (#501)"), cw.index("Beta topic (#502)")
    assert i0 < ia < ib, f"sections must be NULL-first then topics by earliest post: {i0}, {ia}, {ib}"
    w_content = fw.read_text()
    assert "- Topic:" not in w_content  # no single-topic header line; "- Topics in period:" is a different shape
    assert "- Topics in period: 2" in w_content, "forum whole-channel digest counts distinct threads"
    assert "Posts in period: 7" in w_content and "skipped 1 without text" in w_content
    # grouped tail mirrors view -M exactly: H2 topic sections (NULL first) over bare-### entries
    assert "## Posts (6)" in w_content, "whole-channel tail counts every text post of the period"
    t0 = w_content.index("## Topic: No topic")
    tat = w_content.index("## Topic: Alpha topic (#501)")
    tbt = w_content.index("## Topic: Beta topic (#502)")
    assert t0 < tat < tbt, f"tail topic sections must be NULL-first then earliest-post order: {t0}, {tat}, {tbt}"
    assert "### 201" in w_content and "delta general" in w_content, "NULL-bucket posts live in the tail too"
    assert "[#201](#201)" in w_content, "summary citations linkify to their headings (rule 9)"
    # topic section labels keep bare topic ids — a `(#501)` label is NOT a message mention:
    assert "## Topic: Alpha topic (#501)" in w_content and "[#501]" not in w_content, \
        f"topic labels must never linkify: {w_content[:400]}"

    # -- forum_sections unit pins: plain rows -> None (bit-for-bit flat), uncached topic -> "#tid" fallback
    secs = dg.forum_sections(store.channel_posts(TG_FORUM), {TA: "Alpha topic", TB: "Beta topic"})
    assert [lab for lab, _ in secs] == ["No topic", "Alpha topic (#501)", "Beta topic (#502)"]
    assert dg.forum_sections(store.channel_posts(TG_PLAIN)) is None, "non-forum rows must never group"

    # -- view scoping: one topic, two topics in one run, unknown topic id fallback, whole channel
    out_tv = io.StringIO()
    with contextlib.redirect_stdout(out_tv):
        rc = cli_mod.main(["telegram", "view", "--config", "config.toml", "-c", f"@forumgroup/{TA}"])
    assert rc == 0
    sv = out_tv.getvalue()
    assert "forumgroup (Forum Group) · topic Alpha topic — 3 post(s), oldest first · 1 media-only skipped" in sv, sv
    for frag in ("alpha root", "beta reply", "alpha child"):
        assert frag in sv
    for frag in ("gamma root", "delta general"):
        assert frag not in sv, f"topic-scoped view must stay scoped: {frag!r}"

    out_tv2 = io.StringIO()
    with contextlib.redirect_stdout(out_tv2):
        rc = cli_mod.main(["telegram", "view", "--config", "config.toml", "-c", str(TG_FORUM) + "/" + str(TB),
                           "-c", f"@forumgroup/999"])
    sv2 = out_tv2.getvalue()
    assert rc == 0 and "forumgroup (Forum Group) · topic Beta topic — 1 post(s)" in sv2, sv2
    assert "· topic #999 — no posts stored" in sv2, f"unknown topic id falls back to '#id': {sv2}"

    out_tv3 = io.StringIO()
    with contextlib.redirect_stdout(out_tv3):
        rc = cli_mod.main(["telegram", "view", "--config", "config.toml", "-c", "@forumgroup"])
    sv3 = out_tv3.getvalue()
    assert rc == 0 and "forumgroup (Forum Group) — 6 post(s), oldest first · 1 media-only skipped" in sv3, sv3
    assert "delta general" in sv3 and "orphan reply" in sv3, "NULL-thread bucket shows only whole-channel"
    # grouped plain view: NULL section first, then topics by earliest post (#100 < #200)
    g0 = sv3.index("--- Topic: No topic ---")
    ga = sv3.index("--- Topic: Alpha topic (#501) ---")
    gb = sv3.index("--- Topic: Beta topic (#502) ---")
    assert g0 < ga < gb, f"plain view sections order wrong: {g0}, {ga}, {gb}"

    out_tm = io.StringIO()
    with contextlib.redirect_stdout(out_tm):
        rc = cli_mod.main(["telegram", "view", "--config", "config.toml", "-M", "-c", "@forumgroup"])
    smv = out_tm.getvalue()
    assert rc == 0 and "## Topic: No topic" in smv, smv
    assert smv.index("## Topic: Alpha topic (#501)") < smv.index("## Topic: Beta topic (#502)"), \
        "-M view must group topics by earliest post under H2 headings"
    assert "### 300" in smv and "### 201" in smv, "-M entries keep bare-id headings inside groups"

    # topic-root chains hidden end-to-end: root #100 stores reply_to==thread_id==TA (bookkeeping),
    # so no arrow renders despite having a stamped author; real replies (#101→#100, #300→#100)
    # render as linkified anchors `→ [#target](#target)` on this markdown surface.
    root_block = smv[smv.index("### 100"):smv.index("### 101")]
    assert "*forumroot(3150) ·" in root_block and "→" not in root_block, \
        f"-M topic roots must render arrow-free even with a stamped author: {root_block!r}"
    assert "beta reply → #100 ·" not in smv  # beta's author is forumposter(3151): check by poster shape below
    assert "*forumposter(3151) → [#100](#100) ·" in smv, f"in-thread replies render as anchor links: {smv}"
    assert "→ #100 ·" not in smv, "no bare reply arrows remain on the -M surface"

    # -- CLI summarize: forum digest runs offline; catch-up always precedes it (spy resolves the
    # queued channel), whole-channel prompt is grouped and no hint prints
    fetch_calls = []

    cli_mod._fetch_phase = spy_success
    dg._chat = make_stub("Mixed body.")
    out_sh = io.StringIO()
    with contextlib.redirect_stdout(out_sh):
        # -f: the direct-call fixtures above already wrote this scope's file; without it the run skips
        rc = cli_mod.main(["telegram", "summarize", "--config", "config.toml", "--day", "2026-12-15", "-c", "@forumgroup", "-f"])
    assert rc == 0 and fetch_calls[-1] == ["forumgroup"], f"catch-up must run before digesting: {fetch_calls}"
    sh = out_sh.getvalue()
    assert "is a forum" not in sh and "note:" not in sh, f"per-topic hint is gone (digest is grouped now): {sh}"
    cw2 = caps[-1]
    j0, ja, jb = cw2.index("--- Topic: No topic ---"), cw2.index("Alpha topic (#501)"), cw2.index("Beta topic (#502)")
    assert j0 < ja < jb, f"CLI whole-channel prompt must be grouped in section order: {j0}, {ja}, {jb}"

    out_sh2 = io.StringIO()
    with contextlib.redirect_stdout(out_sh2):
        # -f: same reason - pb/pb2 above already wrote the topic-scoped file
        rc = cli_mod.main(["telegram", "summarize", "--config", "config.toml", "--day", "2026-12-15", "-c", f"@forumgroup/{TA}", "-f"])
    assert rc == 0 and fetch_calls[-1] == [("forumgroup", TA)], \
        f"explicit topic composite must anchor its catch-up to that ONE topic: {fetch_calls}"
    assert "--- Topic:" not in caps[-1], "topic-scoped CLI run stays flat, no sections"

    # -- composite refresh specs: fetch/update scope ONE forum topic via its anchor ------------
    fmod.resolve_channel = make_fake_entity(TG_FORUM, username="forumgroup", title="Forum Group")
    cli_mod._fetch_phase = real_phase_f  # the summarize spy above must not swallow refresh runs

    def make_anchor_client(messages):
        """Arm a stub client factory returning ONE recording ForumClient; returns that client."""
        client = ForumClient(messages, topics=TOPICS_FIX)

        async def anchor_start(settings_):
            return client

        fmod.start_client = anchor_start
        return client

    # composite catch-up resumes at the TOPIC's own watermark (TA holds posts up to 300 by now), reply_to anchored
    ac1 = make_anchor_client([ForumMsg(301, "alpha new", rep=100)])
    out_a1 = io.StringIO()
    with contextlib.redirect_stdout(out_a1):
        rc = cli_mod.main(["telegram", "update", "--config", "config.toml", "-c", f"@forumgroup/{TA}"])
    assert rc == 0 and ac1.calls == [{"min_id": 300, "limit": None, "reply_to": TA}], (rc, ac1.calls)
    sa1 = out_a1.getvalue()
    assert "Updating forumgroup/501 ..." in sa1 and "forumgroup/501: +1 new post(s)" in sa1, sa1   # stored token leads (v0.39+)

    # the same anchor via TB's numeric composite (TB watermark is 200; alias slots died with v0.40)
    ac2 = make_anchor_client([ForumMsg(302, "beta new", rep=200)])
    with contextlib.redirect_stdout(io.StringIO()):
        rc = cli_mod.main(["telegram", "update", "--config", "config.toml", "-c", f"@forumgroup/{TB}"])
    assert rc == 0 and ac2.calls == [{"min_id": 200, "limit": None, "reply_to": TB}], (rc, ac2.calls)

    # composite window fetch anchors reply_to with min_id=0 — a fresh newest-N inside that topic only
    ac3 = make_anchor_client([])
    with contextlib.redirect_stdout(io.StringIO()):
        rc = cli_mod.main(["telegram", "fetch", "--config", "config.toml", "-c", f"@forumgroup/{TB}"])
    assert rc == 0 and ac3.calls == [{"min_id": 0, "limit": settings.digest.fetch_limit, "reply_to": TB}], (rc, ac3.calls)

    # every invalid refresh spec fails with rc-2 BEFORE any network work — a counting factory stays untouched
    boom = []

    async def boom_start(settings_):
        boom.append(settings_)
        raise AssertionError("no network work may happen for an invalid refresh spec")

    fmod.start_client = boom_start

    # v0.49 store-all: an anchored refresh of a DISABLED topic is ALLOWED with stderr narration — its
    # posts are stored regardless, so the catch-up simply keeps them fresh (boom factory must NOT fire)
    store.set_disabled_topics(TG_FORUM, [TB])
    ac4 = make_anchor_client([ForumMsg(303, "beta while disabled", rep=200)])
    err_bd = io.StringIO()
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err_bd):
        rc = cli_mod.main(["telegram", "update", "--config", "config.toml", "-c", f"@forumgroup/{TB}"])
    bd_txt = err_bd.getvalue()
    assert rc == 0 and ac4.calls == [{"min_id": 302, "limit": None, "reply_to": TB}], (rc, ac4.calls)
    assert "DISABLED" in bd_txt and "#502" in bd_txt and "telegram subs -e" in bd_txt, (rc, bd_txt)
    store.set_disabled_topics(TG_FORUM, [])   # restore enabled state for the pins below
    fmod.start_client = boom_start            # invalid-spec pins below must stay network-free again

    # non-numeric slot garbage dies in parse — exit 2 before any resolution
    err_ba = io.StringIO()
    with contextlib.redirect_stderr(err_ba):
        rc = cli_mod.main(["telegram", "update", "--config", "config.toml", "-c", "@forumgroup/zzz_missing"])
    assert rc == 2 and "NUMERIC" in err_ba.getvalue() and not boom, (rc, err_ba.getvalue())

    # unknown channel part of a composite -> aggregated rc-2; composites get NO bare-topic fallback
    err_bu = io.StringIO()
    with contextlib.redirect_stderr(err_bu):
        rc = cli_mod.main(["telegram", "update", "--config", "config.toml", "-c", f"nosuchgroup/{TA}"])
    assert rc == 2 and "not in the database" in err_bu.getvalue() and not boom, (rc, err_bu.getvalue())

    # default-all refreshes (v0.40): EVERY stored channel refreshes whole — one plain task each;
    # v0.49 store-all: disabled topics' posts ride along in storage, hidden only at read time; shells no longer exist
    default_tasks: list = []

    async def spy_default(settings_, store_, tasks, **kw):
        default_tasks.append((list(tasks), kw.get("mode")))
        return [], 0

    cli_mod._fetch_phase = spy_default
    with contextlib.redirect_stdout(io.StringIO()):
        rc = cli_mod.main(["telegram", "update", "--config", "config.toml"])
    assert rc == 0 and default_tasks, (rc, default_tasks)
    cap_tasks, cap_mode = default_tasks[-1]
    assert cap_mode == "catchup"
    assert all((s if not isinstance(s, tuple) else s[1]) is None for s in cap_tasks), \
        f"default-all must queue whole-channel tasks only: {cap_tasks}"
    assert ("forumgroup", None) in cap_tasks, f"every stored channel refreshes whole: {cap_tasks}"

    # fetch default-all uses the same enumeration (window mode)
    with contextlib.redirect_stdout(io.StringIO()):
        rc = cli_mod.main(["telegram", "fetch", "--config", "config.toml"])
    assert rc == 0 and default_tasks[-1][1] == "window" \
        and all((s if not isinstance(s, tuple) else s[1]) is None for s in default_tasks[-1][0]), default_tasks[-1]

    # -- summarize default-all (v0.40): one whole-channel task per stored channel — no shells, ----
    # no anchored tuples unless a spec explicitly asks for a topic scope ---------------------------
    cli_mod._fetch_phase = spy_success
    out_sm = io.StringIO()
    with contextlib.redirect_stdout(out_sm):
        rc = cli_mod.main(["telegram", "summarize", "--config", "config.toml", "--day", "2026-12-14"])
    assert rc == 0, (rc, out_sm.getvalue())
    sm_tasks = fetch_calls[-1]
    def _tid_of(s):
        return s[1] if isinstance(s, tuple) else None
    def _spec_of(s):
        return s[0] if isinstance(s, tuple) else s
    assert all(_tid_of(s) is None for s in sm_tasks), f"default summarize queues whole tasks only: {sm_tasks}"
    assert "forumgroup" in [_spec_of(s) for s in sm_tasks], \
        f"the default enumeration covers every stored channel: {sm_tasks}"

    # task-granular failure gating on explicit anchored scopes: one topic's refresh fails -> ONLY its
    # scope skips with an ERROR; the sibling topic scope of the same channel still digests (and no
    # stale-data leak either way)
    async def spy_partial(settings_, store_, tasks, **kw):
        fetch_calls.append(list(tasks))
        rows = store_.list_channels()
        by_user = {(r["username"] or "").lower(): r for r in rows if r["username"]}
        by_id = {int(r["tg_id"]): r for r in rows}
        results = []
        for s in tasks:
            spec, tid = s if isinstance(s, tuple) else (s, None)
            if tid == TB:
                continue  # simulate THIS anchored task failing; the sibling must survive it
            row = by_user.get(str(spec).lower()) if isinstance(spec, str) else by_id.get(int(spec))
            results.append(FetchResult(
                tg_id=int(row["tg_id"]) if row is not None else 0,
                username=row["username"] if row else None, title=row["title"] if row else None,
                new_posts=0, thread_id=tid,
            ))
        return results, 1

    cli_mod._fetch_phase = spy_partial
    err_pf = io.StringIO()
    out_pf = io.StringIO()
    with contextlib.redirect_stdout(out_pf), contextlib.redirect_stderr(err_pf):
        rc = cli_mod.main(["telegram", "summarize", "--config", "config.toml", "--day", "2026-12-14",
                           "-c", f"@forumgroup/{TA}", "-c", f"@forumgroup/{TB}"])
    pf_err, pf_out = err_pf.getvalue(), out_pf.getvalue()
    # v0.49 alias-led flip: refresh-failure labels lead with the stored token (alias > @username > id)
    assert rc == 1 and f"forumgroup/{TB}: needs a Telegram refresh" in pf_err, (rc, pf_err)
    assert f"/{TA}: needs a Telegram refresh" not in pf_err, f"the sibling scope must not be skipped: {pf_err}"
    assert "no posts in period" in pf_out, f"the surviving topic scope still reaches the digest phase: {pf_out}"

    # -- listings on `subscriptions` (v0.40): topics NEST under their channel as [x]/[ ] state ----
    # lines — no promoted rows, no composite target hints anywhere -------------------------------
    out_sub = io.StringIO()
    with contextlib.redirect_stdout(out_sub):
        rc_sub = cli_mod.main(["telegram", "subscriptions", "--config", "config.toml"])
    sub_txt = out_sub.getvalue()
    assert rc_sub == 0, (rc_sub, sub_txt)
    lines = sub_txt.splitlines()
    # title-scoped: other fixtures stamp unrelated #501/#502 thread ids under their own channels
    nested_alpha = [ln.strip() for ln in lines if ln.startswith("    ") and "#501" in ln and "Alpha topic" in ln]
    nested_beta = [ln.strip() for ln in lines if ln.startswith("    ") and "#502" in ln and "Beta topic" in ln]
    assert len(nested_alpha) == 1 and nested_alpha[0].startswith("[x] #501 · Alpha topic"), \
        f"enabled cached topic nests as a state line: {sub_txt}"
    assert len(nested_beta) == 1 and nested_beta[0].startswith("[x] #502 · Beta topic"), \
        f"every cached topic of the group nests under its channel: {sub_txt}"
    assert "target -c" not in sub_txt and "(topic-only)" not in sub_txt, \
        f"no target suffixes or retired markers on the v0.40 listing: {sub_txt}"

    # atomicity stays intact for plain specs: an unknown token removes nothing at all — every stored
    # channel (forumgroup included) survives the failed run
    err_mx = io.StringIO()
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err_mx):
        rc_mx = cli_mod.main(["telegram", "unsub", "--config", "config.toml",
                              "-c", "@forumgroup", "-c", "ghosttoken"])
    assert rc_mx == 2 and "nothing removed" in err_mx.getvalue(), (rc_mx, err_mx.getvalue())
    assert any(r["tg_id"] == TG_FORUM for r in store.list_channels()), "channel must survive a failed mixed removal"

    # composite specs are refused with guidance — topic-level removal died with v0.40; nothing removed
    err_cp = io.StringIO()
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err_cp):
        rc_cp = cli_mod.main(["telegram", "unsub", "--config", "config.toml", "-c", f"@forumgroup/{TA}"])
    cp_txt = err_cp.getvalue()
    assert rc_cp == 2 and "no longer exists" in cp_txt and "v0.40" in cp_txt, (rc_cp, cp_txt)
    assert any(r["tg_id"] == TG_FORUM for r in store.list_channels()), "rejected composite removal must delete nothing"

    # -- v0.49 STORE-ALL: disabled topics' posts ARE imported; the flag is read-time only -----------
    # nothing is filtered at import anymore, so toggling state is instantly reversible with no backfill
    TG_DIS = 3020   # fresh id — TG_TS (record_thread_info fixture) already lives at 3010
    TD_A, TD_B = 801, 802            # TD_B is disabled — its posts are stored anyway, just hidden later
    fmod.resolve_channel = make_fake_entity(TG_DIS, username="dischan", title="Disable Group")
    store.add_channel(TG_DIS, "dischan", "Disable Group")   # FK parent must exist before the state rows
    store.set_disabled_topics(TG_DIS, [TD_B])
    disc_topics = [SimpleNamespace(id=TD_A, title="Keep topic", top_message=10, closed=False),
                   SimpleNamespace(id=TD_B, title="Drop topic", top_message=20, closed=True)]

    # first window: EVERY post lands in SQLite regardless of topic state — including the disabled one
    fc_dis = ForumClient([ForumMsg(5, "keep post", rep=TD_A),      # chains to an ENABLED topic
                         ForumMsg(6, "drop post", rep=TD_B),       # chains to the DISABLED topic
                         ForumMsg(7, "general post")],             # no reply -> NULL bucket
                        topics=disc_topics)
    res_dis = asyncio.run(fmod.fetch_channel(fc_dis, store, settings, "dischan"))
    assert fc_dis.topic_calls, f"a forum download must enumerate once: {fc_dis.topic_calls}"
    dis_rows = {int(r["message_id"]): r for r in store.channel_posts(TG_DIS)}
    assert set(dis_rows) == {5, 6, 7}, f"store-all must keep disabled-topic posts too: {dis_rows.keys()}"
    assert res_dis.new_posts == 3 and dis_rows[5]["thread_id"] == TD_A \
        and dis_rows[6]["thread_id"] == TD_B and dis_rows[7]["thread_id"] is None
    # enumeration titles are cached for BOTH topics — the subscriptions listing shows [ ] state lines
    disc_cached = {int(t["topic_id"]): t for t in store.list_topics(TG_DIS)}
    assert set(disc_cached) == {TD_A, TD_B} and disc_cached[TD_B]["title"] == "Drop topic"

    # later catch-ups behave the same; watermarks derive from ALL stored posts now — the disabled
    # topic tracks its real watermark exactly like any enabled one (nothing was ever filtered out)
    fc_dis2 = ForumClient([ForumMsg(8, "keep newer", rep=TD_A), ForumMsg(9, "drop newer", rep=TD_B)],
                          topics=disc_topics)
    res_dis2 = asyncio.run(fmod.update_channel(fc_dis2, store, settings, "dischan"))
    dis_rows2 = {int(r["message_id"]) for r in store.channel_posts(TG_DIS)}
    assert dis_rows2 == {5, 6, 7, 8, 9}, f"store-all catch-up must keep everything: {dis_rows2}"
    assert res_dis2.new_posts == 2
    assert store.topic_watermark(TG_DIS, TD_A) == 8 and store.topic_watermark(TG_DIS, TD_B) == 9

    # there is no import-time re-enable story anymore — state only changes READ-time visibility.
    # The `topics` command (pinned in its own section below) flips this row instantly; storage never
    # needs backfill because nothing was ever missed.

    # -- v0.48 wire-anchor attribution (probe-verified against live forum data) --------------------
    TG_WIRE = 3021   # fresh ids; topics/posts are channel-scoped so small numbers never collide
    WG_GEN, WG_B = 1, 421              # id 1 is the General bucket ("Общий чат" on live data)

    # resolver unit pins first — pure function, no client at all ------------------------------------
    st = {mid: th for mid, _r, th in fmod._resolve_thread_stamps(store, TG_WIRE, [
        (701, "", "x", 999, 421),      # top_id anchors topic 421 directly — ancestor 999 stored NOWHERE
        (702, "", "x", None, 831481),  # phantom top id (live oddity: non-topic thread root) -> rejected; NULL, never stamped AS the phantom
        (703, "", "x", 431, None),     # direct anchor — the reply target IS topic 431
        (704, "", "x", 705, None),     # batch chain: 704 -> 705 -> topic 421 via legacy walk
        (705, "", "x", 421, None),     # root whose reply target is the topic id itself
    ], {421, 431})}                    # NOTE: no id-1 topic here — general heuristic must stay silent
    assert st == {701: 421, 702: None, 703: 431, 704: 421, 705: 421}, st

    st2 = {mid: th for mid, _r, th in fmod._resolve_thread_stamps(store, TG_WIRE, [
        (710, "", "x", None, None),    # no header at all -> General bucket (id-1 heuristic)
        (711, "", "x", 998, None),     # reply whose chain dies and carries no anchor -> General too
        (712, "", "x", None, 421),     # a VALID anchor wins over the general bucket
    ], {1, 421})}
    assert st2 == {710: 1, 711: 1, 712: 421}, st2

    # end-to-end: dead-chain threaded replies resolve WITHOUT ancestors — the unofficial-chat leak case
    fmod.resolve_channel = make_fake_entity(TG_WIRE, username="wirechan", title="Wire Group")
    store.add_channel(TG_WIRE, "wirechan", "Wire Group")   # FK parent before any row lands
    wire_topics = [SimpleNamespace(id=WG_GEN, title="General", top_message=None, closed=False),
                   SimpleNamespace(id=WG_B, title="Beta", top_message=None, closed=False)]
    fc_w = ForumClient([
        ForumMsg(601, "dead-chain reply", rep=999, top=WG_B),  # parent 999 exists nowhere; the anchor does it
        ForumMsg(602, "general chatter"),                       # no header at all -> General bucket (id 1)
    ], topics=wire_topics)
    res_w = asyncio.run(fmod.fetch_channel(fc_w, store, settings, "wirechan"))
    w_rows = {int(r["message_id"]): r for r in store.channel_posts(TG_WIRE)}
    assert set(w_rows) == {601, 602}, f"both posts must import: {w_rows.keys()}"
    assert w_rows[601]["thread_id"] == WG_B and w_rows[602]["thread_id"] == WG_GEN, \
        "top_id anchor + general-bucket heuristic must stamp without any stored ancestor"
    assert res_w.thread_stamped == 2

    # disabled GENERAL topic under store-all: the heuristic still stamps unanchored traffic, but the
    # post is STORED like everything else — only read-time surfaces hide it ---------------------------
    TG_WDIS = 3022
    fmod.resolve_channel = make_fake_entity(TG_WDIS, username="wdisan", title="Wire Disable Group")
    store.add_channel(TG_WDIS, "wdisan", "Wire Disable Group")
    store.set_disabled_topics(TG_WDIS, [WG_GEN])   # General muted -> stamping still happens; storage does not care
    fc_wd = ForumClient([
        ForumMsg(611, "general chatter"),                   # stamped 1 by the heuristic -> stored (hidden at read time)
        ForumMsg(612, "beta post", rep=None, top=431),     # anchored to an enabled topic -> stored
    ], topics=[SimpleNamespace(id=WG_GEN, title="General", top_message=None, closed=False),
               SimpleNamespace(id=431, title="Beta", top_message=None, closed=False)])
    res_wd = asyncio.run(fmod.fetch_channel(fc_wd, store, settings, "wdisan"))
    assert len(fc_wd.topic_calls) == 1, f"stamping enumerates exactly once: {fc_wd.topic_calls}"
    wd_rows = {int(r["message_id"]): r for r in store.channel_posts(TG_WDIS)}
    assert set(wd_rows) == {611, 612} and wd_rows[611]["thread_id"] == WG_GEN and wd_rows[612]["thread_id"] == 431, \
        f"store-all must keep disabled-General posts too: {wd_rows.keys()}"

    # empty store -> honest notes pointing at subscribe, zero network (checked before any client work)
    Path("emptycfg.toml").write_text("""\
[paths]
db = "empty_cli.db"
session = "empty_cli.session"
out_dir = "empty_out"
credentials = "empty_creds.toml"    # absent — nothing is fetched here; pinned so discovery stays honest
""")
    for verb_argv, needle in ((["telegram", "fetch"], "tgdigest telegram sub"), (["telegram", "update"], "nothing to update")):
        out_e = io.StringIO()
        with contextlib.redirect_stdout(out_e):
            rc = cli_mod.main([*verb_argv, "--config", "emptycfg.toml"])
        assert rc == 0 and needle in out_e.getvalue(), (verb_argv, rc, out_e.getvalue())
    Path("emptycfg.toml").unlink()

finally:
    fmod.resolve_channel = real_resolve_f
    if real_start_f is not None:
        fmod.start_client = real_start_f
    cli_mod._fetch_phase = real_phase_f
    dg._chat = real_chat_f

print("PASS forum topics: stamping (batch + cross-run chains), non-forum/RPCError paths, topic digests"
      " in isolation, grouped whole-channel output (view+prompt section order), NULL-bucket-first rule,"
      " view/summarize scoping, anchored composite refreshes (topic-watermark catch-up + reply_to windows),"
      " v0.49 store-all (disabled topics' posts ARE stored; anchored refresh of a disabled topic allowed"
      " with stderr narration), default-all whole-channel enumeration, [x]/[ ] nested state listing,"
      " atomic plain-spec removal validation with composite refusal, v0.48 wire-anchor stamps"
      " (reply_to_top_id resolves without any stored ancestor), phantom-top rejection,"
      " general-bucket ⇒ id-1 heuristic incl. disabled-General stamping, empty-store notes")

# ------------------------------------------------------ sender attribution ----
from telethon.tl.functions.users import GetUsersRequest  # noqa: E402

SENDER_TG = 3201     # direct-DB fixture channel (labels, digest prompt/appendix, view)
SENDER_TG2 = 3202    # fetch-resolver fixture channel (RPC counting)
SENDER_TG3 = 3203    # shared-sender-across-chats fixture


class SenderMsg(FakeMsg):
    """Fake message carrying a sender_id and optionally a reply link (attributes simply absent otherwise)."""

    def __init__(self, mid, text="post", sender_id=None, rep=None):
        super().__init__(mid, text)
        if sender_id is not None:
            self.sender_id = sender_id
        if rep is not None:
            self.reply_to_msg_id = rep


def fake_user(uid, username=None, first=None, last=None, title=None):
    return SimpleNamespace(id=uid, username=username, first_name=first, last_name=last, title=title)


class SenderClient(FakeClient):
    """FakeClient that also answers GetUsersRequest; user_calls records each RPC's id chunk."""

    def __init__(self, messages, users=None, fail=False):
        super().__init__(messages)
        self.users = users or {}
        self.fail = fail
        self.user_calls: list[list[int]] = []

    async def __call__(self, request):
        if isinstance(request, GetUsersRequest):
            self.user_calls.append(list(request.id))
            if self.fail:
                raise RuntimeError("RPC boom")  # resolution failure must warn + continue, never sink the fetch
            return [self.users[i] for i in request.id if i in self.users]
        return None


_iso_now = dt.datetime.now(dt.timezone.utc).isoformat()

# -- DB layer: stamping semantics --------------------------------------------------
store.add_channel(SENDER_TG, "sendertest", "Sender Test")
store.set_channel_alias(SENDER_TG, "sendertest")   # v0.41: digest needs a token; own-name adoption keeps the old file name
store.insert_posts(SENDER_TG, [
    (1, "2026-12-15T10:00:00+00:00", "stamped but never resolved"),
    (2, "2026-12-15T11:00:00+00:00", "stamped via record_senders"),
    (5, "2026-12-15T12:00:00+00:00", "legacy row — sender never stamped"),
])
assert store.record_senders(SENDER_TG, [(1, 3199), (2, 3102)]) == 2, "NULL senders must heal on stamp"
assert store.record_senders(SENDER_TG, [(1, 3199), (2, 3102)]) == 0, "identical re-stamp is a no-op (count = newly healed)"

n_new = store.cache_senders([
    (3101, "durov", None, None, None, _iso_now),                       # username wins
    (3102, None, "Ivan", "Petrov", None, _iso_now),                    # full name fallback
    (3103, None, None, None, None, _iso_now),                          # empty names -> unknown(<id>)
    (3104, None, "Deleted Account", None, None, _iso_now),             # deleted account: whatever the API returned
    (3106, None, None, None, "Tech News", _iso_now),                   # channel/chat sender -> title path
])
assert n_new == 5
assert store.cache_senders([(3101, "renamed_handle", None, None, None, _iso_now)]) == 0, "cache is insert-only: never refreshes"
rows_3101 = store.sender_rows([3101])[3101]
assert rows_3101["username"] == "durov", "stale-by-design cache keeps the first resolved identity"
assert store.cached_sender_ids([3101, 9999]) == {3101}

# -- author label format pins -------------------------------------------------------
assert dg.author_label(store.sender_rows([3101])[3101], 3101) == "durov(3101)"
assert dg.author_label(store.sender_rows([3102])[3102], 3102) == "Ivan Petrov(3102)"
assert dg.author_label(store.sender_rows([3103])[3103], 3103) == "unknown(3103)"
assert dg.author_label(store.sender_rows([3104])[3104], 3104) == "Deleted Account(3104)"
assert dg.author_label(store.sender_rows([3106])[3106], 3106) == "Tech News(3106)"
assert dg.author_label(None, 3199) == "unknown(3199)", "stamped-but-unresolvable sender falls back to unknown(<id>)"
assert dg.author_label(None, None) is None, "legacy NULL sender_id omits the author segment entirely"

line_legacy = dg.post_line({"message_id": 1, "date": "2026-12-15T10:00:00+00:00", "text": "x"}, 0)
assert line_legacy.startswith("[#1 | 2026-"), f"legacy rows keep the old author-less shape: {line_legacy!r}"
senders_all = store.sender_rows([3102, 3199])
rows_by_id = {int(r["message_id"]): r for r in store.channel_posts(SENDER_TG)}
assert dg.post_line(rows_by_id[2], 0, senders_all).startswith("[#2 | Ivan Petrov(3102) |")
assert dg.post_line(rows_by_id[1], 0, senders_all).startswith("[#1 | unknown(3199) |"), "stamped-uncached shows unknown(<id>)"
print("PASS sender DB stamping + author label format pins (username/name/title/unknown/deleted/NULL)")

# -- digest prompt + posts-tail shapes -------------------------------------------------
cap = {}


def sender_chat(s, system_prompt, user_content):
    cap["content"] = user_content
    return "Unresolved (#1), stamped (#2) and legacy (#5) all noted."


real_chat_senders = dg._chat
dg._chat = sender_chat
_, p_sender = dg.summarize_channel(settings, store, SENDER_TG, "sendertest", "Sender Test", period)
assert p_sender is not None
prompt_txt = cap["content"]
assert "[#1 | unknown(3199) | 2026-12-15 13:00]" in prompt_txt, f"stamped-but-unresolved sender shows unknown(<id>): {prompt_txt!r}"
assert "[#2 | Ivan Petrov(3102) | 2026-12-15 14:00]" in prompt_txt, prompt_txt
assert "[#5 | 2026-12-15 15:00]" in prompt_txt, f"legacy NULL-sender row must keep the author-less prompt shape: {prompt_txt!r}"
digest_sender = p_sender.read_text()
assert "### 1\n\n*unknown(3199) · 2026-12-15 13:00*\n" in digest_sender, digest_sender
assert "### 2\n\n*Ivan Petrov(3102) · 2026-12-15 14:00*\n" in digest_sender, digest_sender
assert "### 5\n\n*2026-12-15 15:00*\n" in digest_sender, "legacy tail entry keeps the bare timestamp line"
dg._chat = real_chat_senders
print("PASS digest prompt/posts-tail author segments (stamped + unknown + legacy shapes)")

# -- view output (plain + markdown) -----------------------------------------------------
out_view = io.StringIO()
with contextlib.redirect_stdout(out_view):
    rc_v = cli_mod.main(["telegram", "view", "--config", "config.toml", "-c", "@sendertest"])
assert rc_v == 0
v_txt = out_view.getvalue()
assert "[#1 | unknown(3199) | 2026-12-15 13:00]" in v_txt, v_txt
assert "[#2 | Ivan Petrov(3102) | 2026-12-15 14:00]" in v_txt, v_txt
assert "[#5 | 2026-12-15 15:00]" in v_txt and "[#5 | unknown" not in v_txt, "legacy view row stays author-less"

out_vm = io.StringIO()
with contextlib.redirect_stdout(out_vm):
    rc_vm = cli_mod.main(["telegram", "view", "--config", "config.toml", "-M", "-c", "@sendertest"])
assert rc_vm == 0
vm_txt = out_vm.getvalue()
assert "### 2\n\n*Ivan Petrov(3102) · 2026-12-15 14:00*\n" in vm_txt, vm_txt
assert "### 5\n\n*2026-12-15 15:00*\n" in vm_txt, vm_txt
print("PASS view plain/-M author rendering")

# -- fetch resolver: RPC counting, cache-once, partial queries --------------------------
real_resolve_s = fmod.resolve_channel
try:
    store.add_channel(SENDER_TG2, "senderfetch", None)
    fmod.resolve_channel = make_fake_resolve(SENDER_TG2, username="senderfetch")
    users_b = {3110: fake_user(3110, username="alice"), 3111: fake_user(3111, first="Bob", last="Builder")}
    msgs_b = [SenderMsg(20, sender_id=3110), SenderMsg(21, sender_id=3111), SenderMsg(22)]  # msg without sender -> no stamp
    fc_b = SenderClient(msgs_b, users_b)
    res_b = asyncio.run(fmod.fetch_channel(fc_b, store, settings, "senderfetch"))
    assert fc_b.user_calls == [[3110, 3111]], f"first fetch resolves all missing senders in one RPC: {fc_b.user_calls}"
    assert res_b.senders_cached == 2, res_b

    # re-fetch of the same window: everything cached -> zero extra RPCs (cache-once guarantee)
    fc_b2 = SenderClient(msgs_b, users_b)
    res_b2 = asyncio.run(fmod.fetch_channel(fc_b2, store, settings, "senderfetch"))
    assert fc_b2.user_calls == [], f"repeat fetch must cost zero sender RPCs: {fc_b2.user_calls}"
    assert res_b2.senders_cached == 0

    # new senders arrive -> only the *missing* ids are queried (catch-up semantics)
    msgs_c = [SenderMsg(23, sender_id=3111), SenderMsg(24, sender_id=3113)]
    fc_b3 = SenderClient(msgs_c, {**users_b, 3113: fake_user(3113, username="carol")})
    res_b3 = asyncio.run(fmod.update_channel(fc_b3, store, settings, "senderfetch"))
    assert fc_b3.user_calls == [[3113]], f"only uncached ids may hit GetUsers: {fc_b3.user_calls}"
    assert res_b3.senders_cached == 1

    # same sender posting into a different chat is already cached -> no RPC at all
    store.add_channel(SENDER_TG3, "senderpeer", None)
    fmod.resolve_channel = make_fake_resolve(SENDER_TG3, username="senderpeer")
    fc_d = SenderClient([SenderMsg(30, sender_id=3110)], users_b)
    res_d = asyncio.run(fmod.fetch_channel(fc_d, store, settings, "senderpeer"))
    assert fc_d.user_calls == [], f"shared sender across chats must resolve once globally: {fc_d.user_calls}"
    assert res_d.senders_cached == 0

    # GetUsers chunking: >200 ids split into <=200-sized RPCs
    big_ids = set(range(4000, 4250))  # 250 ids -> chunks of 200 + 50
    fc_chunk = SenderClient([], {i: fake_user(i) for i in big_ids})
    added = asyncio.run(fmod._resolve_senders(fc_chunk, store, big_ids))
    assert sorted(len(c) for c in fc_chunk.user_calls) == [50, 200], fc_chunk.user_calls
    assert added == 250

    # resolution failure: warning on stderr, download still succeeds, nothing cached, retried next run
    store.add_channel(3204, "senderfail", None)
    fmod.resolve_channel = make_fake_resolve(3204, username="senderfail")
    fc_fail = SenderClient([SenderMsg(40, sender_id=3120)], {}, fail=True)
    err_s = io.StringIO()
    with contextlib.redirect_stderr(err_s):
        res_f = asyncio.run(fmod.fetch_channel(fc_fail, store, settings, "senderfail"))
    assert res_f.new_posts == 1 and res_f.senders_cached == 0, res_f
    assert "could not resolve" in err_s.getvalue(), err_s.getvalue()
    assert 3120 not in store.cached_sender_ids([3120]), "failed resolution must stay uncached for retry"
    fc_retry = SenderClient([], {3120: fake_user(3120, username="retried")})
    asyncio.run(fmod._resolve_senders(fc_retry, store, [3120]))  # next run heals it
    assert store.sender_rows([3120])[3120]["username"] == "retried"

    # -- element isolation + post_author seeding ---------------------------------------------------

    # A: one structurally dead id must not poison its chunk — Telethon resolves every id locally
    # BEFORE the RPC goes out and aborts the whole batch on the first unmappable peer; the fix
    # retries elements individually so healthy siblings still cache.
    store.add_channel(3208, "senderpoison", None)
    fmod.resolve_channel = make_fake_resolve(3208, username="senderpoison")

    class PoisonClient(SenderClient):
        """Raises for any GetUsers call whose ids include the poison id — mimics Telethon's local
        get_input_entity ValueError aborting a whole request batch before the network."""

        def __init__(self, messages, users, poison):
            super().__init__(messages, users)
            self.poison = poison

        async def __call__(self, request):
            if isinstance(request, GetUsersRequest):
                self.user_calls.append(list(request.id))
                if self.poison in request.id:
                    raise ValueError(f"Could not find the input entity for PeerUser(user_id={self.poison})")
                return [self.users[i] for i in request.id if i in self.users]
            return None

    pc = PoisonClient([SenderMsg(70, sender_id=3130), SenderMsg(71, sender_id=3131)],
                      {3130: fake_user(3130, username="ok_one"), 3131: fake_user(3131, username="ok_two")},
                      poison=3131)
    err_p = io.StringIO()
    with contextlib.redirect_stderr(err_p):
        res_p = asyncio.run(fmod.fetch_channel(pc, store, settings, "senderpoison"))
    assert pc.user_calls == [[3130, 3131], [3130], [3131]], \
        f"failed chunk must be retried per element: {pc.user_calls}"
    assert res_p.new_posts == 2 and res_p.senders_cached == 1, \
        f"healthy sibling caches despite the poisoned chunk: {res_p}"
    assert store.sender_rows([3130])[3130]["username"] == "ok_one", "isolated sibling must cache"
    assert 3131 not in store.cached_sender_ids([3131]), "the poison id itself stays uncached for retry"
    # v0.40: PoisonClient raises ValueError — Telethon's own structural cast failure for ids it cannot
    # resolve locally. Such failures can NEVER succeed on a retry, so they are terminal SILENT skips:
    # the old warn-every-fetch loop that spewed the same unresolvable id forever is gone.
    assert err_p.getvalue() == "", f"structural cast failures must warn nowhere: {err_p.getvalue()!r}"

    # ...but GENUINE transient failures (RuntimeError and friends) still warn + retry next run —
    # pinned above by the fail=True "RPC boom" client; tolerance is reserved for real absence,
    # not broken ids.

    # B: post_author metadata seeds ids GetUsers structurally cannot reach — RPC first, snapshot
    # fills the gap; a seeded id renders its name and produces NO warning (it isn't unknown anymore).
    store.add_channel(3209, "seedtest", None)
    fmod.resolve_channel = make_fake_resolve(3209, username="seedtest")
    m_seed = SenderMsg(72, sender_id=3140)
    m_seed.post_author = "Shpak Aleksandr"   # Telethon's display-name snapshot for signed channel posts
    pc2 = PoisonClient([m_seed, SenderMsg(73, sender_id=3141)],
                       {3141: fake_user(3141, username="healthy")}, poison=3140)
    err_s2 = io.StringIO()
    with contextlib.redirect_stderr(err_s2):
        res_s2 = asyncio.run(fmod.fetch_channel(pc2, store, settings, "seedtest"))
    assert res_s2.senders_cached == 2, f"RPC identity + metadata seed both count: {res_s2}"
    row_seed = store.sender_rows([3140])[3140]
    assert (row_seed["username"], row_seed["first_name"]) == (None, "Shpak Aleksandr"), \
        f"seed lands as a display-name snapshot: {row_seed['username']!r}/{row_seed['first_name']!r}"
    assert dg.author_label(row_seed, 3140) == "Shpak Aleksandr(3140)"
    assert err_s2.getvalue() == "", f"a seeded id must not warn — it renders a real name: {err_s2.getvalue()!r}"

    # cache-once stands for metadata seeds too: once cached, a refetch costs zero RPCs and the
    # snapshot is terminal — even an identity that could now resolve never overwrites it.
    pc3 = PoisonClient([m_seed, SenderMsg(73, sender_id=3141)],
                       {3140: fake_user(3140, username="rescued"), 3141: fake_user(3141, username="healthy")},
                       poison=9998)   # nothing dead anymore — the point is that nothing may be refreshed
    res_s3 = asyncio.run(fmod.fetch_channel(pc3, store, settings, "seedtest"))
    assert pc3.user_calls == [], f"fully-cached refetch must cost zero sender RPCs: {pc3.user_calls}"
    assert res_s3.senders_cached == 0 and res_s3.new_posts == 0, res_s3
    row_seed2 = store.sender_rows([3140])[3140]
    assert (row_seed2["username"], row_seed2["first_name"]) == (None, "Shpak Aleksandr"), \
        "seed is terminal under cache-once — never refreshed"

    # B ordering: when GetUsers CAN resolve an id that also carries metadata, the RPC identity wins —
    # seeds only ever fill gaps, never replace real usernames/full names.
    store.add_channel(3210, "seedwin", None)
    fmod.resolve_channel = make_fake_resolve(3210, username="seedwin")
    m_win = SenderMsg(74, sender_id=3142)
    m_win.post_author = "Snapshot Name"
    fc_w = SenderClient([m_win], {3142: fake_user(3142, username="real_handle", first="Real", last="Name")})
    res_w = asyncio.run(fmod.fetch_channel(fc_w, store, settings, "seedwin"))
    row_w = store.sender_rows([3142])[3142]
    assert (row_w["username"], row_w["first_name"]) == ("real_handle", "Real"), \
        f"RPC identity beats the snapshot: {row_w['username']!r}/{row_w['first_name']!r}"
    assert fc_w.user_calls == [[3142]] and res_w.senders_cached == 1, (fc_w.user_calls, res_w)

    # Stored-row raw_json backfill died with the column in v0.40: sender_evidence and its heal-on-
    # later-fetch machinery are deleted along with posts.raw_json. post_author seeding above covers
    # only what FRESH downloads carry — accepted trade-off, same cache-once philosophy.

    # self-emptying check survives as the general rule: a fully-cached refetch costs zero RPCs and
    # touches nothing (the seed block's pc3 already pins it for metadata seeds).
    print("PASS sender isolation + post_author seeding + stored-backfill healing")

    # channel-as-sender: broadcast posts carry the host chat's own peer id as sender_id. That id
    # is excluded from GetUsers (channel peers can't be fetched there), stamped on the post, and
    # rendered from the channels table instead — username wins over title like any other author.
    SENDER_TG4, SENDER_TG5 = 3205, 3206
    store.add_channel(SENDER_TG4, "bcasttest", "Broadcast Test")
    store.set_channel_alias(SENDER_TG4, "bcasttest")   # v0.41: digest needs a token; own-name adoption keeps the old file name
    store.add_channel(SENDER_TG5, None, "Solo Channel")  # no username -> title path
    fmod.resolve_channel = make_fake_resolve(SENDER_TG4, username="bcasttest")
    fc_bc = SenderClient([SenderMsg(50, sender_id=SENDER_TG4), SenderMsg(51, sender_id=-(10**12 + SENDER_TG4))])
    # msg 51 uses the external -100… form Telethon reports for channel senders; it must normalize
    # to the internal peer id (stamped + excluded from GetUsers) exactly like msg 50.
    res_bc = asyncio.run(fmod.fetch_channel(fc_bc, store, settings, "bcasttest"))
    assert fc_bc.user_calls == [], f"host-chat sender ids must never hit GetUsers: {fc_bc.user_calls}"
    assert res_bc.new_posts == 2 and res_bc.senders_cached == 0, res_bc
    bc_rows = {int(r["message_id"]): r for r in store.channel_posts(SENDER_TG4)}
    assert bc_rows[51]["sender_id"] == SENDER_TG4, "external -100… sender ids must normalize to internal peer ids"
    bc_senders = {SENDER_TG4: dg.channel_sender_row("bcasttest", "Broadcast Test")}
    assert dg.post_line(bc_rows[50], 0, bc_senders).startswith("[#50 | bcasttest(3205) |"), "username wins for channel senders"
    solo_senders = {SENDER_TG5: dg.channel_sender_row(None, "Solo Channel")}
    store.insert_posts(SENDER_TG5, [(60, "2026-12-15T10:00:00+00:00", "solo post")])
    store.record_senders(SENDER_TG5, [(60, SENDER_TG5)])  # broadcast-style: sender == host chat id
    solo_rows = {int(r["message_id"]): r for r in store.channel_posts(SENDER_TG5)}
    assert dg.post_line(solo_rows[60], 0, solo_senders).startswith("[#60 | Solo Channel(3206) |"), "title path for username-less channels"

    # ...and the CLI renders it end-to-end: view + digest prompt/tail use the stored channel identity
    out_bc = io.StringIO()
    with contextlib.redirect_stdout(out_bc):
        rc_bc = cli_mod.main(["telegram", "view", "--config", "config.toml", "-c", "@bcasttest"])
    assert rc_bc == 0 and "[#50 | bcasttest(3205) |" in out_bc.getvalue(), out_bc.getvalue()

    def sender_chat_bcast(s, system_prompt, user_content):
        cap["content"] = user_content
        return "Broadcast note (#50)."

    cap["content"] = ""
    dg._chat = sender_chat_bcast
    _, p_bc = dg.summarize_channel(settings, store, SENDER_TG4, "bcasttest", "Broadcast Test", period)
    dg._chat = real_chat_senders
    assert "[#50 | bcasttest(3205) |" in cap["content"], cap["content"]
    assert "### 50\n\n*bcasttest(3205) ·" in p_bc.read_text(), "tail shows channel-as-sender too"

    # -- reply attribution: `author → #target` on replies (prompt lines + plain view stay bare),
    # linkified anchors on -M/digest markdown; orphans link like any target, legacy NULL-sender rows drop it. Non-forum channel: links recorded, no threads.
    SENDER_TG6 = 3207
    store.add_channel(SENDER_TG6, "replychan", None)
    fmod.resolve_channel = make_fake_resolve(SENDER_TG6, username="replychan")
    msgs_r = [SenderMsg(70, sender_id=3110),                      # alice, top-level
              SenderMsg(71, sender_id=3111, rep=70),              # Bob replies to alice -> arrow
              SenderMsg(72, sender_id=3110, rep=999),             # orphan reply (target not stored)
              SenderMsg(73, rep=70)]                              # legacy NULL sender + reply -> both dropped? no: author omitted entirely
    fc_r = SenderClient(msgs_r, {})  # alice/Bob already cached globally -> zero RPCs expected
    res_r = asyncio.run(fmod.fetch_channel(fc_r, store, settings, "replychan"))
    assert fc_r.user_calls == [] and res_r.thread_stamped == 0, (fc_r.user_calls, res_r)
    rr = {int(r["message_id"]): r for r in store.channel_posts(SENDER_TG6)}
    assert [rr[m]["reply_to_msg_id"] for m in (71, 72, 73)] == [70, 999, 70], "reply links stored on non-forum channels"
    assert all(rr[m]["thread_id"] is None for m in rr), "non-forum: no thread stamps"

    rsenders = store.sender_rows([3110, 3111])
    line71 = dg.post_line(rr[71], 0, rsenders)
    assert line71.startswith("[#71 | Bob Builder(3111) → #70 |"), line71
    assert "→ #999" in dg.post_line(rr[72], 0, rsenders), "orphan replies show the bare target id"
    legacy73 = dg.post_line(rr[73], 0, rsenders)
    assert legacy73.startswith("[#73 |") and "→" not in legacy73.split("\n")[0], \
        f"NULL-sender rows drop reply attribution too: {legacy73}"

    out_rp = io.StringIO()
    with contextlib.redirect_stdout(out_rp):
        rc_rp = cli_mod.main(["telegram", "view", "--config", "config.toml", "-c", "@replychan"])
    rp_txt = out_rp.getvalue()
    assert "[#71 | Bob Builder(3111) → #70 |" in rp_txt, rp_txt
    assert "#72 | alice(3110) → #999 |" in rp_txt, "plain view keeps orphan targets bare"

    out_rm = io.StringIO()
    with contextlib.redirect_stdout(out_rm):
        rc_rm = cli_mod.main(["telegram", "view", "--config", "config.toml", "-M", "-c", "@replychan"])
    rm_txt = out_rm.getvalue()
    assert "*Bob Builder(3111) → [#70](#70) ·" in rm_txt, f"-M shows real replies as anchor links: {rm_txt}"
    assert "*alice(3110) → [#999](#999) ·" in rm_txt and "→ #70 ·" not in rm_txt and "→ #999 ·" not in rm_txt, \
        "-M linkifies every reply target — orphans included (inert links by design)"

    # topic-root chains are hidden at render time: reply_to == thread_id is Telegram's bookkeeping
    # link from a thread root to its own topic (the very chain _stamp_threads walks), never shown.
    def stamped(mid, reply, thread):
        return {"message_id": mid, "date": "2026-12-15T13:00:00+00:00", "text": f"post {mid}",
                "sender_id": 3110, "reply_to_msg_id": reply, "thread_id": thread}

    alice = {3110: {"username": "alice", "first_name": None, "last_name": None, "title": None}}
    hide_prompt = dg.post_line(stamped(900, 501, 501), 0, alice)
    assert hide_prompt.startswith("[#900 | alice(3110) |") and "\u2192" not in hide_prompt.split("\n")[0], \
        f"topic-anchor reply must render arrow-free in prompt lines: {hide_prompt}"
    plain_md = dg.posts_markdown([stamped(901, 501, 501)], alice)
    assert "*alice(3110) ·" in plain_md and "\u2192" not in plain_md, \
        f"-M/tail must hide topic-anchor arrows too: {plain_md}"
    show_md = dg.posts_markdown([stamped(902, 70, 501)], alice)
    assert "*alice(3110) → [#70](#70) ·" in show_md, "real replies inside a thread still render their anchor link"
    assert dg._display_reply(stamped(903, 501, None)) == 501, \
        "same id with no thread stamp is still a real reply (gating must compare against thread_id)"

finally:
    fmod.resolve_channel = real_resolve_s
print("PASS sender resolution: one RPC for missing ids, cache-once re-fetches, partial queries,"
      " chunking >200, shared senders resolved once; structural cast failures skip silently,"
      " genuine ones warn + retry next run")

# -- legacy DB migration adds sender_id ---------------------------------------------------
legacy_p = Path("legacy_sender.db")
lg = sqlite3.connect(str(legacy_p))
lg.executescript("""
CREATE TABLE channels (tg_id INTEGER PRIMARY KEY, username TEXT, title TEXT, added_at TEXT NOT NULL DEFAULT (datetime('now')));
CREATE TABLE posts (id INTEGER PRIMARY KEY, channel_tg_id INTEGER NOT NULL REFERENCES channels(tg_id) ON DELETE CASCADE,
                    message_id INTEGER NOT NULL, date TEXT NOT NULL, text TEXT NOT NULL DEFAULT '', raw_json TEXT,
                    UNIQUE(channel_tg_id, message_id));
INSERT INTO channels (tg_id, username) VALUES (9, 'legacy');
INSERT INTO posts (channel_tg_id, message_id, date, text) VALUES (9, 1, '2026-12-15T10:00:00+00:00', 'old row');
""")
lg.commit(); lg.close()
s_leg = Store(legacy_p)
leg_rows = s_leg.posts_in_range(9, "2026-01-01", "2027-01-01")
assert "sender_id" in leg_rows[0].keys(), "migration must add posts.sender_id to legacy DBs"
assert leg_rows[0]["sender_id"] is None and dg.post_line(leg_rows[0], 0).startswith("[#1 |"), "legacy rows render author-less"
s_leg.close(); legacy_p.unlink()
print("PASS sender migration on legacy database (ALTER adds posts.sender_id)")

# ------------------------------------------------------------------- aliases ----
from tgdigest import aliases as amod  # noqa: E402

# -- charset & v0.41 pool pins --------------------------------------------------
assert amod.valid_alias("subs") and amod.valid_alias("a_b_12") and amod.valid_alias("x" * 40)
assert not amod.valid_alias("x"), "aliases need at least 2 chars"
assert not amod.valid_alias("x" * 41), "the 40-char cap is strict"
assert not amod.valid_alias("Subs") and not amod.valid_alias("foo bar") and not amod.valid_alias("foo-bar")
assert not amod.valid_alias(None) and not amod.valid_alias(5) and not amod.valid_alias("")
# the v0.39 clash builder is GONE since v0.41: a channel's token may equal its own @username
assert not hasattr(amod, "alias_username_clash"), "the own-username-clash rule died with v0.41"

# self-adoption exemption: reserved_tokens(except_tg_id=...) drops ONE channel's OWN reservations so
# re-enrolling under its own @username never reads as a collision — another entity's hold still rejects.
pool_p = Path("alias_pool.db")
if pool_p.exists():
    pool_p.unlink()
ps = Store(pool_p)
ps.add_channel(7001, "News_Ru", "News")
ps.set_channel_alias(7001, "news_alias")
full = amod.reserved_tokens(ps)
assert full.get("news_ru", "").startswith("the @username handle of @News_Ru") and full.get("news_alias"), full
excl = amod.reserved_tokens(ps, except_tg_id=7001)
assert "news_ru" not in excl and "news_alias" not in excl, "self never counts as a collision"
ps.add_channel(7002, "TakenUser", None)          # another entity's handle must still reserve against adoption
ps.set_channel_alias(7002, "taken_tok")
excl2 = amod.reserved_tokens(ps, except_tg_id=7001)
assert excl2.get("takenuser", "").startswith("the @username handle of @TakenUser"), excl2
assert excl2.get("taken_tok", "").startswith("the channel alias of"), excl2
assert amod.reserved_tokens(ps, except_tg_id=7002).get("news_ru"), "exclusion is per-entity only"
ps.close()
pool_p.unlink()
print("PASS alias charset: [a-z0-9_] 2–40 enforced; pool excludes the adopting entity's OWN reservations only")

# -- legacy migrations (v0.40): alias survival + topic_subs drop/shell-delete + raw_json drop ----
legacy_a = Path("legacy_aliases.db")
la = sqlite3.connect(str(legacy_a))
la.executescript("""
CREATE TABLE channels (tg_id INTEGER PRIMARY KEY, username TEXT, title TEXT, last_fetched_at TEXT, alias TEXT,
                       added_at TEXT NOT NULL DEFAULT (datetime('now')));
CREATE TABLE posts (id INTEGER PRIMARY KEY, channel_tg_id INTEGER NOT NULL REFERENCES channels(tg_id) ON DELETE CASCADE,
                    message_id INTEGER NOT NULL, date TEXT NOT NULL, text TEXT NOT NULL DEFAULT '', raw_json TEXT,
                    UNIQUE(channel_tg_id, message_id));
CREATE TABLE topics (tg_id INTEGER NOT NULL, topic_id INTEGER NOT NULL, title TEXT, alias TEXT, top_message INTEGER,
                     closed INTEGER NOT NULL DEFAULT 0, fetched_at TEXT, PRIMARY KEY (tg_id, topic_id));
CREATE INDEX idx_topics_alias ON topics(alias);   -- the LLM-era index: DROP COLUMN is blocked by it, so the migration must drop indexes first
INSERT INTO channels (tg_id, username, alias) VALUES
    (11, 'legacyalias', 'legacyalias'),   -- username-derived token — survives untouched
    (12, NULL, 'generated_old');          -- old generated token: valid now, simply stays (v0.40 wiped nothing)
INSERT INTO topics (tg_id, topic_id, title, alias) VALUES (11, 501, 'Old topic', 'subs_feed');
""")
la.commit(); la.close()
s_al = Store(legacy_a)  # opening: ALTER adds whole_channel etc.; no topic_subs here -> the drop block skips
rows_al = {int(r["tg_id"]): r for r in s_al.list_channels()}
assert rows_al[11]["alias"] == "legacyalias", "username-derived alias survives re-opens untouched"
assert rows_al[12]["alias"] == "generated_old", \
    "v0.40 wipes no aliases at all — a straggler generated token is just another valid handle now"
assert all(bool(r["whole_channel"]) for r in s_al.list_channels()), "legacy rows backfill as whole-channel enrollments"
assert "raw_json" not in {c[1] for c in s_al.conn.execute("PRAGMA table_info(posts)")}, \
    "posts.raw_json is dropped on first open under v0.40"
# v0.49: topics.alias is migrated away too — the column AND any index on it (the LLM-era idx_topics_alias) go together
assert "alias" not in {c[1] for c in s_al.conn.execute("PRAGMA table_info(topics)")}, \
    "topics.alias is dropped on first open under v0.49"
assert "idx_topics_alias" not in {r[0] for r in s_al.conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}, \
    "the index blocking the drop goes with it"
# aliases assigned after the open always survive re-opens; the partial unique index still enforces them
s_al.set_channel_alias(12, "manual_pick")
try:
    s_al.set_channel_alias(12, "legacyalias")
    raise AssertionError("channel alias uniqueness must still be enforced by the partial index")
except sqlite3.IntegrityError:
    pass
s_al.close()
s_al = Store(legacy_a)  # reopen is a harmless no-op — user-chosen aliases persist
assert s_al.channel_alias(12) == "manual_pick" and s_al.channel_alias(11) == "legacyalias"
# topics.alias is gone entirely now (v0.49 migration above); enumeration round-trips titles only
s_al.replace_topics(11, [(501, "Old topic v2", None, False, "2026-12-15T00:00:00+00:00")])
assert [r["title"] for r in s_al.list_topics(11)] == ["Old topic v2"]
# The topic watermark derives from stored posts alone (no cursor column), like board watermarks
s_al.insert_posts(11, [(42, "2026-12-15T10:00:00+00:00", "topic post"),
                       (43, "2026-12-15T11:00:00+00:00", "later topic post")])
s_al.conn.execute("UPDATE posts SET thread_id=501 WHERE channel_tg_id=11")
s_al.conn.commit()
assert s_al.topic_watermark(11, 501) == 43 and s_al.topic_watermark(11, 999) == 0
# disabled_topics: absence = enabled; set/get round-trips; removal cascades them with the channel
s_al.set_disabled_topics(11, [501])
assert s_al.disabled_topic_ids(11) == {501} and s_al.disabled_topic_ids(13) == set()
s_al.remove_channel(11)
assert s_al.disabled_topic_ids(11) == set(), "disabled state must cascade away with its channel"
s_al.close(); legacy_a.unlink()

# v0.39 -> v0.40 upgrade path: a DB that still HAS topic_subs loses it on first open, together with
# every whole_channel=0 shell row — their posts/topics/disabled_topics cascade with them (FK ON).
legacy_u = Path("legacy_upgrade.db")
lu = sqlite3.connect(str(legacy_u))
lu.executescript("""
CREATE TABLE channels (tg_id INTEGER PRIMARY KEY, username TEXT, title TEXT, last_fetched_at TEXT, alias TEXT,
                       whole_channel INTEGER NOT NULL DEFAULT 1, added_at TEXT NOT NULL DEFAULT (datetime('now')));
CREATE TABLE posts (id INTEGER PRIMARY KEY, channel_tg_id INTEGER NOT NULL REFERENCES channels(tg_id) ON DELETE CASCADE,
                    message_id INTEGER NOT NULL, date TEXT NOT NULL, text TEXT NOT NULL DEFAULT '', raw_json TEXT,
                    UNIQUE(channel_tg_id, message_id));
CREATE TABLE topics (tg_id INTEGER NOT NULL, topic_id INTEGER NOT NULL, title TEXT, top_message INTEGER,
                     closed INTEGER NOT NULL DEFAULT 0, fetched_at TEXT, PRIMARY KEY (tg_id, topic_id));
CREATE TABLE topic_subs (tg_id INTEGER NOT NULL REFERENCES channels(tg_id) ON DELETE CASCADE,
                         topic_id INTEGER NOT NULL, alias TEXT NOT NULL UNIQUE, added_at TEXT,
                         PRIMARY KEY (tg_id, topic_id));
INSERT INTO channels (tg_id, username, title, whole_channel) VALUES
    (21, 'keepwhole', 'Whole Group', 1),
    (22, NULL, 'Shell Group', 0);        -- topic-only shell — must go
INSERT INTO posts (channel_tg_id, message_id, date, text) VALUES
    (21, 1, '2026-12-15T10:00:00+00:00', 'keep me'),
    (22, 2, '2026-12-15T10:00:00+00:00', 'shell post dies with the shell');
INSERT INTO topics (tg_id, topic_id, title) VALUES (22, 701, 'Shell topic');
INSERT INTO topic_subs (tg_id, topic_id, alias) VALUES (22, 701, 'shell_topic');
""")
lu.commit(); lu.close()
s_up = Store(legacy_u)  # opening: the guarded block drops topic_subs + every shell
assert "topic_subs" not in {r["name"] for r in s_up.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}, \
    "the topic_subs store must be gone on first open under v0.40"
up_ids = {int(r["tg_id"]) for r in s_up.list_channels()}
assert up_ids == {21}, f"topic-only shells are deleted (cascade takes their posts/topics); only whole rows survive: {up_ids}"
assert len(s_up.conn.execute("SELECT 1 FROM posts WHERE channel_tg_id=22").fetchall()) == 0, "shell posts must cascade away"
s_up.close(); legacy_u.unlink()
print("PASS legacy migrations v0.40/v0.49: aliases never wiped + partial unique index enforced; topic_subs dropped"
      " with every shell cascaded; raw_json columns gone on both paths; topics.alias (and its LLM-era index) dropped;"
      " disabled_topics cascade + post-derived watermarks")

# -- resolver precedence + spec surface (shared store) ----------------------------------
TG_DUP_U, TG_DUP_A = 5101, 5102
store.add_channel(TG_DUP_U, "dupname", "Dup Owner")
store.add_channel(TG_DUP_A, None, "Squatter Group")
store.set_channel_alias(TG_DUP_A, "dupname")  # legacy squat state — the token predates mandatory user-chosen ones
by_id, by_user, by_alias = cli_mod._snapshot(store)
assert int(cli_mod._resolve_row("@dupname", by_id, by_user, by_alias)["tg_id"]) == TG_DUP_U, \
    "the @username space reaches the owner only — aliases never answer a prefixed spec"
assert int(cli_mod._resolve_row("dupname", by_id, by_user, by_alias)["tg_id"]) == TG_DUP_A, \
    "bare tokens resolve their holder: by_alias wins before any clash error (grandfather mechanics)"
assert int(cli_mod._resolve_row(str(TG_DUP_A), by_id, by_user, by_alias)["tg_id"]) == TG_DUP_A, "numeric specs keep working bit-for-bit"
assert cli_mod._resolve_row("nosuchthing", by_id, by_user, by_alias) is None
# a bare token equal to some stored channel's @username (with no alias squatting it) is refused naming both forms
try:
    cli_mod._resolve_row("modetest", by_id, by_user, by_alias)
    raise AssertionError("a bare username spec must be refused")
except ConfigError as exc:
    assert "-c @modetest" in str(exc), exc

# -- fetch never assigns aliases and never touches the LLM (the fill hook is gone) -------
real_chat_man = dg._chat
TG_AV = 5110
real_resolve_man = fmod.resolve_channel
fmod.resolve_channel = make_fake_entity(TG_AV, username="aliasview", title="Alias View Forum")
man_calls: list[str] = []
def man_boom(s, sys_p, user_c):
    man_calls.append(user_c)
    raise RuntimeError("server down — nothing may call the LLM anymore")
dg._chat = man_boom
av_client = ForumClient([
    ForumMsg(10, "subs one", rep=710),     # topic-root reply: anchor chain -> thread 710
    ForumMsg(11, "beta one", rep=711),     # second topic in the same group
    ForumMsg(12, "general post"),          # no reply at all -> NULL-thread bucket
], topics=[SimpleNamespace(id=710, title="Subscriptions", top_message=None, closed=False),
           SimpleNamespace(id=711, title="Beta Chat", top_message=None, closed=True)])
res_av = asyncio.run(fmod.fetch_channel(av_client, store, settings, "aliasview"))
assert res_av.new_posts == 3 and len(man_calls) == 0, (res_av, man_calls)
threads_av = {r["message_id"]: r["thread_id"] for r in store.conn.execute(
    "SELECT message_id, thread_id FROM posts WHERE channel_tg_id=?", (TG_AV,))}
assert threads_av == {10: 710, 11: 711, 12: None}, threads_av
assert store.channel_alias(TG_AV) is None and not hasattr(res_av, "aliases_filled"), \
    "fetch imports data only — aliases come from subscribe -a, never from a download"

# The manual regime seeds what resolution needs (exactly what `telegram subscribe` will do in CLI form):
store.set_channel_alias(TG_AV, "aliasview")
store.set_disabled_topics(TG_AV, [711])   # Beta Chat disabled — v0.49: its posts ARE stored, just hidden at read time

# -- view through aliases: bare channel + NUMERIC composite; alias slots die, disabled topics narrate --
out_va = io.StringIO(); err_va = io.StringIO()
with contextlib.redirect_stdout(out_va), contextlib.redirect_stderr(err_va):
    rc_va = cli_mod.main(["telegram", "view", "--config", "config.toml", "-c", "aliasview/710"])
va_txt = out_va.getvalue()
assert rc_va == 0 and "subs one" in va_txt, (rc_va, va_txt)
assert "beta one" not in va_txt and "general post" not in va_txt, "topic scoping must exclude other threads/general"
out_vb = io.StringIO()
with contextlib.redirect_stdout(out_vb):
    rc_vb = cli_mod.main(["telegram", "view", "--config", "config.toml", "-c", "aliasview"])
vb_txt = out_vb.getvalue()
assert rc_vb == 0 and "subs one" in vb_txt and "general post" in vb_txt, vb_txt
assert "beta one" not in vb_txt and "hidden in disabled topic" in vb_txt, \
    f"v0.49 read-time exclusion: a whole-channel view hides disabled topics' stored posts (counted): {vb_txt}"
# v0.40: topic slots are NUMERIC ids only — a former topic-alias token is just an unknown spec now
out_vc = io.StringIO(); err_vc = io.StringIO()
with contextlib.redirect_stdout(out_vc), contextlib.redirect_stderr(err_vc):
    rc_vc2 = cli_mod.main(["telegram", "view", "--config", "config.toml", "-c", "subs_feed"])
assert rc_vc2 == 2 and out_vc.getvalue() == "" and "not in the database" in err_vc.getvalue(), \
    (rc_vc2, err_vc.getvalue())
# v0.49: an explicit target on a DISABLED topic is ALLOWED — shown with a stderr narration, never silent
out_vd = io.StringIO(); err_vd = io.StringIO()
with contextlib.redirect_stdout(out_vd), contextlib.redirect_stderr(err_vd):
    rc_vd = cli_mod.main(["telegram", "view", "--config", "config.toml", "-c", "aliasview/711"])
vd_txt = out_vd.getvalue() + err_vd.getvalue()
assert rc_vd == 0 and "beta one" in out_vd.getvalue(), (rc_vd, vd_txt)
assert "DISABLED" in err_vd.getvalue() and "#711" in err_vd.getvalue() and "telegram subs -e" in err_vd.getvalue(), \
    (rc_vd, err_vd.getvalue())
print("PASS view via aliases: bare channel + numeric composite scoping; alias slots die with v0.40;"
      " whole-channel views hide disabled topics' posts at read time; explicit disabled targets allowed"
      " with stderr narration")

# -- digest filename contract: v0.41 — ALIAS ONLY; every topic scope keeps the _t<id> infix ----------
dg._chat = lambda s, sys_p, user_c: "Body (#10)."
_, p_av_t = dg.summarize_channel(settings, store, TG_AV, "aliasview", "Alias View Forum", period,
                              thread_id=710, topic_title="Subscriptions")
assert p_av_t == settings.paths.out_dir / period.label / f"telegram_aliasview_t710_{period.label}.md" and p_av_t.is_file(), p_av_t
_, p_av_w = dg.summarize_channel(settings, store, TG_AV, "aliasview", "Alias View Forum", period)
assert p_av_w == settings.paths.out_dir / period.label / f"telegram_aliasview_{period.label}.md" and p_av_w.is_file(), p_av_w
# topics without enumeration rows keep the numeric-id infix — same contract for every topic now
store.insert_posts(TG_AV, [(13, "2026-12-15T13:00:00+00:00", "orphan thread post")])
store.conn.execute("UPDATE posts SET thread_id=999 WHERE channel_tg_id=? AND message_id=13", (TG_AV,))
store.conn.commit()
_, p_av_n = dg.summarize_channel(settings, store, TG_AV, "aliasview", "Alias View Forum", period, thread_id=999)
assert p_av_n == settings.paths.out_dir / period.label / f"telegram_aliasview_t999_{period.label}.md" and p_av_n.is_file(), p_av_n
# v0.41: the tg<id>/username fallbacks are DEAD — write surfaces refuse rows that carry no token,
# naming the fix; read-only listings keep showing bare ids honestly (pinned in the subs section below).
TG_TGFB = 5120
store.add_channel(TG_TGFB, None, None)
store.insert_posts(TG_TGFB, [(1, "2026-12-15T10:00:00+00:00", "nameless post")])
try:
    dg.summarize_channel(settings, store, TG_TGFB, None, None, period)
    raise AssertionError("a row with neither alias nor username must refuse a digest filename")
except ConfigError as exc:
    assert "no stored alias" in str(exc) and "telegram sub -c" in str(exc), str(exc)
# ...and a bare username no longer names files either — same refusal, entity identified by @username
TG_UNF = 5121
store.add_channel(TG_UNF, "unfilledchan", "Unfilled")
store.insert_posts(TG_UNF, [(1, "2026-12-15T11:00:00+00:00", "pre-fill post")])
try:
    dg.summarize_channel(settings, store, TG_UNF, "unfilledchan", "Unfilled", period)
    raise AssertionError("the username fallback died with v0.41 — an alias-less row must refuse")
except ConfigError as exc:
    assert "@unfilledchan" in str(exc), str(exc)
# the named fix works: assign a token and the digest writes under the plain alias name
TG_FIX = 5123
store.add_channel(TG_FIX, None, "Fixed Later")
store.set_channel_alias(TG_FIX, "fixtok")
store.insert_posts(TG_FIX, [(1, "2026-12-15T12:00:00+00:00", "fixed post")])
_, p_fix = dg.summarize_channel(settings, store, TG_FIX, None, "Fixed Later", period)
assert p_fix == settings.paths.out_dir / period.label / f"telegram_fixtok_{period.label}.md" and p_fix.is_file(), p_fix

# -- CLI summarize: numeric composite end-to-end + disabled-topic refusal + lenient unknowns ----
day_label = resolve_periods(flags(day="2026-12-15"))[0].label
prev_phase_av = cli_mod._fetch_phase
cli_mod._fetch_phase = spy_success  # summarize always catches up first - keep these runs offline
out_cs = io.StringIO(); err_cs = io.StringIO()
with contextlib.redirect_stdout(out_cs), contextlib.redirect_stderr(err_cs):
    rc_cs = cli_mod.main(["telegram", "summarize", "--config", "config.toml", "--day", "2026-12-15", "-c", "aliasview/710", "-f"])
cli_digest = settings.paths.out_dir / day_label / f"telegram_aliasview_t710_{day_label}.md"
assert rc_cs == 0 and cli_digest.is_file() and "1 digest(s) written" in out_cs.getvalue(), (rc_cs, out_cs.getvalue())
# the same scope without -f skips on its own _t<id> file exactly like any other artifact
out_csk = io.StringIO(); err_csk = io.StringIO()
with contextlib.redirect_stdout(out_csk), contextlib.redirect_stderr(err_csk):
    rc_csk = cli_mod.main(["telegram", "summarize", "--config", "config.toml", "--day", "2026-12-15", "-c", "aliasview/710"])
assert rc_csk == 0 and "exists — skipping" in out_csk.getvalue(), out_csk.getvalue()
# v0.49 store-all: a DISABLED topic is allowed at queue time with stderr narration — its posts are
# stored, so the digest proceeds under the _t<id> name like any explicit scope
out_cd = io.StringIO(); err_cd = io.StringIO()
with contextlib.redirect_stdout(out_cd), contextlib.redirect_stderr(err_cd):
    rc_cd = cli_mod.main(["telegram", "summarize", "--config", "config.toml", "--day", "2026-12-15", "-c", "aliasview/711"])
cd_out, cd_err = out_cd.getvalue(), err_cd.getvalue()
cli_digest_d = settings.paths.out_dir / day_label / f"telegram_aliasview_t711_{day_label}.md"
assert rc_cd == 0 and cli_digest_d.is_file() and "DISABLED" in cd_err and "#711" in cd_err \
    and "telegram subs -e" in cd_err, (rc_cd, cd_out, cd_err)
# non-numeric slot garbage dies in parse — exit 2 before any resolution or refresh (topic aliases are gone)
out_ce = io.StringIO(); err_ce = io.StringIO()
with contextlib.redirect_stdout(out_ce), contextlib.redirect_stderr(err_ce):
    rc_ce = cli_mod.main(["telegram", "summarize", "--config", "config.toml", "--day", "2026-12-15", "-c", "aliasview/zzz_missing"])
assert rc_ce == 2 and "NUMERIC" in err_ce.getvalue(), (rc_ce, err_ce.getvalue())
# an unknown channel hint now points at subscribe, not fetch
out_cu = io.StringIO(); err_cu = io.StringIO()
with contextlib.redirect_stdout(out_cu), contextlib.redirect_stderr(err_cu):
    rc_cu = cli_mod.main(["telegram", "summarize", "--config", "config.toml", "--day", "2026-12-15", "-c", "nosuchchan"])
assert rc_cu == 1 and "tgdigest telegram sub" in err_cu.getvalue(), (rc_cu, err_cu.getvalue())
cli_mod._fetch_phase = prev_phase_av
print("PASS digest filenames: alias-only since v0.41 (topic scopes keep the _t<id> infix under their day folder);"
      " tokenless rows refuse with the fix named; CLI numeric composite summarize + skip gate;"
      " disabled topics digested when explicitly targeted (narrated on stderr); alias slots are parse garbage")

# -- `subscriptions` listing: channel rows + nested [x]/[ ] topic state lines -------------------
out_sub2 = io.StringIO()
with contextlib.redirect_stdout(out_sub2):
    rc_sub2 = cli_mod.main(["telegram", "subscriptions", "--config", "config.toml"])
sub2_txt = out_sub2.getvalue()
sub2_lines = sub2_txt.splitlines()
assert rc_sub2 == 0, (rc_sub2, sub2_txt[:300])
assert "ALIAS" in sub2_lines[0] and "TITLE" in sub2_lines[0] and "LAST FETCH" in sub2_lines[0], sub2_lines[0]
firsts = {(ln.split()[1] if ln.startswith(("[x]", "[ ]")) else ln.split()[0]) for ln in sub2_lines[1:] if ln.strip() and not ln.startswith("    ")}
assert "aliasview" in firsts, "aliased channel leads with its token"
assert "@unfilledchan" in firsts, "username'd channel without a stored alias falls back to @username"
assert "5120" in firsts, "never-named channel shows its bare numeric id (no tg prefix since v0.41)"
# v0.40: topics NEST under their channel as [x]/[ ] state lines — no promoted rows, no target suffixes
nested = {ln.strip() for ln in sub2_lines if ln.startswith("    ") and "#710" in ln}
assert len(nested) == 1 and nested.pop().startswith("[x] #710 · Subscriptions ·"), \
    f"enabled topic line: {sub2_txt}"
disabled_lines = [ln.strip() for ln in sub2_lines if ln.startswith("    ") and "#711" in ln]
assert len(disabled_lines) == 1 and disabled_lines[0].startswith("[ ] #711 · Beta Chat · [closed] ·"), \
    f"disabled topic line keeps its cache title/closed marker: {sub2_txt}"
# the target-suffix era is over — nothing names `-c <token>/<tid>` as a removal target anymore
assert "target -c" not in sub2_txt, f"no target suffixes on the v0.40 listing: {sub2_txt}"
# orphan thread stamps (topics the live cache no longer knows) still nest under their channel
assert any(ln.strip().startswith("[x] #999") for ln in sub2_lines), \
    f"post-stamped topics without a cached enumeration row must stay visible: {sub2_txt}"
print("PASS subscriptions listing v0.40: token fallbacks on channel rows; nested [x]/[ ] topic lines"
      " (cache titles, closed markers, post counts); no promoted rows and no target suffixes")

# -- alias next to numeric id on every stdout surface (fetch/update lines, view/subscriptions/remove) ---
disp_resolve = fmod.resolve_channel
disp_start = getattr(fmod, "start_client", None)
dg._chat = man_boom  # re-arm the boom stub: any LLM call from a download must blow up loudly
man_calls.clear()

# stored username-less channel with a user-chosen token: numeric openers keep their `id <n> (alias)`
# decoration while result lines LEAD with the bare token — since v0.39 the alias IS the handle.
# Nothing is ever assigned or announced by the download itself (no `· aliases filled:` segment exists anymore)
TG_ID = 5150
store.add_channel(TG_ID, None, "Nameless Group")
store.set_channel_alias(TG_ID, "nameless_group")
fmod.resolve_channel = make_fake_entity(TG_ID, title="Nameless Group", forum=False)
out_df = io.StringIO()
with contextlib.redirect_stdout(out_df):
    res_disp, fails_disp = asyncio.run(fmod.fetch_all(ForumClient([ForumMsg(1, "hello")]), store, settings, [str(TG_ID)]))
d_txt = out_df.getvalue()
assert fails_disp == 0 and len(man_calls) == 0, (fails_disp, man_calls, d_txt)
assert f"Fetching id {TG_ID} (nameless_group) ..." in d_txt and "nameless_group: +1 new post(s)" in d_txt, d_txt
out_du = io.StringIO()
with contextlib.redirect_stdout(out_du):
    res_dup, fails_dup = asyncio.run(fmod.update_all(ForumClient([ForumMsg(2, "again")]), store, settings, [str(TG_ID)]))
u_txt = out_du.getvalue()
assert f"Updating id {TG_ID} (nameless_group) ..." in u_txt and "nameless_group: +1 new post(s)" in u_txt, u_txt
assert "aliases filled" not in u_txt + d_txt

# to_stderr=True (summarize --stdout mode): opener + result lines go to stderr, stdout stays clean;
# the default (above) keeps them on stdout for fetch/update
out_de, err_de = io.StringIO(), io.StringIO()
with contextlib.redirect_stdout(out_de), contextlib.redirect_stderr(err_de):
    # re-deliver the already-stored #2: dedupe keeps the post count at 2 for the view pin below
    res_de, fails_de = asyncio.run(fmod.update_all(ForumClient([ForumMsg(2, "again")]), store, settings,
                                                   [str(TG_ID)], to_stderr=True))
assert fails_de == 0 and out_de.getvalue() == "", f"to_stderr must keep stdout clean: {out_de.getvalue()!r}"
assert f"Updating id {TG_ID} (nameless_group) ..." in err_de.getvalue() \
    and "nameless_group: +0 new post(s)" in err_de.getvalue(), err_de.getvalue()

# @username surfaces stay bit-for-bit: no parens even when the channel has no stored alias —
# downloads never assign one now; only `subscribe -a` does
TG_UN = 5151
fmod.resolve_channel = make_fake_entity(TG_UN, username="dispuser", title="Disp User Group", forum=False)
out_dn = io.StringIO()
with contextlib.redirect_stdout(out_dn):
    res_dn, fails_dn = asyncio.run(fmod.fetch_all(ForumClient([ForumMsg(1, "hi")]), store, settings, ["dispuser"]))
n_txt = out_dn.getvalue()
assert f"Fetching @dispuser ..." in n_txt and f"  @dispuser: +1 new post(s)" in n_txt, n_txt
assert "(disp" not in n_txt and store.channel_alias(TG_UN) is None and len(man_calls) == 0, \
    f"@username lines must stay unchanged and alias-free after a download: {n_txt!r}"

# view header LEADS with the stored alias for username-less channels — the alias is the handle, so
# no `tg<id>` decoration here anymore (fetch/update/remove lines keep it; those report rows by id)
out_dv = io.StringIO()
with contextlib.redirect_stdout(out_dv):
    rc_dv = cli_mod.main(["telegram", "view", "--config", "config.toml", "-c", str(TG_ID)])
assert rc_dv == 0 and out_dv.getvalue().startswith("nameless_group (Nameless Group) — 2 post(s), oldest first"), \
    out_dv.getvalue()
assert f"tg{TG_ID}" not in out_dv.getvalue(), out_dv.getvalue()   # the numeric id is gone from this surface entirely

# a nameless forum with post-stamped topics: nested [x] state lines under its token row, never a
# composite target hint (v0.40 has nothing to address them by)
TG_TF = 5160
store.add_channel(TG_TF, None, "Nameless Forum")
store.set_channel_alias(TG_TF, "nameless_forum")
store.insert_posts(TG_TF, [(1, "2026-12-15T10:00:00+00:00", "thread post"),
                           (2, "2026-12-15T11:00:00+00:00", "second thread post")])
store.conn.execute("UPDATE posts SET thread_id=901 WHERE channel_tg_id=?", (TG_TF,))
store.conn.commit()
out_dt = io.StringIO()
with contextlib.redirect_stdout(out_dt):
    rc_dt = cli_mod.main(["telegram", "subscriptions", "--config", "config.toml"])
t_txt = out_dt.getvalue()
assert rc_dt == 0 and "[x] #901" in t_txt and "2 post(s)" in t_txt, t_txt
assert "/901" not in t_txt, f"no composite target hints anywhere on the listing: {t_txt}"
store.remove_channel(TG_TF)   # cascade the fixture posts away; later listings see no trace of it

# remove confirmation carries the alias too — last, since it deletes TG_ID from the shared store
out_dr = io.StringIO()
with contextlib.redirect_stdout(out_dr):
    rc_dr = cli_mod.main(["telegram", "unsub", "--config", "config.toml", "-c", str(TG_ID)])
assert rc_dr == 0 and "Removed nameless_group (" in out_dr.getvalue(), out_dr.getvalue()

fmod.resolve_channel = disp_resolve
dg._chat = real_chat_man
if disp_start is not None:
    fmod.start_client = disp_start
print("PASS alias surface: stored aliases lead fetch/update result lines, removal confirmations and view headers;"
      " downloads assign nothing (zero LLM calls, no `aliases filled` segment); @username surfaces unchanged")

# ------------------------------------------------ telegram subscribe (manual aliases) ----
# The phase-3 add path: one entity per invocation, user-chosen token validated against the whole
# namespace pool BEFORE any network work, first window import with exact rollback on failure.
# Re-registration of an enrolled entity is a pure report — zero network, zero writes; tokens are never
# generated or adopted and must DIFFER from the channel's own @username (v0.39). Shared `store`, fresh
# 61xx ids so nothing collides with earlier pins.


class FailClient(FakeClient):
    """Stub whose stream dies after one message — exercises every rollback path."""

    def iter_messages(self, entity, min_id=None, limit=None, **extra):
        self.calls.append({"min_id": min_id, "limit": limit} | extra)

        async def gen():
            yield FakeMsg(1)
            raise RuntimeError("network died mid-import")

        return gen()


def boom_start(*a, **kw):  # zero-network pin: any client creation from here is a test bug
    raise AssertionError("subscribe validation/guards must not create a client")


real_sub_resolve = fmod.resolve_channel
real_sub_start = getattr(fmod, "start_client", None)

# stdin control for the v0.38 prompt paths: canned responses are consumed in order and an exhausted
# list raises EOFError exactly like a closed tty — no prompt can ever block this suite.
_real_input = builtins.input
_stdin_responses: list[str] = []


_stdin_prompts: list[str] = []   # CPython prints input()'s prompt at the C level — invisible to redirect_stdout,


def _fake_input(prompt=""):      # so pinning prompt text means recording what was asked (v0.52 filters pins)
    _stdin_prompts.append(str(prompt))
    if not _stdin_responses:
        raise EOFError
    return _stdin_responses.pop(0)


# -- v0.40: `-c CHANNEL` is argparse-REQUIRED and `-t` no longer exists at all -------------------
for argv, needle in ((["telegram", "subscribe"], "-c/--channel"),
                     (["telegram", "subscribe", "-c", "modetest", "-t", "5100/7"], "-t")):
    err_g = io.StringIO()
    try:
        with contextlib.redirect_stderr(err_g):
            cli_mod.main(argv + ["--config", "config.toml"])
        raise AssertionError(f"{argv!r} must die inside argparse")
    except SystemExit as exc:
        assert exc.code == 2 and needle in err_g.getvalue(), (exc.code, err_g.getvalue())

fmod.start_client = boom_start
builtins.input = _fake_input
try:
    # -- a STORED anonymous row without -a still prompts before any client exists; an unanswered ----
    # prompt (closed stdin) degrades honestly to rc-2 naming `-a`, with zero writes and zero network.
    # (Brand-new channels no longer fail here — their token decision moved to post-resolution.) -----
    store.add_channel(6192, None, "Prompt Shell")
    _stdin_responses[:] = []
    err_na = io.StringIO()
    with contextlib.redirect_stderr(err_na):
        rc = cli_mod.main(["telegram", "subscribe", "--config", "config.toml", "-c", str(6192)])
    assert rc == 2 and "no alias entered" in err_na.getvalue() and "`-a <alias>`" in err_na.getvalue(), (rc, err_na.getvalue())
    assert store.channel_alias(6192) is None, "an unanswered prompt must write nothing"

    # -- invalid token shape + namespace-pool collisions: all rejected before any client ----
    store.add_channel(6190, None, "Sub Taken Host")            # squatter holding the collision token
    store.set_channel_alias(6190, "subtaken")
    for bad in ("Bad!Name", "x", "a" * 41):
        err_bs = io.StringIO()
        with contextlib.redirect_stderr(err_bs):
            rc = cli_mod.main(["telegram", "subscribe", "--config", "config.toml", "-c", "@brandnew", "-a", bad])
        assert rc == 2 and "invalid alias" in err_bs.getvalue(), (rc, bad, err_bs.getvalue())
    err_c1 = io.StringIO()
    with contextlib.redirect_stderr(err_c1):
        rc = cli_mod.main(["telegram", "subscribe", "--config", "config.toml", "-c", "@brandnew", "-a", "subtaken"])
    assert rc == 2 and "already taken" in err_c1.getvalue(), (rc, err_c1.getvalue())
    err_c2 = io.StringIO()
    with contextlib.redirect_stderr(err_c2):
        rc = cli_mod.main(["telegram", "subscribe", "--config", "config.toml", "-c", "@brandnew", "-a", "modetest"])
    assert rc == 2 and "@username handle" in err_c2.getvalue(), (rc, err_c2.getvalue())

except AssertionError:
    fmod.resolve_channel = real_sub_resolve
    if real_sub_start is not None:
        fmod.start_client = real_sub_start
    raise

# -- successful fresh-channel add: enrolled row, stored token, first window import ----------
TG_SUB = 6101
fmod.resolve_channel = make_fake_resolve(TG_SUB, username=None, title="Sub Test")
fc_sub = FakeClient([FakeMsg(21), FakeMsg(22)])


async def fake_start_fc(*a, **kw):
    return fc_sub


fmod.start_client = fake_start_fc
try:
    os.environ["TGDIGEST_FETCH_LIMIT"] = "5"   # v0.45: window depth is config/env only now — no flag exists
    try:
        out_s = io.StringIO()
        with contextlib.redirect_stdout(out_s):
            rc = cli_mod.main(["telegram", "subscribe", "--config", "config.toml", "-c", "@subtestnew", "-a", "subnews"])
        assert rc == 0, (rc, out_s.getvalue())
        assert "alias subnews" in out_s.getvalue() and "+2 new post(s)" in out_s.getvalue(), out_s.getvalue()
        assert store.channel_whole(TG_SUB) == 1 and store.channel_alias(TG_SUB) == "subnews"
        assert fc_sub.calls == [{"min_id": 0, "limit": 5}], f"first window must honour TGDIGEST_FETCH_LIMIT: {fc_sub.calls}"
        assert store.max_message_id(TG_SUB) == 22
    finally:
        os.environ.pop("TGDIGEST_FETCH_LIMIT", None)

    # -- re-registration is a report: zero network (boom start), also via either spec form ----
    fmod.start_client = boom_start
    out_r1 = io.StringIO()
    with contextlib.redirect_stdout(out_r1):
        rc = cli_mod.main(["telegram", "subscribe", "--config", "config.toml", "-c", "subnews"])  # alias spec resolves
    assert rc == 0 and "already subscribed as subnews" in out_r1.getvalue(), (rc, out_r1.getvalue())
    out_r2 = io.StringIO()
    with contextlib.redirect_stdout(out_r2):
        rc = cli_mod.main(["telegram", "subscribe", "--config", "config.toml", "-c", str(TG_SUB)])  # numeric id too
    assert rc == 0 and "already subscribed as subnews" in out_r2.getvalue(), (rc, out_r2.getvalue())

    # -- an unresolvable handle never silently mutates a stored channel: the token decision is now ----
    # deferred to post-resolution, so with no stdin answer EOF degrades to rc-2 and the row stays exactly
    # as it was (resolution legitimately needs the client here — boom disarmed just for this pin)
    fmod.start_client = fake_start_fc
    _stdin_responses[:] = []
    err_orph = io.StringIO()
    with contextlib.redirect_stderr(err_orph):
        rc = cli_mod.main(["telegram", "subscribe", "--config", "config.toml", "-c", "@subtestnew"])
    assert rc == 2 and "no alias entered" in err_orph.getvalue(), (rc, err_orph.getvalue())
    assert store.channel_alias(TG_SUB) == "subnews" and store.channel_whole(TG_SUB) == 1
    fmod.start_client = boom_start   # re-arm: the mismatch pin below is a stored-row check — zero network

    # -- stored entity + different -a -> clean rc-2 naming the stored token ------------------
    err_mis = io.StringIO()
    with contextlib.redirect_stderr(err_mis):
        rc = cli_mod.main(["telegram", "subscribe", "--config", "config.toml", "-c", "subnews", "-a", "othertok"])
    assert rc == 2 and "already subscribed as 'subnews'" in err_mis.getvalue(), (rc, err_mis.getvalue())

    # -- username'd add with an explicit -a DIFFERING from its @username: accepted — user-chosen tokens, ----
    # nothing derived anywhere; an own-@username token is equally legal since v0.41 (pinned below) ---
    TG_SUBU = 6102
    fake_resolve_u = make_fake_resolve(TG_SUBU, username="LiveUser", title=None)
    fmod.resolve_channel = fake_resolve_u
    fc_live = FakeClient([FakeMsg(31)])

    async def fake_start_live(*a, **kw):
        return fc_live

    fmod.start_client = fake_start_live  # disarm boom: resolution legitimately needs a client here

    out_l = io.StringIO()
    with contextlib.redirect_stdout(out_l):
        rc = cli_mod.main(["telegram", "subscribe", "--config", "config.toml", "-c", "@liveuserish", "-a", "livefan"])
    assert rc == 0 and store.channel_alias(TG_SUBU) == "livefan" and store.channel_whole(TG_SUBU) == 1, \
        (rc, out_l.getvalue(), store.channel_alias(TG_SUBU))
    assert "alias livefan" in out_l.getvalue(), out_l.getvalue()

    # -- the stored token IS the view handle now: a row carrying BOTH username and alias leads with it ----
    out_lv = io.StringIO()
    with contextlib.redirect_stdout(out_lv):
        rc_lv = cli_mod.main(["telegram", "view", "--config", "config.toml", "-c", "livefan"])
    assert rc_lv == 0 and out_lv.getvalue().startswith("livefan"), out_lv.getvalue()
    assert "@LiveUser" not in out_lv.getvalue(), "the user-chosen token leads; @username is only a fallback label"

    # -- v0.41: an explicit -a equal to the channel's OWN @username on a brand-new row is ACCEPTED ----
    # (the clash rule died with v0.41 — pool checks never reserved against the adopting entity itself) ---
    TG_SUBE = 6109
    fmod.resolve_channel = make_fake_resolve(TG_SUBE, username="ClashUser", title=None)
    fc_e = FakeClient([FakeMsg(71)])

    async def fake_start_e(*a, **kw):
        return fc_e

    fmod.start_client = fake_start_e
    out_cl = io.StringIO()
    with contextlib.redirect_stdout(out_cl):
        rc = cli_mod.main(["telegram", "sub", "--config", "config.toml", "-c", "@clashuserish", "-a", "clashuser"])
    assert rc == 0 and store.channel_alias(TG_SUBE) == "clashuser" and store.channel_whole(TG_SUBE) == 1, \
        (rc, out_cl.getvalue(), store.channel_alias(TG_SUBE))
    assert "alias clashuser" in out_cl.getvalue(), out_cl.getvalue()

    # -- the same equality on a row that ALREADY carries a different token: no rename surface — clean ----
    # rc-2 naming the stored token (the old dedicated clash error is gone; this is plain mismatch behavior) --
    fmod.start_client = boom_start   # stored-row check — zero network, boom stays armed
    err_clash2 = io.StringIO()
    with contextlib.redirect_stderr(err_clash2):
        rc = cli_mod.main(["telegram", "sub", "--config", "config.toml", "-c", "livefan", "-a", "liveuser"])
    assert rc == 2 and "already subscribed as 'livefan'" in err_clash2.getvalue(), (rc, err_clash2.getvalue())
    assert store.channel_alias(TG_SUBU) == "livefan", "the refused assignment must not touch the row"

    # -- v0.41: omitted -a on a brand-new username'd channel: EMPTY stdin input adopts its own @username ----
    TG_SUBN = 6107
    fmod.resolve_channel = make_fake_resolve(TG_SUBN, username="AdoptedUser", title=None)
    fc_ad = FakeClient([FakeMsg(51)])

    async def fake_start_adopt(*a, **kw):
        return fc_ad

    fmod.start_client = fake_start_adopt
    _stdin_responses[:] = [""]   # blank input adopts the resolved @username (lowercased to fit the shape)
    err_ad = io.StringIO()
    out_ad = io.StringIO()
    with contextlib.redirect_stdout(out_ad), contextlib.redirect_stderr(err_ad):
        rc = cli_mod.main(["telegram", "sub", "--config", "config.toml", "-c", "@adoptish"])
    assert rc == 0, (rc, out_ad.getvalue(), err_ad.getvalue())
    assert store.channel_alias(TG_SUBN) == "adopteduser" and store.channel_whole(TG_SUBN) == 1
    assert "alias adopteduser" in out_ad.getvalue(), out_ad.getvalue()
    assert err_ad.getvalue() == "", f"adoption is silent — no re-ask narration: {err_ad.getvalue()!r}"

    # -- _prompt_alias adoption semantics pinned directly (pure stdin, zero DB): blank adopts lowercased ----
    # @username; a too-short username fails the shape check INSIDE the loop and re-asks; EOF stays rc-2. ---
    _stdin_responses[:] = [""]
    assert cli_mod._prompt_alias("unit", lambda a: None, adopt_username="FooBar") == "foobar"
    err_pa = io.StringIO()
    _stdin_responses[:] = ["", "goodtok"]   # adopting "x" is shape-garbage -> re-ask narrated -> accepted
    with contextlib.redirect_stderr(err_pa):
        got_pa = cli_mod._prompt_alias("unit", lambda a: cli_mod._check_alias_token(a, {}, "unit"),
                                       adopt_username="X")
    assert got_pa == "goodtok" and err_pa.getvalue().count("try again") == 1, (got_pa, err_pa.getvalue())
    _stdin_responses[:] = []   # EOF: still a clean ConfigError naming `-a`, never a hang or an adoption guess
    try:
        cli_mod._prompt_alias("unit", lambda a: None, adopt_username="FooBar")
        raise AssertionError("EOF must degrade to ConfigError")
    except ConfigError as exc:
        assert "no alias entered" in str(exc) and "`-a <alias>`" in str(exc), str(exc)

    # -- stored row WITHOUT a token but WITH an @username: the prompt adopts it too — and its own username ----
    # reservation must NOT read as a pool collision (the except_tg_id exemption at work). -------------------
    TG_SUBA = 6114
    store.add_channel(TG_SUBA, "AdoptStored", None)
    fmod.resolve_channel = make_fake_resolve(TG_SUBA, username="AdoptStored", title=None)
    fc_sa = FakeClient([])

    async def fake_start_sa(*a, **kw):
        return fc_sa

    fmod.start_client = fake_start_sa
    _stdin_responses[:] = [""]
    out_sa = io.StringIO()
    with contextlib.redirect_stdout(out_sa), contextlib.redirect_stderr(io.StringIO()):
        rc = cli_mod.main(["telegram", "sub", "--config", "config.toml", "-c", str(TG_SUBA)])
    assert rc == 0 and store.channel_alias(TG_SUBA) == "adoptstored" and store.channel_whole(TG_SUBA) == 1, \
        (rc, out_sa.getvalue(), store.channel_alias(TG_SUBA))
    # whole-scope row without a stored token: subscribe assigns one (legacy rows can look like this)
    store.add_channel(6103, None, "Repair Me")
    fmod.resolve_channel = make_fake_resolve(6103, username=None, title="Repair Me")
    fc_rep = FakeClient([])

    async def fake_start_rep(*a, **kw):
        return fc_rep

    fmod.start_client = fake_start_rep
    out_rp = io.StringIO()
    with contextlib.redirect_stdout(out_rp):
        rc = cli_mod.main(["telegram", "subscribe", "--config", "config.toml", "-c", str(6103), "-a", "repairme"])
    assert rc == 0 and store.channel_alias(6103) == "repairme" and store.channel_whole(6103) == 1

    # -- prompted token for a username-less fresh channel: shape garbage -> taken token (holder ----
    # named on stderr) -> accepted; the loop re-asks until stdin yields a valid unique token ----------
    TG_SUBP = 6108
    fmod.resolve_channel = make_fake_resolve(TG_SUBP, username=None, title="Prompted Sub")
    fc_pr = FakeClient([FakeMsg(61)])

    async def fake_start_prompt(*a, **kw):
        return fc_pr

    fmod.start_client = fake_start_prompt
    _stdin_responses[:] = ["Bad!", "subtaken", "looped_tok"]   # shape -> pool collision (held by 6190) -> accepted
    err_lp = io.StringIO()
    out_lp = io.StringIO()
    with contextlib.redirect_stdout(out_lp), contextlib.redirect_stderr(err_lp):
        rc = cli_mod.main(["telegram", "subscribe", "--config", "config.toml", "-c", str(TG_SUBP)])
    assert rc == 0, (rc, out_lp.getvalue(), err_lp.getvalue())
    assert store.channel_alias(TG_SUBP) == "looped_tok" and store.channel_whole(TG_SUBP) == 1
    assert err_lp.getvalue().count("try again") == 2, err_lp.getvalue()          # both rejections narrated
    assert "invalid alias" in err_lp.getvalue() and "already taken in the telegram namespace" in err_lp.getvalue()
    assert "alias looped_tok" in out_lp.getvalue(), out_lp.getvalue()

    # -- forum enrollment end-to-end (v0.52): NO topic interaction anymore — every topic starts ----
    # enabled, both posts import + stamp through the normal first-window enumeration, and the receipt
    # narrates forum stats only; a stray stdin read would hit the exhausted fake's EOFError and fail. --
    TG_SUBF = 6110
    fmod.resolve_channel = make_fake_entity(TG_SUBF, username=None, title="Sub Forum")
    sub_topics = [SimpleNamespace(id=91, title="First topic", top_message=1, closed=False),
                  SimpleNamespace(id=92, title="Second topic", top_message=20, closed=True)]

    class SubForumClient(ForumClient):
        """Forum enumeration + one window of posts whose replies chain into the two topics."""

        def __init__(self):
            super().__init__([ForumMsg(41, "keep post", rep=91), ForumMsg(42, "drop post", rep=92)],
                             topics=sub_topics)

    fc_subf = SubForumClient()

    async def fake_start_subf(*a, **kw):
        return fc_subf

    fmod.start_client = fake_start_subf
    _stdin_responses[:] = []   # -a is explicit AND v0.52's sub asks NOTHING else on stdin anymore
    out_sf = io.StringIO()
    with contextlib.redirect_stdout(out_sf):
        rc = cli_mod.main(["telegram", "subscribe", "--config", "config.toml", "-c", str(TG_SUBF), "-a", "subfan"])
    assert rc == 0, (rc, out_sf.getvalue())
    assert store.channel_alias(TG_SUBF) == "subfan" and store.disabled_topic_ids(TG_SUBF) == set(), \
        "v0.52: forum enrollment touches NO topic state — every topic starts enabled"
    sf_rows = {int(r["message_id"]): r for r in store.channel_posts(TG_SUBF)}
    assert set(sf_rows) == {41, 42}, f"the whole window imports regardless of topics: {sf_rows.keys()}"
    assert sf_rows[42]["thread_id"] == 92, "topics stamp like any other during the first import"
    txt_sf = out_sf.getvalue()
    assert "forum: 2 topic(s)" in txt_sf and "topic(s) disabled" not in txt_sf, txt_sf

    # -- rollback: failed whole-channel import leaves no row ---------------------------------
    TG_ROLL = 6105

    async def fake_start_roll(*a, **kw):
        return FailClient([])

    fmod.resolve_channel = make_fake_resolve(TG_ROLL, username=None, title="Rollback Test")
    fmod.start_client = fake_start_roll
    err_rb = io.StringIO()
    with contextlib.redirect_stderr(err_rb):
        rc = cli_mod.main(["telegram", "subscribe", "--config", "config.toml", "-c", str(TG_ROLL), "-a", "rollchan"])
    assert rc == 1 and "nothing was stored" in err_rb.getvalue(), (rc, err_rb.getvalue())
    assert not any(r["tg_id"] == TG_ROLL for r in store.list_channels()), "failed import must roll the row back"

    # -- rollback on a FRESH forum row: the created channel cascades everything away -------------
    TG_ROLF = 6112

    class RollForumClient(ForumClient):
        """Enumerates fine, then dies mid-import — exercises the pre-write state's rollback."""

        def iter_messages(self, entity, min_id=None, limit=None, **extra):
            self.calls.append({"min_id": min_id, "limit": limit} | extra)

            async def gen():
                yield ForumMsg(60, "half imported", rep=91)
                raise RuntimeError("network died mid-import")

            return gen()

    fmod.resolve_channel = make_fake_entity(TG_ROLF, username=None, title="Rollback Forum")
    fc_rolf = RollForumClient(topics=sub_topics)

    async def fake_start_rolf(*a, **kw):
        return fc_rolf

    fmod.start_client = fake_start_rolf
    err_rf = io.StringIO()
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err_rf):
        rc = cli_mod.main(["telegram", "subscribe", "--config", "config.toml", "-c", str(TG_ROLF), "-a", "rollfan"])
    assert rc == 1 and "nothing was stored" in err_rf.getvalue(), (rc, err_rf.getvalue())
    assert not any(r["tg_id"] == TG_ROLF for r in store.list_channels()), \
        "a failed forum enrollment must roll the row back entirely"

    # -- engine-level rollback on an EXISTING row: whole/alias restored exactly; topic state is -------
    # untouched BY CONSTRUCTION since v0.52 — sub never writes disabled_topics at all anymore --------
    TG_ROLE = 6113
    store.add_channel(TG_ROLE, None, "Roll Existing")
    store.set_disabled_topics(TG_ROLE, [91])   # must survive a failed re-enroll untouched (it simply isn't read/written)
    fmod.resolve_channel = make_fake_entity(TG_ROLE, username=None, title="Roll Existing")

    try:
        asyncio.run(fmod.subscribe_channel(RollForumClient(topics=sub_topics), store, settings, TG_ROLE,
                                           alias="rollok"))
        raise AssertionError("import failure must propagate out of subscribe_channel")
    except RuntimeError:
        pass
    assert store.channel_whole(TG_ROLE) == 1 and store.channel_alias(TG_ROLE) is None, \
        f"prior enrollment/alias restored: whole={store.channel_whole(TG_ROLE)} alias={store.channel_alias(TG_ROLE)}"
    assert store.disabled_topic_ids(TG_ROLE) == {91}, "sub leaves topic state alone — the prior list survives as-is"

finally:
    builtins.input = _real_input
    fmod.resolve_channel = real_sub_resolve
    if real_sub_start is not None:
        fmod.start_client = real_sub_start

# -- v0.41: a token equal to its own @username is reachable through BOTH spec forms -----------------------
TG_CHE = 6195
store.add_channel(TG_CHE, "CheBru", "Che Bru Channel")
store.set_channel_alias(TG_CHE, "chebru")   # adoption-style row: the token IS the lowercased @username
store.insert_posts(TG_CHE, [(1, "2026-12-15T14:00:00+00:00", "dual-form post")])
for spec_d in ("chebru", "@CheBru", "@CHEBRU"):   # bare token (alias map) and @username forms land on the SAME row
    out_d = io.StringIO()
    with contextlib.redirect_stdout(out_d):
        rc_d = cli_mod.main(["telegram", "view", "--config", "config.toml", "-c", spec_d])
    assert rc_d == 0 and out_d.getvalue().startswith("chebru") and "dual-form post" in out_d.getvalue(), \
        (spec_d, rc_d, out_d.getvalue()[:200])

# -- subscriptions listing shows the new channels + nested [x]/[ ] forum-topic state --------------
out_al = io.StringIO()
with contextlib.redirect_stdout(out_al):
    rc = cli_mod.main(["telegram", "subscriptions", "--config", "config.toml"])
al_txt = out_al.getvalue()
assert rc == 0 and "subnews" in al_txt, (rc, al_txt[:300])
# subfan's enumeration cached both topics during its first import — and since v0.52 enrollment touches
# NO topic state, BOTH nest as enabled state lines (closed markers and stored counts still render)
assert "[x] #91 · First topic · 1 post(s)" in al_txt, f"enabled topic nests under its channel: {al_txt}"
assert "[x] #92 · Second topic · [closed] · 1 post(s)" in al_txt, \
    f"freshly enrolled forum has every topic enabled — closed flag still shows: {al_txt}"

print("PASS telegram sub: -c argparse-required (no -t anymore), pool/shape validation before any network,"
      " v0.41 own-username adoption (explicit -a equal to the channel's @username ACCEPTED; blank prompt input"
      " adopts it lowercased — including stored tokenless rows whose own username reservation never reads as a"
      " collision), optional -a (stdin prompt loops that re-ask on shape/collision problems naming the holder;"
      " EOF degrades to rc-2 with zero writes), v0.52 enrollment asks NOTHING about topics (every forum topic"
      " starts enabled; toggling lives in `telegram subs -e` alone), first-window import kwargs,"
      " exact rollback on failure (fresh rows cascade away entirely; existing rows restore whole/alias while"
      " topic state stays untouched by construction), zero-network pure-report re-registration, and an adopted"
      " token reachable through BOTH spec forms (bare alias and @username)")

# ------------------------------- telegram subs edit mode (v0.54, was filters v0.52) ----
# `telegram subs -e -c SPEC`: interactive visibility-filter management on ONE stored channel (v0.52's
# filters leaf folded into subs in v0.54): the [@] entity row leads (state + total posts), forum topics
# follow with [x]/[ ] state + post-count, positions/ranges/`@` toggles flip instantly and atomically,
# garbage answers rc-2 BEFORE any write — plain channels manage entity-only since v0.52.
TG_TM = 6130
TM_1, TM_2, TM_STRAY = 901, 902, 903     # TM_STRAY is stamp-only: stored posts know it, enumeration does not
store.add_channel(TG_TM, "topman", "Topic Mgmt")
store.set_channel_alias(TG_TM, "topman")
store.insert_posts(TG_TM, [(1, "2026-12-15T09:00:00+00:00", "general one"),
                           (2, "2026-12-15T09:30:00+00:00", "beta one"),
                           (3, "2026-12-15T10:00:00+00:00", "stray one")])
store.conn.execute("UPDATE posts SET thread_id=? WHERE channel_tg_id=? AND message_id IN (1)", (TM_1, TG_TM))
store.conn.execute("UPDATE posts SET thread_id=? WHERE channel_tg_id=? AND message_id IN (2)", (TM_2, TG_TM))
store.conn.execute("UPDATE posts SET thread_id=? WHERE channel_tg_id=? AND message_id IN (3)", (TM_STRAY, TG_TM))
store.conn.commit()
store.set_disabled_topics(TG_TM, [TM_2])   # Beta starts disabled; General and the stray stay enabled

tm_topics = [SimpleNamespace(id=TM_1, title="General", top_message=None, closed=False),
             SimpleNamespace(id=TM_2, title="Beta Chat", top_message=None, closed=True)]

# v0.52 fixtures: a PLAIN channel (enumeration answers RPCError ⇒ not a forum — entity-only management)
# and an EMPTY FORUM group (enumeration succeeds with zero topics — honest note + toggleable [@] row).
TG_PLAIN, TG_EMPTY = 6140, 6141
store.add_channel(TG_PLAIN, None, "Plain Chan")
store.set_channel_alias(TG_PLAIN, "plainy")
store.insert_posts(TG_PLAIN, [(1, "2026-12-15T11:00:00+00:00", "plain post one")])
store.add_channel(TG_EMPTY, None, "Empty Forum")
store.set_channel_alias(TG_EMPTY, "emptyfan")

real_tm_resolve = fmod.resolve_channel
real_tm_start = getattr(fmod, "start_client", None)
builtins.input = _fake_input


def run_filters(answer: str | None, client, tg: int = TG_TM, spec: str = "topman"):
    """Run `telegram subs -e -c <spec>` with one canned stdin answer (None ⇒ EOF); returns (rc, out, err).
    The prompt text itself lands in `_stdin_prompts` (CPython writes input() prompts at the C level, so
    redirect_stdout never sees them) — callers pin wording from there."""
    fmod.resolve_channel = make_fake_entity(tg)

    async def tm_start(*a, **kw):
        return client

    fmod.start_client = tm_start
    _stdin_responses[:] = [] if answer is None else [answer]
    _stdin_prompts.clear()
    out_t, err_t = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out_t), contextlib.redirect_stderr(err_t):
        rc = cli_mod.main(["telegram", "subs", "--config", "config.toml", "-e", "-c", spec])
    return rc, out_t.getvalue(), err_t.getvalue()


try:
    # grammar units first (v0.52: the parser is the filters command's PRIVATE grammar now — sub-time
    # disabling died): positions map to ids in list order, inclusive ranges expand, separators mix freely,
    # `@` flips the entity, and every garbage shape raises before any write could happen
    pos_map = {1: 31, 2: 32, 3: 33}
    assert cli_mod._parse_filter_selection("1", pos_map, 3) == ({31}, False)
    assert cli_mod._parse_filter_selection("2..3", pos_map, 3) == ({32, 33}, False)
    assert cli_mod._parse_filter_selection("1 3", pos_map, 3) == ({31, 33}, False)
    assert cli_mod._parse_filter_selection("1, 3", pos_map, 3) == ({31, 33}, False)
    assert cli_mod._parse_filter_selection("@", pos_map, 3) == (set(), True)
    assert cli_mod._parse_filter_selection("", pos_map, 3) == (set(), False)
    for bad in ("x", "9", "0", "2..1", "@@", "@ x"):   # unknown token / out of range / reversed range / doubled @
        try:
            cli_mod._parse_filter_selection(bad, pos_map, 3)
            raise AssertionError(f"filters grammar must reject {bad!r}")
        except ConfigError as exc:
            assert str(exc), exc

    # whole-channel specs only — a /TOPIC_ID composite is refused rc-2 before ANY client creation
    tm_boom = []

    async def tm_boom_start(*a, **kw):
        tm_boom.append(a)
        raise AssertionError("validation must not create a client")

    fmod.start_client = tm_boom_start
    err_tc = io.StringIO()
    with contextlib.redirect_stderr(err_tc):
        rc_tc = cli_mod.main(["telegram", "subs", "--config", "config.toml", "-e", "-c", f"topman/{TM_1}"])
    assert rc_tc == 2 and "whole channels only" in err_tc.getvalue() and "subs -e" in err_tc.getvalue() \
        and not tm_boom, (rc_tc, err_tc.getvalue())

    # unknown channel → rc-2 naming subscribe + the edit-mode hint, still zero network
    err_tu = io.StringIO()
    with contextlib.redirect_stderr(err_tu):
        rc_tu = cli_mod.main(["telegram", "subs", "--config", "config.toml", "-e", "-c", "nosuchtopman"])
    assert rc_tu == 2 and "not in the database" in err_tu.getvalue() and "tgdigest telegram sub" in err_tu.getvalue() \
        and "subs -e manages stored channels only" in err_tu.getvalue() and not tm_boom, (rc_tu, err_tu.getvalue())

    # PLAIN channel (enumeration answers RPCError ⇒ not a forum): entity-only management since v0.52 —
    # header + [@] row + @-only prompt, no more clean refusal; '@' flips channels.disabled end-to-end
    rc_nf, out_nf, _ = run_filters("", ForumClient([], topics=[], rpc_error=True), tg=TG_PLAIN, spec="plainy")
    assert rc_nf == 0 and "not a forum group" in out_nf \
        and "[@] · [x] · whole channel · 1 post(s)" in out_nf, out_nf
    assert "@ flips this channel's filter; Enter changes nothing:" in _stdin_prompts[-1], _stdin_prompts

    rc_np2, out_np2, _ = run_filters("@", ForumClient([], topics=[], rpc_error=True), tg=TG_PLAIN, spec="plainy")
    assert rc_np2 == 0 and "whole channel — filtered" in out_np2 \
        and "default-all summarize skips their digests" in out_np2, out_np2
    assert store.conn.execute("SELECT disabled FROM channels WHERE tg_id=?", (TG_PLAIN,)).fetchone()[0] == 1

    rc_np3, out_np3, _ = run_filters("@", ForumClient([], topics=[], rpc_error=True), tg=TG_PLAIN, spec="plainy")
    assert "whole channel — visible" in out_np3 and store.conn.execute(
        "SELECT disabled FROM channels WHERE tg_id=?", (TG_PLAIN,)).fetchone()[0] == 0

    # digits in plain mode are honest garbage: out-of-range with the "no topics" bound, rc-2 zero writes
    rc_np4, _, err_np4 = run_filters("1", ForumClient([], topics=[], rpc_error=True), tg=TG_PLAIN, spec="plainy")
    assert rc_np4 == 2 and "no topics to toggle" in err_np4 \
        and store.conn.execute("SELECT disabled FROM channels WHERE tg_id=?", (TG_PLAIN,)).fetchone()[0] == 0, \
        (rc_np4, err_np4)

    # happy path: listing pins ([@] entity row leads; [x]/[ ] markers, closed flag, post counts incl. the
    # stamp-only topic), then position 1 toggles General OFF — report lines + XOR state, posts untouched
    rc_t1, out_t1, _ = run_filters("1", ForumClient([], topics=tm_topics))
    assert rc_t1 == 0, out_t1
    assert "Topic Mgmt" in out_t1 and "3 topic(s):" in out_t1, out_t1
    assert "[@] · [x] · whole channel · 3 post(s)" in out_t1, f"entity row leads with state + total posts: {out_t1}"
    assert "Positions (1,3), ranges (2..4) or @ = whole channel; Enter changes nothing:" \
        in _stdin_prompts[-1], _stdin_prompts   # the agreed one-line forum prompt, pinned verbatim
    assert "[1] · [x] · #901 · General · 1 post(s)" in out_t1, out_t1
    assert "[2] · [ ] · #902 · Beta Chat · [closed] · 1 post(s)" in out_t1, out_t1
    assert "[3] · [x] · #903 · 1 post(s)" in out_t1, f"stamp-only topic stays toggleable: {out_t1}"
    assert "#901 «General» — disabled" in out_t1 and "Toggled 1 topic(s)" in out_t1, out_t1
    assert store.disabled_topic_ids(TG_TM) == {TM_2, TM_1}, store.disabled_topic_ids(TG_TM)

    # toggling is instantly reversible: the SAME position flips it back, state returns exactly
    rc_t2, out_t2, _ = run_filters("1", ForumClient([], topics=tm_topics))
    assert rc_t2 == 0 and "#901 «General» — enabled" in out_t2, out_t2
    assert store.disabled_topic_ids(TG_TM) == {TM_2}, "flip back must restore the exact prior state"

    # inclusive ranges flip multiple positions at once: "2..3" toggles Beta BACK ON and the stray OFF
    rc_t3, out_t3, _ = run_filters("2..3", ForumClient([], topics=tm_topics))
    assert rc_t3 == 0 and store.disabled_topic_ids(TG_TM) == {TM_STRAY}, store.disabled_topic_ids(TG_TM)
    assert "#902 «Beta Chat» — enabled" in out_t3 and "#903 — disabled" in out_t3 and "Toggled 2 topic(s)" in out_t3, \
        out_t3

    # '@' flips the ENTITY filter on a forum group too: reported from the PRE-flip state with the rule-16
    # narration; topics are untouched by an @-only answer; the header narrates it on the next listing
    rc_e1, out_e1, _ = run_filters("@", ForumClient([], topics=tm_topics))
    assert rc_e1 == 0 and "whole channel — filtered" in out_e1 \
        and "default-all summarize skips their digests" in out_e1, out_e1
    assert store.conn.execute("SELECT disabled FROM channels WHERE tg_id=?", (TG_TM,)).fetchone()[0] == 1
    assert store.disabled_topic_ids(TG_TM) == {TM_STRAY}, "an @-only answer must not touch topics"

    rc_e2, out_e2, _ = run_filters("", ForumClient([], topics=tm_topics))
    assert "[@] · [ ] · whole channel · 3 post(s)" in out_e2 and ", channel FILTERED:" in out_e2, out_e2

    # mixed grammar toggles topics AND entity in ONE validated pass — reports in list order (entity first)
    rc_m1, out_m1, _ = run_filters("1,@", ForumClient([], topics=tm_topics))
    assert rc_m1 == 0 and store.disabled_topic_ids(TG_TM) == {TM_STRAY, TM_1} \
        and store.conn.execute("SELECT disabled FROM channels WHERE tg_id=?", (TG_TM,)).fetchone()[0] == 0, \
        (store.disabled_topic_ids(TG_TM), out_m1)
    assert "#901 «General» — disabled" in out_m1 and "whole channel — visible" in out_m1 \
        and "Toggled 1 topic(s) + the channel filter." in out_m1, out_m1

    # flip General back on: baseline restored for every pin below ({TM_STRAY}, entity visible)
    rc_r1, _, _ = run_filters("1", ForumClient([], topics=tm_topics))
    assert rc_r1 == 0 and store.disabled_topic_ids(TG_TM) == {TM_STRAY}

    # EMPTY forum group (enumeration succeeds with zero topics): honest note + [@] row, still toggleable —
    # the old early-return "nothing to toggle" is gone since v0.52
    rc_ef, out_ef, _ = run_filters("", ForumClient([], topics=[]), tg=TG_EMPTY, spec="emptyfan")
    assert rc_ef == 0 and "no forum topics" in out_ef \
        and "[@] · [x] · whole channel · 0 post(s)" in out_ef, out_ef
    assert "@ flips this channel's filter; Enter changes nothing:" in _stdin_prompts[-1], _stdin_prompts

    # empty input and EOF are listing-only: rc 0, honest no-change note, ZERO state movement
    rc_te, out_te, _ = run_filters("", ForumClient([], topics=tm_topics))
    assert rc_te == 0 and "No change" in out_te and store.disabled_topic_ids(TG_TM) == {TM_STRAY}, \
        (rc_te, out_te)
    rc_tf, out_tf, _ = run_filters(None, ForumClient([], topics=tm_topics))   # exhausted stdin ⇒ EOFError
    assert rc_tf == 0 and "No change" in out_tf and store.disabled_topic_ids(TG_TM) == {TM_STRAY}, \
        (rc_tf, out_tf)

    # garbage answers are a clean ConfigError BEFORE any write — topic AND entity state stay exactly as they were
    for bad in ("x", "0", "4", "@@"):
        rc_bg, _, err_bg = run_filters(bad, ForumClient([], topics=tm_topics))
        assert rc_bg == 2 and store.disabled_topic_ids(TG_TM) == {TM_STRAY} \
            and store.conn.execute("SELECT disabled FROM channels WHERE tg_id=?", (TG_TM,)).fetchone()[0] == 0, \
            (bad, rc_bg, err_bg.getvalue())

    # the read-time consequence: whole-channel view hides ONLY the now-disabled stray topic — General
    # and Beta are both enabled again after the flips, and their posts were never lost at any point
    # (store-all: every toggle above moved visibility only, storage stayed intact throughout)
    out_tv = io.StringIO()
    with contextlib.redirect_stdout(out_tv):
        rc_tv = cli_mod.main(["telegram", "view", "--config", "config.toml", "-c", "topman"])
    tv_txt = out_tv.getvalue()
    assert rc_tv == 0 and "general one" in tv_txt and "beta one" in tv_txt, tv_txt
    assert "stray one" not in tv_txt and "hidden in disabled topic" in tv_txt, tv_txt

finally:
    builtins.input = _real_input
    fmod.resolve_channel = real_tm_resolve
    if real_tm_start is not None:
        fmod.start_client = real_tm_start

print("PASS telegram subs -e edit mode (v0.54, was `filters` v0.52): both retired names die in argparse "
      "(pinned in the removed-commands section); grammar units incl. the '@' entity token and every garbage shape; whole-channel-only"
      " rc-2 before any client + unknown-spec/sub hint naming subs -e; [@] entity row leads with state +"
      " total posts on both surface kinds; PLAIN channels manage entity-only now (no refusal — @ flips"
      " channels.disabled end-to-end with rule-16 narration, digits honest garbage); empty forum groups keep an"
      " honest note + toggleable entity row; [x]/[ ] topic listing incl. stamp-only topics, instant reversible"
      " position/range toggles and mixed '1,@' atomicity (reports worded from the PRE-flip set, header narrates"
      " ', channel FILTERED'); empty/EOF listing-only rc 0, garbage rc-2 zero-write for topics AND entity;"
      " read-time hiding confirmed on a freshly toggled row")

# --------------------------- telegram subs -e bare mode (v0.54, was filters-bare v0.53) ----
# Bare `telegram subs -e` (NO -c): the all-channels top-level toggle — pure DB listing token-sorted like
# subs ([pos] · [x]/[ ] · token «title» · N post(s)), positions/ranges flip channels.disabled atomically,
# `@` is rejected pointing at -c, garbage rc-2 zero-write. Own scratch config + store throughout so every
# listing position is deterministic; bare mode never creates a client (no network by construction).
fb_p = Path("filters_cli.db")
Path("filtcfg.toml").write_text("""\
[paths]
db = "filters_cli.db"
session = "filters_cli.session"
out_dir = "filters_out"
credentials = "filters_creds.toml"    # absent — never touched; bare filters is pure DB anyway
""")

fb_store = Store(fb_p)
# token-sorted listing order: alpha(1) / mid(2, pre-filtered) / zed(3); titles exercise the ellipsis cell
fb_store.add_channel(9001, None, "Alpha Channel")
fb_store.set_channel_alias(9001, "alpha")
fb_store.insert_posts(9001, [(1, "2026-12-15T10:00:00+00:00", "one"), (2, "2026-12-15T11:00:00+00:00", "two")])
fb_store.add_channel(9002, None, "Mid Channel")
fb_store.set_channel_alias(9002, "mid")
fb_store.insert_posts(9002, [(3, "2026-12-15T12:00:00+00:00", "three")])
fb_store.set_channel_disabled(9002, True)      # one pre-filtered row to prove [ ] markers + header count
fb_store.add_channel(9003, None, "")           # titleless row — the «…» cell must simply not appear
fb_store.set_channel_alias(9003, "zed")

def run_fb_filters(answer: str | None):
    """Run bare `telegram subs -e` (no -c) against the scratch store; returns (rc, out, err)."""
    _stdin_responses[:] = [] if answer is None else [answer]
    _stdin_prompts.clear()
    builtins.input = _fake_input          # the v0.52 section's finally restored the real input — reinstall here
    out_f, err_f = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out_f), contextlib.redirect_stderr(err_f):
        rc = cli_mod.main(["telegram", "subs", "-e", "--config", "filtcfg.toml"])
    builtins.input = _real_input
    return rc, out_f.getvalue(), err_f.getvalue()

# listing pins: token order regardless of tg_id insertion, [x]/[ ] markers, post counts, titleless row,
# header narrates the filtered count; prompts recorded (input() writes at C level, never stdout)
rc_fl, out_fl, _ = run_fb_filters("")
assert rc_fl == 0 and "3 total, 1 FILTERED" in out_fl, out_fl
assert "[1] · [x] · alpha · «Alpha Channel» · 2 post(s)" in out_fl, out_fl
assert "[2] · [ ] · mid · «Mid Channel» · 1 post(s)" in out_fl, out_fl
assert "[3] · [x] · zed · 0 post(s)" in out_fl and "«" not in out_fl.split("zed")[1].split("\n")[0], \
    f"titleless row gets no «…» cell: {out_fl}"
assert "Positions (1,3) or ranges (2..4) toggle channel filters; Enter changes nothing:" \
    in _stdin_prompts[-1], _stdin_prompts

def fb_flag(tg):
    return fb_store.conn.execute("SELECT disabled FROM channels WHERE tg_id=?", (tg,)).fetchone()[0]

# position toggle flips ONE entity and is instantly reversible — report line worded from the PRE-flip state
rc_f1, out_f1, _ = run_fb_filters("3")
assert rc_f1 == 0 and "zed — filtered" in out_f1 and "Toggled 1 channel(s)" in out_f1 \
    and "default-all summarize skips their digests" in out_f1, out_f1
assert fb_flag(9003) == 1
rc_f2, out_f2, _ = run_fb_filters("3")
assert rc_f2 == 0 and "zed — visible" in out_f2 and fb_flag(9003) == 0, (out_f2, fb_flag(9003))

# range toggle flips several at once; the PRE-filtered row comes back enabled in the same pass
rc_f3, out_f3, _ = run_fb_filters("1..2")
assert rc_f3 == 0 and "alpha «Alpha Channel» — filtered" in out_f3 \
    and "mid «Mid Channel» — visible" in out_f3 \
    and "Toggled 2 channel(s)" in out_f3, out_f3
assert fb_flag(9001) == 1 and fb_flag(9002) == 0

# `@` is rejected here pointing at -c — rc-2 BEFORE any write, every flag exactly as it was
rc_fa, _, err_fa = run_fb_filters("@")
assert rc_fa == 2 and "-c" in err_fa and fb_flag(9001) == 1 and fb_flag(9003) == 0, (rc_fa, err_fa.getvalue())

# garbage answers are clean rc-2 with ZERO residue — positions AND the existing flags untouched
for bad in ("x", "4", "0", "2..1"):
    rc_fg, _, err_fg = run_fb_filters(bad)
    assert rc_fg == 2 and fb_flag(9001) == 1 and fb_flag(9002) == 0 and fb_flag(9003) == 0, \
        (bad, rc_fg, err_fg.getvalue())

# empty input and EOF are listing-only: rc 0, honest no-change note, zero state movement
rc_fe, out_fe, _ = run_fb_filters("")
assert rc_fe == 0 and "No change" in out_fe and fb_flag(9001) == 1, (rc_fe, out_fe)
rc_ff, out_ff, _ = run_fb_filters(None)   # exhausted stdin ⇒ EOFError
assert rc_ff == 0 and "No change" in out_ff and fb_flag(9001) == 1, (rc_ff, out_ff)

# state after every pin above: alpha FILTERED (from 1..2), mid and zed visible — subs must reflect the same flags
assert fb_flag(9001) == 1 and fb_flag(9002) == 0 and fb_flag(9003) == 0
out_fs = io.StringIO()
with contextlib.redirect_stdout(out_fs):
    rc_fs = cli_mod.main(["telegram", "subs", "--config", "filtcfg.toml"])
assert rc_fs == 0 and "[ ] alpha" in out_fs.getvalue() \
    and "[x] mid" in out_fs.getvalue() and "[x] zed" in out_fs.getvalue(), out_fs.getvalue()

# empty store: honest note naming sub, rc 0 — the prompt is never even reached (empty listing returns first)
Path("filtempty.toml").write_text("""\
[paths]
db = "filters_empty.db"
session = "filters_empty.session"
out_dir = "filters_out"
credentials = "filters_creds.toml"    # absent — pure-DB command never reads it
""")
_stdin_responses[:] = []
_prompts_before = len(_stdin_prompts)
out_fz, err_fz = io.StringIO(), io.StringIO()
with contextlib.redirect_stdout(out_fz), contextlib.redirect_stderr(err_fz):
    rc_fz = cli_mod.main(["telegram", "subs", "-e", "--config", "filtempty.toml"])
assert rc_fz == 0 and "No subscriptions stored yet" in out_fz.getvalue() \
    and "tgdigest telegram sub" in out_fz.getvalue(), \
    (rc_fz, out_fz.getvalue(), err_fz.getvalue())
assert len(_stdin_prompts) == _prompts_before, "an empty store must never reach the prompt"

print("PASS telegram subs -e bare mode (v0.54, was v0.53): all-channels top-level toggle — token-sorted listing like subs"
      " with [x]/[ ] markers + post counts (titleless rows get no «…» cell), header narrates the filtered"
      " count; position/range toggles flip channels.disabled atomically and reversibly with PRE-flip report"
      " lines + rule-16 narration, `@` rejected rc-2 pointing at -c, garbage rc-2 zero-write for every flag,"
      " empty/EOF listing-only rc 0, empty store honest note without reaching the prompt, subs reflects the"
      " same flags topics-style")

# ------------------------------- board subs -e (v0.56) ----
# The board twin of telegram's edit mode: `board subs [-e] [-m SERIES-ALIAS | -s WATCH]` — bare form
# toggles every subscription by position, kind-addressed forms manage ONE series' entity+threads or a
# watch's entity alone. Pure DB throughout (a client-factory tripwire proves it), shared grammar from
# `telegram subs -e`, validate-before-write atomicity everywhere. Own scratch config + store so listing
# positions are deterministic; fixture exercises frozen+filtered threads, a post-stamped thread with NO
# lifecycle row (materializes on flip) and an entity-filtered watch at the end of the run.
bse_p = Path("boardsubs_ed.db")
Path("bsedcfg.toml").write_text("""\
[paths]
db = "boardsubs_ed.db"
session = "boardsubs_ed.session"
out_dir = "boardsubs_out"
credentials = "bsed_creds.toml"    # absent — subs -e is pure DB by construction; never touched
""")

bse_store = Store(bse_p)
cid_a = bse_store.add_board_subscription("s", "GNULinux thread", "a_series")
bse_store.adopt_board_thread(cid_a, 401, "GNU/Linux discussion", "2026-12-19T00:00:00+00:00")
bse_store.add_board_posts(cid_a, [
    (401, 701, "2026-12-19T01:00:00+00:00", "one"),
    (401, 702, "2026-12-19T02:00:00+00:00", "two"),
])
bse_store.adopt_board_thread(cid_a, 402, "Old thread", "2026-12-18T00:00:00+00:00")
bse_store.add_board_posts(cid_a, [(402, 703, "2026-12-18T05:00:00+00:00", "old body")])
bse_store.set_board_thread_active(cid_a, 402, False)          # frozen history ...
bse_store.set_board_thread_disabled(cid_a, 402, True)         # ... AND filtered — the combined-marker case
# thread 403 is post-stamped only: stored posts know it, no lifecycle row exists yet (hand-edited-DB shape;
# sync would adopt it — a flip here must materialize one instead of silently no-op'ing)
bse_store.add_board_posts(cid_a, [(403, 704, "2026-12-21T05:00:00+00:00", "stray one")])
cid_w = bse_store.add_board_subscription("s", "4242", "m_watch", thread_num=4242)
bse_store.add_board_posts(cid_w, [(4242, 90, "2026-12-20T10:00:00+00:00", "watch body")])

def run_bs(args_extra, answer: str | None = ""):
    """Run `board subs` + the given leaf flags against the scratch store; returns (rc, out, err)."""
    _stdin_responses[:] = [] if answer is None else [answer]
    _stdin_prompts.clear()
    builtins.input = _fake_input          # reinstall after earlier sections restored the real input
    out_b, err_b = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out_b), contextlib.redirect_stderr(err_b):
        rc_b = cli_mod.main(["board", "subs"] + args_extra + ["--config", "bsedcfg.toml"])
    builtins.input = _real_input
    return rc_b, out_b.getvalue(), err_b.getvalue()

def bs_flag(alias: str) -> int:
    return bse_store.board_channel_by_alias(alias)["disabled"]

# ---- guards BEFORE any store work (rc-2s never reach the DB or stdin) ---------------------------
for argv, needle in ((["board", "subs", "-c", "a_series"], "--edit"),          # -c without -e: plain subs stays read-only
                     (["board", "subs", "-c", "m_watch"], "--edit"),           # same for watches
                     (["board", "subs", "-e", "-c", "a_series", "-c", "m_watch"], "exactly one")):
    err_g = io.StringIO()
    with contextlib.redirect_stderr(err_g):
        rc_g = cli_mod.main(argv + ["--config", "bsedcfg.toml"])
    assert rc_g == 2 and needle in err_g.getvalue(), (argv, rc_g, err_g.getvalue())

# ---- zero-network tripwire: EVERY -e path below runs with a factory that records any touch --------
from tgdigest import boards as bmod_bse                          # noqa: E402 — mid-suite import like the rest of the harness
_orig_factory_bse = bmod_bse.create_board_client
bmod_bse.create_board_client = lambda: _bse_client_touches.append(1)
_bse_client_touches: list[int] = []

# ---- bare -e listing pins (no target): alias order like the plain listing, positions + markers ----
rc_bl, out_bl, err_bl = run_bs(["-e"])
assert rc_bl == 0 and _bse_client_touches == [], (err_bl, _bse_client_touches)
assert "Stored subscriptions — 2 total, none filtered" in out_bl, out_bl
assert "[1] · [x] · a_series (s/GNULinux thread [multi]) · 4 post(s)" in out_bl, out_bl
assert "[2] · [x] · m_watch (s/4242 [single]) · 1 post(s)" in out_bl, out_bl
assert "Positions (1,3) or ranges (2..4) toggle subscription filters; Enter changes nothing:" \
    in _stdin_prompts[-1], _stdin_prompts

# position toggle flips ONE entity, reports from the PRE-flip state, and is instantly reversible
rc_b1, out_b1, _ = run_bs(["-e"], "1")
assert rc_b1 == 0 and bs_flag("a_series") == 1 \
    and "a_series (s/GNULinux thread [multi]) — filtered" in out_b1 \
    and "still sync like any other" in out_b1, out_b1
rc_b2, out_b2, _ = run_bs(["-e"], "1")
assert rc_b2 == 0 and bs_flag("a_series") == 0 and "a_series (s/GNULinux thread [multi]) — visible" \
    in out_b2, out_b2

# leaving the watch filtered lets the header count + plain-listing markers reflect it later
rc_b3, _, _ = run_bs(["-e"], "2")
assert rc_b3 == 0 and bs_flag("m_watch") == 1
rc_b4, out_b4, _ = run_bs(["-e"])
assert "Stored subscriptions — 2 total, 1 FILTERED" in out_b4 \
    and "[ ] · m_watch (s/4242 [single])" in out_b4, out_b4

# `@` is rejected here naming the kind-addressed flags — rc-2 BEFORE any write, zero residue
rc_ba, _, err_ba = run_bs(["-e"], "@")
assert rc_ba == 2 and "-c" in err_ba \
    and bs_flag("a_series") == 0 and bs_flag("m_watch") == 1, (rc_ba, err_ba)

# garbage answers are clean rc-2 with ZERO residue — the watch's filter is untouched by every attempt
for bad in ("x", "3", "0", "2..1"):
    rc_bg, _, err_bg = run_bs(["-e"], bad)
    assert rc_bg == 2 and bs_flag("m_watch") == 1, (bad, rc_bg, err_bg.getvalue())

# empty input and EOF are listing-only: rc 0, honest no-change note, zero state movement
rc_be, out_be, _ = run_bs(["-e"], "")
assert rc_be == 0 and "No change" in out_be and bs_flag("m_watch") == 1, (rc_be, out_be)
rc_bf, out_bf, _ = run_bs(["-e"], None)   # exhausted stdin ⇒ EOFError
assert rc_bf == 0 and "No change" in out_bf, (rc_bf, out_bf)

# ---- single-series surface: `-e -m a_series` — [@] row + thread union ascending by num ------------
rc_s0, out_s0, _ = run_bs(["-e", "-c", "a_series"])
assert rc_s0 == 0 and "Series a_series (s/GNULinux thread [multi]) — 3 thread(s):" in out_s0, out_s0
assert "[@] · [x] · whole subscription · 4 post(s)" in out_s0, out_s0
# ascending by THREAD NUMBER (deterministic positions), NOT the listing's OP-time order:
# 401 cached+active first, then frozen+filtered 402 with BOTH markers, then stamp-only 403 bare-labeled
assert "[1] · [x] · #401 · GNU/Linux discussion · 2 post(s)" in out_s0, out_s0
assert "[2] · [ ] · #402 · Old thread · [inactive] · 1 post(s)" in out_s0, out_s0
assert "[3] · [x] · #403 · 1 post(s)" in out_s0, out_s0     # no lifecycle row ⇒ bare number, no subject cell
assert "Positions (1,3), ranges (2..4) or @ = whole subscription; Enter changes nothing:" \
    in _stdin_prompts[-1], _stdin_prompts

# thread toggle on a CACHED frozen+filtered row: flips disabled while active stays 0 (orthogonality pin)
rc_s1, out_s1, _ = run_bs(["-e", "-c", "a_series"], "2")
row_402 = bse_store.conn.execute(
    "SELECT active, disabled FROM board_threads WHERE channel_id=? AND thread_num=402", (cid_a,),
).fetchone()
assert rc_s1 == 0 and tuple(row_402) == (0, 0) \
    and "#402 «Old thread» — enabled" in out_s1 and "Toggled 1 thread(s)" in out_s1, (out_s1, tuple(row_402))

# toggle on the STAMP-ONLY num materializes a lifecycle row: empty subject + OP time = MIN(post date)
rc_s2, out_s2, _ = run_bs(["-e", "-c", "a_series"], "3")
row_403 = bse_store.conn.execute(
    "SELECT subject, created_ts, disabled FROM board_threads WHERE channel_id=? AND thread_num=403", (cid_a,),
).fetchone()
assert rc_s2 == 0 and row_403 is not None \
    and row_403["subject"] == "" and row_403["created_ts"] == "2026-12-21T05:00:00+00:00" \
    and row_403["disabled"] == 1, (out_s2, dict(row_403) if row_403 else None)

# mixed atomic pass "@,3": entity + thread flip in ONE validated run; both revert independently after
rc_s3, out_s3, _ = run_bs(["-e", "-c", "a_series"], "@,1")   # 401 flips too (lifecycle row exists)
assert rc_s3 == 0 and bs_flag("a_series") == 1 \
    and "Toggled 1 thread(s) + the subscription filter." in out_s3 \
    and "whole subscription — filtered" in out_s3, out_s3
row_401 = bse_store.conn.execute(
    "SELECT disabled FROM board_threads WHERE channel_id=? AND thread_num=401", (cid_a,),
).fetchone()
assert row_401["disabled"] == 1
rc_s4, _, _ = run_bs(["-e", "-c", "a_series"], "@")     # entity back to visible
rc_s5, _, _ = run_bs(["-e", "-c", "a_series"], "1")     # thread back to enabled
assert bs_flag("a_series") == 0 \
    and bse_store.conn.execute(
        "SELECT disabled FROM board_threads WHERE channel_id=? AND thread_num=401", (cid_a,),
    ).fetchone()["disabled"] == 0

# `--all` is meaningless with -e but harmless: frozen threads show regardless, rc 0 zero writes
rc_s6, out_s6, _ = run_bs(["-e", "--all", "-c", "a_series"])
assert rc_s6 == 0 and "#402 · Old thread · [inactive]" in out_s6, out_s6

# unknown series alias: clean rc-2 with the subscribe hint, zero writes trivially implied
rc_su, _, err_su = run_bs(["-e", "-c", "nosuchalias"])
assert rc_su == 2 and "not a stored board subscription" in err_su and "board sub -m" in err_su, (err_su,)

# ---- alias/<thread_num> manages ONE thread of a series: only that thread's line is shown ----------
# a_series threads 401/402 exist (see the series surface pins above); scoping to 401 toggles only 401
rc_th, out_th, _ = run_bs(["-e", "-c", "a_series/401"], "1")
assert rc_th == 0 and "#401" in out_th and "#402" not in out_th, out_th
assert bs_flag("a_series") == 0, "entity untouched by a thread-scoped edit"
rc_th2, _, _ = run_bs(["-e", "-c", "a_series/401"], "1")   # back on
assert rc_th2 == 0
# watch alias/<wrong num> is a strict error (its thread number is fixed)
rc_wk2, _, err_wk2 = run_bs(["-e", "-c", "m_watch/999"])
assert rc_wk2 == 2 and "single-thread watch" in err_wk2, (rc_wk2, err_wk2.getvalue())

# ---- watch surface: `-e -s m_watch` — ENTITY-ONLY (rule 16: no per-thread meaning) ----------------
# the fixture left it filtered at the end of the bare pins, so the head narrates that state
rc_e0, out_e0, _ = run_bs(["-e", "-c", "m_watch"])
assert rc_e0 == 0 and "Watch m_watch (s/4242 [single]) — no per-thread toggles, entity filter only," \
    in out_e0 and ", subscription FILTERED:" in out_e0, out_e0
assert "[@] · [ ] · whole subscription · 1 post(s)" in out_e0, out_e0
assert "@ flips this subscription's filter; Enter changes nothing:" in _stdin_prompts[-1], _stdin_prompts

# digits are honest garbage on a watch — rc-2 zero-write (the plain-channel "no topics to toggle" bound)
rc_e1, _, err_e1 = run_bs(["-e", "-c", "m_watch"], "1")
assert rc_e1 == 2 and "no threads to toggle" in err_e1 and bs_flag("m_watch") == 1, (err_e1,)

# `@` flips the entity off FILTERED — report + v0.55 collection narration on re-filter paths alike
rc_e2, out_e2, _ = run_bs(["-e", "-c", "m_watch"], "@")
assert rc_e2 == 0 and bs_flag("m_watch") == 0 \
    and "whole subscription — visible" in out_e2 and "Toggled the subscription filter." in out_e2, out_e2
rc_e3, out_e3, _ = run_bs(["-e", "-c", "m_watch"], "@")   # and back on: narration fires on flips TO filtered
assert rc_e3 == 0 and bs_flag("m_watch") == 1 \
    and "whole subscription — filtered" in out_e3 and "still sync like any other" in out_e3, out_e3
rc_e4, _, _ = run_bs(["-e", "-c", "m_watch"], "@")       # leave it visible for the plain-listing pin below

# ---- the flags reach the read-only listing (plain subs stays byte-shape, markers included) -------
bmod_bse.create_board_client = _orig_factory_bse          # tripwire off — restore before later sections reuse it
rc_pl, out_pl, _ = run_bs([], None)                       # plain `board subs`, no -e: stdin never asked
assert rc_pl == 0 and len(_stdin_prompts) == 0 and "[multi]" in out_pl and "m_watch" in out_pl, out_pl

# empty store: honest note naming board sub, rc 0 — the prompt is never even reached
Path("bsedempty.toml").write_text("""\
[paths]
db = "boardsubs_ed_empty.db"
session = "boardsubs_ed_empty.session"
out_dir = "boardsubs_out"
credentials = "bsed_creds.toml"    # absent — pure-DB command never reads it
""")
_stdin_responses[:] = []
_prompts_before_bse = len(_stdin_prompts)
out_z, err_z = io.StringIO(), io.StringIO()
builtins.input = _fake_input
with contextlib.redirect_stdout(out_z), contextlib.redirect_stderr(err_z):
    rc_z = cli_mod.main(["board", "subs", "-e", "--config", "bsedempty.toml"])
builtins.input = _real_input
assert rc_z == 0 and "No board subscriptions stored yet" in out_z.getvalue() \
    and "board sub -m" in out_z.getvalue(), (rc_z, out_z.getvalue(), err_z.getvalue())
assert len(_stdin_prompts) == _prompts_before_bse, "an empty store must never reach the prompt"

print("PASS board subs -e (v0.56): bare all-subscriptions toggle + kind-addressed `-m`/`-s` single-edit"
      " surfaces — pure DB with a client-factory tripwire, shared grammar (positions/ranges/@), guards rc-2"
      " before any work (-m/-s need -e; exactly one target; repeats rejected), alias-order bare listing with"
      " [x]/[ ] markers + header filter count, series edit over the cached∪post-stamped thread union in"
      " ascending-num order (frozen+filtered combined marker; stamp-only num materializes a lifecycle row on"
      " flip; mixed `@,pos` atomic pass), watch edit entity-only with digit-garbage bound, wrong-kind pins in"
      " both directions via the shared resolvers, PRE-flip report wording + v0.55 collection narration,"
      " garbage rc-2 zero-write everywhere, empty/EOF listing-only rc 0, plain subs untouched + markers")

# --------------------------------------------------- 2ch board storage ----
board_p = Path("boards_store.db")
sb = Store(board_p)

cid = sb.add_board_subscription("s", "GNULinux thread", "s_gnulinux_thread")
assert isinstance(cid, int) and cid > 0
assert sb.find_board_channel("s", "GNULinux thread")["id"] == cid       # exact-spec lookup (re-subscribe check)
assert sb.board_channel_by_alias("s_gnulinux_thread")["board"] == "s"
# DB backstops: the same board+filter pair and a duplicate alias both violate UNIQUE constraints
for dup in (("s", "GNULinux thread", "another"), ("wrk", "other series", "s_gnulinux_thread")):
    try:
        sb.add_board_subscription(*dup)
        raise AssertionError(f"UNIQUE constraint must reject {dup!r}")
    except sqlite3.IntegrityError:
        pass

# posts: INSERT OR IGNORE dedupe across overlapping catch-up windows; counts mean "actually inserted"
n1 = sb.add_board_posts(cid, [
    (2165, 100, "2026-12-19T00:00:00+00:00", "opener #2165"),
    (2165, 101, "2026-12-19T01:30:00+00:00", "reply in old thread"),
])
n2 = sb.add_board_posts(cid, [
    (2165, 101, "2026-12-19T01:30:00+00:00", "reply in old thread"),   # overlap -> ignored
    (2166, 500, "2026-12-20T08:00:00+00:00", ""),                        # rollover opener; file-only shape is text=''
])
assert (n1, n2) == (2, 1), (n1, n2)

# watermarks derive the tracked-thread set + per-thread catch-up cursors from posts alone
assert sb.board_thread_watermarks(cid) == {2165: 101, 2166: 500}
empty_cid = sb.add_board_subscription("wrk", "Нефтяной тред?", "wrk_oil")
assert sb.board_thread_watermarks(empty_cid) == {}

# range windows: half-open [start, end), oldest-first by post_num ACROSS threads (one series scope)
in_range = sb.board_posts_in_range(cid, "2026-12-19T00:00:00+00:00", "2026-12-20T08:00:00+00:00")
assert [r["post_num"] for r in in_range] == [100, 101], in_range          # end-exclusive: post 500 excluded
one_day = sb.board_posts_in_range(cid, "2026-12-20T08:00:00+00:00", "2026-12-21T00:00:00+00:00")
assert [r["post_num"] for r in one_day] == [500], one_day                  # start-inclusive

# full listing + stats, including the never-fetched subscription (LEFT JOIN zeros)
rows = {int(r["id"]): r for r in sb.list_board_channels()}
assert rows[cid]["post_count"] == 3 and rows[cid]["latest_post"].startswith("2026-12-20")
assert rows[empty_cid]["post_count"] == 0 and rows[empty_cid]["latest_post"] is None
sb.touch_board_fetched(cid, "2026-12-20T12:00:00+00:00")
assert sb.find_board_channel("s", "GNULinux thread")["last_fetched_at"] == "2026-12-20T12:00:00+00:00"

# thread lifecycle registry (board_threads): adoption upserts listing metadata + the active flag;
# OP time — never the thread number — is the ordering key; deactivation freezes history, re-listing resumes.
sb.adopt_board_thread(cid, 2165, "GNU/Linux discussion", "2026-12-19T00:00:00+00:00")
sb.adopt_board_thread(cid, 2166, "", "2026-12-20T08:00:00+00:00")        # empty subject cached verbatim — labels fall back to #<num>
assert [(r["thread_num"], r["subject"], r["active"]) for r in sb.list_board_threads(cid)] == [
    (2165, "GNU/Linux discussion", 1), (2166, "", 1),
]                                                     # created_ts ascending; thread number only breaks ties
sb.adopt_board_thread(cid, 3000, "veteran series", "2026-12-18T00:00:00+00:00")   # highest thread number, oldest OP → sorts FIRST (time-keyed order)
assert [r["thread_num"] for r in sb.list_board_threads(cid)] == [3000, 2165, 2166]

sb.set_board_thread_active(cid, 2166, False)                            # vanished from the listing → frozen history
assert [r["thread_num"] for r in sb.list_board_threads(cid, include_inactive=False)] == [3000, 2165]
sb.adopt_board_thread(cid, 2166, "GNU/Linux discussion (cont.)", "2026-12-20T08:00:00+00:00")   # reappears → resumes + renames
row_2166 = next(r for r in sb.list_board_threads(cid) if r["thread_num"] == 2166)
assert row_2166["active"] == 1 and row_2166["subject"] == "GNU/Linux discussion (cont.)"
sb.adopt_board_thread(cid, 3000, "", "2026-12-18T00:00:00+00:00")       # empty live subject never erases a cached title
assert next(r for r in sb.list_board_threads(cid) if r["thread_num"] == 3000)["subject"] == "veteran series"

# removal cascades to posts AND lifecycle rows (FK ON DELETE CASCADE) and reports existence honestly
assert sb.remove_board_channel(cid) is True
assert sb.board_posts(cid) == [] and sb.board_thread_watermarks(cid) == {}
assert sb.list_board_threads(cid) == []
assert sb.remove_board_channel(cid) is False
sb.close(); board_p.unlink()

# legacy DB pin: an old-schema database gains both board tables on open (SCHEMA's CREATE IF NOT EXISTS),
# no ALTER needed — fresh tables, not columns on existing ones.
legacy_b = Path("legacy_boards.db")
lb = sqlite3.connect(str(legacy_b))
lb.executescript("""
CREATE TABLE channels (tg_id INTEGER PRIMARY KEY, username TEXT, title TEXT, added_at TEXT NOT NULL DEFAULT (datetime('now')));
CREATE TABLE posts (id INTEGER PRIMARY KEY, channel_tg_id INTEGER NOT NULL REFERENCES channels(tg_id) ON DELETE CASCADE,
                    message_id INTEGER NOT NULL, date TEXT NOT NULL, text TEXT NOT NULL DEFAULT '', raw_json TEXT,
                    UNIQUE(channel_tg_id, message_id));
INSERT INTO channels (tg_id, username) VALUES (7, 'legacy');
""")
lb.commit(); lb.close()
s_lb = Store(legacy_b)  # opening runs SCHEMA: board tables are created alongside the legacy ones
lcid = s_lb.add_board_subscription("ai", "Исследования ИИ тред", "ai_llm_research")
assert lcid > 0 and s_lb.board_thread_watermarks(lcid) == {}
s_lb.add_board_posts(lcid, [(1, 42, "2026-12-19T00:00:00+00:00", "hi")])
assert [r["post_num"] for r in s_lb.board_posts_in_range(lcid, "2026-01-01", "2027-01-01")] == [42]
s_lb.close(); legacy_b.unlink()

# legacy DB pin: board data stored BEFORE board_threads existed is seeded on open — one optimistic row per
# tracked thread, OP time = MIN(stored date) regardless of insertion order; later adoptions are never clobbered.
legacy_bt = Path("legacy_boardthreads.db")
lb2 = sqlite3.connect(str(legacy_bt))
lb2.executescript("""
CREATE TABLE board_channels (id INTEGER PRIMARY KEY, board TEXT NOT NULL, subject_filter TEXT NOT NULL,
                             alias TEXT NOT NULL UNIQUE, added_at TEXT NOT NULL DEFAULT (datetime('now')),
                             last_fetched_at TEXT, UNIQUE(board, subject_filter));
CREATE TABLE board_posts (id INTEGER PRIMARY KEY, channel_id INTEGER NOT NULL REFERENCES board_channels(id) ON DELETE CASCADE,
                          thread_num INTEGER NOT NULL, post_num INTEGER NOT NULL, date TEXT NOT NULL,
                          text TEXT NOT NULL DEFAULT '', raw_json TEXT, UNIQUE(channel_id, post_num));
INSERT INTO board_channels (board, subject_filter, alias) VALUES ('s', 'GNULinux thread', 's_gnulinux_thread');
-- the later post is inserted FIRST: OP time must come from MIN(date), not insertion order
INSERT INTO board_posts (channel_id, thread_num, post_num, date, text) VALUES
    (1, 2165, 101, '2026-12-19T01:30:00+00:00', 'reply'),
    (1, 2165, 100, '2026-12-19T00:00:00+00:00', 'opener'),
    (1, 2166, 500, '2026-12-20T08:00:00+00:00', '');
""")
lb2.commit(); lb2.close()
s_bt = Store(legacy_bt)   # opening runs SCHEMA (creates board_threads) + _migrate (seeds from stored posts)
bt_rows = s_bt.list_board_threads(1)
assert [(r["thread_num"], r["subject"], r["active"]) for r in bt_rows] == [
    (2165, "", 1), (2166, "", 1),
]                                                    # one row per tracked thread; oldest OP first regardless of insertion order
assert bt_rows[0]["created_ts"] == "2026-12-19T00:00:00+00:00"   # MIN(date) — the reply inserted first must not win
s_bt.adopt_board_thread(1, 2165, "GNU/Linux discussion", "2026-12-19T00:00:00+00:00")
s_bt.close()
s_bt = Store(legacy_bt)   # reopen → backfill re-runs but INSERT OR IGNORE leaves adopted rows untouched (idempotent, never destructive)
assert len(s_bt.list_board_threads(1)) == 2 and s_bt.list_board_threads(1)[0]["subject"] == "GNU/Linux discussion"
s_bt.close(); legacy_bt.unlink()

print("PASS 2ch board storage: subscription backstops (spec+alias UNIQUE), post dedupe counts, derived watermarks,"
      " half-open ranges across a series, LEFT-JOIN listing zeros, cascade removal, thread lifecycle registry"
      " (adopt/deactivate/reactivate, OP-time ordering beats thread numbers, empty-subject cache guard),"
      " legacy-DB table creation + board_threads backfill seeding with idempotent reopen")

# --------------------------------------------------- 2ch board fetch layer ----
# Hermetic api2ch coverage: no network anywhere. A duck-typed async fake client exposes exactly the
# call shapes boards.py uses (threads/thread/posts_after), plus REAL api2ch error instances for the
# dead-thread tolerance pins. Each scenario runs on its own scratch DB; module-attribute stubs are
# restored in finally, like every other section of this suite.
from tgdigest import boards as bmod  # noqa: E402
from api2ch import Api2chHTTPError, Api2chUpstreamError  # noqa: E402


class FakePost:
    """Duck-typed stand-in for api2ch.Post — the attributes _post_items reads."""

    def __init__(self, num, parent_id, ts, body):
        self.num = num
        self.parent_id = parent_id
        self.timestamp = ts
        self.body_text = body


EPOCH = 1_767_225_600  # fixed epoch; stored dates are pinned via _post_items' ISO shape below only


def fake_summary(num, subject, ts=EPOCH, posts_count=0, lasthit=None):
    """Listing-summary stand-in — real ThreadSummary summaries carry .subject AND .timestamp (creation
    epoch), plus the .posts_count/.lasthit fields the `board list` surface reads."""
    return SimpleNamespace(
        num=num, subject=subject, timestamp=ts,
        posts_count=posts_count, lasthit=(ts if lasthit is None else lasthit),
    )


class SeriesClient:
    """Fake Api2chAsync for board tests: scriptable responses + a full call log (shape pins)."""

    def __init__(self):
        self.calls = []               # ("threads", board) / ("thread", board, num) / ("posts_after", board, tnum, wm)
        self.listing_error = None     # raised by threads() — listing failures propagate (subscribe rollback path)
        self.thread_errors = {}       # thread num -> exception raised instead of a full-thread response
        self.after_errors = {}        # tracked-thread num -> exception raised instead of an after-poll
        self.listing = []             # summaries returned by threads()
        self.thread_posts = {}        # adopted-thread num -> posts list
        self.after_posts = {}         # polled thread num -> posts list
        self.thread_titles = {}       # thread num -> title attached to full-thread responses (watch-add seeds the subject cache)
        self.thread_closed = set()    # thread nums whose response reports is_closed — freeze-at-add pins
        self.closed = False

    async def threads(self, board):
        self.calls.append(("threads", board))
        if self.listing_error is not None:
            raise self.listing_error
        return SimpleNamespace(threads=list(self.listing))

    async def thread(self, board, num):
        self.calls.append(("thread", board, num))
        if num in self.thread_errors:
            raise self.thread_errors[num]
        # Extra attributes ride along only when scripted — series sync never reads them (duck-typing),
        # while watch-add reads .title/.is_closed through getattr guards.
        ns = SimpleNamespace(posts=self.thread_posts.get(num, []))
        if num in self.thread_titles:
            ns.title = self.thread_titles[num]
        if num in self.thread_closed:
            ns.is_closed = 1
        return ns

    async def posts_after(self, board, tnum, wm):
        self.calls.append(("posts_after", board, tnum, wm))
        if tnum in self.after_errors:
            raise self.after_errors[tnum]
        return SimpleNamespace(posts=self.after_posts.get(tnum, []))

    async def close(self):  # the CLI lifecycle awaits this — an async no-op keeps the contract honest
        self.closed = True


# --- spec parsing (pure, zero I/O) ------------------------------------------------------------------------
assert bmod.parse_board_spec("s/GNULinux thread") == ("s", "GNULinux thread")   # first-/ split keeps spaces in titles intact
assert bmod.parse_board_spec(" WRK /Some Thread ") == ("wrk", "Some Thread")    # board code lowercased, filter trimmed verbatim
assert bmod.parse_board_spec("ai/linux/windows thread") == ("ai", "linux/windows thread")  # slashes inside the filter survive
for bad in ("gnulinux thread", "/filter", "s/", "wr k/oil"):                    # missing separator / empty parts / illegal board code
    try:
        bmod.parse_board_spec(bad)
        raise AssertionError(f"garbage spec {bad!r} must be a clean ConfigError")
    except ConfigError as exc:
        assert str(exc), "error messages are never empty"
# a literal `#` is just ordinary regex text — there is no per-thread anchoring syntax at all anymore
assert bmod.parse_board_spec("s/GNULinux thread #12") == ("s", "GNULinux thread #12")
assert bmod.parse_board_spec("s/\\#\\d+ threads") == ("s", "\\#\\d+ threads")   # escaped-hash filters are legitimate regexes too
try:
    bmod.parse_board_spec("s/[unclosed")             # filter must compile as a regex before anything is stored
    raise AssertionError("an uncompilable subject filter must be rejected")
except ConfigError as exc:
    assert "not a valid regex" in str(exc)

# Aliases are user-chosen tokens supplied with `-a` at subscribe time: the deterministic slug
# derivation and its cross-provider reservation set are GONE. Board-namespace uniqueness lives in
# the UNIQUE(alias) index plus CLI pre-checks (pinned below), and telegram/board token pools never
# collide — a board alias equal to a stored telegram one is accepted by design (namespaces pinned
# in the CLI section). `describe_subscription` is the shared error/listing identity of a row:
_rp = Path("boards_describe.db")
_rs = Store(_rp)
_sid = _rs.add_board_subscription("s", "GNULinux thread", "gnulinux_series")
_wid = _rs.add_board_subscription("wrk", "3754911", "watched_one", thread_num=3754911)
assert bmod.describe_subscription(_rs.find_board_channel("s", "GNULinux thread")) == \
    "series 'gnulinux_series' (s/GNULinux thread)"
assert bmod.describe_subscription(_rs.find_board_channel("wrk", "3754911")) == \
    "watch 'watched_one' (board wrk, thread #3754911)"
_rs.close(); _rp.unlink()

# --- post attribution (pure) ------------------------------------------------------------------------------
_items = bmod._post_items([FakePost(101, 101, EPOCH, "op"), FakePost(888, 777, EPOCH, "stray")], 101)
assert [it[1] for it in _items] == [101]                       # foreign parent_id skipped — uniform attribution across both fetch paths
dt.datetime.fromisoformat(_items[0][2])                        # ISO-UTC timestamp shape parses (same storage contract as Telegram)
_items2 = bmod._post_items([FakePost(205, 102, EPOCH, "")], 102)
assert _items2[0] == (102, 205, _items2[0][2], ""), \
    f"file-only posts stay text=''; the tuple is exactly (thread_num, post_num, date, text): {_items2[0]}"

# --- sync lifecycle: adoption -> rollover -> watermark polling -------------------------------------------
sync_p = Path("boards_sync.db")
sy = Store(sync_p)
scid = sy.add_board_subscription("s", "GNULinux thread", "s_gnulinux_thread")


def _row_s():
    return sy.find_board_channel("s", "GNULinux thread")


cli_a = SeriesClient()
# pass 1 — two matching threads (case-insensitive), listed out of order, one repeated (dedupe pin), plus a non-match
cli_a.listing = [fake_summary(102, "gnulinux thread II"), fake_summary(900, "Some unrelated thread"),
                 fake_summary(101, "GNULinux thread I"), fake_summary(101, "GNULinux thread I")]
cli_a.thread_posts[101] = [FakePost(101, 101, EPOCH, "op of thread I"), FakePost(150, 101, EPOCH, "reply"),
                           FakePost(888, 777, EPOCH, "stray leak")]      # foreign parent_id -> skipped at attribution time
cli_a.thread_posts[102] = [FakePost(102, 102, EPOCH, ""), FakePost(205, 102, EPOCH, "file-only companion")]

res_a1 = asyncio.run(bmod.sync_board(cli_a, sy, _row_s()))
assert res_a1.matched_threads == 2 and res_a1.adopted_threads == [101, 102]   # listing dedupe + ascending adoption regardless of order
assert res_a1.new_posts == 4                                                  # stray skipped; both threads stored in full
assert sy.board_thread_watermarks(scid) == {101: 150, 102: 205}               # watermarks derive from posts alone — no bookkeeping columns
assert [r["post_num"] for r in sy.board_posts(scid)] == [101, 102, 150, 205]
assert cli_a.calls[:3] == [("threads", "s"), ("thread", "s", 101), ("thread", "s", 102)]   # nothing polled on a first sync
_thr_rows = {int(r["thread_num"]): r for r in sy.list_board_threads(scid)}                 # adoption registers lifecycle rows
assert sorted(_thr_rows) == [101, 102] and all(int(r["active"]) == 1 for r in _thr_rows.values())   # listed ⇒ active
assert _thr_rows[101]["subject"] == "GNULinux thread I"                                    # subject cached verbatim (dedupe keeps the first entry)
assert dt.datetime.fromisoformat(_thr_rows[102]["created_ts"]).tzinfo is not None          # OP time stored as aware ISO-UTC (_summary_meta from summary.timestamp)

# pass 2 — a rollover (#103) appeared while tracked threads get polled at their stored watermarks, AS-IS
cli_a.listing = [fake_summary(101, "GNULinux thread I"), fake_summary(102, "gnulinux thread II"),
                 fake_summary(103, "GNULinux thread III")]
cli_a.thread_posts[103] = [FakePost(103, 103, EPOCH, "op of thread III"), FakePost(350, 103, EPOCH, "reply")]
cli_a.after_posts = {
    101: [FakePost(150, 101, EPOCH, "redelivered boundary post"), FakePost(160, 101, EPOCH, "new reply")],
    102: [FakePost(999, 888, EPOCH, "foreign leak during polling")],   # stray skipped; nothing new for thread 102
}
res_a2 = asyncio.run(bmod.sync_board(cli_a, sy, _row_s()))
# +2 from adopting rollover #103 (op + reply), +1 new reply in tracked thread 101; the redelivered boundary post dedupes on insert
assert res_a2.matched_threads == 3 and res_a2.adopted_threads == [103] and res_a2.new_posts == 3
assert res_a2.deactivated == [] and res_a2.reactivated == []               # everything tracked stayed listed — no lifecycle churn
_after_calls = [c for c in cli_a.calls if c[0] == "posts_after"]
assert _after_calls == [("posts_after", "s", 101, 150), ("posts_after", "s", 102, 205)]   # stored watermark passed verbatim: the cursor is inclusive and INSERT OR IGNORE dedupes boundary re-delivery
assert sy.board_thread_watermarks(scid) == {101: 160, 102: 205, 103: 350}
assert 999 not in [r["post_num"] for r in sy.board_posts(scid)]

# pass 3 — nothing new anywhere: polls still run at the fresh watermarks and last_fetched_at is re-stamped (freshness contract)
cli_a.after_posts = {}
_mark = len(cli_a.calls)
_ts_before = _row_s()["last_fetched_at"]
res_a3 = asyncio.run(bmod.sync_board(cli_a, sy, _row_s()))
assert res_a3.matched_threads == 3 and res_a3.adopted_threads == [] and res_a3.new_posts == 0
assert cli_a.calls[_mark:] == [("threads", "s"), ("posts_after", "s", 101, 160),
                               ("posts_after", "s", 102, 205), ("posts_after", "s", 103, 350)]
assert _row_s()["last_fetched_at"] is not None and \
    dt.datetime.fromisoformat(_row_s()["last_fetched_at"]) >= dt.datetime.fromisoformat(_ts_before)   # stamped even on a no-op pass
sy.close(); sync_p.unlink()

# --- lifecycle churn: a thread vanishing from the listing freezes; reappearing resumes it -------------------
lc_p = Path("boards_lifecycle.db")
lsy = Store(lc_p)
lcid = lsy.add_board_subscription("s", "GNULinux thread", "s_gnulinux_thread")


def _row_lc():
    return lsy.find_board_channel("s", "GNULinux thread")


cli_lc = SeriesClient()
# pass 1 — two matches adopted; both get lifecycle rows with cached subjects (timestamp-driven OP times)
T1, T2 = EPOCH - 86400, EPOCH + 3600          # distinct OP epochs so ordering-by-created_ts is observable here too
cli_lc.listing = [fake_summary(101, "GNULinux thread I", T1), fake_summary(102, "GNULinux thread II", T2)]
cli_lc.thread_posts[101] = [FakePost(101, 101, T1, "op")]
cli_lc.thread_posts[102] = [FakePost(102, 102, T2, "op"), FakePost(305, 102, T2, "reply")]
res_lc1 = asyncio.run(bmod.sync_board(cli_lc, lsy, _row_lc()))
assert res_lc1.adopted_threads == [101, 102] and res_lc1.new_posts == 3

# pass 2 — #102 vanishes from the listing: frozen (active=0), zero network work for it, history + watermark kept
cli_lc.listing = [fake_summary(101, "GNULinux thread I", T1)]
_mark_lc = len(cli_lc.calls)
res_lc2 = asyncio.run(bmod.sync_board(cli_lc, lsy, _row_lc()))
assert res_lc2.deactivated == [102] and res_lc2.reactivated == [] and res_lc2.new_posts == 0
assert not any(c[0] == "posts_after" and c[2] == 102 for c in cli_lc.calls[_mark_lc:])   # frozen thread gets ZERO polls — absence IS the freeze signal
assert ("posts_after", "s", 101, 101) in cli_lc.calls[_mark_lc:]            # a still-listed tracked thread keeps polling as usual
assert lsy.board_thread_watermarks(lcid) == {101: 101, 102: 305}        # stored history stays fully intact (still digestible)
_row_102 = next(r for r in lsy.list_board_threads(lcid) if r["thread_num"] == 102)
assert int(_row_102["active"]) == 0 and _row_102["subject"] == "GNULinux thread II"   # frozen row keeps its cached metadata
assert [r["thread_num"] for r in lsy.list_board_threads(lcid, include_inactive=False)] == [101]

# pass 3 — #102 reappears with a fresh title: reactivate, refresh the cached subject, resume polling at the stored watermark AS-IS
cli_lc.listing = [fake_summary(101, "GNULinux thread I", T1), fake_summary(102, "GNULinux thread II (cont.)", T2)]
cli_lc.after_posts[102] = [FakePost(310, 102, T2 + 60, "post-freeze reply")]
res_lc3 = asyncio.run(bmod.sync_board(cli_lc, lsy, _row_lc()))
assert res_lc3.reactivated == [102] and res_lc3.deactivated == [] and res_lc3.new_posts == 1
_row_102b = next(r for r in lsy.list_board_threads(lcid) if r["thread_num"] == 102)
assert int(_row_102b["active"]) == 1 and _row_102b["subject"] == "GNULinux thread II (cont.)"   # listed ⇒ active + verbatim subject refresh
assert ("posts_after", "s", 102, 305) in cli_lc.calls                    # resumed from the stored watermark — inclusive cursor, boundary dedupe on insert

# pass 4 — freeze keys off MEMBERSHIP, not regex re-matching: #102's title drifts away from the filter but it stays listed ⇒ still tracked + polled
cli_lc.listing = [fake_summary(101, "GNULinux thread I", T1), fake_summary(102, "totally unrelated title now", T2)]
_mark4 = len(cli_lc.calls)
res_lc4 = asyncio.run(bmod.sync_board(cli_lc, lsy, _row_lc()))
assert res_lc4.deactivated == [] and res_lc4.matched_threads == 1        # only #101 matches the regex now ...
_row_102c = next(r for r in lsy.list_board_threads(lcid) if r["thread_num"] == 102)
assert int(_row_102c["active"]) == 1 and _row_102c["subject"] == "totally unrelated title now"   # ... yet #102 stays active, subject refreshed verbatim
assert ("posts_after", "s", 102, 310) in cli_lc.calls[_mark4:]           # and keeps polling from its latest watermark — drift never freezes a tracked thread
lsy.close(); lc_p.unlink()

# --- watermark-less adoption edge: an all-stray first fetch stores nothing → next sync tops up via full thread(), never a None poll -----
wt_p = Path("boards_wmless.db")
wsy = Store(wt_p)
wsy.add_board_subscription("s", "GNULinux thread", "s_gnulinux_thread")


def _row_w():
    return wsy.find_board_channel("s", "GNULinux thread")


cli_w = SeriesClient()
cli_w.listing = [fake_summary(201, "GNULinux thread orphan")]
cli_w.thread_posts[201] = [FakePost(999, 888, EPOCH, "stray leak only")]     # every post foreign → zero stored, watermark-less lifecycle row
res_w1 = asyncio.run(bmod.sync_board(cli_w, wsy, _row_w()))
assert res_w1.adopted_threads == [201] and res_w1.new_posts == 0
assert wsy.board_thread_watermarks(_row_w()["id"]) == {}                     # no posts → no derivable watermark ...

# ... yet the row exists (listed ⇒ tracked): next sync finds it listed with wm=None and tops up with a full fetch instead of polling None
cli_w.thread_posts[201] = [FakePost(201, 201, EPOCH, "op appears later"), FakePost(301, 201, EPOCH, "reply")]
_mark_w = len(cli_w.calls)
res_w2 = asyncio.run(bmod.sync_board(cli_w, wsy, _row_w()))
assert res_w2.new_posts == 2 and not any(c[0] == "posts_after" for c in cli_w.calls[_mark_w:])   # the None-watermark path never polls
assert ("thread", "s", 201) in cli_w.calls[_mark_w:]                         # ... it re-fetches the whole thread instead
wsy.close(); wt_p.unlink()

# --- dead-thread tolerance + strict propagation ------------------------------------------------------------
dead_p = Path("boards_dead.db")
ds = Store(dead_p)
dcid = ds.add_board_subscription("s", "GNULinux thread", "s_gnulinux_thread")


def _row_d():
    return ds.find_board_channel("s", "GNULinux thread")


cli_b = SeriesClient()
cli_b.listing = [fake_summary(101, "GNULinux thread I"), fake_summary(202, "GNULinux thread II")]
cli_b.thread_posts[101] = [FakePost(101, 101, EPOCH, "op")]
# REAL api2ch error: a vanished rollover must warn-and-skip, never sink the run
cli_b.thread_errors[202] = Api2chUpstreamError("post missing or thread absent", code=-31)
err_dead = io.StringIO()
with contextlib.redirect_stderr(err_dead):
    res_b1 = asyncio.run(bmod.sync_board(cli_b, ds, _row_d()))
assert "#202" in err_dead.getvalue() and "gone" in err_dead.getvalue()      # stderr warning names the dead thread
assert res_b1.adopted_threads == [101] and res_b1.new_posts == 1
assert ds.board_thread_watermarks(dcid) == {101: 101}

# a tracked thread dying mid-life: its poll warns and skips; stored history stays untouched
cli_b.after_errors[101] = Api2chHTTPError("not found", code=404)
err_dead2 = io.StringIO()
with contextlib.redirect_stderr(err_dead2):
    res_b2 = asyncio.run(bmod.sync_board(cli_b, ds, _row_d()))              # listing still matches; 202 dies on adoption again (tolerated), 101 dies on poll (tolerated)
assert "#101" in err_dead2.getvalue() and "gone" in err_dead2.getvalue()
assert res_b2.new_posts == 0 and ds.board_thread_watermarks(dcid) == {101: 101}   # history preserved, nothing lost

# anything that is NOT genuine thread absence propagates — tolerance is not a blanket swallow
cli_c = SeriesClient()
cli_c.listing = [fake_summary(303, "GNULinux thread weird")]
cli_c.thread_errors[303] = Api2chHTTPError("mirror blew up", code=500)
try:
    asyncio.run(bmod.sync_board(cli_c, ds, _row_d()))
    raise AssertionError("a 500 must surface — silent tolerance is reserved for genuine absence")
except Api2chHTTPError as exc:
    assert exc.code == 500
ds.close(); dead_p.unlink()

# --- subscribe_series: user-token storage, zero-match promise, rollback, defensive backstop -----------------
sub_p = Path("boards_sub.db")
ss = Store(sub_p)

# healthy client but no matching threads yet — the subscription stores anyway with a warning (rollover promise),
# under the token the USER chose (nothing is generated anymore)
cli_ok = SeriesClient()
cli_ok.listing = [fake_summary(900, "Something else entirely")]
err_s1 = io.StringIO()
with contextlib.redirect_stderr(err_s1):
    result_c1 = asyncio.run(bmod.subscribe_series(cli_ok, ss, "s", "GNULinux thread", alias="gnulinux"))
assert result_c1.matched_threads == 0 and result_c1.alias == "gnulinux"
_row_sub = ss.find_board_channel("s", "GNULinux thread")
assert _row_sub is not None and _row_sub["alias"] == "gnulinux"
assert "no threads match" in err_s1.getvalue()                               # warning points at later syncs adopting new numbered threads

# the engine's existence check is a defensive BACKSTOP (zero network): the CLI reports re-subscriptions before calling in
_calls_before = len(cli_ok.calls)
try:
    asyncio.run(bmod.subscribe_series(cli_ok, ss, "s", "GNULinux thread", alias="gnulinux"))
    raise AssertionError("the engine must refuse an already-stored pair")
except ConfigError as exc:
    assert "already subscribed as 'gnulinux'" in str(exc)
assert len(cli_ok.calls) == _calls_before

# a failed first sync rolls the subscription back exactly so `subscribe` stays a working retry path
cli_bad = SeriesClient()
cli_bad.listing_error = Api2chHTTPError("mirror unreachable", code=503)      # listing failure -> rollback + propagate for the CLI to report
try:
    asyncio.run(bmod.subscribe_series(cli_bad, ss, "wrk", "Oil thread", alias="oil"))
    raise AssertionError("a failed first pass must propagate after rolling back")
except Api2chHTTPError:
    pass
assert ss.find_board_channel("wrk", "Oil thread") is None                    # rollback left nothing behind — retryable
assert ss.board_channel_by_alias("gnulinux") is not None                     # the failure touched no other subscription

# healthy retry succeeds (stores + adopts) under a fresh token
cli_ok2 = SeriesClient()
cli_ok2.listing = [fake_summary(77, "Oil thread")]
cli_ok2.thread_posts[77] = [FakePost(77, 77, EPOCH, "op"), FakePost(88, 77, EPOCH, "reply")]
result_c4 = asyncio.run(bmod.subscribe_series(cli_ok2, ss, "wrk", "Oil thread", alias="oil_thread"))
assert result_c4.adopted_threads == [77] and result_c4.new_posts == 2 and result_c4.alias == "oil_thread"
assert ss.board_channel_by_alias("oil_thread")["board"] == "wrk"
ss.close(); sub_p.unlink()

# --- parse_watch_spec: URL and pair forms, clean rejections (pure, zero I/O) -----------------------
assert bmod.parse_watch_spec("s/3754911") == ("s", 3754911)                             # pair form — the digits ARE the thread number
assert bmod.parse_watch_spec(" WRK /3754911 ") == ("wrk", 3754911)                      # board lowercased, whitespace trimmed
assert bmod.parse_watch_spec("https://2ch.su/s/res/3754911.html") == ("s", 3754911)     # pasted URL — current mirror
assert bmod.parse_watch_spec("https://2ch.pm/s/res/3754911.html") == ("s", 3754911)     # historical mirrors recognized (api2ch link model)
assert bmod.parse_watch_spec("https://2ch.su/s/res/3754911.html#851") == ("s", 3754911) # post anchor accepted and IGNORED — the watch covers the whole thread
for _bad in ("s/gnulinux", "3754911", "/3754911", "s/", "s/+3754911", "s/0", "s/03754911", "s/375a911", "wr k/3754911", "", "not a url or pair", "https://example.com/s/res/3754911.html"):
    try:
        bmod.parse_watch_spec(_bad)
        raise AssertionError(f"bad watch spec {_bad!r} must be a clean ConfigError")
    except ConfigError as exc:
        assert str(exc), "error messages are never empty"
try:
    bmod.parse_watch_spec("s/abc")
except ConfigError as exc:
    assert "BOARD/THREAD-NUM" in str(exc) and "https://2ch.su" in str(exc)   # the error names BOTH accepted forms

# --- watch storage backstops: thread_num column + partial unique index, legacy-DB migration ----------
leg_p = Path("boards_watch_legacy.db")
if leg_p.exists():
    leg_p.unlink()
_conn0 = sqlite3.connect(leg_p)
# Pre-watch schema — exactly what an older database on disk looks like.
_conn0.executescript("""
CREATE TABLE board_channels (
    id INTEGER PRIMARY KEY, board TEXT NOT NULL, subject_filter TEXT NOT NULL,
    alias TEXT NOT NULL UNIQUE, added_at TEXT NOT NULL DEFAULT (datetime('now')), last_fetched_at TEXT,
    UNIQUE(board, subject_filter));
INSERT INTO board_channels (board, subject_filter, alias) VALUES ('s', 'Old series', 'old_series');
""")
_conn0.commit(); _conn0.close()
ws_leg = Store(leg_p)   # open runs the additive migration: ALTER + partial unique index
assert ws_leg.find_board_channel("s", "Old series")["thread_num"] is None        # legacy rows read cleanly post-migration (NULL ≠ watch)
ws_leg.add_board_subscription("s", "Watched thing", "s_watch_1", thread_num=3754911)   # watch row via the public API + sentinel pair
_c2 = sqlite3.connect(leg_p)
try:
    _c2.execute("INSERT INTO board_channels (board, subject_filter, alias, thread_num) VALUES ('s', 'Different filter text', 'watch_dup', 3754911)")
    _c2.commit()
    raise AssertionError("the partial unique index must reject a second watch on the same board+thread")
except sqlite3.IntegrityError:
    pass
_c2.close()
ws_leg.add_board_subscription("s", "Another series", "another_series")           # NULL thread_num never collides — series semantics untouched
assert ws_leg.find_board_channel("s", "Watched thing")["thread_num"] == 3754911  # sentinel pair round-trips through the same lookup
ws_leg.close(); leg_p.unlink()

# --- watch add flow: fetch-first retryable adds, .title/.op lifecycle seeds, is_closed freeze ---------
T_W = EPOCH - 3 * 86400   # fixed opener epoch — 2025-12-29T00:00:00Z, distinct from every other seed's times
wp = Path("boards_watchadd.db")
wss = Store(wp)

cli_wa = SeriesClient()   # NOTE: no listing scripted at all — a watch add must NEVER call threads()
cli_wa.thread_titles[3754911] = "Watched Thread"
cli_wa.thread_posts[3754911] = [FakePost(3754911, 3754911, T_W, "op of watched thread"), FakePost(3754920, 3754911, T_W + 60, "reply")]
err_wa = io.StringIO()
with contextlib.redirect_stderr(err_wa):
    result_wa = asyncio.run(bmod.subscribe_watch(cli_wa, wss, "s", 3754911, alias="watched_one"))
assert err_wa.getvalue() == "" and result_wa.alias == "watched_one"
assert cli_wa.calls == [("thread", "s", 3754911)]               # exactly one full-thread fetch — zero listing work at add time
_row_w = wss.find_board_channel("s", "3754911")
assert _row_w is not None and int(_row_w["thread_num"]) == 3754911   # the user's token rides straight into alias (NOT NULL UNIQUE)
assert len(wss.board_posts(int(_row_w["id"]))) == 2 and wss.board_thread_watermarks(int(_row_w["id"])) == {3754911: 3754920}
_thr_w = wss.list_board_threads(int(_row_w["id"]))
assert len(_thr_w) == 1 and _thr_w[0]["subject"] == "Watched Thread"          # subject seeded from the response's own .title (no listing entry exists for a watch)
assert _thr_w[0]["created_ts"] == "2025-12-29T00:00:00+00:00" and int(_thr_w[0]["active"]) == 1   # OP time from the opening post's timestamp; active until proven dead/closed

# re-watching through the engine is refused by its defensive backstop — zero network work (the CLI's report path catches it first)
_calls_before = len(cli_wa.calls)
try:
    asyncio.run(bmod.subscribe_watch(cli_wa, wss, "s", 3754911, alias="watched_one"))
    raise AssertionError("the engine must refuse an already-watched pair")
except ConfigError as exc:
    assert "held by watch 'watched_one'" in str(exc) or "already" in str(exc)
assert len(cli_wa.calls) == _calls_before

# dead thread at add: the exception propagates, NOTHING is stored — retryable by construction (fetch precedes any insert)
cli_wd = SeriesClient()
cli_wd.thread_errors[999] = Api2chHTTPError("not found", code=404)
try:
    asyncio.run(bmod.subscribe_watch(cli_wd, wss, "s", 999, alias="dead_one"))
    raise AssertionError("a dead thread add must propagate")
except Api2chHTTPError:
    pass
assert wss.find_board_channel("s", "999") is None                           # nothing left behind — a retry later just works again
assert wss.board_channel_by_alias("watched_one") is not None                # the failure touched no other subscription

# is_closed at add: stored + frozen immediately (terminal for a watch), warning on stderr, never polled
cli_wc = SeriesClient()
cli_wc.thread_posts[555] = [FakePost(555, 555, EPOCH, "closed thread opener")]
cli_wc.thread_closed.add(555)
err_wc = io.StringIO()
with contextlib.redirect_stderr(err_wc):
    result_wc = asyncio.run(bmod.subscribe_watch(cli_wc, wss, "s", 555, alias="closed_one"))
assert "reports closed" in err_wc.getvalue() and result_wc.matched_threads == 1
_row_c = wss.find_board_channel("s", "555")
assert _row_c is not None and int(wss.list_board_threads(int(_row_c["id"]))[0]["active"]) == 0   # frozen at add — history digestible, polling never starts
_calls_wc = len(cli_wc.calls)
res_wc_sync = asyncio.run(bmod.sync_board(cli_wc, wss, _row_c))             # a later pass does ZERO network work for a closed watch
assert res_wc_sync.new_posts == 0 and res_wc_sync.matched_threads == 0 and len(cli_wc.calls) == _calls_wc

# cross-kind pair collisions: the engine's backstops reject each direction with a clean ConfigError, zero network
cli_wx = SeriesClient()
try:
    asyncio.run(bmod.subscribe_series(cli_wx, wss, "s", "3754911", alias="series_one"))   # series whose filter text IS the watched number
    raise AssertionError("a pair owned by a watch must be refused")
except ConfigError as exc:
    assert "watched thread #3754911" in str(exc)
assert cli_wx.calls == []                                         # rejected before any fetch — UNIQUE would block it anyway
# mirrored direction: a stored series owning the pair makes the WATCH add fail cleanly too
wp2 = Path("boards_watchadd2.db")
wss2 = Store(wp2)
cli_srx = SeriesClient()
cli_srx.listing = [fake_summary(3754911, "thread 3754911 discussion")]      # series with a literal-digit filter matches by regex search
cli_srx.thread_posts[3754911] = [FakePost(3754911, 3754911, EPOCH, "op")]
asyncio.run(bmod.subscribe_series(cli_srx, wss2, "s", "3754911", alias="digit_filter"))   # the series stores fine on its own
assert wss2.find_board_channel("s", "3754911")["thread_num"] is None        # it's a SERIES row — no thread_num
cli_wy = SeriesClient()
try:
    asyncio.run(bmod.subscribe_watch(cli_wy, wss2, "s", 3754911, alias="watch_two"))
    raise AssertionError("a pair owned by a series must be refused")
except ConfigError as exc:
    assert "held by series 'digit_filter'" in str(exc)
assert cli_wy.calls == []                                         # zero network for the rejected watch add
wss2.close(); wp2.unlink()

# --- watch sync semantics: watermark-as-is polling, terminal death-freeze, freshness on no-ops --------
cli_ws = SeriesClient()   # polls the successfully-added watch above at its stored watermark AS-IS
cli_ws.after_posts[3754911] = [
    FakePost(3754920, 3754911, T_W + 60, "redelivered boundary post"),      # inclusive cursor — INSERT OR IGNORE dedupes it
    FakePost(3754930, 3754911, T_W + 120, "new reply"),
]
res_ws = asyncio.run(bmod.sync_board(cli_ws, wss, _row_w))
assert cli_ws.calls == [("posts_after", "s", 3754911, 3754920)]             # exactly the stored watermark, no listing call anywhere
assert res_ws.new_posts == 1 and len(wss.board_posts(int(_row_w["id"]))) == 3   # boundary deduped; history grows by one

# seeded watch for the death path: genuine absence freezes it terminally — history stays, polling stops forever
cid_d = wss.add_board_subscription("s", "888", "s_888", thread_num=888)
wss.add_board_posts(cid_d, [(888, 900, "2026-12-15T10:00:00+00:00", "old opener body")])
wss.adopt_board_thread(cid_d, 888, "", "2026-12-15T10:00:00+00:00")
cli_wdead = SeriesClient()
cli_wdead.after_errors[888] = Api2chHTTPError("not found", code=404)
out_fd, err_fd = io.StringIO(), io.StringIO()
with contextlib.redirect_stdout(out_fd), contextlib.redirect_stderr(err_fd):
    res_fd = asyncio.run(bmod.sync_board(cli_wdead, wss, wss.find_board_channel("s", "888")))
assert res_fd.deactivated == [888] and "watched thread #888" in err_fd.getvalue() and "gone" in err_fd.getvalue()
assert len(wss.board_posts(cid_d)) == 1                                     # stored history survives the death — digestible forever
_calls_dead = len(cli_wdead.calls)
res_fd2 = asyncio.run(bmod.sync_board(cli_wdead, wss, wss.find_board_channel("s", "888")))   # frozen watch: zero further polls...
assert res_fd2.new_posts == 0 and len(cli_wdead.calls) == _calls_dead       # ...but the pass still stamps freshness (checked below via row state)
assert wss.find_board_channel("s", "888")["last_fetched_at"] is not None    # no-op passes keep the freshness contract

# strict propagation: anything that isn't genuine absence surfaces — tolerance is reserved for dead threads
cli_wstrict = SeriesClient()
cli_wstrict.after_errors[3754911] = Api2chHTTPError("mirror blew up", code=500)
try:
    asyncio.run(bmod.sync_board(cli_wstrict, wss, _row_w))
    raise AssertionError("a 500 on a watch poll must propagate like everywhere else")
except Api2chHTTPError as exc:
    assert exc.code == 500
wss.close(); wp.unlink()

# --- watch lifecycle heal: MIN-date adoption, response re-seed on full fetches, imported-watch repair ----
# The bug these pins guard against: manifests are identity-only BY DESIGN — posts and lifecycle rows never
# travel — so an imported watch meets its first sync with no row at all. The old code adopted one
# optimistically with subject '' AND created_ts = NOW, then threw the full-fetch response's real .title /
# opener timestamp away; watches have no listing reconciliation to re-seed later, so the inverted
# "op … → last …" stamps were permanent. Adoption now derives OP time from stored posts (the same MIN(date)
# derivation as the legacy backfill) and every full-thread fetch re-seeds the lifecycle row from its own
# response — ONCE, because created == MIN(post date) afterwards sends later passes back to cheap polling.

from tgdigest import manifest as wmf  # noqa: E402 — same module the manifest section imports further down; cached here

H_OP = EPOCH - 40 * 86400     # fixed opener epoch (2025-11-22T00:00:00Z) — distinct from every other seed's times
H_REPLY = EPOCH - 12 * 86400  # a newer reply in the same thread, for watermark/seed pins

hp = Path("boards_watchheal.db")
whs = Store(hp)

# H1 — missing row + stored posts ⇒ adoption uses MIN(post date), NEVER now; the gate then keeps it on polling
cid_h1 = whs.add_board_subscription("bi", "1300714", "bike_newfags", thread_num=1300714)
assert whs.thread_first_post_date(cid_h1, 1300714) is None            # accessor: no stored posts ⇒ no evidence (None)
OLD_A, OLD_B = "2022-04-17T00:00:00+00:00", "2026-12-20T09:00:00+00:00"
whs.add_board_posts(cid_h1, [(1300714, 1300714, OLD_A, "opener"), (1300714, 1300720, OLD_B, "reply")])
assert whs.thread_first_post_date(cid_h1, 1300714) == OLD_A           # …and MIN(date) once posts exist
cli_h1 = SeriesClient()   # watermark exists ⇒ poll path; adoption must not depend on the fetch at all
cli_h1.after_posts[1300714] = [FakePost(1300720, 1300714, EPOCH - 86400, "redelivered boundary")]
res_h1 = asyncio.run(bmod.sync_board(cli_h1, whs, whs.find_board_channel("bi", "1300714")))
assert cli_h1.calls == [("posts_after", "bi", 1300714, 1300720)]      # polling only — created==MIN closes the gate
_thr_h1 = whs.list_board_threads(cid_h1)
assert len(_thr_h1) == 1 and _thr_h1[0]["created_ts"] == OLD_A        # adopted from stored evidence, not an adoption-time stamp

# H2 — missing row + zero posts (the imported shape): one full fetch seeds the REAL subject + opener time; later passes poll
cid_h2 = whs.add_board_subscription("wrk", "77", "healed_watch", thread_num=77)   # row only — nothing stored
cli_h2 = SeriesClient()
cli_h2.thread_titles[77] = "Healed Thread"
cli_h2.thread_posts[77] = [FakePost(77, 77, H_OP, "true opener"), FakePost(88, 77, H_REPLY, "reply")]
err_h2 = io.StringIO()
with contextlib.redirect_stderr(err_h2):
    res_h2 = asyncio.run(bmod.sync_board(cli_h2, whs, whs.find_board_channel("wrk", "77")))
assert err_h2.getvalue() == "" and cli_h2.calls == [("thread", "wrk", 77)]        # exactly one full fetch — watermark was missing
_thr_h2 = whs.list_board_threads(cid_h2)
assert _thr_h2[0]["subject"] == "Healed Thread"                                   # .title from the response seeds the subject cache
assert _thr_h2[0]["created_ts"] == bmod._iso_utc(H_OP)                            # opener timestamp — never an adoption-time stamp
cli_h2.after_posts[77] = [FakePost(99, 77, EPOCH - 86400, "later reply")]
res_h2b = asyncio.run(bmod.sync_board(cli_h2, whs, whs.find_board_channel("wrk", "77")))
assert cli_h2.calls == [("thread", "wrk", 77), ("posts_after", "wrk", 77, 88)]    # the heal is ONE-SHOT — polling resumes at the watermark
assert res_h2b.new_posts == 1 and whs.list_board_threads(cid_h2)[0]["created_ts"] == bmod._iso_utc(H_OP)

# H3 — import-broken row (empty subject + now-ish created_ts + VALID watermark): gate fires anyway, heals once, then polls
cid_h3 = whs.add_board_subscription("bi", "4906242", "nvidia_like", thread_num=4906242)
whs.add_board_posts(cid_h3, [(4906242, 4906242, bmod._iso_utc(H_OP), "true opener"), (4906242, 4906250, bmod._iso_utc(H_REPLY), "stored reply")])
bogus_now = dt.datetime.now(dt.timezone.utc).isoformat()           # exactly what the old optimistic adoption stamped
whs.adopt_board_thread(cid_h3, 4906242, "", bogus_now)             # broken shape: '' subject + impossible OP time
assert whs.thread_first_post_date(cid_h3, 4906242) < bogus_now     # sanity: the gate has older evidence to compare against
cli_h3 = SeriesClient()   # watermark EXISTS ⇒ only the gate can force a full fetch here
cli_h3.thread_titles[4906242] = "True Subject Restored"
cli_h3.thread_posts[4906242] = [FakePost(4906242, 4906242, H_OP, "true opener"), FakePost(4906250, 4906242, H_REPLY, "stored reply")]
res_h3 = asyncio.run(bmod.sync_board(cli_h3, whs, whs.find_board_channel("bi", "4906242")))
assert cli_h3.calls == [("thread", "bi", 4906242)] and res_h3.new_posts == 0   # full fetch + re-seed; stored history deduped, not duplicated
_thr_h3 = whs.list_board_threads(cid_h3)
assert _thr_h3[0]["subject"] == "True Subject Restored" and _thr_h3[0]["created_ts"] == bmod._iso_utc(H_OP)
cli_h3.after_posts[4906242] = [FakePost(4906251, 4906242, EPOCH - 86400, "new reply")]
res_h3b = asyncio.run(bmod.sync_board(cli_h3, whs, whs.find_board_channel("bi", "4906242")))
assert cli_h3.calls == [("thread", "bi", 4906242), ("posts_after", "bi", 4906242, 4906250)] and res_h3b.new_posts == 1

# H4 — a correctly-seeded TITLE-LESS watch keeps polling forever: an empty subject alone NEVER triggers the heal
cli_h4 = SeriesClient()   # no thread_titles entry ⇒ the response carries no .title ⇒ subject seeds as ''
cli_h4.thread_posts[55] = [FakePost(55, 55, H_OP, "opener"), FakePost(60, 55, H_REPLY, "reply")]
asyncio.run(bmod.subscribe_watch(cli_h4, whs, "pr", 55, alias="titleless"))
cid_h4 = int(whs.find_board_channel("pr", "55")["id"])
_thr_h4 = whs.list_board_threads(cid_h4)
assert _thr_h4[0]["subject"] == "" and _thr_h4[0]["created_ts"] == bmod._iso_utc(H_OP)   # correct seed, empty title
cli_h4.after_posts[55] = [FakePost(61, 55, EPOCH - 86400, "later reply")]
res_h4 = asyncio.run(bmod.sync_board(cli_h4, whs, whs.find_board_channel("pr", "55")))
assert cli_h4.calls == [("thread", "pr", 55), ("posts_after", "pr", 55, 60)]   # polls only — '' never loops the gate

# H5 — death DURING a heal attempt freezes terminally like any other pass (the tolerance shape is fetch-mode-agnostic)
cid_h5 = whs.add_board_subscription("hw", "999", "doomed_heal", thread_num=999)   # row only ⇒ adoption + need_meta full fetch…
cli_h5d = SeriesClient()
cli_h5d.thread_errors[999] = Api2chHTTPError("not found", code=404)               # …and that fetch dies 404
err_h5 = io.StringIO()
with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err_h5):
    res_h5 = asyncio.run(bmod.sync_board(cli_h5d, whs, whs.find_board_channel("hw", "999")))
assert res_h5.deactivated == [999] and "watched thread #999" in err_h5.getvalue() and "gone" in err_h5.getvalue()
assert int(whs.list_board_threads(cid_h5)[0]["active"]) == 0                      # frozen — stored history digestible, zero further polls

# H6 — the live scenario end-to-end: engine add → export manifest → import into a fresh DB (identity-only) → first sync heals in place
src_p = Path("boards_heal_src.db")
dst_p = Path("boards_heal_dst.db")
wss_src = Store(src_p)
cli_h6 = SeriesClient()
cli_h6.thread_titles[3754911] = "Imported Watch Thread"
cli_h6.thread_posts[3754911] = [FakePost(3754911, 3754911, H_OP, "opener"), FakePost(3754920, 3754911, H_REPLY, "reply")]
asyncio.run(bmod.subscribe_watch(cli_h6, wss_src, "s", 3754911, alias="imported_one"))
manifest_data = wmf.build_manifest(wss_src)
wss_dst = Store(dst_p)
wmf.apply_manifest(wss_dst, manifest_data)                  # validation included — the watch entry must pass the v2 contract
_row_dst = wss_dst.find_board_channel("s", "3754911")
assert _row_dst is not None and int(_row_dst["thread_num"]) == 3754911   # identity landed…
assert len(wss_dst.board_posts(int(_row_dst["id"]))) == 0                 # …but NO posts and NO lifecycle row traveled — the broken precondition, reproduced
assert wss_dst.list_board_threads(int(_row_dst["id"])) == []
cli_h6b = SeriesClient()   # first sync on the imported store: adoption (now-stamp, no evidence yet) + full-fetch heal in ONE pass
cli_h6b.thread_titles[3754911] = "Imported Watch Thread"
cli_h6b.thread_posts[3754911] = [FakePost(3754911, 3754911, H_OP, "opener"), FakePost(3754920, 3754911, H_REPLY, "reply")]
res_h6 = asyncio.run(bmod.sync_board(cli_h6b, wss_dst, _row_dst))
assert cli_h6b.calls == [("thread", "s", 3754911)] and res_h6.new_posts == 2    # wm missing ⇒ need_meta regardless of the gate; heal rides the same fetch
_thr_dst = wss_dst.list_board_threads(int(_row_dst["id"]))
assert len(_thr_dst) == 1 and _thr_dst[0]["subject"] == "Imported Watch Thread"
assert _thr_dst[0]["created_ts"] == bmod._iso_utc(H_OP)      # true OP time — subs' "op … → last …" order can no longer invert
cli_h6b.after_posts[3754911] = [FakePost(3754921, 3754911, EPOCH - 86400, "later reply")]
res_h6b = asyncio.run(bmod.sync_board(cli_h6b, wss_dst, _row_dst))
assert cli_h6b.calls == [("thread", "s", 3754911), ("posts_after", "s", 3754911, 3754920)] and res_h6b.new_posts == 1   # stable polling afterwards

wss_src.close(); src_p.unlink()
wss_dst.close(); dst_p.unlink()
whs.close(); hp.unlink()
print("PASS watch storage/add/sync semantics: thread_num column + partial unique index (legacy-DB migration), "
      "watch-spec parsing (URL forms, mirrors, anchors ignored, clean rejections), fetch-first retryable adds "
      "under user-chosen tokens (.title/.op lifecycle seeds, is_closed freeze-at-add), engine backstops refusing "
      "stored pairs zero-network + cross-kind pair collisions rejected the same way in both directions, row identity via describe_subscription,"
      " watermark-as-is polling with boundary dedupe, terminal death-freeze "
      "with history kept + freshness stamps on no-ops, strict propagation of non-absence errors, lifecycle heal "
      "(MIN-date adoption for missing rows, one-shot response re-seed when the cached OP time cannot be true, empty subject never loops, "
      "death during a heal freezes terminally, export→import→sync reproducing and repairing the imported-watch scenario)")

# --- board namespace end-to-end through cli_mod.main (stubbed client factory) --------------------------------
Path("boardcfg.toml").write_text("""\
[paths]
db = "boards_cli.db"
session = "boards_cli.session"
out_dir = "boards_out"
credentials = "boards_creds.toml"    # absent — the board provider has no credentials; pinned so discovery stays honest
""")

# argparse guards: a BARE `tgdigest board` now prints the namespace help with rc 0 (the ergonomics
# contract — pinned end-to-end in the CLI-ergonomics section below); what must still die in argparse
# are invalid CHOICES. `channels` was REPLACED by `subscriptions`, so argparse rejects it, exit 2;
# `aliases` was REMOVED outright — its info lives in `board subscriptions`. view's old `-c` requirement
# is GONE with the kind-addressed restructure: -m/-s are two optional flags argparse can't jointly
# require, so bare `board view` parses and dies in the RUNTIME guard below (ConfigError → rc 2)
# instead of in the parser. summarize still isn't pinned here (zero-selector rejection + real runs are
# pinned end-to-end further down).
for _argv in (["board", "channels"], ["board", "aliases"]):
    try:
        with contextlib.redirect_stderr(io.StringIO()):   # usage noise captured, same as the legacy-form pins above
            cli_mod.main(_argv)
        raise AssertionError(f"board {_argv!r} must be rejected by argparse before any command runs")
    except SystemExit as exc:
        assert exc.code == 2, (_argv, exc.code)

# kind-addressed view: bare `board view` (no -m, no -s) is a CLEAN rc-2 ConfigError naming BOTH flags —
# bare `board view` dies in argparse outright now (-c is required=True), no output or DB work.
out_vn, err_vn = io.StringIO(), io.StringIO()
try:
    with contextlib.redirect_stdout(out_vn), contextlib.redirect_stderr(err_vn):
        cli_mod.main(["board", "view", "--config", "boardcfg.toml"])
    raise AssertionError("bare board view must die in argparse")
except SystemExit as exc:
    assert exc.code == 2 and out_vn.getvalue() == "" and "-c" in err_vn.getvalue(), (exc.code, err_vn.getvalue())

# board subscribe contract pins — one entity per invocation, user-chosen `-a` for new subscriptions;
# everything below dies with a clean rc-2 BEFORE any client is created (touch counter stays empty)
_sub_touches: list[int] = []
_orig_factory_sn = bmod.create_board_client
bmod.create_board_client = lambda: _sub_touches.append(1)
builtins.input = _fake_input   # v0.38: an omitted -a prompts on stdin — canned EOF reproduces a closed tty

def expect_rc2(argv, needles):
    """Run main() and assert a clean rc-2 error carrying every needle (stdout+stderr captured)."""
    out_b, err_b = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out_b), contextlib.redirect_stderr(err_b):
        rc_b = cli_mod.main([*argv, "--config", "boardcfg.toml"])
    assert rc_b == 2 and err_b.getvalue().startswith("error:"), (argv, rc_b, err_b.getvalue())
    for needle in needles:
        assert needle in err_b.getvalue(), (needle, err_b.getvalue())

expect_rc2(["board", "subscribe"], ["exactly one spec flag", "`-m BOARD/SUBJECT-FILTER`", "`-s THREAD`"])  # neither kind
expect_rc2(["board", "subscribe", "-m", "s/x thread", "-s", "s/42"], ["exactly one spec flag"])            # both at once — argparse can't enforce exclusivity of two optionals
# v0.38: a new subscription without -a PROMPTS on stdin first; with no answer (EOF) that degrades to a
# clean rc-2 naming `-a` — and the prompt still precedes the client factory, so touches stay empty. -----
_stdin_responses[:] = []
expect_rc2(["board", "subscribe", "-m", "s/GNULinux thread"], ["no alias entered", "`-a <alias>`"])        # series without a token
_stdin_responses[:] = []
expect_rc2(["board", "subscribe", "-s", "s/98"], ["no alias entered", "`-a <alias>`"])                     # watch without a token, same guarantee
expect_rc2(["board", "subscribe", "-s", "s/3754911", "-a", "Bad Token!"], ["invalid alias"])               # shape garbage (explicit -a: no prompt involved)
assert _sub_touches == [], f"validation must die before the client factory: {_sub_touches}"
bmod.create_board_client = _orig_factory_sn
builtins.input = _real_input

# `update` on an empty database: honest note, rc 0 — and provably zero network (no client is ever created)
_update_touches: list[int] = []
_orig_factory_u0 = bmod.create_board_client                          # captured locally — _orig_client_factory lands further below with the subscribe runs
bmod.create_board_client = lambda: _update_touches.append(1)
out_u0 = io.StringIO(); err_u0 = io.StringIO()
try:
    with contextlib.redirect_stdout(out_u0), contextlib.redirect_stderr(err_u0):
        rc_u0 = cli_mod.main(["board", "update", "--config", "boardcfg.toml"])
finally:
    bmod.create_board_client = _orig_factory_u0
assert rc_u0 == 0 and _update_touches == [] and err_u0.getvalue() == ""
assert "No board subscriptions stored yet — nothing to update" in out_u0.getvalue()
# `board subscriptions` on an empty database: honest note naming the add command WITH its token flag
out_ae = io.StringIO()
with contextlib.redirect_stdout(out_ae):
    rc_ae = cli_mod.main(["board", "subscriptions", "--config", "boardcfg.toml"])
assert rc_ae == 0 and "No board subscriptions stored yet" in out_ae.getvalue() and "-a <alias>" in out_ae.getvalue(), out_ae.getvalue()
Path("boards_cli.db").unlink(missing_ok=True)

# healthy add under a USER-CHOSEN token: narration + awaited client close; row visible to fresh readers
cli_e = SeriesClient()
cli_e.listing = [fake_summary(101, "GNULinux thread")]
cli_e.thread_posts[101] = [FakePost(101, 101, EPOCH, "op"), FakePost(150, 101, EPOCH, "reply")]
_orig_client_factory = bmod.create_board_client
bmod.create_board_client = lambda: cli_e
out_cli = io.StringIO(); err_cli = io.StringIO()
try:
    with contextlib.redirect_stdout(out_cli), contextlib.redirect_stderr(err_cli):
        rc_cli = cli_mod.main(["board", "subscribe", "--config", "boardcfg.toml", "-m", "s/GNULinux thread", "-a", "gnulinux"])
finally:
    bmod.create_board_client = _orig_client_factory                         # stub restored — later sections see the real factory again
assert rc_cli == 0 and cli_e.closed is True                                 # client lifecycle closes even on success (awaited in _run_board_add_async)
assert "Subscribing s/GNULinux thread ..." in out_cli.getvalue()
assert "gnulinux: adopted 1 thread(s), +2 post(s)" in out_cli.getvalue()

# rows are visible from a fresh reader (main() closed its own store inside the with-block)
rc_reader = Store(Path("boards_cli.db"))
_rc_rows = rc_reader.list_board_channels()
assert len(_rc_rows) == 1 and _rc_rows[0]["alias"] == "gnulinux" and _rc_rows[0]["post_count"] == 2
rc_reader.close()

# `board subscriptions` carries the same directory info on its header rows: alias + pair spec (+ post stats)
out_al = io.StringIO()
with contextlib.redirect_stdout(out_al):
    rc_al = cli_mod.main(["board", "subscriptions", "--config", "boardcfg.toml"])
assert rc_al == 0 and "gnulinux" in out_al.getvalue() and "s/GNULinux thread" in out_al.getvalue(), out_al.getvalue()

# re-subscribing an existing pair is a ZERO-NETWORK report: `-a` may be omitted or must match its stored token
_report_touches: list[int] = []
bmod.create_board_client = lambda: _report_touches.append(1)
out_rs, err_rs = io.StringIO(), io.StringIO()
with contextlib.redirect_stdout(out_rs), contextlib.redirect_stderr(err_rs):
    rc_rs = cli_mod.main(["board", "subscribe", "--config", "boardcfg.toml", "-m", "s/GNULinux thread"])
assert rc_rs == 0 and _report_touches == [] and "already subscribed as gnulinux" in out_rs.getvalue()
out_rs2, err_rs2 = io.StringIO(), io.StringIO()
with contextlib.redirect_stdout(out_rs2), contextlib.redirect_stderr(err_rs2):
    rc_rs2 = cli_mod.main(["board", "subscribe", "--config", "boardcfg.toml", "-m", "s/GNULinux thread", "-a", "gnulinux"])
assert rc_rs2 == 0 and _report_touches == [] and "already subscribed as gnulinux" in out_rs2.getvalue()
err_rm = io.StringIO()
with contextlib.redirect_stderr(err_rm):
    rc_rm = cli_mod.main(["board", "subscribe", "--config", "boardcfg.toml", "-m", "s/GNULinux thread", "-a", "other_token"])
assert rc_rm == 2 and "must match" in err_rm.getvalue() and _report_touches == []   # mismatched token: nothing written, no network
err_ta = io.StringIO()
with contextlib.redirect_stderr(err_ta):
    rc_ta = cli_mod.main(["board", "subscribe", "--config", "boardcfg.toml", "-m", "wrk/Oil thread", "-a", "gnulinux"])
assert rc_ta == 2 and "already taken in the board namespace" in err_ta.getvalue() \
    and "series 'gnulinux'" in err_ta.getvalue() and _report_touches == []          # holder named, zero network

# a watch add lands under its own token; re-watching reports through the kind's wording (same URL/pair forms)
cli_w2 = SeriesClient()
cli_w2.thread_titles[42] = "Watched Two"
cli_w2.thread_posts[42] = [FakePost(42, 42, EPOCH, "op of watched two")]
bmod.create_board_client = lambda: cli_w2
out_w2 = io.StringIO()
with contextlib.redirect_stdout(out_w2):
    rc_w2 = cli_mod.main(["board", "subscribe", "--config", "boardcfg.toml", "-s", "s/42", "-a", "watched_two"])
assert rc_w2 == 0 and cli_w2.closed is True and "watched_two: adopted 1 thread(s), +1 post(s)" in out_w2.getvalue()
out_rw, err_rw = io.StringIO(), io.StringIO()
_report_touches.clear()
with contextlib.redirect_stdout(out_rw), contextlib.redirect_stderr(err_rw):
    rc_rw = cli_mod.main(["board", "subscribe", "--config", "boardcfg.toml", "-s", "https://2ch.su/s/res/42.html"])
assert rc_rw == 0 and _report_touches == [] and "already watched as watched_two" in out_rw.getvalue()   # URL form reaches the same watch
# both kinds now show on `board subscriptions` — v0.49: kind markers [multi]/[single] replace [watch],
# and thread lines carry NO browser URL (pure-DB inventory; `board list` is where URLs live)
out_al2 = io.StringIO()
with contextlib.redirect_stdout(out_al2):
    rc_al2 = cli_mod.main(["board", "subscriptions", "--config", "boardcfg.toml"])
assert rc_al2 == 0 and "watched_two" in out_al2.getvalue(), out_al2.getvalue()
assert bmod.thread_url("s", 42) not in out_al2.getvalue()                  # URLs are gone from subs lines
assert any((not l.startswith("    ")) and "gnulinux" in l and "[multi]" in l for l in out_al2.getvalue().splitlines())    # series marker (v0.51: header rows lead with a [x]/[ ] state marker)
assert any((not l.startswith("    ")) and "watched_two" in l and "s/42 [single]" in l for l in out_al2.getvalue().splitlines())   # watch marker

# prompted watch add (no -a): shape garbage -> taken token re-ask naming its holder -> accepted token,
# fetch-first add stores the row exactly like an explicit `-a` would have
builtins.input = _fake_input
cli_w3 = SeriesClient()
cli_w3.thread_titles[77] = "Prompted Watch"
cli_w3.thread_posts[77] = [FakePost(77, 77, EPOCH, "op of prompted watch")]
bmod.create_board_client = lambda: cli_w3
err_pw = io.StringIO()
out_pw = io.StringIO()
try:
    _stdin_responses[:] = ["No!", "watched_two", "prompted_watch"]
    with contextlib.redirect_stdout(out_pw), contextlib.redirect_stderr(err_pw):
        rc_pw = cli_mod.main(["board", "subscribe", "--config", "boardcfg.toml", "-s", "s/77"])
finally:
    bmod.create_board_client = _orig_client_factory
    builtins.input = _real_input
assert rc_pw == 0 and cli_w3.closed is True, (rc_pw, err_pw.getvalue())
assert "prompted_watch: adopted 1 thread(s), +1 post(s)" in out_pw.getvalue(), out_pw.getvalue()
assert err_pw.getvalue().count("try again") == 2, err_pw.getvalue()                    # both rejections narrated
assert "invalid alias" in err_pw.getvalue(), err_pw.getvalue()
assert "already taken in the board namespace" in err_pw.getvalue() and "watch 'watched_two'" in err_pw.getvalue(), err_pw.getvalue()
_pw_read = Store(Path("boards_cli.db"))
assert _pw_read.board_channel_by_alias("prompted_watch") is not None                   # ...and it stored under exactly that token
_pw_read.close()

# failure path: exit 1 + ERROR line; the engine rolled storage back exactly — nothing stored, other rows untouched
cli_f = SeriesClient()
cli_f.listing_error = Api2chHTTPError("mirror unreachable", code=503)
bmod.create_board_client = lambda: cli_f
out_cli2 = io.StringIO(); err_cli2 = io.StringIO()
try:
    with contextlib.redirect_stdout(out_cli2), contextlib.redirect_stderr(err_cli2):
        rc_cli2 = cli_mod.main(["board", "subscribe", "--config", "boardcfg.toml", "-m", "wrk/Down thread", "-a", "down_thread"])
finally:
    bmod.create_board_client = _orig_client_factory
assert rc_cli2 == 1 and cli_f.closed is True                                # lifecycle closes even when the pass fails
assert "ERROR subscribing wrk/Down thread" in err_cli2.getvalue() and "nothing was stored" in err_cli2.getvalue()
verify_rb = Store(Path("boards_cli.db"))
assert verify_rb.find_board_channel("wrk", "Down thread") is None           # rollback left nothing behind — retryable
assert verify_rb.board_channel_by_alias("gnulinux") is not None and verify_rb.board_channel_by_alias("watched_two") is not None
verify_rb.close()
Path("boards_cli.db").unlink(missing_ok=True)

# cross-kind pair collisions at the CLI level: clean rc-2 in BOTH directions, zero network before any fetch
Path("boardx.toml").write_text("""\
[paths]
db = "boards_xkind.db"
session = "boards_xkind.session"
out_dir = "boards_x_out"
credentials = "boards_x_creds.toml"    # absent — board provider has no credentials; pinned so discovery stays honest
""")
cli_xk = SeriesClient()
cli_xk.thread_titles[3754911] = "Watched Thread"
cli_xk.thread_posts[3754911] = [FakePost(3754911, 3754911, EPOCH, "op")]
bmod.create_board_client = lambda: cli_xk
out_xk1 = io.StringIO()
with contextlib.redirect_stdout(out_xk1):
    rc_xk1 = cli_mod.main(["board", "subscribe", "--config", "boardx.toml", "-s", "https://2ch.su/s/res/3754911.html", "-a", "watched_one"])
assert rc_xk1 == 0 and "watched_one: adopted 1 thread(s), +1 post(s)" in out_xk1.getvalue()
_n_before = len(cli_xk.calls)
err_xk2 = io.StringIO()
with contextlib.redirect_stderr(err_xk2):
    rc_xk2 = cli_mod.main(["board", "subscribe", "--config", "boardx.toml", "-m", "s/3754911", "-a", "series_one"])
assert rc_xk2 == 2 and "held by watch 'watched_one'" in err_xk2.getvalue() and len(cli_xk.calls) == _n_before
# mirrored direction, seeded pure-DB (no network needed for the check): a SERIES owning the pair rejects the watch add too
Path("boards_xkind.db").unlink(missing_ok=True)
_xs = Store(Path("boards_xkind.db"))
_xs.add_board_subscription("s", "3754911", "digit_series")                  # series whose filter text IS the watched number
_xs.close()
err_xk3 = io.StringIO()
with contextlib.redirect_stderr(err_xk3):
    rc_xk3 = cli_mod.main(["board", "subscribe", "--config", "boardx.toml", "-s", "s/3754911", "-a", "watch_two"])
assert rc_xk3 == 2 and "held by series 'digit_series'" in err_xk3.getvalue()
Path("boardx.toml").unlink(missing_ok=True); Path("boards_xkind.db").unlink(missing_ok=True)

# namespaces are SEPARATE: a board token equal to a stored TELEGRAM one is accepted — no cross-provider reservation anymore
Path("boardtw.toml").write_text("""\
[paths]
db = "boards_twin.db"
session = "boards_twin.session"
out_dir = "boards_tw_out"
credentials = "boards_tw_creds.toml"
""")
_tw = Store(Path("boards_twin.db"))
_tw.add_channel(7001, "tgowner", "TG Owner")
_tw.set_channel_alias(7001, "shared_tok")                                   # telegram-side holder of the token
_tw.close()
cli_tw = SeriesClient()
cli_tw.listing = [fake_summary(55, "Shared thread")]
cli_tw.thread_posts[55] = [FakePost(55, 55, EPOCH, "op")]
bmod.create_board_client = lambda: cli_tw
out_tw, err_tw = io.StringIO(), io.StringIO()
try:
    with contextlib.redirect_stdout(out_tw), contextlib.redirect_stderr(err_tw):
        rc_tw = cli_mod.main(["board", "subscribe", "--config", "boardtw.toml", "-m", "s/Shared thread", "-a", "shared_tok"])
finally:
    bmod.create_board_client = _orig_client_factory
assert rc_tw == 0 and cli_tw.closed is True, (rc_tw, err_tw.getvalue())     # the telegram token does NOT reserve against boards
_tw_read = Store(Path("boards_twin.db"))
assert _tw_read.board_channel_by_alias("shared_tok") is not None            # ...and it stored under exactly that token
_tw_read.close()
Path("boardtw.toml").unlink(missing_ok=True); Path("boards_twin.db").unlink(missing_ok=True)

# --- `update` + `subscriptions` end-to-end on a seeded series -----------------------------------------
# One lifecycle churn pass through the CLI with two tracked threads carrying stored history: 701 stays
# listed (+poll at its stored watermark), 702 vanishes (frozen, zero polls, history kept digestible) and
# 901 is newly adopted via a full-thread fetch. Seeded OP times are deliberately inverted vs the thread
# numbers so every ordering pin proves "OP datetime, never thread number". boards_cli.db is unlinked
# again below before digest seeding — nothing leaks into the next section.
seed_u = Store(Path("boards_cli.db"))
uid = seed_u.add_board_subscription("s", "GNULinux thread", "upd_series")
_ts901 = dt.datetime.fromisoformat("2026-12-17T12:00:00+00:00").timestamp()   # earliest OP → leads every ordering surface
seed_u.add_board_posts(uid, [
    (702, 850, "2026-12-20T10:00:00+00:00", "old opener body"),
    (701, 800, "2026-12-19T10:00:00+00:00", "still-alive opener body"),
])
seed_u.adopt_board_thread(uid, 701, "GNULinux thread (was)", "2026-12-19T10:00:00+00:00")
seed_u.adopt_board_thread(uid, 702, "", "2026-12-20T10:00:00+00:00")   # empty cached subject → bare-number line under --all
seed_u.close()

cli_u = SeriesClient()
cli_u.listing = [fake_summary(701, "GNULinux thread (renamed)", _ts901 + 2 * 86400), fake_summary(901, "GNULinux thread", _ts901)]
cli_u.after_posts[701] = [FakePost(860, 701, EPOCH, "fresh reply")]
cli_u.thread_posts[901] = [FakePost(901, 901, _ts901, "new thread opener"), FakePost(960, 901, _ts901 + 3600, "new thread reply")]
bmod.create_board_client = lambda: cli_u
out_up = io.StringIO(); err_up = io.StringIO()
try:
    with contextlib.redirect_stdout(out_up), contextlib.redirect_stderr(err_up):
        rc_up = cli_mod.main(["board", "update", "--config", "boardcfg.toml"])
finally:
    bmod.create_board_client = _orig_client_factory
assert rc_up == 0 and err_up.getvalue() == "" and cli_u.closed is True       # lifecycle closes even on a clean pass
assert "upd_series: adopted 1 thread(s), +3 post(s), froze 1" in out_up.getvalue()   # churn narration only shows real churn
assert "Done: 1 subscription(s) updated, 0 error(s)." in out_up.getvalue()
# call shapes: one listing per pass; the listed tracked thread polls at its stored watermark AS-IS, the frozen one is never polled, the new match gets a full-thread fetch
assert [c for c in cli_u.calls if c[0] == "threads"] == [("threads", "s")]
assert ("posts_after", "s", 701, 800) in cli_u.calls
assert not any(c[0] == "posts_after" and c[2] == 702 for c in cli_u.calls)   # freeze = zero further polls
assert ("thread", "s", 901) in cli_u.calls

verify_u = Store(Path("boards_cli.db"))
_thr_u = {int(r["thread_num"]): r for r in verify_u.list_board_threads(uid)}
assert len(_thr_u) == 3 and int(_thr_u[701]["active"]) == 1 and int(_thr_u[901]["active"]) == 1 and int(_thr_u[702]["active"]) == 0
assert _thr_u[701]["subject"] == "GNULinux thread (renamed)"   # still-listed threads refresh their cached metadata
assert [int(r["thread_num"]) for r in verify_u.list_board_threads(uid)] == [901, 701, 702]   # OP time ascending; numbers deliberately inverted
assert len(verify_u.board_posts(uid)) == 5 and verify_u.board_thread_watermarks(uid) == {701: 860, 702: 850, 901: 960}
verify_u.close()

# grouped view over the churn state: sections follow OP datetime regardless of thread numbers; cached
# subjects label their section verbatim (`Thread: <subject> (#<num>)`), uncached ones fall back to bare
# `#<num>`; the frozen thread keeps its stored history visible (history stays digestible)
out_view = io.StringIO(); err_view = io.StringIO()
with contextlib.redirect_stdout(out_view), contextlib.redirect_stderr(err_view):
    rc_view = cli_mod.main(["board", "view", "-c", "upd_series", "--config", "boardcfg.toml"])
assert rc_view == 0 and err_view.getvalue() == ""
v_out = out_view.getvalue()
assert v_out.index("--- Thread: GNULinux thread (#901) ---") < v_out.index("--- Thread: GNULinux thread (renamed) (#701) ---") < v_out.index("--- #702 ---")
assert "old opener body" in v_out, "a frozen thread's history still renders — lifecycle freezes polling, not readability"

# unknown spec dies clean BEFORE any client is created — update never implicitly subscribes (rule 8)
_u2_touches: list[int] = []
bmod.create_board_client = lambda: _u2_touches.append(1)
out_unk = io.StringIO(); err_unk = io.StringIO()
try:
    with contextlib.redirect_stdout(out_unk), contextlib.redirect_stderr(err_unk):
        rc_unk = cli_mod.main(["board", "update", "-c", "no_such_series", "--config", "boardcfg.toml"])
finally:
    bmod.create_board_client = _orig_client_factory
assert rc_unk == 2 and _u2_touches == [] and "not in the database" in err_unk.getvalue()

# `subscriptions` listing: active threads only by default — one indented thread line under each alias header, OP-time order
out_sub = io.StringIO(); err_sub = io.StringIO()
with contextlib.redirect_stdout(out_sub), contextlib.redirect_stderr(err_sub):
    rc_sub = cli_mod.main(["board", "subscriptions", "--config", "boardcfg.toml"])
assert rc_sub == 0 and err_sub.getvalue() == ""
assert "upd_series" in out_sub.getvalue() and "s/GNULinux thread [multi]" in out_sub.getvalue()   # alias header row carries spec + kind marker + stats columns
assert any((not l.startswith("    ")) and "upd_series" in l and "[multi]" in l for l in out_sub.getvalue().splitlines())   # v0.49: series cells carry the [multi] kind marker (v0.51: header rows lead with a [x]/[ ] state marker)
assert "#702" not in out_sub.getvalue()                               # frozen threads stay hidden by default
assert out_sub.getvalue().index("#901") < out_sub.getvalue().index("#701")   # OP time ascending (901 opened earliest)
assert "op 2026-12-17 15:00 → last 2026-12-17 16:00 · 2 post(s)" in out_sub.getvalue()   # adopted thread: system-local OP stamp, latest-stored-post stamp, count — NO URL (v0.49)

# --all adds the frozen one with its marker; an empty cached subject renders as "—" — no duplicate token
out_suba = io.StringIO(); err_suba = io.StringIO()
with contextlib.redirect_stdout(out_suba), contextlib.redirect_stderr(err_suba):
    rc_suba = cli_mod.main(["board", "subscriptions", "--all", "--config", "boardcfg.toml"])
assert rc_suba == 0 and "#702 [inactive]" in out_suba.getvalue() and "[inactive]" in out_suba.getvalue()   # freeze marker rides right after the number
assert "https://2ch.su/s/res/702.html" not in out_suba.getvalue()                 # frozen threads carry NO URL either (v0.49)

# resume pass: the frozen thread reappears — listing MEMBERSHIP is the switch; it resumes at its stored watermark.
# Repeated specs of ONE subscription collapse into a single sync pass (dedupe).
cli_u2 = SeriesClient()
cli_u2.listing = [fake_summary(701, "GNULinux thread (renamed)", _ts901 + 2 * 86400), fake_summary(702, "GNULinux thread (back)", _ts901 - 86400), fake_summary(901, "GNULinux thread", _ts901)]
cli_u2.after_posts[702] = [FakePost(851, 702, EPOCH, "reply from the frozen thread")]
bmod.create_board_client = lambda: cli_u2
out_up2 = io.StringIO(); err_up2 = io.StringIO()
try:
    with contextlib.redirect_stdout(out_up2), contextlib.redirect_stderr(err_up2):
        rc_up2 = cli_mod.main(["board", "update", "-c", "upd_series", "-c", "upd_series", "--config", "boardcfg.toml"])
finally:
    bmod.create_board_client = _orig_client_factory
assert rc_up2 == 0 and err_up2.getvalue() == ""
assert out_up2.getvalue().count("upd_series:") == 1                    # dedupe: one pass, one narration line
assert "upd_series: adopted 0 thread(s), +1 post(s), resumed 1" in out_up2.getvalue()
assert "Done: 1 subscription(s) updated, 0 error(s)." in out_up2.getvalue()
assert ("posts_after", "s", 702, 850) in cli_u2.calls                  # resumed at the watermark frozen at, as-is

verify_u2 = Store(Path("boards_cli.db"))
_thr_r = {int(r["thread_num"]): r for r in verify_u2.list_board_threads(uid)}
assert int(_thr_r[702]["active"]) == 1 and _thr_r[702]["subject"] == "GNULinux thread (back)"   # reactivation refreshes cached metadata too
verify_u2.close()

# atomic removal through `unsub`: one unknown spec removes NOTHING at all; the valid one cascades posts AND thread rows
out_rm = io.StringIO(); err_rm = io.StringIO()
try:
    with contextlib.redirect_stdout(out_rm), contextlib.redirect_stderr(err_rm):
        rc_rm = cli_mod.main(["board", "unsub", "-c", "upd_series", "-c", "no_such_alias", "--config", "boardcfg.toml"])
finally:
    pass
assert rc_rm == 2 and "nothing removed" in err_rm.getvalue()
verify_rm = Store(Path("boards_cli.db"))
assert len(verify_rm.list_board_channels()) == 1                        # the valid spec removed nothing while its twin was unknown
verify_rm.close()

out_rm2 = io.StringIO(); err_rm2 = io.StringIO()
with contextlib.redirect_stdout(out_rm2), contextlib.redirect_stderr(err_rm2):
    rc_rm2 = cli_mod.main(["board", "unsub", "-c", "upd_series", "--config", "boardcfg.toml"])
assert rc_rm2 == 0 and err_rm2.getvalue() == "" and "Removed s/GNULinux thread [multi] (alias upd_series)" in out_rm2.getvalue()
verify_rm2 = Store(Path("boards_cli.db"))
assert verify_rm2.list_board_channels() == []                           # cascade removed the subscription…
assert len(verify_rm2.board_posts(uid)) == 0 and verify_rm2.list_board_threads(uid) == []   # …posts AND thread rows with it
verify_rm2.close()

print("PASS 2ch board fetch layer: spec parsing rejections (# is plain regex text now — no anchors), user-chosen tokens at subscribe time"
      " (slug derivation + cross-provider reservations GONE; separate-namespace pin), foreign-post attribution skip,"
      " adoption/rollover/watermark-as-is polling with boundary dedupe + lifecycle-row registration (cached subject, timestamp-driven OP time),"
      " freeze-on-vanish / resume-and-refresh-on-reappear churn (+ grouped view over the churn state), dead-thread warn-and-skip vs strict propagation,"
      " subscribe engine rollback/zero-match store + CLI contract end-to-end (one entity per invocation, `-a` optional —"
      " an omitted token prompts BEFORE the client factory with EOF degrading to rc-2 zero-touch, prompted adds re-ask on"
      " shape/collision naming the holder then store under the typed token, explicit shape/holder/mismatch rc-2s,"
      " report paths for both kinds, cross-kind pair collisions rejected in both directions, client close lifecycle);"
      " `board subscriptions` doubling as the pure-DB directory (empty-store note; kind-aware [multi]/[single] spec cells on header rows,"
      " thread lines with aligned subject column + op → last stamps and NO URLs);"
      " `update` stored-only catch-up with freeze/resume narration + spec dedupe + zero-network unknown-spec guard,"
      " `subscriptions` listing (active-only default, --all markers, OP-time thread lines) + `unsub` atomic removal cascade")

# --- reply-reference linkification units (board markdown surfaces only) -------------------------------
assert dg._md_links(">>101 ok") == ">>101 ok", "Telegram linkify never sees >> refs — shared fn untouched"
assert dg._board_md_links(">>101 ok") == ">>[#101](#101) ok"                                # 2ch reply form wraps to an anchor
assert dg._board_md_links("cf. >>104 and #103, or [#105]") == "cf. >>[#104](#104) and [#103](#103), or [#105](#105)"   # one combined pass: both token forms, zero nesting
assert dg._board_md_links(">>999") == ">>[#999](#999)", "orphan refs stay inert anchors by design (rule 9 board analog)"

# --- board view/summarize/subscriptions end-to-end through cli_mod.main -------------------------------
# Fresh board DB seeded directly so period windows are exact: MSK-local day 2026-12-15 spans
# 2026-12-14T21:00Z .. 2026-12-15T21:00Z. One rollover-shaped history — thread 7 carries #101-#103,
# thread 8 adopts mid-series with #104-#106; two file-only posts (the rule-7 board analog) sit among
# them. A post dated a year earlier proves `view` has no period gating and renders oldest-first, and
# seeds a second subscription (zero posts) for the empty-period/empty-listing branches. Posts #103/#106
# also carry 2ch reply refs (`>>` form + a bare mention side by side) so markdown-surface wrapping has
# something to pin on view -M and in the digest tail — raw everywhere else.
Path("boards_cli.db").unlink(missing_ok=True)
bstore = Store(Path("boards_cli.db"))
gnul_id = bstore.add_board_subscription("s", "GNULinux thread", "s_gnulinux_thread")
other_id = bstore.add_board_subscription("s", "Other thread", "s_other")
assert bstore.add_board_posts(gnul_id, [
    (7, 100, "2025-01-01T00:00:00+00:00", "ancient noise"),               # outside every window — view-only witness
    (7, 101, "2026-12-15T09:30:00+00:00", "post one body"),               # local 12:30 MSK
    (7, 102, "2026-12-15T09:31:00+00:00", ""),              # file-only — counted, never rendered/prompted
    (7, 103, "2026-12-15T10:00:00+00:00", "post three body\n>>101"),       # local 13:00 MSK; carries a >> reply ref
    (8, 104, "2026-12-15T14:00:00+00:00", "rollover opener"),             # local 17:00 MSK
    (8, 105, "2026-12-15T14:30:00+00:00", ""),              # file-only
    (8, 106, "2026-12-15T15:00:00+00:00", "post seven body >>104 and #103"),   # local 18:00 MSK; reply ref + mention form together
]) == 7

board_settings = load_settings("boardcfg.toml")


def board_flags(**over):
    base = {
        "today": False, "yesterday": False, "day": None, "week": None, "month": None, "range": None,
        "last_hours": None, "last_days": None, "last_weeks": None, "last_months": None,
    }
    base.update(over)
    return SimpleNamespace(**base)


def run_board(*argv):
    """One cli_mod.main invocation with stdout/stderr captured — the board-section workhorse.

    --config goes last like every existing CLI pin here; the leaf-level cfg parser shares the
    namespace, so the file is discovered identically wherever it sits."""
    out_buf, err_buf = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
        rc = cli_mod.main([*argv, "--config", "boardcfg.toml"])
    return rc, out_buf.getvalue(), err_buf.getvalue()


real_board_chat = dg._chat
real_board_factory = bmod.create_board_client
board_stub_calls: list[tuple[str, str]] = []   # (system_prompt, user_content) of every stubbed LLM call


def board_chat_stub(settings_, sys_p, user_c):
    board_stub_calls.append((sys_p, user_c))
    # cites #101 (mention linkification must survive into the body) and quotes a >> ref that must stay RAW there
    return "## Summary\n\n- stubbed board digest (#101) — see >>999 for details\n"


# ---- view: plain + markdown rendering (pure DB, never fetches) ------------------------------------
rc_v, out_v, err_v = run_board("board", "view", "-c", "s_gnulinux_thread")
assert rc_v == 0 and err_v == ""
head_v = "s_gnulinux_thread (s/GNULinux thread [multi]) — 5 post(s), oldest first · 2 file-only skipped"
assert out_v.splitlines()[0] == head_v, out_v.splitlines()[0]
# Thread-grouped view: one section per numbered thread ordered by OP datetime (the backfilled registry
# time puts the 2025-era witness's thread first), each chronological inside. This seed caches no
# subjects, so labels fall back to bare numbers — and file-only posts never open empty sections.
assert out_v.index("[#100 |") < out_v.index("[#101 |") < out_v.index("[#104 |")
assert "--- #7 ---" in out_v and "--- #8 ---" in out_v                           # exactly the two thread separators
assert out_v.index("--- #7 ---") < out_v.index("[#100 |") and out_v.index("[#103") < out_v.index("--- #8 ---") < out_v.index("[#104 |")
# Plain entries are `[#id | local ts]` — exactly two segments, never an author (2ch has no reliable one).
assert "[#100 | 2025-01-01 03:00]" in out_v and "[#101 | 2026-12-15 12:30]" in out_v
assert "post one body\n\n[#103" in out_v, "blank line between posts; file-only #102 silently absent from the flow"
assert "unknown(" not in out_v and " → #" not in out_v
assert "post three body\n>>101" in out_v, "plain view keeps reply refs raw — link syntax is markdown-surface only"

rc_vm, out_vm, err_vm = run_board("board", "view", "-c", "s_gnulinux_thread", "-M")
assert rc_vm == 0 and err_vm == ""
assert out_vm.splitlines()[0] == "# " + head_v
assert out_vm.count("### ") == 5                       # text posts only; no ### 102 / ### 105 headings
assert out_vm.count("## #7") == 1 and out_vm.count("## #8") == 1   # thread sections as H2 headings, same OP order as plain
assert out_vm.index("## #7") < out_vm.index("## #8")
assert "*2026-12-15 12:30*" in out_vm and "*2026-12-15 18:00*" in out_vm   # italic stamps, system-local, date-only (no author)
assert "### 100" in out_vm                            # the year-old witness still renders
assert ">>[#101](#101)" in out_vm, "-M wraps 2ch reply refs as anchors"                       # post three body's >>101
assert "post seven body >>[#104](#104) and [#103](#103)" in out_vm   # both token forms linkified in one pass — no nesting

# Zero-post subscription hits its own honest note; unknown spec is a clean exit-2 before any output.
rc_ve, out_ve, _ = run_board("board", "view", "-c", "s_other")
assert rc_ve == 0 and "s_other (s/Other thread [multi]) — no posts stored" in out_ve
rc_vu, out_vu, err_vu = run_board("board", "view", "-c", "ghost")
assert rc_vu == 2 and out_vu == "" and "no such stored board subscription(s)" in err_vu
# time selectors filter stored rows (pure DB): --day shows only that day's posts
rc_vd, out_vd, _ = run_board("board", "view", "-c", "s_gnulinux_thread", "--day", "2026-12-15")
assert rc_vd == 0 and "4 post(s)" in out_vd and "post one body" in out_vd, out_vd
rc_vd2, out_vd2, _ = run_board("board", "view", "-c", "s_gnulinux_thread", "--day", "2026-12-14")
assert rc_vd2 == 0 and "no posts in the selected period" in out_vd2, out_vd2
rc_vd3, _, err_vd3 = run_board("board", "view", "-c", "s_gnulinux_thread", "--day", "2026-12-15", "--yesterday")
assert rc_vd3 == 2 and "exactly one" in err_vd3, (rc_vd3, err_vd3)  # two selectors -> PeriodError

# alias/<thread_num> shows only that thread: thread 7 posts 101-103, thread 8 posts 104-106
rc_vt, out_vt, _ = run_board("board", "view", "-c", "s_gnulinux_thread/7")
assert rc_vt == 0 and "post one body" in out_vt and "post four body" not in out_vt, out_vt
assert "thread #7" in out_vt.splitlines()[0], out_vt.splitlines()[0]
rc_vt2, out_vt2, _ = run_board("board", "view", "-c", "s_gnulinux_thread/999")
assert rc_vt2 == 0 and "no posts stored" in out_vt2, out_vt2  # unvalidated num: empty scope prints a note

# pair syntax no longer addresses series on this leaf: -m with a BOARD/SUBJECT-FILTER shape is guidance, not resolution
rc_vg, out_vg, err_vg = run_board("board", "view", "-c", "s/#101 thread")
assert rc_vg == 2 and "#101" not in (out_vg or "") and "stored alias" in err_vg
# unified -c: a series alias resolves directly (no kind flags); alias/<num> scopes to one thread
rc_vk, out_vk, err_vk = run_board("board", "view", "-c", "s_gnulinux_thread/8")
assert rc_vk == 0 and "rollover opener" in out_vk and "post one body" not in out_vk, out_vk

# ---- summarize: stubbed LLM + fake api2ch client; every scenario restores both in the finally ------
try:
    dg._chat = board_chat_stub

    # --- happy path: one catch-up for the selection, exactly one LLM pass, file contract pinned -----
    day_pe = resolve_periods(board_flags(day="2026-12-15"))[0]
    daily_path = dg.board_output_path(board_settings, "s_gnulinux_thread", day_pe)
    assert daily_path.name == "board_2ch_s_gnulinux_thread_2026-12-15.md" and daily_path.parent.name == "2026-12-15"

    # Source-segment contract: the default is '2ch' (every stored row today), but an explicit source
    # flows into both forms verbatim — that's how a future imageboard's files will read. Per rule 9's
    # precedent, a file under the PRE-segment name lingers untouched while regeneration writes alongside.
    assert dg.board_output_path(board_settings, "x", day_pe).name == "board_2ch_x_2026-12-15.md"
    assert dg.board_output_path(board_settings, "x", day_pe, source="4chan").name == "board_4chan_x_2026-12-15.md"
    legacy_day = daily_path.parent / ("board_s_gnulinux_thread_" + day_pe.label + ".md")
    legacy_day.parent.mkdir(parents=True, exist_ok=True)   # the writer's mkdir hasn't run yet at this point
    legacy_day.write_text("legacy pre-source-segment artifact", encoding="utf-8")

    cli_s1 = SeriesClient()   # empty listing + no after_posts → sync adopts/polls nothing, stamps freshness
    bmod.create_board_client = lambda: cli_s1
    rc_s1, out_s1, err_s1 = run_board("board", "summarize", "-c", "s_gnulinux_thread", "--day", "2026-12-15")
    assert rc_s1 == 0 and err_s1 == ""
    assert out_s1.startswith("Period: Tue 2026-12-15\n"), out_s1.splitlines()[0]      # shared opener, day description form
    assert "Catching up 1 subscription(s) from the board before summarizing ..." in out_s1
    assert "s_gnulinux_thread: adopted 0 thread(s), +0 post(s)" in out_s1             # subscribe-uniform narration
    assert "[s_gnulinux_thread] 4 text post(s) — generating digest ..." in out_s1     # file-only posts filtered before the count
    assert f"[s_gnulinux_thread] digest written to {daily_path}" in out_s1
    assert daily_path.exists() and cli_s1.closed is True                              # client lifecycle closes even on success

    assert legacy_day.read_text(encoding="utf-8") == "legacy pre-source-segment artifact"   # gate never recognizes pre-segment names — they linger untouched (rule 9)
    assert len(board_stub_calls) == 1, "exactly one LLM pass per scope per period"
    sys_p1, user_p1 = board_stub_calls[0]
    # System prompt pins — nameless-conversation rules, the keep-threads-distinct rule for grouped
    # sections, and the auto-language directive's series subject.
    assert "2ch does not expose reliable authorship" in sys_p1 and "ONE continuing conversation" in sys_p1
    assert "never merge exchanges from two different threads" in sys_p1, "grouped runs carry the thread-distinctness rule"
    assert "thread series' dominant language" in sys_p1, "auto language rule references the thread series"
    # User content pins — the same per-thread grouping `board view` prints (bare labels on this
    # subject-less seed), alias header, two-segment post lines with local stamps, no author anywhere.
    assert user_p1.startswith("Context (posts before the window"), "pre-window context leads the prompt"
    assert "ancient noise" in user_p1 and user_p1.index("ancient noise") < user_p1.index("Thread series: s_gnulinux_thread"), \
        "the only pre-window post reaches the prompt as context, before the main header"
    assert "Thread series: s_gnulinux_thread\nPosts (4), grouped by thread — sections below, each chronological:\n\n" in user_p1
    assert "--- #7 ---" in user_p1 and user_p1.index("[#101") < user_p1.index("--- #8 ---")   # OP-ordered sections
    assert "[#101 | 2026-12-15 12:30]" in user_p1 and "[#106 | 2026-12-15 18:00]" in user_p1
    assert "post three body\n>>101" in user_p1, "prompt keeps reply refs raw — no link syntax anywhere in it"
    assert '"type": "file"' not in user_p1 and " | unknown(" not in user_p1

    content_s1 = daily_path.read_text(encoding="utf-8")
    assert "# s_gnulinux_thread — digest" in content_s1
    assert "- Board series: 2ch /s/ · threads matching `GNULinux thread` (all matching numbered threads, roll-overs included)" in content_s1
    assert "- Posts in period: 6 (post ids 101–106), skipped 2 without text" in content_s1   # en-dash range; file-only counted
    assert ", 1 context post(s) before window" in content_s1, "header annotates the context used"
    assert "- Threads in period: 2\n" in content_s1                            # both seeded threads represented inside the window
    assert f"- Period: {day_pe.description} · times shown in" in content_s1
    assert "[#101](#101)" in content_s1, "stubbed citation linkified to its own tail anchor (rule 9 board analog)"
    assert ">>[#101](#101)" in content_s1, "digest tail wraps the seeded reply ref (post three body's block lives under ## Posts)"
    assert "see >>999" in content_s1 and ">>[#999]" not in content_s1, "summary body keeps >> refs raw — wrapping is tails/-M only"
    assert "## Posts (4)" in content_s1 and content_s1.count("### ") == 4               # always-appended tail; headings only for text posts
    assert content_s1.index("## #7") < content_s1.index("## #8")                           # grouped tail mirrors the prompt/view section order
    assert "*2026-12-15 12:30*" in content_s1 and "*2026-12-15 18:00*" in content_s1
    assert "ancient noise" not in content_s1 and "unknown(" not in content_s1
    assert "Done: 1 digest(s) written, 0 error(s)." in out_s1          # Done line follows the per-scope write lines

    # --- zero-post subscription: synced (file absent → queued), then an honest empty-period skip ----
    cli_s2 = SeriesClient()
    bmod.create_board_client = lambda: cli_s2
    rc_s2, out_s2, err_s2 = run_board("board", "summarize", "-c", "s_other", "--day", "2026-12-15")
    assert rc_s2 == 0 and err_s2 == ""
    assert "[s_other] no posts in period (Tue 2026-12-15)" in out_s2
    assert not dg.board_output_path(board_settings, "s_other", day_pe).exists()
    assert len(board_stub_calls) == 1, "empty period never reaches the LLM"
    assert cli_s2.closed is True
    assert "Done: 0 digest(s) written, 0 error(s)." in out_s2

    # --- skip gate: every selected day's file exists → no factory touch at all, file untouched -----
    before_gate = daily_path.read_text(encoding="utf-8")
    gate_client = SeriesClient()
    bmod.create_board_client = lambda: gate_client
    rc_s3, out_s3, err_s3 = run_board("board", "summarize", "-c", "s_gnulinux_thread", "--day", "2026-12-15")
    assert rc_s3 == 0 and err_s3 == ""
    assert gate_client.calls == [], "fully-skipped run never touches the board client factory"
    assert len(board_stub_calls) == 1, "skipped scope makes no LLM call"
    assert f"[s_gnulinux_thread] {daily_path} exists — skipping (-f to regenerate)" in out_s3
    assert daily_path.read_text(encoding="utf-8") == before_gate, "existing digest is a user artifact — untouched"
    assert "Done: 0 digest(s) written, 1 skipped (digest exists), 0 error(s)." in out_s3

    # --- -f regenerates despite the existing file ---------------------------------------------------
    cli_s4 = SeriesClient()
    bmod.create_board_client = lambda: cli_s4
    rc_s4, out_s4, _ = run_board("board", "summarize", "-c", "s_gnulinux_thread", "--day", "2026-12-15", "-f")
    assert rc_s4 == 0 and len(board_stub_calls) == 2 and daily_path.exists() and cli_s4.closed is True
    assert "Done: 1 digest(s) written, 0 error(s)." in out_s4

    # --- --stdout: full digest on stdout, narration on stderr, file still written -------------------
    cli_s5 = SeriesClient()
    bmod.create_board_client = lambda: cli_s5
    rc_s5, out_s5, err_s5 = run_board("board", "summarize", "-c", "s_gnulinux_thread", "--day", "2026-12-15", "-f", "--stdout")
    assert rc_s5 == 0 and "# s_gnulinux_thread — digest" in out_s5 and "## Posts" in out_s5, out_s5
    assert "Done:" not in out_s5 and "Done: 1 digest(s) written and printed, 0 error(s)." in err_s5, err_s5
    assert "generating digest" in err_s5 and "generating digest" not in out_s5
    assert "adopted" in err_s5 and "adopted" not in out_s5, \
        f"sync result lines must move to stderr in --stdout mode: {out_s5!r}"

    # --- --no-file implies --stdout: prints, existing file untouched (no -f needed) ----------------
    before_nf = daily_path.read_text(encoding="utf-8")
    cli_s6 = SeriesClient()
    bmod.create_board_client = lambda: cli_s6
    rc_s6, out_s6, err_s6 = run_board("board", "summarize", "-c", "s_gnulinux_thread", "--day", "2026-12-15", "--no-file")
    assert rc_s6 == 0 and "# s_gnulinux_thread — digest" in out_s6, out_s6
    assert "Done: 1 digest(s) printed, 0 error(s)." in err_s6, err_s6
    assert daily_path.read_text(encoding="utf-8") == before_nf, "--no-file must not touch the file"

    # --- --tts: spoken prose on stdout only — no header, no ## Posts tail, no file written ----------
    before_tts = daily_path.read_text(encoding="utf-8")
    cli_s7 = SeriesClient()
    bmod.create_board_client = lambda: cli_s7
    rc_s7, out_s7, err_s7 = run_board("board", "summarize", "-c", "s_gnulinux_thread", "--day", "2026-12-15", "--tts")
    assert rc_s7 == 0 and "# s_gnulinux_thread — digest" not in out_s7 and "## Posts" not in out_s7, out_s7
    assert "plain prose paragraphs only" in board_stub_calls[-1][0] and "Do NOT cite" in board_stub_calls[-1][0]
    assert "Done: 1 digest(s) printed, 0 error(s)." in err_s7, err_s7
    assert daily_path.read_text(encoding="utf-8") == before_tts, "--tts implies --no-file: the file must be untouched"

    # --- --last-hours (board): rolling window writes under out/last-<N>h/ -------------------------
    cli_s8 = SeriesClient()
    bmod.create_board_client = lambda: cli_s8
    hour_path = dg.board_output_path(board_settings, "s_gnulinux_thread",
                                     resolve_periods(board_flags(last_hours=720))[0])
    rc_s8, out_s8, _ = run_board("board", "summarize", "-c", "s_gnulinux_thread", "--last-hours", "720")
    assert rc_s8 == 0 and hour_path.name == "board_2ch_s_gnulinux_thread_last-720h.md" and hour_path.is_file(), out_s8
    assert "last 720 hours" in out_s8, out_s8

    # --- unknown spec never auto-subscribes: ERROR + exit 1; the known scope's file exists → gate skips it ----
    factory_touches: list[int] = []
    bmod.create_board_client = lambda: factory_touches.append(1)
    rc_s5, out_s5, err_s5 = run_board("board", "summarize", "-c", "s_gnulinux_thread", "-c", "ghost", "--day", "2026-12-15")
    assert rc_s5 == 1 and factory_touches == [], f"unknown spec: zero network work anywhere in the run (rc={rc_s5}, touches={factory_touches})"
    assert len(board_stub_calls) == 6
    assert any("not a stored board subscription — skipping" in l for l in err_s5.splitlines())
    assert "Done: 0 digest(s) written, 1 skipped (digest exists), 1 error(s)." in out_s5

    # --- un-syncable subscription: ERROR line, exit 1, nothing digested from stale data -------------
    daily_path.unlink()   # drop the artifact so the run must catch up again instead of skipping
    boom_client = SeriesClient()
    boom_client.listing_error = Api2chHTTPError("mirror unreachable", code=503)
    bmod.create_board_client = lambda: boom_client
    rc_s6, out_s6, err_s6 = run_board("board", "summarize", "-c", "s_gnulinux_thread", "--day", "2026-12-15")
    assert rc_s6 == 1 and boom_client.closed is True            # lifecycle closes even when the pass fails
    assert any("ERROR syncing s/GNULinux thread (s_gnulinux_thread)" in l for l in err_s6.splitlines())
    assert any("needs a board sync before summarizing but it failed" in l for l in err_s6.splitlines())
    assert len(board_stub_calls) == 6, "failed sync: no LLM call"
    assert not daily_path.exists() and "Done: 0 digest(s) written, 1 error(s)." in out_s6

    # --- multi-day selection: ONE catch-up for the whole window, only the missing day digested ------
    # Model "Dec 15 was digested by an earlier run": put its artifact back (contents irrelevant —
    # the gate only checks existence), leaving Dec 14 missing so this run syncs once and digests one.
    daily_path.parent.mkdir(parents=True, exist_ok=True)
    daily_path.write_text("stale artifact — the skip gate only checks existence", encoding="utf-8")
    bstore.add_board_posts(gnul_id, [(7, 107, "2026-12-14T20:59:00+00:00", "day-before body")])  # local 23:59 Dec 14
    cli_s7 = SeriesClient()
    bmod.create_board_client = lambda: cli_s7
    rc_m, out_m, err_m = run_board("board", "summarize", "-c", "s_gnulinux_thread", "--range", "2026-12-14", "2026-12-15")
    assert rc_m == 0 and err_m == ""
    assert out_m.startswith("Periods: 2 selected day(s): 2026-12-14 – 2026-12-15\n")     # shared multi-period opener (en-dash)
    sync_lines = [l for l in out_m.splitlines() if "adopted" in l]
    assert len(sync_lines) == 1, f"exactly one catch-up narration line for the whole selection: {sync_lines}"
    day_before_path = dg.board_output_path(board_settings, "s_gnulinux_thread", resolve_periods(board_flags(day="2026-12-14"))[0])
    assert day_before_path.exists() and f"[s_gnulinux_thread] {daily_path} exists — skipping" in out_m
    assert len(board_stub_calls) == 7, "only the missing day gets a digest pass"
    sys_p7, user_p7 = board_stub_calls[6]
    assert "--- #7 ---" in user_p7 and "[#107 | 2026-12-14 23:59]" in user_p7 and "post one body" not in user_p7   # grouped shape + window boundaries hold (half-open)
    day_before_content = day_before_path.read_text(encoding="utf-8")
    assert "day-before body" in day_before_content and "- Posts in period: 1 (post ids 107–107)" in day_before_content
    assert "- Threads in period: 1\n" in day_before_content                    # single-thread window counts honestly
    assert cli_s7.closed is True
    assert "Done: 1 digest(s) written, 1 skipped (digest exists), 0 error(s)." in out_m

    # --- zero time selectors: clean exit-2 before any network/LLM work (shared selector contract) ----
    rc_z, _, err_z = run_board("board", "summarize")
    assert rc_z == 2 and err_z.startswith("error:")

finally:
    dg._chat = real_board_chat                                 # stub restored — later sections see the real call path again
    bmod.create_board_client = real_board_factory              # same for the client factory, every time

# ---- subscriptions listing + unsub removal -----------------------------------------------------------------
rc_c, out_c, err_c = run_board("board", "subscriptions")
assert rc_c == 0 and err_c == ""
c_lines = out_c.splitlines()
header_idx = next(i for i, l in enumerate(c_lines) if l.startswith("ALIAS"))
alias_rows = [l for l in c_lines[header_idx + 1:] if l.strip() and not l.startswith("    ")]
assert len(alias_rows) == 2                                     # both subscriptions listed (one header row each)
assert any("s_gnulinux_thread" in l and "GNULinux thread" in l for l in alias_rows)   # v0.51: header rows lead with a [x]/[ ] state marker inside the ALIAS cell
assert any("s_other" in l for l in alias_rows)
# every catch-up above ran against an EMPTY listing — threads 7/8 vanished from it, so the lifecycle froze them:
# the default view hides frozen threads entirely (no active threads under either subscription)
assert "(no active threads)" in out_c and "#7" not in out_c and "[inactive]" not in out_c

rc_call, out_call, _ = run_board("board", "subscriptions", "--all")
assert rc_call == 0 and "[inactive]" in out_call
# frozen threads surface with their marker, OP-time order (thread numbers deliberately inverted vs OP dates),
# empty cached subjects render as "—" — no duplicate token anywhere; NO URLs on thread lines (v0.49)
assert "#7 [inactive]  —  op 2025-01-01 03:00 → last 2026-12-15 13:00 · 5 post(s)" in out_call   # thread 7 carries posts 100–103 + the day-before witness 107; latest stored post is #103
assert "#8 [inactive]  —  op 2026-12-15 17:00 → last 2026-12-15 18:00 · 3 post(s)" in out_call   # system-local stamps; file-only posts count as stored
assert "https://2ch.su/s/res/7.html" not in out_call and "https://2ch.su/s/res/8.html" not in out_call
assert out_call.index("#7") < out_call.index("#8")

# One unknown spec among a known one: nothing is removed at all (atomicity, board analog of rule 12).
rc_r0, _, err_r0 = run_board("board", "unsub", "-c", "s_gnulinux_thread", "-c", "ghost")
assert rc_r0 == 2 and bstore.find_board_channel("s", "GNULinux thread") is not None

rc_r1, out_r1, _ = run_board("board", "unsub", "-c", "s_other")
assert rc_r1 == 0 and "Removed s/Other thread [multi] (alias s_other) — 0 post(s)" in out_r1
assert bstore.find_board_channel("s", "Other thread") is None

# Removing one subscription cascades only ITS posts; digests in out/ are user artifacts, never touched.
assert len(bstore.board_posts(gnul_id)) == 8                   # the GNULinux history survives untouched
for artifact in (daily_path, day_before_path):
    assert artifact.exists(), "written digests survive subscription removal"

# Last subscription out → thread rows cascade with it too; the empty-state listing branch still works.
rc_r2, _, _ = run_board("board", "unsub", "-c", "s_gnulinux_thread")
assert rc_r2 == 0 and bstore.find_board_channel("s", "GNULinux thread") is None
assert bstore.list_board_threads(gnul_id) == []                # lifecycle rows cascade (FK ON DELETE CASCADE)
rc_c_empty, out_c_empty, _ = run_board("board", "subscriptions")
assert rc_c_empty == 0 and "No board subscriptions stored yet" in out_c_empty

print("PASS board view/summarize end-to-end: thread-grouped plain/-M rendering (OP-datetime section order regardless of thread numbers, bare-number labels on subject-less seeds, frozen history visible, file-only skipped+counted, two-segment no-author entries, italic local stamps, `>>` reply-ref anchors on -M/tails only — raw in plain view/prompt/summary body), single-pass digest with catch-up-once-for-whole-selection + prompt/system/header/tail pins (grouped sections, threads-in-period stat),"
      " skip-gate zero-network pins, -f regeneration, unknown-spec leniency (ERROR + exit 1, never auto-subscribed), un-syncable ERROR path,"
      " empty-period honest skip, --range multi-day selection, subscriptions listing (--all markers, OP-time thread lines) +"
      " `unsub` removal with posts/thread-row cascade honesty and artifact survival")

bstore.close()
Path("boards_cli.db").unlink(missing_ok=True)

# --- watch digest end-to-end: alias-addressed spec, watermark catch-up, the watch header variant ----
# Fresh DB with ONE watch subscription (sentinel pair + thread_num), seeded directly so windows are exact.
wdb = Path("boards_cli.db")
wstore = Store(wdb)
watch_id = wstore.add_board_subscription("s", "424242", "s_424242", thread_num=424242)
assert wstore.add_board_posts(watch_id, [
    (424242, 501, "2026-12-15T09:30:00+00:00", "watched opener"),        # local 12:30 MSK — inside the day window
    (424242, 502, "2026-12-15T12:00:00+00:00", ""),        # file-only — counted in headers, never prompted
]) == 2
wstore.adopt_board_thread(watch_id, 424242, "Watched thread subject", "2026-12-15T09:30:00+00:00")

# view over the watch is pure DB — alias-addressed like every other surface; alias/<own num> works too
rc_wv, out_wv, err_wv = run_board("board", "view", "-c", "s_424242")
assert rc_wv == 0 and err_wv == "" and out_wv.splitlines()[0].startswith("s_424242 (s/424242 [single])")   # kind-aware header: the sentinel spec carries the [single] marker
assert "watched opener" in out_wv and "Watched thread subject (#424242)" in out_wv
rc_wv2, out_wv2, _ = run_board("board", "view", "-c", "s_424242/424242")
assert rc_wv2 == 0 and "Watched thread subject (#424242)" in out_wv2, out_wv2
# pair/URL forms are subscribe-time only now: -c rejects them, exit 2, no output
rc_bp, out_bp, err_bp = run_board("board", "view", "-c", "s/424242")   # reads as alias "s" + num -> unknown alias
assert rc_bp == 2 and out_bp == "" and "no such stored board subscription" in err_bp, (rc_bp, err_bp)
rc_bp2, out_bp2, err_bp2 = run_board("board", "view", "-c", "https://2ch.su/s/res/424242.html#post501")
assert rc_bp2 == 2 and out_bp2 == "" and "stored alias" in err_bp2, (rc_bp2, err_bp2)
# alias/<wrong num> on a watch is a strict error (its thread number is fixed), exit 2, no output
rc_wk, out_wk, err_wk = run_board("board", "view", "-c", "s_424242/999")
assert rc_wk == 2 and out_wk == "" and "single-thread watch" in err_wk

# summarize: catch-up polls the watermark AS-IS (one redelivered boundary + one new post), then one LLM pass;
# the header carries the watch variant line instead of the regex-filter series line, and the filename falls
# straight out of the alias contract — <alias>_<period>.md under out/<label>/, no special casing anywhere.
cli_watch = SeriesClient()
WT = int(dt.datetime(2026, 12, 15, 12, 0, tzinfo=dt.timezone.utc).timestamp())   # epoch ints — _post_items' contract (like every other fake here)
cli_watch.after_posts[424242] = [
    FakePost(501, 424242, WT - 9000, "redelivered boundary post"),   # inclusive cursor — dedupes on insert
    FakePost(520, 424242, WT, "watched reply"),                       # genuinely new
]
bmod.create_board_client = lambda: cli_watch
dg._chat = board_chat_stub
n_stub_before = len(board_stub_calls)
try:
    rc_wd, out_wd, err_wd = run_board("board", "summarize", "-c", "s_424242", "--day", "2026-12-15")
finally:
    dg._chat = real_board_chat
    bmod.create_board_client = real_board_factory

assert rc_wd == 0 and err_wd == "" and cli_watch.closed is True
assert cli_watch.calls == [("posts_after", "s", 424242, 502)]                # watermark-as-is poll (MAX post_num — file-only counts); ZERO listing calls — watches never reconcile
assert "s_424242: adopted 0 thread(s), +1 post(s)" in out_wd                # catch-up narration uniform with series (nothing new to adopt; boundary deduped)
watch_path = dg.board_output_path(board_settings, "s_424242", resolve_periods(board_flags(day="2026-12-15"))[0])
assert watch_path.name == "board_2ch_s_424242_2026-12-15.md" and watch_path.parent.name == "2026-12-15"   # the rule-9 contract, verbatim for watches
assert f"[s_424242] digest written to {watch_path}" in out_wd
assert len(board_stub_calls) == n_stub_before + 1                            # exactly one LLM pass

wcontent = watch_path.read_text(encoding="utf-8")
assert "- Board thread: watched 2ch /s/424242 (single-thread subscription; full history in period below)" in wcontent   # the watch header variant
assert "- Board series:" not in wcontent                                      # ...replaces, never complements, the regex-filter line
assert "- Posts in period: 3 (post ids 501–520), skipped 1 without text" in wcontent   # file-only counted; boundary post deduped by the UNIQUE backstop
assert "watched reply" in wcontent and "## Posts (2)" in wcontent             # new post stored AND rendered in the tail

# The skip gate + -f contract holds for watches exactly like series (fixed filename = same artifact).
gate_touches: list[int] = []
bmod.create_board_client = lambda: gate_touches.append(1)
try:
    rc_wg, out_wg, _ = run_board("board", "summarize", "-c", "s_424242", "--day", "2026-12-15")
finally:
    bmod.create_board_client = real_board_factory
assert rc_wg == 0 and gate_touches == [] and len(board_stub_calls) == n_stub_before + 1   # existing file → zero network, zero LLM
assert f"[s_424242] {watch_path} exists — skipping (-f to regenerate)" in out_wg

# uniform participation: the subscriptions listing shows the watch like any subscription — alias row +
# indented thread line from the lifecycle registry seeded at add time; NO URL on either (v0.49)
rc_wsl, out_wsl, err_wsl = run_board("board", "subscriptions")
assert rc_wsl == 0 and err_wsl == ""
assert any((not l.startswith("    ")) and "s_424242" in l and "s/424242 [single]" in l for l in out_wsl.splitlines())   # alias header row — kind-aware spec cell (v0.51: leads with a state marker)
assert "#424242" in out_wsl and "https://2ch.su/s/res/424242.html" not in out_wsl      # thread line present, NO URL (v0.49)
assert "[inactive]" not in out_wsl                                                        # alive watch — no marker

# unsub covers watches identically (`-s`): posts AND lifecycle rows cascade; the written digest is a
# user artifact and survives (rule 12's board flavor).
rc_wr, out_wr, err_wr = run_board("board", "unsub", "-c", "s_424242")
assert rc_wr == 0 and err_wr == "" and watch_path.exists()      # removal never touches written artifacts
wstore.close()
_probe = Store(wdb)                                             # fresh reader: the watch row is gone, cascade included
assert _probe.find_board_channel("s", "424242") is None         # sentinel pair no longer resolves
_probe.close()
_casc = sqlite3.connect(wdb)
assert _casc.execute("SELECT COUNT(*) FROM board_threads").fetchone()[0] == 0   # lifecycle rows cascaded with the subscription
assert _casc.execute("SELECT COUNT(*) FROM board_posts").fetchone()[0] == 0     # posts too — FK ON DELETE CASCADE
_casc.close()
wdb.unlink(missing_ok=True); watch_path.unlink(missing_ok=True)
print("PASS watch digest end-to-end: alias-addressed view/summarize over a watch row, watermark-as-is catch-up with zero listing work,"
      " the `Board thread:` header variant replacing the series line, <alias>_<period>.md filename contract verbatim, file-only counting,"
      " skip-gate/-f parity with series, subscriptions listing + `unsub` removal (posts/lifecycle cascade, digest artifact survives)")

# --- board list: live discovery listing — fake client, zero network ---------------------------------
# Oldest OP first regardless of thread numbers (the namespace-wide ordering key); listings repeat
# entries (deduped by num, first occurrence kept); stamps render system-local; subs-shaped thread lines, no URLs.
lc = SeriesClient()
lc.listing = [
    fake_summary(101, "younger thread", ts=EPOCH + 86400, posts_count=7),               # newer OP — sorts SECOND despite the smaller num
    fake_summary(500, "older thread", ts=EPOCH, posts_count=3, lasthit=EPOCH + 3600),   # older OP → first row; EPOCH = 2026-01-01T00:00Z → MSK 03:00
    fake_summary(101, "repeat entry", ts=EPOCH + 86400, posts_count=99),                # listings repeat — dedupe keeps the first-seen summary
]
bmod.create_board_client = lambda: lc
try:
    rc_l, out_l, err_l = run_board("board", "list", "s")
finally:
    bmod.create_board_client = real_board_factory
assert rc_l == 0 and err_l == ""
assert out_l.splitlines()[0] == "Board s — 2 thread(s), oldest OP first"
line_old = next(l for l in out_l.splitlines() if "older thread" in l)
line_new = next(l for l in out_l.splitlines() if "younger thread" in l)
assert out_l.index("older thread") < out_l.index("younger thread"), "OP-datetime order beats thread numbers (500 before 101)"
assert line_old.startswith("    #500") and "op 2026-01-01 03:00 → last 2026-01-01 04:00 · 3 post(s)" in line_old, line_old
assert line_new.startswith("    #101") and "op 2026-01-02 03:00" in line_new and "· 7 post(s)" in line_new, line_new
assert "https://" not in out_l and "URL" not in out_l, "board list carries no URLs anymore"
assert "repeat" not in out_l, "duplicate listing entries dedupe by thread num"
assert lc.calls == [("threads", "s")] and lc.closed is True             # exactly one listing call; lifecycle closes

# Empty listing → honest note instead of a bare header.
lc_empty = SeriesClient()
bmod.create_board_client = lambda: lc_empty
try:
    rc_le, out_le, err_le = run_board("board", "list", "wrk")
finally:
    bmod.create_board_client = real_board_factory
assert rc_le == 0 and err_le == "" and "Board wrk: no threads listed" in out_le and lc_empty.closed is True

# Bad/missing positional board code dies clean BEFORE any network work (validate-then-fetch contract).
_list_touches: list[int] = []
bmod.create_board_client = lambda: _list_touches.append(1)
try:
    rc_lb, _, err_lb = run_board("board", "list", "S/123")   # pair syntax is not a board code
finally:
    bmod.create_board_client = real_board_factory
assert rc_lb == 2 and _list_touches == [] and "invalid board code" in err_lb
try:
    with contextlib.redirect_stderr(io.StringIO()):                     # usage noise captured, same as the legacy-form pins above
        cli_mod.main(["board", "list", "--config", "boardcfg.toml"])    # positional code required → argparse exit 2
    raise AssertionError("board list without a positional code must be rejected by argparse")
except SystemExit as exc:
    assert exc.code == 2

# Mirror failure at listing time surfaces clean (rule 10), never a traceback — and still closes the client.
lc_err = SeriesClient()
lc_err.listing_error = Api2chHTTPError("mirror unreachable", code=500)
bmod.create_board_client = lambda: lc_err
try:
    rc_lf, out_lf, err_lf = run_board("board", "list", "s")
finally:
    bmod.create_board_client = real_board_factory
assert rc_lf == 2 and out_lf == "" and err_lf.startswith("error:") and "board listing for 's' failed" in err_lf
assert lc_err.closed is True, "client closes even when the listing fails"

print("PASS board list: subs-shaped thread lines (oldest-OP-first regardless of thread numbers, system-local op → last stamps, no URLs),"
      " repeat-entry dedupe, empty-listing note, validate-before-network exit-2 guards, clean mirror-failure error with client close")

# --- global cross-provider commands: top-level update/summarize (own scratch config + store) ----------
Path("globalcfg.toml").write_text("""\
[paths]
db = "global_cli.db"
session = "global_cli.session"
out_dir = "global_out"
credentials = "global_creds.toml"    # absent — telegram runs behind the fetch-phase stub; pinned so discovery stays honest
""")

# Global `update` takes NO specifiers: any target-ish or time flag dies in argparse (exit 2), before any work.
for _argv in (["update", "-c", "x"], ["update", "--today"], ["subscriptions", "--remove", "dup"], ["subscriptions", "-c", "x"]):
    try:
        with contextlib.redirect_stderr(io.StringIO()):   # usage noise captured, same as the legacy-form pins above
            cli_mod.main(_argv)
        raise AssertionError(f"global {_argv[0]!r} must not accept specifiers/time flags")
    except SystemExit as exc:
        assert exc.code == 2, (_argv, exc.code)

# Global summarize carries the full time-selector surface; zero selectors is the provider-parity
# PeriodError (exit 2, "at least one time selector" guidance) before any network or LLM work.
err_g0 = io.StringIO()
with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err_g0):
    rc_g0 = cli_mod.main(["summarize", "--config", "globalcfg.toml"])
assert rc_g0 == 2 and "exactly one time selector" in err_g0.getvalue(), (rc_g0, err_g0.getvalue())

gsettings = load_settings("globalcfg.toml")
gst = Store(gsettings.paths.db)
p_yest_g = resolve_periods(flags(yesterday=True))[0]   # real now, system timezone — same helper the CLI section uses
YL = p_yest_g.label

# Seed BOTH providers in one store: whole telegram channels (gchan + a collision-token channel "dup") and
# board subs (gsub series + the SAME token "dup" on the board side), posts inside yesterday's window. The
# duplicate token across namespaces is the pin for the provider-prefixed filename contract (rules 9/15).
G_MAIN, G_DUP = 7101, 7102
gst.add_channel(G_MAIN, None, "Global Chan")
gst.set_channel_alias(G_MAIN, "gchan")
gst.insert_posts(G_MAIN, [(1, p_yest_g.start_utc.isoformat(), "tg post in window")])
gst.add_channel(G_DUP, None, "Dup Chan")
gst.set_channel_alias(G_DUP, "dup")
gst.insert_posts(G_DUP, [(2, p_yest_g.start_utc.isoformat(), "dup tg post")])
g_cid = gst.add_board_subscription("s", "Global thread", "gsub")
gd_cid = gst.add_board_subscription("w", "Dup thread", "dup")   # same token as the telegram channel above
gst.adopt_board_thread(g_cid, 2165, "Global thread", p_yest_g.start_utc.isoformat())
gst.adopt_board_thread(gd_cid, 3165, "Dup thread", p_yest_g.start_utc.isoformat())
gst.add_board_posts(g_cid, [(2165, 42, p_yest_g.start_utc.isoformat(), "board post in window")])
gst.add_board_posts(gd_cid, [(3165, 43, p_yest_g.start_utc.isoformat(), "dup board post")])

real_phase_g = cli_mod._fetch_phase
real_sync_g = cli_mod._board_sync_phase
real_chat_g = dg._chat
sync_calls: list[list[int]] = []


async def spy_sync_g(store_, rows, *, to_stderr: bool = False):
    """Board catch-up that succeeds for every queued row with zero network — offline-safe stand-in."""
    sync_calls.append([int(r["id"]) for r in rows])
    return {int(r["id"]) for r in rows}


dg._chat = lambda s, sys_p, user_c: "Global digest body."
try:
    # A) global update catches up BOTH providers in one pass — per-phase banners + aggregated Done line
    cli_mod._fetch_phase = spy_success          # shared success stub from the CLI end-to-end section
    cli_mod._board_sync_phase = spy_sync_g
    outA, errA = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(outA), contextlib.redirect_stderr(errA):
        rcA = cli_mod.main(["update", "--config", "globalcfg.toml"])
    stdout_a = outA.getvalue()
    assert rcA == 0 and errA.getvalue() == "", (rcA, errA.getvalue())
    assert {t[0] if isinstance(t, tuple) else t for t in fetch_calls[-1]} == {G_MAIN, G_DUP}, \
        f"default-all must reach both telegram channels: {fetch_calls}"
    assert set(sync_calls[-1]) == {g_cid, gd_cid}, sync_calls
    assert "Telegram:" in stdout_a and "Board subscriptions:" in stdout_a, stdout_a
    assert "\n\nBoard subscriptions:" in stdout_a, f"phase separator must separate the providers: {stdout_a!r}"
    assert "Done: telegram 2/2 target(s), board 2/2 subscription(s) updated, 0 error(s)." in stdout_a, stdout_a

    # B) phase isolation: a dead Telegram client prints ERROR but the board phase STILL runs; rc 1,
    #    and the aggregated Done line reports both providers honestly (telegram 0/2, board 2/2)
    cli_mod._fetch_phase = spy_raises           # raises ConnectionFailedError like credentials/proxy failure
    n_sync_b = len(sync_calls)
    outB, errB = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(outB), contextlib.redirect_stderr(errB):
        rcB = cli_mod.main(["update", "--config", "globalcfg.toml"])
    assert rcB == 1 and "ERROR catching up" in errB.getvalue(), (rcB, errB.getvalue())
    assert len(sync_calls) > n_sync_b, f"board phase must run despite the telegram failure: {errB.getvalue()}"
    assert "Done: telegram 0/2 target(s), board 2/2 subscription(s) updated, 2 error(s)." in outB.getvalue(), outB.getvalue()

    # C) empty database -> honest combined note, rc 0, zero network for either provider
    Path("emptycfg.toml").write_text("""\
[paths]
db = "empty_cli.db"
session = "empty_cli.session"
out_dir = "empty_out"
credentials = "empty_creds.toml"
""")
    n_f_c, n_s_c = len(fetch_calls), len(sync_calls)
    outC, errC = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(outC), contextlib.redirect_stderr(errC):
        rcC = cli_mod.main(["update", "--config", "emptycfg.toml"])
    assert rcC == 0 and "Nothing stored yet" in outC.getvalue(), (rcC, outC.getvalue())
    assert len(fetch_calls) == n_f_c and len(sync_calls) == n_s_c, "empty store must touch no provider at all"

    # D) global summarize digests EVERYTHING: all four scopes land with provider-prefixed names; the
    #    identical "dup" token on both providers produces two DISTINCT files — the prefix IS the fix
    cli_mod._fetch_phase = spy_success
    n_f_d, n_s_d = len(fetch_calls), len(sync_calls)
    outD = io.StringIO()
    with contextlib.redirect_stdout(outD):
        rcD = cli_mod.main(["summarize", "--yesterday", "--config", "globalcfg.toml"])
    stdout_d = outD.getvalue()
    assert rcD == 0, (rcD, stdout_d)
    assert len(fetch_calls) > n_f_d and len(sync_calls) > n_s_d, "both providers must catch up before digesting"
    assert "Telegram:" in stdout_d and "Board subscriptions:" in stdout_d, stdout_d
    assert "\n\nBoard subscriptions:" in stdout_d, f"phase separator must separate the providers: {stdout_d!r}"
    for name in (f"telegram_gchan_{YL}.md", f"telegram_dup_{YL}.md", f"board_2ch_gsub_{YL}.md", f"board_2ch_dup_{YL}.md"):
        p = gsettings.paths.out_dir / YL / name
        assert p.is_file() and "Global digest body." in p.read_text(), f"missing {p}"

    # E) skip gate: the second run does ZERO network work — both gates recognize the prefixed names
    n_f_e, n_s_e = len(fetch_calls), len(sync_calls)
    outE = io.StringIO()
    with contextlib.redirect_stdout(outE):
        rcE = cli_mod.main(["summarize", "--yesterday", "--config", "globalcfg.toml"])
    stdout_e = outE.getvalue()
    assert rcE == 0 and len(fetch_calls) == n_f_e and len(sync_calls) == n_s_e, \
        f"skip gate must suppress both phases entirely: {stdout_e}"
    assert stdout_e.count("exists — skipping") == 4, f"all four prefixed scopes must report their skip line: {stdout_e}"

    # F) -f regenerates everything despite the gate (both catch-up phases run again)
    cli_mod._fetch_phase = spy_success
    with contextlib.redirect_stdout(io.StringIO()):
        rcF = cli_mod.main(["summarize", "--yesterday", "-f", "--config", "globalcfg.toml"])
    assert rcF == 0 and len(fetch_calls) > n_f_e and len(sync_calls) > n_s_e, \
        f"-f must re-run both providers' catch-ups: {fetch_calls[n_f_e:]}, {sync_calls[n_s_e:]}"

    # G) retired time flags die in argparse outright: --merged, --from/--to, --last-week, --last-month
    for _argv in (["summarize", "--yesterday", "--merged", "--config", "globalcfg.toml"],
                  ["summarize", "--from", "2026-12-14", "--to", "2026-12-15", "--config", "globalcfg.toml"],
                  ["summarize", "--last-week", "--config", "globalcfg.toml"],
                  ["summarize", "--last-month", "--config", "globalcfg.toml"]):
        try:
            with contextlib.redirect_stderr(io.StringIO()):
                cli_mod.main(_argv)
            raise AssertionError(f"retired flag must die in argparse: {_argv}")
        except SystemExit as exc:
            assert exc.code == 2, (_argv, exc.code)

    # G2) --no-file on the global leaf: both providers print their digests to stdout (banners on
    #     stderr) and no file is written — the flag passes through to both orchestrators
    outG3, errG3 = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(outG3), contextlib.redirect_stderr(errG3):
        rcG3 = cli_mod.main(["summarize", "--yesterday", "--no-file", "--config", "globalcfg.toml"])
    stdout_g3, stderr_g3 = outG3.getvalue(), errG3.getvalue()
    assert rcG3 == 0, (rcG3, stdout_g3, stderr_g3)
    for token in ("# gchan — digest", "# dup — digest", "# gsub — digest"):
        assert token in stdout_g3, f"global --no-file must print every digest: {stdout_g3!r}"
    assert "Telegram:" in stderr_g3 and "Board subscriptions:" in stderr_g3 and "Telegram:" not in stdout_g3, \
        f"banners must move to stderr in stdout mode: {stderr_g3!r}"
    assert "digest(s) printed" in stderr_g3 and "digest(s) printed" not in stdout_g3, stderr_g3
    # Cross-phase separator: 4 digests must be joined by exactly 3 digest-boundary --- lines
    # (internal header/tail --- lines are followed by body/## Posts, never by a next H1)
    assert stdout_g3.count("\n---\n# ") == 3, f"expected 3 cross-digest separators:\n{stdout_g3!r}"
    assert stdout_g3.index("# dup — digest") < stdout_g3.index("\n---\n# gsub — digest") \
        < stdout_g3.index("# gsub — digest"), "board phase's first digest must be --- -separated from telegram's last"

    # G3) global --tts: all four digests print as bare prose — no headers, no `---` separators
    #     (spoken lead-ins identify each section instead), no files written
    outG4, errG4 = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(outG4), contextlib.redirect_stderr(errG4):
        rcG4 = cli_mod.main(["summarize", "--yesterday", "--tts", "--config", "globalcfg.toml"])
    stdout_g4, stderr_g4 = outG4.getvalue(), errG4.getvalue()
    assert rcG4 == 0, (rcG4, stdout_g4, stderr_g4)
    assert stdout_g4.count("Global digest body.") == 4, f"all four scopes must print in tts mode: {stdout_g4!r}"
    assert "---" not in stdout_g4 and "# " not in stdout_g4 and "## Posts" not in stdout_g4, \
        f"--tts output must be headerless prose with no separators: {stdout_g4!r}"
    # digests must not run together: each subsequent one is preceded by a blank line
    assert stdout_g4.count("\n\nGlobal digest body.") == 3, f"expected blank-line separation:\n{stdout_g4!r}"
    assert "digest(s) printed" in stderr_g4, stderr_g4

    # H) top-level subscriptions: aggregated read-only listing — telegram section FIRST, board second,
    #    under the same phase banners; --all passes through to the BOARD side only. Freeze one extra
    #    thread of the dup sub HERE — after every earlier pin ran, so nothing above can be disturbed.
    gst.adopt_board_thread(gd_cid, 3167, "Frozen thread", p_yest_g.start_utc.isoformat())
    gst.set_board_thread_active(gd_cid, 3167, False)
    outH = io.StringIO()
    with contextlib.redirect_stdout(outH):
        rcH = cli_mod.main(["subscriptions", "--config", "globalcfg.toml"])
    stdout_h = outH.getvalue()
    assert rcH == 0, (rcH, stdout_h)
    tg_part, sep, board_part = stdout_h.partition("Board subscriptions:")
    assert sep and "Telegram:" in tg_part, f"expected both phase banners: {stdout_h}"
    assert "\n\nBoard subscriptions:" in stdout_h, f"phase separator must separate the providers: {stdout_h!r}"
    for token in ("gchan", "dup"):            # telegram section lists its own scopes...
        assert token in tg_part, f"telegram listing missing {token}: {tg_part}"
    for token in ("gsub", "dup"):             # ...and the board section its own — same token twice proves independence
        assert token in board_part, f"board listing missing {token}: {board_part}"
    # v0.49: the aggregated listing inherits the board subs format — thread lines carry kind-aware
    # spec cells but NO derived URLs (pure-DB inventory; `board list` is where URLs live)
    assert bmod.thread_url("s", 2165) not in board_part and bmod.thread_url("w", 3165) not in board_part, \
        f"subs thread lines must NOT carry URLs anymore: {board_part}"
    assert "#3167" not in stdout_h and "[inactive]" not in stdout_h, \
        f"default run must hide frozen threads: {stdout_h}"
    outH2 = io.StringIO()
    with contextlib.redirect_stdout(outH2):
        rcH2 = cli_mod.main(["subscriptions", "--all", "--config", "globalcfg.toml"])
    stdout_h2 = outH2.getvalue()
    assert rcH2 == 0 and "#3167" in stdout_h2 and "[inactive]" in stdout_h2, \
        f"--all must surface the frozen board thread: {stdout_h2}"

    # I) empty database -> each provider's own honest note under its banner; still pure DB (rc 0).
    outH3 = io.StringIO()
    with contextlib.redirect_stdout(outH3):
        rcH3 = cli_mod.main(["subscriptions", "--config", "emptycfg.toml"])
    stdout_h3 = outH3.getvalue()
    assert rcH3 == 0 and "No subscriptions stored yet" in stdout_h3 \
        and "No board subscriptions stored yet" in stdout_h3, (rcH3, stdout_h3)
finally:
    cli_mod._fetch_phase = real_phase_g
    cli_mod._board_sync_phase = real_sync_g
    dg._chat = real_chat_g
gst.close()

print("PASS global commands: top-level update/summarize span both providers (no specifiers on update; full"
      " time-selector surface + -f parity on summarize), phase-isolated failures with honest"
      " aggregated Done lines, provider-prefixed digest names keep identical cross-provider tokens apart,"
      " skip-gate zero-network reruns; top-level subscriptions"
      " lists both providers read-only — telegram first, board second under shared banners, with --all"
      " passing through to the frozen-board side only")

# --- subs manifest export/import (format v3 since v0.51; identity + conditional visibility state) ----
from tgdigest import manifest as mf  # noqa: E402

for _mcfg in ("manifest_a", "manifest_b", "manifest_c", "manifest_d", "manifest_e"):
    Path(f"{_mcfg}.toml").write_text(f"""\
[paths]
db = "{_mcfg}.db"
session = "{_mcfg}.session"
out_dir = "{_mcfg}_out"
credentials = "{_mcfg}_creds.toml"
""")

# Seed the SOURCE store: three telegram channels (insertion order deliberately unsorted — export must
# sort by tg_id), one legacy tokenless row, plus a board series and a watch. No posts anywhere and no
# freshness stamps: this is a SUBS-only manifest — history, lifecycle rows, the users cache AND
# registration/freshness timestamps never travel (imported rows land with DB defaults). Nothing here is
# FILTERED either — which pins v3's omission rule from the absent side: with no filters set, entries are
# exactly what v2 wrote (filter carriage itself is pinned in the v0.51 section below).
MA1, MA2, MA3 = 9001, 9002, 9003
st_ma = Store(load_settings("manifest_a.toml").paths.db)
st_ma.add_channel(MA3, "gamma_chan", "Gamma Forum")
st_ma.set_channel_alias(MA3, "gammachan")
st_ma.set_disabled_topics(MA3, [502, 501])   # registration state that no live enumeration re-derives
st_ma.add_channel(MA1, "alpha_chan", "Alpha Channel")
st_ma.set_channel_alias(MA1, "alphachan")
st_ma.add_channel(MA2, None, "Tokenless Legacy")   # no username/alias — exports as its minimal {"tg_id","title"} entry
st_ma.add_board_subscription("s", "GNULinux thread", "gnulinux")
st_ma.add_board_subscription("s", "3754911", "watched", thread_num=3754911)   # watch — export drops the sentinel (str(num), rebuilt at import)

data_a = mf.build_manifest(st_ma)

# A) format v3 contract — identity + conditional visibility state: no timestamp/generator/exported_at
#    keys anywhere; NULL values are OMITTED keys; subs-only (no posts/users); deterministic order with
#    NO volatile fields at all. Unfiltered stores serialize exactly as v2 did — `"disabled"`/`"disabled_threads"`
#    keys appear ONLY on filtered entities (pinned in the v0.51 section below).
blob_a = mf.dumps_manifest(data_a)
assert set(data_a) == {"format", "format_version", "telegram", "boards"}
assert data_a["format"] == mf.FORMAT_MARKER and data_a["format_version"] == 3
for _ghost in ("added_at", "last_fetched_at", "exported_at", "generator", "posts", "users"):
    assert _ghost not in blob_a, f"the manifest must not carry {_ghost!r} anywhere"
assert set(data_a["telegram"]) == {"channels"}
chans = {c["tg_id"]: c for c in data_a["telegram"]["channels"]}
assert [c["tg_id"] for c in data_a["telegram"]["channels"]] == [MA1, MA2, MA3], \
    f"channel order must be tg_id-sorted regardless of insertion order: {[c['tg_id'] for c in data_a['telegram']['channels']]}"
# exact minimal key sets — the omission rules pinned per entry shape
assert set(chans[MA1]) == {"tg_id", "username", "title", "alias"}, \
    f"no disabled_topics key when empty: {chans[MA1]}"
assert set(chans[MA2]) == {"tg_id", "title"} and "alias" not in chans[MA2], \
    f"tokenless legacy row exports as its minimal identity entry: {chans[MA2]}"
assert set(chans[MA3]) == {"tg_id", "username", "title", "alias", "disabled_topics"} \
    and chans[MA3]["disabled_topics"] == [501, 502], \
    f"non-empty disabled-topic state rides along as a sorted id list: {chans[MA3]}"
subs_by_alias = {s["alias"]: s for s in data_a["boards"]["subscriptions"]}
assert [s["alias"] for s in data_a["boards"]["subscriptions"]] == ["gnulinux", "watched"], "board subs sort by alias"
assert set(subs_by_alias["gnulinux"]) == {"board", "subject_filter", "alias"}, \
    f"series keep their verbatim filter: {subs_by_alias['gnulinux']}"
watch_e = subs_by_alias["watched"]
assert set(watch_e) == {"board", "thread_num", "alias"} and watch_e["thread_num"] == 3754911, \
    f"watch rows carry thread_num only — the sentinel is str(num), rebuilt at import: {watch_e}"
# same store ⇒ byte-identical serialization, UNCONDITIONALLY (the format has no volatile fields anymore)
assert blob_a == mf.dumps_manifest(mf.build_manifest(st_ma))

# B) CLI export — pure DB read; counts + size reported; the file parses with its marker intact
out_ex, err_ex = io.StringIO(), io.StringIO()
with contextlib.redirect_stdout(out_ex), contextlib.redirect_stderr(err_ex):
    rc_ex = cli_mod.main(["export", "manifest.json", "--config", "manifest_a.toml"])
stdout_ex = out_ex.getvalue()
assert rc_ex == 0 and err_ex.getvalue() == "", (rc_ex, err_ex.getvalue())
assert "telegram 3 channel(s)" in stdout_ex and "board 2 subscription(s)" in stdout_ex, stdout_ex
on_disk = json.loads(Path("manifest.json").read_text(encoding="utf-8"))
assert on_disk["format"] == mf.FORMAT_MARKER and on_disk["telegram"]["channels"] == data_a["telegram"]["channels"]

# C) round-trip into a FRESH store — everything inserted; the rebuilt manifest is dict-equal to the
#    source (disabled state survives; watch sentinels rebuild from thread_num), imported rows land with
#    DB defaults instead of the source machine's stamps, and both providers' listings match token-for-
#    token between the two stores (subs-only ⇒ no post/lifecycle divergence possible)
out_im = io.StringIO()
with contextlib.redirect_stdout(out_im):
    rc_im = cli_mod.main(["import", "manifest.json", "--config", "manifest_b.toml"])
stdout_im = out_im.getvalue()
assert rc_im == 0 and "telegram 3 channel(s), board 2 subscription(s)" in stdout_im, (rc_im, stdout_im)
assert "already stored (skipped): telegram 0, board 0" in stdout_im, stdout_im
st_mb = Store(load_settings("manifest_b.toml").paths.db)
assert mf.build_manifest(st_mb) == data_a, \
    "the imported store must re-serialize to exactly the source manifest"
_defs_ch = st_mb.conn.execute("SELECT added_at, last_fetched_at FROM channels WHERE tg_id = ?", (MA1,)).fetchone()
assert _defs_ch["added_at"] and _defs_ch["last_fetched_at"] is None, f"imported channel rows take DB defaults: {dict(_defs_ch)}"
_defs_bd = st_mb.conn.execute("SELECT added_at, last_fetched_at FROM board_channels WHERE alias = 'gnulinux'").fetchone()
assert _defs_bd["added_at"] and _defs_bd["last_fetched_at"] is None, f"imported board rows take DB defaults: {dict(_defs_bd)}"

def _listing(argv):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        rc_l = cli_mod.main(argv)
    assert rc_l == 0, (argv, rc_l)
    return out.getvalue()

assert _listing(["telegram", "subs", "--config", "manifest_a.toml"]) == \
       _listing(["telegram", "subs", "--config", "manifest_b.toml"]), "telegram listings must match"
assert _listing(["board", "subs", "--config", "manifest_a.toml"]) == \
       _listing(["board", "subs", "--config", "manifest_b.toml"]), "board listings must match"

# D) merge idempotency: re-import into the used store skips everything already stored — zero writes
out_re = io.StringIO()
with contextlib.redirect_stdout(out_re):
    rc_re = cli_mod.main(["import", "manifest.json", "--config", "manifest_b.toml"])
stdout_re = out_re.getvalue()
assert rc_re == 0 and "telegram 0 channel(s), board 0 subscription(s)" in stdout_re, (rc_re, stdout_re)
assert "already stored (skipped): telegram 3, board 2" in stdout_re, stdout_re
assert len(list(st_mb.list_channels())) == 3 and len(list(st_mb.list_board_channels())) == 2

# E) cross-holder telegram alias collision ⇒ rc-2 naming the holder with ZERO residue (rule 12 atomicity at CLI level)
st_mc = Store(load_settings("manifest_c.toml").paths.db)
st_mc.add_channel(8101, None, "Impostor")
st_mc.set_channel_alias(8101, "alphachan")   # a DIFFERENT entity already holds a token the manifest wants
out_x, err_x = io.StringIO(), io.StringIO()
with contextlib.redirect_stdout(out_x), contextlib.redirect_stderr(err_x):
    rc_col = cli_mod.main(["import", "manifest.json", "--config", "manifest_c.toml"])
assert rc_col == 2 and "already taken" in err_x.getvalue() and "Impostor" in err_x.getvalue(), \
    (rc_col, err_x.getvalue())
assert [r["tg_id"] for r in st_mc.list_channels()] == [8101], "collision must abort before any write"

# F) board alias collision on a store WITHOUT the telegram impostor — proves the TELEGRAM side stays
#    un-written too when only the board entry aborts (every collision check runs before any insert)
st_md = Store(load_settings("manifest_d.toml").paths.db)
st_md.add_board_subscription("s", "Other thread", "busyalias")
tampered = json.loads(json.dumps(data_a))
next(s for s in tampered["boards"]["subscriptions"] if s.get("thread_num"))["alias"] = "busyalias"
Path("manifest_tampered.json").write_text(mf.dumps_manifest(tampered), encoding="utf-8")
out_y, err_y = io.StringIO(), io.StringIO()
with contextlib.redirect_stdout(out_y), contextlib.redirect_stderr(err_y):
    rc_col2 = cli_mod.main(["import", "manifest_tampered.json", "--config", "manifest_d.toml"])
assert rc_col2 == 2 and "series 'busyalias'" in err_y.getvalue(), (rc_col2, err_y.getvalue())
assert [r["tg_id"] for r in st_md.list_channels()] == [], "board failure must not write telegram rows either"

# G) format guards: wrong marker / future version / actual old-format files (v1 AND v2 — both predate the
#    filter-carrying v3) / garbage JSON / missing file — clean rc-2 errors, store untouched
Path("manifest_bad_marker.json").write_text(mf.dumps_manifest({**data_a, "format": "nope"}), encoding="utf-8")
Path("manifest_bad_version.json").write_text(mf.dumps_manifest({**data_a, "format_version": 999}), encoding="utf-8")
Path("manifest_v1.json").write_text(mf.dumps_manifest({**data_a, "format_version": 1}), encoding="utf-8")   # pre-v0.43 format — refused with re-export guidance
Path("manifest_v2.json").write_text(mf.dumps_manifest({**data_a, "format_version": 2}), encoding="utf-8")   # the v0.43–v0.50 format — likewise refused; re-export carries the filters
Path("manifest_garbage.json").write_text("{not json", encoding="utf-8")
for _argv_guard, _needle in (
    (["import", "manifest_bad_marker.json", "--config", "manifest_b.toml"], "tgdigest-subs"),
    (["import", "manifest_bad_version.json", "--config", "manifest_b.toml"], "not supported"),
    (["import", "manifest_v1.json", "--config", "manifest_b.toml"], "re-export"),
    (["import", "manifest_v2.json", "--config", "manifest_b.toml"], "re-export"),
    (["import", "manifest_garbage.json", "--config", "manifest_b.toml"], "not valid JSON"),
    (["import", "manifest_absent.json", "--config", "manifest_b.toml"], "not found"),
):
    err_guard = io.StringIO()
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err_guard):
        rc_guard = cli_mod.main(_argv_guard)
    assert rc_guard == 2 and _needle in err_guard.getvalue(), (_argv_guard, rc_guard, err_guard.getvalue())
assert len(list(st_mb.list_channels())) == 3, "guards must never touch the store"

# H) unit-level validation pins: sentinel drift, alias shape, duplicate identity, cross-entity token claim — self-equality stays legal (v0.41)
def _expect_bad(mutate, needle):
    bad = json.loads(json.dumps(data_a))
    mutate(bad)
    try:
        mf.validate_manifest(bad)
        raise AssertionError(f"manifest guard {needle!r} must reject")
    except ConfigError as exc:
        assert needle in str(exc), (needle, str(exc))

_expect_bad(lambda m: next(s for s in m["boards"]["subscriptions"] if s.get("thread_num")).update(subject_filter="999"), "sentinel")
_expect_bad(lambda m: m["telegram"]["channels"][0].update(alias="Bad Token"), "[a-z0-9_]")
_expect_bad(lambda m: m["telegram"]["channels"].append(dict(m["telegram"]["channels"][0])), "twice")

def _cross_claim(m):
    clone = dict(m["telegram"]["channels"][0])
    clone["tg_id"] = 9004
    clone["alias"] = None
    m["telegram"]["channels"].append(clone)   # same @username claimed by another entity

_expect_bad(_cross_claim, "claimed twice")
selfeq = json.loads(json.dumps(data_a))
next(c for c in selfeq["telegram"]["channels"] if c["tg_id"] == MA1)["alias"] = "alpha_chan"   # token == own username: legal since v0.41
mf.validate_manifest(selfeq)

# H2) watch sentinel rebuild end-to-end: a hand-written minimal entry WITHOUT the filter imports cleanly and
#     stores str(thread_num) as its subject_filter — the invariant lives in storage, never in the file
Path("manifest_min_watch.json").write_text(mf.dumps_manifest({
    "format": mf.FORMAT_MARKER,
    "format_version": mf.CURRENT_FORMAT_VERSION,
    "telegram": {"channels": []},
    "boards": {"subscriptions": [{"board": "s", "thread_num": 424242, "alias": "minimal_watch"}]},
}), encoding="utf-8")
out_w = io.StringIO()
with contextlib.redirect_stdout(out_w):
    rc_w = cli_mod.main(["import", "manifest_min_watch.json", "--config", "manifest_e.toml"])
assert rc_w == 0 and "board 1 subscription(s)" in out_w.getvalue(), (rc_w, out_w.getvalue())
st_me = Store(load_settings("manifest_e.toml").paths.db)
wrow = st_me.find_board_channel("s", "424242")
assert wrow is not None and int(wrow["thread_num"]) == 424242 and wrow["subject_filter"] == "424242", \
    f"the sentinel must be rebuilt from thread_num in storage: {dict(wrow) if wrow is not None else None}"
st_me.close()

# I) an imported TOKENLESS row keeps the rule 9 contract: it lists honestly, but every digest write surface still refuses it with its fix named
row_unnamed = st_mb.conn.execute("SELECT alias FROM channels WHERE tg_id = ?", (MA2,)).fetchone()
assert row_unnamed["alias"] is None, "tokenless rows import as-is — nothing is ever derived"
period_t = resolve_periods(flags(today=True))[0]
try:
    dg.output_path(load_settings("manifest_b.toml"), st_mb, MA2, None, None, period_t)
    raise AssertionError("tokenless imported rows must stay refused on digest write surfaces")
except ConfigError as exc:
    assert "no stored alias" in str(exc) and "-a <token>" in str(exc), str(exc)

# J) ergonomics: the two new leaves render at top level — canonical global commands, nothing hidden about them
out_help = io.StringIO()
try:
    with contextlib.redirect_stdout(out_help):
        cli_mod.main(["--help"])
except SystemExit as exc:
    assert exc.code == 0, exc.code
assert re.search(r"(?m)^\s+export\s+write a JSON manifest", out_help.getvalue()) \
    and re.search(r"(?m)^\s+import\s+merge a manifest", out_help.getvalue()), out_help.getvalue()

st_ma.close()
st_mb.close()
st_mc.close()
st_md.close()
print("PASS subs manifest export/import (format v3): identity + conditional visibility state — no timestamp/generator/exported_at"
      ' keys anywhere, NULL values are omitted entries (the tokenless row exports as its {"tg_id","title"} entry'
      " alone, empty disabled_topics omitted), watch sentinels dropped as str(thread_num) pure functions; unfiltered stores serialize"
      " exactly as v2 did (filter keys appear only on filtered entities — pinned in the v0.51 section); unconditional byte"
      " determinism; fresh-store round-trip re-serializes to EXACTLY the source with imported rows landing on DB"
      " defaults (added now / fetched never) and both providers' listings matching token-for-token; merge idempotency;"
      " cross-holder telegram/board collisions rc-2 naming the holder with ZERO residue across phases; v1/v2/future-format"
      " files refused rc-2 with re-export guidance before any write; sentinel rebuilt from thread_num in storage; shape/"
      "duplicate validation pins incl. legal self-equality; imported tokenless rows keep rule 9's digest refusal")

# --- v0.51 visibility filters: persisted gates honored at read time by view/summarize -------------
# Own scratch state throughout (dedicated configs/stores) — the shared store's channel set is never touched,
# so every other section's default-all counts stay valid.

for _fcfg in ("filter_a", "filter_b"):
    Path(f"{_fcfg}.toml").write_text(f"""\
[paths]
db = "{_fcfg}.db"
session = "{_fcfg}.session"
out_dir = "{_fcfg}_out"
credentials = "{_fcfg}_creds.toml"
""")

# A) legacy migration + DB-layer units on a simulated pre-v0.51 database: the three `disabled` columns are
#    owed by _migrate with DEFAULT 0 (every existing row lands visible), setters flip them, and the flag is
#    orthogonal to lifecycle state — listing metadata refreshes NEVER erase filter state.
mig51 = Path("legacy_v051.db")
s_m51 = Store(mig51)
s_m51.add_channel(9501, "filtleg", "Legacy Channel")
s_m51.set_channel_alias(9501, "filtleg")
s_m51.insert_posts(9501, [(1, "2026-12-14T10:00:00+00:00", "legacy stored post")])
leg_cid = s_m51.add_board_subscription("s", "Legacy thread", "legsub")
s_m51.adopt_board_thread(leg_cid, 7, "Old thread", "2026-12-13T10:00:00+00:00")
for _t in ("channels", "board_channels", "board_threads"):   # simulate a database created before v0.51
    s_m51.conn.execute(f"ALTER TABLE {_t} DROP COLUMN disabled")
s_m51.close()
s_m51 = Store(mig51)   # reopen -> the additive migration re-adds each column, existing rows all visible (DEFAULT 0)
for _t in ("channels", "board_channels", "board_threads"):
    assert "disabled" in {r["name"] for r in s_m51.conn.execute(f"PRAGMA table_info({_t})")}, f"{_t} must gain the gate column"
leg_ch = next(iter(s_m51.list_channels()))
assert int(leg_ch["post_count"]) == 1 and int(leg_ch["disabled"]) == 0, "migrated rows stay visible with their data intact"
s_m51.set_channel_disabled(9501, True)
assert int(next(iter(s_m51.list_channels()))["disabled"]) == 1, "entity gate setter must land in list_columns output"
s_m51.set_channel_disabled(9501, False)   # toggling back is instantly lossless — store-all philosophy
leg_bd = next(iter(s_m51.list_board_channels()))
assert int(leg_bd["disabled"]) == 0
s_m51.set_board_channel_disabled(leg_cid, True)
assert int(next(iter(s_m51.list_board_channels()))["disabled"]) == 1
s_m51.set_board_thread_disabled(leg_cid, 7, True)
_thr = s_m51.list_board_threads(leg_cid)[0]
assert int(_thr["disabled"]) == 1 and int(_thr["active"]) == 1, "thread gate is independent of lifecycle state"
s_m51.set_board_thread_active(leg_cid, 7, False)
_thr = s_m51.list_board_threads(leg_cid)[0]
assert int(_thr["active"]) == 0 and int(_thr["disabled"]) == 1, "freeze + filter coexist on one row"
s_m51.adopt_board_thread(leg_cid, 7, "Renamed thread", "2026-12-14T10:00:00+00:00")   # listing metadata refresh
_thr = s_m51.list_board_threads(leg_cid)[0]
assert str(_thr["subject"]) == "Renamed thread" and int(_thr["disabled"]) == 1, \
    "metadata refresh updates subject/OP time but NEVER touches the filter flag"
s_m51.close()
mig51.unlink()

# B) fixture store: two telegram channels (one FILTERED), three board series — one entity-filtered, one
#    with a filtered thread + a frozen-and-filtered thread, one whose ONLY posts sit in a filtered thread.
st_fa = Store(load_settings("filter_a.toml").paths.db)
set_fa = load_settings("filter_a.toml")
TG_FILT, TG_VIS = 9601, 9602
D1, D2 = "2026-12-18", "2026-12-19"   # plain past days relative to any real run date; noon-UTC keeps them inside one local day under every tz

st_fa.add_channel(TG_FILT, None, "Filtered Demo")
st_fa.set_channel_alias(TG_FILT, "filtchan")
st_fa.set_channel_disabled(TG_FILT, True)   # the FILTERED telegram channel — default-all summarize skips it
st_fa.insert_posts(TG_FILT, [(1, f"{D1}T12:00:00+00:00", "filtered channel post one")])
st_fa.add_channel(TG_VIS, None, "Visible Demo")
st_fa.set_channel_alias(TG_VIS, "vischan")
st_fa.insert_posts(TG_VIS, [(1, f"{D1}T12:00:00+00:00", "visible channel post one")])

cid_skip = st_fa.add_board_subscription("s", "Skip series", "bskip")       # entity FILTERED; thread unfiltered
st_fa.set_board_channel_disabled(cid_skip, True)
st_fa.adopt_board_thread(cid_skip, 201, "Skip thread", f"{D1}T10:00:00+00:00")
st_fa.add_board_posts(cid_skip, [(201, 2001, f"{D1}T12:00:00+00:00", "bskip post two-oh-one")])

cid_vis = st_fa.add_board_subscription("s", "Vis series", "bvis")          # visible; thread-level gating inside
st_fa.adopt_board_thread(cid_vis, 101, "Visible thread", f"{D1}T09:00:00+00:00")
st_fa.add_board_posts(cid_vis, [(101, 1001, f"{D1}T12:00:00+00:00", "bvis post one-oh-one TEXT-A")])
st_fa.adopt_board_thread(cid_vis, 102, "Filtered thread", f"{D1}T09:30:00+00:00")
st_fa.set_board_thread_disabled(cid_vis, 102, True)
st_fa.add_board_posts(cid_vis, [(102, 1002, f"{D1}T12:30:00+00:00", "bvis post one-oh-two TEXT-B")])
st_fa.adopt_board_thread(cid_vis, 103, "Frozen filtered thread", f"{D1}T08:00:00+00:00")
st_fa.set_board_thread_active(cid_vis, 103, False)
st_fa.set_board_thread_disabled(cid_vis, 103, True)

cid_only = st_fa.add_board_subscription("s", "Only filt", "bonly")         # visible entity; its ONE thread filtered
st_fa.adopt_board_thread(cid_only, 301, "Only filtered thread", f"{D2}T09:00:00+00:00")
st_fa.set_board_thread_disabled(cid_only, 301, True)
st_fa.add_board_posts(cid_only, [(301, 3001, f"{D2}T12:00:00+00:00", "bonly post three-oh-one TEXT-C")])

# C) subs listings carry the topics-style state markers on BOTH providers — header rows of telegram
#    channels and board subscriptions alike, plus board thread lines; frozen + filtered shows both.
out_fa = io.StringIO()
with contextlib.redirect_stdout(out_fa):
    rc_fa = cli_mod.main(["telegram", "subs", "--config", "filter_a.toml"])
fa_txt = out_fa.getvalue()
assert rc_fa == 0 and "[x] vischan" in fa_txt and "[ ] filtchan" in fa_txt, fa_txt

out_fb = io.StringIO()
with contextlib.redirect_stdout(out_fb):
    rc_fb = cli_mod.main(["board", "subs", "--config", "filter_a.toml"])
fb_txt = out_fb.getvalue()
assert rc_fb == 0 and "[ ] bskip" in fb_txt and "[x] bvis" in fb_txt and "[x] bonly" in fb_txt, fb_txt
assert "[x] #101" in fb_txt and "[ ] #102" in fb_txt and "[ ] #301" in fb_txt and "[x] #201" in fb_txt, fb_txt
assert "#103" not in fb_txt, "frozen threads stay hidden from the default listing regardless of filter state"
out_fb_all = io.StringIO()
with contextlib.redirect_stdout(out_fb_all):
    rc_fba = cli_mod.main(["board", "subs", "--all", "--config", "filter_a.toml"])
assert rc_fba == 0 and "[ ] #103 [inactive]" in out_fb_all.getvalue(), \
    f"frozen + filtered combo must show both states: {out_fb_all.getvalue()}"

# the aggregated top-level listing inherits both sections bit-for-bit (pure composition, zero network)
out_fg = io.StringIO()
with contextlib.redirect_stdout(out_fg):
    rc_fg = cli_mod.main(["subscriptions", "--config", "filter_a.toml"])
fg_txt = out_fg.getvalue()
assert rc_fg == 0 and "[ ] filtchan" in fg_txt.partition("Board subscriptions:")[0] \
    and "[ ] bskip" in fg_txt.partition("Board subscriptions:")[2], fg_txt

# D) telegram summarize — v0.55: default-all CATCHES filtered channels up ungated (collection never
#    consults a filter) but NEVER digests them on that path; explicit targets bypass with narration.
real_fetch_v51 = cli_mod._fetch_phase
real_chat_v51 = dg._chat
v51_tasks: list = []


async def spy_v51(settings_, store_, spec_list, **kw):
    v51_tasks.append(list(spec_list))
    rows = store_.list_channels()
    by_user = {(r["username"] or "").lower(): r for r in rows if r["username"]}
    by_id = {int(r["tg_id"]) for r in rows}
    results = []
    for s in spec_list:
        spec, tid = s if isinstance(s, tuple) else (s, None)
        tg = int(spec) if isinstance(spec, int) else (by_user.get(str(spec).lower()) or {}).get("tg_id", 0)
        results.append(FetchResult(tg_id=tg, username=None, title=None, new_posts=0, thread_id=tid))
    assert all(int(s) in by_id for s in spec_list if isinstance(s, int)), "spy only ever sees stored channels"
    return results, 0


v51_llm: list = []
dg._chat = lambda s_, sys_p, user_c: (v51_llm.append(user_c), "Filter digest body.")[-1]

try:
    cli_mod._fetch_phase = spy_v51
    out_s1 = io.StringIO()
    with contextlib.redirect_stdout(out_s1):
        rc_s1 = cli_mod.main(["telegram", "summarize", "--config", "filter_a.toml", "--day", D1])
    stdout_s1 = out_s1.getvalue()
    assert rc_s1 == 0, (rc_s1, stdout_s1)
    assert "[filtchan] FILTERED — catching up; digest skipped" in stdout_s1, stdout_s1
    assert ", 1 filtered" in stdout_s1 and "Done: 1 digest(s) written" in stdout_s1, stdout_s1
    assert v51_tasks[-1] == [TG_FILT, TG_VIS], \
        f"default-all must queue EVERY stored channel — the FILTERED one included (ungated catch-up): {v51_tasks}"
    f_vis = set_fa.paths.out_dir / D1 / f"telegram_vischan_{D1}.md"
    f_filt = set_fa.paths.out_dir / D1 / f"telegram_filtchan_{D1}.md"
    assert f_vis.is_file() and "Filter digest body." in f_vis.read_text(), f"visible channel digested: {f_vis}"
    assert not f_filt.exists(), "a FILTERED scope must never produce a file on the default path"

    # explicit target bypasses — narrated, caught up, digested like any other scope
    v51_tasks.clear()
    err_s2 = io.StringIO()
    out_s2 = io.StringIO()
    with contextlib.redirect_stdout(out_s2), contextlib.redirect_stderr(err_s2):
        rc_s2 = cli_mod.main(["telegram", "summarize", "--config", "filter_a.toml", "--day", D1, "-c", "filtchan"])
    assert rc_s2 == 0 and v51_tasks[-1] == [TG_FILT], (rc_s2, v51_tasks)
    assert "warning: filtchan is FILTERED" in err_s2.getvalue() and "explicitly targeted" in err_s2.getvalue(), \
        err_s2.getvalue()
    assert f_filt.is_file() and "filtered channel post one" in f_filt.read_text(), f"bypass digest missing: {f_filt}"

    # v0.55 gate bypass: filtchan's digest file now exists (the explicit run above), yet a default-all
    # re-run STILL catches it up — the existence gate never applies to filtered scopes — while vischan,
    # whose file also exists and which is visible, drops out of the queue; nothing new is written.
    v51_tasks.clear()
    out_s3 = io.StringIO()
    with contextlib.redirect_stdout(out_s3):
        rc_s3 = cli_mod.main(["telegram", "summarize", "--config", "filter_a.toml", "--day", D1])
    stdout_s3 = out_s3.getvalue()
    assert rc_s3 == 0 and v51_tasks[-1] == [TG_FILT], (rc_s3, v51_tasks)
    assert "[filtchan] FILTERED — catching up; digest skipped" in stdout_s3 \
        and "Done: 0 digest(s) written" in stdout_s3, stdout_s3

    # view on a filtered channel: shown (pure-DB, explicit target) with the bypass narration on stderr
    err_v = io.StringIO()
    out_v = io.StringIO()
    with contextlib.redirect_stdout(out_v), contextlib.redirect_stderr(err_v):
        rc_v = cli_mod.main(["telegram", "view", "--config", "filter_a.toml", "-c", "filtchan"])
    assert rc_v == 0 and "filtered channel post one" in out_v.getvalue(), out_v.getvalue()
    assert "warning: filtchan is FILTERED" in err_v.getvalue() and "shown here because explicitly targeted" \
        in err_v.getvalue(), err_v.getvalue()
finally:
    cli_mod._fetch_phase = real_fetch_v51
    dg._chat = real_chat_v51

# E) board summarize — v0.55: default-all SYNs entity-FILTERED subscriptions ungated (collection never
#    consults a filter) but NEVER digests them on that path; SERIES thread gating drops filtered threads
#    from prompt and tail with annotations; an all-filtered period is an honest note with NO file and
#    zero LLM calls; explicit -m bypasses the ENTITY gate only (thread gates have no bypass — pinned by
#    bskip's unfiltered thread rendering normally under its bypass run).
real_sync_v51 = cli_mod._board_sync_phase
sync_calls: list[list[int]] = []
bvis_llm: list = []


async def spy_board_sync(store_, rows, *, to_stderr: bool = False):
    ids = [int(r["id"]) for r in rows]
    sync_calls.append(ids)
    return set(ids)


dg._chat = lambda s_, sys_p, user_c: (bvis_llm.append(user_c), "Filter digest body.")[-1]

try:
    cli_mod._board_sync_phase = spy_board_sync
    out_b1 = io.StringIO()
    with contextlib.redirect_stdout(out_b1):
        rc_b1 = cli_mod.main(["board", "summarize", "--config", "filter_a.toml", "--day", D1])
    stdout_b1 = out_b1.getvalue()
    assert rc_b1 == 0, (rc_b1, stdout_b1)
    assert "[bskip] FILTERED — catching up; digest skipped" in stdout_b1, stdout_b1
    assert ", 1 filtered" in stdout_b1, stdout_b1
    assert sorted(sync_calls[-1]) == [cid_skip, cid_vis, cid_only], \
        f"default-all must SYNC every stored subscription — the FILTERED one included (ungated): {sync_calls}"
    assert "TEXT-A" in bvis_llm[-1] and "TEXT-B" not in bvis_llm[-1], \
        f"the prompt itself must exclude filtered threads' posts: {bvis_llm[-1][:400]}"

    f_bvis = set_fa.paths.out_dir / D1 / f"board_2ch_bvis_{D1}.md"
    f_skip = set_fa.paths.out_dir / D1 / f"board_2ch_bskip_{D1}.md"
    assert f_bvis.is_file(), f"visible series digested: {f_bvis}"
    bvis_txt = f_bvis.read_text(encoding="utf-8")
    assert "TEXT-A" in bvis_txt and "TEXT-B" not in bvis_txt, \
        f"a filtered thread's posts must never reach prompt or tail: {bvis_txt}"
    assert ", 1 hidden in filtered thread(s)" in bvis_txt and "(1 post(s) hidden in filtered thread(s))" in stdout_b1, \
        f"hidden-count annotation missing on header/scope line: {stdout_b1!r}"
    assert not f_skip.exists(), "an entity-FILTERED scope must never produce a file on the default path"
    n_llm_before = len(bvis_llm)

    # D2: bonly's ONLY post sits in its filtered thread — honest note, no file, zero LLM calls
    out_b2 = io.StringIO()
    with contextlib.redirect_stdout(out_b2):
        rc_b2 = cli_mod.main(["board", "summarize", "--config", "filter_a.toml", "--day", D2])
    stdout_b2 = out_b2.getvalue()
    assert rc_b2 == 0 and f"[bonly] all 1 post(s) in period sit in filtered thread(s) — nothing to summarize" \
        in stdout_b2, stdout_b2
    assert len(bvis_llm) == n_llm_before, "an all-filtered period must burn zero model tokens"
    assert not (set_fa.paths.out_dir / D2 / f"board_2ch_bonly_{D2}.md").exists()

    # explicit -m bypass: entity warning on stderr; the sub syncs and digests (its thread is NOT filtered)
    sync_calls.clear()
    err_b3 = io.StringIO()
    out_b3 = io.StringIO()
    with contextlib.redirect_stdout(out_b3), contextlib.redirect_stderr(err_b3):
        rc_b3 = cli_mod.main(["board", "summarize", "--config", "filter_a.toml", "--day", D1, "-c", "bskip"])
    assert rc_b3 == 0 and sync_calls[-1] == [cid_skip], (rc_b3, sync_calls)
    assert "warning: bskip is FILTERED" in err_b3.getvalue() and "explicitly targeted" in err_b3.getvalue(), \
        err_b3.getvalue()
    assert f_skip.is_file() and "bskip post two-oh-one" in f_skip.read_text(encoding="utf-8"), \
        f"bypass digest missing: {f_skip}"

    # v0.55 gate bypass on re-run: bskip's digest file now exists, yet a default-all pass STILL syncs it
    # (the existence gate never applies to filtered scopes) while bvis — visible, files present — drops
    # out of the queue; bonly joins because its D1 file is still missing. Nothing is rewritten either way.
    sync_calls.clear()
    out_b4 = io.StringIO()
    with contextlib.redirect_stdout(out_b4):
        rc_b4 = cli_mod.main(["board", "summarize", "--config", "filter_a.toml", "--day", D1])
    stdout_b4 = out_b4.getvalue()
    assert rc_b4 == 0 and "[bskip] FILTERED — catching up; digest skipped" in stdout_b4, (rc_b4, stdout_b4)
    assert cid_skip in sync_calls[-1] and cid_vis not in sync_calls[-1], \
        f"filtered scope must bypass the file gate while a visible one with files drops out: {sync_calls}"

    # board view pins: thread gating annotation + all-filtered note + entity bypass narration
    out_bv = io.StringIO()
    err_bv = io.StringIO()
    with contextlib.redirect_stdout(out_bv), contextlib.redirect_stderr(err_bv):
        rc_bv = cli_mod.main(["board", "view", "--config", "filter_a.toml", "-c", "bvis"])
    bv_txt = out_bv.getvalue()
    assert rc_bv == 0 and err_bv.getvalue() == "", (rc_bv, err_bv.getvalue())
    assert "TEXT-A" in bv_txt and "TEXT-B" not in bv_txt and "1 post(s) hidden in filtered thread(s)" in bv_txt, bv_txt

    out_bo = io.StringIO()
    with contextlib.redirect_stdout(out_bo):
        rc_bo = cli_mod.main(["board", "view", "--config", "filter_a.toml", "-c", "bonly"])
    assert rc_bo == 0 and "all 1 post(s) sit in filtered thread(s)" in out_bo.getvalue(), out_bo.getvalue()

    err_bs = io.StringIO()
    out_bs = io.StringIO()
    with contextlib.redirect_stdout(out_bs), contextlib.redirect_stderr(err_bs):
        rc_bs = cli_mod.main(["board", "view", "--config", "filter_a.toml", "-c", "bskip"])
    assert rc_bs == 0 and "warning: bskip is FILTERED" in err_bs.getvalue(), err_bs.getvalue()
    assert "bskip post two-oh-one" in out_bs.getvalue() and "hidden in filtered thread(s)" not in out_bs.getvalue(), \
        f"an entity bypass must NOT drag thread gating along when no threads are filtered: {out_bs.getvalue()}"
finally:
    cli_mod._board_sync_phase = real_sync_v51
    dg._chat = real_chat_v51

# F) manifest format v3 carries the filters end-to-end: export from the FILTERED store, import into a
#    fresh one — entity flags + series thread lists travel (watch-style redundancy aside), imported rows
#    land on DB defaults, placeholder lifecycle rows materialize for disabled_threads and survive sync's
#    metadata refresh, both sides' listings carry the same state markers, serialization stays byte-deterministic.
data_v51 = mf.build_manifest(st_fa)
assert blob_a == mf.dumps_manifest(data_a)   # sanity: the unfiltered source is untouched by anything above
v51_chans = {c["tg_id"]: c for c in data_v51["telegram"]["channels"]}
assert set(v51_chans[TG_FILT]) == {"tg_id", "title", "alias", "disabled"} and v51_chans[TG_FILT]["disabled"] is True, \
    f"filtered channel entry: {v51_chans[TG_FILT]}"
assert set(v51_chans[TG_VIS]) == {"tg_id", "title", "alias"}, "visible channels carry no filter key at all"
v51_subs = {s["alias"]: s for s in data_v51["boards"]["subscriptions"]}
assert set(v51_subs["bskip"]) == {"board", "subject_filter", "alias", "disabled"}, v51_subs["bskip"]
assert set(v51_subs["bvis"]) == {"board", "subject_filter", "alias", "disabled_threads"} \
    and v51_subs["bvis"]["disabled_threads"] == [102, 103], \
    f"series thread filters ride sorted and present-only: {v51_subs['bvis']}"
assert set(v51_subs["bonly"]) == {"board", "subject_filter", "alias", "disabled_threads"}, v51_subs["bonly"]
assert mf.dumps_manifest(data_v51) == mf.dumps_manifest(mf.build_manifest(st_fa)), \
    "filtered stores must stay byte-deterministic too"

out_ex51 = io.StringIO()
with contextlib.redirect_stdout(out_ex51):
    rc_ex51 = cli_mod.main(["export", "manifest_v51.json", "--config", "filter_a.toml"])
assert rc_ex51 == 0 and json.loads(Path("manifest_v51.json").read_text(encoding="utf-8")) == data_v51

out_im51 = io.StringIO()
with contextlib.redirect_stdout(out_im51):
    rc_im51 = cli_mod.main(["import", "manifest_v51.json", "--config", "filter_b.toml"])
assert rc_im51 == 0 and "telegram 2 channel(s), board 3 subscription(s)" in out_im51.getvalue(), out_im51.getvalue()
st_fb = Store(load_settings("filter_b.toml").paths.db)
assert mf.build_manifest(st_fb) == data_v51, \
    "the imported store must re-serialize to exactly the source manifest — filters included"
# listings carry the SAME state markers on both sides (post counts legitimately differ — history never travels)
tg_tgt_txt = _listing(["telegram", "subs", "--config", "filter_b.toml"])
assert "[x] vischan" in tg_tgt_txt and "[ ] filtchan" in tg_tgt_txt, tg_tgt_txt
bd_tgt_txt = _listing(["board", "subs", "--all", "--config", "filter_b.toml"])
assert "[ ] bskip" in bd_tgt_txt and "[ ] #102" in bd_tgt_txt and "[ ] #301" in bd_tgt_txt, bd_tgt_txt

cid_vis_t = int(st_fb.board_channel_by_alias("bvis")["id"])
placeholder_rows = {int(t["thread_num"]): t for t in st_fb.list_board_threads(cid_vis_t)}
assert set(placeholder_rows) == {102, 103}, \
    f"only disabled_threads materialize as placeholder lifecycle rows: {sorted(placeholder_rows)}"
for tn, t in placeholder_rows.items():
    assert str(t["subject"]) == "" and int(t["active"]) == 1 and int(t["disabled"]) == 1 and t["created_ts"], \
        f"placeholder #{tn}: {dict(t)}"
st_fb.adopt_board_thread(cid_vis_t, 102, "Real subject", f"{D1}T15:00:00+00:00")   # first sync's metadata refresh
_healed = next(t for t in st_fb.list_board_threads(cid_vis_t) if int(t["thread_num"]) == 102)
assert str(_healed["subject"]) == "Real subject" and int(_healed["disabled"]) == 1, \
    "sync's upsert must refresh metadata WITHOUT clearing the imported filter flag"
# a watch-style redundancy check: an entity-filtered WATCH never exports thread state even when its own
# lifecycle row carries the flag — nothing redundant travels
w_cid = st_fa.add_board_subscription("s", "424243", "redundant_watch", thread_num=424243)
st_fa.set_board_channel_disabled(w_cid, True)
st_fa.adopt_board_thread(w_cid, 424243, "Watched thread", f"{D1}T10:00:00+00:00")
st_fa.set_board_thread_disabled(w_cid, 424243, True)
watch_entry = next(s for s in mf.build_manifest(st_fa)["boards"]["subscriptions"] if s["alias"] == "redundant_watch")
assert set(watch_entry) == {"board", "thread_num", "alias", "disabled"} and watch_entry["disabled"] is True, \
    f"watch rows carry the entity flag only: {watch_entry}"

# G) validation pins for the new keys — hand-written shapes, DB-free
def _mf_min():
    return {"format": mf.FORMAT_MARKER, "format_version": mf.CURRENT_FORMAT_VERSION,
            "telegram": {"channels": []}, "boards": {"subscriptions": []}}


def _expect_bad51(data, needle):
    try:
        mf.validate_manifest(data)
        raise AssertionError(f"manifest guard {needle!r} must reject")
    except ConfigError as exc:
        assert needle in str(exc), (needle, str(exc))


_m = _mf_min()
_m["telegram"]["channels"].append({"tg_id": 1, "disabled": "yes"})
_expect_bad51(_m, "must be a boolean")
_m = _mf_min()
_m["boards"]["subscriptions"].append({"board": "s", "thread_num": 7, "alias": "wseven", "disabled_threads": [7]})
_expect_bad51(_m, "series rows only")
_m = _mf_min()
_m["boards"]["subscriptions"].append({"board": "s", "subject_filter": "f", "alias": "serx", "disabled_threads": [5, 5]})
_expect_bad51(_m, "lists the same thread twice")
_m = _mf_min()
_m["boards"]["subscriptions"].append({"board": "s", "subject_filter": "f", "alias": "sery", "disabled_threads": ["x"]})
_expect_bad51(_m, "positive integers")
_valid = _mf_min()
_valid["telegram"]["channels"].append({"tg_id": 2, "alias": "okchan", "disabled": True})
_valid["boards"]["subscriptions"].append({"board": "s", "subject_filter": "f", "alias": "serz", "disabled": True, "disabled_threads": [9]})
mf.validate_manifest(_valid)   # the fully-loaded shape validates clean

st_fa.close()
st_fb.close()
print("PASS v0.51 visibility filters (v0.55 collection semantics): additive disabled columns on channels/board_channels/board_threads"
      " (legacy DBs gain them at DEFAULT 0 — every row lands visible), orthogonal lifecycle state, metadata"
      " refreshes never erase flags; [x]/[ ] markers on both providers' subs header rows + board thread lines"
      " ([ ]/[inactive] combos included) with the aggregated listing inheriting them; default-all summarize"
      " CATCHES filtered scopes up ungated (zero file-existence gate, zero behavior change to collection)"
      " but never digests them — honest line + Done fragment, no file, zero LLM calls — while explicit"
      " view/summarize targets bypass with stderr narration; series thread gating drops"
      " filtered threads from prompt/tail with hidden-count annotations and an all-filtered period writes NO"
      " file; manifest v3 carries disabled/disabled_threads (present-only, watch-redundancy excluded), byte-"
      "deterministic, round-trips into placeholder lifecycle rows that survive sync healing, v2/v1 files refused")

# --- listing prettification pins: ellipsized titles + actionable-first nested topic order (pure DB) ----
TG_PT, TG_FO = 7301, 7302
LONG_TITLE = "A channel title long enough that the subscriptions table has to truncate it"
store.add_channel(TG_PT, None, LONG_TITLE)
store.set_channel_alias(TG_PT, "ellipsee")
# forum parent with two nested topics: one holds posts, one is empty — rows WITH content lead the block
# regardless of topic id order; empties follow by id (v0.40 state markers replace the old target hints)
store.add_channel(TG_FO, None, "Prettify Forum")
store.set_channel_alias(TG_FO, "prettify_forum")
store.replace_topics(TG_FO, [
    (7311, "Empty topic P", None, False, None),
    (7312, "Busy topic P", None, False, None),
])
assert store.insert_posts(TG_FO, [
    (1, "2026-12-20T10:00:00+00:00", "busy post one"),
    (2, "2026-12-20T10:01:00+00:00", "busy post two"),
    (3, "2026-12-20T10:02:00+00:00", "busy post three"),
]) == 3
assert store.record_thread_info(TG_FO, [(1, None, 7312), (2, None, 7312), (3, None, 7312)]) == 3

out_PT = io.StringIO()
with contextlib.redirect_stdout(out_PT):
    rc_PT = cli_mod.main(["telegram", "subscriptions", "--config", "config.toml"])
pt_lines = out_PT.getvalue().splitlines()
assert rc_PT == 0, (rc_PT, out_PT.getvalue()[:300])

# titles longer than the cell width show a visible ellipsis — never cut silently mid-word
ellip_row = next(ln for ln in pt_lines if (not ln.startswith("    ")) and "ellipsee" in ln)   # v0.51: header rows lead with a [x]/[ ] state marker inside the ALIAS cell
assert "…" in ellip_row and LONG_TITLE not in ellip_row and LONG_TITLE[:47] in ellip_row, ellip_row

# nested topic rows: topics with stored posts lead (count desc), empties follow by id — [x]/[ ] state markers replace the old target hints entirely
i_busy = next(i for i, ln in enumerate(pt_lines) if "#7312" in ln)
i_empty = next(i for i, ln in enumerate(pt_lines) if "#7311" in ln)
assert i_busy < i_empty, f"actionable topics must lead the nested block: {pt_lines[i_busy:i_empty + 1]}"
assert "3 post(s)" in pt_lines[i_busy] and "0 post(s)" in pt_lines[i_empty], (pt_lines[i_busy], pt_lines[i_empty])
assert "[x] #7312" in pt_lines[i_busy] and "[x] #7311" in pt_lines[i_empty] \
    and not any("target -c" in ln for ln in pt_lines), \
    f"state markers, no target hints: {pt_lines[i_busy:i_empty + 1]}"

# last block — leave the shared store as found anyway (removal cascades cached topics + stamped posts)
store.remove_channel(TG_PT)
store.remove_channel(TG_FO)
print("PASS listing prettification: ellipsis on truncated table titles; nested forum-topic rows sort"
      " actionable-first (post counts desc, empties by id)")

# --- CLI ergonomics pins: bare-invocation help, --config hard removal + env-driven discovery, --dry-run removals ----
# A) Bare invocations print their namespace's help with rc 0 (exploration-friendly); invalid choices
#    still die in argparse — the guard-loop entries above already pin that shape for specifiers.
for argv_bare, needle_bare in (([], "usage: tgdigest"), (["telegram"], "login"), (["board"], "subs"), (["board"], "--provider")):
    out_bare, err_bare = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out_bare), contextlib.redirect_stderr(err_bare):
        rc_bare = cli_mod.main(argv_bare)
    assert rc_bare == 0 and needle_bare in out_bare.getvalue() and err_bare.getvalue() == "", \
        (argv_bare, rc_bare, out_bare.getvalue()[:200])
try:
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        cli_mod.main(["telegramm"])   # a typo is still an invalid choice — help-printing never softens argparse errors
    raise AssertionError("invalid choice must stay rc 2")
except SystemExit as exc:
    assert exc.code == 2, exc.code

# A2) v0.41 hidden leaf aliases (sub/subs canonical): the old long names keep parsing and dispatching —
#     most of this suite still invokes them by their OLD names on purpose — but they never render in help,
#     and usage lines never enumerate choices (metavar COMMAND), so nothing leaks through either surface.
import re as _re_alias  # noqa: E402
p_alias, ns_alias = cli_mod._build_parser()
buf_top = io.StringIO()
p_alias.print_help(buf_top)
top_txt = buf_top.getvalue()
assert not _re_alias.search(r"(?m)^    (subscribe|subscriptions)\s", top_txt), \
    f"hidden legacy names must not appear as help entries: {top_txt}"
for _usage_p in (p_alias, *ns_alias.values()):
    _u = _usage_p.format_usage()
    assert "COMMAND" in _u and "{" not in _u, _u

# A3) v0.46 env surface: top-level help renders EVERY TGDIGEST_* override from the single cli._ENV_VARS
#     table, and a source-scanning drift guard keeps future vars honest — any variable mentioned anywhere in
#     library code must have exactly one table entry (and every entry must be real). Forget an entry => fails.
assert "environment variables" in top_txt, top_txt[:300]
for _name, _desc in cli_mod._ENV_VARS:
    assert f"  {_name}" in top_txt and _desc in top_txt, (_name, top_txt)
_env_src = set()
for _src_p in sorted(Path(cli_mod.__file__).parent.glob("*.py")):
    _env_src |= set(_re_alias.findall(r"\bTGDIGEST_[A-Z_]+\b", _src_p.read_text()))
_table_names = {n for n, _ in cli_mod._ENV_VARS}
assert _env_src == _table_names, \
    f"env-var drift: undocumented={_env_src - _table_names}, stale-docs={_table_names - _env_src}"

# B) Help wording pins (v0.57): --last-days still reads "ending yesterday", and NO parser renders a
#    --config entry anymore — the env-var table stays top-only, so namespace helps never mention
#    $TGDIGEST_CONFIG either (lean-namespace contract; A3 already pins every entry into the TOP epilog).
out_help = io.StringIO()
try:
    with contextlib.redirect_stdout(out_help):
        cli_mod.main(["telegram", "summarize", "--help"])
except SystemExit as exc:
    assert exc.code == 0, exc.code
h_txt = out_help.getvalue()
assert "ending yesterday" in h_txt and "$TGDIGEST_CONFIG" not in h_txt and "--config" not in h_txt, h_txt[:300]

# C) v0.57 HARD REMOVAL: --config died in argparse on EVERY path — top level, namespace and leaf
#    positions alike die with plain "unrecognized arguments" rc 2; no friendly interception exists.
#    Guards run against the REAL entry point (_real_cli_main), so the harness shim above can never
#    mask a regression that re-adds flag parsing. Config now arrives through $TGDIGEST_CONFIG only —
#    pinned end-to-end below, with the legacy `subscriptions` spelling proving byte-identical dispatch en route.
for _bad_argv in (
    ["--config", "emptycfg.toml", "subs"],                         # stray at top level, before the command
    ["--config", "emptycfg.toml"],                                 # bare stray — no command to rescue it
    ["telegram", "--config", "x.toml", "view", "-c", "@bigchan"],  # inside a namespace
    ["board", "--config", "x.toml", "subs"],                       # inside the board namespace
    ["telegram", "summarize", "--config", "globalcfg.toml", "--yesterday"],  # leaf position, among real flags
):
    try:
        _real_cli_main(_bad_argv)
    except SystemExit as exc:
        assert exc.code == 2, (_bad_argv, exc.code)
    else:
        raise AssertionError(f"stray --config must die in argparse rc 2: {_bad_argv}")

# env-driven discovery through the REAL entry point: both spellings of the global listing agree on it
_prev_env = os.environ.get("TGDIGEST_CONFIG")
os.environ["TGDIGEST_CONFIG"] = "emptycfg.toml"
try:
    out_tc, out_tc2 = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out_tc):
        rc_tc = _real_cli_main(["subscriptions"])   # legacy spelling — hidden alias normalizes
    with contextlib.redirect_stdout(out_tc2):
        rc_tc2 = _real_cli_main(["subs"])           # canonical twin — identical output proves one dispatch path
finally:
    if _prev_env is None:
        os.environ.pop("TGDIGEST_CONFIG", None)
    else:
        os.environ["TGDIGEST_CONFIG"] = _prev_env
assert rc_tc == 0 and "No subscriptions stored yet" in out_tc.getvalue(), out_tc.getvalue()
assert rc_tc2 == 0 and out_tc2.getvalue() == out_tc.getvalue(), (out_tc2.getvalue(), out_tc.getvalue())

# D) --dry-run on both unsub leaves: identical atomic validation, 'Would remove' reports, storage untouched.
Path("drycfg.toml").write_text("""\
[paths]
db = "dry_cli.db"
session = "dry_cli.session"
out_dir = "dry_out"
credentials = "dry_creds.toml"    # absent — removal is pure DB
""")
dstore = Store("dry_cli.db")
TG_D1 = 7401
dstore.add_channel(TG_D1, None, "Dry Run Chan")
dstore.set_channel_alias(TG_D1, "drychan")
assert dstore.insert_posts(TG_D1, [(1, "2026-12-20T10:00:00+00:00", "x")]) == 1
bd_did = dstore.add_board_subscription("s", "Dry thread", "dryseries")
dstore.adopt_board_thread(bd_did, 5001, "Dry thread", "2026-12-20T10:00:00+00:00")
assert dstore.add_board_posts(bd_did, [(5001, 11, "2026-12-20T10:00:00+00:00", "post one")]) == 1
dstore.add_board_subscription("s", "7402", "drywatch", thread_num=7402)

# telegram preview: whole-channel report + summary line; every stored row/post must survive the dry run
out_dryt, err_dryt = io.StringIO(), io.StringIO()
with contextlib.redirect_stdout(out_dryt), contextlib.redirect_stderr(err_dryt):
    rc_dryt = cli_mod.main(["telegram", "unsub", "--config", "drycfg.toml",
                            "-c", "drychan", "--dry-run"])
dt_txt = out_dryt.getvalue()
assert rc_dryt == 0 and err_dryt.getvalue() == "", (rc_dryt, dt_txt[:300])
assert "Would remove drychan (1 post(s))" in dt_txt and "Dry run — nothing removed" in dt_txt, dt_txt
rows_t = {int(r["tg_id"]): r for r in dstore.list_channels()}
assert TG_D1 in rows_t and int(rows_t[TG_D1]["post_count"]) == 1, f"dry run must delete nothing: {rows_t}"

# guards: bare unsub dies cleanly on BOTH sides (telegram in argparse — -c is required; board at
# runtime mirroring view's two-optional-flags guard); unknown specs stay atomic IN DRY MODE too
err_g = io.StringIO()
try:
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err_g):
        cli_mod.main(["telegram", "unsub", "--config", "drycfg.toml", "--dry-run"])
    raise AssertionError("bare telegram unsub must die in argparse — -c is required")
except SystemExit as exc:
    assert exc.code == 2, (exc.code, err_g.getvalue())
err_g0 = io.StringIO()
try:
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err_g0):
        cli_mod.main(["board", "unsub", "--config", "drycfg.toml"])
    raise AssertionError("bare board unsub must die in argparse — -c is required")
except SystemExit as exc:
    assert exc.code == 2 and "-c" in err_g0.getvalue(), (exc.code, err_g0.getvalue())
err_u = io.StringIO()
with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err_u):
    rc_u = cli_mod.main(["board", "unsub", "--config", "drycfg.toml", "-c", "nope", "--dry-run"])
assert rc_u == 2 and "nothing removed" in err_u.getvalue(), (rc_u, err_u.getvalue())
err_u2 = io.StringIO()
with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err_u2):
    rc_u2 = cli_mod.main(["telegram", "unsub", "--config", "drycfg.toml", "-c", "ghostchan9", "--dry-run"])
assert rc_u2 == 2 and "nothing removed" in err_u2.getvalue(), (rc_u2, err_u2.getvalue())

# board preview: kind-aware removal identities — the watch line carries [single] exactly like listings/views;
# subscription row, posts AND lifecycle rows all survive a two-spec dry run
out_dryb, err_dryb = io.StringIO(), io.StringIO()
with contextlib.redirect_stdout(out_dryb), contextlib.redirect_stderr(err_dryb):
    rc_dryb = cli_mod.main(["board", "unsub", "--config", "drycfg.toml",
                            "-c", "dryseries", "-c", "drywatch", "--dry-run"])
db_txt = out_dryb.getvalue()
assert rc_dryb == 0 and err_dryb.getvalue() == "", (rc_dryb, db_txt[:300])
assert "Would remove s/Dry thread [multi] (alias dryseries) — 1 post(s)" in db_txt, db_txt
assert "Would remove s/7402 [single] (alias drywatch)" in db_txt and "[inactive]" not in db_txt, db_txt
assert "Dry run — nothing removed" in db_txt, db_txt
assert len(dstore.board_posts(bd_did)) == 1 and len(dstore.list_board_threads(bd_did)) == 1, \
    f"dry run must cascade nothing: {db_txt[:200]}"
assert dstore.find_board_channel("s", "7402") is not None   # the watch sentinel still resolves

# real removals right after previews work unchanged — same kind-aware lines in REAL mode, honest cascades
out_rm1 = io.StringIO()
with contextlib.redirect_stdout(out_rm1):
    rc_rm1 = cli_mod.main(["board", "unsub", "--config", "drycfg.toml", "-c", "dryseries"])
assert rc_rm1 == 0 and "Removed s/Dry thread [multi] (alias dryseries) — 1 post(s)" in out_rm1.getvalue(), out_rm1.getvalue()
assert dstore.board_posts(bd_did) == [], "posts must really cascade after the real removal"
out_rm2 = io.StringIO()
with contextlib.redirect_stdout(out_rm2):
    rc_rm2 = cli_mod.main(["telegram", "unsub", "--config", "drycfg.toml", "-c", "drychan"])
assert rc_rm2 == 0 and "Removed drychan (1 post(s))" in out_rm2.getvalue(), out_rm2.getvalue()
dstore.close()

# E) Board provider flag `-p/--provider`: namespace-validated against boards.BOARD_PROVIDERS — the
#    explicit default is byte-identical to omitting it; an unregistered source dies in argparse rc 2.
out_pd, err_pd = io.StringIO(), io.StringIO()
with contextlib.redirect_stdout(out_pd), contextlib.redirect_stderr(err_pd):
    rc_pd0 = cli_mod.main(["board", "subscriptions", "--config", "drycfg.toml"])
out_pe, err_pe = io.StringIO(), io.StringIO()
with contextlib.redirect_stdout(out_pe), contextlib.redirect_stderr(err_pe):
    rc_pd1 = cli_mod.main(["board", "-p", "2ch", "subscriptions", "--config", "drycfg.toml"])
assert rc_pd0 == 0 and rc_pd1 == 0 and err_pd.getvalue() == "" and err_pe.getvalue() == "", (rc_pd0, rc_pd1)
assert out_pd.getvalue() == out_pe.getvalue(), "explicit -p 2ch must be byte-identical to the default"
err_pb = io.StringIO()
try:
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err_pb):
        cli_mod.main(["board", "-p", "4chan", "subscriptions", "--config", "drycfg.toml"])
    raise AssertionError("unregistered provider must stay rc 2 — argparse choices reject it before any work")
except SystemExit as exc:
    assert exc.code == 2 and "4chan" in err_pb.getvalue(), (exc.code, err_pb.getvalue())

# F) retired flags die in argparse outright — v0.50's unsub split took --remove/--dry-run off BOTH
#    providers' subs leaves (canonical AND hidden-legacy spellings alike); zero work runs either way.
for argv_dead in (["telegram", "subs", "--config", "drycfg.toml", "--remove", "x"],
                  ["telegram", "subscriptions", "--config", "drycfg.toml", "--dry-run"],
                  ["board", "subs", "--config", "drycfg.toml", "--remove", "x"],
                  ["board", "subscriptions", "--config", "drycfg.toml", "--dry-run"]):
    err_dead = io.StringIO()
    try:
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err_dead):
            cli_mod.main(argv_dead)
        raise AssertionError(f"retired subs flag must die in argparse: {argv_dead}")
    except SystemExit as exc:
        assert exc.code == 2, (exc.code, err_dead.getvalue())

print("PASS CLI ergonomics: bare invocations print namespace help (rc 0) while invalid choices stay rc 2;"
      " stray --config dies in plain argparse rc 2 on every path (hard-removal guards against the real"
      " entry point) while $TGDIGEST_CONFIG drives discovery end-to-end; --dry-run previews"
      " both unsub leaves atomically ('Would remove' lines, kind-aware watch identities, storage untouched);"
      " retired `subs --remove/--dry-run` flags die in argparse outright on both providers;"
      " board -p/--provider is namespace-validated — explicit 2ch byte-identical to the default, unregistered sources rc 2;"
      " top-level help carries the env-var reference (every TGDIGEST_* override rendered from one table) with a"
      " source-scanning drift guard keeping future vars honest")

# --- v0.47 `tgdigest cleanup`: retention prune across both providers, thread-record eviction, dry-run ----
# unit pins first — clock-free boundary semantics on their own store: strictly OLDER than the cutoff goes;
# a post sitting exactly AT the cutoff survives, and apply=False previews counts with zero writes.
with Store("cleanup_unit.db") as ustore:
    ustore.add_channel(7601, None, "Unit Chan")
    CUTOFF = "2026-01-15T00:00:00+00:00"
    ustore.insert_posts(7601, [
        (1, "2026-01-14T23:59:59+00:00", "older"),   # strictly older -> pruned
        (2, CUTOFF, "at cutoff"),                    # == cutoff -> KEPT (strictly-older semantics)
        (3, "2026-01-15T00:00:01+00:00", "newer"),   # kept
    ])
    dry_u = ustore.prune_older_than(CUTOFF, apply=False)
    assert dry_u == {"posts": 1, "board_posts": 0, "thread_records": 0}, f"dry counts: {dry_u}"
    assert [r["message_id"] for r in ustore.channel_posts(7601)] == [1, 2, 3], "apply=False must write nothing"
    real_u = ustore.prune_older_than(CUTOFF, apply=True)
    assert real_u["posts"] == 1 and [r["message_id"] for r in ustore.channel_posts(7601)] == [2, 3], real_u

# end-to-end fixture: telegram channel straddling the cutoff + users-cache row + a written digest artifact;
# board series with a mixed thread (record survives), an all-old thread and a FROZEN all-old thread (evicted);
# one watch whose only post is old — lifecycle evicted, subscription row itself untouched.
Path("cleancfg.toml").write_text("""\
[paths]
db = "cleanup.db"
session = "cleanup.session"
out_dir = "cleanup_out"
credentials = "cleanup_creds.toml"
""")
now_cl = dt.datetime.now(dt.timezone.utc)


def _old(days: int) -> str:
    return (now_cl - dt.timedelta(days=days)).isoformat()


Path("cleanup_out").mkdir(exist_ok=True)
digest_artifact = Path("cleanup_out/telegram_clchan_2026-01-01.md")
digest_artifact.write_text("# keep me — user artifact\n")

with Store("cleanup.db") as cstore:
    cstore.add_channel(7602, "clchanuser", "Cleanup Chan")
    cstore.set_channel_alias(7602, "clchan")
    cstore.insert_posts(7602, [
        (101, _old(60), "old a"), (102, _old(45), "old b"),
        (103, _old(3), "recent 1"), (104, _old(2), "recent 2"), (105, _old(1), "recent 3"),
    ])
    cstore.conn.execute("INSERT OR IGNORE INTO users (tg_id, username) VALUES (?, ?)", (99001, "cluser"))
    cstore.conn.commit()   # cache-once residue: cleanup must leave the users table alone
    cid_s = cstore.add_board_subscription("clboard", "cleanup thread", "clseries")
    cstore.adopt_board_thread(cid_s, 41, "Mixed Thread", _old(50))
    cstore.adopt_board_thread(cid_s, 42, "Dying Thread", _old(80))
    cstore.adopt_board_thread(cid_s, 43, "Frozen Thread", _old(90))
    cstore.set_board_thread_active(cid_s, 43, False)   # frozen + all-old: evicted just like any empty record
    cstore.add_board_posts(cid_s, [
        (41, 4101, _old(60), "old"), (41, 4102, _old(1), "recent"),
        (42, 4201, _old(70), "old"), (42, 4202, _old(55), "old"),
        (43, 4301, _old(85), "old"),
    ])
    cid_w = cstore.add_board_subscription("clboard", "44", "clwatch", thread_num=44)   # sentinel filter form
    cstore.adopt_board_thread(cid_w, 44, "Watched Thread", _old(95))
    cstore.add_board_posts(cid_w, [(44, 4401, _old(88), "old")])

out_cl = io.StringIO()
with contextlib.redirect_stdout(out_cl):
    rc_cl = cli_mod.main(["cleanup", "--config", "cleancfg.toml"])
assert rc_cl == 0, (rc_cl, out_cl.getvalue())
o_cl = out_cl.getvalue()
# expected: 2 old telegram posts; board prunes thread41's old + both of 42's + 43's + the watch's = 5;
# records evicted = threads left empty = {42, 43} series + {44} watch = 3 (thread 41 keeps its recent post)
assert "Pruned 2 telegram post(s) older than 30 days." in o_cl, o_cl
assert "Pruned 5 board post(s) older than 30 days, evicting 3 empty thread record(s)." in o_cl, o_cl
assert "Done: cleanup removed 7 post row(s); digests in out/ are untouched artifacts." in o_cl, o_cl

with Store("cleanup.db") as cstore:
    assert cstore.channel_alias(7602) == "clchan", "channel rows/tokens survive"
    assert [r["message_id"] for r in cstore.channel_posts(7602)] == [103, 104, 105], "recent posts survive"
    assert cstore.conn.execute("SELECT COUNT(*) FROM users WHERE tg_id = 99001").fetchone()[0] == 1, \
        "users cache is untouched by cleanup"
    survivors = {int(r["thread_num"]): str(r["subject"]) for r in cstore.list_board_threads(cid_s)}
    assert survivors == {41: "Mixed Thread"}, f"only the thread with a recent post keeps its record: {survivors}"
    aliases = {str(r["alias"]) for r in cstore.list_board_channels()}
    assert aliases == {"clseries", "clwatch"}, f"board subscriptions/tokens untouched: {aliases}"
assert digest_artifact.is_file(), "written digests are user artifacts — cleanup never touches them"

# idempotent rerun over the pruned store: honest nothing-to-prune note, rc 0 (everything left is recent)
out_cl2 = io.StringIO()
with contextlib.redirect_stdout(out_cl2):
    rc_cl2 = cli_mod.main(["cleanup", "--config", "cleancfg.toml"])
assert rc_cl2 == 0 and "Nothing to prune" in out_cl2.getvalue(), (rc_cl2, out_cl2.getvalue())

# CLI dry-run on a FRESH store with old data: exact preview counts (telegram + an evictable board thread)
# and zero writes anywhere — the destructive-surface house rule.
Path("cleandrycfg.toml").write_text("""\
[paths]
db = "cleanup_dry.db"
session = "cleanup_dry.session"
out_dir = "cleanup_dry_out"
credentials = "cleanup_dry_creds.toml"
""")
with Store("cleanup_dry.db") as dstore:
    dstore.add_channel(7603, None, "Dry Chan")
    dstore.insert_posts(7603, [(201, _old(65), "old"), (202, _old(2), "recent")])
    cid_d = dstore.add_board_subscription("clboard", "dry thread", "dryseries")
    dstore.adopt_board_thread(cid_d, 45, "Dry Thread", _old(91))
    dstore.add_board_posts(cid_d, [(45, 4501, _old(70), "old")])

out_dr = io.StringIO()
with contextlib.redirect_stdout(out_dr):
    rc_dr = cli_mod.main(["cleanup", "--dry-run", "--config", "cleandrycfg.toml"])
assert rc_dr == 0, (rc_dr, out_dr.getvalue())
o_dr = out_dr.getvalue()
assert "Would prune 1 telegram post(s) older than 30 days." in o_dr and \
       "evicting 1 empty thread record(s)" in o_dr and "Dry run — nothing deleted." in o_dr, o_dr
with Store("cleanup_dry.db") as dstore:
    assert [r["message_id"] for r in dstore.channel_posts(7603)] == [201, 202], "dry-run wrote nothing"
    assert {int(r["thread_num"]) for r in dstore.list_board_threads(cid_d)} == {45}, "nothing evicted in dry mode"

# --keep-days overrides the 30-day default: keep only the last day on the dry store (fresh, old data)
out_kd = io.StringIO()
with contextlib.redirect_stdout(out_kd):
    rc_kd = cli_mod.main(["cleanup", "--keep-days", "1", "--config", "cleandrycfg.toml"])
assert rc_kd == 0 and "Pruned 2 telegram post(s) older than 1 days." in out_kd.getvalue(), out_kd.getvalue()
with Store("cleanup_dry.db") as dstore:
    assert dstore.channel_posts(7603) == [], "--keep-days 1 prunes both posts (2 days old is older than 1)"
    assert {int(r["thread_num"]) for r in dstore.list_board_threads(cid_d)} == set(), "old thread record evicted at keep-days 1"
# --keep-days 0 is a clean rc-2, never a prune-everything
err_kd = io.StringIO()
with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err_kd):
    rc_kd0 = cli_mod.main(["cleanup", "--keep-days", "0", "--config", "cleandrycfg.toml"])
assert rc_kd0 == 2 and "at least 1" in err_kd.getvalue(), (rc_kd0, err_kd.getvalue())

# empty store honesty: the shared EMPTY config from section C — no rows to touch, clean rc-0 note
out_cl3 = io.StringIO()
with contextlib.redirect_stdout(out_cl3):
    rc_cl3 = cli_mod.main(["cleanup", "--config", "emptycfg.toml"])
assert rc_cl3 == 0 and "Nothing to prune" in out_cl3.getvalue(), (rc_cl3, out_cl3.getvalue())

print("PASS cleanup: strictly-older-than-cutoff retention prune across both providers in one all-or-nothing"
      " transaction (a post exactly AT the cutoff survives); emptied board thread records evicted — frozen and"
      " watch threads alike — while mixed-thread survivors keep cached subject/OP-time; subscriptions, tokens,"
      " users cache and out/ digest artifacts untouched; --dry-run previews exact counts with zero writes;"
      " idempotent nothing-to-prune rerun + empty-store honesty")

store.close()
print("ALL SMOKE TESTS PASSED")
