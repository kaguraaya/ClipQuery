// Command xmonitor is a low-footprint resident monitor for public X posts.
//
//	xmonitor run [--data-dir ./data] [--listen 127.0.0.1:18765] [--background]
//	xmonitor doctor   connectivity & configuration check
//	xmonitor backup   consistent online backup of the database
//	xmonitor autostart on|off
//	xmonitor version
package main

import (
	"context"
	"errors"
	"flag"
	"fmt"
	"io"
	"log/slog"
	"net"
	"net/http"
	"os"
	"os/exec"
	"os/signal"
	"path/filepath"
	"runtime"
	"runtime/debug"
	"strings"
	"syscall"
	"time"

	"xmonitor/internal/engine"
	"xmonitor/internal/notify"
	"xmonitor/internal/platform"
	"xmonitor/internal/provider"
	"xmonitor/internal/provider/yahoo"
	"xmonitor/internal/secret"
	"xmonitor/internal/store"
	"xmonitor/internal/web"
)

var version = "0.1.0-dev"

const appTitle = "X 监控"

func main() {
	platform.AttachParentConsole()
	args := os.Args[1:]
	cmd := "run"
	if len(args) > 0 && !strings.HasPrefix(args[0], "-") {
		cmd, args = args[0], args[1:]
	}
	var err error
	switch cmd {
	case "run":
		err = cmdRun(args)
	case "doctor":
		err = cmdDoctor(args)
	case "backup":
		err = cmdBackup(args)
	case "autostart":
		err = cmdAutostart(args)
	case "version", "-v", "--version":
		fmt.Println("xmonitor", version, runtime.GOOS+"/"+runtime.GOARCH)
	case "help", "-h", "--help":
		usage()
	default:
		fmt.Fprintln(os.Stderr, "未知命令:", cmd)
		usage()
		os.Exit(2)
	}
	if err != nil {
		fmt.Fprintln(os.Stderr, "错误:", err)
		os.Exit(1)
	}
}

func usage() {
	fmt.Print(`xmonitor ` + version + ` — X 公开动态监控

用法:
  xmonitor run [--data-dir DIR] [--listen 127.0.0.1:18765] [--background] [--no-supervise]
  xmonitor doctor [--data-dir DIR]     检查网络连通性与配置
  xmonitor backup [--data-dir DIR] [--out FILE]
  xmonitor autostart on|off [--data-dir DIR]
  xmonitor version
`)
}

func exeDir() string {
	exe, err := os.Executable()
	if err != nil {
		return "."
	}
	exe, _ = filepath.EvalSymlinks(exe)
	return filepath.Dir(exe)
}

// defaultDataDir is <exe dir>\data (portable: the folder can be moved as a
// whole). If that location is not writable (e.g. the exe sits in Program
// Files), it falls back to the per-user local app data folder.
func defaultDataDir() string {
	d := filepath.Join(exeDir(), "data")
	if writable(d) {
		return d
	}
	if c, err := os.UserCacheDir(); err == nil { // %LocalAppData% on Windows
		return filepath.Join(c, "xmonitor")
	}
	return d
}

func writable(dir string) bool {
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return false
	}
	f, err := os.CreateTemp(dir, ".write-test-*")
	if err != nil {
		return false
	}
	name := f.Name()
	f.Close()
	os.Remove(name)
	return true
}

type runOpts struct {
	dataDir     string
	listen      string
	background  bool
	noSupervise bool
	child       bool
	noTray      bool
}

func parseRun(args []string) (runOpts, error) {
	var o runOpts
	fs := flag.NewFlagSet("run", flag.ContinueOnError)
	fs.StringVar(&o.dataDir, "data-dir", defaultDataDir(), "数据目录")
	fs.StringVar(&o.listen, "listen", "127.0.0.1:18765", "管理界面监听地址（默认仅本机）")
	fs.BoolVar(&o.background, "background", false, "启动时不自动打开浏览器")
	fs.BoolVar(&o.noSupervise, "no-supervise", false, "不使用崩溃自动重启守护")
	fs.BoolVar(&o.child, "child", false, "内部使用")
	fs.BoolVar(&o.noTray, "no-tray", false, "不显示托盘图标")
	if err := fs.Parse(args); err != nil {
		return o, err
	}
	abs, err := filepath.Abs(o.dataDir)
	if err != nil {
		return o, err
	}
	o.dataDir = abs
	return o, nil
}

func cmdRun(args []string) error {
	o, err := parseRun(args)
	if err != nil {
		return err
	}
	if err := os.MkdirAll(o.dataDir, 0o700); err != nil {
		return err
	}
	url := "http://" + displayAddr(o.listen) + "/"
	// Single instance: if our own service already answers, just open the UI.
	if alreadyRunning(o.listen) {
		if !o.background {
			platform.OpenBrowser(url)
		}
		fmt.Println("服务已在运行:", url)
		return nil
	}
	if !o.child && !o.noSupervise {
		return supervise(o, args)
	}
	return serve(o, url)
}

func displayAddr(listen string) string {
	host, port, err := net.SplitHostPort(listen)
	if err != nil {
		return listen
	}
	if host == "" || host == "0.0.0.0" || host == "::" {
		host = "127.0.0.1"
	}
	return net.JoinHostPort(host, port)
}

func alreadyRunning(listen string) bool {
	c := &http.Client{Timeout: 1500 * time.Millisecond}
	resp, err := c.Get("http://" + displayAddr(listen) + "/healthz")
	if err != nil {
		return false
	}
	defer resp.Body.Close()
	b, _ := io.ReadAll(io.LimitReader(resp.Body, 512))
	return strings.Contains(string(b), `"app":"xmonitor"`)
}

// supervise restarts the worker process if it crashes (non-zero exit), with
// backoff, so the service recovers without an external watchdog. A clean
// exit (code 0, e.g. "退出" from the tray) stops the supervisor too.
func supervise(o runOpts, args []string) error {
	exe, err := os.Executable()
	if err != nil {
		return err
	}
	sig := make(chan os.Signal, 1)
	signal.Notify(sig, os.Interrupt, syscall.SIGTERM)
	var restarts []time.Time
	first := true
	for {
		childArgs := append([]string{"run", "--child"}, args...)
		if !first {
			childArgs = append(childArgs, "--background")
		}
		cmd := exec.Command(exe, childArgs...)
		cmd.Stdout, cmd.Stderr = os.Stdout, os.Stderr
		platform.HideChild(cmd)
		if err := cmd.Start(); err != nil {
			return err
		}
		done := make(chan error, 1)
		go func() { done <- cmd.Wait() }()
		stopWD := make(chan struct{})
		go watchdog(o.listen, cmd, stopWD)
		select {
		case s := <-sig:
			cmd.Process.Signal(s)
			if runtime.GOOS == "windows" {
				cmd.Process.Kill()
			}
			<-done
			return nil
		case err := <-done:
			if err == nil {
				return nil
			}
			var ee *exec.ExitError
			if errors.As(err, &ee) && ee.ExitCode() == 3 {
				return errors.New("工作进程启动失败（端口被占用或数据目录不可用），请查看 data/logs")
			}
		}
		close(stopWD)
		first = false
		now := time.Now()
		restarts = append(restarts, now)
		for len(restarts) > 0 && now.Sub(restarts[0]) > 10*time.Minute {
			restarts = restarts[1:]
		}
		if len(restarts) > 8 {
			return errors.New("工作进程 10 分钟内崩溃超过 8 次，已停止自动重启，请查看 data/logs")
		}
		time.Sleep(time.Duration(len(restarts)) * 2 * time.Second)
	}
}

// watchdog restarts a worker that is running but no longer working (e.g. a
// deadlock): /healthz turns 503 when the scheduler stops ticking. Three
// consecutive failures a minute apart, after a start-up grace period, kill
// the child; the supervisor loop then restarts it like a crash.
func watchdog(listen string, cmd *exec.Cmd, stop <-chan struct{}) {
	c := &http.Client{Timeout: 10 * time.Second}
	url := "http://" + displayAddr(listen) + "/healthz"
	grace := time.NewTimer(90 * time.Second)
	select {
	case <-stop:
		grace.Stop()
		return
	case <-grace.C:
	}
	tick := time.NewTicker(time.Minute)
	defer tick.Stop()
	fails := 0
	for {
		select {
		case <-stop:
			return
		case <-tick.C:
		}
		ok := false
		if resp, err := c.Get(url); err == nil {
			ok = resp.StatusCode == http.StatusOK
			resp.Body.Close()
		}
		if ok {
			fails = 0
			continue
		}
		if fails++; fails >= 3 {
			cmd.Process.Kill()
			return
		}
	}
}

func tuneRuntime() {
	// Small, steady footprint: cap parallelism and keep the heap tight.
	if os.Getenv("GOMAXPROCS") == "" {
		runtime.GOMAXPROCS(2)
	}
	if os.Getenv("GOGC") == "" {
		debug.SetGCPercent(50)
	}
	if os.Getenv("GOMEMLIMIT") == "" {
		debug.SetMemoryLimit(40 << 20)
	}
}

func serve(o runOpts, url string) error {
	tuneRuntime()
	logw, err := newRotatingLog(filepath.Join(o.dataDir, "logs"), "xmonitor.log", 10<<20, 5, 7*24*time.Hour)
	if err != nil {
		return err
	}
	defer logw.Close()
	log := slog.New(slog.NewTextHandler(io.MultiWriter(logw, stdoutIfTerminal()), &slog.HandlerOptions{Level: slog.LevelInfo}))

	st, err := store.Open(filepath.Join(o.dataDir, "xmonitor.db"))
	if err != nil {
		log.Error("open db", "err", err)
		os.Exit(3)
	}
	defer st.Close()
	box, err := secret.New(o.dataDir)
	if err != nil {
		log.Error("secret", "err", err)
		os.Exit(3)
	}
	eng := engine.New(st, box, log)
	// The program folder was moved: re-point the login entry here so
	// autostart keeps working (only when the old target no longer exists).
	if platform.AutostartTargetMissing() {
		if exe, err := os.Executable(); err == nil {
			if err := platform.SetAutostart(true, exe, []string{"run", "--data-dir", o.dataDir, "--background"}); err == nil {
				st.AddEvent(context.Background(), "info", "system", "程序位置已变化，已自动更新开机启动项")
			}
		}
	}
	// First launch: register the login entry once. If the user later turns
	// it off in Settings, the marker keeps us from turning it back on.
	exeTmp := runningFromTemp()
	if exeTmp {
		st.AddEvent(context.Background(), "warn", "system", "程序正从临时目录运行（可能是直接在压缩包里双击打开的）。请先把压缩包解压到固定位置再运行，否则数据和开机启动都可能失效。")
	}
	if platform.AutostartSupported() && !exeTmp && st.GetSetting(context.Background(), "autostart_init", "") == "" {
		if on, _ := platform.AutostartEnabled(); !on {
			if exe, err := os.Executable(); err == nil {
				if err := platform.SetAutostart(true, exe, []string{"run", "--data-dir", o.dataDir, "--background"}); err == nil {
					st.AddEvent(context.Background(), "info", "system", "首次运行：已开启开机自动启动（可在“设置 → 常规”中关闭）")
				} else {
					log.Warn("autostart", "err", err)
				}
			}
		}
		st.SetSetting(context.Background(), "autostart_init", "1")
	}
	// Development/testing only: point the Yahoo provider at a local fake.
	if u := os.Getenv("XMONITOR_DEV_YAHOO_URL"); u != "" {
		eng.SetYahooEndpoints(u, u)
		log.Warn("using development Yahoo endpoint", "url", u)
	}
	if note := platform.LowerPriority(eng.Settings().EcoMode); note != "" {
		log.Info("priority", "note", note)
	}

	host, _, _ := net.SplitHostPort(o.listen)
	password := os.Getenv("XMONITOR_PASSWORD")
	if ip := net.ParseIP(host); host != "localhost" && (ip == nil || !ip.IsLoopback()) && password == "" {
		log.Error("refusing to listen on non-loopback address without XMONITOR_PASSWORD", "listen", o.listen)
		fmt.Fprintln(os.Stderr, "非本机地址监听必须设置环境变量 XMONITOR_PASSWORD（建议改用 SSH 隧道）")
		os.Exit(3)
	}
	srv, err := web.New(eng, st, o.dataDir, o.listen, version)
	if err != nil {
		return err
	}
	srv.Password = password
	srv.Exe, _ = os.Executable()
	if h := os.Getenv("XMONITOR_ALLOWED_HOST"); h != "" {
		srv.AllowHost(h)
	}
	ln, err := net.Listen("tcp", o.listen)
	if err != nil {
		log.Error("listen", "err", err)
		fmt.Fprintln(os.Stderr, "端口监听失败:", err)
		os.Exit(3)
	}

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	if err := eng.Start(ctx); err != nil {
		return err
	}
	hs := &http.Server{Handler: srv.Handler(), ReadHeaderTimeout: 10 * time.Second, IdleTimeout: 60 * time.Second}
	go func() {
		if err := hs.Serve(ln); err != nil && !errors.Is(err, http.ErrServerClosed) {
			log.Error("http", "err", err)
		}
	}()
	log.Info("started", "url", url, "data", o.dataDir, "version", version)
	fmt.Println(appTitle, "已启动:", url)

	quit := make(chan struct{})
	var quitOnce = make(chan struct{}, 1)
	doQuit := func() {
		select {
		case quitOnce <- struct{}{}:
			close(quit)
		default:
		}
	}
	srv.OnQuit = func() { doQuit(); platform.QuitTray() }

	if !o.background && eng.Settings().AutoOpenBrowser {
		go func() {
			time.Sleep(400 * time.Millisecond)
			platform.OpenBrowser(url)
		}()
	}
	sig := make(chan os.Signal, 1)
	signal.Notify(sig, os.Interrupt, syscall.SIGTERM)
	go func() {
		select {
		case <-sig:
			doQuit()
			platform.QuitTray()
		case <-quit:
		}
	}()

	if platform.TraySupported() && !o.noTray {
		platform.RunTray(appTitle, platform.TrayActions{
			Open:     func() { platform.OpenBrowser(url) },
			IsPaused: func() bool { return eng.Settings().Paused },
			TogglePause: func() bool {
				s := eng.Settings()
				s.Paused = !s.Paused
				eng.UpdateSettings(context.Background(), s)
				return s.Paused
			},
			Quit: doQuit,
		})
	}
	<-quit
	log.Info("stopping")
	sctx, scancel := context.WithTimeout(context.Background(), 8*time.Second)
	defer scancel()
	hs.Shutdown(sctx)
	eng.Stop(sctx)
	return nil
}

func stdoutIfTerminal() io.Writer {
	if fi, err := os.Stdout.Stat(); err == nil && fi.Mode()&os.ModeCharDevice != 0 {
		return os.Stdout
	}
	return io.Discard
}

// ---------- doctor ----------

func cmdDoctor(args []string) error {
	fs := flag.NewFlagSet("doctor", flag.ContinueOnError)
	dataDir := fs.String("data-dir", defaultDataDir(), "数据目录")
	if err := fs.Parse(args); err != nil {
		return err
	}
	ok := func(name, msg string) { fmt.Printf("  [ OK ] %-16s %s\n", name, msg) }
	bad := func(name, msg string) { fmt.Printf("  [FAIL] %-16s %s\n", name, msg) }
	fmt.Println("xmonitor doctor", version, platform.Describe())
	st, err := store.Open(filepath.Join(*dataDir, "xmonitor.db"))
	if err != nil {
		bad("数据库", err.Error())
		return nil
	}
	defer st.Close()
	if err := st.Ping(context.Background()); err != nil {
		bad("数据库", err.Error())
	} else {
		ok("数据库", filepath.Join(*dataDir, "xmonitor.db"))
	}
	box, err := secret.New(*dataDir)
	if err != nil {
		bad("密钥保护", err.Error())
	} else {
		ok("密钥保护", box.Kind())
	}
	eng := engine.New(st, box, slog.New(slog.NewTextHandler(io.Discard, nil)))
	s := eng.Settings()
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()
	yp := yahoo.New(provider.NewHTTPClient(10*time.Second), nil)
	yp.SetHTMLFallback(false)
	start := time.Now()
	page, err := yp.Fetch(ctx, provider.Request{Query: "BOOTH", Limit: 10})
	if err != nil {
		bad("Yahoo JSON", err.Error())
	} else {
		ok("Yahoo JSON", fmt.Sprintf("%d 条，%s", len(page.Posts), time.Since(start).Round(time.Millisecond)))
	}
	if s.RSSHubURL != "" {
		c := provider.NewHTTPClient(10 * time.Second)
		resp, err := c.Get(s.RSSHubURL)
		if err != nil {
			bad("RSSHub", err.Error())
		} else {
			resp.Body.Close()
			ok("RSSHub", fmt.Sprintf("%s HTTP %d", s.RSSHubURL, resp.StatusCode))
		}
	} else {
		ok("RSSHub", "未配置（可选）")
	}
	targets, _ := st.ListTargets(ctx)
	if len(targets) == 0 {
		bad("Server酱³", "未配置推送目标")
	}
	for _, t := range targets {
		enc, api, _ := st.TargetKey(ctx, t.ID)
		plain, err := box.Open(enc)
		if err != nil {
			bad("Server酱³", t.Name+": 无法解密 SendKey，请重新录入")
			continue
		}
		if _, err := notify.Endpoint(string(plain), api); err != nil {
			bad("Server酱³", t.Name+": "+err.Error())
		} else {
			ok("Server酱³", t.Name+" ("+t.KeyHint+") 配置格式正确；用界面中的“测试推送”验证实际送达")
		}
	}
	if platform.AutostartSupported() {
		on, _ := platform.AutostartEnabled()
		ok("开机启动", fmt.Sprintf("%v", on))
	}
	return nil
}

func cmdBackup(args []string) error {
	fs := flag.NewFlagSet("backup", flag.ContinueOnError)
	dataDir := fs.String("data-dir", defaultDataDir(), "数据目录")
	out := fs.String("out", "", "输出文件（默认 data/backups/…）")
	if err := fs.Parse(args); err != nil {
		return err
	}
	st, err := store.Open(filepath.Join(*dataDir, "xmonitor.db"))
	if err != nil {
		return err
	}
	defer st.Close()
	dest := *out
	if dest == "" {
		dest = filepath.Join(*dataDir, "backups", "xmonitor-"+time.Now().Format("20060102-150405")+".db")
	}
	if err := st.Backup(context.Background(), dest); err != nil {
		return err
	}
	fmt.Println("备份完成:", dest)
	return nil
}

func cmdAutostart(args []string) error {
	if len(args) == 0 || (args[0] != "on" && args[0] != "off") {
		return errors.New("用法: xmonitor autostart on|off [--data-dir DIR]")
	}
	on := args[0] == "on"
	fs := flag.NewFlagSet("autostart", flag.ContinueOnError)
	dataDir := fs.String("data-dir", defaultDataDir(), "数据目录")
	if err := fs.Parse(args[1:]); err != nil {
		return err
	}
	exe, _ := os.Executable()
	abs, _ := filepath.Abs(*dataDir)
	if err := platform.SetAutostart(on, exe, []string{"run", "--data-dir", abs, "--background"}); err != nil {
		return err
	}
	fmt.Println("开机启动:", on)
	return nil
}

// runningFromTemp reports whether the executable sits in the system temp
// directory, which is where Explorer extracts a program double-clicked
// inside a zip file.
func runningFromTemp() bool {
	exe, err := os.Executable()
	if err != nil {
		return false
	}
	if r, err := filepath.EvalSymlinks(exe); err == nil {
		exe = r
	}
	tmp := os.TempDir()
	if r, err := filepath.EvalSymlinks(tmp); err == nil {
		tmp = r
	}
	rel, err := filepath.Rel(tmp, filepath.Dir(exe))
	return err == nil && rel != ".." && !strings.HasPrefix(rel, ".."+string(filepath.Separator)) && runtime.GOOS == "windows"
}
