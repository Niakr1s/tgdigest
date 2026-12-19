package cli

import (
	"errors"
	"fmt"
	"io"
	"os"
	"strings"
	"time"
	"unicode/utf8"
)

// pipeBroken records a dead stdout consumer (`| head`, a quitting pager). Writes are then
// swallowed and the run exits quietly with success — Python's BrokenPipeError contract, kept so
// viewer commands piped into early-exiting readers never spray EPIPE noise at shutdown.
var pipeBroken bool

func isBrokenPipe(err error) bool {
	return errors.Is(err, io.ErrClosedPipe) || strings.Contains(err.Error(), "broken pipe")
}

// outf writes to stdout, swallowing a broken pipe (the flag short-circuits every later write).
func outf(format string, args ...any) {
	if pipeBroken {
		return
	}
	if _, err := fmt.Fprintf(os.Stdout, format, args...); err != nil && isBrokenPipe(err) {
		pipeBroken = true
	}
}

// outLine writes one line to stdout (broken-pipe aware).
func outLine(s string) { outf("%s\n", s) }

// outErrf writes one line to stderr — errors always reach the user even when stdout died.
func outErrf(format string, args ...any) { fmt.Fprintf(os.Stderr, format, args...) }

// fmtTs renders a stored timestamp as compact 'YYYY-MM-DD HH:MM' in system-local time. The DB
// stores UTC only; every user-facing surface converts (same rendering as digest post stamps).
// nil renders "-" — the channels-table convention for "no posts yet".
func fmtTs(t *time.Time) string {
	if t == nil {
		return "-"
	}
	return t.Local().Format("2006-01-02 15:04")
}

// padRight/padLeft/truncateRunes count RUNES, matching Python's character-based f-string padding
// and slicing on non-ASCII titles (Cyrillic channel names must not gain stray spaces or lose
// characters mid-grapheme differently than the old CLI did).
func padRight(s string, w int) string {
	n := utf8.RuneCountInString(s)
	if n >= w {
		return s
	}
	return s + strings.Repeat(" ", w-n)
}

func padLeft(s string, w int) string {
	n := utf8.RuneCountInString(s)
	if n >= w {
		return s
	}
	return strings.Repeat(" ", w-n) + s
}

func truncateRunes(s string, n int) string {
	r := []rune(s)
	if len(r) <= n {
		return s
	}
	return string(r[:n])
}

// maxRuneLen returns the longest rune-length among vals (0 for none).
func maxRuneLen(vals ...string) int {
	m := 0
	for _, v := range vals {
		if n := utf8.RuneCountInString(v); n > m {
			m = n
		}
	}
	return m
}

// pathExists reports whether p names an existing file/directory. Any stat error counts as
// "absent" — the skip gate only cares that a previous run's artifact is really there.
func pathExists(p string) bool {
	_, err := os.Stat(p)
	return err == nil
}
