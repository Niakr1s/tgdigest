package cli

import (
	"fmt"
	"sort"
	"strconv"
	"strings"

	"tgdigest/internal/store"
	"tgdigest/internal/tgclient"
)

// channelIndex is the pure-DB spec snapshot every stored-channel command resolves against:
// numeric ids, lowercased usernames and lowercased aliases (rules 13/15). Built once per
// invocation so resolution order stays bit-for-bit identical across commands.
type channelIndex struct {
	byID    map[int64]store.ChannelRow
	byUser  map[string]store.ChannelRow
	byAlias map[string]store.ChannelRow
	rows    []store.ChannelRow // insertion/listing order preserved for whole-DB iterations
}

func snapshot(st *store.Store) (channelIndex, error) {
	rows, err := st.ListChannels()
	if err != nil {
		return channelIndex{}, err
	}
	ix := channelIndex{
		byID:    make(map[int64]store.ChannelRow, len(rows)),
		byUser:  make(map[string]store.ChannelRow, len(rows)),
		byAlias: make(map[string]store.ChannelRow, len(rows)),
		rows:    rows,
	}
	for _, r := range rows {
		ix.byID[r.TgID] = r
		if r.Username != nil && *r.Username != "" {
			ix.byUser[strings.ToLower(*r.Username)] = r
		}
		if r.Alias != nil && *r.Alias != "" {
			ix.byAlias[strings.ToLower(*r.Alias)] = r
		}
	}
	return ix, nil
}

// resolve finds a stored channel row for a normalized spec. Resolution order keeps every existing
// form bit-for-bit — numeric specs match peer ids, string specs match usernames first — and adds
// the alias map as the final fallback, so `-c <alias>` works wherever `@username` does (rule 15).
func (ix channelIndex) resolve(spec tgclient.ChannelSpec) *store.ChannelRow {
	if spec.Numeric {
		if r, ok := ix.byID[spec.ID]; ok {
			return &r
		}
		return nil
	}
	s := strings.ToLower(strings.TrimLeft(spec.Username, "@")) // NormalizeChannelSpec already stripped the noise; belt-and-braces
	if r, ok := ix.byUser[s]; ok {
		return &r
	}
	if allDigits(s) { // a stored username that looks numeric still wins over the alias map
		if r, ok := ix.byID[parseDigits(s)]; ok {
			return &r
		}
	}
	if r, ok := ix.byAlias[s]; ok {
		return &r
	}
	return nil
}

// storedTargets resolves channel specs against stored rows for network use. Targets are live spec
// texts — usernames or peer ids, never alias strings, which Telethon/gotd cannot resolve live;
// deduped per channel. Garbage specs raise ConfigError before anything is returned. Shared by
// `update` and `topics`, both of which only ever work on stored channels (mirrors _stored_targets).
func storedTargets(st *store.Store, specs []string) (targets []string, unknown []string, err error) {
	ix, err := snapshot(st)
	if err != nil {
		return nil, nil, err
	}
	seen := make(map[int64]bool)
	for _, raw := range specs {
		spec, nerr := tgclient.NormalizeChannelSpec(raw) // ConfigError on garbage propagates (exit 2)
		if nerr != nil {
			return nil, nil, nerr
		}
		row := ix.resolve(spec)
		if row == nil {
			unknown = append(unknown, strings.TrimSpace(raw))
			continue
		}
		if seen[row.TgID] {
			continue
		}
		seen[row.TgID] = true
		targets = append(targets, liveSpec(*row))
	}
	return targets, unknown, nil
}

// liveSpec renders a stored row as something the Telegram layer can resolve: the username when
// there is one, else the bare peer id. Aliases are a database-side spec surface only (rule 15).
func liveSpec(row store.ChannelRow) string {
	if row.Username != nil && *row.Username != "" {
		return *row.Username
	}
	return strconv.FormatInt(row.TgID, 10)
}

// label renders a channel the way narration lines do: @username or tg<id>.
func label(row store.ChannelRow) string {
	if row.Username != nil && *row.Username != "" {
		return "@" + *row.Username
	}
	return fmt.Sprintf("tg%d", row.TgID)
}

// joinSortedDedup renders the unknown-spec lists exactly like the Python CLI: sorted, deduped,
// comma-joined.
func joinSortedDedup(items []string) string {
	set := make(map[string]bool, len(items))
	out := make([]string, 0, len(items))
	for _, s := range items {
		if !set[s] {
			set[s] = true
			out = append(out, s)
		}
	}
	sort.Strings(out)
	return strings.Join(out, ", ")
}

func allDigits(s string) bool {
	if s == "" {
		return false
	}
	for i := 0; i < len(s); i++ {
		if s[i] < '0' || s[i] > '9' {
			return false
		}
	}
	return true
}

func parseDigits(s string) int64 {
	var n int64
	for i := 0; i < len(s); i++ {
		n = n*10 + int64(s[i]-'0')
	}
	return n
}
