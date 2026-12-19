package digest

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"testing"

	"tgdigest/internal/config"
)

// chatServer stubs a llama.cpp completion endpoint: records each request body and answers with the
// canned choices JSON.
type chatServer struct {
	srv       *httptest.Server
	requests  []map[string]any
	paths     []string
	respondTo func(body map[string]any) (int, string)
}

func newChatServer(t *testing.T, respond func(body map[string]any) (int, string)) *chatServer {
	t.Helper()
	cs := &chatServer{respondTo: respond}
	cs.srv = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		raw, _ := io.ReadAll(r.Body)
		var body map[string]any
		_ = json.Unmarshal(raw, &body)
		cs.requests = append(cs.requests, body)
		cs.paths = append(cs.paths, r.URL.Path)
		status, payload := cs.respondTo(body)
		w.WriteHeader(status)
		io.WriteString(w, payload)
	}))
	t.Cleanup(cs.srv.Close)
	return cs
}

// completionJSON builds a chat.completions response; finishReason "" serializes as JSON null (the
// realistic "no truncation" shape the Python side checks with getattr(..., None) == "length").
func completionJSON(content string, finishReason string) string {
	contentRaw, _ := json.Marshal(content)
	fin := "null"
	if finishReason != "" {
		raw, _ := json.Marshal(finishReason)
		fin = string(raw)
	}
	return `{"choices": [{"message": {"role": "assistant", "content": ` + string(contentRaw) +
		`}, "finish_reason": ` + fin + `}]}`
}

func testSettings(baseURL string) config.Settings {
	return config.Settings{
		LLM:    config.LLMSettings{BaseURL: baseURL, Model: "test-model", Temperature: 0.2, MaxTokens: 512},
		Digest: config.DigestSettings{},
		Paths:  config.PathSettings{OutDir: "out"},
	}
}

func TestChatRequestShapeAndMaxTokensOmission(t *testing.T) {
	// Rule 3 pinned both ways: max_tokens > 0 rides along; <= 0 omits the parameter entirely.
	cs := newChatServer(t, func(_ map[string]any) (int, string) { return 200, completionJSON("  digest body  ", "") })
	settings := testSettings(cs.srv.URL)

	got, err := Chat(context.Background(), settings, "sys prompt", "user content")
	if err != nil {
		t.Fatalf("chat: %v", err)
	}
	if got != "digest body" { // model text is trimmed at the seam; passthrough happens later
		t.Errorf("content = %q", got)
	}
	if len(cs.requests) != 1 || cs.paths[0] != "/chat/completions" {
		t.Fatalf("requests = %+v paths = %+v", cs.requests, cs.paths)
	}
	req := cs.requests[0]
	if req["model"] != "test-model" {
		t.Errorf("model = %v", req["model"])
	}
	if req["temperature"] != 0.2 {
		t.Errorf("temperature = %v, want always-sent 0.2", req["temperature"])
	}
	if req["max_tokens"] != float64(512) {
		t.Errorf("max_tokens = %v, want the configured 512", req["max_tokens"])
	}
	msgs, ok := req["messages"].([]any)
	if !ok || len(msgs) != 2 {
		t.Fatalf("messages = %v", req["messages"])
	}
	first := msgs[0].(map[string]any)
	second := msgs[1].(map[string]any)
	if first["role"] != "system" || first["content"] != "sys prompt" {
		t.Errorf("system message = %v", first)
	}
	if second["role"] != "user" || second["content"] != "user content" {
		t.Errorf("user message = %v", second)
	}

	// Unlimited mode: the key must be absent, not zero.
	settings.LLM.MaxTokens = 0
	if _, err := Chat(context.Background(), settings, "s", "u"); err != nil {
		t.Fatalf("chat unlimited: %v", err)
	}
	if _, present := cs.requests[1]["max_tokens"]; present {
		t.Error("max_tokens must be omitted entirely when <= 0 (rule 3)")
	}
	settings.LLM.MaxTokens = -5
	if _, err := Chat(context.Background(), settings, "s", "u"); err != nil {
		t.Fatalf("chat negative: %v", err)
	}
	if _, present := cs.requests[2]["max_tokens"]; present {
		t.Error("negative max_tokens must also be omitted (rule 3)")
	}
}

func TestChatServerTruncationWarns(t *testing.T) {
	cs := newChatServer(t, func(_ map[string]any) (int, string) { return 200, completionJSON("partial", "length") })

	oldStderr := os.Stderr
	r, w, _ := os.Pipe()
	os.Stderr = w
	_, err := Chat(context.Background(), testSettings(cs.srv.URL), "s", "u")
	w.Close()
	os.Stderr = oldStderr
	note, _ := io.ReadAll(r)

	if err != nil { // server truncation warns but is not a failure — the body still comes back
		t.Fatalf("chat: %v", err)
	}
	for _, want := range []string{"cut off by the server", "raise your llama.cpp context size or lower [digest].fetch_limit"} {
		if !strings.Contains(string(note), want) {
			t.Errorf("stderr missing %q: %q", want, note)
		}
	}
}

func TestChatEmptyResponseIsAnError(t *testing.T) {
	for _, payload := range []string{
		completionJSON("", ""),
		completionJSON("   \n ", ""),
		`{"choices": []}`,
		`{"nonsense": true}`,
	} {
		cs := newChatServer(t, func(_ map[string]any) (int, string) { return 200, payload })
		_, err := Chat(context.Background(), testSettings(cs.srv.URL), "s", "u")
		if err == nil || !IsDigestError(err) {
			t.Errorf("payload %q: want DigestError, got %v", payload, err)
			continue
		}
		if !strings.Contains(err.Error(), "empty response") && !strings.Contains(err.Error(), "malformed") {
			t.Errorf("payload %q: unexpected message %q", payload, err)
		}
	}
}

func TestChatUnreachableServerHintsAtConfig(t *testing.T) {
	cs := newChatServer(t, func(_ map[string]any) (int, string) { return 200, "{}" })
	url := cs.srv.URL
	cs.srv.Close() // kill it: connection refused is the realistic llama.cpp-down case

	_, err := Chat(context.Background(), testSettings(url), "s", "u")
	if err == nil || !IsDigestError(err) {
		t.Fatalf("want DigestError, got %v", err)
	}
	if !strings.Contains(err.Error(), "is a llama.cpp server running at "+url) {
		t.Errorf("message missing the config hint: %q", err)
	}
}

func TestChatHTTPErrorSurfacesStatus(t *testing.T) {
	cs := newChatServer(t, func(_ map[string]any) (int, string) { return 503, "model loading" })
	_, err := Chat(context.Background(), testSettings(cs.srv.URL), "s", "u")
	if err == nil || !IsDigestError(err) {
		t.Fatalf("want DigestError, got %v", err)
	}
	for _, want := range []string{"HTTP 503", "model loading", "llama.cpp server"} {
		if !strings.Contains(err.Error(), want) {
			t.Errorf("message missing %q: %q", want, err)
		}
	}
}

func TestChatCompletionsURLToleratesTrailingSlash(t *testing.T) {
	for _, base := range []string{"http://x:1/v1", "http://x:1/v1/", "http://x:1"} {
		if got := chatCompletionsURL(base); !strings.HasSuffix(got, "/chat/completions") || strings.Contains(got, "//chat") {
			t.Errorf("chatCompletionsURL(%q) = %q", base, got)
		}
	}
}
