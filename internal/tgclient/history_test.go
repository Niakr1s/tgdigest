package tgclient

import (
	"context"
	"errors"
	"testing"
	"time"

	"github.com/gotd/td/tg"
)

// descendingHistory stubs an exclusive-offset server: with cursor c it returns
// up to 100 messages with ids < c (c == 0 starts at topID), newest first.
func descendingHistory(topID, count int) func(ctx context.Context, req *tg.MessagesGetHistoryRequest) (tg.MessagesMessagesClass, error) {
	remaining := count
	return func(_ context.Context, req *tg.MessagesGetHistoryRequest) (tg.MessagesMessagesClass, error) {
		start := topID
		if req.OffsetID > 0 {
			start = req.OffsetID - 1 // strictly older than the cursor
		}
		n := min(historyPageSize, remaining)
		if start-n+1 < 1 {
			n = max(0, start)
		}
		remaining -= n
		msgs := make([]*tg.Message, 0, n)
		for i := 0; i < n; i++ {
			id := start - i
			msgs = append(msgs, msg(id, 1_700_000_000+id, "post "+itoa(id), peerUser(42), nil))
		}
		return msgsPage(msgs...), nil
	}
}

func itoa(n int) string {
	if n == 0 {
		return "0"
	}
	var buf []byte
	for n > 0 {
		buf = append([]byte{byte('0' + n%10)}, buf...)
		n /= 10
	}
	return string(buf)
}

func TestDownloadWindowLimitAndPagination(t *testing.T) {
	var offsets []int
	api := &fakeAPI{history: func(ctx context.Context, req *tg.MessagesGetHistoryRequest) (tg.MessagesMessagesClass, error) {
		offsets = append(offsets, req.OffsetID)
		return descendingHistory(500, 250)(ctx, req)
	}}

	got, err := DownloadMessages(context.Background(), api, &tg.InputPeerChannel{ChannelID: 1}, DownloadOptions{Limit: 150})
	if err != nil {
		t.Fatalf("download: %v", err)
	}
	if len(got) != 150 {
		t.Fatalf("window size = %d, want 150", len(got))
	}
	if got[0].MessageID != 500 || got[149].MessageID != 351 {
		t.Errorf("window bounds = %d..%d, want 500..351 (newest-first)", got[0].MessageID, got[149].MessageID)
	}
	if len(offsets) != 2 || offsets[0] != 0 || offsets[1] != 401 {
		t.Errorf("page cursors = %v, want [0 401]", offsets)
	}
	// wire dates convert to UTC unix times exactly; text carries through verbatim
	wantID := got[3].MessageID // 497: the generator stamps date = base + id
	if !got[3].Date.Equal(time.Unix(int64(1_700_000_000)+wantID, 0).UTC()) || got[3].Text != "post "+itoa(int(wantID)) {
		t.Errorf("row conversion = %v / %q (id %d)", got[3].Date, got[3].Text, wantID)
	}
	if got[0].SenderID == nil || *got[0].SenderID != 42 {
		t.Errorf("sender not extracted: %+v", got[0])
	}
}

func TestDownloadCatchupMinIDCutoff(t *testing.T) {
	api := &fakeAPI{history: descendingHistory(500, 600)}
	got, err := DownloadMessages(context.Background(), api, &tg.InputPeerChannel{ChannelID: 1}, DownloadOptions{MinID: 450})
	if err != nil {
		t.Fatalf("download: %v", err)
	}
	// everything strictly newer than the bookmark: 500..451; the cutoff message itself is out
	if len(got) != 50 || got[0].MessageID != 500 || got[49].MessageID != 451 {
		t.Errorf("catch-up window = %d items, bounds %d..%d, want 50 items 500..451",
			len(got), firstID(got), lastID(got))
	}
}

func TestDownloadStopsAtEmptyPage(t *testing.T) {
	calls := 0
	api := &fakeAPI{history: func(_ context.Context, req *tg.MessagesGetHistoryRequest) (tg.MessagesMessagesClass, error) {
		calls++
		if calls == 1 {
			return msgsPage(msg(9, 1, "only", peerUser(1), nil)), nil
		}
		return &tg.MessagesMessages{}, nil // short/empty second page ends the walk normally
	}}
	got, err := DownloadMessages(context.Background(), api, &tg.InputPeerChannel{ChannelID: 1}, DownloadOptions{})
	if err != nil || len(got) != 1 || calls != 2 {
		t.Errorf("got %d items (%v), calls=%d; want 1 item and a second (empty) page", len(got), err, calls)
	}
}

func TestDownloadNotModifiedIsCleanStop(t *testing.T) {
	api := &fakeAPI{history: func(_ context.Context, _ *tg.MessagesGetHistoryRequest) (tg.MessagesMessagesClass, error) {
		return &tg.MessagesMessagesNotModified{}, nil
	}}
	got, err := DownloadMessages(context.Background(), api, &tg.InputPeerChat{ChatID: 1}, DownloadOptions{})
	if err != nil || len(got) != 0 {
		t.Errorf("not-modified = %d items (%v), want clean empty result", len(got), err)
	}
}

func TestDownloadUnknownWrapperIsLoud(t *testing.T) {
	api := &fakeAPI{history: func(_ context.Context, _ *tg.MessagesGetHistoryRequest) (tg.MessagesMessagesClass, error) {
		return &tg.MessagesChannelMessages{}, nil // a flavor the port does not know: refuse to swallow it
	}}
	if _, err := DownloadMessages(context.Background(), api, &tg.InputPeerChat{ChatID: 1}, DownloadOptions{}); err == nil {
		t.Fatal("unknown response wrapper silently truncated history")
	}
}

func TestDownloadAntiSpinOnRepeatingPage(t *testing.T) {
	page := msgsPage( // same ids every time — a pathological server must not spin the loop
		msg(500, 1, "a", peerUser(1), nil), msg(499, 1, "b", peerUser(1), nil), msg(498, 1, "c", peerUser(1), nil))
	calls := 0
	api := &fakeAPI{history: func(_ context.Context, _ *tg.MessagesGetHistoryRequest) (tg.MessagesMessagesClass, error) {
		calls++
		if calls > 5 {
			t.Errorf("loop ran %d pages despite zero progress", calls)
		}
		return page, nil
	}}
	got, err := DownloadMessages(context.Background(), api, &tg.InputPeerChannel{ChannelID: 1}, DownloadOptions{})
	if err != nil {
		t.Fatalf("download: %v", err)
	}
	if len(got) != 3 || calls != 2 {
		t.Errorf("anti-spin = %d items over %d pages, want 3 items and a stop after the repeat page", len(got), calls)
	}
}

func TestDownloadPropagatesErrors(t *testing.T) {
	api := &fakeAPI{history: func(_ context.Context, _ *tg.MessagesGetHistoryRequest) (tg.MessagesMessagesClass, error) {
		return nil, errors.New("boom")
	}}
	if _, err := DownloadMessages(context.Background(), api, &tg.InputPeerChat{ChatID: 1}, DownloadOptions{}); err == nil {
		t.Fatal("RPC failure swallowed")
	}
}

func TestExtractItemShapes(t *testing.T) {
	replyTo := 77
	m := msg(5, 1000, "hello", peerChan(-1), &replyTo) // channel-as-sender keeps its raw id here; orchestration filters later
	item, ok := extractItem(m)
	if !ok || item.MessageID != 5 || item.Text != "hello" {
		t.Fatalf("plain message = %+v (%v)", item, ok)
	}
	if item.ReplyTo == nil || *item.ReplyTo != 77 {
		t.Errorf("reply flag bit not honored: %+v", item)
	}
	if item.SenderID == nil || *item.SenderID != -1 {
		t.Errorf("channel sender = %v", item.SenderID)
	}

	// reply header present but flag unset -> no reply (wire semantics)
	noFlag := &tg.Message{ID: 6, Date: 1, ReplyTo: &tg.MessageReplyHeader{ReplyToMsgID: 77}}
	item, _ = extractItem(noFlag)
	if item.ReplyTo != nil {
		t.Errorf("unflagged reply header leaked: %+v", item)
	}

	// service message: included, textless (rule 7), sender + reply when present
	svc := &tg.MessageService{ID: 8, Date: 2, FromID: peerChat(3), ReplyTo: &tg.MessageReplyHeader{Flags: 1 << 4, ReplyToMsgID: 8}}
	item, ok = extractItem(svc)
	if !ok || item.Text != "" || item.SenderID == nil || *item.SenderID != 3 || item.ReplyTo == nil || *item.ReplyTo != 8 {
		t.Errorf("service message shape = %+v (%v)", item, ok)
	}

	// zero/absent sender -> nil (Python's `or None` parity)
	item, _ = extractItem(&tg.Message{ID: 9, Date: 3, FromID: &tg.PeerUser{UserID: 0}})
	if item.SenderID != nil {
		t.Errorf("zero sender should be nil: %+v", item)
	}
	item, _ = extractItem(&tg.Message{ID: 10, Date: 3})
	if item.SenderID != nil || item.ReplyTo != nil {
		t.Errorf("bare message should have no sender/reply: %+v", item)
	}
}

func firstID(items []Item) int64 {
	if len(items) == 0 {
		return 0
	}
	return items[0].MessageID
}

func lastID(items []Item) int64 {
	if len(items) == 0 {
		return 0
	}
	return items[len(items)-1].MessageID
}
