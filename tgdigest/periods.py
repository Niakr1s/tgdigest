"""Time-period resolution for digests, in the machine's local timezone.

All periods are half-open intervals [start_local, end_local) of aware local datetimes
(day periods are midnight-to-midnight; `--last-hours` periods are a rolling window ending at
`now`, so their bounds are clock times, not midnights).

Selection model: every time selector contributes calendar *days* to a set; a run digests their
union (overlapping/repeated selections dedupe). `--last-hours N` contributes one extra rolling
period `[now - N hours, now)` appended after the day periods (it cannot dedupe against days, so
an overlap digests the same posts twice, once per period). At least one selector is required —
the CLI never guesses a default window. By default each selected day becomes its own daily period
(one digest per day); `--merged` collapses a *contiguous* selection into a single period spanning
it (a gap under --merged is a clean error instead of silently widening the window; --merged with
--last-hours is rejected outright).

Completeness rules are per selector and survive from the old single-period model: ISO weeks and
calendar months must be complete (an in-progress or future week/month is rejected, naming its end
date); plain days may include today, exactly like `--today` always did. Weeks follow ISO 8601
(Monday–Sunday) and require an explicit year; bare numbers are refused with guidance, never guessed.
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
LAST_DAYS_CAP = 90
LAST_HOURS_CAP = 720  # 30 days of rolling window
RANGE_SPAN_CAP = 365
_PERIOD_HELP = (
    "specify at least one time selector: --today | --yesterday | --day YYYY-MM-DD | "
    "--last-days N | --last-hours N | --from D --to D | --last-week | --week YYYY-Www | "
    "--month YYYY-MM | --last-month"
)


@dataclass(frozen=True)
class Period:
    start_local: dt.datetime  # inclusive, aware local datetime (midnight for day periods)
    end_local: dt.datetime    # exclusive, aware local datetime (midnight after the last day, or `now`
    #                           for --last-hours rolling windows)
    label: str                # output-file part: "2026-12-18", "2026-W50", "2026-11",
    #                           "2026-12-01_2026-12-07" or "last-6h" (rolling --last-hours window)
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


def _week_label(monday: dt.date) -> str:
    iso_year, iso_week, _ = monday.isocalendar()
    return f"{iso_year}-W{iso_week:02d}"


def _span_days(first: dt.date, last: dt.date) -> list[dt.date]:
    """Inclusive list of calendar days from `first` to `last`."""
    return [first + dt.timedelta(days=i) for i in range((last - first).days + 1)]


def _iso_date(value, flag: str) -> dt.date:
    try:
        return dt.date.fromisoformat(str(value).strip())
    except ValueError:
        raise PeriodError(f"invalid {flag} value {value!r}; {_DATE_HELP}") from None


def _selected_days(args, today: dt.date) -> list[dt.date]:
    """Union of the days every selector in `args` contributes, sorted and deduped.

    Pure: takes the anchor date explicitly; all validation errors are PeriodError with a fix in
    the message (rule 10 style). Any selector that yields zero valid days is impossible — each
    valid one adds at least one day — so an empty result means nothing was selected.
    """
    this_monday = today - dt.timedelta(days=today.weekday())
    days: set[dt.date] = set()

    if getattr(args, "today", False):
        days.add(today)
    if getattr(args, "yesterday", False):
        days.add(today - dt.timedelta(days=1))

    day_v = getattr(args, "day", None)
    if day_v:
        d = _iso_date(day_v, "--day")
        if d > today:
            raise PeriodError(f"--day {d} is in the future")
        days.add(d)

    last_days_v = getattr(args, "last_days", None)
    if last_days_v is not None:
        try:
            n = int(last_days_v)
        except (TypeError, ValueError):
            raise PeriodError(f"--last-days expects a whole number of days, got {last_days_v!r}") from None
        if not 1 <= n <= LAST_DAYS_CAP:
            raise PeriodError(f"--last-days must be between 1 and {LAST_DAYS_CAP} — got {n}")
        for i in range(1, n + 1):  # complete days only: yesterday back to today-N
            days.add(today - dt.timedelta(days=i))

    from_v = getattr(args, "range_from", None)
    to_v = getattr(args, "range_to", None)
    if (from_v is None) != (to_v is None):
        missing = "--to" if from_v is not None else "--from"
        raise PeriodError(f"--from/--to are a pair — {missing} is missing "
                          "(e.g. --from 2026-12-01 --to 2026-12-07)")
    if from_v:
        d_from = _iso_date(from_v, "--from")
        d_to = _iso_date(to_v, "--to")
        if d_from > today:
            raise PeriodError(f"--from {d_from} is in the future")
        if d_to > today:
            raise PeriodError(f"--to {d_to} is in the future")
        if d_from > d_to:
            raise PeriodError(f"--from {d_from} is after --to {d_to}")
        span = (d_to - d_from).days + 1
        if span > RANGE_SPAN_CAP:
            raise PeriodError(
                f"the range spans {span} days — the cap is {RANGE_SPAN_CAP}; "
                "narrow it or run it in parts"
            )
        days.update(_span_days(d_from, d_to))

    if getattr(args, "last_week", False):
        monday = this_monday - dt.timedelta(weeks=1)
        days.update(_span_days(monday, monday + dt.timedelta(days=6)))

    week_v = getattr(args, "week", None)
    if week_v:
        spec = str(week_v).strip()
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
        days.update(_span_days(monday, monday + dt.timedelta(days=6)))

    month_v = getattr(args, "month", None)
    if month_v:
        spec = str(month_v).strip()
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
        days.update(_span_days(dt.date(iso_year, month_no, 1), last_day))

    if getattr(args, "last_month", False):
        first_now = today.replace(day=1)
        prev_last = first_now - dt.timedelta(days=1)
        days.update(_span_days(prev_last.replace(day=1), prev_last))

    return sorted(days)


def resolve_periods(args, *, now: dt.datetime | None = None) -> list[Period]:
    """Resolve the day selection in `args` into periods.

    Default (split): one daily Period per selected day, chronological — each gets its own digest
    file via the usual `<label>` naming (`YYYY-MM-DD`). With `--merged`: a single Period spanning
    the whole selection; the days must be contiguous, and the label takes its natural form when
    the window exactly matches one (single day → date, exact ISO week → `YYYY-Www`, exact calendar
    month → `YYYY-MM`), otherwise an inclusive `first_last` range.

    `args` is any object exposing the selector attributes (today/yesterday/day/last_days/
    last_hours/range_from/range_to/last_week/week/month/last_month/merged — missing ones read as
    unset). `--last-hours N` adds one rolling period `[now - N hours, now)` after the day periods;
    it is rejected under `--merged` (a rolling window has no contiguous day span).
    `now` is injectable for tests; when omitted, the current time in the system timezone is used.
    """
    if now is None:
        tz = local_tz()
        now = dt.datetime.now(tz)
    else:
        tz = now.tzinfo or local_tz()

    last_hours_v = getattr(args, "last_hours", None)
    hour_period: Period | None = None
    if last_hours_v is not None:
        try:
            n = int(last_hours_v)
        except (TypeError, ValueError):
            raise PeriodError(f"--last-hours expects a whole number of hours, got {last_hours_v!r}") from None
        if not 1 <= n <= LAST_HOURS_CAP:
            raise PeriodError(f"--last-hours must be between 1 and {LAST_HOURS_CAP} — got {n}")
        if getattr(args, "merged", False):
            raise PeriodError("--last-hours is a rolling window ending at now — it cannot be combined "
                              "with --merged (which needs one contiguous span of days)")
        hour_period = Period(
            start_local=now - dt.timedelta(hours=n),
            end_local=now,
            label=f"last-{n}h",
            description=f"last {n} hour{'s' if n != 1 else ''}: "
                        f"{now - dt.timedelta(hours=n):%Y-%m-%d %H:%M} – {now:%Y-%m-%d %H:%M}",
            tz_label=getattr(tz, "key", None) or (now.strftime("%Z") if now else str(tz)),
            hour_window=True,
        )

    days = _selected_days(args, now.date())
    if not days and hour_period is None:
        raise PeriodError(_PERIOD_HELP)

    tz_label = getattr(tz, "key", None) or (now.strftime("%Z") if now else str(tz))

    if not getattr(args, "merged", False):
        periods = [
            Period(
                start_local=_midnight(d, tz),
                end_local=_midnight(d + dt.timedelta(days=1), tz),
                label=d.isoformat(),
                description=f"{d:%a %Y-%m-%d}",
                tz_label=tz_label,
            )
            for d in days
        ]
        if hour_period is not None:
            periods.append(hour_period)
        return periods

    # merged: one period over the whole (contiguous) selection
    for prev, cur in zip(days, days[1:]):
        if (cur - prev).days != 1:
            raise PeriodError(
                f"--merged needs one contiguous span of days — there is a gap between {prev} and {cur}"
            )
    start_d = days[0]
    last_d = days[-1]
    end_excl = last_d + dt.timedelta(days=1)
    n = len(days)
    base_desc = f"{start_d:%a %Y-%m-%d} – {last_d:%a %Y-%m-%d}"

    if n == 1:
        label, description = start_d.isoformat(), f"{start_d:%a %Y-%m-%d}"
    elif n == 7 and start_d.weekday() == 0:
        label = _week_label(start_d)
        description = f"{base_desc} (ISO week {label})"
    elif start_d.day == 1 and end_excl.day == 1 \
            and (end_excl.year - start_d.year) * 12 + (end_excl.month - start_d.month) == 1:
        label = f"{start_d.year}-{start_d.month:02d}"
        description = f"{base_desc} (month {label})"
    else:
        label = f"{start_d.isoformat()}_{last_d.isoformat()}"
        description = f"{base_desc} ({n} days)"

    return [
        Period(
            start_local=_midnight(start_d, tz),
            end_local=_midnight(end_excl, tz),
            label=label,
            description=description,
            tz_label=tz_label,
        )
    ]