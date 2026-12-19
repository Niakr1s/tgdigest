package digest

import (
	"fmt"
	"strings"
	"time"
	"unicode"

	"tgdigest/internal/store"
)

// formatDate renders a stored timestamp in system-local time ("YYYY-MM-DD HH:MM"). UTC lives in
// the DB only; every user-facing surface converts — never print a raw stored value. Rows arrive
// with UTC instants (scanned from Unix seconds), so Local() is the whole conversion.
func formatDate(t time.Time) string {
	return t.Local().Format("2006-01-02 15:04")
}

// AuthorLabel renders a post's poster as `name(<tg id>)` — e.g. `durov(777000)` or
// `Ivan Petrov(123456)`. Shared by the prompt lines, the digest posts tail and view -M, so every
// surface shows the same attribution. Priority: username > full name > channel/chat title; a nil
// row (unresolved peer — fetch-time RPC failure leaves ids uncached) lands in the terminal
// `unknown(<id>)` fallback. Callers omit the author segment entirely for NULL sender_id rows, so
// this function always returns a non-empty label for the id it is given. Channel senders get the
// same treatment as users; broadcast-channel repetition is a prompt concern, not a formatting one.
func AuthorLabel(u *store.UserRow, senderID int64) string {
	if u != nil {
		if u.Username != nil && *u.Username != "" {
			return fmt.Sprintf("%s(%d)", *u.Username, senderID)
		}
		full := strings.TrimSpace(strings.Join(nonEmpty(u.FirstName, u.LastName), " "))
		if full != "" {
			return fmt.Sprintf("%s(%d)", full, senderID)
		}
		if u.Title != nil && strings.TrimSpace(*u.Title) != "" {
			return fmt.Sprintf("%s(%d)", strings.TrimSpace(*u.Title), senderID)
		}
	}
	return fmt.Sprintf("unknown(%d)", senderID)
}

// ChannelSenderRow is the pseudo users-cache row for a channel's host chat itself — broadcast
// posts and anonymous forum admins are authored by their own channel/chat, and GetUsers cannot
// fetch channel peers (no RPC needed either: the identity already lives in channels). Username
// wins over title exactly like any other cached sender, so AuthorLabel reads it unchanged.
func ChannelSenderRow(username, title *string) store.UserRow {
	return store.UserRow{Username: username, Title: title}
}

// nonEmpty keeps the non-nil, non-empty members of first/last name for joining.
func nonEmpty(a, b *string) []string {
	var out []string
	for _, p := range []*string{a, b} {
		if p != nil && *p != "" {
			out = append(out, *p)
		}
	}
	return out
}

// DisplayReply is the reply target to *show* for a post, or nil. Forum thread roots chain to their
// own topic (reply_to_msg_id == thread_id — that link is how topics get resolved, not a real
// post-to-post reply), so those render as ordinary posts with no arrow. Real replies — including
// orphans whose target isn't stored — always show `→ #<target>`.
func DisplayReply(replyTo, threadID *int64) *int64 {
	if replyTo == nil {
		return nil
	}
	if threadID != nil && *replyTo == *threadID {
		return nil // Telegram's bookkeeping link to the topic itself, not a reply
	}
	return replyTo
}

// CollapseBlankLines removes empty and whitespace-only lines inside one message body. Telegram
// messages carry blank-line spacing between their own paragraphs; every surface that renders a post
// passes text through here so each message stays visually one block. Line structure is preserved —
// only fully empty lines drop. Storage keeps the original text verbatim (render-time only).
func CollapseBlankLines(text string) string {
	var kept []string
	for _, line := range strings.Split(text, "\n") {
		if strings.TrimSpace(line) != "" {
			kept = append(kept, line)
		}
	}
	return strings.Join(kept, "\n")
}

// ForumSection is one display grouping of forum-shaped rows.
type ForumSection struct {
	Label string // `<title> (#<tid>)` or bare `#<tid>` when uncached/deleted; "No topic" for the NULL bucket
	Rows  []store.PostRow
}

// ForumSections returns ordered display sections for forum-shaped rows, or nil. Shared by view and
// the summarizer prompt so both surfaces show the same structure: the NULL-thread bucket comes
// first (labeled "No topic" — those posts belong to no live topic but whole-channel listings must
// not drop them), then one section per topic ordered by its earliest message id, keeping the reading
// flow chronological like flat output. Labels take titles from the cached topics table (pure-DB)
// with `#<tid>` as fallback — the same convention as topic-scoped specs. nil is returned when no row
// carries a thread stamp, so plain channels keep bit-for-bit flat output everywhere. Rows must
// arrive oldest-first (both source queries order by message id): each group's first row sets its
// chronological sort key.
func ForumSections(rows []store.PostRow, titles map[int64]string) []ForumSection {
	anyStamped := false
	for _, r := range rows {
		if r.ThreadID != nil {
			anyStamped = true
			break
		}
	}
	if !anyStamped {
		return nil // plain-channel shaped data: callers keep flat rendering
	}

	var general []store.PostRow
	byTopic := make(map[int64][]store.PostRow)
	order := make([]int64, 0) // first-seen topic ids, in earliest-post order (rows are oldest-first)
	for _, r := range rows {
		if r.ThreadID == nil {
			general = append(general, r)
			continue
		}
		tid := *r.ThreadID
		if _, seen := byTopic[tid]; !seen {
			order = append(order, tid)
		}
		byTopic[tid] = append(byTopic[tid], r)
	}

	sections := make([]ForumSection, 0, len(order)+1)
	if len(general) > 0 {
		sections = append(sections, ForumSection{Label: "No topic", Rows: general})
	}
	for _, tid := range order {
		title := titles[tid]
		label := fmt.Sprintf("#%d", tid)
		if strings.TrimSpace(title) != "" {
			label = fmt.Sprintf("%s (#%d)", title, tid)
		}
		sections = append(sections, ForumSection{Label: label, Rows: byTopic[tid]})
	}
	return sections
}

// PostLine renders one prompt entry: `[#id | author | timestamp]` (+ text). The author segment is
// omitted for legacy NULL-sender rows; unresolved stamped senders show unknown(<id>). Reply
// attribution rides on the author segment (`author → #target`); topic-root chains are hidden and
// legacy rows without an author keep their bit-for-bit shape — same NULL-omission principle as
// sender_id. charLimit > 0 truncates unusually long posts before sending (counted in runes, so a
// Cyrillic post's limit means characters like the user expects).
func PostLine(row store.PostRow, charLimit int64, senders map[int64]store.UserRow) string {
	// collapse interior blank lines first so truncation counts visible content, not paragraph gaps
	text := strings.TrimSpace(CollapseBlankLines(row.Text))
	if charLimit > 0 {
		runes := []rune(text)
		if int64(len(runes)) > charLimit {
			text = strings.TrimRightFunc(string(runes[:charLimit]), unicode.IsSpace) + " …[truncated]"
		}
	}

	parts := []string{fmt.Sprintf("#%d", row.MessageID)}
	if row.SenderID != nil {
		sid := *row.SenderID
		label := AuthorLabel(senderRow(senders, sid), sid)
		if reply := DisplayReply(row.ReplyToMsgID, row.ThreadID); reply != nil {
			label = fmt.Sprintf("%s → #%d", label, *reply)
		}
		parts = append(parts, label)
	}
	parts = append(parts, formatDate(row.Date))
	return "[" + strings.Join(parts, " | ") + "]\n" + text
}

// senderRow fetches a cached identity by peer id (absent ids render unknown via AuthorLabel's nil).
func senderRow(senders map[int64]store.UserRow, sid int64) *store.UserRow {
	if u, ok := senders[sid]; ok {
		return &u
	}
	return nil
}

// MarkdownBlock renders one view -M-style post entry: a bare `### <id>` heading (post structure —
// digests keep them as plain anchors readers can search/jump to by id), an italic author·timestamp
// line with real replies rendered as `→ #<target>` (bare text, never a markdown link; topic-root
// chains hidden via DisplayReply); the author is omitted entirely for legacy NULL-sender rows —
// then the post text with interior blank lines collapsed. No truncation here (the char limit is a
// prompt-only knob).
func MarkdownBlock(row store.PostRow, senders map[int64]store.UserRow) string {
	var who string
	if row.SenderID != nil {
		sid := *row.SenderID
		label := AuthorLabel(senderRow(senders, sid), sid)
		if reply := DisplayReply(row.ReplyToMsgID, row.ThreadID); reply != nil {
			who = fmt.Sprintf("%s → #%d", label, *reply)
		} else {
			who = label
		}
	}
	stamp := formatDate(row.Date)
	if who != "" {
		stamp = who + " · " + stamp
	}
	body := strings.TrimSpace(CollapseBlankLines(row.Text))
	return fmt.Sprintf("### %d\n\n*%s*\n\n%s", row.MessageID, stamp, body)
}

// PostsMarkdown renders post rows in markdown — the single renderer shared by view -M and the
// digest's appended posts section, so both surfaces are structurally identical. Flat (plain channel
// / topic-scoped): entries oldest-first. Forum-shaped whole-channel runs pass sections from
// ForumSections and get H2 topic headings above their entries (NULL bucket first, topics by earliest
// post) — the same grouping the prompt uses. Reply targets are always bare `#<id>` text; nothing is
// linkified anywhere (rule 9's no-anchor decision).
func PostsMarkdown(rows []store.PostRow, senders map[int64]store.UserRow, sections []ForumSection) string {
	if len(sections) == 0 {
		blocks := make([]string, 0, len(rows))
		for _, r := range rows {
			blocks = append(blocks, MarkdownBlock(r, senders))
		}
		return strings.Join(blocks, "\n\n")
	}
	parts := make([]string, 0, len(sections))
	for _, s := range sections {
		blocks := make([]string, 0, len(s.Rows))
		for _, r := range s.Rows {
			blocks = append(blocks, MarkdownBlock(r, senders))
		}
		parts = append(parts, "## Topic: "+s.Label+"\n\n"+strings.Join(blocks, "\n\n"))
	}
	return strings.Join(parts, "\n\n")
}

// PostsUserContent builds the prompt body. Flat (plain channel / single-topic run): `Channel:`
// header + chronological lines. Forum-shaped whole-channel runs pass sections from ForumSections
// and get the same topic-grouped structure view prints — NULL bucket first, then topics by earliest
// post. Truncation of over-long posts applies per PostLine when charLimit > 0.
func PostsUserContent(channelLabel string, rows []store.PostRow, charLimit int64, senders map[int64]store.UserRow, sections []ForumSection) string {
	lines := func(rs []store.PostRow) string {
		out := make([]string, 0, len(rs))
		for _, r := range rs {
			out = append(out, PostLine(r, charLimit, senders))
		}
		return strings.Join(out, "\n\n")
	}

	if len(sections) == 0 {
		header := fmt.Sprintf("Channel: %s\nPosts (%d), chronological:\n\n", channelLabel, len(rows))
		return header + lines(rows)
	}
	header := fmt.Sprintf("Channel: %s\nPosts (%d), grouped by forum topic — sections below,"+
		" each chronological (posts with no topic stamp first):\n\n", channelLabel, len(rows))
	blocks := make([]string, 0, len(sections))
	for _, s := range sections {
		blocks = append(blocks, "--- Topic: "+s.Label+" ---\n"+lines(s.Rows))
	}
	return header + strings.Join(blocks, "\n\n")
}
