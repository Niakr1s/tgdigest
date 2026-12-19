package tgclient

import (
	"context"
	"fmt"

	"github.com/gotd/td/tg"

	"tgdigest/internal/config"
)

// Entity is a resolved channel/chat peer — everything tgdigest needs from it.
// Telegram types stay inside this package; callers see plain fields plus the
// opaque InputPeer used for history/topic RPCs.
type Entity struct {
	TgID     int64
	Username string // "" when the peer has no username
	Title    string
	Forum    bool // .forum flag: topic-shaped group (rule 13 detection)

	peer tg.InputPeerClass // InputPeerChannel / InputPeerChat for scoped reads
}

// InputPeer exposes the peer handle for this package's RPC helpers.
func (e *Entity) InputPeer() tg.InputPeerClass { return e.peer }

type chatEntity struct {
	id         int64
	username   string
	title      string
	forum      bool
	accessHash int64
	isChannel  bool // Channel (supergroup/broadcast) vs basic Chat
}

// entityFromChat pulls id/username/title/forum/access-hash out of either Chat flavor.
func entityFromChat(c tg.ChatClass) (*chatEntity, bool) {
	switch v := c.(type) {
	case *tg.Channel:
		return &chatEntity{id: v.ID, username: v.Username, title: v.Title, forum: v.Forum, accessHash: v.AccessHash, isChannel: true}, true
	case *tg.Chat:
		return &chatEntity{id: v.ID, title: v.Title, isChannel: false}, true
	default:
		return nil, false
	}
}

func (c *chatEntity) toEntity() *Entity {
	if c.isChannel {
		return &Entity{TgID: c.id, Username: c.username, Title: c.title, Forum: c.forum,
			peer: &tg.InputPeerChannel{ChannelID: c.id, AccessHash: c.accessHash}}
	}
	return &Entity{TgID: c.id, Title: c.title, peer: &tg.InputPeerChat{ChatID: c.id}}
}

// ResolveChannel turns a normalized spec into a Channel/Chat entity.
//
// Numeric specs are ambiguous in Telegram — user ids, supergroup/channel peer ids and
// basic-group chat ids all look like bare integers — so ints probe in order: the id itself
// (user), then as a channel peer, then as a basic-group chat; the first Channel/Chat hit wins.
// A User hit means the number is somebody's account, which we report cleanly rather than
// mislink. Failures surface as one clean ConfigError naming what was tried — never a raw
// RPC dump (mirrors Python fetch.resolve_channel).
func ResolveChannel(ctx context.Context, api rpcAPI, spec ChannelSpec) (*Entity, error) {
	if !spec.Numeric {
		return resolveUsername(ctx, api, spec.Username)
	}

	userHit := false
	// Probe 1: the bare id as a user. Any RPC failure or empty result simply means
	// "not a user" — probing continues, exactly like Python's attempt() loop.
	if users, err := callWithFloodWait(ctx, func() ([]tg.UserClass, error) {
		return api.UsersGetUsers(ctx, []tg.InputUserClass{&tg.InputUser{UserID: spec.ID}})
	}); err == nil && len(users) > 0 {
		for _, u := range users {
			if _, ok := u.(*tg.User); ok {
				userHit = true
				break
			}
		}
	}

	// Probe 2: channel peer (supergroup / broadcast channel).
	if ent, ok := probeChannelPeer(ctx, api, spec.ID); ok {
		return ent, nil
	}
	// Probe 3: basic-group chat.
	if ent, ok := probeChatPeer(ctx, api, spec.ID); ok {
		return ent, nil
	}

	shown := fmt.Sprintf("id %d", spec.ID)
	if userHit {
		return nil, &config.ConfigError{Msg: fmt.Sprintf(
			"%s resolves to a private user account — tgdigest digests channels and "+
				"group chats, not DMs or bot chats", shown)}
	}
	return nil, &config.ConfigError{Msg: fmt.Sprintf(
		"could not resolve %s as a channel/chat peer — check that your account has "+
			"joined the group/channel and that this number is its peer id (user ids and "+
			"message ids won't work)", shown)}
}

func probeChannelPeer(ctx context.Context, api rpcAPI, id int64) (*Entity, bool) {
	chats, err := callWithFloodWait(ctx, func() (tg.MessagesChatsClass, error) {
		return api.ChannelsGetChannels(ctx, []tg.InputChannelClass{&tg.InputChannel{ChannelID: id}})
	})
	if err != nil {
		return nil, false
	}
	for _, c := range chatsOf(chats) {
		if ce, ok := entityFromChat(c); ok && ce.id == id {
			return ce.toEntity(), true
		}
	}
	return nil, false
}

func probeChatPeer(ctx context.Context, api rpcAPI, id int64) (*Entity, bool) {
	chats, err := callWithFloodWait(ctx, func() (tg.MessagesChatsClass, error) {
		return api.MessagesGetChats(ctx, []int64{id})
	})
	if err != nil {
		return nil, false
	}
	for _, c := range chatsOf(chats) {
		if ce, ok := entityFromChat(c); ok && !ce.isChannel && ce.id == id {
			return ce.toEntity(), true
		}
	}
	return nil, false
}

// chatsOf extracts the chat list from whichever wrapper flavor came back.
func chatsOf(class tg.MessagesChatsClass) []tg.ChatClass {
	if mc, ok := class.(*tg.MessagesChats); ok {
		return mc.Chats
	}
	return nil
}

// resolveUsername handles @username / t.me-derived names via contacts.resolveUsername.
func resolveUsername(ctx context.Context, api rpcAPI, username string) (*Entity, error) {
	result, err := callWithFloodWait(ctx, func() (*tg.ContactsResolvedPeer, error) {
		return api.ContactsResolveUsername(ctx, &tg.ContactsResolveUsernameRequest{Username: username})
	})
	if err != nil {
		return nil, &config.ConfigError{Msg: fmt.Sprintf(
			"could not resolve %q — no such channel/chat is visible to your account", username)}
	}

	switch peer := result.Peer.(type) {
	case *tg.PeerChannel:
		if ce := findChat(result.Chats, peer.ChannelID, true); ce != nil {
			return ce.toEntity(), nil
		}
	case *tg.PeerChat:
		if ce := findChat(result.Chats, peer.ChatID, false); ce != nil {
			return ce.toEntity(), nil
		}
	case *tg.PeerUser:
		return nil, &config.ConfigError{Msg: fmt.Sprintf(
			"%q resolves to a private user account — tgdigest digests channels and "+
				"group chats, not DMs or bot chats", username)}
	}
	return nil, &config.ConfigError{Msg: fmt.Sprintf(
		"could not resolve %q — no such channel/chat is visible to your account", username)}
}

func findChat(chats []tg.ChatClass, id int64, wantChannel bool) *chatEntity {
	for _, c := range chats {
		if ce, ok := entityFromChat(c); ok && ce.id == id && ce.isChannel == wantChannel {
			return ce
		}
	}
	// No matching entity in the payload: refuse cleanly rather than build an
	// InputPeer with a zero access hash that later RPCs would reject.
	return nil
}
