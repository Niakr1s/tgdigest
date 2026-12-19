package tgclient

import (
	"context"
	"errors"
	"strings"
	"testing"

	"github.com/gotd/td/tg"

	"tgdigest/internal/config"
)

func TestResolveNumericChannelProbe(t *testing.T) {
	api := &fakeAPI{
		users: func(_ context.Context, _ []tg.InputUserClass) ([]tg.UserClass, error) {
			return nil, errors.New("USER_ID_INVALID") // not a user: probe continues
		},
		chans: func(_ context.Context, id []tg.InputChannelClass) (tg.MessagesChatsClass, error) {
			if len(id) != 1 {
				t.Errorf("channel probe sent %d ids", len(id))
			}
			return chatsWrap(&tg.Channel{ID: 555, Username: "socksfactory", Title: "Socks Factory", Forum: true, AccessHash: 77}), nil
		},
	}

	ent, err := ResolveChannel(context.Background(), api, ChannelSpec{Numeric: true, ID: 555})
	if err != nil {
		t.Fatalf("resolve: %v", err)
	}
	if ent.TgID != 555 || ent.Username != "socksfactory" || ent.Title != "Socks Factory" || !ent.Forum {
		t.Errorf("entity = %+v", ent)
	}
	ip, ok := ent.InputPeer().(*tg.InputPeerChannel)
	if !ok || ip.ChannelID != 555 || ip.AccessHash != 77 {
		t.Errorf("input peer = %T %+v", ent.InputPeer(), ent.InputPeer())
	}
}

func TestResolveNumericUserAccountIsCleanError(t *testing.T) {
	api := &fakeAPI{
		users: func(_ context.Context, _ []tg.InputUserClass) ([]tg.UserClass, error) {
			return []tg.UserClass{&tg.User{ID: 42, FirstName: "Somebody"}}, nil
		},
		chans: func(_ context.Context, _ []tg.InputChannelClass) (tg.MessagesChatsClass, error) {
			return nil, errors.New("CHANNEL_INVALID")
		},
		chatsFn: func(_ context.Context, _ []int64) (tg.MessagesChatsClass, error) {
			return nil, errors.New("CHANNEL_INVALID")
		},
	}
	_, err := ResolveChannel(context.Background(), api, ChannelSpec{Numeric: true, ID: 42})
	if err == nil || !config.IsConfigError(err) {
		t.Fatalf("user hit = %v, want ConfigError", err)
	}
	if !strings.Contains(err.Error(), "private user account") || !strings.Contains(err.Error(), "id 42") {
		t.Errorf("message = %q", err.Error())
	}
}

func TestResolveNumericUnresolvable(t *testing.T) {
	api := &fakeAPI{
		users: func(_ context.Context, _ []tg.InputUserClass) ([]tg.UserClass, error) { return nil, errors.New("nope") },
		chans: func(_ context.Context, _ []tg.InputChannelClass) (tg.MessagesChatsClass, error) {
			return nil, errors.New("nope")
		},
		chatsFn: func(_ context.Context, _ []int64) (tg.MessagesChatsClass, error) { return nil, errors.New("nope") },
	}
	_, err := ResolveChannel(context.Background(), api, ChannelSpec{Numeric: true, ID: 999})
	if err == nil || !config.IsConfigError(err) {
		t.Fatalf("unresolvable = %v", err)
	}
	msg := err.Error()
	for _, want := range []string{"could not resolve id 999", "joined the group/channel", "peer id"} {
		if !strings.Contains(msg, want) {
			t.Errorf("message missing %q: %q", want, msg)
		}
	}
}

func TestResolveUsernameChannel(t *testing.T) {
	api := &fakeAPI{resolve: func(_ context.Context, req *tg.ContactsResolveUsernameRequest) (*tg.ContactsResolvedPeer, error) {
		if req.Username != "durov" {
			t.Errorf("resolved %q", req.Username)
		}
		return &tg.ContactsResolvedPeer{
			Peer:  peerChan(100),
			Chats: []tg.ChatClass{&tg.Channel{ID: 100, Username: "durov", Title: "Durov", Forum: true, AccessHash: 5}},
		}, nil
	}}
	ent, err := ResolveChannel(context.Background(), api, ChannelSpec{Username: "durov"})
	if err != nil {
		t.Fatalf("resolve: %v", err)
	}
	if ent.TgID != 100 || ent.Username != "durov" || ent.Title != "Durov" || !ent.Forum {
		t.Errorf("entity = %+v", ent)
	}
	ip, ok := ent.InputPeer().(*tg.InputPeerChannel)
	if !ok || ip.AccessHash != 5 {
		t.Errorf("input peer lost access hash: %T", ent.InputPeer())
	}
}

func TestResolveUsernameUserAccount(t *testing.T) {
	api := &fakeAPI{resolve: func(_ context.Context, _ *tg.ContactsResolveUsernameRequest) (*tg.ContactsResolvedPeer, error) {
		return &tg.ContactsResolvedPeer{Peer: peerUser(7)}, nil
	}}
	_, err := ResolveChannel(context.Background(), api, ChannelSpec{Username: "someone"})
	if err == nil || !strings.Contains(err.Error(), "private user account") {
		t.Errorf("user-account username = %v", err)
	}
}

func TestResolveUsernameFailureIsClean(t *testing.T) {
	api := &fakeAPI{resolve: func(_ context.Context, _ *tg.ContactsResolveUsernameRequest) (*tg.ContactsResolvedPeer, error) {
		return nil, errors.New("USERNAME_NOT_OCCUPIED")
	}}
	_, err := ResolveChannel(context.Background(), api, ChannelSpec{Username: "ghost"})
	if err == nil || !config.IsConfigError(err) || !strings.Contains(err.Error(), `could not resolve "ghost"`) {
		t.Errorf("failure = %v", err)
	}
	// Peer present but no matching chat entity in the payload: refuse rather than build a broken peer.
	api2 := &fakeAPI{resolve: func(_ context.Context, _ *tg.ContactsResolveUsernameRequest) (*tg.ContactsResolvedPeer, error) {
		return &tg.ContactsResolvedPeer{Peer: peerChan(1), Chats: nil}, nil
	}}
	if _, err := ResolveChannel(context.Background(), api2, ChannelSpec{Username: "weird"}); err == nil {
		t.Error("peer-without-entity accepted")
	}
}

func TestResolveBasicChatPeer(t *testing.T) {
	api := &fakeAPI{
		users: func(_ context.Context, _ []tg.InputUserClass) ([]tg.UserClass, error) { return nil, errors.New("nope") },
		chans: func(_ context.Context, _ []tg.InputChannelClass) (tg.MessagesChatsClass, error) {
			return nil, errors.New("nope")
		},
		chatsFn: func(_ context.Context, id []int64) (tg.MessagesChatsClass, error) {
			if len(id) != 1 || id[0] != 88 {
				t.Errorf("chat probe ids = %v", id)
			}
			return chatsWrap(&tg.Chat{ID: 88, Title: "Basic Group"}), nil
		},
	}
	ent, err := ResolveChannel(context.Background(), api, ChannelSpec{Numeric: true, ID: 88})
	if err != nil {
		t.Fatalf("resolve chat: %v", err)
	}
	ip, ok := ent.InputPeer().(*tg.InputPeerChat)
	if !ok || ip.ChatID != 88 {
		t.Errorf("basic chat peer = %T %+v", ent.InputPeer(), ent.InputPeer())
	}
	if ent.Title != "Basic Group" || ent.Forum {
		t.Errorf("chat entity = %+v", ent)
	}
}
