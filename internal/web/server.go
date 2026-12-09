// Package web serves the embedded management UI and JSON API. It binds to
// loopback by default and protects state-changing requests with a
// per-process CSRF token, strict Host checks (DNS-rebinding guard) and
// Origin validation.
package web

import (
	"context"
	"crypto/rand"
	"crypto/subtle"
	"embed"
	"encoding/csv"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"net"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"time"

	"xmonitor/internal/engine"
	"xmonitor/internal/model"
	"xmonitor/internal/notify"
	"xmonitor/internal/platform"
	"xmonitor/internal/provider"
	"xmonitor/internal/query"
	"xmonitor/internal/store"
)

//go:embed ui
var uiFS embed.FS

// Server is the HTTP layer.
type Server struct {
	Eng      *engine.Engine
	Store    *store.Store
	DataDir  string
	Version  string
	Addr     string
	Password string // required when listening on a non-loopback address
	Exe      string
	OnQuit   func()

	token string
	hosts map[string]bool
	index []byte
}

// New prepares a server.
func New(e *engine.Engine, st *store.Store, dataDir, addr, version string) (*Server, error) {
	b := make([]byte, 24)
	if _, err := rand.Read(b); err != nil {
		return nil, err
	}
	s := &Server{Eng: e, Store: st, DataDir: dataDir, Addr: addr, Version: version, token: hex.EncodeToString(b)}
	host, port, err := net.SplitHostPort(addr)
	if err != nil {
		return nil, err
	}
	s.hosts = map[string]bool{
		"127.0.0.1:" + port: true, "localhost:" + port: true, "[::1]:" + port: true,
		net.JoinHostPort(host, port): true,
	}
	idx, err := fs.ReadFile(uiFS, "ui/index.html")
	if err != nil {
		return nil, err
	}
	s.index = []byte(strings.Replace(string(idx), "{{CSRF}}", s.token, 1))
	s.index = []byte(strings.Replace(string(s.index), "{{VERSION}}", version, -1))
	return s, nil
}

// AllowHost adds an extra accepted Host header (e.g. reverse proxy name).
func (s *Server) AllowHost(h string) { s.hosts[h] = true }

// Handler builds the router.
func (s *Server) Handler() http.Handler {
	mux := http.NewServeMux()
	sub, _ := fs.Sub(uiFS, "ui")
	static := http.FileServer(http.FS(sub))
	mux.HandleFunc("GET /healthz", func(w http.ResponseWriter, r *http.Request) {
		if !s.Eng.Alive() {
			writeJSON(w, 503, map[string]any{"ok": false, "app": "xmonitor", "version": s.Version, "error": "scheduler stalled"})
			return
		}
		writeJSON(w, 200, map[string]any{"ok": true, "app": "xmonitor", "version": s.Version})
	})
	mux.HandleFunc("GET /readyz", func(w http.ResponseWriter, r *http.Request) {
		if err := s.Eng.Ready(r.Context()); err != nil {
			writeJSON(w, 503, map[string]any{"ok": false, "error": err.Error()})
			return
		}
		writeJSON(w, 200, map[string]any{"ok": true})
	})
	mux.HandleFunc("GET /{$}", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/html; charset=utf-8")
		w.Header().Set("Cache-Control", "no-store")
		w.Write(s.index)
	})
	mux.HandleFunc("GET /favicon.ico", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "image/x-icon")
		w.Header().Set("Cache-Control", "max-age=86400")
		w.Write(platform.IconICO())
	})
	mux.Handle("GET /static/", http.StripPrefix("/static/", cacheStatic(static)))

	api := func(pattern string, h func(w http.ResponseWriter, r *http.Request) (any, error)) {
		mux.HandleFunc(pattern, func(w http.ResponseWriter, r *http.Request) {
			v, err := h(w, r)
			if err != nil {
				writeErr(w, err)
				return
			}
			if v == nil {
				v = map[string]any{"ok": true}
			}
			if _, raw := v.(rawResponse); raw {
				return
			}
			writeJSON(w, 200, v)
		})
	}
	api("GET /api/bootstrap", s.bootstrap)
	api("GET /api/tasks", s.listTasks)
	api("POST /api/tasks", s.createTask)
	api("GET /api/tasks/{id}", s.getTask)
	api("PUT /api/tasks/{id}", s.updateTask)
	api("DELETE /api/tasks/{id}", s.deleteTask)
	api("POST /api/tasks/{id}/toggle", s.toggleTask)
	api("POST /api/tasks/{id}/rename", s.renameTask)
	api("POST /api/tasks/{id}/run", s.runTask)
	api("POST /api/tasks/{id}/duplicate", s.duplicateTask)
	api("GET /api/tasks/{id}/runs", s.taskRuns)
	api("POST /api/tasks/batch", s.batchTasks)
	api("POST /api/tasks/reorder", s.reorderTasks)
	api("POST /api/preview", s.preview)
	api("GET /api/posts", s.listPosts)
	api("GET /api/export", s.export)
	api("GET /api/outbox", s.listOutbox)
	api("POST /api/outbox/{id}/resend", s.resendOutbox)
	api("POST /api/outbox/{id}/drop", s.dropOutbox)
	api("GET /api/targets", s.listTargets)
	api("POST /api/targets", s.saveTarget)
	api("PUT /api/targets/{id}", s.saveTarget)
	api("DELETE /api/targets/{id}", s.deleteTarget)
	api("POST /api/targets/{id}/test", s.testTarget)
	api("GET /api/settings", s.getSettings)
	api("PUT /api/settings", s.putSettings)
	api("GET /api/health", s.healthView)
	api("GET /api/events", s.listEvents)
	api("POST /api/backup", s.backup)
	api("GET /api/data", s.dataOverview)
	api("POST /api/data/preview", s.dataPreview)
	api("POST /api/data/delete", s.dataDelete)
	api("POST /api/data/purge", s.dataPurge)
	api("POST /api/data/sweep", s.dataSweep)
	api("POST /api/data/compact", s.dataCompact)
	api("POST /api/data/backups/delete", s.deleteBackups)
	api("GET /api/data/policies", s.listPolicies)
	api("POST /api/data/policies", s.savePolicy)
	api("PUT /api/data/policies/{id}", s.savePolicy)
	api("DELETE /api/data/policies/{id}", s.deletePolicy)
	api("POST /api/data/policies/{id}/run", s.runPolicy)
	api("POST /api/data/policies/preview", s.previewPolicy)
	api("GET /api/autostart", s.getAutostart)
	api("POST /api/autostart", s.setAutostart)
	api("POST /api/pause", s.pauseAll)
	api("POST /api/quit", s.quit)
	return s.guard(mux)
}

type rawResponse struct{}

func cacheStatic(h http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Cache-Control", "no-cache")
		h.ServeHTTP(w, r)
	})
}

// guard enforces Host, Origin, CSRF and optional password.
func (s *Server) guard(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("X-Content-Type-Options", "nosniff")
		w.Header().Set("X-Frame-Options", "DENY")
		w.Header().Set("Referrer-Policy", "no-referrer")
		w.Header().Set("Content-Security-Policy", "default-src 'self'; img-src 'self' https: data:; style-src 'self' 'unsafe-inline'; script-src 'self'; connect-src 'self'; frame-ancestors 'none'")
		if !s.hosts[r.Host] {
			http.Error(w, "forbidden host", http.StatusForbidden)
			return
		}
		if s.Password != "" {
			_, pw, ok := r.BasicAuth()
			if !ok || subtle.ConstantTimeCompare([]byte(pw), []byte(s.Password)) != 1 {
				w.Header().Set("WWW-Authenticate", `Basic realm="xmonitor"`)
				http.Error(w, "unauthorized", http.StatusUnauthorized)
				return
			}
		}
		if r.Method != http.MethodGet && r.Method != http.MethodHead {
			if o := r.Header.Get("Origin"); o != "" {
				u, err := url.Parse(o)
				if err != nil || !s.hosts[u.Host] {
					http.Error(w, "bad origin", http.StatusForbidden)
					return
				}
			}
			if subtle.ConstantTimeCompare([]byte(r.Header.Get("X-CSRF-Token")), []byte(s.token)) != 1 {
				http.Error(w, "bad csrf token (请刷新页面)", http.StatusForbidden)
				return
			}
			r.Body = http.MaxBytesReader(w, r.Body, 1<<20)
		}
		if strings.HasPrefix(r.URL.Path, "/api/") {
			w.Header().Set("Cache-Control", "no-store")
		}
		next.ServeHTTP(w, r)
	})
}

// ---------- helpers ----------

type apiError struct {
	Status int
	Msg    string
	Field  string
	Extra  map[string]any
}

func (e *apiError) Error() string { return e.Msg }

func badReq(msg string) error { return &apiError{Status: 400, Msg: msg} }

func writeJSON(w http.ResponseWriter, code int, v any) {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.WriteHeader(code)
	enc := json.NewEncoder(w)
	enc.SetEscapeHTML(true)
	enc.Encode(v)
}

func writeErr(w http.ResponseWriter, err error) {
	var ae *apiError
	var fe *query.FieldError
	switch {
	case errors.As(err, &fe):
		writeJSON(w, 400, map[string]any{"error": fe.Msg, "field": fe.Field})
	case errors.As(err, &ae):
		m := map[string]any{"error": ae.Msg}
		if ae.Field != "" {
			m["field"] = ae.Field
		}
		for k, v := range ae.Extra {
			m[k] = v
		}
		writeJSON(w, ae.Status, m)
	default:
		writeJSON(w, 500, map[string]any{"error": err.Error()})
	}
}

func decode(r *http.Request, v any) error {
	dec := json.NewDecoder(r.Body)
	if err := dec.Decode(v); err != nil && err != io.EOF {
		return badReq("请求格式错误: " + err.Error())
	}
	return nil
}

func pathID(r *http.Request) (int64, error) {
	id, err := strconv.ParseInt(r.PathValue("id"), 10, 64)
	if err != nil || id <= 0 {
		return 0, badReq("无效 ID")
	}
	return id, nil
}

// ---------- bootstrap / settings ----------

func (s *Server) bootstrap(w http.ResponseWriter, r *http.Request) (any, error) {
	targets, err := s.Store.ListTargets(r.Context())
	if err != nil {
		return nil, err
	}
	auto, _ := platform.AutostartEnabled()
	_, offset := time.Now().Zone()
	return map[string]any{
		"version":            s.Version,
		"settings":           s.Eng.Settings(),
		"defaults":           engine.DefaultSettings(),
		"targets":            targets,
		"autostart":          auto,
		"autostartSupported": platform.AutostartSupported(),
		"platform":           platform.Describe(),
		"dataDir":            s.DataDir,
		"proxyEffective":     provider.EffectiveProxy("search.yahoo.co.jp"),
		"tzOffsetSec":        offset,
	}, nil
}

func (s *Server) getSettings(w http.ResponseWriter, r *http.Request) (any, error) {
	return s.Eng.Settings(), nil
}

func (s *Server) putSettings(w http.ResponseWriter, r *http.Request) (any, error) {
	cur := s.Eng.Settings()
	if err := decode(r, &cur); err != nil {
		return nil, err
	}
	if err := s.Eng.UpdateSettings(r.Context(), cur); err != nil {
		return nil, badReq(err.Error())
	}
	return s.Eng.Settings(), nil
}

func (s *Server) pauseAll(w http.ResponseWriter, r *http.Request) (any, error) {
	var in struct {
		Paused bool `json:"paused"`
	}
	if err := decode(r, &in); err != nil {
		return nil, err
	}
	st := s.Eng.Settings()
	st.Paused = in.Paused
	return nil, s.Eng.UpdateSettings(r.Context(), st)
}

// ---------- tasks ----------

type taskView struct {
	*store.TaskRow
	Describe string     `json:"describe"`
	Queries  []string   `json:"queries"`
	NextAt   *time.Time `json:"next_at,omitempty"`
	Running  bool       `json:"running"`
	Health   string     `json:"health"`
}

func (s *Server) view(row *store.TaskRow, rt map[int64]engine.TaskRuntime, paused bool) taskView {
	v := taskView{TaskRow: row, Describe: query.Describe(&row.Task), Queries: query.YahooQueries(&row.Task)}
	if x, ok := rt[row.ID]; ok {
		v.NextAt, v.Running = x.NextAt, x.Running
	}
	switch {
	case !row.Enabled:
		v.Health = "paused"
	case paused:
		v.Health = "paused"
	case row.LastStatus == "error":
		v.Health = "failed"
	case row.LastStatus == "degraded" || row.OpenGaps > 0:
		v.Health = "degraded"
	case row.LastStatus == "new":
		v.Health = "pending"
	case row.LastStatus == "ended":
		v.Health = "ended"
	case row.LastStatus == "idle":
		v.Health = "idle"
	default:
		v.Health = "ok"
	}
	return v
}

func (s *Server) listTasks(w http.ResponseWriter, r *http.Request) (any, error) {
	rows, err := s.Store.ListTasks(r.Context())
	if err != nil {
		return nil, err
	}
	st := s.Eng.Settings()
	missing := s.Store.MissingCounts(r.Context(), time.Duration(st.MissingGraceMin)*time.Minute)
	gaps, _ := s.Store.OpenGaps(r.Context())
	rt := s.Eng.Runtime()
	out := make([]taskView, 0, len(rows))
	for _, row := range rows {
		row.MissingCount = missing[row.ID]
		for _, q := range query.YahooQueries(&row.Task) {
			if _, ok := gaps["yahoo:"+q]; ok && row.SourceMode != model.ModeRSSHub {
				row.OpenGaps++
			}
		}
		out = append(out, s.view(row, rt, st.Paused))
	}
	return map[string]any{"tasks": out, "paused": st.Paused}, nil
}

func (s *Server) getTask(w http.ResponseWriter, r *http.Request) (any, error) {
	id, err := pathID(r)
	if err != nil {
		return nil, err
	}
	row, err := s.Store.GetTask(r.Context(), id)
	if err != nil {
		return nil, &apiError{Status: 404, Msg: "任务不存在"}
	}
	gaps, _ := s.Store.OpenGaps(r.Context())
	var gapList []map[string]any
	for _, q := range query.YahooQueries(&row.Task) {
		if g, ok := gaps["yahoo:"+q]; ok {
			row.OpenGaps++
			gapList = append(gapList, map[string]any{"query": q, "from": g.GapFrom, "until": g.GapUntil})
		}
	}
	st := s.Eng.Settings()
	row.MissingCount = s.Store.MissingCounts(r.Context(), time.Duration(st.MissingGraceMin)*time.Minute)[id]
	return map[string]any{"task": s.view(row, s.Eng.Runtime(), st.Paused), "gaps": gapList}, nil
}

func (s *Server) prepTask(r *http.Request) (*model.Task, error) {
	var t model.Task
	if err := decode(r, &t); err != nil {
		return nil, err
	}
	query.Clean(&t)
	if err := query.Validate(&t); err != nil {
		return nil, err
	}
	targets, _ := s.Store.ListTargets(r.Context())
	valid := map[int64]bool{}
	for _, tg := range targets {
		valid[tg.ID] = true
	}
	var keep []int64
	for _, id := range t.Targets {
		if valid[id] {
			keep = append(keep, id)
		}
	}
	t.Targets = keep
	if t.NotifyEnabled && len(t.Targets) == 0 {
		return nil, &query.FieldError{Field: "targets", Msg: "已开启推送，请选择至少一个推送目标"}
	}
	return &t, nil
}

func (s *Server) duplicateOf(r *http.Request, t *model.Task) string {
	rows, _ := s.Store.ListTasks(r.Context())
	key := strings.Join(query.YahooQueries(t), "\x00") + "|" + strings.Join(t.NoneWords, ",")
	for _, row := range rows {
		if row.ID == t.ID {
			continue
		}
		if strings.Join(query.YahooQueries(&row.Task), "\x00")+"|"+strings.Join(row.NoneWords, ",") == key {
			return row.Name
		}
	}
	return ""
}

func (s *Server) createTask(w http.ResponseWriter, r *http.Request) (any, error) {
	t, err := s.prepTask(r)
	if err != nil {
		return nil, err
	}
	if r.URL.Query().Get("force") != "1" {
		if d := s.duplicateOf(r, t); d != "" {
			return nil, &apiError{Status: 409, Msg: "已有相同检索条件的任务：" + d, Extra: map[string]any{"duplicate": d}}
		}
	}
	if err := s.Store.CreateTask(r.Context(), t); err != nil {
		return nil, err
	}
	s.Store.AddEvent(r.Context(), "info", "task", "创建任务: "+t.Name)
	s.Eng.Reload(r.Context(), t.ID, true)
	return t, nil
}

func (s *Server) updateTask(w http.ResponseWriter, r *http.Request) (any, error) {
	id, err := pathID(r)
	if err != nil {
		return nil, err
	}
	t, err := s.prepTask(r)
	if err != nil {
		return nil, err
	}
	t.ID = id
	changed, err := s.Store.UpdateTask(r.Context(), t)
	if err != nil {
		return nil, err
	}
	s.Store.AddEvent(r.Context(), "info", "task", "修改任务: "+t.Name)
	s.Eng.Reload(r.Context(), id, changed)
	return map[string]any{"task": t, "rule_changed": changed}, nil
}

func (s *Server) deleteTask(w http.ResponseWriter, r *http.Request) (any, error) {
	id, err := pathID(r)
	if err != nil {
		return nil, err
	}
	row, err := s.Store.GetTask(r.Context(), id)
	if err != nil {
		return nil, &apiError{Status: 404, Msg: "任务不存在"}
	}
	if err := s.Store.DeleteTask(r.Context(), id); err != nil {
		return nil, err
	}
	s.Eng.Remove(id)
	s.Store.AddEvent(r.Context(), "info", "task", "删除任务: "+row.Name)
	return nil, nil
}

func (s *Server) toggleTask(w http.ResponseWriter, r *http.Request) (any, error) {
	id, err := pathID(r)
	if err != nil {
		return nil, err
	}
	var in struct {
		Enabled bool `json:"enabled"`
	}
	if err := decode(r, &in); err != nil {
		return nil, err
	}
	if err := s.Store.SetTaskEnabled(r.Context(), id, in.Enabled); err != nil {
		return nil, err
	}
	s.Eng.Reload(r.Context(), id, in.Enabled)
	return nil, nil
}

func (s *Server) runTask(w http.ResponseWriter, r *http.Request) (any, error) {
	id, err := pathID(r)
	if err != nil {
		return nil, err
	}
	var in struct {
		Deep bool `json:"deep"`
	}
	decode(r, &in)
	if !s.Eng.RunNow(id, in.Deep) {
		return nil, &apiError{Status: 404, Msg: "任务不存在"}
	}
	return nil, nil
}

func (s *Server) duplicateTask(w http.ResponseWriter, r *http.Request) (any, error) {
	id, err := pathID(r)
	if err != nil {
		return nil, err
	}
	row, err := s.Store.GetTask(r.Context(), id)
	if err != nil {
		return nil, &apiError{Status: 404, Msg: "任务不存在"}
	}
	t := row.Task
	t.ID = 0
	t.Name = truncRunes(t.Name, 54) + " (副本)"
	t.Enabled = false
	t.NotifySince = time.Time{}
	if err := s.Store.CreateTask(r.Context(), &t); err != nil {
		return nil, err
	}
	s.Eng.Reload(r.Context(), t.ID, false)
	return t, nil
}

func truncRunes(s string, n int) string {
	r := []rune(s)
	if len(r) > n {
		return string(r[:n])
	}
	return s
}

func (s *Server) taskRuns(w http.ResponseWriter, r *http.Request) (any, error) {
	id, err := pathID(r)
	if err != nil {
		return nil, err
	}
	runs, err := s.Store.ListRuns(r.Context(), id, 50)
	if err != nil {
		return nil, err
	}
	return map[string]any{"runs": runs}, nil
}

func (s *Server) batchTasks(w http.ResponseWriter, r *http.Request) (any, error) {
	var in struct {
		IDs    []int64 `json:"ids"`
		Action string  `json:"action"`
	}
	if err := decode(r, &in); err != nil {
		return nil, err
	}
	for _, id := range in.IDs {
		switch in.Action {
		case "pause", "resume":
			en := in.Action == "resume"
			if err := s.Store.SetTaskEnabled(r.Context(), id, en); err != nil {
				return nil, err
			}
			s.Eng.Reload(r.Context(), id, en)
		case "run":
			s.Eng.RunNow(id, false)
		case "delete":
			if err := s.Store.DeleteTask(r.Context(), id); err != nil {
				return nil, err
			}
			s.Eng.Remove(id)
		default:
			return nil, badReq("未知操作")
		}
	}
	return nil, nil
}

func (s *Server) reorderTasks(w http.ResponseWriter, r *http.Request) (any, error) {
	var in struct {
		IDs []int64 `json:"ids"`
	}
	if err := decode(r, &in); err != nil {
		return nil, err
	}
	return nil, s.Store.ReorderTasks(r.Context(), in.IDs)
}

func (s *Server) preview(w http.ResponseWriter, r *http.Request) (any, error) {
	var in struct {
		Task  model.Task `json:"task"`
		Fetch bool       `json:"fetch"`
	}
	if err := decode(r, &in); err != nil {
		return nil, err
	}
	t := in.Task
	query.Clean(&t)
	if t.Name == "" {
		t.Name = "预览"
	}
	if t.IntervalSec <= 0 {
		t.IntervalSec = 30
	}
	saveNotify := t.NotifyEnabled
	t.NotifyEnabled = false // targets are irrelevant for a dry run
	if err := query.Validate(&t); err != nil {
		return nil, err
	}
	t.NotifyEnabled = saveNotify
	t.Enabled = true
	return s.Eng.Preview(r.Context(), &t, in.Fetch), nil
}

// ---------- posts / export ----------

func parseFilter(r *http.Request) store.PostFilter {
	q := r.URL.Query()
	f := store.PostFilter{Q: strings.TrimSpace(q.Get("q")), Source: q.Get("source"), Account: strings.TrimSpace(q.Get("account")), Missing: q.Get("missing") == "1"}
	f.TaskID, _ = strconv.ParseInt(q.Get("task"), 10, 64)
	f.Limit, _ = strconv.Atoi(q.Get("limit"))
	f.Offset, _ = strconv.Atoi(q.Get("offset"))
	if v := q.Get("from"); v != "" {
		if t, err := time.Parse(time.RFC3339, v); err == nil {
			f.From = t
		}
	}
	if v := q.Get("to"); v != "" {
		if t, err := time.Parse(time.RFC3339, v); err == nil {
			f.To = t
		}
	}
	return f
}

func (s *Server) listPosts(w http.ResponseWriter, r *http.Request) (any, error) {
	f := parseFilter(r)
	posts, total, err := s.Store.ListPosts(r.Context(), f)
	if err != nil {
		return nil, err
	}
	if posts == nil {
		posts = []*model.Post{}
	}
	return map[string]any{"posts": posts, "total": total}, nil
}

func (s *Server) export(w http.ResponseWriter, r *http.Request) (any, error) {
	f := parseFilter(r)
	format := r.URL.Query().Get("format")
	name := "xmonitor-posts-" + time.Now().Format("20060102-150405")
	if format == "json" {
		w.Header().Set("Content-Type", "application/json; charset=utf-8")
		w.Header().Set("Content-Disposition", `attachment; filename="`+name+`.json"`)
		w.Write([]byte("[\n"))
		first := true
		err := s.Store.ExportPosts(r.Context(), f, func(p *model.Post) error {
			if !first {
				w.Write([]byte(",\n"))
			}
			first = false
			b, _ := json.Marshal(p)
			_, err := w.Write(b)
			return err
		})
		w.Write([]byte("\n]\n"))
		return rawResponse{}, err
	}
	w.Header().Set("Content-Type", "text/csv; charset=utf-8")
	w.Header().Set("Content-Disposition", `attachment; filename="`+name+`.csv"`)
	w.Write([]byte("\xEF\xBB\xBF")) // BOM so Excel opens UTF-8 correctly
	cw := csv.NewWriter(w)
	cw.Write([]string{"post_id", "account", "name", "created_at_local", "kind", "text", "url", "sources", "tasks", "first_seen_local"})
	err := s.Store.ExportPosts(r.Context(), f, func(p *model.Post) error {
		return cw.Write([]string{p.ID, p.ScreenRaw, p.Name, p.CreatedAt.Local().Format("2006-01-02 15:04:05"), p.Kind, csvSafe(p.Text), p.URL, p.Sources, p.MatchTasks, p.FirstSeen.Local().Format("2006-01-02 15:04:05")})
	})
	cw.Flush()
	return rawResponse{}, err
}

// csvSafe neutralizes spreadsheet formula injection.
func csvSafe(s string) string {
	if s != "" && strings.ContainsRune("=+-@\t\r", rune(s[0])) {
		return "'" + s
	}
	return s
}

// ---------- outbox ----------

func (s *Server) listOutbox(w http.ResponseWriter, r *http.Request) (any, error) {
	items, err := s.Store.ListOutbox(r.Context(), r.URL.Query().Get("status"), 100)
	if err != nil {
		return nil, err
	}
	if items == nil {
		items = []*store.OutboxItem{}
	}
	return map[string]any{"items": items, "stats": s.Store.GetOutboxStats(r.Context())}, nil
}

func (s *Server) resendOutbox(w http.ResponseWriter, r *http.Request) (any, error) {
	id, err := pathID(r)
	if err != nil {
		return nil, err
	}
	if err := s.Store.ResendOutbox(r.Context(), id); err != nil {
		return nil, err
	}
	s.Eng.Enqueued()
	return nil, nil
}

func (s *Server) dropOutbox(w http.ResponseWriter, r *http.Request) (any, error) {
	id, err := pathID(r)
	if err != nil {
		return nil, err
	}
	return nil, s.Store.DropOutbox(r.Context(), id)
}

// ---------- targets ----------

func (s *Server) listTargets(w http.ResponseWriter, r *http.Request) (any, error) {
	t, err := s.Store.ListTargets(r.Context())
	if err != nil {
		return nil, err
	}
	if t == nil {
		t = []*model.Target{}
	}
	return map[string]any{"targets": t}, nil
}

func (s *Server) saveTarget(w http.ResponseWriter, r *http.Request) (any, error) {
	var in struct {
		Name    string `json:"name"`
		SendKey string `json:"sendkey"`
		APIURL  string `json:"api_url"`
		Enabled bool   `json:"enabled"`
		IsAlert bool   `json:"is_alert"`
	}
	if err := decode(r, &in); err != nil {
		return nil, err
	}
	t := &model.Target{Name: strings.TrimSpace(in.Name), APIURL: strings.TrimSpace(in.APIURL), Enabled: in.Enabled, IsAlert: in.IsAlert}
	if r.PathValue("id") != "" {
		id, err := pathID(r)
		if err != nil {
			return nil, err
		}
		t.ID = id
	}
	if t.Name == "" {
		return nil, &apiError{Status: 400, Msg: "请填写名称", Field: "name"}
	}
	key := strings.TrimSpace(in.SendKey)
	if strings.Contains(t.APIURL, ".send") {
		// A full URL embeds the key; we never store keys in clear text.
		return nil, &apiError{Status: 400, Msg: "API 地址请只填基础地址（如 https://123.push.ft07.com），SendKey 单独填写并加密保存", Field: "api_url"}
	}
	if t.ID == 0 && key == "" {
		return nil, &apiError{Status: 400, Msg: "请填写 SendKey", Field: "sendkey"}
	}
	var enc []byte
	if key != "" {
		if _, err := notify.Endpoint(key, t.APIURL); err != nil {
			return nil, &apiError{Status: 400, Msg: err.Error(), Field: "sendkey"}
		}
		var err error
		if enc, err = s.Eng.Box.Seal([]byte(key)); err != nil {
			return nil, err
		}
		t.KeyHint = notify.Mask(key)
	} else if t.APIURL != "" {
		if _, err := notify.Endpoint("sctp0t", t.APIURL); err != nil {
			return nil, &apiError{Status: 400, Msg: err.Error(), Field: "api_url"}
		}
	}
	if err := s.Store.SaveTarget(r.Context(), t, enc); err != nil {
		return nil, err
	}
	return t, nil
}

func (s *Server) deleteTarget(w http.ResponseWriter, r *http.Request) (any, error) {
	id, err := pathID(r)
	if err != nil {
		return nil, err
	}
	return nil, s.Store.DeleteTarget(r.Context(), id)
}

func (s *Server) testTarget(w http.ResponseWriter, r *http.Request) (any, error) {
	id, err := pathID(r)
	if err != nil {
		return nil, err
	}
	ctx, cancel := context.WithTimeout(r.Context(), 20*time.Second)
	defer cancel()
	if err := s.Eng.SendTest(ctx, id); err != nil {
		return nil, badReq(err.Error())
	}
	return nil, nil
}

// ---------- health / events / maintenance ----------

func (s *Server) healthView(w http.ResponseWriter, r *http.Request) (any, error) {
	return s.Eng.Overview(r.Context()), nil
}

func (s *Server) listEvents(w http.ResponseWriter, r *http.Request) (any, error) {
	ev, err := s.Store.ListEvents(r.Context(), r.URL.Query().Get("level"), 200)
	if err != nil {
		return nil, err
	}
	if ev == nil {
		ev = []*store.Event{}
	}
	return map[string]any{"events": ev}, nil
}

func (s *Server) backup(w http.ResponseWriter, r *http.Request) (any, error) {
	dir := filepath.Join(s.DataDir, "backups")
	dest := filepath.Join(dir, "xmonitor-"+time.Now().Format("20060102-150405")+".db")
	if err := s.Store.Backup(r.Context(), dest); err != nil {
		return nil, err
	}
	fi, _ := os.Stat(dest)
	var size int64
	if fi != nil {
		size = fi.Size()
	}
	s.Store.AddEvent(r.Context(), "info", "system", "已创建备份: "+dest)
	return map[string]any{"path": dest, "size": size}, nil
}

func (s *Server) getAutostart(w http.ResponseWriter, r *http.Request) (any, error) {
	on, cmd := platform.AutostartEnabled()
	return map[string]any{"enabled": on, "command": cmd, "supported": platform.AutostartSupported()}, nil
}

func (s *Server) setAutostart(w http.ResponseWriter, r *http.Request) (any, error) {
	var in struct {
		Enabled bool `json:"enabled"`
	}
	if err := decode(r, &in); err != nil {
		return nil, err
	}
	args := []string{"run", "--data-dir", s.DataDir, "--background"}
	if err := platform.SetAutostart(in.Enabled, s.Exe, args); err != nil {
		return nil, badReq(err.Error())
	}
	return s.getAutostart(w, r)
}

func (s *Server) quit(w http.ResponseWriter, r *http.Request) (any, error) {
	if s.OnQuit != nil {
		go func() {
			time.Sleep(300 * time.Millisecond)
			s.OnQuit()
		}()
	}
	return map[string]any{"ok": true, "message": fmt.Sprintf("服务正在退出")}, nil
}

func (s *Server) renameTask(w http.ResponseWriter, r *http.Request) (any, error) {
	id, err := pathID(r)
	if err != nil {
		return nil, err
	}
	var in struct {
		Name string `json:"name"`
	}
	if err := decode(r, &in); err != nil {
		return nil, err
	}
	name := strings.TrimSpace(in.Name)
	if name == "" {
		return nil, badReq("任务名称不能为空")
	}
	if len([]rune(name)) > 60 {
		return nil, badReq("任务名称最多 60 个字")
	}
	old, err := s.Store.GetTask(r.Context(), id)
	if err != nil {
		return nil, &apiError{Status: 404, Msg: "任务不存在"}
	}
	if err := s.Store.RenameTask(r.Context(), id, name); err != nil {
		return nil, err
	}
	s.Eng.Reload(r.Context(), id, false)
	if old.Name != name {
		s.Store.AddEvent(r.Context(), "info", "task", "任务重命名: "+old.Name+" → "+name)
	}
	return map[string]any{"name": name}, nil
}
