package engine

import (
	"context"
	"errors"
	"fmt"
	"strings"
	"time"

	"xmonitor/internal/model"
	"xmonitor/internal/notify"
	"xmonitor/internal/store"
)

const maxAttempts = 8

var jst = time.FixedZone("JST", 9*3600)

func (e *Engine) dispatchLoop() {
	defer e.wg.Done()
	timer := time.NewTimer(3 * time.Second)
	defer timer.Stop()
	for {
		select {
		case <-e.ctx.Done():
			return
		case <-timer.C:
		case <-e.outWake:
		}
		e.safe("dispatch", func() { e.dispatchOnce(e.ctx) })
		wait := 60 * time.Second
		if n := e.Store.NextOutboxDue(e.ctx); !n.IsZero() {
			if d := time.Until(n); d < wait {
				wait = d
			}
		}
		if wait < time.Second {
			wait = time.Second
		}
		if !timer.Stop() {
			select {
			case <-timer.C:
			default:
			}
		}
		timer.Reset(wait)
	}
}

type sendable struct {
	items []*store.OutboxItem
	msg   notify.Message
}

func (e *Engine) dispatchOnce(ctx context.Context) {
	due, err := e.Store.DueOutbox(ctx, time.Now(), 100)
	if err != nil || len(due) == 0 {
		return
	}
	byTarget := map[int64][]*store.OutboxItem{}
	var order []int64
	for _, o := range due {
		if _, ok := byTarget[o.TargetID]; !ok {
			order = append(order, o.TargetID)
		}
		byTarget[o.TargetID] = append(byTarget[o.TargetID], o)
	}
	for _, tid := range order {
		items := byTarget[tid]
		keyEnc, apiURL, err := e.Store.TargetKey(ctx, tid)
		if err != nil {
			ids := idsOf(items)
			e.Store.MarkOutbox(ctx, ids, "dropped", 0, time.Now(), "推送目标已删除", "")
			continue
		}
		var key string
		if len(keyEnc) > 0 {
			plain, err := e.Box.Open(keyEnc)
			if err != nil {
				e.failAll(ctx, tid, items, "无法解密 SendKey（换了电脑或用户？请在设置中重新录入）")
				continue
			}
			key = string(plain)
		}
		for i, sd := range buildMessages(items) {
			if ctx.Err() != nil {
				return
			}
			if i > 0 {
				// Gentle spacing between pushes to the same target.
				select {
				case <-ctx.Done():
					return
				case <-time.After(1200 * time.Millisecond):
				}
			}
			e.deliver(ctx, tid, key, apiURL, sd)
		}
	}
}

func idsOf(items []*store.OutboxItem) []int64 {
	ids := make([]int64, len(items))
	for i, o := range items {
		ids[i] = o.ID
	}
	return ids
}

func (e *Engine) failAll(ctx context.Context, tid int64, items []*store.OutboxItem, msg string) {
	e.Store.MarkOutbox(ctx, idsOf(items), "failed", maxAttempts, time.Now(), msg, "")
	e.Store.TargetResult(ctx, tid, false, msg)
	e.Store.AddEvent(ctx, "error", "notify", msg)
}

func (e *Engine) deliver(ctx context.Context, tid int64, key, apiURL string, sd sendable) {
	code, err := e.notifier.Send(ctx, key, apiURL, sd.msg)
	ids := idsOf(sd.items)
	attempts := sd.items[0].Attempts + 1
	if err == nil {
		e.Store.MarkOutbox(ctx, ids, "sent", attempts, time.Now(), "", code)
		e.Store.TargetResult(ctx, tid, true, "")
		e.health.recordPush(true)
		return
	}
	e.health.recordPush(false)
	msg := notify.Redact(err.Error(), key)
	e.Store.TargetResult(ctx, tid, false, msg)
	if notify.Retryable(err) && attempts < maxAttempts {
		e.Store.MarkOutbox(ctx, ids, "retry", attempts, time.Now().Add(notify.Backoff(attempts)), msg, code)
		return
	}
	e.Store.MarkOutbox(ctx, ids, "failed", attempts, time.Now(), msg, code)
	level := "error"
	if errors.Is(err, notify.ErrAuth) || errors.Is(err, notify.ErrBadConfig) {
		msg = "推送配置错误（请检查 SendKey）: " + msg
	}
	e.Store.AddEvent(ctx, level, "notify", msg)
}

// buildMessages turns due items for one target into pushes: free-form
// messages and instant posts are sent one by one; digest items are folded
// into summaries of up to 10 posts.
func buildMessages(items []*store.OutboxItem) []sendable {
	var out []sendable
	var digest []*store.OutboxItem
	for _, o := range items {
		switch {
		case o.PostID == "":
			out = append(out, sendable{items: []*store.OutboxItem{o}, msg: notify.Message{Title: o.Title, Desp: o.Body, Short: shorten(o.Body, 50), Tags: o.Tags}})
		case o.Post == nil:
			out = append(out, sendable{items: []*store.OutboxItem{o}, msg: notify.Message{Title: "新动态 " + o.PostID, Desp: "https://x.com/i/status/" + o.PostID, Tags: o.Tags}})
		case o.Mode == model.PushDigest:
			digest = append(digest, o)
		default:
			out = append(out, sendable{items: []*store.OutboxItem{o}, msg: postMessage(o)})
		}
	}
	for len(digest) > 0 {
		n := min(10, len(digest))
		out = append(out, sendable{items: digest[:n], msg: digestMessage(digest[:n])})
		digest = digest[n:]
	}
	return out
}

func postMessage(o *store.OutboxItem) notify.Message {
	p := o.Post
	label := firstTag(o.Tags, o.TaskNames)
	title := fmt.Sprintf("[%s] @%s 发布新动态", label, p.ScreenRaw)
	var b strings.Builder
	fmt.Fprintf(&b, "**%s** (@%s)\n\n", notify.EscapeMarkdown(p.Name), p.ScreenRaw)
	for _, line := range strings.Split(p.Text, "\n") {
		fmt.Fprintf(&b, "> %s\n", notify.EscapeMarkdown(line))
	}
	if p.QuoteText != "" {
		fmt.Fprintf(&b, ">\n> 引用：%s\n", notify.EscapeMarkdown(shorten(p.QuoteText, 120)))
	}
	b.WriteString("\n")
	if len(p.Media) > 0 {
		fmt.Fprintf(&b, "附带媒体 %d 个\n\n", len(p.Media))
	}
	fmt.Fprintf(&b, "发布时间：%s（JST %s）\n\n", p.CreatedAt.Local().Format("2006-01-02 15:04:05"), p.CreatedAt.In(jst).Format("15:04"))
	fmt.Fprintf(&b, "[查看原帖](%s)\n\n---\n任务：%s · 发现延迟 %s", p.URL, notify.EscapeMarkdown(o.TaskNames), humanDelay(p.FirstSeen.Sub(p.CreatedAt)))
	return notify.Message{Title: title, Desp: b.String(), Short: shorten(p.Text, 50), Tags: o.Tags}
}

func digestMessage(items []*store.OutboxItem) notify.Message {
	names := map[string]bool{}
	var tags []string
	for _, o := range items {
		for _, n := range strings.Split(o.TaskNames, "、") {
			names[n] = true
		}
		tags = append(tags, o.Tags)
	}
	var nl []string
	for n := range names {
		if n != "" {
			nl = append(nl, n)
		}
	}
	title := fmt.Sprintf("[摘要] %d 条新动态 · %s", len(items), strings.Join(nl, "、"))
	var b strings.Builder
	for i, o := range items {
		p := o.Post
		fmt.Fprintf(&b, "%d. **@%s** %s\n\n   %s\n\n   [查看原帖](%s)\n\n", i+1, p.ScreenRaw, p.CreatedAt.Local().Format("01-02 15:04"),
			notify.EscapeMarkdown(shorten(strings.ReplaceAll(p.Text, "\n", " "), 140)), p.URL)
	}
	short := ""
	if len(items) > 0 && items[0].Post != nil {
		short = "@" + items[0].Post.ScreenRaw + "：" + shorten(items[0].Post.Text, 40)
	}
	return notify.Message{Title: title, Desp: b.String(), Short: short, Tags: strings.Join(uniq(tags), "|")}
}

func uniq(in []string) []string {
	seen := map[string]bool{}
	var out []string
	for _, s := range in {
		for _, p := range strings.Split(s, "|") {
			if p != "" && !seen[p] {
				seen[p] = true
				out = append(out, p)
			}
		}
	}
	return out
}

func firstTag(tags, names string) string {
	if tags != "" {
		return strings.Split(tags, "|")[0]
	}
	if names != "" {
		return strings.Split(names, "、")[0]
	}
	return "监控"
}

func shorten(s string, n int) string {
	s = strings.TrimSpace(s)
	r := []rune(s)
	if len(r) <= n {
		return s
	}
	return string(r[:n]) + "…"
}

func humanDelay(d time.Duration) string {
	if d < 0 {
		d = 0
	}
	switch {
	case d < time.Minute:
		return fmt.Sprintf("%d 秒", int(d.Seconds()))
	case d < time.Hour:
		return fmt.Sprintf("%d 分钟", int(d.Minutes()))
	default:
		return fmt.Sprintf("%.1f 小时", d.Hours())
	}
}

// SendTest pushes a test message to a target immediately (bypassing queue).
func (e *Engine) SendTest(ctx context.Context, tid int64) error {
	keyEnc, apiURL, err := e.Store.TargetKey(ctx, tid)
	if err != nil {
		return err
	}
	var key string
	if len(keyEnc) > 0 {
		plain, err := e.Box.Open(keyEnc)
		if err != nil {
			return errors.New("无法解密 SendKey，请重新录入")
		}
		key = string(plain)
	}
	_, err = e.notifier.Send(ctx, key, apiURL, notify.Message{
		Title: "X 监控 · 测试推送",
		Desp:  "如果你在手机上看到这条消息，说明 Server酱³ 推送配置正确。\n\n发送时间：" + time.Now().Format("2006-01-02 15:04:05"),
		Short: "推送配置正确",
		Tags:  "测试",
	})
	if err != nil {
		msg := notify.Redact(err.Error(), key)
		e.Store.TargetResult(ctx, tid, false, msg)
		return errors.New(msg)
	}
	e.Store.TargetResult(ctx, tid, true, "")
	return nil
}

// Enqueued wakes the dispatcher (after manual resend).
func (e *Engine) Enqueued() { e.pokeOutbox() }
