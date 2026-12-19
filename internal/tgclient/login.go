package tgclient

import (
	"bufio"
	"context"
	"errors"
	"fmt"
	"io"
	"strings"

	"github.com/gotd/td/session"
	"github.com/gotd/td/telegram/auth"
	"github.com/gotd/td/tg"
)

// Self returns the authorized account's id and display name through a live
// connection — the narration source for `login`, mirroring Python's
// client.get_me(). Requires Connect to have succeeded first. The call goes
// straight through the API client: gotd forbids Run on an already-started
// client ("client is driven by Start"), and Connect starts it.
func (c *Client) Self(ctx context.Context) (id int64, firstName, lastName string, err error) {
	users, err := c.inner.API().UsersGetUsers(ctx, []tg.InputUserClass{&tg.InputUserSelf{}})
	if err != nil {
		return 0, "", "", err
	}
	for _, u := range users {
		if v, ok := u.(*tg.User); ok {
			return v.ID, v.FirstName, v.LastName, nil
		}
	}
	return 0, "", "", errors.New("could not resolve the authorized user")
}

// Login ensures the client is authorized, prompting interactively only when it
// is not. This mirrors Telethon's client.start() contract: a session that looks
// authorized locally (a stored authorization key) is trusted and never re-prompts;
// if the server later rejects that key, the failure surfaces per-target like it
// always did in Python — no silent re-login loops, no probe RPC guessing.
//
// The Go side does not import Telethon-era sessions (see resilientStorage): a
// first run after the rewrite simply prompts once and persists a gotd session.
func (c *Client) Login(ctx context.Context, in io.Reader, out io.Writer) error {
	if c.sessionLooksAuthorized() {
		return nil // already authorized — nothing to do
	}
	a := &interactiveAuth{r: bufio.NewReader(in), out: out}
	flow := auth.NewFlow(a, auth.SendCodeOptions{})
	if err := flow.Run(ctx, c.inner.Auth()); err != nil {
		return fmt.Errorf("login failed: %w", err)
	}
	return nil
}

// sessionLooksAuthorized is the local trust check: a stored authorization key
// counts as authorized until proven otherwise by the server. Parsing goes
// through gotd's own Loader because its file format is an envelope
// ({"Version":1,"Data":{...}}), not a flat blob — and UserID/Bot are optional
// additions inside it: a freshly logged-in session may legitimately lack them
// until self-resolution persists, so the AuthKey alone is the signal. Demanding
// a user id here would force an interactive re-login on every single run. If
// the server later rejects the key, the failure surfaces per-target like it
// always did in Python — no silent re-login loops, no probe RPC guessing.
func (c *Client) sessionLooksAuthorized() bool {
	d, err := (&session.Loader{Storage: newResilientStorage(c.settings.Session)}).Load(context.Background())
	if err != nil || d == nil {
		return false // missing, foreign-format or version-mismatched file: needs login
	}
	return len(d.AuthKey) > 0
}

// interactiveAuth drives gotd's auth flow from the terminal: phone prompt on a
// cold start, code prompt when Telegram asks, 2FA password only if the account
// has one. Terms of service are auto-accepted (tgdigest logs into existing
// accounts; the registration path errors out instead).
type interactiveAuth struct {
	r   *bufio.Reader
	out io.Writer
}

func (a *interactiveAuth) Phone(ctx context.Context) (string, error) {
	for {
		fmt.Fprint(a.out, "phone number (with country code, e.g. +15551234567): ")
		line, err := a.readLine()
		if line != "" {
			return line, nil
		}
		if err != nil {
			return "", errors.New("phone number is required")
		}
		fmt.Fprintln(a.out, "phone number cannot be empty — try again")
	}
}

func (a *interactiveAuth) Code(ctx context.Context, sentCode *tg.AuthSentCode) (string, error) {
	fmt.Fprint(a.out, "verification code: ")
	line, err := a.readLine()
	if err != nil && line == "" {
		return "", errors.New("verification code is required")
	}
	return strings.TrimSpace(line), nil
}

func (a *interactiveAuth) Password(ctx context.Context) (string, error) {
	fmt.Fprint(a.out, "2FA password: ")
	line, err := a.readLine()
	if err != nil && line == "" {
		return "", errors.New("2FA password is required")
	}
	return strings.TrimSpace(line), nil
}

func (a *interactiveAuth) AcceptTermsOfService(ctx context.Context, tos tg.HelpTermsOfService) error {
	fmt.Fprintln(a.out, "accepting Telegram terms of service")
	return nil // auto-accept: see type comment
}

func (a *interactiveAuth) SignUp(ctx context.Context) (auth.UserInfo, error) {
	return auth.UserInfo{}, errors.New("registration is not supported here — tgdigest logs into an existing account")
}

// readLine reads one prompt answer; a final line without trailing newline still counts.
func (a *interactiveAuth) readLine() (string, error) {
	line, err := a.r.ReadString('\n')
	return strings.TrimSpace(line), err // caller decides whether EOF-with-content is acceptable
}
