"""Time-period resolution for digests, in the machine's local timezone.

All periods are half-open intervals [start_local, end_local) of aware local datetimes
(day periods are midnight-to-midnight; `--last-hours` periods are a rolling window ending at
`now`, so their bounds are clock times, not midnights).

Selection model (v0.63): exactly ONE time selector per run — zero or two or more is a clean
PeriodError, never a union. Each selector expands to one daily Period per selected day (one
digest per day), except `--last-hours N` which yields a single rolling period `[now - N hours,
now)`. `--last-days`/`--last-weeks`/`--last-months` take any N >= 1 (no caps); `--today` and
`--yesterday` are shortcuts for the current and previous calendar day.

Completeness rules survive from the old model: ISO weeks and calendar months must be complete
(an in-progress or future week/month is rejected, naming its end date); plain days may include
today. Weeks follow ISO 8601 (Monday–Sunday) and require an explicit year; bare numbers are
refused with guidance, never guessed.
"""

from __future__ import annotations

import calendar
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
MONTH_RE = re.compile(r"^(\d{4})-?(\d{1,2})$")
_DATE_HELP = "expects YYYY-MM-DD (e.g. 2026-12-18)"
_PERIOD_HELP = (
    "specify exactly one time selector: --today | --yesterday | --day YYYY-MM-DD | "
    "--week YYYY-Www | --month YYYY-MM | --range FROM TO | --last-hours N | --last-days N | "
    "--last-weeks N | --last-months N"
)


@dataclass(frozen=True)
class Period:
    start_local: dt.datetime  # inclusive, aware local datetime (midnight for day periods)
    end_local: dt.datetime    # exclusive, aware local datetime (midnight after the last day, or `now`
    #                           for --last-hours rolling windows)
    label: str                # output-file part: "2026-12-18" or "last-6h" (rolling --last-hours window)
    description: str          # human-readable range for the digest header
    tz_label: str             # display name of the timezone used
    hour_window: bool = False  # True for a --last-hours rolling window — such periods have no
    #                           stable date label, so callers bypass the skip-if-exists gate for them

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


def _span_days(first: dt.date, last: dt.date) -> list[dt.date]:
    """Inclusive list of calendar days from `first` to `last`."""
    return [first + dt.timedelta(days=i) for i in range((last - first).days + 1)]


def _iso_date(value, flag: str) -> dt.date:
    try:
        return dt.date.fromisoformat(str(value).strip())
    except ValueError:
        raise PeriodError(f"invalid {flag} value {value!r}; {_DATE_HELP}") from None


def _positive_int(value, flag: str) -> int:
    """A --last-* count: a whole number >= 1 (no cap)."""
    try:
        n = int(value)
    except (TypeError, ValueError):
        raise PeriodError(f"{flag} expects a whole number, got {value!r}") from None
    if n < 1:
        raise PeriodError(f"{flag} must be at least 1 — got {n}")
    return n


def _day_periods(days: list[dt.date], tz: dt.tzinfo, tz_label: str) -> list[Period]:
    """One daily Period per selected day, chronological."""
    return [
        Period(
            start_local=_midnight(d, tz),
            end_local=_midnight(d + dt.timedelta(days=1), tz),
            label=d.isoformat(),
            description=f"{d:%a %Y-%m-%d}",
            tz_label=tz_label,
        )
        for d in days
    ]


def _resolve_week(spec, today: dt.date, this_monday: dt.date) -> list[dt.date]:
    """One completed ISO week (Monday–Sunday), year required."""
    spec = str(spec).strip()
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
    return _span_days(monday, monday + dt.timedelta(days=6))


def _resolve_month(spec, today: dt.date) -> list[dt.date]:
    """One completed calendar month, year required."""
    spec = str(spec).strip()
    match = MONTH_RE.match(spec)
    if not match:
        if spec.isdigit() and 1 <= int(spec) <= 12:
            raise PeriodError(
                f"--month {spec} is ambiguous — the year is required, "
                f"e.g. --month {today.year}-{today.month:02d}"
            )
        raise PeriodError(f"invalid --month value {spec!r}; expected YYYY-MM (e.g. 2026-11)")
    iso_year, month_no = int(match.group(1)), int(match.group(2))
    try:
        last_day = dt.date(iso_year, month_no, calendar.monthrange(iso_year, month_no)[1])
    except ValueError:
        raise PeriodError(f"invalid --month value {spec!r}; no such month exists") from None
    if today <= last_day:
        raise PeriodError(
            f"{iso_year}-{month_no:02d} has not ended yet (it ends on {last_day:%Y-%m-%d}) "
            "— only complete months can be summarized"
        )
    return _span_days(dt.date(iso_year, month_no, 1), last_day)


def _week_label(monday: dt.date) -> str:
    iso_year, iso_week, _ = monday.isocalendar()
    return f"{iso_year}-W{iso_week:02d}"


def resolve_periods(args, *, now: dt.datetime | None = None) -> list[Period]:
    """Resolve exactly one time selector in `args` into periods.

    `args` is any object exposing the selector attributes (today/yesterday/day/week/month/
    range/last_hours/last_days/last_weeks/last_months — missing ones read as unset). Day-like
    selectors yield one daily Period per selected day; `--last-hours` yields one rolling
    `[now - N hours, now)` Period. `now` is injectable for tests; when omitted, the current
    time in the system timezone is used.
    """
    if now is None:
        tz = local_tz()
        now = dt.datetime.now(tz)
    else:
        tz = now.tzinfo or local_tz()
    today = now.date()
    this_monday = today - dt.timedelta(days=today.weekday())
    tz_label = getattr(tz, "key", None) or (now.strftime("%Z") if now else str(tz))

    present = [name for name in ("today", "yesterday")
               if getattr(args, name, None)]
    present += [name for name in ("day", "week", "month", "range",
                                 "last_hours", "last_days", "last_weeks", "last_months")
                if getattr(args, name, None) is not None]
    if len(present) != 1:
        if not present:
            raise PeriodError(_PERIOD_HELP)
        raise PeriodError(
            f"specify exactly one time selector — got {len(present)} ({', '.join('--' + n.replace('_', '-') for n in present)})"
        )
    selector = present[0]

    if selector == "today":
        return _day_periods([today], tz, tz_label)
    if selector == "yesterday":
        return _day_periods([today - dt.timedelta(days=1)], tz, tz_label)
    if selector == "day":
        d = _iso_date(getattr(args, "day"), "--day")
        if d > today:
            raise PeriodError(f"--day {d} is in the future")
        return _day_periods([d], tz, tz_label)
    if selector == "week":
        return _day_periods(_resolve_week(getattr(args, "week"), today, this_monday), tz, tz_label)
    if selector == "month":
        return _day_periods(_resolve_month(getattr(args, "month"), today), tz, tz_label)
    if selector == "range":
        raw = getattr(args, "range")
        if not isinstance(raw, (list, tuple)) or len(raw) != 2:
            raise PeriodError("--range expects exactly two dates: --range FROM TO (e.g. --range 2026-12-14 2026-12-15)")
        d_from = _iso_date(raw[0], "--range")
        d_to = _iso_date(raw[1], "--range")
        if d_from > today:
            raise PeriodError(f"--range start {d_from} is in the future")
        if d_to > today:
            raise PeriodError(f"--range end {d_to} is in the future")
        if d_from > d_to:
            raise PeriodError(f"--range start {d_from} is after --range end {d_to}")
        return _day_periods(_span_days(d_from, d_to), tz, tz_label)
    if selector == "last_hours":
        n = _positive_int(getattr(args, "last_hours"), "--last-hours")
        return [Period(
            start_local=now - dt.timedelta(hours=n),
            end_local=now,
            label=f"last-{n}h",
            description=f"last {n} hour{'s' if n != 1 else ''}: "
                        f"{now - dt.timedelta(hours=n):%Y-%m-%d %H:%M} – {now:%Y-%m-%d %H:%M}",
            tz_label=tz_label,
            hour_window=True,
        )]
    if selector == "last_days":
        n = _positive_int(getattr(args, "last_days"), "--last-days")
        # complete days only: yesterday back to today-N
        return _day_periods([today - dt.timedelta(days=i) for i in range(n, 0, -1)], tz, tz_label)
    if selector == "last_weeks":
        n = _positive_int(getattr(args, "last_weeks"), "--last-weeks")
        last_complete_monday = this_monday - dt.timedelta(weeks=1)
        first_monday = last_complete_monday - dt.timedelta(weeks=n - 1)
        return _day_periods(_span_days(first_monday, last_complete_monday + dt.timedelta(days=6)), tz, tz_label)
    # last_months: the last N complete calendar months (the current month never counts)
    n = _positive_int(getattr(args, "last_months"), "--last-months")
    first_year, first_month = today.year, today.month
    for _ in range(n):
        first_month -= 1
        if first_month == 0:
            first_month, first_year = 12, first_year - 1
    prev_last = dt.date(today.year, today.month, 1) - dt.timedelta(days=1)
    return _day_periods(_span_days(dt.date(first_year, first_month, 1), prev_last), tz, tz_label)
