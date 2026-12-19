package tgclient

import (
	"strings"
	"testing"

	"tgdigest/internal/config"
)

func TestNormalizeChannelSpec(t *testing.T) {
	cases := []struct {
		raw  string
		want ChannelSpec
	}{
		{"durov", ChannelSpec{Username: "durov"}},
		{"@durov", ChannelSpec{Username: "durov"}},
		{"@@durov", ChannelSpec{Username: "durov"}}, // every leading @ goes, like Python's lstrip
		{"  durov  ", ChannelSpec{Username: "durov"}},
		{"https://t.me/durov", ChannelSpec{Username: "durov"}},
		{"http://t.me/durov", ChannelSpec{Username: "durov"}},
		{"https://t.me/durov/123", ChannelSpec{Username: "durov"}}, // trailing path tolerated
		{"t.me/durov", ChannelSpec{Username: "t.me"}},              // no scheme: path-split applies like Python's (fails to resolve later, cleanly)
		{"123456", ChannelSpec{Numeric: true, ID: 123456}},
		{"-100123456", ChannelSpec{Numeric: true, ID: 123456}}, // external supergroup form -> internal id
		{"-100", ChannelSpec{Username: "-100"}},                // not a full external id: stays a name
	}
	for _, c := range cases {
		got, err := NormalizeChannelSpec(c.raw)
		if err != nil {
			t.Errorf("NormalizeChannelSpec(%q): unexpected error %v", c.raw, err)
			continue
		}
		if got != c.want {
			t.Errorf("NormalizeChannelSpec(%q) = %+v, want %+v", c.raw, got, c.want)
		}
	}

	for _, bad := range []string{"", "   ", "@", "https://t.me/"} {
		_, err := NormalizeChannelSpec(bad)
		if err == nil {
			t.Errorf("NormalizeChannelSpec(%q): want error, got none", bad)
			continue
		}
		if !config.IsConfigError(err) {
			t.Errorf("NormalizeChannelSpec(%q): %v is not a ConfigError", bad, err)
		}
		if !strings.Contains(err.Error(), "invalid channel spec") {
			t.Errorf("NormalizeChannelSpec(%q): message = %q", bad, err.Error())
		}
	}
}

func TestNormalizeChannelSpecString(t *testing.T) {
	num, _ := NormalizeChannelSpec("-10042")
	if num.String() != "id 42" {
		t.Errorf("numeric String() = %q", num.String())
	}
	name, _ := NormalizeChannelSpec("@socksfactory")
	if name.String() != "@socksfactory" {
		t.Errorf("name String() = %q", name.String())
	}
}

func TestParseChannelTopic(t *testing.T) {
	// numeric slot
	chanPart, slot, err := ParseChannelTopic("2068969949/10942")
	if err != nil || chanPart != "2068969949" || slot == nil || !slot.Numeric || slot.ID != 10942 {
		t.Fatalf("numeric spec = %q %+v (%v)", chanPart, slot, err)
	}
	// alias slot (lowercased)
	chanPart, slot, err = ParseChannelTopic("socksfactory/Subscriptions")
	if err != nil || chanPart != "socksfactory" || slot == nil || slot.Numeric || slot.Alias != "subscriptions" {
		t.Fatalf("alias spec = %q %+v (%v)", chanPart, slot, err)
	}
	// t.me URLs never carry a topic slot (legacy path-stripping behavior; no collision with message links)
	chanPart, slot, err = ParseChannelTopic("https://t.me/durov/123")
	if err != nil || chanPart != "https://t.me/durov/123" || slot != nil {
		t.Fatalf("url spec = %q %+v (%v)", chanPart, slot, err)
	}
	// plain channel: no slot
	chanPart, slot, err = ParseChannelTopic("durov")
	if err != nil || chanPart != "durov" || slot != nil {
		t.Fatalf("plain spec = %q %+v (%v)", chanPart, slot, err)
	}

	for _, bad := range []string{"chan/", "chan/BAD-SLOT", "chan/x", "chan/not-an-alias", "chan/" + strings.Repeat("a", 41)} {
		_, _, err = ParseChannelTopic(bad)
		if err == nil {
			t.Errorf("ParseChannelTopic(%q): want error, got none", bad)
			continue
		}
		if !config.IsConfigError(err) || !strings.Contains(err.Error(), "invalid forum-topic spec") {
			t.Errorf("ParseChannelTopic(%q): wrong error %v", bad, err)
		}
	}
}

func TestRejectTopicSuffixes(t *testing.T) {
	if err := RejectTopicSuffixes([]string{"durov", "2068969949"}, "fetch"); err != nil {
		t.Errorf("plain specs rejected: %v", err)
	}
	// URLs keep legacy behavior and are exempt from the suffix rule
	if err := RejectTopicSuffixes([]string{"https://t.me/durov/123"}, "update"); err != nil {
		t.Errorf("url spec rejected: %v", err)
	}
	err := RejectTopicSuffixes([]string{"durov", "chan/5"}, "fetch")
	if err == nil {
		t.Fatal("topic suffix accepted on a whole-channel command")
	}
	if !config.IsConfigError(err) {
		t.Fatalf("not a ConfigError: %v", err)
	}
	msg := err.Error()
	for _, want := range []string{"fetch works on whole channels", "/topic suffix", "summarize -c CHANNEL/TOPIC_ID"} {
		if !strings.Contains(msg, want) {
			t.Errorf("message missing %q: %q", want, msg)
		}
	}
}

func TestTopicSlotString(t *testing.T) {
	num := TopicSlot{Numeric: true, ID: 7}
	alias := TopicSlot{Alias: "dev"}
	if num.String() != "7" || alias.String() != "dev" {
		t.Errorf("slot rendering = %q / %q", num.String(), alias.String())
	}
}
