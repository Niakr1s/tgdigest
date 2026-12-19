package tgclient

import (
	"context"
	"errors"
	"fmt"
	"os"

	"github.com/gotd/td/tg"
)

// SenderIdentity is a resolved poster identity in cache-ready shape. Empty strings
// mean "field absent" — the store's sentinel rule turns them into SQL NULL on write,
// and label rendering falls back through username > full name > title > unknown(<id>).
type SenderIdentity struct {
	TgID      int64
	Username  string
	FirstName string
	LastName  string
	Title     string
}

const senderChunkSize = 200 // Telegram caps users.getUsers at 200 peers per call

// ResolveSenderIdentities looks up poster peer ids as display identities, in chunks.
// A failing chunk warns on stderr and stays unresolved — those posts simply render
// unknown(<id>) until a later fetch retries; best-effort attribution must never sink
// the download (mirrors Python's contract verbatim). Callers pass only ids missing from
// the identity cache (cache-once lives in the store layer), so repeat fetches cost zero RPCs.
func ResolveSenderIdentities(ctx context.Context, api rpcAPI, ids []int64) ([]SenderIdentity, error) {
	var out []SenderIdentity
	for i := 0; i < len(ids); i += senderChunkSize {
		chunk := ids[i:min(i+senderChunkSize, len(ids))]
		users, err := callWithFloodWait(ctx, func() ([]tg.UserClass, error) {
			peers := make([]tg.InputUserClass, 0, len(chunk))
			for _, id := range chunk {
				peers = append(peers, &tg.InputUser{UserID: id})
			}
			return api.UsersGetUsers(ctx, peers)
		})
		if err != nil {
			if errors.Is(err, context.Canceled) || errors.Is(err, context.DeadlineExceeded) {
				return nil, err // a cancelled run must not limp on through warnings
			}
			fmt.Fprintf(os.Stderr, "warning: could not resolve %d sender id(s) (%v) — those posts show "+
				"no author name until a later fetch retries\n", len(chunk), err)
			continue
		}
		for _, u := range users {
			out = append(out, identityOf(u))
		}
	}
	return out, nil
}

// identityOf extracts display fields from a resolved user. gotd types the
// users.getUsers payload as UserClass — the channel/chat shapes Python's getattr
// defaults defensively tolerated cannot appear here at the type level, so only
// the user flavor needs handling (sender identities for channel-as-author are
// excluded before this call anyway: broadcast posts carry the host tg_id).
func identityOf(u tg.UserClass) SenderIdentity {
	if v, ok := u.(*tg.User); ok {
		return SenderIdentity{TgID: v.ID, Username: v.Username, FirstName: v.FirstName, LastName: v.LastName}
	}
	return SenderIdentity{} // unknown flavor: keep the slot, fields stay empty
}
