package periods

import (
	"strings"
	"testing"
	"time"
)

// Fixed anchors keep every test deterministic across machines (no time.Now, no host TZ).
// 2026-12-16 is a Wednesday. MSK is a fixed +03:00 zone (no DST surprises).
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
	// today itself is permissive for plain days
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

func TestMergedContiguityAndRangeLabels(t *testing.T) {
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

	// single-day merged keeps the plain date label
	ps = mustResolve(t, Selection{Today: true, Merged: true}, &anchorWed)
	if len(ps) != 1 || ps[0].Label != "2026-12-16" {
		t.Errorf("merged single day = %+v", ps)
	}

	// a full trailing week merges into one range period (no ISO-week special form anymore)
	ps = mustResolve(t, Selection{LastDays: "7", Merged: true}, &anchorWed)
	if len(ps) != 1 || ps[0].Label != "2026-12-09_2026-12-15" {
		t.Errorf("merged last-days 7 = %+v", ps)
	}
	if !strings.Contains(ps[0].Description, "(7 days)") {
		t.Errorf("description = %q", ps[0].Description)
	}
	if ps[0].StartUTC().Format(time.RFC3339) != "2026-12-09T00:00:00Z" ||
		ps[0].EndUTC().Format(time.RFC3339) != "2026-12-16T00:00:00Z" {
		t.Errorf("merged bounds = %s .. %s", ps[0].StartUTC(), ps[0].EndUTC())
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
	// start inclusive / end exclusive on a daily period, consecutive periods meet exactly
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

func TestLocalTZSanity(t *testing.T) {
	loc := LocalTZ()
	if loc == nil {
		t.Fatal("LocalTZ() returned nil")
	}
	if s := loc.String(); s == "" && time.Now().Format("MST") == "" {
		t.Logf("LocalTZ unnamed: %v", loc) // cosmetic only — tz_label falls back to the offset rendering
	}
}
