package engine

import (
	"context"
	"encoding/json"
	"fmt"
	"strings"
	"time"

	"xmonitor/internal/store"
)

// CleanPolicy is a user-named automatic cleanup rule: delete the matches of
// the chosen tasks whose post was published more than Days days ago. Each
// policy is an explicit authorization by the user; nothing runs otherwise.
// Only rows inside the database are touched, never files.
type CleanPolicy struct {
	ID           int64   `json:"id"`
	Name         string  `json:"name"`
	Enabled      bool    `json:"enabled"`
	AllTasks     bool    `json:"all_tasks"`
	TaskIDs      []int64 `json:"task_ids"`
	Days         int     `json:"days"`
	LastRun      int64   `json:"last_run,omitempty"`
	LastDeleted  int     `json:"last_deleted"`
	TotalDeleted int     `json:"total_deleted"`
}

const (
	policyKey      = "clean_policies"
	maxPolicies    = 50
	policyInterval = time.Hour
)

// Scope is the delete scope this policy applies at time now.
func (p CleanPolicy) Scope(now time.Time) store.DeleteScope {
	sc := store.DeleteScope{To: now.Add(-time.Duration(p.Days) * 24 * time.Hour).Unix()}
	if !p.AllTasks {
		sc.TaskIDs = append([]int64(nil), p.TaskIDs...)
	}
	return sc
}

func (p *CleanPolicy) validate() error {
	p.Name = strings.TrimSpace(p.Name)
	if p.Name == "" {
		return fmt.Errorf("请给策略取一个名字")
	}
	if len([]rune(p.Name)) > 40 {
		return fmt.Errorf("策略名称最多 40 个字")
	}
	if p.Days < 1 || p.Days > 3650 {
		return fmt.Errorf("保留天数需在 1–3650 之间")
	}
	seen := map[int64]bool{}
	ids := p.TaskIDs[:0:0]
	for _, id := range p.TaskIDs {
		if id > 0 && !seen[id] {
			seen[id] = true
			ids = append(ids, id)
		}
	}
	p.TaskIDs = ids
	if p.AllTasks {
		p.TaskIDs = nil
	} else if len(p.TaskIDs) == 0 {
		return fmt.Errorf("请至少选择一个任务，或选择“全部任务”")
	}
	return nil
}

func (e *Engine) loadPolicies(ctx context.Context) []CleanPolicy {
	var ps []CleanPolicy
	if raw := e.Store.GetSetting(ctx, policyKey, ""); raw != "" {
		if err := json.Unmarshal([]byte(raw), &ps); err != nil {
			e.Log.Warn("clean policies", "err", err)
			return nil
		}
	}
	return ps
}

func (e *Engine) savePolicies(ctx context.Context, ps []CleanPolicy) error {
	if ps == nil {
		ps = []CleanPolicy{}
	}
	b, _ := json.Marshal(ps)
	return e.Store.SetSetting(ctx, policyKey, string(b))
}

// CleanPolicies lists the policies in creation order.
func (e *Engine) CleanPolicies(ctx context.Context) []CleanPolicy {
	e.policyMu.Lock()
	defer e.policyMu.Unlock()
	ps := e.loadPolicies(ctx)
	if ps == nil {
		ps = []CleanPolicy{}
	}
	return ps
}

// SaveCleanPolicy creates (ID 0) or updates a policy. Run statistics are
// kept by the server, not taken from the client.
func (e *Engine) SaveCleanPolicy(ctx context.Context, p CleanPolicy) (CleanPolicy, error) {
	if err := p.validate(); err != nil {
		return p, err
	}
	e.policyMu.Lock()
	defer e.policyMu.Unlock()
	ps := e.loadPolicies(ctx)
	var maxID int64
	idx := -1
	for i, q := range ps {
		if q.ID > maxID {
			maxID = q.ID
		}
		if q.ID == p.ID && p.ID != 0 {
			idx = i
		} else if strings.EqualFold(q.Name, p.Name) {
			return p, fmt.Errorf("已有同名策略“%s”", q.Name)
		}
	}
	if idx >= 0 {
		old := ps[idx]
		p.LastRun, p.LastDeleted, p.TotalDeleted = old.LastRun, old.LastDeleted, old.TotalDeleted
		ps[idx] = p
	} else {
		if p.ID != 0 {
			return p, fmt.Errorf("策略不存在")
		}
		if len(ps) >= maxPolicies {
			return p, fmt.Errorf("最多 %d 个策略", maxPolicies)
		}
		p.ID = maxID + 1
		p.LastRun, p.LastDeleted, p.TotalDeleted = 0, 0, 0
		ps = append(ps, p)
	}
	if err := e.savePolicies(ctx, ps); err != nil {
		return p, err
	}
	e.Store.AddEvent(ctx, "info", "data", fmt.Sprintf("已保存清理策略“%s”：%s发布超过 %d 天的内容%s", p.Name, e.policyTargets(ctx, p), p.Days, map[bool]string{true: "", false: "（已停用）"}[p.Enabled]))
	return p, nil
}

// DeleteCleanPolicy removes a policy (the data it already cleaned stays gone;
// nothing else is deleted).
func (e *Engine) DeleteCleanPolicy(ctx context.Context, id int64) error {
	e.policyMu.Lock()
	defer e.policyMu.Unlock()
	ps := e.loadPolicies(ctx)
	for i, q := range ps {
		if q.ID == id {
			ps = append(ps[:i], ps[i+1:]...)
			return e.savePolicies(ctx, ps)
		}
	}
	return fmt.Errorf("策略不存在")
}

func (e *Engine) policyTargets(ctx context.Context, p CleanPolicy) string {
	if p.AllTasks {
		return "全部任务中"
	}
	rows, _ := e.Store.ListTasks(ctx)
	name := map[int64]string{}
	for _, t := range rows {
		name[t.ID] = t.Name
	}
	var ns []string
	for _, id := range p.TaskIDs {
		if n, ok := name[id]; ok {
			ns = append(ns, n)
		}
	}
	if len(ns) == 0 {
		return "（任务已删除）中"
	}
	if len(ns) > 3 {
		return fmt.Sprintf("任务 %s 等 %d 个中", strings.Join(ns[:3], "、"), len(ns))
	}
	return "任务 " + strings.Join(ns, "、") + " 中"
}

// RunCleanPolicies applies enabled policies (or only policy id, enabled or
// not, when id > 0) and returns the number of matches deleted.
func (e *Engine) RunCleanPolicies(ctx context.Context, id int64) (int, error) {
	e.policyMu.Lock()
	defer e.policyMu.Unlock()
	ps := e.loadPolicies(ctx)
	now := time.Now()
	total, found := 0, false
	var firstErr error
	for i := range ps {
		p := &ps[i]
		if id > 0 && p.ID != id || id == 0 && !p.Enabled {
			continue
		}
		found = true
		n, err := e.Store.DeleteMatches(ctx, p.Scope(now))
		if err != nil {
			if firstErr == nil {
				firstErr = err
			}
			e.Log.Warn("clean policy", "name", p.Name, "err", err)
			continue
		}
		p.LastRun, p.LastDeleted = now.Unix(), n
		p.TotalDeleted += n
		total += n
		if n > 0 {
			e.Store.AddEvent(ctx, "info", "data", fmt.Sprintf("清理策略“%s”删除了 %d 条命中记录（%s发布超过 %d 天）", p.Name, n, e.policyTargets(ctx, *p), p.Days))
		}
	}
	if id > 0 && !found {
		return 0, fmt.Errorf("策略不存在")
	}
	if found {
		if err := e.savePolicies(ctx, ps); err != nil && firstErr == nil {
			firstErr = err
		}
	}
	return total, firstErr
}

// PreviewCleanPolicy reports what the policy would delete right now.
func (e *Engine) PreviewCleanPolicy(ctx context.Context, p CleanPolicy) (store.DeletePreview, error) {
	if err := p.validate(); err != nil {
		return store.DeletePreview{}, err
	}
	return e.Store.PreviewDelete(ctx, p.Scope(time.Now()))
}
