package tgclient

import (
	"context"

	"github.com/gotd/td/tg"
)

// fakeAPI is a stub rpcAPI: every method delegates to an optional function, so
// each test installs exactly the behavior it exercises and the rest stays inert.
type fakeAPI struct {
	history func(ctx context.Context, req *tg.MessagesGetHistoryRequest) (tg.MessagesMessagesClass, error)
	topics  func(ctx context.Context, req *tg.MessagesGetForumTopicsRequest) (*tg.MessagesForumTopics, error)
	users   func(ctx context.Context, id []tg.InputUserClass) ([]tg.UserClass, error)
	resolve func(ctx context.Context, req *tg.ContactsResolveUsernameRequest) (*tg.ContactsResolvedPeer, error)
	chans   func(ctx context.Context, id []tg.InputChannelClass) (tg.MessagesChatsClass, error)
	chatsFn func(ctx context.Context, id []int64) (tg.MessagesChatsClass, error)
	state   func(ctx context.Context) (*tg.UpdatesState, error)
}

func (f *fakeAPI) MessagesGetHistory(ctx context.Context, req *tg.MessagesGetHistoryRequest) (tg.MessagesMessagesClass, error) {
	if f.history != nil {
		return f.history(ctx, req)
	}
	return nil, errStubMissing("history")
}

func (f *fakeAPI) MessagesGetForumTopics(ctx context.Context, req *tg.MessagesGetForumTopicsRequest) (*tg.MessagesForumTopics, error) {
	if f.topics != nil {
		return f.topics(ctx, req)
	}
	return nil, errStubMissing("forum topics")
}

func (f *fakeAPI) UsersGetUsers(ctx context.Context, id []tg.InputUserClass) ([]tg.UserClass, error) {
	if f.users != nil {
		return f.users(ctx, id)
	}
	return nil, errStubMissing("users")
}

func (f *fakeAPI) ContactsResolveUsername(ctx context.Context, req *tg.ContactsResolveUsernameRequest) (*tg.ContactsResolvedPeer, error) {
	if f.resolve != nil {
		return f.resolve(ctx, req)
	}
	return nil, errStubMissing("resolve username")
}

func (f *fakeAPI) ChannelsGetChannels(ctx context.Context, id []tg.InputChannelClass) (tg.MessagesChatsClass, error) {
	if f.chans != nil {
		return f.chans(ctx, id)
	}
	return nil, errStubMissing("channels")
}

func (f *fakeAPI) MessagesGetChats(ctx context.Context, id []int64) (tg.MessagesChatsClass, error) {
	if f.chatsFn != nil {
		return f.chatsFn(ctx, id)
	}
	return nil, errStubMissing("chats")
}

func (f *fakeAPI) UpdatesGetState(ctx context.Context) (*tg.UpdatesState, error) {
	if f.state != nil {
		return f.state(ctx)
	}
	return nil, errStubMissing("state")
}

type stubMissingError struct{ what string }

func (e *stubMissingError) Error() string { return "fakeAPI: unexpected call to " + e.what }

func errStubMissing(what string) error { return &stubMissingError{what: what} }

// msgsPage builds a MessagesMessages wrapper from plain messages.
func msgsPage(msgs ...*tg.Message) *tg.MessagesMessages {
	classes := make([]tg.MessageClass, 0, len(msgs))
	for _, m := range msgs {
		classes = append(classes, m)
	}
	return &tg.MessagesMessages{Messages: classes}
}

// msg builds a message with an explicit reply flag bit (TL bit 4) so the
// generated GetReplyToMsgID getter reports presence exactly like decoded wire data.
func msg(id int, date int, text string, from tg.PeerClass, replyTo *int) *tg.Message {
	m := &tg.Message{ID: id, Date: date, Message: text, FromID: from}
	if replyTo != nil {
		m.ReplyTo = &tg.MessageReplyHeader{Flags: 1 << 4, ReplyToMsgID: *replyTo}
	}
	return m
}

func peerUser(id int64) *tg.PeerUser    { return &tg.PeerUser{UserID: id} }
func peerChan(id int64) *tg.PeerChannel { return &tg.PeerChannel{ChannelID: id} }
func peerChat(id int64) *tg.PeerChat    { return &tg.PeerChat{ChatID: id} }

func chatsWrap(chats ...tg.ChatClass) *tg.MessagesChats {
	return &tg.MessagesChats{Chats: chats}
}
