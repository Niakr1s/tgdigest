// Package tgclient is the Telegram transport layer of tgdigest: session,
// proxy tunnels, channel/topic resolution, history pagination and sender
// resolution. It replaces the Python Telethon layer with gotd while keeping
// every user-visible contract (error styles, exit codes, retry behavior).
package tgclient

import (
	"context"
	"errors"
	"fmt"
	"time"

	"github.com/gotd/td/telegram"
	"github.com/gotd/td/telegram/dcs"
	"github.com/gotd/td/tg"
	"github.com/gotd/td/tgerr"

	"tgdigest/internal/config"
)

// ConnectError marks connection-phase failures (network, proxy, transport).
// The CLI renders it as a clean "error: ..." line with exit 2, exactly like
// Python's ConnectionFailedError.
type ConnectError struct{ Msg string }

func (e *ConnectError) Error() string { return e.Msg }

// Client is one Telegram connection for the life of the process. New builds
// it without touching the network; Connect establishes the session (loading
// and saving through resilientStorage); Login prompts interactively only when
// the stored session does not look authorized.
type Client struct {
	inner    *telegram.Client
	settings config.TelegramSettings
}

// rpcAPI is the slice of gotd's generated API that this package uses. It lets
// every function below be unit-tested with a stub client instead of a live
// transport; *tg.Client satisfies it (asserted at compile time).
type rpcAPI interface {
	MessagesGetHistory(ctx context.Context, in *tg.MessagesGetHistoryRequest) (tg.MessagesMessagesClass, error)
	MessagesGetForumTopics(ctx context.Context, in *tg.MessagesGetForumTopicsRequest) (*tg.MessagesForumTopics, error)
	UsersGetUsers(ctx context.Context, id []tg.InputUserClass) ([]tg.UserClass, error)
	ContactsResolveUsername(ctx context.Context, in *tg.ContactsResolveUsernameRequest) (*tg.ContactsResolvedPeer, error)
	ChannelsGetChannels(ctx context.Context, id []tg.InputChannelClass) (tg.MessagesChatsClass, error)
	MessagesGetChats(ctx context.Context, id []int64) (tg.MessagesChatsClass, error)
}

var _ rpcAPI = (*tg.Client)(nil)

// RPC exposes the interface slice for sibling packages (fetch orchestration):
// every helper below accepts it, so those layers stay offline-testable too.
type RPC = rpcAPI

// New validates settings and builds the client. No network happens here —
// credentials and proxy are checked up front so a bad config.json fails as a
// clean ConfigError before any socket is opened. Call Connect to go live.
func New(s config.TelegramSettings) (*Client, error) {
	if s.APIID == 0 || s.APIHash == "" {
		return nil, &config.ConfigError{Msg: "api_id/api_hash missing in config.json (set TGDIGEST_API_ID / TGDIGEST_API_HASH or fill the telegram section); create an app at https://my.telegram.org/apps"}
	}

	opts := telegram.Options{SessionStorage: newResilientStorage(s.Session)}
	if s.Proxy != nil {
		dial, err := dialerForProxy(*s.Proxy)
		if err != nil {
			return nil, err // config-level problem, already a *ConfigError
		}
		// gotd's proxy seam: every DC connection goes through our tunnel
		// dialer (rdns preserved — hostnames are sent to the proxy, like
		// Python's Telethon proxy with rdns=True).
		opts.Resolver = dcs.Plain(dcs.PlainOptions{Dial: dial})
	}

	return &Client{inner: telegram.NewClient(int(s.APIID), s.APIHash, opts), settings: s}, nil
}

// Connect starts the client: DC discovery, session load and MTProto handshake.
// Transport failures come back as *ConnectError with an actionable message —
// including the proxy hint the Python CLI gave when a proxy is configured.
func (c *Client) Connect(ctx context.Context) error {
	if err := c.inner.Start(ctx); err != nil {
		return &ConnectError{Msg: connectMessage(c.settings, err)}
	}
	return nil
}

// API exposes the generated RPC client for package-internal use.
func (c *Client) API() *tg.Client { return c.inner.API() }

// Close stops the connection; safe to call more than once.
func (c *Client) Close() error { return c.inner.Close() }

// connectMessage renders a transport failure in Python's exact wording:
// "Could not reach Telegram — is your proxy <url> running and reachable? (<err>)".
func connectMessage(s config.TelegramSettings, err error) string {
	hint := ""
	if s.Proxy != nil {
		hint = fmt.Sprintf(" — is your proxy %s://%s:%d running and reachable?", s.Proxy.Scheme, s.Proxy.Host, s.Proxy.Port)
	}
	return fmt.Sprintf("Could not reach Telegram%s (%v)", hint, err)
}

// callWithFloodWait runs fn, honoring FLOOD_WAIT / FLOOD_PREMIUM_WAIT by
// sleeping exactly as long as the server asked and retrying. Any other error
// propagates untouched; a cancelled context ends the wait immediately (gotd's
// native semantics — no contrib middleware involved).
func callWithFloodWait[T any](ctx context.Context, fn func() (T, error)) (T, error) {
	var zero T
	for {
		v, err := fn()
		if err == nil {
			return v, nil
		}
		d, ok := tgerr.AsFloodWait(err)
		if !ok {
			return zero, err
		}
		timer := time.NewTimer(d)
		select {
		case <-timer.C:
			continue // waited it out — retry the same call
		case <-ctx.Done():
			timer.Stop()
			return zero, ctx.Err()
		}
	}
}

// isRPCError reports whether err came back from the Telegram server (vs a
// transport/local failure). Callers use it to tell "not a forum"/"bad peer"
// from "network down".
func isRPCError(err error) bool {
	var rpcErr *tgerr.Error
	return errors.As(err, &rpcErr)
}
