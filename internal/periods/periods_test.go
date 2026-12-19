package periods

import (
	"strings"
	"testing"
	"time"
)

// Fixed anchors keep every test deterministic across machines (no time.Now, no host TZ).
// 2026-12-16 is a Wednesday; its ISO week started Mon 2026-12-14 (= W51); last complete week =
// Mon 2026-12-07..Sun 2026-12-13 (W50). MSK is a fixed +03:00 zone (no DST surprises).
var anchorWed = time.Date(2026, 12, 16, 10, 30, 0, 0, time.UTC)

func msk() *time.Location { return time.FixedZone("MSK", 3*3600) }

func mustResolve(t *testing.T, sel Selection, now *time.Time) []Period {
	t.Helper()
	got, err := Resolve(sel, now)
	if err != nil {
		t.Fatalf("Resolve(%+v): unexpected error %v", sel, err)
	}
	return got
}

func wantErr(t *testing.T, sel Selection, now *time.Time, wantSubstr string) {
	t.Helper()
	got, err := Resolve(sel, now)
	if err == nil {
		t.Fatalf("Resolve(%+v): expected error containing %q, got %d periods", sel, wantSubstr, len(got))
	}
	if !IsPeriodError(err) {
		t.Fatalf("Resolve(%+v): error is not a *PeriodError: %v", sel, err)
	}
	if !strings.Contains(err.Error(), wantSubstr) {
		t.Fatalf("Resolve(%+v): error = %q, want it to contain %q", sel, err.Error(), wantSubstr)
	}
}

func labels(ps []Period) []string {
	out := make([]string, len(ps))
	for i, p := range ps {
		out[i] = p.Label
	}
	return out
}

func equalStrings(a, b []string) bool {
	if len(a) != len(b) {
		return false
	}
	for i := range a {
		if a[i] != b[i] {
			return false
		}
	}
	return true
}

func TestTodayAndYesterday(t *testing.T) {
	ps := mustResolve(t, Selection{Today: true}, &anchorWed)
	if len(ps) != 1 || ps[0].Label != "2026-12-16" || ps[0].Description != "Wed 2026-12-16" {
		t.Errorf("--today = %+v", ps)
	}
	if ps[0].StartUTC().Format(time.RFC3339) != "2026-12-16T00:00:00Z" {
		t.Errorf("start_utc = %s, want 2026-12-16T00:00:00Z", ps[0].StartUTC())
	}
	if ps[0].EndUTC().Format(time.RFC3339) != "2026-12-17T00:00:00Z" { // half-open: end exclusive
		t.Errorf("end_utc = %s", ps[0].EndUTC())
	}
	if ps[0].TZLabel != "UTC" {
		t.Errorf("tz_label = %q", ps[0].TZLabel)
	}

	ps = mustResolve(t, Selection{Yesterday: true}, &anchorWed)
	if len(ps) != 1 || ps[0].Label != "2026-12-15" {
		t.Errorf("--yesterday = %+v", ps)
	}
}

func TestDaySelector(t *testing.T) {
	ps := mustResolve(t, Selection{Day: "2026-12-10"}, &anchorWed)
	if len(ps) != 1 || ps[0].Label != "2026-12-10" {
		t.Errorf("--day = %+v", ps)
	}
	wantErr(t, Selection{Day: "2027-01-01"}, &anchorWed, "--day 2027-01-01 is in the future")
	wantErr(t, Selection{Day: "notadate"}, &anchorWed, `invalid --day value "notadate"`)
	// today itself is permissive for plain days (rule 5)
	if len(mustResolve(t, Selection{Day: "2026-12-16"}, &anchorWed)) != 1 {
		t.Error("--day = today should be allowed")
	}
}

func TestUnionDedupeAndSortOrder(t *testing.T) {
	// yesterday (Dec 15) + last_days=3 (Dec 15,14,13) + day Dec 13 -> union {13,14,15}, sorted+deduped
	ps := mustResolve(t, Selection{Yesterday: true, Day: "2026-12-13", LastDays: "3"}, &anchorWed)
	if got := labels(ps); !equalStrings(got, []string{"2026-12-13", "2026-12-14", "2026-12-15"}) {
		t.Errorf("union = %v", got)
	}
}

func TestNoSelectorsHelpError(t *testing.T) {
	wantErr(t, Selection{}, &anchorWed, periodHelp)
	if _, err := Resolve(Selection{}, &anchorWed); !IsPeriodError(err) {
		t.Fatalf("want PeriodError, got %v", err)
	}
}

func TestLastDaysBoundariesAndErrors(t *testing.T) {
	ps := mustResolve(t, Selection{LastDays: "1"}, &anchorWed)
	if len(ps) != 1 || ps[0].Label != "2026-12-15" { // yesterday only — today never included
		t.Errorf("--last-days 1 = %+v", ps)
	}
	ps = mustResolve(t, Selection{LastDays: "90"}, &anchorWed)
	if len(ps) != LastDaysCap || ps[0].Label != "2026-09-17" { // Dec 16 minus 90 complete days
		t.Errorf("--last-days 90 = %d periods, first=%s", len(ps), ps[0].Label)
	}
	wantErr(t, Selection{LastDays: "0"}, &anchorWed, "--last-days must be between 1 and 90 — got 0")
	wantErr(t, Selection{LastDays: "91"}, &anchorWed, "--last-days must be between 1 and 90 — got 91")
	wantErr(t, Selection{LastDays: "abc"}, &anchorWed, "--last-days expects a whole number of days")
	if _, err := Resolve(Selection{LastDays: "3"}, &time.Time{}); err != nil { // zero-value now must not panic (year 1 edge handled by Go)
		t.Logf("zero-now sanity: %v", err)
	}
}

func TestRangeSelectors(t *testing.T) {
	ps := mustResolve(t, Selection{RangeFrom: "2026-12-14", RangeTo: "2026-12-15"}, &anchorWed)
	if got := labels(ps); !equalStrings(got, []string{"2026-12-14", "2026-12-15"}) {
		t.Errorf("--from/--to = %v", got)
	}
	wantErr(t, Selection{RangeFrom: "2026-12-14"}, &anchorWed, "--from/--to are a pair — --to is missing")
	wantErr(t, Selection{RangeTo: "2026-12-14"}, &anchorWed, "--from/--to are a pair — --from is missing")
	wantErr(t, Selection{RangeFrom: "2026-12-15", RangeTo: "2026-12-14"}, &anchorWed, "is after --to")
	wantErr(t, Selection{RangeFrom: "2027-01-01", RangeTo: "2027-01-02"}, &anchorWed, "--from 2027-01-01 is in the future")
	wantErr(t, Selection{RangeFrom: "2026-12-15", RangeTo: "2027-01-02"}, &anchorWed, "--to 2027-01-02 is in the future")
	wantErr(t, Selection{RangeFrom: "2025-01-01", RangeTo: "2026-12-15"}, &anchorWed, "the cap is 365")

	// inclusive end boundary: a 1-day range still yields exactly one period
	ps = mustResolve(t, Selection{RangeFrom: "2026-12-16", RangeTo: "2026-12-16"}, &anchorWed)
	if len(ps) != 1 || ps[0].Label != "2026-12-16" {
		t.Errorf("single-day range = %+v", ps)
	}
}

func TestLastWeekSplitAndMerged(t *testing.T) {
	ps := mustResolve(t, Selection{LastWeek: true}, &anchorWed)
	if len(ps) != 7 {
		t.Fatalf("--last-week split = %d periods, want 7", len(ps))
	}
	got := labels(ps)
	if got[0] != "2026-12-07" || got[6] != "2026-12-13" {
		t.Errorf("week span = %s .. %s", got[0], got[6])
	}

	ps = mustResolve(t, Selection{LastWeek: true, Merged: true}, &anchorWed)
	if len(ps) != 1 || ps[0].Label != "2026-W50" {
		t.Fatalf("merged week = %+v", ps)
	}
	if !strings.Contains(ps[0].Description, "(ISO week 2026-W50)") {
		t.Errorf("description = %q", ps[0].Description)
	}
	if ps[0].StartUTC().Format(time.RFC3339) != "2026-12-07T00:00:00Z" ||
		ps[0].EndUTC().Format(time.RFC3339) != "2026-12-14T00:00:00Z" {
		t.Errorf("merged week bounds = %s .. %s", ps[0].StartUTC(), ps[0].EndUTC())
	}

	// explicit qualified weeks (incl. lenient forms) resolve to the same period as --last-week
	for _, spec := range []string{"2026-W50", "2026W50", "202650"} {
		p := mustResolve(t, Selection{Week: spec, Merged: true}, &anchorWed)
		if len(p) != 1 || p[0].Label != "2026-W50" {
			t.Errorf("--week %s = %+v", spec, p)
		}
	}
}

func TestWeekCompletenessAndGuidance(t *testing.T) {
	// in-progress week (this Monday 2026-12-14 == W51): rejected naming its end date
	wantErr(t, Selection{Week: "2026-W51"}, &anchorWed,
		"ISO week 2026-W51 has not completed yet (it ends on 2026-12-21) — only complete weeks can be summarized")
	// future week of a 53-week year also rejected as incomplete
	wantErr(t, Selection{Week: "2026-W53"}, &anchorWed, "has not completed yet")
	// nonexistent week: 2025 is a 52-week ISO year
	wantErr(t, Selection{Week: "2025-W53"}, &anchorWed, `ISO year 2025 has only 52 weeks — "2025-W53" doesn't exist`)
	// bare number: year-required guidance, never guessed
	wantErr(t, Selection{Week: "50"}, &anchorWed, "--week 50 is ambiguous — the year is required, e.g. --week 2026-W50")
	// garbage
	wantErr(t, Selection{Week: "weekend"}, &anchorWed, `invalid --week value "weekend"`)

	// ISO-week-count pins for the hand-rolled Thursday rule (2026 = 53 weeks since Jan 1 is a Thursday)
	if n := isoWeeksInYear(2026); n != 53 {
		t.Errorf("isoWeeksInYear(2026) = %d, want 53", n)
	}
	if n := isoWeeksInYear(2025); n != 52 {
		t.Errorf("isoWeeksInYear(2025) = %d, want 52", n)
	}
	// an older completed week of the same ISO year resolves normally (W49 = Mon 2026-11-30 .. Sun 2026-12-06)
	if p := mustResolve(t, Selection{Week: "2026-W49", Merged: true}, &anchorWed); len(p) != 1 || p[0].Label != "2026-W49" {
		t.Errorf("--week 2026-W49 = %+v", p)
	}
}

func TestMonthSelectors(t *testing.T) {
	ps := mustResolve(t, Selection{Month: "2026-11"}, &anchorWed)
	if len(ps) != 30 || ps[0].Label != "2026-11-01" || ps[29].Label != "2026-11-30" {
		t.Errorf("--month 2026-11 = %d periods (%s..%s)", len(ps), ps[0].Label, ps[len(ps)-1].Label)
	}

	pm := mustResolve(t, Selection{Month: "2026-11", Merged: true}, &anchorWed)
	if len(pm) != 1 || pm[0].Label != "2026-11" {
		t.Fatalf("merged month = %+v", pm)
	}
	if !strings.Contains(pm[0].Description, "(month 2026-11)") {
		t.Errorf("description = %q", pm[0].Description)
	}

	// lenient form resolves identically
	if p := mustResolve(t, Selection{Month: "202611", Merged: true}, &anchorWed); len(p) != 1 || p[0].Label != "2026-11" {
		t.Errorf("--month 202611 = %+v", p)
	}

	// leap February completeness
	if p := mustResolve(t, Selection{Month: "2024-02"}, &anchorWed); len(p) != 29 {
		t.Errorf("Feb 2024 = %d days, want 29", len(p))
	}

	// in-progress month rejected naming its end date (anchor is Dec 16, 2026)
	wantErr(t, Selection{Month: "2026-12"}, &anchorWed,
		"2026-12 has not ended yet (it ends on 2026-12-31) — only complete months can be summarized")
	wantErr(t, Selection{Month: "2027-01"}, &anchorWed, "has not ended yet")
	wantErr(t, Selection{Month: "2026-13"}, &anchorWed, `invalid --month value "2026-13"; no such month exists`)
	// bare month number: year-required guidance (example uses today's year-month, as in Python)
	wantErr(t, Selection{Month: "11"}, &anchorWed, "--month 11 is ambiguous — the year is required, e.g. --month 2026-12")
	wantErr(t, Selection{Month: "garbage"}, &anchorWed, `invalid --month value "garbage"; expected YYYY-MM`)
}

func TestLastMonthIncludesJanuaryRollback(t *testing.T) {
	ps := mustResolve(t, Selection{LastMonth: true}, &anchorWed) // anchor Dec 2026 -> November
	if len(ps) != 30 || ps[0].Label != "2026-11-01" {
		t.Errorf("--last-month = %d periods, first=%s", len(ps), ps[0].Label)
	}

	jan := time.Date(2027, 1, 5, 9, 0, 0, 0, time.UTC) // rolls back across the year boundary
	ps = mustResolve(t, Selection{LastMonth: true}, &jan)
	if len(ps) != 31 || ps[0].Label != "2026-12-01" || ps[30].Label != "2026-12-31" {
		t.Errorf("--last-month in Jan = %d periods (%s..%s)", len(ps), ps[0].Label, ps[len(ps)-1].Label)
	}
}

func TestMergedContiguityAndNaturalLabels(t *testing.T) {
	// gap -> clean error naming both dates, never a silently widened window
	wantErr(t, Selection{Today: true, Day: "2026-12-10", Merged: true}, &anchorWed,
		"--merged needs one contiguous span of days — there is a gap between 2026-12-10 and 2026-12-16")

	// contiguous short range -> first_last label + day count
	ps := mustResolve(t, Selection{Day: "2026-12-14", Yesterday: true, Today: true, Merged: true}, &anchorWed)
	if len(ps) != 1 || ps[0].Label != "2026-12-14_2026-12-16" {
		t.Fatalf("merged range = %+v", ps)
	}
	if !strings.Contains(ps[0].Description, "(3 days)") {
		t.Errorf("description = %q", ps[0].Description)
	}

	// single-day merged keeps the plain date label (natural form wins)
	ps = mustResolve(t, Selection{Today: true, Merged: true}, &anchorWed)
	if len(ps) != 1 || ps[0].Label != "2026-12-16" {
		t.Errorf("merged single day = %+v", ps)
	}
}

func TestLocalTimezoneConversion(t *testing.T) {
	nowMSK := time.Date(2026, 12, 16, 10, 30, 0, 0, msk()) // Wed 10:30 MSK == 07:30 UTC — same local date
	ps := mustResolve(t, Selection{Today: true}, &nowMSK)
	if len(ps) != 1 {
		t.Fatalf("MSK anchor = %+v", ps)
	}
	p := ps[0]
	if p.StartUTC().Format(time.RFC3339) != "2026-12-15T21:00:00Z" { // MSK midnight == previous day 21:00 UTC
		t.Errorf("start_utc = %s, want 2026-12-15T21:00:00Z", p.StartUTC())
	}
	if p.EndUTC().Format(time.RFC3339) != "2026-12-16T21:00:00Z" {
		t.Errorf("end_utc = %s", p.EndUTC())
	}
	if p.TZLabel != "MSK" {
		t.Errorf("tz_label = %q, want MSK", p.TZLabel)
	}
	if p.Label != "2026-12-16" { // label is the LOCAL wall-clock date
		t.Errorf("label = %q", p.Label)
	}

	// late-evening anchor near local midnight must not roll the date backwards
	late := time.Date(2026, 12, 16, 23, 59, 0, 0, msk())
	if p := mustResolve(t, Selection{Today: true}, &late); len(p) != 1 || p[0].Label != "2026-12-16" {
		t.Errorf("late-night anchor = %+v", p)
	}
}

func TestSplitBoundariesAreHalfOpen(t *testing.T) {
	// rule-4 re-verify: start inclusive / end exclusive on a daily period, consecutive periods meet exactly
	ps := mustResolve(t, Selection{RangeFrom: "2026-12-14", RangeTo: "2026-12-15"}, &anchorWed)
	if !ps[0].EndLocal.Equal(ps[1].StartLocal) {
		t.Errorf("periods do not meet: %s vs %s", ps[0].EndLocal, ps[1].StartLocal)
	}
	for _, p := range ps {
		if p.EndLocal.Sub(p.StartLocal) != 24*time.Hour {
			t.Errorf("%s spans %v, want exactly 24h (UTC arithmetic is DST-free)", p.Label, p.EndLocal.Sub(p.StartLocal))
		}
	}
}

func TestISOWeekArithmeticPins(t *testing.T) {
	cases := []struct {
		date     string // UTC midnight anchor
		wantYear int
		wantWeek int
	}{
		{"2026-12-07", 2026, 50}, // Monday of W50 (verified against the smoke harness expectation)
		{"2026-12-14", 2026, 51}, // thisMonday at the anchor
		{"2026-01-01", 2026, 1},  // Jan 1, 2026 is a Thursday -> W1 of 2026
		{"2027-01-01", 2026, 53}, // Friday Jan 1, 2027 -> the Thursday rule places it in ISO 2026-W53 (2026 is a 53-week year)
		{"2028-01-01", 2027, 52}, // Saturday Jan 1, 2028 -> belongs to the last week of ISO 2027 (a 52-week year)
	}
	for _, c := range cases {
		d, err := time.Parse(dateLayout, c.date)
		if err != nil {
			t.Fatal(err)
		}
		y, w := isoWeekYearNum(d)
		if y != c.wantYear || w != c.wantWeek {
			t.Errorf("isoWeekYearNum(%s) = %d-W%02d, want %d-W%02d", c.date, y, w, c.wantYear, c.wantWeek)
		}
	}
	if n := isoWeeksInYear(2027); n != 52 { // Jan 1, 2027 is a Friday -> neither Thursday nor Wednesday-in-leap-year -> 52 weeks
		t.Errorf("isoWeeksInYear(2027) = %d, want 52", n)
	}
}

func TestLocalTZSanity(t *testing.T) {
	loc := LocalTZ()
	if loc == nil {
		t.Fatal("LocalTZ() returned nil")
	}
	if s := loc.String(); s == "" && time.Now().Format("MST") == "" {
		t.Logf("LocalTZ unnamed: %v", loc) // cosmetic only — tz_label falls back to the offset rendering
	}
}
