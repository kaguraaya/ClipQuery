package web

import (
	"bytes"
	"fmt"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strings"
	"time"

	"xmonitor/internal/engine"
	"xmonitor/internal/store"
)

// Data management API. Every destructive call is scoped and previewable:
//   - rows: POST /api/data/preview then /api/data/delete with the same scope
//     (an empty scope deletes nothing), optionally backing up first;
//   - auxiliary history: /api/data/purge (runs / events / finished pushes);
//   - files: only backups this program created, i.e. regular files named
//     xmonitor-YYYYMMDD-HHMMSS.db directly inside <data>/backups that start
//     with the SQLite header. Nothing else on disk is ever deleted.

var backupNameRE = regexp.MustCompile(`^xmonitor-\d{8}-\d{6}\.db$`)

type backupInfo struct {
	Name    string    `json:"name"`
	Size    int64     `json:"size"`
	ModTime time.Time `json:"mod_time"`
}

func (s *Server) backupDir() string { return filepath.Join(s.DataDir, "backups") }

// listBackups returns our backup files, newest first. The backups directory
// itself must be a real directory (not a symlink to somewhere else).
func (s *Server) listBackups() []backupInfo {
	out := []backupInfo{}
	dir := s.backupDir()
	if fi, err := os.Lstat(dir); err != nil || !fi.IsDir() {
		return out
	}
	ents, err := os.ReadDir(dir)
	if err != nil {
		return out
	}
	for _, e := range ents {
		if !backupNameRE.MatchString(e.Name()) || !e.Type().IsRegular() {
			continue
		}
		if fi, err := e.Info(); err == nil {
			out = append(out, backupInfo{Name: e.Name(), Size: fi.Size(), ModTime: fi.ModTime()})
		}
	}
	sort.Slice(out, func(i, j int) bool { return out[i].Name > out[j].Name })
	return out
}

// removeBackup deletes one backup after every safety check passes.
func (s *Server) removeBackup(name string) error {
	if !backupNameRE.MatchString(name) || name != filepath.Base(name) {
		return &apiError{Status: 400, Msg: "只能删除本程序创建的备份文件"}
	}
	dir := s.backupDir()
	if fi, err := os.Lstat(dir); err != nil || !fi.IsDir() {
		return &apiError{Status: 400, Msg: "备份目录不存在或不是普通目录"}
	}
	p := filepath.Join(dir, name)
	fi, err := os.Lstat(p)
	if err != nil {
		return &apiError{Status: 404, Msg: "备份文件不存在"}
	}
	if !fi.Mode().IsRegular() {
		return &apiError{Status: 400, Msg: "不是普通文件，已拒绝删除"}
	}
	f, err := os.Open(p)
	if err != nil {
		return err
	}
	head := make([]byte, 16)
	_, err = io.ReadFull(f, head)
	f.Close()
	if err != nil || !bytes.Equal(head, []byte("SQLite format 3\x00")) {
		return &apiError{Status: 400, Msg: "文件内容不是本程序的数据库备份，已拒绝删除"}
	}
	return os.Remove(p)
}

func (s *Server) dataOverview(w http.ResponseWriter, r *http.Request) (any, error) {
	st := s.Store.StorageStats(r.Context())
	return map[string]any{"storage": st, "backups": s.listBackups(), "suggestions": s.suggestions(r, st)}, nil
}

type suggestion struct {
	ID     string `json:"id"`
	Title  string `json:"title"`
	Detail string `json:"detail"`
	Count  int    `json:"count"`
	Bytes  int64  `json:"bytes,omitempty"`
	// Action replays through the regular endpoints: kind is one of
	// delete | purge | sweep | backups | compact.
	Kind    string             `json:"kind"`
	Scope   *store.DeleteScope `json:"scope,omitempty"`
	Purge   string             `json:"purge,omitempty"`
	Days    int                `json:"days,omitempty"`
	Backups []string           `json:"backups,omitempty"`
	Default bool               `json:"default"` // pre-checked in the UI
}

// suggestions proposes cleanups. Nothing runs until the user selects items
// and confirms; each item maps to a single scoped action.
func (s *Server) suggestions(r *http.Request, st store.Storage) []suggestion {
	ctx := r.Context()
	now := time.Now()
	out := []suggestion{}
	if st.Orphans > 0 {
		out = append(out, suggestion{ID: "orphans", Title: "清理孤立帖子", Detail: "已不被任何任务命中的帖子（来自已删除的任务或旧版本保存的未命中帖子），在历史中不可见",
			Count: st.Orphans, Kind: "sweep", Default: true})
	}
	for _, p := range []struct {
		kind, title string
		days        int
		def         bool
	}{
		{"runs", "清理 7 天前的运行记录", 7, true},
		{"outbox", "清理 30 天前已结束的推送记录", 30, true},
		{"events", "清理 30 天前的事件日志", 30, true},
	} {
		if n := s.Store.CountPurge(ctx, p.kind, now.AddDate(0, 0, -p.days)); n > 0 {
			out = append(out, suggestion{ID: "purge-" + p.kind, Title: p.title, Detail: "只影响记录，不影响已保存的帖子", Count: n, Kind: "purge", Purge: p.kind, Days: p.days, Default: p.def})
		}
	}
	// Matches of disabled tasks.
	rows, _ := s.Store.ListTasks(ctx)
	var disabled []int64
	var names []string
	for _, t := range rows {
		if !t.Enabled && t.MatchCount > 0 {
			disabled = append(disabled, t.ID)
			names = append(names, t.Name)
		}
	}
	if len(disabled) > 0 {
		sc := store.DeleteScope{TaskIDs: disabled}
		if pv, err := s.Store.PreviewDelete(ctx, sc); err == nil && pv.Matches > 0 {
			out = append(out, suggestion{ID: "disabled", Title: "删除已停用任务的命中记录", Detail: "任务：" + shortList(names, 5) + "（任务本身保留）",
				Count: pv.Matches, Bytes: pv.Bytes, Kind: "delete", Scope: &sc})
		}
	}
	for _, days := range []int{365, 180} {
		sc := store.DeleteScope{To: now.AddDate(0, 0, -days).Unix()}
		if pv, err := s.Store.PreviewDelete(ctx, sc); err == nil && pv.Matches > 0 {
			out = append(out, suggestion{ID: fmt.Sprintf("older-%d", days), Title: fmt.Sprintf("删除发布于 %d 天前的帖子", days), Detail: "按帖子发布时间，所有任务",
				Count: pv.Matches, Bytes: pv.Bytes, Kind: "delete", Scope: &sc})
			break
		}
	}
	if bk := s.listBackups(); len(bk) > 3 {
		var old []string
		var size int64
		for _, b := range bk[3:] {
			old = append(old, b.Name)
			size += b.Size
		}
		out = append(out, suggestion{ID: "backups", Title: "只保留最近 3 份备份", Detail: "删除更早的 " + fmt.Sprint(len(old)) + " 份备份文件（仅限本程序创建的 data\\backups\\xmonitor-*.db）",
			Count: len(old), Bytes: size, Kind: "backups", Backups: old})
	}
	if st.FreeBytes > 10<<20 && st.FreeBytes*5 > st.FileBytes {
		out = append(out, suggestion{ID: "compact", Title: "压缩数据库文件", Detail: "回收已删除数据占用的空间；期间会短暂暂停写入，需要与数据库大小相当的空闲磁盘",
			Bytes: st.FreeBytes, Kind: "compact"})
	}
	return out
}

func shortList(xs []string, n int) string {
	if len(xs) <= n {
		return strings.Join(xs, "、")
	}
	return strings.Join(xs[:n], "、") + fmt.Sprintf(" 等 %d 个", len(xs))
}

func (s *Server) dataPreview(w http.ResponseWriter, r *http.Request) (any, error) {
	var sc store.DeleteScope
	if err := decode(r, &sc); err != nil {
		return nil, err
	}
	if sc.Empty() {
		return nil, &apiError{Status: 400, Msg: "请至少选择一个删除条件"}
	}
	return s.Store.PreviewDelete(r.Context(), sc)
}

func (s *Server) dataDelete(w http.ResponseWriter, r *http.Request) (any, error) {
	var in struct {
		Scope  store.DeleteScope `json:"scope"`
		Backup bool              `json:"backup"`
	}
	if err := decode(r, &in); err != nil {
		return nil, err
	}
	if in.Scope.Empty() {
		return nil, &apiError{Status: 400, Msg: "请至少选择一个删除条件"}
	}
	backup := ""
	if in.Backup {
		dest := filepath.Join(s.backupDir(), "xmonitor-"+time.Now().Format("20060102-150405")+".db")
		if err := s.Store.Backup(r.Context(), dest); err != nil {
			return nil, &apiError{Status: 500, Msg: "删除前备份失败，未删除任何数据：" + err.Error()}
		}
		backup = filepath.Base(dest)
	}
	n, err := s.Store.DeleteMatches(r.Context(), in.Scope)
	if err != nil {
		return nil, err
	}
	s.Store.AddEvent(r.Context(), "info", "data", fmt.Sprintf("手动删除了 %d 条命中记录%s", n, map[bool]string{true: "（已先备份 " + backup + "）", false: ""}[backup != ""]))
	return map[string]any{"deleted": n, "backup": backup}, nil
}

func (s *Server) dataPurge(w http.ResponseWriter, r *http.Request) (any, error) {
	var in struct {
		Kind string `json:"kind"`
		Days int    `json:"days"`
	}
	if err := decode(r, &in); err != nil {
		return nil, err
	}
	if in.Kind != "runs" && in.Kind != "events" && in.Kind != "outbox" {
		return nil, &apiError{Status: 400, Msg: "未知的数据类别"}
	}
	if in.Days < 0 || in.Days > 3650 {
		return nil, &apiError{Status: 400, Msg: "天数无效"}
	}
	n, err := s.Store.PurgeKind(r.Context(), in.Kind, time.Now().AddDate(0, 0, -in.Days))
	if err != nil {
		return nil, err
	}
	s.Store.AddEvent(r.Context(), "info", "data", fmt.Sprintf("清理了 %d 条%s", n, map[string]string{"runs": "运行记录", "events": "事件日志", "outbox": "推送记录"}[in.Kind]))
	return map[string]any{"deleted": n}, nil
}

func (s *Server) dataSweep(w http.ResponseWriter, r *http.Request) (any, error) {
	n, err := s.Store.SweepOrphans(r.Context(), time.Minute)
	if err != nil {
		return nil, err
	}
	if n > 0 {
		s.Store.AddEvent(r.Context(), "info", "data", fmt.Sprintf("清理了 %d 条孤立帖子", n))
	}
	return map[string]any{"deleted": n}, nil
}

func (s *Server) dataCompact(w http.ResponseWriter, r *http.Request) (any, error) {
	before := s.Store.DBSize(r.Context())
	if err := s.Store.Compact(r.Context()); err != nil {
		return nil, err
	}
	after := s.Store.DBSize(r.Context())
	s.Store.AddEvent(r.Context(), "info", "data", fmt.Sprintf("数据库已压缩：%.1f MB → %.1f MB", float64(before)/(1<<20), float64(after)/(1<<20)))
	return map[string]any{"before": before, "after": after}, nil
}

func (s *Server) deleteBackups(w http.ResponseWriter, r *http.Request) (any, error) {
	var in struct {
		Names []string `json:"names"`
	}
	if err := decode(r, &in); err != nil {
		return nil, err
	}
	if len(in.Names) == 0 || len(in.Names) > 500 {
		return nil, &apiError{Status: 400, Msg: "请选择要删除的备份"}
	}
	var done []string
	for _, n := range in.Names {
		if err := s.removeBackup(n); err != nil {
			return map[string]any{"deleted": done, "error": err.Error()}, nil
		}
		done = append(done, n)
	}
	s.Store.AddEvent(r.Context(), "info", "data", fmt.Sprintf("删除了 %d 份备份文件", len(done)))
	return map[string]any{"deleted": done}, nil
}

// ---- named cleanup policies (per-task automatic cleanup) ----

func (s *Server) listPolicies(w http.ResponseWriter, r *http.Request) (any, error) {
	return map[string]any{"policies": s.Eng.CleanPolicies(r.Context())}, nil
}

func (s *Server) savePolicy(w http.ResponseWriter, r *http.Request) (any, error) {
	var p engine.CleanPolicy
	if err := decode(r, &p); err != nil {
		return nil, err
	}
	p.ID = 0
	if r.PathValue("id") != "" {
		id, err := pathID(r)
		if err != nil {
			return nil, err
		}
		p.ID = id
	}
	out, err := s.Eng.SaveCleanPolicy(r.Context(), p)
	if err != nil {
		return nil, badReq(err.Error())
	}
	return out, nil
}

func (s *Server) deletePolicy(w http.ResponseWriter, r *http.Request) (any, error) {
	id, err := pathID(r)
	if err != nil {
		return nil, err
	}
	if err := s.Eng.DeleteCleanPolicy(r.Context(), id); err != nil {
		return nil, badReq(err.Error())
	}
	return nil, nil
}

func (s *Server) runPolicy(w http.ResponseWriter, r *http.Request) (any, error) {
	id, err := pathID(r)
	if err != nil {
		return nil, err
	}
	n, err := s.Eng.RunCleanPolicies(r.Context(), id)
	if err != nil {
		return nil, badReq(err.Error())
	}
	return map[string]any{"deleted": n}, nil
}

func (s *Server) previewPolicy(w http.ResponseWriter, r *http.Request) (any, error) {
	var p engine.CleanPolicy
	if err := decode(r, &p); err != nil {
		return nil, err
	}
	pv, err := s.Eng.PreviewCleanPolicy(r.Context(), p)
	if err != nil {
		return nil, badReq(err.Error())
	}
	return pv, nil
}
