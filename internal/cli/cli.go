// Package cli is tgdigest's command-line surface: per-subcommand flag parsing, the exit-code
// taxonomy (rule 10) and the orchestration of the store/fetch/digest/aliases layers. Go's flag
// package replaces argparse — usage text on bad input is native-Go flavored, but every exit
// code, artifact name and user-facing narration line matches the Python CLI verbatim.
package cli

import (
	"context"
	"errors"
	"flag"
	"fmt"
	"os"
	"strings"

	"tgdigest/internal/config"
	"tgdigest/internal/digest"
	"tgdigest/internal/fetch"
	"tgdigest/internal/periods"
	"tgdigest/internal/store"
	"tgdigest/internal/tgclient"
)

// Version is the binary version reported by --version; release builds stamp it with
// -ldflags "-X tgdigest/internal/cli.Version=1.0.0". The dev default marks an unreleased build
// (the Python side stays at 0.24.0 until the parity flip).
var Version = "dev"

const usageText = `usage: tgdigest [--version] <command> [arguments]

Download posts from Telegram channels and summarize them with a local LLM.

commands:
  login      create or refresh the Telegram session
  fetch      window import: download the newest posts of each target channel into the database (size = --limit or digest.fetch_limit; 0 = unlimited)
  update     catch-up: download every post missing since each stored channel's last sync — uncapped. Channels not in the database fail with a hint (use 'fetch -c' to import them first)
  topics     list a forum group's topics (subchats) live and cache their titles; use an id or alias as in 'summarize/view -c CHANNEL/TOPIC_ID' / '-c CHANNEL/TOPIC_ALIAS'
  view       print a channel's stored text posts to stdout, oldest first (media-only posts are skipped but counted; read-only — never fetches)
  summarize  write Markdown digests for a selection of days; targets are caught up from Telegram before digesting. Time selectors combine — each adds its days to the selection, overlaps dedupe; at least one is required. Default: one digest per day
  aliases    list stored channels/topics with their spec aliases; --fill generates the missing ones with the local LLM (username'd channels always get their username as alias)
  channels   list stored channels with post counts and freshness info; --remove deletes one

Run 'tgdigest <command> --help' for command-specific flags.`

// errUsage marks a flag-parse failure whose details the flag package already printed — no
// second "error:" line, exit code only (argparse parity: bad usage is always exit 2).
var errUsage = errors.New("usage error")

// Main runs one CLI invocation and returns its process exit code. argv excludes the program
// name. Every failure surfaces as a clean "error: ..." line — never a traceback (rule 10);
// a dead stdout pipe exits quietly with success, like Python's BrokenPipeError path.
func Main(argv []string) int {
	ctx := context.Background()

	if len(argv) == 0 {
		fmt.Fprint(os.Stderr, usageText+"\n")
		return 2 // argparse: a subcommand is required
	}
	switch argv[0] {
	case "--version":
		outLine("tgdigest " + Version)
		return 0
	case "-h", "--help":
		fmt.Fprint(os.Stdout, usageText+"\n")
		return 0
	}

	cmd, rest := argv[0], argv[1:]
	var rc int
	var err error
	switch cmd {
	case "login":
		rc, err = cmdLogin(ctx, rest)
	case "fetch":
		rc, err = cmdFetch(ctx, rest)
	case "update":
		rc, err = cmdUpdate(ctx, rest)
	case "topics":
		rc, err = cmdTopics(ctx, rest)
	case "view":
		rc, err = cmdView(ctx, rest)
	case "summarize":
		rc, err = cmdSummarize(ctx, rest)
	case "aliases":
		rc, err = cmdAliases(ctx, rest)
	case "channels":
		rc, err = cmdChannels(ctx, rest)
	default:
		fmt.Fprintf(os.Stderr, "tgdigest: unknown command %q\n\n%s\n", cmd, usageText)
		return 2
	}

	if err != nil {
		return mapError(err)
	}
	if pipeBroken {
		return 0 // run abandoned mid-write: exit quietly with success
	}
	return rc
}

// mapError renders a clean error line and picks the exit code: configuration/connection/period
// problems are exit 2 (rule 10); anything unexpected exits 1 — Go never prints tracebacks.
func mapError(err error) int {
	if errors.Is(err, errUsage) {
		return 2 // flag package already printed details + usage
	}
	outErrf("error: %v\n", err)
	switch {
	case config.IsConfigError(err), periods.IsPeriodError(err), isConnectError(err):
		return 2 // rule 10: configuration/connection/period problems are exit 2
	default:
		return 1
	}
}

func isConnectError(err error) bool {
	var ce *tgclient.ConnectError
	return errors.As(err, &ce)
}

// loadConfig resolves the --config value ("" = default ./config.json / TGDIGEST_CONFIG) and
// wires the batched alias-generation seam into both download modes — the best-effort LLM hook
// from stage 6; an unreachable server only warns during fetches, it never sinks a download.
func loadConfig(path string) (*config.Settings, error) {
	var settings *config.Settings
	var err error
	if path == "" {
		settings, err = config.Load(nil)
	} else {
		settings, err = config.Load(&path)
	}
	if err != nil {
		return nil, err
	}
	fetch.SetChat(func(ctx context.Context, systemPrompt, userContent string) (string, error) {
		return digest.Chat(ctx, *settings, systemPrompt, userContent)
	})
	return settings, nil
}

// startClient builds the Telegram client for a live command: connect, then authenticate —
// prompting interactively only when the stored session does not look authorized (the same
// "one login after the switch" contract Python's client.start() gave). Transport failures come
// back as *tgclient.ConnectError → clean exit 2.
func startClient(ctx context.Context, s config.Settings) (*tgclient.Client, error) {
	client, err := tgclient.New(s.Telegram)
	if err != nil {
		return nil, err // ConfigError: bad credentials/proxy — exit 2 before any socket
	}
	if err := client.Connect(ctx); err != nil {
		_ = client.Close()
		return nil, err
	}
	if err := client.Login(ctx, os.Stdin, os.Stdout); err != nil {
		_ = client.Close()
		return nil, err
	}
	return client, nil
}

// openStore opens the configured database (creating schema on first use), like Python's
// `with Store(settings.paths.db)` around every store-backed command.
func openStore(s *config.Settings) (*store.Store, error) {
	return store.Open(s.Paths.DB)
}

// ---------------------------------------------------------------------------
// flag-parsing helpers (native Go flag package standing in for argparse)
// ---------------------------------------------------------------------------

// repeatableFlag collects every occurrence of a repeated string option (-c/--channel, --remove).
type repeatableFlag []string

func (r *repeatableFlag) String() string { return strings.Join(*r, ",") }
func (r *repeatableFlag) Set(v string) error {
	*r = append(*r, v)
	return nil
}

// optionalInt distinguishes "flag absent" from an explicit 0 — --limit needs it (0 is a legal,
// meaningful window size: unlimited). Negative values are rejected later as a ConfigError,
// exactly where Python's _with_limit rejected them.
type optionalInt struct {
	set bool
	val int64
}

func (o *optionalInt) String() string {
	if o.set {
		return fmt.Sprintf("%d", o.val)
	}
	return ""
}
func (o *optionalInt) Set(v string) error {
	v = strings.TrimSpace(v)
	if v == "" {
		return fmt.Errorf("invalid integer value %q", v)
	}
	for i := 0; i < len(v); i++ { // digits with at most one leading sign — no floats, ever
		c := v[i]
		switch {
		case c >= '0' && c <= '9':
		case (c == '+' || c == '-') && i == 0:
		default:
			return fmt.Errorf("invalid integer value %q", v)
		}
	}
	var n int64
	if _, err := fmt.Sscanf(v, "%d", &n); err != nil {
		return fmt.Errorf("invalid integer value %q", v)
	}
	o.set = true
	o.val = n
	return nil
}

// runFlags parses argv with fs and runs fn on success. A help request exits 0 (the flag package
// already printed usage); any other parse failure becomes errUsage — details are on stderr, so
// the caller adds only the exit code. This is where argparse's "error: ..." + exit-2 behavior
// lands in native Go.
func runFlags(fs *flag.FlagSet, argv []string, fn func() (int, error)) (int, error) {
	err := fs.Parse(argv)
	if err != nil {
		if errors.Is(err, flag.ErrHelp) {
			return 0, nil // usage already printed
		}
		return 0, errUsage
	}
	return fn()
}

// newFlagSet builds a ContinueOnError set whose -h output mirrors the old subcommand help.
func newFlagSet(name, help string) *flag.FlagSet {
	fs := flag.NewFlagSet(name, flag.ContinueOnError)
	fs.Usage = func() {
		fmt.Fprintf(fs.Output(), "usage: tgdigest %s [options]\n\n%s\n\noptions:\n", name, help)
		fs.PrintDefaults()
	}
	return fs
}
