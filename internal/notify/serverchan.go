// Package notify sends notifications through Server酱³.
// API: POST https://<uid>.push.ft07.com/send/<sendkey>.send (JSON body with
// title / desp / short / tags). Success requires HTTP 200 and code == 0.
package notify

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/url"
	"regexp"
	"strings"
	"time"

	"xmonitor/internal/provider"
)

// Message is one push.
type Message struct {
	Title string `json:"title"`
	Desp  string `json:"desp,omitempty"`
	Short string `json:"short,omitempty"`
	Tags  string `json:"tags,omitempty"`
}

// Error kinds for delivery.
var (
	ErrAuth      = errors.New("SendKey 无效或认证失败")
	ErrQuota     = errors.New("推送配额或频率受限")
	ErrTemporary = errors.New("临时失败")
	ErrBadConfig = errors.New("推送配置错误")
)

// SendError carries the classified failure.
type SendError struct {
	Kind   error
	Code   string
	Detail string
}

func (e *SendError) Error() string {
	s := e.Kind.Error()
	if e.Code != "" {
		s += " [" + e.Code + "]"
	}
	if e.Detail != "" {
		s += ": " + e.Detail
	}
	return s
}

func (e *SendError) Unwrap() error { return e.Kind }

var uidRe = regexp.MustCompile(`^sctp(\d+)t`)

// Endpoint derives the send URL for a key. apiURL may override it (a full
// URL as provided by the official console, which may embed the key).
func Endpoint(sendKey, apiURL string) (string, error) {
	sendKey = strings.TrimSpace(sendKey)
	apiURL = strings.TrimSpace(apiURL)
	if apiURL != "" {
		u, err := url.Parse(apiURL)
		if err != nil || u.Scheme != "https" || u.Host == "" {
			return "", &SendError{Kind: ErrBadConfig, Detail: "API URL 必须是 https 地址"}
		}
		if !strings.HasSuffix(u.Host, ".ft07.com") {
			return "", &SendError{Kind: ErrBadConfig, Detail: "API URL 必须是 Server酱³ 官方域名 (*.ft07.com)"}
		}
		if strings.Contains(apiURL, ".send") {
			return apiURL, nil
		}
		if sendKey == "" {
			return "", &SendError{Kind: ErrBadConfig, Detail: "缺少 SendKey"}
		}
		return strings.TrimRight(apiURL, "/") + "/send/" + url.PathEscape(sendKey) + ".send", nil
	}
	m := uidRe.FindStringSubmatch(sendKey)
	if m == nil {
		if strings.HasPrefix(sendKey, "SCT") {
			return "", &SendError{Kind: ErrBadConfig, Detail: "这是 Server酱 Turbo 的 SendKey，与 Server酱³ 不通用"}
		}
		return "", &SendError{Kind: ErrBadConfig, Detail: "SendKey 格式应以 sctp<数字>t 开头，或填写官方 API URL"}
	}
	return fmt.Sprintf("https://%s.push.ft07.com/send/%s.send", m[1], url.PathEscape(sendKey)), nil
}

// Mask hides a SendKey for display/logging.
func Mask(key string) string {
	key = strings.TrimSpace(key)
	if len(key) <= 10 {
		return "****"
	}
	return key[:6] + "…" + key[len(key)-4:]
}

// Redact removes key material from any string (URLs in errors, etc).
func Redact(s, key string) string {
	if key != "" {
		s = strings.ReplaceAll(s, key, Mask(key))
		s = strings.ReplaceAll(s, url.PathEscape(key), Mask(key))
	}
	return sendPathRe.ReplaceAllString(s, "/send/****.send")
}

var sendPathRe = regexp.MustCompile(`/send/[^/\s"]+\.send`)

// Client sends messages.
type Client struct {
	HTTP *http.Client
}

// Send delivers a message. It returns the upstream code for logging.
func (c *Client) Send(ctx context.Context, sendKey, apiURL string, m Message) (string, error) {
	ep, err := Endpoint(sendKey, apiURL)
	if err != nil {
		return "", err
	}
	m.Title = truncate(m.Title, 100)
	m.Short = truncate(m.Short, 60)
	m.Desp = truncate(m.Desp, 30000)
	body, _ := json.Marshal(m)
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, ep, bytes.NewReader(body))
	if err != nil {
		return "", &SendError{Kind: ErrBadConfig, Detail: Redact(err.Error(), sendKey)}
	}
	req.Header.Set("Content-Type", "application/json;charset=utf-8")
	req.Header.Set("User-Agent", "xmonitor/1.0")
	resp, err := c.HTTP.Do(req)
	if err != nil {
		return "", &SendError{Kind: ErrTemporary, Detail: Redact(err.Error(), sendKey)}
	}
	defer resp.Body.Close()
	raw, _ := provider.ReadBody(resp.Body)
	var r struct {
		Code    json.RawMessage `json:"code"`
		Message string          `json:"message"`
		Msg     string          `json:"msg"`
		Error   string          `json:"error"`
	}
	_ = json.Unmarshal(raw, &r)
	code := strings.Trim(string(r.Code), `"`)
	msg := r.Message
	if msg == "" {
		msg = r.Msg
	}
	if msg == "" {
		msg = r.Error
	}
	msg = Redact(truncate(msg, 200), sendKey)
	switch {
	case resp.StatusCode == 401 || resp.StatusCode == 403:
		return code, &SendError{Kind: ErrAuth, Code: fmt.Sprint(resp.StatusCode), Detail: msg}
	case resp.StatusCode == 429:
		return code, &SendError{Kind: ErrQuota, Code: "429", Detail: msg}
	case resp.StatusCode >= 500:
		return code, &SendError{Kind: ErrTemporary, Code: fmt.Sprint(resp.StatusCode), Detail: msg}
	case resp.StatusCode != 200:
		return code, &SendError{Kind: ErrBadConfig, Code: fmt.Sprint(resp.StatusCode), Detail: msg}
	}
	if code == "0" {
		return code, nil
	}
	low := strings.ToLower(msg)
	switch {
	case code == "":
		return code, &SendError{Kind: ErrTemporary, Detail: "响应无法解析"}
	case strings.Contains(low, "key") || strings.Contains(msg, "密钥") || strings.Contains(low, "auth"):
		return code, &SendError{Kind: ErrAuth, Code: code, Detail: msg}
	case strings.Contains(low, "limit") || strings.Contains(msg, "超过") || strings.Contains(msg, "频") || strings.Contains(low, "quota"):
		return code, &SendError{Kind: ErrQuota, Code: code, Detail: msg}
	}
	return code, &SendError{Kind: ErrTemporary, Code: code, Detail: msg}
}

func truncate(s string, n int) string {
	r := []rune(s)
	if len(r) <= n {
		return s
	}
	return string(r[:n-1]) + "…"
}

// EscapeMarkdown escapes characters that would turn user text into markup.
func EscapeMarkdown(s string) string {
	r := strings.NewReplacer(`\`, `\\`, "`", "\\`", "*", `\*`, "_", `\_`, "[", `\[`, "]", `\]`, "<", "&lt;", ">", "&gt;", "#", `\#`, "|", `\|`)
	return r.Replace(s)
}

// Retryable reports whether an error warrants another attempt.
func Retryable(err error) bool {
	return errors.Is(err, ErrTemporary) || errors.Is(err, ErrQuota)
}

// Backoff returns the delay before attempt n (1-based).
func Backoff(n int) time.Duration {
	d := 15 * time.Second << min(n-1, 8)
	if d > time.Hour {
		d = time.Hour
	}
	return d
}
