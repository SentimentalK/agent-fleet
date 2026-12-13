package store

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path"
	"path/filepath"
	"sort"
	"strings"
	"time"

	"fleet-board/internal/model"
)

const (
	defaultMediaQuotaBytes   = int64(512 << 20)
	defaultMediaMaxFileBytes = int64(5 << 20)
	minMediaMaxFileBytes     = int64(64 << 10)
	maxMediaMaxFileBytes     = int64(20 << 20)
	mediaWatermarkPercent    = int64(85)

	// MediaPolicyEvict evicts old blobs to make room; MediaPolicyReject
	// returns 507 instead.
	MediaPolicyEvict  = "evict"
	MediaPolicyReject = "reject"
)

// MediaConfig bounds the content-addressed screenshot store.
type MediaConfig struct {
	QuotaBytes     int64
	MaxFileBytes   int64
	EvictionPolicy string
}

// DefaultMediaConfig returns the blueprint defaults.
func DefaultMediaConfig() MediaConfig {
	return MediaConfig{QuotaBytes: defaultMediaQuotaBytes, MaxFileBytes: defaultMediaMaxFileBytes, EvictionPolicy: MediaPolicyEvict}
}

func (c MediaConfig) normalized() MediaConfig {
	if c.QuotaBytes < 0 {
		c.QuotaBytes = 0
	}
	if c.MaxFileBytes <= 0 {
		c.MaxFileBytes = defaultMediaMaxFileBytes
	}
	if c.MaxFileBytes < minMediaMaxFileBytes {
		c.MaxFileBytes = minMediaMaxFileBytes
	}
	if c.MaxFileBytes > maxMediaMaxFileBytes {
		c.MaxFileBytes = maxMediaMaxFileBytes
	}
	if c.EvictionPolicy != MediaPolicyReject {
		c.EvictionPolicy = MediaPolicyEvict
	}
	return c
}

// ErrMediaDisabled means FLEET_MEDIA_QUOTA_BYTES=0.
var ErrMediaDisabled = errors.New("media storage disabled")

// ErrMediaQuotaExceeded means the upload cannot fit the configured quota.
var ErrMediaQuotaExceeded = errors.New("media quota exceeded")

// ErrUnsupportedImage means the bytes are not PNG/JPEG/WebP/GIF.
var ErrUnsupportedImage = errors.New("unsupported image format")

// ErrMediaTooLarge means a single upload exceeds MaxFileBytes.
var ErrMediaTooLarge = errors.New("media file too large")

// ErrSHA256Mismatch means the declared digest does not match the body.
var ErrSHA256Mismatch = errors.New("sha256 mismatch")

type mediaEntry struct {
	Ext       string `json:"ext"`
	MIME      string `json:"mime"`
	Bytes     int64  `json:"bytes"`
	Name      string `json:"name"`
	CreatedAt string `json:"created_at"`
}

type mediaIndex struct {
	Version int                   `json:"version"`
	Entries map[string]mediaEntry `json:"entries"`
}

type mediaState struct {
	index           mediaIndex
	bytes           int64
	count           int
	evictions       int64
	evictedBytes    int64
	quotaRejections int64
}

// MediaStats is the snapshot exposed by /api/status and /metrics.
type MediaStats struct {
	Bytes                int64
	Count                int
	QuotaBytes           int64
	UsageRatio           float64
	EvictionPolicy       string
	EvictionsTotal       int64
	EvictedBytesTotal    int64
	QuotaRejectionsTotal int64
}

// MediaSaveResult describes one accepted upload.
type MediaSaveResult struct {
	SHA256       string
	MIME         string
	Bytes        int64
	Name         string
	Deduplicated bool
	EvictedCount int
	Stats        MediaStats
}

// MediaConfig returns the normalized media configuration.
func (s *Store) MediaConfig() MediaConfig { return s.mediaCfg }

func (s *Store) mediaIndexPath() string { return filepath.Join(s.dir, "media", "index.json") }

func (s *Store) mediaObjectPath(sha, ext string) string {
	return filepath.Join(s.dir, "media", "objects", sha[:2], sha+"."+ext)
}

func mimeForExt(ext string) string {
	switch ext {
	case "png":
		return "image/png"
	case "jpg", "jpeg":
		return "image/jpeg"
	case "webp":
		return "image/webp"
	case "gif":
		return "image/gif"
	}
	return ""
}

func extForMIME(mime string) string {
	switch mime {
	case "image/png":
		return "png"
	case "image/jpeg":
		return "jpg"
	case "image/webp":
		return "webp"
	case "image/gif":
		return "gif"
	}
	return ""
}

// DetectImage sniffs image bytes, ignoring any client-supplied Content-Type.
func DetectImage(data []byte) (mime, ext string, ok bool) {
	switch {
	case len(data) >= 8 && bytes.Equal(data[:8], []byte{0x89, 'P', 'N', 'G', '\r', '\n', 0x1a, '\n'}):
		return "image/png", "png", true
	case len(data) >= 3 && data[0] == 0xff && data[1] == 0xd8 && data[2] == 0xff:
		return "image/jpeg", "jpg", true
	case len(data) >= 12 && string(data[0:4]) == "RIFF" && string(data[8:12]) == "WEBP":
		return "image/webp", "webp", true
	case len(data) >= 6 && (string(data[:6]) == "GIF87a" || string(data[:6]) == "GIF89a"):
		return "image/gif", "gif", true
	}
	return "", "", false
}

// SanitizeMediaName reduces a client filename to a safe basename.
func SanitizeMediaName(raw string) string {
	raw = strings.TrimSpace(raw)
	if raw == "" {
		return ""
	}
	raw = path.Base(strings.ReplaceAll(raw, "\\", "/"))
	clean := strings.Map(func(r rune) rune {
		if r < 0x20 || r == 0x7f || r == '"' || r == ';' {
			return -1
		}
		return r
	}, raw)
	clean = strings.Trim(clean, ". ")
	if len(clean) > 120 {
		ext := filepath.Ext(clean)
		if len(ext) > 16 {
			ext = ""
		}
		keep := 120 - len(ext)
		if keep < 1 {
			keep = 120
			ext = ""
		}
		clean = strings.TrimRight(clean[:keep], ". ") + ext
	}
	if clean == "" || clean == "." || clean == ".." {
		return ""
	}
	return clean
}

func (s *Store) reconcileMediaLocked() error {
	idx := mediaIndex{Version: 1, Entries: map[string]mediaEntry{}}
	if data, err := os.ReadFile(s.mediaIndexPath()); err == nil {
		var loaded mediaIndex
		if json.Unmarshal(data, &loaded) == nil && loaded.Entries != nil {
			idx = loaded
		}
	} else if !errors.Is(err, os.ErrNotExist) {
		return err
	}
	if idx.Version != 1 {
		idx.Version = 1
	}
	if idx.Entries == nil {
		idx.Entries = map[string]mediaEntry{}
	}

	type foundBlob struct {
		ext   string
		path  string
		size  int64
		mtime time.Time
	}
	found := map[string]foundBlob{}
	root := filepath.Join(s.dir, "media", "objects")
	walkErr := filepath.WalkDir(root, func(p string, d os.DirEntry, err error) error {
		if err != nil {
			return nil
		}
		if d.IsDir() {
			return nil
		}
		base := d.Name()
		if strings.Contains(base, ".tmp-") {
			_ = os.Remove(p)
			return nil
		}
		parent := filepath.Base(filepath.Dir(p))
		if len(parent) != 2 {
			return nil
		}
		ext := strings.TrimPrefix(filepath.Ext(base), ".")
		sha := strings.TrimSuffix(base, "."+ext)
		if !model.ValidSHA256(sha) || sha[:2] != parent || mimeForExt(ext) == "" {
			return nil
		}
		info, statErr := d.Info()
		if statErr != nil || !info.Mode().IsRegular() {
			return nil
		}
		found[sha] = foundBlob{ext: ext, path: p, size: info.Size(), mtime: info.ModTime().UTC()}
		return nil
	})
	if walkErr != nil && !errors.Is(walkErr, os.ErrNotExist) {
		return walkErr
	}

	for sha, blob := range found {
		entry, ok := idx.Entries[sha]
		if !ok {
			entry = mediaEntry{Name: sha + "." + blob.ext}
		}
		entry.Ext = blob.ext
		entry.MIME = mimeForExt(blob.ext)
		entry.Bytes = blob.size
		if entry.CreatedAt == "" {
			entry.CreatedAt = blob.mtime.Format(time.RFC3339)
		}
		if entry.Name == "" {
			entry.Name = sha + "." + blob.ext
		}
		idx.Entries[sha] = entry
	}
	for sha := range idx.Entries {
		if _, ok := found[sha]; !ok {
			delete(idx.Entries, sha)
		}
	}

	s.media.index = idx
	s.recomputeMediaLocked()
	return s.persistMediaIndexLocked()
}

func (s *Store) recomputeMediaLocked() {
	var total int64
	for _, entry := range s.media.index.Entries {
		total += entry.Bytes
	}
	s.media.bytes = total
	s.media.count = len(s.media.index.Entries)
}

func (s *Store) persistMediaIndexLocked() error {
	data, err := json.Marshal(s.media.index)
	if err != nil {
		return err
	}
	if err := os.MkdirAll(filepath.Join(s.dir, "media"), 0o755); err != nil {
		return err
	}
	return writeFileAtomic(s.mediaIndexPath(), data)
}

// MediaStats returns a consistent snapshot of quota usage and counters.
func (s *Store) MediaStats() MediaStats {
	s.mu.RLock()
	defer s.mu.RUnlock()
	return s.mediaStatsLocked()
}

func (s *Store) mediaStatsLocked() MediaStats {
	ratio := 0.0
	if s.mediaCfg.QuotaBytes > 0 {
		ratio = float64(s.media.bytes) / float64(s.mediaCfg.QuotaBytes)
	}
	return MediaStats{
		Bytes:                s.media.bytes,
		Count:                s.media.count,
		QuotaBytes:           s.mediaCfg.QuotaBytes,
		UsageRatio:           ratio,
		EvictionPolicy:       s.mediaCfg.EvictionPolicy,
		EvictionsTotal:       s.media.evictions,
		EvictedBytesTotal:    s.media.evictedBytes,
		QuotaRejectionsTotal: s.media.quotaRejections,
	}
}

// HasMedia reports whether sha is present in the live media index.
func (s *Store) HasMedia(sha string) bool {
	if !model.ValidSHA256(sha) {
		return false
	}
	s.mu.RLock()
	defer s.mu.RUnlock()
	_, ok := s.media.index.Entries[sha]
	return ok
}

// MediaMissing returns the subset of hashes not present in the index.
func (s *Store) MediaMissing(hashes []string) []string {
	s.mu.RLock()
	defer s.mu.RUnlock()
	missing := make([]string, 0, len(hashes))
	for _, sha := range hashes {
		if _, ok := s.media.index.Entries[sha]; !ok {
			missing = append(missing, sha)
		}
	}
	return missing
}

// MediaBlob returns the entry and bytes for one stored image.
func (s *Store) MediaBlob(sha string) (mediaEntry, []byte, bool) {
	if !model.ValidSHA256(sha) {
		return mediaEntry{}, nil, false
	}
	s.mu.RLock()
	entry, ok := s.media.index.Entries[sha]
	s.mu.RUnlock()
	if !ok {
		return mediaEntry{}, nil, false
	}
	data, err := os.ReadFile(s.mediaObjectPath(sha, entry.Ext))
	if err != nil {
		return mediaEntry{}, nil, false
	}
	return entry, data, true
}

// SaveMedia validates magic bytes and the declared digest, then stores the
// blob at its content-addressed path, evicting old blobs if configured.
func (s *Store) SaveMedia(sha, name string, data []byte) (MediaSaveResult, error) {
	if !model.ValidSHA256(sha) {
		return MediaSaveResult{}, fmt.Errorf("invalid sha256")
	}
	mime, ext, ok := DetectImage(data)
	if !ok {
		return MediaSaveResult{}, ErrUnsupportedImage
	}
	sum := sha256.Sum256(data)
	if hex.EncodeToString(sum[:]) != sha {
		return MediaSaveResult{}, ErrSHA256Mismatch
	}
	if int64(len(data)) > s.mediaCfg.MaxFileBytes {
		return MediaSaveResult{}, ErrMediaTooLarge
	}
	name = SanitizeMediaName(name)

	s.mu.Lock()
	defer s.mu.Unlock()
	if s.mediaCfg.QuotaBytes == 0 {
		return MediaSaveResult{}, ErrMediaDisabled
	}
	if entry, exists := s.media.index.Entries[sha]; exists {
		return MediaSaveResult{SHA256: sha, MIME: entry.MIME, Bytes: entry.Bytes, Name: entry.Name, Deduplicated: true, Stats: s.mediaStatsLocked()}, nil
	}
	incoming := int64(len(data))
	if incoming > s.mediaCfg.QuotaBytes {
		s.media.quotaRejections++
		return MediaSaveResult{}, ErrMediaQuotaExceeded
	}
	evicted := 0
	if s.media.bytes+incoming > s.mediaCfg.QuotaBytes {
		if s.mediaCfg.EvictionPolicy == MediaPolicyReject {
			s.media.quotaRejections++
			return MediaSaveResult{}, ErrMediaQuotaExceeded
		}
		evicted = s.evictLocked(incoming)
	}
	if s.media.bytes+incoming > s.mediaCfg.QuotaBytes {
		s.media.quotaRejections++
		return MediaSaveResult{}, ErrMediaQuotaExceeded
	}

	path := s.mediaObjectPath(sha, ext)
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		return MediaSaveResult{}, err
	}
	if err := writeMediaBlob(path, data); err != nil {
		return MediaSaveResult{}, err
	}
	if name == "" {
		name = sha + "." + ext
	}
	entry := mediaEntry{
		Ext:       ext,
		MIME:      mime,
		Bytes:     incoming,
		Name:      name,
		CreatedAt: s.now().UTC().Format(time.RFC3339),
	}
	s.media.index.Entries[sha] = entry
	s.media.bytes += incoming
	s.media.count = len(s.media.index.Entries)
	if err := s.persistMediaIndexLocked(); err != nil {
		return MediaSaveResult{}, err
	}
	return MediaSaveResult{
		SHA256:       sha,
		MIME:         mime,
		Bytes:        incoming,
		Name:         name,
		EvictedCount: evicted,
		Stats:        s.mediaStatsLocked(),
	}, nil
}

type evictionCandidate struct {
	sha        string
	createdAt  time.Time
	referenced bool
}

func (s *Store) evictLocked(incoming int64) int {
	target := s.mediaCfg.QuotaBytes - incoming
	watermark := s.mediaCfg.QuotaBytes * mediaWatermarkPercent / 100
	if watermark < target {
		target = watermark
	}
	if target < 0 {
		target = 0
	}
	if s.media.bytes <= target {
		return 0
	}
	referenced := s.referencedHashesLocked()
	candidates := make([]evictionCandidate, 0, len(s.media.index.Entries))
	for sha, entry := range s.media.index.Entries {
		created, err := time.Parse(time.RFC3339, entry.CreatedAt)
		if err != nil {
			created = time.Time{}
		}
		candidates = append(candidates, evictionCandidate{sha: sha, createdAt: created, referenced: referenced[sha]})
	}
	sort.Slice(candidates, func(i, j int) bool {
		if candidates[i].referenced != candidates[j].referenced {
			return !candidates[i].referenced
		}
		if !candidates[i].createdAt.Equal(candidates[j].createdAt) {
			return candidates[i].createdAt.Before(candidates[j].createdAt)
		}
		return candidates[i].sha < candidates[j].sha
	})
	evicted := 0
	for _, candidate := range candidates {
		if s.media.bytes <= target {
			break
		}
		entry := s.media.index.Entries[candidate.sha]
		_ = os.Remove(s.mediaObjectPath(candidate.sha, entry.Ext))
		delete(s.media.index.Entries, candidate.sha)
		s.media.bytes -= entry.Bytes
		s.media.evictions++
		s.media.evictedBytes += entry.Bytes
		evicted++
	}
	s.media.count = len(s.media.index.Entries)
	return evicted
}

func (s *Store) referencedHashesLocked() map[string]bool {
	out := map[string]bool{}
	root := filepath.Join(s.dir, "details")
	hosts, err := os.ReadDir(root)
	if err != nil {
		return out
	}
	for _, host := range hosts {
		if !host.IsDir() {
			continue
		}
		files, err := os.ReadDir(filepath.Join(root, host.Name()))
		if err != nil {
			continue
		}
		for _, file := range files {
			if file.IsDir() || !strings.HasSuffix(file.Name(), ".json") {
				continue
			}
			data, err := readLimited(filepath.Join(root, host.Name(), file.Name()), maxDetailFileBytes)
			if err != nil {
				continue
			}
			var detail model.ItemDetail
			if json.Unmarshal(data, &detail) != nil {
				continue
			}
			collectMediaHashes(&detail, out)
		}
	}
	return out
}

func collectMediaHashes(detail *model.ItemDetail, out map[string]bool) {
	add := func(refs []model.MediaRef) {
		for _, ref := range refs {
			if model.ValidSHA256(ref.SHA256) {
				out[ref.SHA256] = true
			}
		}
	}
	add(detail.Media)
	if detail.DeliveryReport != nil {
		add(detail.DeliveryReport.Images)
	}
	for _, ev := range detail.Events {
		add(ev.Images)
	}
}

func writeMediaBlob(path string, data []byte) error {
	dir := filepath.Dir(path)
	f, err := os.CreateTemp(dir, ".tmp-*")
	if err != nil {
		return err
	}
	tmp := f.Name()
	cleanup := func() {
		_ = f.Close()
		_ = os.Remove(tmp)
	}
	if err := f.Chmod(0o644); err != nil {
		cleanup()
		return err
	}
	if _, err := f.Write(data); err != nil {
		cleanup()
		return err
	}
	if err := f.Sync(); err != nil {
		cleanup()
		return err
	}
	if err := f.Close(); err != nil {
		_ = os.Remove(tmp)
		return err
	}
	if err := os.Rename(tmp, path); err != nil {
		_ = os.Remove(tmp)
		return err
	}
	return nil
}
