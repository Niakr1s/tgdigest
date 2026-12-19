package digest

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"strings"
	"time"

	"tgdigest/internal/config"
)

// DigestError signals an LLM-call failure or an unusable response — the CLI's
// per-target skip surface during summarize (rule 10 keeps it traceback-free).
type DigestError struct{ Msg string }

func (e *DigestError) Error() string { return e.Msg }

// IsDigestError reports whether err is a *DigestError.
func IsDigestError(err error) bool {
	var de *DigestError
	return errors.As(err, &de)
}

// Chat runs one OpenAI-compatible completion against the local llama.cpp server:
// system prompt + user content in, raw model text out. The request mirrors Python's:
// temperature always sent, max_tokens OMITTED entirely when <= 0 (rule 3 — the
// server generates until done; we never truncate or chunk responses client-side).
// A finish_reason of "length" means the SERVER truncated us: warn on stderr naming
// the fix, don't silently cope.
func Chat(ctx context.Context, settings config.Settings, systemPrompt, userContent string) (string, error) {
	reqBody := map[string]any{
		"model":       settings.LLM.Model,
		"messages":    []map[string]string{{"role": "system", "content": systemPrompt}, {"role": "user", "content": userContent}},
		"temperature": settings.LLM.Temperature,
	}
	if settings.LLM.MaxTokens > 0 { // rule 3: <= 0 means the parameter is absent, not zero
		reqBody["max_tokens"] = settings.LLM.MaxTokens
	}

	callCtx := ctx
	if settings.LLM.TimeoutSeconds > 0 {
		var cancel context.CancelFunc
		callCtx, cancel = context.WithTimeout(ctx, time.Duration(settings.LLM.TimeoutSeconds*float64(time.Second)))
		defer cancel()
	}

	payload, err := json.Marshal(reqBody)
	if err != nil { // unreachable in practice: the body is plain strings/numbers
		return "", &DigestError{Msg: fmt.Sprintf("LLM request failed (%v)", err)}
	}

	url := chatCompletionsURL(settings.LLM.BaseURL)
	httpReq, err := http.NewRequestWithContext(callCtx, http.MethodPost, url, bytes.NewReader(payload))
	if err != nil {
		return "", &DigestError{Msg: fmt.Sprintf("LLM request failed (%v)", err)}
	}
	httpReq.Header.Set("Content-Type", "application/json")

	resp, err := http.DefaultClient.Do(httpReq)
	if err != nil {
		return "", &DigestError{Msg: fmt.Sprintf(
			"LLM request failed (%v) — is a llama.cpp server running at %s?", err, settings.LLM.BaseURL)}
	}
	defer resp.Body.Close()

	raw, readErr := io.ReadAll(resp.Body)
	if readErr != nil {
		return "", &DigestError{Msg: fmt.Sprintf("LLM request failed (%v)", readErr)}
	}
	if resp.StatusCode != http.StatusOK {
		return "", &DigestError{Msg: fmt.Sprintf(
			"LLM request failed (HTTP %d: %s) — is a llama.cpp server running at %s?",
			resp.StatusCode, snippet(raw), settings.LLM.BaseURL)}
	}

	var out struct {
		Choices []struct {
			Message struct {
				Content string `json:"content"`
			} `json:"message"`
			FinishReason *string `json:"finish_reason"`
		} `json:"choices"`
	}
	if err := json.Unmarshal(raw, &out); err != nil {
		return "", &DigestError{Msg: fmt.Sprintf("LLM request failed (%v) — malformed response from %s", err, settings.LLM.BaseURL)}
	}
	if len(out.Choices) == 0 {
		return "", &DigestError{Msg: "LLM returned an empty response"}
	}

	choice := out.Choices[0]
	if choice.FinishReason != nil && *choice.FinishReason == "length" {
		fmt.Fprintf(os.Stderr,
			"warning: LLM response was cut off by the server (context/token limit) — "+
				"raise your llama.cpp context size or lower [digest].fetch_limit\n")
	}
	content := strings.TrimSpace(choice.Message.Content)
	if content == "" {
		return "", &DigestError{Msg: "LLM returned an empty response"}
	}
	return content, nil
}

// chatCompletionsURL appends the OpenAI-compatible path to a configured base URL
// (which users point at their server root or /v1 alike; trailing slashes are tolerated).
func chatCompletionsURL(baseURL string) string {
	return strings.TrimRight(baseURL, "/") + "/chat/completions"
}

// snippet keeps an HTTP error body short enough for a one-line stderr message.
func snippet(raw []byte) string {
	s := strings.TrimSpace(string(raw))
	if len(s) > 160 {
		s = s[:160] + "…"
	}
	return s
}
