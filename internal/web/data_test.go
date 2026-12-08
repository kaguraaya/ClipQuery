package web

import (
	"os"
	"path/filepath"
	"runtime"
	"testing"
)

// The backup cleanup must never delete anything but our own backup files.
func TestRemoveBackupSafety(t *testing.T) {
	data := t.TempDir()
	bk := filepath.Join(data, "backups")
	os.MkdirAll(bk, 0o700)
	sqlite := []byte("SQLite format 3\x00rest-of-file")
	write := func(p string, b []byte) {
		if err := os.WriteFile(p, b, 0o600); err != nil {
			t.Fatal(err)
		}
	}
	good := "xmonitor-20260101-120000.db"
	write(filepath.Join(bk, good), sqlite)
	// Looks like a backup by name, but is not a SQLite file.
	fake := "xmonitor-20260101-120001.db"
	write(filepath.Join(bk, fake), []byte("my important notes"))
	// Unrelated files next to backups and in the data dir.
	write(filepath.Join(bk, "notes.txt"), []byte("x"))
	outside := filepath.Join(data, "xmonitor.db")
	write(outside, sqlite)
	s := &Server{DataDir: data}

	for _, name := range []string{"notes.txt", "../xmonitor.db", "..\\xmonitor.db", "xmonitor-20260101-120000.db/../../xmonitor.db", "", fake} {
		if err := s.removeBackup(name); err == nil {
			t.Fatalf("%q was deleted", name)
		}
	}
	if runtime.GOOS != "windows" {
		// A symlink with a backup-like name pointing at another file.
		link := "xmonitor-20260101-120002.db"
		if err := os.Symlink(outside, filepath.Join(bk, link)); err != nil {
			t.Fatal(err)
		}
		if err := s.removeBackup(link); err == nil {
			t.Fatal("symlink followed")
		}
	}
	if got := s.listBackups(); len(got) != 2 { // good + fake (fake is listed, never deletable)
		t.Fatalf("list: %+v", got)
	}
	if err := s.removeBackup(good); err != nil {
		t.Fatalf("own backup: %v", err)
	}
	for _, p := range []string{filepath.Join(bk, fake), filepath.Join(bk, "notes.txt"), outside} {
		if _, err := os.Stat(p); err != nil {
			t.Fatalf("%s must survive: %v", p, err)
		}
	}
	if _, err := os.Stat(filepath.Join(bk, good)); !os.IsNotExist(err) {
		t.Fatal("own backup not deleted")
	}
}

// A backups directory that is a symlink to elsewhere is refused entirely.
func TestBackupDirSymlinkRefused(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip()
	}
	data, elsewhere := t.TempDir(), t.TempDir()
	victim := filepath.Join(elsewhere, "xmonitor-20260101-120000.db")
	os.WriteFile(victim, []byte("SQLite format 3\x00"), 0o600)
	os.Symlink(elsewhere, filepath.Join(data, "backups"))
	s := &Server{DataDir: data}
	if len(s.listBackups()) != 0 {
		t.Fatal("listed through symlinked dir")
	}
	if err := s.removeBackup("xmonitor-20260101-120000.db"); err == nil {
		t.Fatal("deleted through symlinked dir")
	}
	if _, err := os.Stat(victim); err != nil {
		t.Fatal("victim deleted")
	}
}
