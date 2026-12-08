//go:build !windows

package platform

import (
	"errors"
	"os/exec"
	"runtime"
	"syscall"
)

// LowerPriority renices the process so interactive work wins.
func LowerPriority(eco bool) string {
	if err := syscall.Setpriority(syscall.PRIO_PROCESS, 0, 10); err == nil {
		return "nice 10"
	}
	return ""
}

// AttachParentConsole is a no-op outside Windows.
func AttachParentConsole() {}

// AutostartSupported: on Linux use systemd (see README).
func AutostartSupported() bool { return false }

// AutostartEnabled is not managed here outside Windows.
func AutostartEnabled() (bool, string) { return false, "" }

// AutostartTargetMissing is always false outside Windows.
func AutostartTargetMissing() bool { return false }

// SetAutostart is not supported; use a systemd unit instead.
func SetAutostart(on bool, exe string, args []string) error {
	return errors.New("Linux 请使用 systemd 服务（见 README 中的示例单元文件）")
}

// OpenBrowser opens url with xdg-open / open.
func OpenBrowser(url string) error {
	name := "xdg-open"
	if runtime.GOOS == "darwin" {
		name = "open"
	}
	return exec.Command(name, url).Start()
}

// HideChild is a no-op outside Windows.
func HideChild(cmd *exec.Cmd) {}

// TraySupported is false: the service runs headless.
func TraySupported() bool { return false }

// RunTray is unavailable outside Windows.
func RunTray(title string, a TrayActions) {}

// QuitTray is a no-op.
func QuitTray() {}

// Describe returns a short platform note.
func Describe() string { return runtime.GOOS + "/" + runtime.GOARCH }
