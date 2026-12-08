package main

import (
	"fmt"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"sync"
	"time"
)

// rotatingLog is a tiny size-based rotating file writer with age pruning
// (bounded disk use: maxSize × keep, files older than maxAge removed).
type rotatingLog struct {
	mu      sync.Mutex
	dir     string
	name    string
	maxSize int64
	keep    int
	maxAge  time.Duration
	f       *os.File
	size    int64
}

func newRotatingLog(dir, name string, maxSize int64, keep int, maxAge time.Duration) (*rotatingLog, error) {
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return nil, err
	}
	l := &rotatingLog{dir: dir, name: name, maxSize: maxSize, keep: keep, maxAge: maxAge}
	if err := l.open(); err != nil {
		return nil, err
	}
	l.prune()
	return l, nil
}

func (l *rotatingLog) open() error {
	f, err := os.OpenFile(filepath.Join(l.dir, l.name), os.O_CREATE|os.O_WRONLY|os.O_APPEND, 0o600)
	if err != nil {
		return err
	}
	fi, _ := f.Stat()
	l.f, l.size = f, fi.Size()
	return nil
}

func (l *rotatingLog) Write(p []byte) (int, error) {
	l.mu.Lock()
	defer l.mu.Unlock()
	if l.size+int64(len(p)) > l.maxSize {
		l.f.Close()
		ts := time.Now().Format("20060102-150405")
		os.Rename(filepath.Join(l.dir, l.name), filepath.Join(l.dir, fmt.Sprintf("%s.%s", l.name, ts)))
		if err := l.open(); err != nil {
			return 0, err
		}
		l.prune()
	}
	n, err := l.f.Write(p)
	l.size += int64(n)
	return n, err
}

func (l *rotatingLog) prune() {
	entries, _ := os.ReadDir(l.dir)
	var old []string
	for _, e := range entries {
		if strings.HasPrefix(e.Name(), l.name+".") {
			old = append(old, e.Name())
		}
	}
	sort.Strings(old)
	for i, n := range old {
		p := filepath.Join(l.dir, n)
		fi, err := os.Stat(p)
		if len(old)-i > l.keep || (err == nil && time.Since(fi.ModTime()) > l.maxAge) {
			os.Remove(p)
		}
	}
}

func (l *rotatingLog) Close() error {
	l.mu.Lock()
	defer l.mu.Unlock()
	return l.f.Close()
}
