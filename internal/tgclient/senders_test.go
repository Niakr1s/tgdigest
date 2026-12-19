package tgclient

import (
	"context"
	"errors"
	"io"
	"os"
	"strings"
	"testing"

	"github.com/gotd/td/tg"
)

func TestResolveSendersChunksAt200(t *testing.T) {
	var chunkSizes []int
	api := &fakeAPI{users: func(_ context.Context, id []tg.InputUserClass) ([]tg.UserClass, error) {
		chunkSizes = append(chunkSizes, len(id))
		out := make([]tg.UserClass, 0, len(id))
		for _, p := range id {
			u := p.(*tg.InputUser)
			out = append(out, &tg.User{ID: u.UserID, Username: nameFor(u.UserID)})
		}
		return out, nil
	}}

	ids := make([]int64, 450) // forces three chunks: 200 + 200 + 50
	for i := range ids {
		ids[i] = int64(1000 + i)
	}
	got, err := ResolveSenderIdentities(context.Background(), api, ids)
	if err != nil {
		t.Fatalf("resolve: %v", err)
	}
	if len(chunkSizes) != 3 || chunkSizes[0] != 200 || chunkSizes[1] != 200 || chunkSizes[2] != 50 {
		t.Errorf("chunk sizes = %v, want [200 200 50]", chunkSizes)
	}
	if len(got) != 450 || got[0].TgID != 1000 || got[0].Username != nameFor(1000) {
		t.Errorf("identities = %d rows, first %+v", len(got), got[0])
	}
}

func nameFor(id int64) string { return "user" + itoa(int(id)) }

func TestResolveSendersFailingChunkWarnsAndContinues(t *testing.T) {
	poison := int64(5)
	api := &fakeAPI{users: func(_ context.Context, id []tg.InputUserClass) ([]tg.UserClass, error) {
		for _, p := range id { // any chunk containing the poison id fails whole
			if p.(*tg.InputUser).UserID == poison {
				return nil, errors.New("server exploded")
			}
		}
		out := make([]tg.UserClass, 0, len(id))
		for _, p := range id {
			u := p.(*tg.InputUser)
			out = append(out, &tg.User{ID: u.UserID})
		}
		return out, nil
	}}

	// 201 ids -> chunk one is [poison + 199 good], chunk two is the single id 299.
	ids := []int64{poison}
	for i := int64(100); i < 300; i++ {
		ids = append(ids, i)
	}

	// capture stderr for the warning contract
	oldStderr := os.Stderr
	r, w, _ := os.Pipe()
	os.Stderr = w
	got, err := ResolveSenderIdentities(context.Background(), api, ids)
	w.Close()
	os.Stderr = oldStderr
	warned, _ := io.ReadAll(r)

	if err != nil {
		t.Fatalf("best-effort resolution must not fail the run: %v", err)
	}
	if len(got) != 1 || got[0].TgID != 299 { // chunk one lost whole; chunk two resolved — retry later heals the rest
		t.Errorf("resolved = %+v, want only id 299", got)
	}
	s := string(warned)
	for _, want := range []string{"warning: could not resolve 200 sender id(s)", "no author name until a later fetch retries"} {
		if !strings.Contains(s, want) {
			t.Errorf("stderr missing %q: %q", want, s)
		}
	}
}

func TestResolveSendersContextCancelAborts(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	api := &fakeAPI{users: func(ctx context.Context, _ []tg.InputUserClass) ([]tg.UserClass, error) {
		cancel() // fail the chunk with a cancelled context: must abort, not warn-and-continue
		return nil, ctx.Err()
	}}
	if _, err := ResolveSenderIdentities(ctx, api, []int64{1}); !errors.Is(err, context.Canceled) {
		t.Errorf("cancel = %v, want context.Canceled propagated", err)
	}
}

func TestResolveSendersEmptyInput(t *testing.T) {
	api := &fakeAPI{} // any RPC would hit the stub-missing error
	got, err := ResolveSenderIdentities(context.Background(), api, nil)
	if err != nil || len(got) != 0 {
		t.Errorf("empty input = %d (%v)", len(got), err)
	}
}
