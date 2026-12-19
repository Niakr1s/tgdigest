package tgclient

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"

	"github.com/gotd/td/session"
)

// resilientStorage wraps gotd's file session with the one migration behavior
// the rewrite owes its users: a legacy Telethon-era session found at the same
// path is quarantined once to "<path>.legacy" (never overwritten), and the
// user signs in interactively again. gotd sessions are JSON blobs of
// session.Data — anything else living at the session path is foreign by
// definition.
type resilientStorage struct{ path string }

func newResilientStorage(path string) *resilientStorage { return &resilientStorage{path: path} }

var _ session.Storage = (*resilientStorage)(nil)

// LoadSession returns the stored blob, or session.ErrNotFound when there is
// no usable session (missing file, foreign format). Foreign files are moved
// aside once; a second encounter with an existing backup stays silent and
// leaves the file alone until the fresh login overwrites it.
func (s *resilientStorage) LoadSession(_ context.Context) ([]byte, error) {
	data, err := os.ReadFile(s.path)
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			return nil, session.ErrNotFound
		}
		return nil, err
	}

	var probe session.Data
	if json.Unmarshal(data, &probe) == nil {
		return data, nil // our format (an empty key inside simply means unauthorized)
	}

	s.quarantineLegacy()
	return nil, session.ErrNotFound
}

// StoreSession writes the blob atomically-ish with owner-only permissions:
// this file holds the account's authorization key (rule 11).
func (s *resilientStorage) StoreSession(_ context.Context, data []byte) error {
	if dir := filepath.Dir(s.path); dir != "" && dir != "." {
		if err := os.MkdirAll(dir, 0o700); err != nil {
			return fmt.Errorf("session directory: %w", err)
		}
	}
	f, err := os.OpenFile(s.path, os.O_WRONLY|os.O_CREATE|os.O_TRUNC, 0o600)
	if err != nil {
		return fmt.Errorf("session file: %w", err)
	}
	defer f.Close() //nolint:errcheck
	if _, err := f.Write(data); err != nil {
		return fmt.Errorf("session write: %w", err)
	}
	return nil
}

// quarantineLegacy moves a foreign session file aside exactly once. When the
// backup already exists, nothing happens — the old bytes are sacred and the
// stray file will be replaced by the next StoreSession anyway.
func (s *resilientStorage) quarantineLegacy() {
	bak := s.path + ".legacy"
	if _, err := os.Stat(bak); err == nil {
		return // backup exists: never overwrite user history
	}
	if err := os.Rename(s.path, bak); err != nil {
		fmt.Fprintf(os.Stderr, "warning: could not quarantine legacy session %s: %v\n", s.path, err)
		return
	}
	fmt.Fprintf(os.Stderr, "note: moved legacy Telethon-era session to %s — tgdigest now uses a gotd session; sign in once more (tgdigest login)\n", bak)
}
