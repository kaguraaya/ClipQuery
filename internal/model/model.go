// Package model holds the plain data types shared across the application.
package model

import "time"

// Source identifiers.
const (
	SourceYahoo  = "yahoo"
	SourceRSSHub = "rsshub"
)

// Task source modes.
const (
	ModeYahoo       = "yahoo"
	ModeYahooRSSHub = "yahoo+rsshub"
	ModeRSSHub      = "rsshub"
)

// Time range kinds.
const (
	RangeAll      = "all"
	RangeRelative = "relative"
	RangeFixed    = "fixed"
)

// Post kinds.
const (
	KindOriginal = "original"
	KindReply    = "reply"
	KindQuote    = "quote"
	KindRepost   = "repost"
	KindUnknown  = "unknown"
)

// Push modes.
const (
	PushInstant = "instant"
	PushDigest  = "digest"
)

// Task is a user defined monitoring job.
type Task struct {
	ID      int64  `json:"id"`
	Name    string `json:"name"`
	Enabled bool   `json:"enabled"`

	// What to look for.
	Accounts   []string `json:"accounts"`    // normalized, no @, lower case
	AllWords   []string `json:"all_words"`   // must contain all
	AnyWords   []string `json:"any_words"`   // must contain at least one
	NoneWords  []string `json:"none_words"`  // must contain none
	RawQuery   string   `json:"raw_query"`   // advanced mode; overrides word lists when set
	Kinds      []string `json:"kinds"`       // allowed post kinds; empty = all
	MediaOnly  bool     `json:"media_only"`  // only posts with media
	SourceMode string   `json:"source_mode"` // yahoo / yahoo+rsshub / rsshub

	// Publication time filter (created_at based).
	RangeKind  string     `json:"range_kind"`  // all / relative / fixed
	RangeValue int        `json:"range_value"` // relative amount
	RangeUnit  string     `json:"range_unit"`  // m / h / d
	RangeStart *time.Time `json:"range_start,omitempty"`
	RangeEnd   *time.Time `json:"range_end,omitempty"`

	// Execution schedule.
	IntervalSec   int        `json:"interval_sec"`
	ActiveFrom    string     `json:"active_from"` // "HH:MM" local, empty = all day
	ActiveTo      string     `json:"active_to"`
	EndAt         *time.Time `json:"end_at,omitempty"`
	MaxPages      int        `json:"max_pages"`
	BackfillPages int        `json:"backfill_pages"`

	// Notification.
	NotifyEnabled bool    `json:"notify_enabled"`
	PushMode      string  `json:"push_mode"`
	Targets       []int64 `json:"targets"` // notification target ids
	Tags          string  `json:"tags"`
	PushHistory   bool    `json:"push_history"`
	MaxPerRound   int     `json:"max_per_round"`

	RuleVersion int       `json:"rule_version"`
	NotifySince time.Time `json:"notify_since"` // posts created before this are "history"
	CreatedAt   time.Time `json:"created_at"`
	UpdatedAt   time.Time `json:"updated_at"`
}

// Post is a normalized public post from any source.
type Post struct {
	ID         string    `json:"id"`
	Screen     string    `json:"screen"` // lower case screen name
	ScreenRaw  string    `json:"screen_raw"`
	Name       string    `json:"name"`
	Text       string    `json:"text"`
	URL        string    `json:"url"`
	CreatedAt  time.Time `json:"created_at"`
	Kind       string    `json:"kind"`
	Media      []Media   `json:"media,omitempty"`
	Hashtags   []string  `json:"hashtags,omitempty"`
	QuoteText  string    `json:"quote_text,omitempty"`
	Avatar     string    `json:"avatar,omitempty"`
	Highlight  bool      `json:"-"` // upstream marked a keyword hit
	FirstSeen  time.Time `json:"first_seen"`
	LastSeen   time.Time `json:"last_seen"`
	Sources    string    `json:"sources,omitempty"`
	MatchTasks string    `json:"match_tasks,omitempty"`
}

// Media is media metadata; files are never downloaded.
type Media struct {
	Type  string `json:"type"`
	URL   string `json:"url"`
	Thumb string `json:"thumb,omitempty"`
}

// Target is a notification destination (a Server酱³ SendKey).
type Target struct {
	ID      int64      `json:"id"`
	Name    string     `json:"name"`
	Kind    string     `json:"kind"` // "serverchan"
	KeyHint string     `json:"key_hint"`
	HasKey  bool       `json:"has_key"`
	APIURL  string     `json:"api_url,omitempty"` // optional explicit endpoint (without key)
	Enabled bool       `json:"enabled"`
	IsAlert bool       `json:"is_alert"` // receives health alerts
	Created time.Time  `json:"created_at"`
	LastOK  *time.Time `json:"last_ok,omitempty"`
	LastErr string     `json:"last_err,omitempty"`
}

// Fill replaces nil slices with empty ones so JSON consumers never see null.
// MinIntervalSec is the shortest allowed check interval.
const MinIntervalSec = 5

func (t *Task) Fill() {
	for _, p := range []*[]string{&t.Accounts, &t.AllWords, &t.AnyWords, &t.NoneWords, &t.Kinds} {
		if *p == nil {
			*p = []string{}
		}
	}
	if t.Targets == nil {
		t.Targets = []int64{}
	}
}
