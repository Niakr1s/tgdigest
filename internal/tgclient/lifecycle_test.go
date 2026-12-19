package tgclient

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// TestNoRunAfterStart pins the gotd client lifecycle invariant that a live-login
// bug once violated: telegram.Client.Run may only drive a client that has NOT
// been started yet, but Client.Connect starts it (inner.Start). Any later Run
// call fails at runtime with "client is driven by Start ... client already
// started" — invisible offline, fatal on the first real login. This source scan
// keeps that mix-up from creeping back into any file of this package.
func TestNoRunAfterStart(t *testing.T) {
	entries, err := os.ReadDir(".") // tests run in the package directory
	if err != nil {
		t.Fatal(err)
	}
	for _, e := range entries {
		name := e.Name()
		if e.IsDir() || !strings.HasSuffix(name, ".go") || strings.HasSuffix(name, "_test.go") {
			continue
		}
		data, err := os.ReadFile(filepath.Join(".", name))
		if err != nil {
			t.Fatal(err)
		}
		if strings.Contains(string(data), ".inner.Run(") {
			t.Errorf("%s calls inner.Run — gotd rejects Run on an already-started client; "+
				"call the API directly (c.inner.API()) like every other helper here does", name)
		}
	}
}
