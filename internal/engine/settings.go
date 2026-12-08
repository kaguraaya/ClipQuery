package engine

import (
	"context"
	"encoding/json"
	"fmt"

	"xmonitor/internal/provider/rsshub"
	"xmonitor/internal/store"
)

// Settings are global, user-editable options. All defaults are design
// suggestions, not measured upstream limits.
type Settings struct {
	Concurrency          int    `json:"concurrency"`
	YahooPerMin          int    `json:"yahoo_per_min"`
	RSSHubPerMin         int    `json:"rsshub_per_min"`
	HTTPTimeoutSec       int    `json:"http_timeout_sec"`
	HTMLFallback         bool   `json:"html_fallback"`
	RSSHubURL            string `json:"rsshub_url"`
	RSSHubIntervalSec    int    `json:"rsshub_interval_sec"`
	OverlapMin           int    `json:"overlap_min"`
	InitialBackfillHours int    `json:"initial_backfill_hours"`
	DeepEveryMin         int    `json:"deep_every_min"`
	DeepHours            int    `json:"deep_hours"`
	RetentionDays        int    `json:"retention_days"`
	PostRetentionDays    int    `json:"post_retention_days"`
	AlertFailures        int    `json:"alert_failures"`
	AlertCooldownMin     int    `json:"alert_cooldown_min"`
	MissingGraceMin      int    `json:"missing_grace_min"`
	DailyReport          bool   `json:"daily_report"`
	DailyReportAt        string `json:"daily_report_at"`
	Paused               bool   `json:"paused"`
	EcoMode              bool   `json:"eco_mode"`
	AutoOpenBrowser      bool   `json:"auto_open_browser"`
}

// DefaultSettings returns the recommended defaults from the design spec.
func DefaultSettings() Settings {
	return Settings{
		Concurrency:          2,
		YahooPerMin:          60,
		RSSHubPerMin:         30,
		HTTPTimeoutSec:       10,
		HTMLFallback:         true,
		RSSHubIntervalSec:    120,
		OverlapMin:           10,
		InitialBackfillHours: 24,
		DeepEveryMin:         15,
		DeepHours:            24,
		RetentionDays:        30,
		AlertFailures:        3,
		AlertCooldownMin:     30,
		MissingGraceMin:      15,
		DailyReportAt:        "09:00",
		EcoMode:              true,
		AutoOpenBrowser:      true,
	}
}

// Validate clamps and checks settings.
func (s *Settings) Validate() error {
	if s.Concurrency < 1 || s.Concurrency > 8 {
		return fmt.Errorf("全局并发应在 1–8 之间")
	}
	if s.YahooPerMin < 1 || s.YahooPerMin > 600 {
		return fmt.Errorf("Yahoo 请求预算应在 1–600 次/分钟之间")
	}
	if s.RSSHubPerMin < 1 || s.RSSHubPerMin > 600 {
		return fmt.Errorf("RSSHub 请求预算应在 1–600 次/分钟之间")
	}
	if s.HTTPTimeoutSec < 3 || s.HTTPTimeoutSec > 60 {
		return fmt.Errorf("HTTP 超时应在 3–60 秒之间")
	}
	u, err := rsshub.ValidateBase(s.RSSHubURL)
	if err != nil {
		return err
	}
	s.RSSHubURL = u
	if s.RSSHubIntervalSec < 30 {
		return fmt.Errorf("RSSHub 周期至少 30 秒（应与实例缓存时间匹配）")
	}
	if s.OverlapMin < 1 || s.OverlapMin > 120 {
		return fmt.Errorf("重叠窗口应在 1–120 分钟")
	}
	if s.InitialBackfillHours < 0 || s.InitialBackfillHours > 24*30 {
		return fmt.Errorf("初次回填应在 0–720 小时")
	}
	if s.DeepEveryMin < 0 || s.DeepHours < 1 || s.DeepHours > 24*7 {
		return fmt.Errorf("深度复查参数无效")
	}
	if s.RetentionDays < 1 || s.PostRetentionDays < 0 {
		return fmt.Errorf("保留天数无效")
	}
	if s.AlertFailures < 1 || s.AlertCooldownMin < 1 {
		return fmt.Errorf("告警参数无效")
	}
	if s.MissingGraceMin < 1 {
		s.MissingGraceMin = 15
	}
	return nil
}

func loadSettings(ctx context.Context, st *store.Store) Settings {
	s := DefaultSettings()
	if raw := st.GetSetting(ctx, "app", ""); raw != "" {
		_ = json.Unmarshal([]byte(raw), &s)
	}
	if s.Validate() != nil {
		return DefaultSettings()
	}
	return s
}

func saveSettings(ctx context.Context, st *store.Store, s Settings) error {
	b, _ := json.Marshal(s)
	return st.SetSetting(ctx, "app", string(b))
}
