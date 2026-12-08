// Package query validates task rules, builds upstream search expressions and
// re-checks every candidate post locally, so business logic never depends on
// how an upstream interprets its own operators.
package query

import (
	"errors"
	"fmt"
	"regexp"
	"sort"
	"strings"
	"time"
	"unicode"

	"golang.org/x/text/unicode/norm"

	"xmonitor/internal/model"
)

var accountRe = regexp.MustCompile(`^[A-Za-z0-9_]{1,15}$`)

// Norm applies Unicode NFKC and case folding for matching. The original text
// is always stored untouched; this is only used for comparisons.
func Norm(s string) string {
	return strings.ToLower(norm.NFKC.String(s))
}

// NormalizeAccount strips "@", URL prefixes and whitespace and lower-cases.
func NormalizeAccount(s string) string {
	s = strings.TrimSpace(s)
	for _, p := range []string{"https://", "http://", "x.com/", "twitter.com/", "www.", "mobile."} {
		s = strings.TrimPrefix(s, p)
	}
	s = strings.TrimPrefix(s, "x.com/")
	s = strings.TrimPrefix(s, "twitter.com/")
	if i := strings.IndexAny(s, "/?#"); i >= 0 {
		s = s[:i]
	}
	s = strings.TrimPrefix(s, "@")
	s = strings.TrimPrefix(s, "id:")
	return strings.ToLower(s)
}

// SplitList splits user input on newlines, commas (ASCII / full-width / 、)
// and, for accounts, whitespace. Empty items and duplicates are removed.
func SplitList(in []string, splitSpace bool) []string {
	seen := map[string]bool{}
	var out []string
	for _, s := range in {
		f := func(r rune) bool {
			if r == ',' || r == '，' || r == '、' || r == '\n' || r == '\r' || r == ';' || r == '；' {
				return true
			}
			return splitSpace && unicode.IsSpace(r)
		}
		for _, p := range strings.FieldsFunc(s, f) {
			p = strings.TrimSpace(p)
			if p == "" {
				continue
			}
			k := Norm(p)
			if seen[k] {
				continue
			}
			seen[k] = true
			out = append(out, p)
		}
	}
	return out
}

// Clean normalizes the user-editable lists of a task in place.
func Clean(t *model.Task) {
	var accs []string
	for _, a := range SplitList(t.Accounts, true) {
		if n := NormalizeAccount(a); n != "" {
			accs = append(accs, n)
		}
	}
	t.Accounts = dedupe(accs)
	t.AllWords = SplitList(t.AllWords, false)
	t.AnyWords = SplitList(t.AnyWords, false)
	t.NoneWords = SplitList(t.NoneWords, false)
	t.RawQuery = strings.TrimSpace(t.RawQuery)
	t.Name = strings.TrimSpace(t.Name)
	defer t.Fill()
	if t.SourceMode == "" {
		t.SourceMode = model.ModeYahoo
	}
	if t.PushMode == "" {
		t.PushMode = model.PushInstant
	}
	if t.RangeKind == "" {
		t.RangeKind = model.RangeRelative
		t.RangeValue, t.RangeUnit = 24, "h"
	}
	if t.MaxPages <= 0 {
		t.MaxPages = 3
	}
	if t.BackfillPages <= 0 {
		t.BackfillPages = 10
	}
	if t.MaxPerRound <= 0 {
		t.MaxPerRound = 5
	}
}

func dedupe(in []string) []string {
	seen := map[string]bool{}
	out := in[:0]
	for _, s := range in {
		if !seen[s] {
			seen[s] = true
			out = append(out, s)
		}
	}
	return out
}

// FieldError is a validation error tied to a form field.
type FieldError struct {
	Field string `json:"field"`
	Msg   string `json:"msg"`
}

func (e *FieldError) Error() string { return e.Msg }

func fe(field, format string, a ...any) error {
	return &FieldError{Field: field, Msg: fmt.Sprintf(format, a...)}
}

var hhmm = regexp.MustCompile(`^([01]\d|2[0-3]):[0-5]\d$`)

// Validate enforces the rule that every task must have at least one valid
// account or positive keyword; time-only, exclude-only or blank tasks are
// rejected, as are match-everything raw expressions.
func Validate(t *model.Task) error {
	if t.Name == "" {
		return fe("name", "请填写任务名称")
	}
	if len([]rune(t.Name)) > 60 {
		return fe("name", "任务名称最多 60 个字符")
	}
	for _, a := range t.Accounts {
		if !accountRe.MatchString(a) {
			return fe("accounts", "账号 “%s” 不是有效的 X 用户名（1–15 位字母、数字或下划线）", a)
		}
	}
	if len(t.Accounts) > 20 {
		return fe("accounts", "单个任务最多 20 个账号，请拆分为多个任务")
	}
	if t.RawQuery != "" {
		if err := validateRaw(t.RawQuery); err != nil {
			return err
		}
	} else if len(t.Accounts) == 0 && len(t.AllWords) == 0 && len(t.AnyWords) == 0 {
		if len(t.NoneWords) > 0 {
			return fe("keywords", "只有排除词无法检索，请至少填写一个账号或一个包含关键词")
		}
		return fe("accounts", "请至少填写一个账号或一个包含关键词（不允许无条件检索）")
	}
	for _, w := range append(append([]string{}, t.AllWords...), t.AnyWords...) {
		if strings.HasPrefix(w, "-") {
			return fe("keywords", "包含词 “%s” 以减号开头，排除词请填到“排除词”一栏", w)
		}
		if strings.EqualFold(w, "OR") || w == "*" {
			return fe("keywords", "关键词 “%s” 无效", w)
		}
	}
	switch t.SourceMode {
	case model.ModeYahoo, model.ModeYahooRSSHub:
	case model.ModeRSSHub:
		if len(t.Accounts) == 0 {
			return fe("source_mode", "仅 RSSHub 模式需要指定账号（RSSHub 关键词路由本版不使用）")
		}
	default:
		return fe("source_mode", "未知来源")
	}
	if t.SourceMode == model.ModeYahooRSSHub && len(t.Accounts) == 0 {
		return fe("source_mode", "RSSHub 交叉校验需要指定账号")
	}
	switch t.RangeKind {
	case model.RangeAll:
	case model.RangeRelative:
		if t.RangeValue <= 0 {
			return fe("range", "最近时长必须为正数")
		}
		if t.RangeUnit != "m" && t.RangeUnit != "h" && t.RangeUnit != "d" {
			return fe("range", "时间单位无效")
		}
		if RangeDuration(t) > 31*24*time.Hour {
			return fe("range", "上游只覆盖约一个月，最近时长最多 31 天")
		}
	case model.RangeFixed:
		if t.RangeStart == nil && t.RangeEnd == nil {
			return fe("range", "请至少设置开始或结束时间")
		}
		if t.RangeStart != nil && t.RangeEnd != nil && !t.RangeEnd.After(*t.RangeStart) {
			return fe("range", "结束时间必须晚于开始时间")
		}
	default:
		return fe("range", "未知时间范围类型")
	}
	if t.IntervalSec < 5 {
		return fe("interval", "检索间隔至少 5 秒")
	}
	if t.IntervalSec > 7*24*3600 {
		return fe("interval", "检索间隔最长 7 天")
	}
	if (t.ActiveFrom == "") != (t.ActiveTo == "") {
		return fe("active", "生效时段需同时填写开始和结束")
	}
	if t.ActiveFrom != "" && (!hhmm.MatchString(t.ActiveFrom) || !hhmm.MatchString(t.ActiveTo)) {
		return fe("active", "生效时段格式应为 HH:MM")
	}
	if t.MaxPages > 10 {
		return fe("pages", "常规每轮最多 10 页")
	}
	if t.BackfillPages > 30 {
		return fe("pages", "补查最多 30 页")
	}
	if t.PushMode != model.PushInstant && t.PushMode != model.PushDigest {
		return fe("push_mode", "推送方式无效")
	}
	if t.MaxPerRound > 50 {
		return fe("max_per_round", "每轮即时推送上限最多 50 条")
	}
	if t.NotifyEnabled && len(t.Targets) == 0 {
		return fe("targets", "已开启推送，请选择至少一个推送目标（可在“设置”中添加 Server酱³）")
	}
	for _, k := range t.Kinds {
		switch k {
		case model.KindOriginal, model.KindReply, model.KindQuote:
		default:
			return fe("kinds", "未知帖子类型 %s", k)
		}
	}
	return nil
}

func validateRaw(q string) error {
	toks := tokenize(q)
	positive := 0
	for _, tk := range toks {
		u := strings.ToUpper(tk)
		if u == "OR" || u == "AND" || tk == "(" || tk == ")" || strings.HasPrefix(tk, "-") || tk == "*" {
			continue
		}
		positive++
	}
	if positive == 0 {
		return fe("raw_query", "高级查询必须包含至少一个正向条件（账号或关键词），不能只有排除或运算符")
	}
	if len([]rune(q)) > 300 {
		return fe("raw_query", "高级查询过长（最多 300 字符）")
	}
	return nil
}

func tokenize(q string) []string {
	var out []string
	for _, f := range strings.Fields(q) {
		for strings.HasPrefix(f, "(") {
			out = append(out, "(")
			f = f[1:]
		}
		closing := 0
		for strings.HasSuffix(f, ")") {
			closing++
			f = f[:len(f)-1]
		}
		if f != "" {
			out = append(out, f)
		}
		for ; closing > 0; closing-- {
			out = append(out, ")")
		}
	}
	return out
}

// quoteTerm wraps terms containing spaces so they stay a phrase.
func quoteTerm(s string) string {
	if strings.ContainsAny(s, " \t　") {
		return `"` + strings.ReplaceAll(s, `"`, "") + `"`
	}
	return s
}

// YahooQueries builds the upstream expressions for a task. Multiple accounts
// are split into independent queries (each gets its own page budget, and the
// results are shared with any other task that issues the same query).
// Exclusions are applied locally only.
func YahooQueries(t *model.Task) []string {
	if t.RawQuery != "" {
		return []string{t.RawQuery}
	}
	var words []string
	for _, w := range t.AllWords {
		words = append(words, quoteTerm(w))
	}
	if len(t.AnyWords) == 1 {
		words = append(words, quoteTerm(t.AnyWords[0]))
	} else if len(t.AnyWords) > 1 {
		var any []string
		for _, w := range t.AnyWords {
			any = append(any, quoteTerm(w))
		}
		words = append(words, "("+strings.Join(any, " OR ")+")")
	}
	wordExpr := strings.Join(words, " ")
	if len(t.Accounts) == 0 {
		return []string{wordExpr}
	}
	// Several accounts share one request: "(id:a OR id:b ...) words". Yahoo
	// returns the newest posts of the union, verified to be identical to the
	// newest of the per-account queries combined; the paging/gap logic
	// covers bursts. One account keeps the plain form, so its checkpoint and
	// request can still be shared with other single-account tasks.
	accts := append([]string(nil), t.Accounts...)
	sort.Strings(accts)
	var out []string
	for len(accts) > 0 {
		n := min(AccountBatch, len(accts))
		var q string
		if n == 1 {
			q = "id:" + accts[0]
		} else {
			ids := make([]string, n)
			for i, a := range accts[:n] {
				ids[i] = "id:" + a
			}
			q = "(" + strings.Join(ids, " OR ") + ")"
		}
		if wordExpr != "" {
			q += " " + wordExpr
		}
		out = append(out, q)
		accts = accts[n:]
	}
	return out
}

// AccountBatch is how many accounts one Yahoo query combines with OR.
const AccountBatch = 8

// Window returns the publication window [from, to) for a task at time now.
// Zero values mean unbounded.
func Window(t *model.Task, now time.Time) (from, to time.Time) {
	switch t.RangeKind {
	case model.RangeRelative:
		from = now.Add(-RangeDuration(t))
	case model.RangeFixed:
		if t.RangeStart != nil {
			from = *t.RangeStart
		}
		if t.RangeEnd != nil {
			to = *t.RangeEnd
		}
	}
	return
}

// RangeDuration returns the relative range length.
func RangeDuration(t *model.Task) time.Duration {
	d := time.Duration(t.RangeValue)
	switch t.RangeUnit {
	case "m":
		return d * time.Minute
	case "h":
		return d * time.Hour
	case "d":
		return d * 24 * time.Hour
	}
	return 24 * time.Hour
}

// Matcher re-checks candidate posts locally.
type Matcher struct {
	t        *model.Task
	accounts map[string]bool
	all, any []string
	none     []string
	kinds    map[string]bool
}

// NewMatcher prepares normalized terms for repeated matching.
func NewMatcher(t *model.Task) *Matcher {
	m := &Matcher{t: t, accounts: map[string]bool{}, kinds: map[string]bool{}}
	for _, a := range t.Accounts {
		m.accounts[a] = true
	}
	for _, w := range t.AllWords {
		m.all = append(m.all, Norm(w))
	}
	for _, w := range t.AnyWords {
		m.any = append(m.any, Norm(w))
	}
	for _, w := range t.NoneWords {
		m.none = append(m.none, Norm(w))
	}
	for _, k := range t.Kinds {
		m.kinds[k] = true
	}
	return m
}

// ErrSkip reasons are informational only.
var ErrSkip = errors.New("skip")

// Match reports whether a post satisfies the task at time now.
func (m *Matcher) Match(p *model.Post, now time.Time) bool {
	from, to := Window(m.t, now)
	if !from.IsZero() && p.CreatedAt.Before(from) {
		return false
	}
	if !to.IsZero() && !p.CreatedAt.Before(to) {
		return false
	}
	if len(m.accounts) > 0 && m.t.RawQuery == "" && !m.accounts[p.Screen] {
		return false
	}
	if len(m.kinds) > 0 && p.Kind != model.KindUnknown && !m.kinds[p.Kind] {
		return false
	}
	if m.t.MediaOnly && len(p.Media) == 0 {
		return false
	}
	hay := Norm(p.Text + "\n" + strings.Join(p.Hashtags, " ") + "\n" + p.QuoteText)
	for _, w := range m.none {
		if strings.Contains(hay, w) {
			return false
		}
	}
	if m.t.RawQuery != "" {
		return true // upstream already evaluated the advanced expression
	}
	// Positive terms: the upstream tokenizer may match inflections or
	// segmented forms that a substring test misses. If the upstream marked a
	// hit we accept it; otherwise we require a literal match.
	if p.Highlight && len(m.accounts) == 0 {
		return true
	}
	for _, w := range m.all {
		if !strings.Contains(hay, w) && !p.Highlight {
			return false
		}
	}
	if len(m.any) > 0 && !p.Highlight {
		ok := false
		for _, w := range m.any {
			if strings.Contains(hay, w) {
				ok = true
				break
			}
		}
		if !ok {
			return false
		}
	}
	return true
}

// InActiveHours reports whether local time now falls in the task's daily
// active window. Windows that cross midnight (e.g. 22:00–06:00) are supported.
func InActiveHours(t *model.Task, now time.Time) bool {
	if t.ActiveFrom == "" {
		return true
	}
	cur := now.Format("15:04")
	if t.ActiveFrom <= t.ActiveTo {
		return cur >= t.ActiveFrom && cur < t.ActiveTo
	}
	return cur >= t.ActiveFrom || cur < t.ActiveTo
}

// Describe renders a short human readable summary of a task's rule.
func Describe(t *model.Task) string {
	var parts []string
	if len(t.Accounts) > 0 {
		var a []string
		for _, s := range t.Accounts {
			a = append(a, "@"+s)
		}
		parts = append(parts, strings.Join(a, " / "))
	}
	if t.RawQuery != "" {
		parts = append(parts, "高级: "+t.RawQuery)
	} else {
		if len(t.AllWords) > 0 {
			parts = append(parts, "含 "+strings.Join(t.AllWords, " + "))
		}
		if len(t.AnyWords) > 0 {
			parts = append(parts, "含任一 "+strings.Join(t.AnyWords, " | "))
		}
	}
	if len(t.NoneWords) > 0 {
		parts = append(parts, "排除 "+strings.Join(t.NoneWords, " "))
	}
	return strings.Join(parts, " · ")
}
