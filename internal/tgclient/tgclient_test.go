package tgclient

import (
	"context"
	"errors"
	"io"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/gotd/td/session"
	"github.com/gotd/td/tgerr"

	"tgdigest/internal/config"
)

func TestNewRequiresCredentials(t *testing.T) {
	_, err := New(config.TelegramSettings{})
	if err == nil || !config.IsConfigError(err) {
		t.Fatalf("missing credentials = %v, want ConfigError", err)
	}
	for _, want := range []string{"api_id/api_hash missing", "TGDIGEST_API_ID"} {
		if !strings.Contains(err.Error(), want) {
			t.Errorf("message missing %q: %q", want, err.Error())
		}
	}

	c, err := New(config.TelegramSettings{APIID: 123, APIHash: "abc", Session: filepath.Join(t.TempDir(), "s.session")})
	if err != nil || c == nil {
		t.Fatalf("valid settings = %v (%v)", c, err)
	}
}

func TestConnectMessageProxyHint(t *testing.T) {
	base := errors.New("dial tcp: connection refused")
	set := config.TelegramSettings{Proxy: &config.Proxy{Scheme: "socks5", Host: "127.0.0.1", Port: 1080}}
	msg := connectMessage(set, base)
	if !strings.Contains(msg, "Could not reach Telegram") ||
		!strings.Contains(msg, "is your proxy socks5://127.0.0.1:1080 running and reachable?") {
		t.Errorf("with-proxy message = %q", msg)
	}
	msg = connectMessage(config.TelegramSettings{}, base)
	if strings.Contains(msg, "proxy") || !strings.Contains(msg, "connection refused") {
		t.Errorf("without-proxy message = %q", msg)
	}
	ce := &ConnectError{Msg: msg}
	if ce.Error() != msg {
		t.Errorf("ConnectError rendering broken")
	}
}

// ---------------------------------------------------------------------------
// resilient session storage
// ---------------------------------------------------------------------------

func TestResilientStorageRoundTrip(t *testing.T) {
	path := filepath.Join(t.TempDir(), "nested", "s.session") // parent dirs get created on store
	st := newResilientStorage(path)

	if _, err := st.LoadSession(context.Background()); !errors.Is(err, session.ErrNotFound) {
		t.Fatalf("missing file = %v, want ErrNotFound", err)
	}

	blob := gotdBlob(t, session.Data{AuthKey: make([]byte, 256), UserID: 42})
	if err := st.StoreSession(context.Background(), blob); err != nil {
		t.Fatalf("store: %v", err)
	}
	got, err := st.LoadSession(context.Background())
	if err != nil || string(got) != string(blob) {
		t.Errorf("round-trip = %q (%v)", got, err)
	}
	info, err := os.Stat(path)
	if err != nil || info.Mode().Perm() != 0o600 { // the session file holds the account key (rule 11)
		t.Errorf("session file mode = %v (err %v), want 0600", info.Mode().Perm(), err)
	}
}

// gotdBlob produces genuine gotd envelope bytes — {"Version":1,"Data":{...}}, exactly what
// telegram.Client stores through session.Loader. Test fixtures must match the real wire
// format: a flat blob unmarshals into an all-zero session.Data (unknown keys are ignored,
// no error) and silently reads as "unauthorized" — which is precisely the live bug this
// suite now pins: gotd's envelope hides AuthKey/UserID one level deep, and a freshly
// logged-in session legitimately has AuthKey but no UserID yet.
func gotdBlob(t *testing.T, d session.Data) []byte {
	t.Helper()
	mem := new(session.StorageMemory)
	if err := (&session.Loader{Storage: mem}).Save(context.Background(), &d); err != nil {
		t.Fatal(err)
	}
	b, err := mem.Bytes(nil)
	if err != nil {
		t.Fatal(err)
	}
	return b
}

func TestResilientStorageQuarantinesForeignFile(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "tgdigest.session")
	if err := os.WriteFile(path, []byte("SQLite format 3\000junk-not-json"), 0o644); err != nil {
		t.Fatal(err)
	}

	// capture the stderr note
	oldStderr := os.Stderr
	r, w, _ := os.Pipe()
	os.Stderr = w
	st := newResilientStorage(path)
	_, err := st.LoadSession(context.Background())
	w.Close()
	os.Stderr = oldStderr
	note, _ := io.ReadAll(r)

	if !errors.Is(err, session.ErrNotFound) {
		t.Errorf("foreign file = %v, want ErrNotFound (fresh start)", err)
	}
	if _, statErr := os.Stat(path); !errors.Is(statErr, os.ErrNotExist) {
		t.Errorf("foreign file still at session path after quarantine")
	}
	bak := path + ".legacy"
	data, readErr := os.ReadFile(bak)
	if readErr != nil || len(data) == 0 {
		t.Errorf("legacy bytes not preserved at %s: %v", bak, readErr)
	}
	if !strings.Contains(string(note), "moved legacy") {
		t.Errorf("quarantine note missing from stderr: %q", note)
	}

	// a second foreign file with the backup taken stays untouched and still means "fresh"
	if err := os.WriteFile(path, []byte("another-junk"), 0o644); err != nil {
		t.Fatal(err)
	}
	st2 := newResilientStorage(path)
	_, err = st2.LoadSession(context.Background()) // quarantineLegacy stays silent when the backup exists
	if !errors.Is(err, session.ErrNotFound) {
		t.Errorf("second foreign file = %v", err)
	}
	kept, _ := os.ReadFile(bak)
	if string(kept) != string(data) { // the original legacy bytes were never overwritten
		t.Errorf("legacy backup changed on second encounter")
	}
}

// ---------------------------------------------------------------------------
// authorization trust check (Login's no-probe contract)
// ---------------------------------------------------------------------------

func TestSessionLooksAuthorized(t *testing.T) {
	dir := t.TempDir()

	// the junk case quarantines with a stderr note — keep test output clean
	oldStderr := os.Stderr
	r, w, _ := os.Pipe()
	os.Stderr = w
	t.Cleanup(func() {
		w.Close()
		os.Stderr = oldStderr
		io.Copy(io.Discard, r) //nolint:errcheck
	})

	write := func(name string, data []byte) string {
		p := filepath.Join(dir, name)
		if err := os.WriteFile(p, data, 0o600); err != nil {
			t.Fatal(err)
		}
		return p
	}
	cases := []struct {
		name string
		data []byte // nil = no file at all
		want bool
	}{
		{"valid session", gotdBlob(t, session.Data{AuthKey: make([]byte, 256), UserID: 7}), true},
		// Regression (live bug): a freshly logged-in session carries AuthKey but no UserID yet —
		// gotd persists the id only once self-resolution runs. The old gate demanded both fields
		// AND misread the envelope's nesting, so every run after login re-prompted for credentials.
		{"key without user id", gotdBlob(t, session.Data{AuthKey: make([]byte, 16)}), true},
		{"user id without key", gotdBlob(t, session.Data{UserID: 7}), false},
		{"missing", nil, false},
		{"foreign junk", []byte("SQLite format 3"), false},
	}
	for _, c := range cases {
		path := ""
		if c.data != nil {
			path = write(c.name+".session", c.data)
		} else {
			path = filepath.Join(dir, "absent.session")
		}
		cl := &Client{settings: config.TelegramSettings{Session: path}}
		if got := cl.sessionLooksAuthorized(); got != c.want {
			t.Errorf("%s: authorized = %v, want %v", c.name, got, c.want)
		}
	}
}

// ---------------------------------------------------------------------------
// flood-wait retry loop
// ---------------------------------------------------------------------------

func TestCallWithFloodWaitRetries(t *testing.T) {
	attempts := 0
	got, err := callWithFloodWait(context.Background(), func() (string, error) {
		attempts++
		if attempts < 3 {
			return "", tgerr.New(420, "FLOOD_WAIT_0") // zero-second waits keep the test instant
		}
		return "done", nil
	})
	if err != nil || got != "done" || attempts != 3 {
		t.Errorf("retry loop = %q (%v) after %d attempts, want done/nil/3", got, err, attempts)
	}
}

func TestCallWithFloodWaitPropagatesOtherErrors(t *testing.T) {
	sentinel := errors.New("boom")
	_, err := callWithFloodWait(context.Background(), func() (int, error) { return 0, sentinel })
	if !errors.Is(err, sentinel) {
		t.Errorf("non-flood error = %v", err)
	}
}

func TestCallWithFloodWaitCtxCutsTheWait(t *testing.T) {
	ctx, cancel := context.WithTimeout(context.Background(), 50*time.Millisecond)
	defer cancel()
	start := time.Now()
	_, err := callWithFloodWait(ctx, func() (int, error) { return 0, tgerr.New(420, "FLOOD_WAIT_60") })
	if !errors.Is(err, context.DeadlineExceeded) {
		t.Errorf("cancel during wait = %v", err)
	}
	if elapsed := time.Since(start); elapsed > 5*time.Second {
		t.Errorf("wait not cut short: %v", elapsed)
	}
}
