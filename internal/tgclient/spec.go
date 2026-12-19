package tgclient

import (
	"fmt"
	"strings"

	"tgdigest/internal/config"
)

// ChannelSpec is a normalized target: either a numeric peer id or a username.
// Normalization happens before any network work so garbage specs die as clean
// ConfigErrors (exit 2), never as RPC noise.
type ChannelSpec struct {
	Numeric  bool
	ID       int64  // set when Numeric
	Username string // "@"/t.me noise stripped; casing otherwise untouched (server lookup is case-insensitive)
}

// String renders the spec for narration lines (@username / id N).
func (s ChannelSpec) String() string {
	if s.Numeric {
		return fmt.Sprintf("id %d", s.ID)
	}
	return "@" + s.Username
}

var urlPrefixes = []string{"https://t.me/", "http://t.me/"}

// NormalizeChannelSpec accepts @username, https://t.me/username or a numeric id.
// Idempotent on already-normalized forms. The external -100<id> supergroup form
// shown by clients/exports becomes its internal peer-id int, so it behaves
// exactly like a plain numeric channel id everywhere downstream (same mapping
// Python's fetch.normalize_channel_spec applied to sender ids).
func NormalizeChannelSpec(raw string) (ChannelSpec, error) {
	s := strings.TrimSpace(raw)
	for _, prefix := range urlPrefixes {
		if strings.HasPrefix(s, prefix) {
			s = s[len(prefix):]
		}
	}
	// tolerate trailing path segments (e.g. t.me/name/123) and stray "@"
	s = strings.TrimSpace(strings.Split(strings.Trim(s, "/"), "/")[0])
	s = strings.TrimLeft(s, "@") // Python's lstrip("@") removed every leading @, not just one
	if s == "" {
		return ChannelSpec{}, &config.ConfigError{Msg: fmt.Sprintf("invalid channel spec: %q", raw)}
	}
	if strings.HasPrefix(s, "-100") && isDigits(s[4:]) { // external supergroup id -> internal peer id
		id := parseInt64(s[4:])
		return ChannelSpec{Numeric: true, ID: id}, nil
	}
	if isDigits(s) {
		return ChannelSpec{Numeric: true, ID: parseInt64(s)}, nil
	}
	return ChannelSpec{Username: s}, nil
}

// TopicSlot is the topic part of a CHANNEL/TOPIC spec: numeric id or alias token.
type TopicSlot struct {
	Numeric bool
	ID      int64
	Alias   string
}

func (t TopicSlot) String() string {
	if t.Numeric {
		return fmt.Sprintf("%d", t.ID)
	}
	return t.Alias
}

// topicSlotRE mirrors Python's [a-z0-9_]{2,40} charset check without regex.
func validTopicAlias(s string) bool {
	if len(s) < 2 || len(s) > 40 {
		return false
	}
	for i := 0; i < len(s); i++ {
		c := s[i]
		switch {
		case c >= 'a' && c <= 'z', c >= '0' && c <= '9', c == '_':
		default:
			return false
		}
	}
	return true
}

// ParseChannelTopic splits a view/summarize target into (channel spec text, topic slot).
// Accepts every plain channel form plus CHANNEL/TOPIC for forum groups with topics ("subchats"),
// e.g. 2068969949/10942 or socksfactory/subscriptions: the slot is either a numeric topic id or
// an alias token ([a-z0-9_], 2–40 chars); callers resolve aliases via Store.TopicIDForAlias.
// t.me links keep their legacy path-stripping behavior — topics are never taken from URLs, so
// there is no collision with message links. Other garbage in the slot is a clean error.
func ParseChannelTopic(raw string) (string, *TopicSlot, error) {
	s := strings.TrimSpace(raw)
	lower := strings.ToLower(s)
	isURL := strings.HasPrefix(lower, urlPrefixes[0]) || strings.HasPrefix(lower, urlPrefixes[1])
	if !isURL && strings.Contains(s, "/") {
		_chanPart, topicPart, _ := cut(s, "/")
		tp := strings.ToLower(strings.TrimSpace(topicPart))
		if _chanPart == "" || (!isDigits(tp) && !validTopicAlias(tp)) {
			return "", nil, &config.ConfigError{Msg: fmt.Sprintf(
				"invalid forum-topic spec %q — expected CHANNEL/TOPIC_ID or "+
					"CHANNEL/TOPIC_ALIAS, where the topic part is a numeric id or an alias of "+
					"[a-z0-9_] (2–40 chars); list a group's topics with `tgdigest topics -c CHANNEL`", raw)}
		}
		if isDigits(tp) {
			id := parseInt64(tp)
			return _chanPart, &TopicSlot{Numeric: true, ID: id}, nil
		}
		return _chanPart, &TopicSlot{Alias: tp}, nil
	}
	return s, nil, nil
}

// RejectTopicSuffixes makes channel-level commands refuse CHANNEL/TOPIC specs: downloads and
// removal always work on whole channels — topic membership is stamped automatically while fetching.
func RejectTopicSuffixes(specs []string, command string) error {
	for _, raw := range specs {
		s := strings.TrimSpace(raw)
		lower := strings.ToLower(s)
		if strings.Contains(s, "/") && !strings.HasPrefix(lower, urlPrefixes[0]) && !strings.HasPrefix(lower, urlPrefixes[1]) {
			return &config.ConfigError{Msg: fmt.Sprintf(
				"%s works on whole channels — %q carries a /topic suffix. "+
					"Topics are stored automatically with their channel; per-topic digests use "+
					"`summarize -c CHANNEL/TOPIC_ID`", command, raw)}
		}
	}
	return nil
}

// ---------------------------------------------------------------------------
// tiny string helpers (stdlib-first convention; no regexp for simple shapes)
// ---------------------------------------------------------------------------

func cut(s, sep string) (before, after string, found bool) {
	if i := strings.Index(s, sep); i >= 0 {
		return s[:i], s[i+len(sep):], true
	}
	return s, "", false
}

func isDigits(s string) bool {
	if s == "" {
		return false
	}
	for i := 0; i < len(s); i++ {
		if s[i] < '0' || s[i] > '9' {
			return false
		}
	}
	return true
}

func parseInt64(s string) int64 {
	var n int64
	for i := 0; i < len(s); i++ {
		n = n*10 + int64(s[i]-'0')
	}
	return n
}
