package tgclient

import (
	"context"
	"fmt"
	"time"

	"github.com/gotd/td/tg"
)

// Item is one downloaded message in store-ready shape. RawJSON stays empty: the
// Python side archived a full msg.to_dict() dump that nothing ever read; the Go
// port keeps the column (schema symmetry) but stores NULL — native behavior over
// archaeology. Service messages are included with empty text, exactly as before
// (rule 7's textless-post handling takes care of them downstream).
type Item struct {
	MessageID int64
	Date      time.Time // Unix seconds UTC from the wire
	Text      string    // covers plain messages AND media captions: MTProto carries
	// both in one field, there is no separate caption anywhere in the schema
	ReplyTo  *int64 // reply-chain link (or general chat / topic root bookkeeping)
	SenderID *int64
}

// DownloadOptions controls one history pull. MinID is a local cutoff: messages
// with id <= MinID end the walk (Telegram rejects server-side min_id on this
// RPC — same emulation Telethon performed). Limit 0 means unlimited.
type DownloadOptions struct {
	MinID int64
	Limit int
}

const historyPageSize = 100

// DownloadMessages walks a peer's history newest-first and returns store-ready items.
// Window mode (Limit=N, MinID=0) yields the newest N posts regardless of stored state;
// catch-up mode (MinID=bookmark, Limit=0) yields everything newer than the bookmark,
// uncapped. The walk stops on: limit reached, cutoff hit, empty page, or a page that
// makes no id progress — the last guard replaces Telethon's duplicate-id stop and keeps
// pathological servers from spinning forever. Store upserts dedupe anything overlapping.
func DownloadMessages(ctx context.Context, api rpcAPI, peer tg.InputPeerClass, opts DownloadOptions) ([]Item, error) {
	var out []Item
	offsetID := 0      // 0 = start at the newest message
	lastID := int64(0) // smallest id collected so far; also the no-progress guard

	for {
		if opts.Limit > 0 && len(out) >= opts.Limit {
			break
		}
		resp, err := callWithFloodWait(ctx, func() (tg.MessagesMessagesClass, error) {
			return api.MessagesGetHistory(ctx, &tg.MessagesGetHistoryRequest{
				Peer:     peer,
				OffsetID: offsetID,
				Limit:    historyPageSize,
			})
		})
		if err != nil {
			return nil, fmt.Errorf("fetch message history: %w", err)
		}

		page, err := messagesOf(resp)
		if err != nil {
			return nil, err // unexpected wrapper flavor — loud failure beats silent truncation
		}
		if len(page) == 0 {
			break
		}

		done := false
		collectedThisPage := 0
		for _, m := range page { // arrival order: newest first, ids strictly descending
			item, ok := extractItem(m)
			if !ok {
				continue // MessageEmpty-style placeholder or undecodable shape
			}
			if opts.MinID > 0 && item.MessageID <= opts.MinID {
				done = true // bookmark cutoff reached — everything older is irrelevant
				break
			}
			if lastID != 0 && item.MessageID >= lastID {
				done = true // duplicate / no progress: stop like Telethon's range check did
				break
			}
			out = append(out, item)
			lastID = item.MessageID
			collectedThisPage++
			if opts.Limit > 0 && len(out) >= opts.Limit {
				done = true
				break
			}
		}

		offsetID = int(lastID) // next page starts below everything collected
		if done || collectedThisPage == 0 {
			break
		}
	}
	return out, nil
}

// messagesOf normalizes the response wrapper. messages.getHistory can come back as
// plain Messages or (newer layers) MessagesSlice; NotModified legitimately means "nothing
// new" and stops the walk. Any other flavor is a schema surprise we refuse to swallow.
func messagesOf(resp tg.MessagesMessagesClass) ([]tg.MessageClass, error) {
	switch r := resp.(type) {
	case *tg.MessagesMessages:
		return r.Messages, nil
	case *tg.MessagesMessagesSlice:
		return r.Messages, nil
	case *tg.MessagesMessagesNotModified:
		return nil, nil
	default:
		return nil, fmt.Errorf("unexpected history response %T", resp)
	}
}

// extractItem maps one wire message to its stored form; ok=false skips placeholders.
func extractItem(m tg.MessageClass) (Item, bool) {
	switch v := m.(type) {
	case *tg.Message:
		item := Item{MessageID: int64(v.ID), Date: unixTime(v.Date), Text: v.Message}
		if rh, ok := v.ReplyTo.(*tg.MessageReplyHeader); ok {
			if target, present := rh.GetReplyToMsgID(); present && target != 0 {
				t := int64(target)
				item.ReplyTo = &t
			}
		}
		item.SenderID = senderIDOf(v.FromID)
		return item, true
	case *tg.MessageService:
		item := Item{MessageID: int64(v.ID), Date: unixTime(v.Date)} // textless by nature (rule 7)
		item.SenderID = senderIDOf(v.FromID)
		if rh, ok := v.ReplyTo.(*tg.MessageReplyHeader); ok {
			if target, present := rh.GetReplyToMsgID(); present && target != 0 {
				t := int64(target)
				item.ReplyTo = &t
			}
		}
		return item, true
	default:
		return Item{}, false
	}
}

// senderIDOf normalizes a message's from-peer to the internal form used everywhere
// else. gotd hands typed peers (internal ids only), so Python's defensive -100…
// stripping has nothing to do here — broadcast-channel and anonymous-admin posts simply
// carry the host channel's id, which orchestration excludes before sender caching.
func senderIDOf(p tg.PeerClass) *int64 {
	switch v := p.(type) {
	case *tg.PeerUser:
		if v.UserID != 0 {
			id := v.UserID
			return &id
		}
	case *tg.PeerChannel:
		if v.ChannelID != 0 {
			id := v.ChannelID
			return &id
		}
	case *tg.PeerChat:
		if v.ChatID != 0 {
			id := v.ChatID
			return &id
		}
	}
	return nil
}

func unixTime(sec int) time.Time { return time.Unix(int64(sec), 0).UTC() }
