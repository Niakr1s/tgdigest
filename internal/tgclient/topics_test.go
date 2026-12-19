package tgclient

import (
	"context"
	"errors"
	"testing"

	"github.com/gotd/td/tg"
	"github.com/gotd/td/tgerr"
)

func topicPage(ids ...int64) *tg.MessagesForumTopics {
	out := &tg.MessagesForumTopics{}
	for _, id := range ids {
		out.Topics = append(out.Topics, &tg.ForumTopic{ID: int(id), Title: titleFor(id)})
	}
	out.Count = len(ids)
	return out
}

func topicPageClosed(ids ...int64) *tg.MessagesForumTopics {
	page := topicPage(ids...)
	for _, tc := range page.Topics {
		ft := tc.(*tg.ForumTopic)
		ft.Closed = true
		ft.TopMessage = int(ft.ID) + 1000
	}
	return page
}

func titleFor(id int64) string { return topicTitlePrefix + itoa(int(id)) }

const topicTitlePrefix = "topic-"

func TestEnumerateTopicsSinglePage(t *testing.T) {
	calls := 0
	api := &fakeAPI{topics: func(_ context.Context, req *tg.MessagesGetForumTopicsRequest) (*tg.MessagesForumTopics, error) {
		calls++
		if req.OffsetTopic != 0 || req.Limit != topicPageSize {
			t.Errorf("first request = offset %d limit %d", req.OffsetTopic, req.Limit)
		}
		return topicPageClosed(3, 2, 1), nil // newest-first ids; closed + top message set
	}}

	got, err := EnumerateForumTopics(context.Background(), api, &tg.InputPeerChannel{ChannelID: 9})
	if err != nil {
		t.Fatalf("enumerate: %v", err)
	}
	if len(got) != 3 || calls != 1 {
		t.Fatalf("topics = %+v (%d calls), want 3 in one page", got, calls)
	}
	if got[0].ID != 3 || got[0].Title != "topic-3" || !got[0].Closed || got[0].TopMessage == nil || *got[0].TopMessage != 1003 {
		t.Errorf("first topic = %+v", got[0])
	}
}

func TestEnumerateTopicsAbsentMeansNilTopMessage(t *testing.T) {
	api := &fakeAPI{topics: func(_ context.Context, _ *tg.MessagesGetForumTopicsRequest) (*tg.MessagesForumTopics, error) {
		return topicPage(5), nil // TopMessage left zero == flag unset -> NULL in cache
	}}
	got, err := EnumerateForumTopics(context.Background(), api, &tg.InputPeerChannel{ChannelID: 9})
	if err != nil || len(got) != 1 || got[0].TopMessage != nil {
		t.Errorf("absent top message = %+v (%v)", got, err)
	}
}

func TestEnumerateTopicsPaginationAndCursor(t *testing.T) {
	var cursors []int
	full1 := make([]int64, 0, topicPageSize) // page 1: ids 300..201 (newest first), full page
	for i := int64(300); i >= 201; i-- {
		full1 = append(full1, i)
	}
	page2 := []int64{200, 199} // short second page ends the walk

	api := &fakeAPI{topics: func(_ context.Context, req *tg.MessagesGetForumTopicsRequest) (*tg.MessagesForumTopics, error) {
		cursors = append(cursors, req.OffsetTopic)
		if req.OffsetTopic == 0 {
			return topicPage(full1...), nil
		}
		return topicPage(page2...), nil
	}}

	got, err := EnumerateForumTopics(context.Background(), api, &tg.InputPeerChannel{ChannelID: 9})
	if err != nil {
		t.Fatalf("enumerate: %v", err)
	}
	if len(got) != topicPageSize+2 {
		t.Fatalf("topics = %d, want %d across two pages", len(got), topicPageSize+2)
	}
	if len(cursors) != 2 || cursors[0] != 0 || cursors[1] != 201 {
		t.Errorf("cursors = %v, want [0 201] (oldest id of page one)", cursors)
	}
	if got[len(got)-1].ID != 199 {
		t.Errorf("last topic id = %d", got[len(got)-1].ID)
	}
}

func TestEnumerateTopicsStopsOnRepeatedPage(t *testing.T) {
	full := make([]int64, 0, topicPageSize)
	for i := int64(300); i > 300-topicPageSize; i-- {
		full = append(full, i)
	}
	calls := 0
	api := &fakeAPI{topics: func(_ context.Context, _ *tg.MessagesGetForumTopicsRequest) (*tg.MessagesForumTopics, error) {
		calls++
		return topicPage(full...), nil // same full page forever: no fresh ids -> stop, never spin
	}}
	got, err := EnumerateForumTopics(context.Background(), api, &tg.InputPeerChannel{ChannelID: 9})
	if err != nil || len(got) != topicPageSize || calls != 2 {
		t.Errorf("repeat-page guard = %d topics over %d calls (%v), want %d over 2", len(got), calls, err, topicPageSize)
	}
}

func TestEnumerateTopicsNotAForumIsNilNil(t *testing.T) {
	api := &fakeAPI{topics: func(_ context.Context, _ *tg.MessagesGetForumTopicsRequest) (*tg.MessagesForumTopics, error) {
		return nil, tgerr.New(400, "CHANNEL_PRIVATE") // any server RPC error == not a forum (rule 13)
	}}
	got, err := EnumerateForumTopics(context.Background(), api, &tg.InputPeerChannel{ChannelID: 9})
	if err != nil || got != nil {
		t.Errorf("not-a-forum = %+v (%v), want (nil, nil)", got, err)
	}
}

func TestEnumerateTopicsNetworkErrorPropagates(t *testing.T) {
	api := &fakeAPI{topics: func(_ context.Context, _ *tg.MessagesGetForumTopicsRequest) (*tg.MessagesForumTopics, error) {
		return nil, errors.New("connection reset") // transport failure must not masquerade as "not a forum"
	}}
	if _, err := EnumerateForumTopics(context.Background(), api, &tg.InputPeerChannel{ChannelID: 9}); err == nil {
		t.Fatal("network error swallowed as 'not a forum'")
	}
}
