package store

import (
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"os"
	"path/filepath"
	"testing"
	"time"

	"fleet-board/internal/model"
)

var pngMagic = []byte{0x89, 'P', 'N', 'G', '\r', '\n', 0x1a, '\n'}

func pngData(size int, seed byte) []byte {
	if size < len(pngMagic) {
		size = len(pngMagic)
	}
	data := make([]byte, size)
	copy(data, pngMagic)
	for i := len(pngMagic); i < size; i++ {
		data[i] = seed + byte(i%251)
	}
	return data
}

func shaOf(data []byte) string {
	sum := sha256.Sum256(data)
	return hex.EncodeToString(sum[:])
}

func newMediaStore(t *testing.T, cfg MediaConfig) *Store {
	t.Helper()
	st, err := New(t.TempDir(), cfg)
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	return st
}

func mustSaveMedia(t *testing.T, st *Store, data []byte, name string) MediaSaveResult {
	t.Helper()
	result, err := st.SaveMedia(shaOf(data), name, data)
	if err != nil {
		t.Fatalf("SaveMedia: %v", err)
	}
	return result
}

func TestMediaSaveDeduplicatesAndSanitizesName(t *testing.T) {
	st := newMediaStore(t, MediaConfig{QuotaBytes: 1 << 20, MaxFileBytes: 5 << 20, EvictionPolicy: MediaPolicyEvict})
	data := pngData(512, 1)
	first := mustSaveMedia(t, st, data, `..\..\screenshot.png`)
	if first.Deduplicated || first.MIME != "image/png" || first.Bytes != int64(len(data)) {
		t.Fatalf("first save = %+v", first)
	}
	if first.Name != "screenshot.png" {
		t.Fatalf("sanitized name = %q", first.Name)
	}
	second := mustSaveMedia(t, st, data, "other.png")
	if !second.Deduplicated {
		t.Fatal("expected deduplicated upload")
	}
	stats := st.MediaStats()
	if stats.Bytes != int64(len(data)) || stats.Count != 1 {
		t.Fatalf("stats = %+v", stats)
	}
	if !st.HasMedia(shaOf(data)) {
		t.Fatal("expected stored media hash")
	}
	entry, blob, ok := st.MediaBlob(shaOf(data))
	if !ok || entry.MIME != "image/png" || len(blob) != len(data) {
		t.Fatalf("MediaBlob = %+v ok=%v", entry, ok)
	}
}

func TestMediaValidationAndDisabled(t *testing.T) {
	cfg := MediaConfig{QuotaBytes: 1 << 20, MaxFileBytes: 5 << 20, EvictionPolicy: MediaPolicyEvict}
	st := newMediaStore(t, cfg)
	data := pngData(64, 2)
	if _, err := st.SaveMedia(shaOf(data), "a.png", append([]byte("<svg>"), data...)); !errors.Is(err, ErrUnsupportedImage) {
		t.Fatalf("svg error = %v", err)
	}
	if _, err := st.SaveMedia(shaOf([]byte("x")), "a.png", data); !errors.Is(err, ErrSHA256Mismatch) {
		t.Fatalf("sha mismatch = %v", err)
	}
	disabled := newMediaStore(t, MediaConfig{QuotaBytes: 0, MaxFileBytes: 5 << 20, EvictionPolicy: MediaPolicyEvict})
	if _, err := disabled.SaveMedia(shaOf(data), "a.png", data); !errors.Is(err, ErrMediaDisabled) {
		t.Fatalf("disabled error = %v", err)
	}
}

func TestMediaQuotaRejectsWithoutEviction(t *testing.T) {
	st := newMediaStore(t, MediaConfig{QuotaBytes: 900, MaxFileBytes: 5 << 20, EvictionPolicy: MediaPolicyReject})
	a := pngData(500, 3)
	b := pngData(500, 4)
	mustSaveMedia(t, st, a, "a.png")
	if _, err := st.SaveMedia(shaOf(b), "b.png", b); !errors.Is(err, ErrMediaQuotaExceeded) {
		t.Fatalf("quota error = %v", err)
	}
	stats := st.MediaStats()
	if stats.QuotaRejectionsTotal != 1 {
		t.Fatalf("rejections = %d", stats.QuotaRejectionsTotal)
	}
	if st.HasMedia(shaOf(b)) {
		t.Fatal("rejected blob must not be stored")
	}
}

func TestMediaEvictsOrphansBeforeReferenced(t *testing.T) {
	st := newMediaStore(t, MediaConfig{QuotaBytes: 900, MaxFileBytes: 5 << 20, EvictionPolicy: MediaPolicyEvict})
	a := pngData(400, 5)
	b := pngData(400, 6)
	c := pngData(400, 7)
	mustSaveMedia(t, st, a, "a.png")
	mustSaveMedia(t, st, b, "b.png")
	detail := model.ItemDetail{
		SchemaVersion: 1, HostID: "workstation-a", UID: "uid", Number: 1, Version: 1,
		FetchedAtUTC: "2026-12-13T00:00:00Z",
		Media:        []model.MediaRef{{SHA256: shaOf(b), Name: "b.png", MIME: "image/png", Bytes: 400, Available: true}},
		References:   []model.Reference{}, Events: []model.ItemEvent{},
	}
	if _, err := st.SaveItemDetail(&detail); err != nil {
		t.Fatalf("SaveItemDetail: %v", err)
	}
	result := mustSaveMedia(t, st, c, "c.png")
	if result.EvictedCount != 1 {
		t.Fatalf("evicted = %d", result.EvictedCount)
	}
	if st.HasMedia(shaOf(a)) {
		t.Fatal("orphan A should be evicted first")
	}
	if !st.HasMedia(shaOf(b)) || !st.HasMedia(shaOf(c)) {
		t.Fatal("referenced B and new C must remain")
	}
	stats := st.MediaStats()
	if stats.EvictionsTotal != 1 || stats.EvictedBytesTotal != 400 {
		t.Fatalf("stats = %+v", stats)
	}
}

func TestMediaEvictsOldestReferenced(t *testing.T) {
	st := newMediaStore(t, MediaConfig{QuotaBytes: 900, MaxFileBytes: 5 << 20, EvictionPolicy: MediaPolicyEvict})
	base := time.Date(2026, 12, 13, 0, 0, 0, 0, time.UTC)
	st.SetClock(func() time.Time { return base })
	a := pngData(400, 8)
	mustSaveMedia(t, st, a, "a.png")
	st.SetClock(func() time.Time { return base.Add(time.Minute) })
	b := pngData(400, 9)
	mustSaveMedia(t, st, b, "b.png")
	detail := model.ItemDetail{
		SchemaVersion: 1, HostID: "workstation-a", UID: "uid", Number: 1, Version: 1,
		FetchedAtUTC: "2026-12-13T00:00:00Z",
		Media: []model.MediaRef{
			{SHA256: shaOf(a), Name: "a.png", MIME: "image/png", Bytes: 400, Available: true},
			{SHA256: shaOf(b), Name: "b.png", MIME: "image/png", Bytes: 400, Available: true},
		},
	}
	if _, err := st.SaveItemDetail(&detail); err != nil {
		t.Fatalf("SaveItemDetail: %v", err)
	}
	st.SetClock(func() time.Time { return base.Add(2 * time.Minute) })
	c := pngData(400, 10)
	result := mustSaveMedia(t, st, c, "c.png")
	if result.EvictedCount != 1 {
		t.Fatalf("evicted = %d", result.EvictedCount)
	}
	if st.HasMedia(shaOf(a)) {
		t.Fatal("oldest referenced A should be evicted")
	}
	if !st.HasMedia(shaOf(b)) || !st.HasMedia(shaOf(c)) {
		t.Fatal("newer referenced B and C must remain")
	}
}

func TestMediaStartupReconciliation(t *testing.T) {
	dir := t.TempDir()
	cfg := MediaConfig{QuotaBytes: 1 << 20, MaxFileBytes: 5 << 20, EvictionPolicy: MediaPolicyEvict}
	st, err := New(dir, cfg)
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	data := pngData(700, 11)
	mustSaveMedia(t, st, data, "a.png")
	if err := os.Remove(filepath.Join(dir, "media", "index.json")); err != nil {
		t.Fatalf("remove index: %v", err)
	}
	leftover := filepath.Join(dir, "media", "objects", "ab", ".tmp-leftover")
	if err := os.MkdirAll(filepath.Dir(leftover), 0o755); err != nil {
		t.Fatalf("mkdir: %v", err)
	}
	if err := os.WriteFile(leftover, []byte("junk"), 0o644); err != nil {
		t.Fatalf("write leftover: %v", err)
	}

	reopened, err := New(dir, cfg)
	if err != nil {
		t.Fatalf("reopen: %v", err)
	}
	stats := reopened.MediaStats()
	if stats.Count != 1 || stats.Bytes != int64(len(data)) {
		t.Fatalf("reconciled stats = %+v", stats)
	}
	if !reopened.HasMedia(shaOf(data)) {
		t.Fatal("media blob not adopted")
	}
	if _, err := os.Stat(leftover); !errors.Is(err, os.ErrNotExist) {
		t.Fatal("leftover .tmp file should be removed")
	}
}

func TestItemDetailPersistenceAndDeleteCleanup(t *testing.T) {
	st := newTestStore(t, time.Now().UTC())
	detail := model.ItemDetail{
		SchemaVersion: 1, HostID: "workstation-a", UID: "uid-1", Number: 26, Version: 14,
		FetchedAtUTC: "2026-12-13T00:00:00Z",
		References:   []model.Reference{}, Media: []model.MediaRef{}, Events: []model.ItemEvent{},
	}
	if _, err := st.SaveItemDetail(&detail); err != nil {
		t.Fatalf("SaveItemDetail: %v", err)
	}
	loaded, err := st.ItemDetail("workstation-a", 26)
	if err != nil || loaded.Version != 14 {
		t.Fatalf("ItemDetail = %+v err=%v", loaded, err)
	}
	versions, err := st.HostDetailVersions("workstation-a")
	if err != nil || versions["26"] != 14 {
		t.Fatalf("versions = %v err=%v", versions, err)
	}
	mustSaveHost(t, st, snapshot("workstation-a", time.Now().UTC().Format(time.RFC3339)))
	if err := st.DeleteHost("workstation-a"); err != nil {
		t.Fatalf("DeleteHost: %v", err)
	}
	if _, err := st.ItemDetail("workstation-a", 26); !errors.Is(err, ErrNotFound) {
		t.Fatalf("detail after delete = %v", err)
	}
	if _, err := os.Stat(filepath.Join(st.Dir(), "details", "workstation-a")); !errors.Is(err, os.ErrNotExist) {
		t.Fatal("details dir should be removed")
	}
}
