"""Time-period resolution for digests, in the machine's local timezone.

All periods are half-open intervals [start_local, end_local) of aware local
midnights. Weeks follow ISO 8601 (Monday–Sunday) and must be *complete*: an
in-progress or future week is rejected instead of producing a partial digest.
"""

from __future__ import annotations

import datetime as dt
import os
import re
import zoneinfo
from dataclasses import dataclass
from pathlib import Path


class PeriodError(Exception):
    """User-facing error about an invalid or unresolvable period selection."""


WEEK_RE = re.compile(r"^(\d{4})-?W?(\d{1,2})$")
_BARE_WEEK_RE = re.compile(r"^\d{1,3}$")
_DATE_HELP = "--day expects YYYY-MM-DD (e.g. 2026-12-18)"
_PERIOD_HELP = "specify exactly one period: --today | --yesterday | --day YYYY-MM-DD | --last-week | --week YYYY-Www"


@dataclass(frozen=True)
class Period:
    start_local: dt.datetime  # inclusive, aware local midnight of the first day
    end_local: dt.datetime    # exclusive, aware local midnight after the last day
    label: str                # output-file part: "2026-12-18" or "2026-W50"
    description: str          # human-readable range for the digest header
    tz_label: str             # display name of the timezone used

    @property
    def start_utc(self) -> dt.datetime:
        return self.start_local.astimezone(dt.timezone.utc)

    @property
    def end_utc(self) -> dt.datetime:
        return self.end_local.astimezone(dt.timezone.utc)


def local_tz() -> dt.tzinfo:
    """Best-effort system timezone as a proper ZoneInfo when possible.

    Falls back to the fixed-offset zone of `datetime.now().astimezone()` — exact
    except across DST transitions inside the summarized window.
    """
    name = os.environ.get("TZ")
    if name:
        try:
            return zoneinfo.ZoneInfo(name)
        except Exception:  # noqa: BLE001 — e.g. POSIX-style "UTC+3" strings
            pass
    try:
        target = str(Path("/etc/localtime").resolve())
        marker = "/zoneinfo/"
        if marker in target:
            return zoneinfo.ZoneInfo(target.split(marker, 1)[1])
    except Exception:  # noqa: BLE001
        pass
    return dt.datetime.now().astimezone().tzinfo or dt.timezone.utc


def _midnight(date: dt.date, tz: dt.tzinfo) -> dt.datetime:
    return dt.datetime.combine(date, dt.time.min, tzinfo=tz)


def _week_label(monday: dt.date) -> str:
    iso_year, iso_week, _ = monday.isocalendar()
    return f"{iso_year}-W{iso_week:02d}"


def is_stale(last_fetched_at: str | None, period_end_local: dt.datetime) -> bool:
    """True when a channel hasn't been fetched since the period ended (or ever).

    Message ids are monotonic per channel, so one incremental fetch made at/after
    the period end guarantees every post of that period is in the database.
    """
    if not last_fetched_at:
        return True
    try:
        fetched = dt.datetime.fromisoformat(last_fetched_at)
    except ValueError:
        return True  # unparseable → treat as stale (safe side)
    if fetched.tzinfo is None:
        fetched = fetched.replace(tzinfo=dt.timezone.utc)
    return fetched < period_end_local


def resolve_period(args, *, now: dt.datetime | None = None) -> Period:
    """Resolve exactly one of the period flags into a Period.

    `args` is any object exposing today/yesterday/day/last_week/week attributes
    (the argparse namespace provides these dests). `now` is injectable for tests;
    when omitted, the current time in the system timezone is used.
    """
    if now is None:
        tz = local_tz()
        now = dt.datetime.now(tz)
    else:
        tz = now.tzinfo or local_tz()
    today = now.date()

    choices = {name: getattr(args, name, None) for name in ("today", "yesterday", "day", "last_week", "week")}
    chosen = [key for key, value in choices.items() if value]
    if len(chosen) != 1:
        raise PeriodError(_PERIOD_HELP)
    kind, value = chosen[0], choices[chosen[0]]

    this_monday = today - dt.timedelta(days=today.weekday())

    if kind == "today":
        start_d, end_d = today, today + dt.timedelta(days=1)
        label = start_d.isoformat()
        description = f"{start_d:%a %Y-%m-%d} (today)"
    elif kind == "yesterday":
        day = today - dt.timedelta(days=1)
        start_d, end_d = day, day + dt.timedelta(days=1)
        label = day.isoformat()
        description = f"{start_d:%a %Y-%m-%d} (yesterday)"
    elif kind == "day":
        try:
            day = dt.date.fromisoformat(str(value).strip())
        except ValueError:
            raise PeriodError(f"invalid --day value {value!r}; {_DATE_HELP}") from None
        if day > today:
            raise PeriodError(f"--day {day} is in the future")
        start_d, end_d = day, day + dt.timedelta(days=1)
        label = day.isoformat()
        description = f"{start_d:%a %Y-%m-%d}"
    elif kind == "last_week":
        start_d, end_d = this_monday - dt.timedelta(weeks=1), this_monday
        label = _week_label(start_d)
        last_day = end_d - dt.timedelta(days=1)
        description = f"{start_d:%a %Y-%m-%d} – {last_day:%a %Y-%m-%d} (last complete week, ISO {label})"
    else:  # kind == "week": explicit year required, must be complete
        spec = str(value).strip()
        match = WEEK_RE.match(spec)
        if not match:
            if _BARE_WEEK_RE.match(spec):
                iso_year_now = this_monday.isocalendar()[0]
                max_weeks_now = dt.date(iso_year_now, 12, 28).isocalendar()[1]
                example_w = min(int(spec), max_weeks_now)
                raise PeriodError(
                    f"--week {spec} is ambiguous — the year is required, "
                    f"e.g. --week {iso_year_now}-W{example_w:02d}"
                )
            raise PeriodError(f"invalid --week value {spec!r}; expected YYYY-Www (e.g. 2026-W50)")
        iso_year, week_no = int(match.group(1)), int(match.group(2))
        try:
            monday = dt.date.fromisocalendar(iso_year, week_no, 1)
        except ValueError:
            max_weeks = dt.date(iso_year, 12, 28).isocalendar()[1]
            raise PeriodError(f"ISO year {iso_year} has only {max_weeks} weeks — {spec!r} doesn't exist") from None
        if monday >= this_monday:
            end_of_target = monday + dt.timedelta(weeks=1)
            label_now = _week_label(monday)
            raise PeriodError(
                f"ISO week {label_now} has not completed yet (it ends on {end_of_target:%Y-%m-%d}) "
                "— only complete weeks can be summarized"
            )
        start_d, end_d = monday, monday + dt.timedelta(weeks=1)
        label = _week_label(start_d)
        last_day = end_d - dt.timedelta(days=1)
        description = f"{start_d:%a %Y-%m-%d} – {last_day:%a %Y-%m-%d} (ISO week {label})"

    tz_label = getattr(tz, "key", None) or (now.strftime("%Z") if now else str(tz))
    return Period(
        start_local=_midnight(start_d, tz),
        end_local=_midnight(end_d, tz),
        label=label,
        description=description,
        tz_label=tz_label,
    )
