package tgclient

import (
	"context"

	"github.com/gotd/td/tg"
)

// Topic is one forum topic ("subchat") in cache-ready shape.
type Topic struct {
	ID         int64 // ForumTopic.id — the anchor for everything thread-related (rule 13)
	Title      string
	TopMessage *int64 // cached metadata only; never used as a read anchor
	Closed     bool   // closed topics keep their history and stay digestible
}

const topicPageSize = 100

// EnumerateForumTopics live-lists a forum group's topics (paginated). Returns
// (nil, nil) when the chat is not a forum: only server RPC errors mean that —
// network problems propagate so the fetch fails loudly instead of silently
// skipping stamping (mirrors Python fetch.enumerate_forum_topics). The generous
// 200-page cap and short-page/repeat guards come over verbatim.
func EnumerateForumTopics(ctx context.Context, api rpcAPI, peer tg.InputPeerClass) ([]Topic, error) {
	topics := make([]Topic, 0) // success path is always non-nil — a zero-topic forum lists as empty, not "not a forum"
	seen := make(map[int64]bool)
	offsetTopic := 0

	for range topicPageCap {
		resp, err := callWithFloodWait(ctx, func() (*tg.MessagesForumTopics, error) {
			return api.MessagesGetForumTopics(ctx, &tg.MessagesGetForumTopicsRequest{
				Peer:        peer,
				OffsetTopic: offsetTopic,
				Limit:       topicPageSize,
			})
		})
		if err != nil {
			if isRPCError(err) {
				return nil, nil // not a forum (or not visible): clean "no topics" answer
			}
			return nil, err // transport/local failure — propagate, caller decides fatality
		}

		page := resp.Topics
		fresh := 0
		for _, tc := range page {
			topic, ok := extractTopic(tc)
			if !ok {
				continue
			}
			if seen[topic.ID] {
				continue
			}
			seen[topic.ID] = true
			topics = append(topics, topic)
			fresh++
		}
		if len(page) < topicPageSize || fresh == 0 {
			break // short page, or the server repeated a page — stop rather than spin
		}
		// topics come newest-first by top-message date; continue from the oldest seen
		next := topicLastID(page)
		if next == 0 {
			break // nothing usable on this page — never spin on a zero cursor
		}
		offsetTopic = int(next)
	}
	return topics, nil
}

const topicPageCap = 200

func extractTopic(tc tg.ForumTopicClass) (Topic, bool) {
	t, ok := tc.(*tg.ForumTopic)
	if !ok || t.ID == 0 {
		return Topic{}, false
	}
	out := Topic{ID: int64(t.ID), Title: t.Title, Closed: t.Closed}
	if t.TopMessage != 0 { // gotd leaves conditional fields zero when the flag bit is unset;
		tm := int64(t.TopMessage) // forum top messages are never 0, so zero == absent
		out.TopMessage = &tm
	}
	return out, true
}

// topicLastID returns the id of the last topic on a page (the pagination cursor).
func topicLastID(page []tg.ForumTopicClass) int64 {
	for i := len(page) - 1; i >= 0; i-- {
		if t, ok := page[i].(*tg.ForumTopic); ok && t.ID != 0 {
			return int64(t.ID)
		}
	}
	return 0
}
