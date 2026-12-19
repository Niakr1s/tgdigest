// Package periods resolves digest time-selection flags into half-open local-midnight intervals.
//
// Selection model: every selector contributes calendar days to one deduped union; split mode returns
// daily Periods, --merged requires a contiguous selection and collapses it into ONE rolling period
// labeled with the plain date (single day) or an inclusive first_last range. The surface is
// day-based by product decision — there are no week/month selectors — which makes "complete period"
// structural: every selector yields fully-ended calendar days, except --today/--day which may
// deliberately include today. All arithmetic happens on pure UTC-midnight calendar values (DST-free);
// local midnights are constructed only at Period build time. No I/O — the anchor clock is injectable
// for tests.
package periods

import (
	"errors"
	"fmt"
	"maps"
	"os"
	"slices"
	"strconv"
	"strings"
	"time"
)

// PeriodError is a user-facing error about an invalid or unresolvable period selection. The CLI maps
// it to exit code 2, like Python's PeriodError did.
type PeriodError struct{ Msg string }

func (e *PeriodError) Error() string { return e.Msg }

// IsPeriodError reports whether err is a *PeriodError — the CLI's exit-2 predicate alongside ConfigError.
func IsPeriodError(err error) bool {
	var pe *PeriodError
	return errors.As(err, &pe)
}

const (
	LastDaysCap  = 90  // --last-days upper bound
	RangeSpanCap = 365 // --from/--to span cap

	dateLayout    = "2006-01-02"
	dayDescLayout = "Mon 2006-01-02" // abbreviated weekday, English like Python's C locale

	periodHelp = "specify at least one time selector: --today | --yesterday | --day YYYY-MM-DD | " +
		"--last-days N | --from D --to D"
	dateHelp = "expects YYYY-MM-DD (e.g. 2026-12-18)"
)

// Period is one resolved window. Start/End are aware local midnights; the *_UTC views are what DB
// range queries consume (UTC lives in the DB only, rendering stays local).
type Period struct {
	StartLocal  time.Time // inclusive, aware local midnight of the first day
	EndLocal    time.Time // exclusive, aware local midnight after the last day
	Label       string    // output-file part: "2026-12-18" or a "2026-12-01_2026-12-07" range
	Description string    // human-readable range for the digest header
	TZLabel     string    // display name of the timezone used
}

func (p Period) StartUTC() time.Time { return p.StartLocal.UTC() }
func (p Period) EndUTC() time.Time   { return p.EndLocal.UTC() }

// LocalTZ returns the system timezone best-effort. Go's time.Local already reflects $TZ and
// /etc/localtime at init, so an explicit LoadLocation only adds recovery for odd TZ strings.
func LocalTZ() *time.Location {
	if name := os.Getenv("TZ"); name != "" {
		if loc, err := time.LoadLocation(name); err == nil {
			return loc
		}
	}
	return time.Local
}

// Selection mirrors the summarize CLI's time-selector flags. An empty string means "flag absent";
// booleans mean presence.
type Selection struct {
	Today     bool   // --today (permissive: today may be selected)
	Yesterday bool   // --yesterday
	Day       string // --day YYYY-MM-DD (may include today)
	LastDays  string // --last-days N — complete days only: yesterday back to today-N, 1..90
	RangeFrom string // --from D (pair with RangeTo; inclusive start)
	RangeTo   string // --to D (inclusive end)
	Merged    bool   // collapse a contiguous selection into ONE rolling period
}

// Resolve turns the day selection in sel into periods. Default (split): one daily Period per
// selected day, chronological. With Merged: a single Period spanning the whole selection — days must
// be contiguous; the label is the plain date for a single-day window or an inclusive first_last
// range otherwise. now is injectable for tests; nil means "current time in LocalTZ".
func Resolve(sel Selection, now *time.Time) ([]Period, error) {
	var loc *time.Location
	var n time.Time
	if now == nil {
		loc = LocalTZ()
		n = time.Now().In(loc)
	} else {
		n = *now
		loc = n.Location() // Go times always carry a zone
	}

	today := calendarDay(n) // local wall-clock date as pure UTC midnight — all arithmetic stays DST-free
	days, err := selectedDays(sel, today)
	if err != nil {
		return nil, err
	}
	if len(days) == 0 {
		return nil, &PeriodError{Msg: periodHelp} // at least one selector is required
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

	var label, desc string
	if len(days) == 1 {
		label = startD.Format(dateLayout)
		desc = startD.Format(dayDescLayout)
	} else {
		baseDesc := fmt.Sprintf("%s – %s", startD.Format(dayDescLayout), lastD.Format(dayDescLayout)) // en dash, as in the Python header
		label = fmt.Sprintf("%s_%s", startD.Format(dateLayout), lastD.Format(dateLayout))
		desc = fmt.Sprintf("%s (%d days)", baseDesc, len(days))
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

// midnight rebuilds a UTC-midnight calendar value at local midnight in loc (the only place the real
// timezone enters).
func midnight(d time.Time, loc *time.Location) time.Time {
	return time.Date(d.Year(), d.Month(), d.Day(), 0, 0, 0, 0, loc)
}

func isoDate(value, flag string) (time.Time, error) {
	t, err := time.Parse(dateLayout, strings.TrimSpace(value)) // strict YYYY-MM-DD
	if err != nil {
		return time.Time{}, &PeriodError{Msg: fmt.Sprintf("invalid %s value %q; %s", flag, value, dateHelp)}
	}
	return t, nil
}
