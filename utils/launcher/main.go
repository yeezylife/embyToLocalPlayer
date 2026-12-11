// embyToLocalPlayer.exe -- double-click launcher for the local page.
//
// Put this exe in the install directory (next to
// embyToLocalPlayer.py).  Clicking it starts the local service in
// the background if it is not already running, waits until the
// local selection page answers, then opens it in the default
// browser.  If the service is already up it just opens the page,
// so the exe doubles as a desktop shortcut to the library.
//
// Build (from any OS with Go installed):
//
//	GOOS=windows GOARCH=amd64 go build -ldflags "-H windowsgui" \
//	    -o embyToLocalPlayer.exe ./utils/launcher
package main

import (
	"fmt"
	"io"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"syscall"
	"time"
	"unsafe"
)

// Config file names in the same priority order configs.py uses.
var configNames = []string{
	"embyToLocalPlayer-Windows.ini",
	"embyToLocalPlayer.ini",
	"embyToLocalPlayer_config.ini",
}

var listenPortRe = regexp.MustCompile(
	`(?m)^[ \t]*listen_port[ \t]*=[ \t]*([0-9]{2,5})`)

func messageBox(text string) {
	user32 := syscall.NewLazyDLL("user32.dll")
	proc := user32.NewProc("MessageBoxW")
	title, _ := syscall.UTF16PtrFromString("embyToLocalPlayer")
	body, _ := syscall.UTF16PtrFromString(text)
	proc.Call(0, uintptr(unsafe.Pointer(body)),
		uintptr(unsafe.Pointer(title)), 0x40) // MB_ICONINFORMATION
}

func listenPort(dir string) int {
	for _, name := range configNames {
		raw, err := os.ReadFile(filepath.Join(dir, name))
		if err != nil {
			continue
		}
		if match := listenPortRe.FindSubmatch(raw); match != nil {
			if port, err := strconv.Atoi(string(match[1])); err == nil &&
				port > 0 && port < 65536 {
				return port
			}
		}
		return 58000 // config found, no listen_port override
	}
	return 58000
}

func pageUp(url string) bool {
	client := &http.Client{
		Timeout:   800 * time.Millisecond,
		Transport: &http.Transport{Proxy: nil},
	}
	resp, err := client.Get(url)
	if err != nil {
		return false
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return false
	}
	body, err := io.ReadAll(io.LimitReader(resp.Body, 4096))
	return err == nil &&
		strings.Contains(string(body), "<title>embyToLocalPlayer</title>")
}

func findPython(dir string) string {
	candidates := []string{
		filepath.Join(dir, "python_embed", "pythonw.exe"),
		filepath.Join(dir, "python_embed", "python.exe"),
	}
	for _, candidate := range candidates {
		if _, err := os.Stat(candidate); err == nil {
			return candidate
		}
	}
	for _, name := range []string{"pythonw.exe", "pyw.exe", "python.exe"} {
		if path, err := exec.LookPath(name); err == nil &&
			!strings.Contains(strings.ToLower(path), "windowsapps") {
			return path
		}
	}
	return ""
}

func startService(dir string) (<-chan error, error) {
	python := findPython(dir)
	if python == "" {
		return nil, fmt.Errorf("找不到 Python。请先安装 Python，或把 " +
			"python_embed 文件夹放在本程序旁边。")
	}
	cmd := exec.Command(python, filepath.Join(dir, "embyToLocalPlayer.py"))
	cmd.Dir = dir
	// Detached and windowless: the service keeps running after this
	// launcher exits, with no console window left behind.
	cmd.SysProcAttr = &syscall.SysProcAttr{
		HideWindow:    true,
		CreationFlags: 0x00000008 | 0x00000200, // DETACHED | NEW_GROUP
	}
	if err := cmd.Start(); err != nil {
		return nil, err
	}
	done := make(chan error, 1)
	go func() { done <- cmd.Wait() }()
	return done, nil
}

func openBrowser(url string) {
	cmd := exec.Command("rundll32", "url.dll,FileProtocolHandler", url)
	cmd.SysProcAttr = &syscall.SysProcAttr{HideWindow: true}
	if err := cmd.Start(); err != nil {
		fallback := exec.Command("cmd", "/c", "start", "", url)
		fallback.SysProcAttr = &syscall.SysProcAttr{HideWindow: true}
		_ = fallback.Start()
	}
}

func main() {
	exe, err := os.Executable()
	if err != nil {
		messageBox("无法确定程序所在目录。")
		return
	}
	dir := filepath.Dir(exe)
	if _, err := os.Stat(filepath.Join(dir, "embyToLocalPlayer.py")); err != nil {
		messageBox("请把 embyToLocalPlayer.exe 放在软件安装目录里" +
			"（和 embyToLocalPlayer.py 同一个文件夹）再打开。")
		return
	}
	url := fmt.Sprintf("http://127.0.0.1:%d/local", listenPort(dir))
	if pageUp(url) {
		openBrowser(url)
		return
	}
	done, err := startService(dir)
	if err != nil {
		messageBox(err.Error())
		return
	}
	deadline := time.Now().Add(25 * time.Second)
	for time.Now().Before(deadline) {
		if pageUp(url) {
			openBrowser(url)
			return
		}
		select {
		case <-done:
			// Service died during startup: report now instead of
			// making the user wait out the full timeout.  One last
			// probe in case it came up and handed off.
			if pageUp(url) {
				openBrowser(url)
				return
			}
			messageBox(strings.Join([]string{
				"本地服务启动失败（进程已退出）。",
				"可以先用 embyToLocalPlayer_debug.bat 菜单 1 在控制台里",
				"启动一次，看窗口里报什么错。",
			}, "\n"))
			return
		case <-time.After(300 * time.Millisecond):
		}
	}
	messageBox(strings.Join([]string{
		"本地服务启动超时。",
		"可以先用 embyToLocalPlayer_debug.bat 菜单 1 在控制台里",
		"启动一次，看窗口里报什么错。",
	}, "\n"))
}
