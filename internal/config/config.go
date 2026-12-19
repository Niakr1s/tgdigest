// Package config loads tgdigest settings from a JSON file with environment
// variable overrides. Stage 1 of the Go rewrite: same keys, defaults and env
// names as the Python config.toml, but JSON on disk (zero module dependencies)
// and idiomatic-Go validation instead of byte-parity emulation of CPython's
// urllib/tomllib behavior.
package config

import (
	"encoding/json"
	"errors"
	"fmt"
	"net/url"
	"os"
	"strconv"
	"strings"
)

// ConfigError marks missing/invalid configuration. The CLI maps it to exit
// code 2, like Python's ConfigError did.
type ConfigError struct{ Msg string }

func (e *ConfigError) Error() string { return e.Msg }

// IsConfigError reports whether err is a *ConfigError — the CLI's exit-2 predicate.
func IsConfigError(err error) bool {
	var ce *ConfigError
	return errors.As(err, &ce)
}

const (
	defaultBaseURL     = "http://localhost:8080/v1"
	defaultModel       = "local-model"
	defaultTemperature = 0.2
	defaultTimeoutSecs = 180.0
	defaultDB          = "tgdigest.db"
	defaultSession     = "tgdigest.session" // contains your account key — keep it out of VCS
	defaultOutDir      = "out"
	defaultFetchLimit  = int64(200) // window size for `fetch` (newest N posts; 0 = unlimited)
	defaultConfigName  = "config.json"
)

// Proxy is a parsed proxy setting. The Telethon tuple's rdns slot has no field
// here: destination DNS always resolves at the proxy side, hard-coded in the
// stage-4 dialers.
type Proxy struct {
	Scheme string // "socks5" | "socks4" | "http"
	Host   string // lowercased; IPv6 brackets stripped (net/url)
	Port   int    // 0..65535
	User   *string
	Pass   *string
}

// TelegramSettings mirrors the Python dataclass of the same name. Session is
// configured under "paths" in the file layout (kept here for portability with
// the Python Settings shape).
type TelegramSettings struct {
	APIID   int64
	APIHash string
	Session string
	Proxy   *Proxy // nil = unset/empty value
}

// Configured reports whether Telegram credentials look usable: a positive
// api_id and a non-blank api_hash.
func (t TelegramSettings) Configured() bool {
	return t.APIID > 0 && strings.TrimSpace(t.APIHash) != ""
}

type LLMSettings struct {
	BaseURL        string // llama.cpp server (OpenAI-compatible); include the /v1 path
	Model          string // any string; llama.cpp serves whatever --model you loaded
	Temperature    float64
	MaxTokens      int64 // 0 = unlimited (omitted from the request; server decides)
	TimeoutSeconds float64
}

type DigestSettings struct {
	PerPostCharLimit int64 // 0 = off; >0 truncates unusually long posts before sending
	FetchLimit       int64 // window size for `fetch`; 0 = unlimited
}

type PathSettings struct {
	DB     string
	OutDir string
}

// Settings is the resolved configuration, ready for every stage to consume.
type Settings struct {
	Telegram   TelegramSettings
	LLM        LLMSettings
	Digest     DigestSettings
	Paths      PathSettings
	ConfigPath string // the file the settings were loaded from, as given
}

// On-disk shape: pointer fields only where an explicit zero differs from the
// default (temperature/timeout/fetch_limit); everywhere else the JSON zero
// value equals the intended default. Unknown keys are ignored.
type fileJSON struct {
	Telegram *telegramCfg `json:"telegram"`
	LLM      *llmCfg      `json:"llm"`
	Digest   *digestCfg   `json:"digest"`
	Paths    *pathsCfg    `json:"paths"`
}

type telegramCfg struct {
	APIID   int64  `json:"api_id"` // from https://my.telegram.org -> API development tools
	APIHash string `json:"api_hash"`
	Proxy   string `json:"proxy"` // Telegram traffic ONLY; llama.cpp calls stay direct
}

type llmCfg struct {
	BaseURL        string   `json:"base_url"`
	Model          string   `json:"model"`
	Temperature    *float64 `json:"temperature"`
	MaxTokens      int64    `json:"max_tokens"`
	TimeoutSeconds *float64 `json:"timeout_seconds"`
}

type digestCfg struct {
	PerPostCharLimit int64  `json:"per_post_char_limit"`
	FetchLimit       *int64 `json:"fetch_limit"`
}

type pathsCfg struct {
	DB      string `json:"db"`
	Session string `json:"session"`
	OutDir  string `json:"out_dir"`
}

// Load reads settings from *path — or $TGDIGEST_CONFIG — or ./config.json.
func Load(path *string) (*Settings, error) {
	p := defaultConfigName
	if path != nil {
		p = *path
	} else if v := os.Getenv("TGDIGEST_CONFIG"); v != "" {
		p = v
	}

	st, err := os.Stat(p)
	if err != nil || st.IsDir() { // directories don't count as config files either
		return nil, &ConfigError{Msg: fmt.Sprintf(
			"config file not found: %s (copy config.example.json to config.json, or set TGDIGEST_CONFIG / pass --config)", p)}
	}

	raw, err := os.ReadFile(p)
	if err != nil {
		return nil, &ConfigError{Msg: fmt.Sprintf("cannot read config file %s: %v", p, err)}
	}
	var fc fileJSON
	if err := json.Unmarshal(raw, &fc); err != nil {
		return nil, &ConfigError{Msg: fmt.Sprintf("invalid JSON in config %s: %v", p, err)}
	}

	// Plain values first so environment overrides can be applied uniformly.
	apiID := int64(0)
	apiHash := ""
	proxySrc := ""
	if fc.Telegram != nil {
		apiID = fc.Telegram.APIID
		apiHash = fc.Telegram.APIHash
		proxySrc = fc.Telegram.Proxy
	}

	baseURL, model := defaultBaseURL, defaultModel
	temperature, timeoutSecs := defaultTemperature, defaultTimeoutSecs
	maxTokens := int64(0)
	if fc.LLM != nil {
		if fc.LLM.BaseURL != "" {
			baseURL = fc.LLM.BaseURL
		}
		if fc.LLM.Model != "" {
			model = fc.LLM.Model
		}
		if fc.LLM.Temperature != nil {
			temperature = *fc.LLM.Temperature
		}
		maxTokens = fc.LLM.MaxTokens
		if fc.LLM.TimeoutSeconds != nil {
			timeoutSecs = *fc.LLM.TimeoutSeconds
		}
	}

	perPost := int64(0)
	fetchLimit := defaultFetchLimit
	if fc.Digest != nil {
		perPost = fc.Digest.PerPostCharLimit
		if fc.Digest.FetchLimit != nil {
			fetchLimit = *fc.Digest.FetchLimit
		}
	}

	db, session, outDir := defaultDB, defaultSession, defaultOutDir
	if fc.Paths != nil {
		if fc.Paths.DB != "" {
			db = fc.Paths.DB
		}
		if fc.Paths.Session != "" {
			session = fc.Paths.Session
		}
		if fc.Paths.OutDir != "" {
			outDir = fc.Paths.OutDir
		}
	}

	// Environment overrides — same names as the Python tool.
	if v := os.Getenv("TGDIGEST_API_ID"); v != "" {
		n, err := strconv.ParseInt(strings.TrimSpace(v), 10, 64)
		if err != nil {
			return nil, &ConfigError{Msg: "TGDIGEST_API_ID must be an integer"}
		}
		apiID = n
	}
	if v := os.Getenv("TGDIGEST_API_HASH"); v != "" {
		apiHash = v
	}
	if v := os.Getenv("TGDIGEST_LLM_BASE_URL"); v != "" {
		baseURL = v
	}
	if v := os.Getenv("TGDIGEST_MODEL"); v != "" {
		model = v
	}

	// A set TGDIGEST_PROXY wins outright — the config value is never read.
	if v := os.Getenv("TGDIGEST_PROXY"); v != "" {
		proxySrc = v
	}
	proxy, err := parseProxy(proxySrc)
	if err != nil {
		return nil, err
	}

	return &Settings{
		Telegram: TelegramSettings{APIID: apiID, APIHash: apiHash, Session: session, Proxy: proxy},
		LLM: LLMSettings{
			BaseURL:        baseURL,
			Model:          model,
			Temperature:    temperature,
			MaxTokens:      maxTokens,
			TimeoutSeconds: timeoutSecs,
		},
		Digest:     DigestSettings{PerPostCharLimit: perPost, FetchLimit: fetchLimit},
		Paths:      PathSettings{DB: db, OutDir: outDir},
		ConfigPath: p,
	}, nil
}

var proxySchemes = map[string]bool{"socks5": true, "socks4": true, "http": true}

// parseProxy parses 'scheme://[user:pass@]host:port'. net/url rejects invalid
// hosts and non-numeric ports at Parse time and hands back percent-decoded
// userinfo; the port RANGE is checked here (net/url doesn't). Empty or blank
// values yield (nil, nil) = "no proxy".
func parseProxy(raw string) (*Proxy, error) {
	if strings.TrimSpace(raw) == "" {
		return nil, nil
	}
	u, err := url.Parse(raw)
	if err != nil || u.Scheme == "" || u.Host == "" {
		return nil, &ConfigError{Msg: fmt.Sprintf("invalid proxy URL %q — expected scheme://[user:pass@]host:port", raw)}
	}
	scheme := u.Scheme // net/url normalizes schemes to lowercase
	if !proxySchemes[scheme] {
		return nil, &ConfigError{Msg: fmt.Sprintf(
			"unsupported proxy scheme %q in %q (use socks5://, socks4:// or http://)", u.Scheme, raw)}
	}

	port := 0
	if ps := u.Port(); ps != "" {
		n, perr := strconv.Atoi(ps)
		if perr != nil || n < 0 || n > 65535 {
			return nil, &ConfigError{Msg: fmt.Sprintf("invalid proxy port in %q (want 0-65535)", raw)}
		}
		port = n
	} else {
		return nil, &ConfigError{Msg: "proxy URL is missing a port — e.g. socks5://127.0.0.1:1080"}
	}

	var user, pass *string
	if u.User != nil {
		if name := u.User.Username(); name != "" { // fresh decoded string per call — safe to take its address
			user = &name
		}
		if pw, ok := u.User.Password(); ok && pw != "" {
			pass = &pw
		}
	}

	return &Proxy{Scheme: scheme, Host: strings.ToLower(u.Hostname()), Port: port, User: user, Pass: pass}, nil
}
