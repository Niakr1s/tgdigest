package config

import (
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

const fullJSON = `{
  "telegram": {
    "api_id": 12345,
    "api_hash": "deadbeef",
    "proxy": "socks5://user:pass@127.0.0.1:1080"
  },
  "llm": {
    "base_url": "http://127.0.0.1:9/v1",
    "model": "test-model",
    "temperature": 0.5,
    "max_tokens": 100,
    "timeout_seconds": 30
  },
  "digest": {
    "per_post_char_limit": 500,
    "fetch_limit": 50
  },
  "paths": {
    "db": "test.db",
    "session": "test.session",
    "out_dir": "testdata-out"
  }
}`

func writeCfg(t *testing.T, content string) string {
	t.Helper()
	p := filepath.Join(t.TempDir(), "config.json")
	if err := os.WriteFile(p, []byte(content), 0o644); err != nil {
		t.Fatal(err)
	}
	return p
}

func sptr(s string) *string { return &s }

// isolateEnv clears every TGDIGEST_* variable for the duration of a test and
// restores the prior state afterwards. Overrides may pin empty values too —
// they behave as "unset" everywhere in Load, same as the Python tool.
func isolateEnv(t *testing.T, overrides map[string]string) {
	t.Helper()
	type pair struct{ k, v string }
	var saved []pair
	for _, kv := range os.Environ() {
		if k, v, _ := strings.Cut(kv, "="); strings.HasPrefix(k, "TGDIGEST_") {
			saved = append(saved, pair{k, v})
		}
	}
	t.Cleanup(func() {
		for _, kv := range os.Environ() {
			if k, _, _ := strings.Cut(kv, "="); strings.HasPrefix(k, "TGDIGEST_") {
				os.Unsetenv(k)
			}
		}
		for _, p := range saved {
			os.Setenv(p.k, p.v)
		}
	})
	for k, v := range overrides {
		os.Setenv(k, v)
	}
}

func strPtr(s *string) string {
	if s == nil {
		return "<nil>"
	}
	return *s
}

// proxyDesc renders a proxy for readable test failures (pointers as addresses).
func proxyDesc(p *Proxy) string {
	if p == nil {
		return "<nil>"
	}
	return fmt.Sprintf("%s://%s:%d user=%s pass=%s", p.Scheme, p.Host, p.Port, strPtr(p.User), strPtr(p.Pass))
}

func TestLoadFull(t *testing.T) {
	isolateEnv(t, nil)
	p := writeCfg(t, fullJSON)
	s, err := Load(&p)
	if err != nil {
		t.Fatalf("Load: %v", err)
	}

	if s.Telegram.APIID != 12345 || s.Telegram.APIHash != "deadbeef" {
		t.Errorf("telegram creds = %d/%q", s.Telegram.APIID, s.Telegram.APIHash)
	}
	if !s.Telegram.Configured() {
		t.Error("expected Configured() true")
	}
	pr := s.Telegram.Proxy
	if pr == nil || pr.Scheme != "socks5" || pr.Host != "127.0.0.1" || pr.Port != 1080 ||
		strPtr(pr.User) != "user" || strPtr(pr.Pass) != "pass" {
		t.Errorf("proxy = %s", proxyDesc(pr))
	}
	if s.LLM.BaseURL != "http://127.0.0.1:9/v1" || s.LLM.Model != "test-model" ||
		s.LLM.Temperature != 0.5 || s.LLM.MaxTokens != 100 || s.LLM.TimeoutSeconds != 30 {
		t.Errorf("llm = %+v", s.LLM)
	}
	if s.Digest.PerPostCharLimit != 500 || s.Digest.FetchLimit != 50 {
		t.Errorf("digest = %+v", s.Digest)
	}
	if s.Paths.DB != "test.db" || s.Telegram.Session != "test.session" || s.Paths.OutDir != "testdata-out" {
		t.Errorf("paths/session = %q/%q/%q session=%q", s.Paths.DB, s.Paths.OutDir, "", s.Telegram.Session)
	}
	if s.ConfigPath != p {
		t.Errorf("ConfigPath = %q, want %q", s.ConfigPath, p)
	}
}

func TestDefaultsEmptyObject(t *testing.T) {
	isolateEnv(t, nil)
	p := writeCfg(t, `{}`)
	s, err := Load(&p)
	if err != nil {
		t.Fatalf("Load: %v", err)
	}
	if s.LLM.BaseURL != defaultBaseURL || s.LLM.Model != defaultModel ||
		s.LLM.Temperature != 0.2 || s.LLM.MaxTokens != 0 || s.LLM.TimeoutSeconds != 180 {
		t.Errorf("llm defaults = %+v", s.LLM)
	}
	if s.Digest.PerPostCharLimit != 0 || s.Digest.FetchLimit != 200 {
		t.Errorf("digest defaults = %+v", s.Digest)
	}
	if s.Paths.DB != "tgdigest.db" || s.Telegram.Session != "tgdigest.session" || s.Paths.OutDir != "out" {
		t.Errorf("path defaults = %q/%q/%q", s.Paths.DB, s.Telegram.Session, s.Paths.OutDir)
	}
	if s.Telegram.Proxy != nil {
		t.Errorf("proxy should be nil, got %+v", s.Telegram.Proxy)
	}
	if s.Telegram.Configured() {
		t.Error("empty config must not report Configured()")
	}
}

// Explicit zeros that differ from the defaults must survive (pointer fields).
func TestExplicitZeroValues(t *testing.T) {
	isolateEnv(t, nil)
	p := writeCfg(t, `{
      "llm": {"temperature": 0, "timeout_seconds": 0},
      "digest": {"fetch_limit": 0}
    }`)
	s, err := Load(&p)
	if err != nil {
		t.Fatalf("Load: %v", err)
	}
	if s.LLM.Temperature != 0 || s.LLM.TimeoutSeconds != 0 || s.Digest.FetchLimit != 0 {
		t.Errorf("explicit zeros lost: temp=%v timeout=%v fetch=%d", s.LLM.Temperature, s.LLM.TimeoutSeconds, s.Digest.FetchLimit)
	}
	if s.LLM.BaseURL != defaultBaseURL || s.Paths.DB != "tgdigest.db" {
		t.Errorf("untouched defaults changed: %+v %+v", s.LLM, s.Paths)
	}
}

func TestUnknownKeysIgnored(t *testing.T) {
	isolateEnv(t, nil)
	p := writeCfg(t, `{"telegram": {"api_id": 9, "nope": true}, "zzz": [1,2]}`)
	s, err := Load(&p)
	if err != nil {
		t.Fatalf("Load: %v", err)
	}
	if s.Telegram.APIID != 9 {
		t.Errorf("api_id = %d", s.Telegram.APIID)
	}
}

func TestEnvOverrides(t *testing.T) {
	isolateEnv(t, map[string]string{
		"TGDIGEST_API_ID":       "999",
		"TGDIGEST_API_HASH":     "hh",
		"TGDIGEST_LLM_BASE_URL": "http://x/v1",
		"TGDIGEST_MODEL":        "", // empty override is a no-op, like Python's truthiness check
	})
	p := writeCfg(t, fullJSON)
	s, err := Load(&p)
	if err != nil {
		t.Fatalf("Load: %v", err)
	}
	if s.Telegram.APIID != 999 || s.Telegram.APIHash != "hh" || s.LLM.BaseURL != "http://x/v1" {
		t.Errorf("env overrides not applied: %+v %+v", s.Telegram, s.LLM)
	}
	if s.LLM.Model != "test-model" {
		t.Errorf("empty TGDIGEST_MODEL should be a no-op, got %q", s.LLM.Model)
	}
}

func TestEnvAPIIDParsing(t *testing.T) {
	isolateEnv(t, map[string]string{"TGDIGEST_API_ID": " 7 "}) // surrounding whitespace tolerated
	p := writeCfg(t, `{}`)
	s, err := Load(&p)
	if err != nil {
		t.Fatalf("Load: %v", err)
	}
	if s.Telegram.APIID != 7 {
		t.Errorf("api_id = %d, want 7", s.Telegram.APIID)
	}

	isolateEnv(t, map[string]string{"TGDIGEST_API_ID": "abc"})
	_, err = Load(&p)
	if !IsConfigError(err) || err.Error() != "TGDIGEST_API_ID must be an integer" {
		t.Errorf("garbage env api_id: want clean ConfigError, got %v", err)
	}
}

func TestProxyEnvShortCircuit(t *testing.T) {
	isolateEnv(t, map[string]string{"TGDIGEST_PROXY": "http://envproxy:3128"})
	p := writeCfg(t, fullJSON) // config proxy exists; env must win outright
	s, err := Load(&p)
	if err != nil {
		t.Fatalf("Load: %v", err)
	}
	if s.Telegram.Proxy == nil || s.Telegram.Proxy.Scheme != "http" || s.Telegram.Proxy.Host != "envproxy" || s.Telegram.Proxy.Port != 3128 {
		t.Errorf("proxy = %s, want env value", proxyDesc(s.Telegram.Proxy))
	}

	// A config-side proxy that would fail validation is never looked at when
	// the env var is set.
	isolateEnv(t, map[string]string{"TGDIGEST_PROXY": "socks5://envp:1080"})
	p2 := writeCfg(t, `{"telegram": {"proxy": "ftp://nope"}}`)
	s2, err := Load(&p2)
	if err != nil {
		t.Fatalf("Load with bad config proxy + good env proxy: %v", err)
	}
	if s2.Telegram.Proxy == nil || s2.Telegram.Proxy.Host != "envp" {
		t.Errorf("proxy = %s, want env value", proxyDesc(s2.Telegram.Proxy))
	}

	// Empty env falls back to the config value.
	isolateEnv(t, map[string]string{"TGDIGEST_PROXY": ""})
	s3, err := Load(&p)
	if err != nil {
		t.Fatalf("Load: %v", err)
	}
	if s3.Telegram.Proxy == nil || s3.Telegram.Proxy.Host != "127.0.0.1" {
		t.Errorf("proxy = %s, want config value", proxyDesc(s3.Telegram.Proxy))
	}
}

func TestProxyErrors(t *testing.T) {
	isolateEnv(t, nil)
	cases := []struct{ proxy, wantSubstr string }{
		{"ftp://x:21", `unsupported proxy scheme "ftp"`},
		{"socks5://h", "proxy URL is missing a port"},
		{"http://h:99999", "invalid proxy port"},
		{"garbage not a url", "invalid proxy URL"},
		{"socks5://h o:1", "invalid proxy URL"}, // net/url rejects spaces in hosts (Python accepted them — approved divergence)
	}
	for _, c := range cases {
		p := writeCfg(t, `{"telegram": {"proxy": "`+c.proxy+`"}}`)
		_, err := Load(&p)
		if !IsConfigError(err) || !strings.Contains(err.Error(), c.wantSubstr) {
			t.Errorf("proxy %q: want error containing %q, got %v", c.proxy, c.wantSubstr, err)
		}
	}
}

func TestParseProxyShapes(t *testing.T) {
	isolateEnv(t, nil)
	for _, in := range []string{"", "   "} {
		got, err := parseProxy(in)
		if got != nil || err != nil {
			t.Errorf("parseProxy(%q) = (%v, %v), want (nil, nil)", in, got, err)
		}
	}

	got, err := parseProxy("socks5://h:1080")
	if err != nil || got.Scheme != "socks5" || got.Host != "h" || got.Port != 1080 || got.User != nil || got.Pass != nil {
		t.Errorf("plain = %s (%v)", proxyDesc(got), err)
	}
	got, err = parseProxy("SOCKS5://H:80") // scheme + host lowercased
	if err != nil || got.Scheme != "socks5" || got.Host != "h" || got.Port != 80 {
		t.Errorf("uppercase = %s (%v)", proxyDesc(got), err)
	}
	got, err = parseProxy("socks5://u:p%40@h:1") // userinfo arrives percent-decoded
	if err != nil || strPtr(got.User) != "u" || strPtr(got.Pass) != "p@" {
		t.Errorf("credentials = %s (%v)", proxyDesc(got), err)
	}
	got, err = parseProxy("socks5://[::1]:1080") // brackets stripped from host
	if err != nil || got.Host != "::1" || got.Port != 1080 {
		t.Errorf("ipv6 = %s (%v)", proxyDesc(got), err)
	}
	got, err = parseProxy("http://h:0") // port zero is valid
	if err != nil || got.Port != 0 {
		t.Errorf("port 0 = %s (%v)", proxyDesc(got), err)
	}
}

func TestInvalidJSON(t *testing.T) {
	isolateEnv(t, nil)
	p := writeCfg(t, `{oops`)
	_, err := Load(&p)
	if !IsConfigError(err) || !strings.Contains(err.Error(), "invalid JSON in config") {
		t.Errorf("want clean ConfigError about invalid JSON, got %v", err)
	}
}

func TestMissingFile(t *testing.T) {
	isolateEnv(t, nil)
	missing := filepath.Join(t.TempDir(), "nope.json")
	p := missing
	_, err := Load(&p)
	if !IsConfigError(err) || !strings.HasPrefix(err.Error(), "config file not found: "+missing) {
		t.Errorf("want 'config file not found: <path>' message, got %v", err)
	}
}

func TestPathPrecedence(t *testing.T) {
	dir := t.TempDir()
	main := filepath.Join(dir, "config.json")
	if err := os.WriteFile(main, []byte(fullJSON), 0o644); err != nil {
		t.Fatal(err)
	}
	altContent := strings.Replace(fullJSON, `"api_id": 12345`, `"api_id": 42`, 1)
	alt := filepath.Join(dir, "envpick.json")
	if err := os.WriteFile(alt, []byte(altContent), 0o644); err != nil {
		t.Fatal(err)
	}

	t.Chdir(dir)

	isolateEnv(t, nil) // auto-discovery: ./config.json
	s, err := Load(nil)
	if err != nil {
		t.Fatalf("Load(nil): %v", err)
	}
	if s.ConfigPath != "config.json" || s.Telegram.APIID != 12345 {
		t.Errorf("auto-discovery = %q api=%d", s.ConfigPath, s.Telegram.APIID)
	}

	isolateEnv(t, map[string]string{"TGDIGEST_CONFIG": alt}) // env beats cwd default
	s, err = Load(nil)
	if err != nil {
		t.Fatalf("Load(nil) with env: %v", err)
	}
	if s.ConfigPath != alt || s.Telegram.APIID != 42 {
		t.Errorf("env config path = %q api=%d", s.ConfigPath, s.Telegram.APIID)
	}

	isolateEnv(t, map[string]string{"TGDIGEST_CONFIG": alt}) // explicit arg beats env
	s, err = Load(&main)
	if err != nil {
		t.Fatalf("Load(explicit): %v", err)
	}
	if s.ConfigPath != main || s.Telegram.APIID != 12345 {
		t.Errorf("explicit path = %q api=%d", s.ConfigPath, s.Telegram.APIID)
	}
}

func TestConfigured(t *testing.T) {
	cases := []struct {
		name string
		tg   TelegramSettings
		want bool
	}{
		{"positive id + hash", TelegramSettings{APIID: 5, APIHash: "x"}, true},
		{"whitespace-only hash", TelegramSettings{APIID: 5, APIHash: "   "}, false},
		{"negative id", TelegramSettings{APIID: -3, APIHash: "x"}, false},
		{"zero id", TelegramSettings{APIID: 0, APIHash: "x"}, false},
	}
	for _, c := range cases {
		if got := c.tg.Configured(); got != c.want {
			t.Errorf("%s: Configured() = %v, want %v", c.name, got, c.want)
		}
	}
}
