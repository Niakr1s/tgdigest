// Package periods resolves digest time-selection flags into half-open local-midnight intervals.
//
// Port of tgdigest/periods.py (rule 4/5/6 territory): every selector contributes calendar days to
// one deduped union; split mode returns daily Periods, --merged requires a contiguous selection and
// returns one Period whose label takes its natural form. ISO weeks and calendar months must be
// complete — an in-progress or future week/month is rejected naming its end date; plain days may
// include today. All arithmetic happens on pure UTC-midnight calendar values (DST-free, mirroring
// Python's naive dt.date); local midnights are constructed only at Period build time. No I/O — the
// anchor clock is injectable for tests.
package periods

import (
	"errors"
	"fmt"
	"maps"
	"os"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"time"
)

// PeriodError is a user-facing error about an invalid or unresolvable period selection. The CLI
// maps it to exit code 2, like Python's PeriodError did.
type PeriodError struct{ Msg string }

func (e *PeriodError) Error() string { return e.Msg }

// IsPeriodError reports whether err is a *PeriodError — the CLI's exit-2 predicate alongside
// ConfigError.
func IsPeriodError(err error) bool {
	var pe *PeriodError
	return errors.As(err, &pe)
}

const (
	LastDaysCap  = 90  // --last-days upper bound
	RangeSpanCap = 365 // --from/--to span cap

	dateLayout    = "2006-01-02"
	dayDescLayout = "Mon 2006-01-02" // %a-style abbreviated weekday, English like Python's C locale

	periodHelp = "specify at least one time selector: --today | --yesterday | --day YYYY-MM-DD | " +
		"--last-days N | --from D --to D | --last-week | --week YYYY-Www | --month YYYY-MM | --last-month"
	dateHelp = "expects YYYY-MM-DD (e.g. 2026-12-18)"
)

var (
	weekRE     = regexp.MustCompile(`^(\d{4})-?W?(\d{1,2})$`) // lenient: "2026-W50", "2026W50", "202650"
	bareWeekRE = regexp.MustCompile(`^\d{1,3}$`)              // bare number -> year-required guidance, never guessed
	monthRE    = regexp.MustCompile(`^(\d{4})-?(\d{1,2})$`)   // lenient: "2026-11", "202611"
)

// Period is one resolved window. Start/End are aware local midnights; the *_UTC views are what DB
// range queries consume (rule 4: UTC lives in the DB only, rendering stays local).
type Period struct {
	StartLocal  time.Time // inclusive, aware local midnight of the first day
	EndLocal    time.Time // exclusive, aware local midnight after the last day
	Label       string    // output-file part: "2026-12-18", "2026-W50", "2026-11" or "2026-12-01_2026-12-07"
	Description string    // human-readable range for the digest header
	TZLabel     string    // display name of the timezone used
}

func (p Period) StartUTC() time.Time { return p.StartLocal.UTC() }
func (p Period) EndUTC() time.Time   { return p.EndLocal.UTC() }

// LocalTZ returns the system timezone best-effort. Go's time.Local already reflects $TZ and
// /etc/localtime at init, so an explicit LoadLocation only adds recovery for odd TZ strings —
// same outcome chain as Python's zoneinfo attempt order, fewer moving parts (approved simplification).
func LocalTZ() *time.Location {
	if name := os.Getenv("TZ"); name != "" {
		if loc, err := time.LoadLocation(name); err == nil {
			return loc
		}
	}
	return time.Local
}

// Selection mirrors the summarize CLI's time-selector flags. An empty string means "flag absent";
// booleans mean presence. (Python distinguishes None from "" for --from/--to; Go collapses both to
// unset, which only differs on inputs nobody sane types.)
type Selection struct {
	Today     bool   // --today (permissive: today may be selected)
	Yesterday bool   // --yesterday
	Day       string // --day YYYY-MM-DD (may include today)
	LastDays  string // --last-days N — complete days only: yesterday back to today-N, 1..90
	RangeFrom string // --from D (pair with RangeTo; inclusive start)
	RangeTo   string // --to D (inclusive end)
	LastWeek  bool   // --last-week (most recent COMPLETE ISO week)
	Week      string // --week YYYY-Www — year required, must be complete
	Month     string // --month YYYY-MM — must be complete
	LastMonth bool   // --last-month (previous calendar month; always complete)
	Merged    bool   // collapse a contiguous selection into ONE rolling period (rule 6)
}

// Resolve turns the day selection in sel into periods. Default (split): one daily Period per
// selected day, chronological. With Merged: a single Period spanning the whole selection — days
// must be contiguous, and the label takes its natural form when the window exactly matches one
// (single day -> date, exact ISO week -> YYYY-Www, exact calendar month -> YYYY-MM), otherwise an
// inclusive first_last range. now is injectable for tests; nil means "current time in LocalTZ".
func Resolve(sel Selection, now *time.Time) ([]Period, error) {
	var loc *time.Location
	var n time.Time
	if now == nil {
		loc = LocalTZ()
		n = time.Now().In(loc)
	} else {
		n = *now
		loc = n.Location() // Go times always carry a zone (Python's naive-datetime fallback is unrepresentable here)
	}

	today := calendarDay(n) // local wall-clock date as pure UTC midnight — all arithmetic stays DST-free
	days, err := selectedDays(sel, today)
	if err != nil {
		return nil, err
	}
	if len(days) == 0 {
		return nil, &PeriodError{Msg: periodHelp} // nothing was selected at least one selector is required
	}

	tzLabel := loc.String() // full zone name ("Europe/Moscow"), "MSK" for FixedZone, "UTC" otherwise
	if tzLabel == "" {
		tzLabel = n.Format("MST") // cosmetic fallback if a zone ever renders as no name at all
	}

	if !sel.Merged {
		out := make([]Period, 0, len(days))
		for _, d := range days {
			out = append(out, Period{
				StartLocal:  midnight(d, loc),
				EndLocal:    midnight(d.AddDate(0, 0, 1), loc),
				Label:       d.Format(dateLayout),
				Description: d.Format(dayDescLayout),
				TZLabel:     tzLabel,
			})
		}
		return out, nil
	}

	for i := 1; i < len(days); i++ { // merged requires one contiguous span of days — a gap is a clean error, never a silently widened window
		if int(days[i].Sub(days[i-1]).Hours()/24) != 1 {
			return nil, &PeriodError{Msg: fmt.Sprintf(
				"--merged needs one contiguous span of days — there is a gap between %s and %s",
				days[i-1].Format(dateLayout), days[i].Format(dateLayout))}
		}
	}

	startD, lastD := days[0], days[len(days)-1]
	endExcl := lastD.AddDate(0, 0, 1)
	nDays := len(days)
	baseDesc := fmt.Sprintf("%s – %s", startD.Format(dayDescLayout), lastD.Format(dayDescLayout)) // en dash, as in the Python header

	var label, desc string
	switch {
	case nDays == 1:
		label = startD.Format(dateLayout)
		desc = startD.Format(dayDescLayout)
	case nDays == 7 && isoWeekday(startD) == 1:
		y, w := isoWeekYearNum(startD)
		label = fmt.Sprintf("%d-W%02d", y, w)
		desc = fmt.Sprintf("%s (ISO week %s)", baseDesc, label)
	case startD.Day() == 1 && endExcl.Day() == 1 &&
		(endExcl.Year()-startD.Year())*12+(int(endExcl.Month())-int(startD.Month())) == 1:
		label = fmt.Sprintf("%d-%02d", startD.Year(), int(startD.Month()))
		desc = fmt.Sprintf("%s (month %s)", baseDesc, label)
	default:
		label = fmt.Sprintf("%s_%s", startD.Format(dateLayout), lastD.Format(dateLayout))
		desc = fmt.Sprintf("%s (%d days)", baseDesc, nDays)
	}

	return []Period{{
		StartLocal:  midnight(startD, loc),
		EndLocal:    midnight(endExcl, loc),
		Label:       label,
		Description: desc,
		TZLabel:     tzLabel,
	}}, nil
}

// selectedDays is the union of the days every selector contributes, sorted and deduped. Pure: the
// anchor date comes in explicitly; all validation errors are PeriodError with a fix in the message.
func selectedDays(sel Selection, today time.Time) ([]time.Time, error) {
	thisMonday := today.AddDate(0, 0, -(isoWeekday(today) - 1))
	days := map[string]time.Time{} // key: ISO date string (lexicographic == chronological)
	add := func(d time.Time) { days[d.Format(dateLayout)] = d }
	addSpan := func(first, last time.Time) {
		for d := first; !d.After(last); d = d.AddDate(0, 0, 1) {
			add(d)
		}
	}

	if sel.Today {
		add(today)
	}
	if sel.Yesterday {
		add(today.AddDate(0, 0, -1))
	}

	if sel.Day != "" {
		d, err := isoDate(sel.Day, "--day")
		if err != nil {
			return nil, err
		}
		if d.After(today) {
			return nil, &PeriodError{Msg: fmt.Sprintf("--day %s is in the future", d.Format(dateLayout))}
		}
		add(d)
	}

	if sel.LastDays != "" {
		n, err := strconv.Atoi(strings.TrimSpace(sel.LastDays))
		if err != nil {
			return nil, &PeriodError{Msg: fmt.Sprintf("--last-days expects a whole number of days, got %q", sel.LastDays)}
		}
		if n < 1 || n > LastDaysCap {
			return nil, &PeriodError{Msg: fmt.Sprintf("--last-days must be between 1 and %d — got %d", LastDaysCap, n)}
		}
		for i := 1; i <= n; i++ { // complete days only: yesterday back to today-N — today is never included here
			add(today.AddDate(0, 0, -i))
		}
	}

	fromSpec, toSpec := strings.TrimSpace(sel.RangeFrom), strings.TrimSpace(sel.RangeTo)
	if (fromSpec == "") != (toSpec == "") { // the pair semantics: one side without the other is an error
		missing := "--to"
		if fromSpec == "" { // only --to given -> --from is what's missing (and vice versa)
			missing = "--from"
		}
		return nil, &PeriodError{Msg: fmt.Sprintf(
			"--from/--to are a pair — %s is missing (e.g. --from 2026-12-01 --to 2026-12-07)", missing)}
	}
	if fromSpec != "" {
		dFrom, err := isoDate(fromSpec, "--from")
		if err != nil {
			return nil, err
		}
		dTo, err := isoDate(toSpec, "--to")
		if err != nil {
			return nil, err
		}
		if dFrom.After(today) {
			return nil, &PeriodError{Msg: fmt.Sprintf("--from %s is in the future", dFrom.Format(dateLayout))}
		}
		if dTo.After(today) {
			return nil, &PeriodError{Msg: fmt.Sprintf("--to %s is in the future", dTo.Format(dateLayout))}
		}
		if dFrom.After(dTo) {
			return nil, &PeriodError{Msg: fmt.Sprintf("--from %s is after --to %s", dFrom.Format(dateLayout), dTo.Format(dateLayout))}
		}
		span := int(dTo.Sub(dFrom).Hours()/24) + 1
		if span > RangeSpanCap {
			return nil, &PeriodError{Msg: fmt.Sprintf(
				"the range spans %d days — the cap is %d; narrow it or run it in parts", span, RangeSpanCap)}
		}
		addSpan(dFrom, dTo)
	}

	if sel.LastWeek {
		monday := thisMonday.AddDate(0, 0, -7) // most recent COMPLETE ISO week (this one may be in progress)
		addSpan(monday, monday.AddDate(0, 0, 6))
	}

	if sel.Week != "" {
		spec := strings.TrimSpace(sel.Week)
		if m := weekRE.FindStringSubmatch(spec); m != nil {
			y, _ := strconv.Atoi(m[1])
			w, _ := strconv.Atoi(m[2])
			maxW := isoWeeksInYear(y) // Go's time.Date accepts any year; the guard below rejects nonsense weeks uniformly
			if y < 1 || w < 1 || w > maxW {
				return nil, &PeriodError{Msg: fmt.Sprintf("ISO year %d has only %d weeks — %q doesn't exist", y, maxW, spec)}
			}
			monday := isoMondayOf(y, w)
			if !monday.Before(thisMonday) { // in-progress or future week: never a partial digest (rule 5)
				my, mw := isoWeekYearNum(monday)
				return nil, &PeriodError{Msg: fmt.Sprintf(
					"ISO week %d-W%02d has not completed yet (it ends on %s) — only complete weeks can be summarized",
					my, mw, monday.AddDate(0, 0, 7).Format(dateLayout))}
			}
			addSpan(monday, monday.AddDate(0, 0, 6))
		} else if bareWeekRE.MatchString(spec) { // bare number: year is required, never guessed against "the current year"
			iy, _ := isoWeekYearNum(thisMonday) // ISO year of this Monday (Python: this_monday.isocalendar()[0])
			exampleW := min(mustAtoi(spec), isoWeeksInYear(iy))
			return nil, &PeriodError{Msg: fmt.Sprintf(
				"--week %s is ambiguous — the year is required, e.g. --week %d-W%02d", spec, iy, exampleW)}
		} else {
			return nil, &PeriodError{Msg: fmt.Sprintf("invalid --week value %q; expected YYYY-Www (e.g. 2026-W50)", spec)}
		}
	}

	if sel.Month != "" {
		spec := strings.TrimSpace(sel.Month)
		if m := monthRE.FindStringSubmatch(spec); m != nil {
			y, _ := strconv.Atoi(m[1])
			mo, _ := strconv.Atoi(m[2])
			if y < 1 || mo < 1 || mo > 12 {
				return nil, &PeriodError{Msg: fmt.Sprintf("invalid --month value %q; no such month exists", spec)}
			}
			first := time.Date(y, time.Month(mo), 1, 0, 0, 0, 0, time.UTC)
			lastDay := first.AddDate(0, 1, -1) // day before next month's first == this month's last (leap years included)
			if !today.After(lastDay) {         // today <= last_day: in-progress or future month is rejected (rule 5)
				return nil, &PeriodError{Msg: fmt.Sprintf(
					"%d-%02d has not ended yet (it ends on %s) — only complete months can be summarized",
					y, mo, lastDay.Format(dateLayout))}
			}
			addSpan(first, lastDay)
		} else if allDigits(spec) {
			if n, err := strconv.Atoi(spec); err == nil && n >= 1 && n <= 12 { // bare month number: same year-required guidance
				return nil, &PeriodError{Msg: fmt.Sprintf(
					"--month %s is ambiguous — the year is required, e.g. --month %d-%02d", spec, today.Year(), int(today.Month()))}
			}
			return nil, &PeriodError{Msg: fmt.Sprintf("invalid --month value %q; expected YYYY-MM (e.g. 2026-11)", spec)}
		} else {
			return nil, &PeriodError{Msg: fmt.Sprintf("invalid --month value %q; expected YYYY-MM (e.g. 2026-11)", spec)}
		}
	}

	if sel.LastMonth {
		firstNow := time.Date(today.Year(), today.Month(), 1, 0, 0, 0, 0, time.UTC)
		prevLast := firstNow.AddDate(0, 0, -1) // rolls back across the January boundary naturally
		addSpan(time.Date(prevLast.Year(), prevLast.Month(), 1, 0, 0, 0, 0, time.UTC), prevLast)
	}

	out := make([]time.Time, 0, len(days))
	for _, k := range slices.Sorted(maps.Keys(days)) {
		out = append(out, days[k])
	}
	return out, nil
}

// calendarDay strips a local time down to its wall-clock date as pure UTC midnight.
func calendarDay(t time.Time) time.Time {
	return time.Date(t.Year(), t.Month(), t.Day(), 0, 0, 0, 0, time.UTC)
}

// midnight rebuilds a UTC-midnight calendar value at local midnight in loc (the only place the
// real timezone enters).
func midnight(d time.Time, loc *time.Location) time.Time {
	return time.Date(d.Year(), d.Month(), d.Day(), 0, 0, 0, 0, loc)
}

func isoDate(value, flag string) (time.Time, error) {
	t, err := time.Parse(dateLayout, strings.TrimSpace(value)) // strict YYYY-MM-DD; CPython's fromisoformat also accepts exotic compact/ISO forms — approved divergence
	if err != nil {
		return time.Time{}, &PeriodError{Msg: fmt.Sprintf("invalid %s value %q; %s", flag, value, dateHelp)}
	}
	return t, nil
}

func allDigits(s string) bool {
	if s == "" {
		return false
	}
	for i := 0; i < len(s); i++ {
		if s[i] < '0' || s[i] > '9' {
			return false
		}
	}
	return true
}

func mustAtoi(s string) int { // spec already matched ^\d{1,3}$ — cannot fail
	n, _ := strconv.Atoi(s)
	return n
}

// isoWeekday returns the ISO weekday: Monday=1 .. Sunday=7.
func isoWeekday(t time.Time) int {
	if wd := int(t.Weekday()); wd != 0 {
		return wd
	}
	return 7
}

// isoWeekYearNum returns the ISO year and week number of t via the Thursday rule: the ISO week is
// the one containing that year's first Thursday (equivalently, t's own Thursday). Jan 4 always
// falls in week 1, which anchors the week-1 Monday.
func isoWeekYearNum(t time.Time) (int, int) {
	thu := t.AddDate(0, 0, -(isoWeekday(t) - 4))
	y := thu.Year()
	jan4 := time.Date(y, time.January, 4, 0, 0, 0, 0, time.UTC)
	w1mon := jan4.AddDate(0, 0, -(isoWeekday(jan4) - 1))
	// Thursday - w1mon spans whole weeks plus a constant Mon->Thu offset of 3 days, so floor
	// division by 7 lands on the exact week index.
	return y, int(thu.Sub(w1mon)/(7*24*time.Hour)) + 1
}

// isoMondayOf returns the Monday of ISO year/week. Week bounds are checked by the caller.
func isoMondayOf(y, w int) time.Time {
	jan4 := time.Date(y, time.January, 4, 0, 0, 0, 0, time.UTC)
	w1mon := jan4.AddDate(0, 0, -(isoWeekday(jan4) - 1))
	return w1mon.AddDate(0, 0, (w-1)*7)
}

// isoWeeksInYear answers "how many ISO weeks does year y have?" — Dec 28 always falls in the last
// one, so its week number IS the count (mirrors Python's dt.date(y,12,28).isocalendar()[1]).
func isoWeeksInYear(y int) int {
	_, w := isoWeekYearNum(time.Date(y, time.December, 28, 0, 0, 0, 0, time.UTC))
	return w
}
