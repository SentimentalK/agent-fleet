// Package store persists schema-v1 snapshots as one atomic JSON file per host
// and per ISO week, then merges hosts into the read-only board response.
package store

import (
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"

	"fleet-board/internal/model"
)

// ErrNotFound is returned when a host or week does not exist on disk.
var ErrNotFound = errors.New("not found")

const (
	maxHostFileBytes   = 8 << 20
	maxRadarFileBytes  = 4 << 20
	maxDetailFileBytes = 1 << 20
)

// Store is safe for concurrent use.
type Store struct {
	dir      string
	mu       sync.RWMutex
	now      func() time.Time
	mediaCfg MediaConfig
	media    mediaState
}

// New creates the data root plus hosts/, radar/, details/ and media/
// subdirectories, then reconciles the media index with the blobs on disk.
func New(dir string, mediaCfg MediaConfig) (*Store, error) {
	if strings.TrimSpace(dir) == "" {
		return nil, fmt.Errorf("data dir is required")
	}
	for _, sub := range []string{"hosts", "radar", "details", filepath.Join("media", "objects")} {
		if err := os.MkdirAll(filepath.Join(dir, sub), 0o755); err != nil {
			return nil, fmt.Errorf("create %s dir: %w", sub, err)
		}
	}
	s := &Store{dir: dir, now: time.Now, mediaCfg: mediaCfg.normalized()}
	s.media.index = mediaIndex{Version: 1, Entries: map[string]mediaEntry{}}
	if err := s.reconcileMediaLocked(); err != nil {
		return nil, fmt.Errorf("reconcile media index: %w", err)
	}
	return s, nil
}

// Dir returns the configured data root.
func (s *Store) Dir() string { return s.dir }

// SetClock is used by tests to make online/offline boundaries deterministic.
func (s *Store) SetClock(fn func() time.Time) {
	if fn != nil {
		s.now = fn
	}
}

func (s *Store) hostPath(hostID string) (string, error) {
	if !model.ValidHostID(hostID) {
		return "", fmt.Errorf("invalid host_id")
	}
	return filepath.Join(s.dir, "hosts", hostID+".json"), nil
}

func (s *Store) radarPath(week string) (string, error) {
	if !model.ValidWeek(week) {
		return "", fmt.Errorf("invalid week")
	}
	return filepath.Join(s.dir, "radar", week+".json"), nil
}

// SaveHost validates and atomically replaces hosts/<host_id>.json.
func (s *Store) SaveHost(snap *model.HostSnapshot) (int, error) {
	if err := model.ValidateSnapshot(snap); err != nil {
		return 0, err
	}
	model.NormalizeSnapshot(snap)
	path, err := s.hostPath(snap.HostID)
	if err != nil {
		return 0, err
	}
	data, err := json.Marshal(snap)
	if err != nil {
		return 0, err
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	if err := writeFileAtomic(path, data); err != nil {
		return 0, err
	}
	return len(data), nil
}

// DeleteHost removes a host snapshot and its per-item detail directory.
// ErrNotFound means neither existed.
func (s *Store) DeleteHost(hostID string) error {
	path, err := s.hostPath(hostID)
	if err != nil {
		return err
	}
	detailsDir, err := s.detailsDir(hostID)
	if err != nil {
		return err
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	removed := false
	if err := os.Remove(path); err != nil {
		if !errors.Is(err, os.ErrNotExist) {
			return err
		}
	} else {
		removed = true
	}
	if _, err := os.Stat(detailsDir); err == nil {
		removed = true
	}
	if err := os.RemoveAll(detailsDir); err != nil {
		return err
	}
	if !removed {
		return ErrNotFound
	}
	return nil
}

// LoadHost reads one host snapshot by id.
func (s *Store) LoadHost(hostID string) (*model.HostSnapshot, error) {
	path, err := s.hostPath(hostID)
	if err != nil {
		return nil, err
	}
	s.mu.RLock()
	defer s.mu.RUnlock()
	data, err := readLimited(path, maxHostFileBytes)
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			return nil, ErrNotFound
		}
		return nil, err
	}
	var snap model.HostSnapshot
	if err := json.Unmarshal(data, &snap); err != nil {
		return nil, fmt.Errorf("decode host %s: %w", hostID, err)
	}
	if snap.HostID != hostID {
		return nil, fmt.Errorf("host snapshot id mismatch")
	}
	return &snap, nil
}

func (s *Store) detailsDir(hostID string) (string, error) {
	if !model.ValidHostID(hostID) {
		return "", fmt.Errorf("invalid host_id")
	}
	return filepath.Join(s.dir, "details", hostID), nil
}

func (s *Store) detailPath(hostID string, number int) (string, error) {
	if number < 1 || number > 9999999999 {
		return "", fmt.Errorf("invalid item number")
	}
	dir, err := s.detailsDir(hostID)
	if err != nil {
		return "", err
	}
	return filepath.Join(dir, strconv.Itoa(number)+".json"), nil
}

// SaveItemDetail validates and atomically replaces one detail file.
func (s *Store) SaveItemDetail(d *model.ItemDetail) (int, error) {
	if err := model.ValidateItemDetail(d); err != nil {
		return 0, err
	}
	model.NormalizeItemDetail(d)
	path, err := s.detailPath(d.HostID, d.Number)
	if err != nil {
		return 0, err
	}
	data, err := json.Marshal(d)
	if err != nil {
		return 0, err
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		return 0, err
	}
	if err := writeFileAtomic(path, data); err != nil {
		return 0, err
	}
	return len(data), nil
}

// ItemDetail reads one stored detail file. ErrNotFound means it is absent.
func (s *Store) ItemDetail(hostID string, number int) (*model.ItemDetail, error) {
	path, err := s.detailPath(hostID, number)
	if err != nil {
		return nil, err
	}
	s.mu.RLock()
	defer s.mu.RUnlock()
	data, err := readLimited(path, maxDetailFileBytes)
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			return nil, ErrNotFound
		}
		return nil, err
	}
	var d model.ItemDetail
	if err := json.Unmarshal(data, &d); err != nil {
		return nil, fmt.Errorf("decode detail %s/%d: %w", hostID, number, err)
	}
	if d.HostID != hostID || d.Number != number {
		return nil, fmt.Errorf("detail identity mismatch")
	}
	return &d, nil
}

// HostDetailVersions lists the stored detail version of every item on a host.
func (s *Store) HostDetailVersions(hostID string) (map[string]int, error) {
	dir, err := s.detailsDir(hostID)
	if err != nil {
		return nil, err
	}
	s.mu.RLock()
	defer s.mu.RUnlock()
	return s.detailVersionsLocked(dir)
}

func (s *Store) detailVersionsLocked(dir string) (map[string]int, error) {
	out := map[string]int{}
	entries, err := os.ReadDir(dir)
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			return out, nil
		}
		return nil, err
	}
	for _, e := range entries {
		if e.IsDir() || !strings.HasSuffix(e.Name(), ".json") {
			continue
		}
		var d model.ItemDetail
		data, err := readLimited(filepath.Join(dir, e.Name()), maxDetailFileBytes)
		if err != nil || json.Unmarshal(data, &d) != nil {
			continue
		}
		if model.ValidHostID(d.HostID) && d.Number > 0 {
			out[strconv.Itoa(d.Number)] = d.Version
		}
	}
	return out, nil
}

// SaveRadar validates and atomically replaces radar/<week>.json.
func (s *Store) SaveRadar(r *model.Radar) (int, error) {
	if err := model.ValidateRadar(r); err != nil {
		return 0, err
	}
	model.NormalizeRadar(r)
	path, err := s.radarPath(r.Week)
	if err != nil {
		return 0, err
	}
	data, err := json.Marshal(r)
	if err != nil {
		return 0, err
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	if err := writeFileAtomic(path, data); err != nil {
		return 0, err
	}
	return len(data), nil
}

// LoadHosts reads every valid host snapshot, sorted by host_id. Invalid files
// are skipped rather than failing the whole board.
func (s *Store) LoadHosts() ([]*model.HostSnapshot, error) {
	s.mu.RLock()
	defer s.mu.RUnlock()
	return s.loadHostsLocked()
}

func (s *Store) loadHostsLocked() ([]*model.HostSnapshot, error) {
	entries, err := os.ReadDir(filepath.Join(s.dir, "hosts"))
	if err != nil {
		return nil, fmt.Errorf("read hosts dir: %w", err)
	}
	out := make([]*model.HostSnapshot, 0, len(entries))
	for _, e := range entries {
		name := e.Name()
		if e.IsDir() || !strings.HasSuffix(name, ".json") {
			continue
		}
		hostID := strings.TrimSuffix(name, ".json")
		if !model.ValidHostID(hostID) {
			continue
		}
		data, err := readLimited(filepath.Join(s.dir, "hosts", name), maxHostFileBytes)
		if err != nil {
			continue
		}
		var snap model.HostSnapshot
		if err := json.Unmarshal(data, &snap); err != nil {
			continue
		}
		if snap.HostID != hostID || model.ValidateSnapshot(&snap) != nil {
			continue
		}
		out = append(out, &snap)
	}
	sort.Slice(out, func(i, j int) bool { return out[i].HostID < out[j].HostID })
	return out, nil
}

// Board merges all valid host snapshots and derives live state at read time.
func (s *Store) Board(offlineThreshold time.Duration) (*model.Board, error) {
	s.mu.RLock()
	defer s.mu.RUnlock()
	snaps, err := s.loadHostsLocked()
	if err != nil {
		return nil, err
	}
	now := s.now().UTC()
	thresholdSeconds := int(offlineThreshold / time.Second)
	board := &model.Board{
		SchemaVersion:           model.SchemaVersion,
		GeneratedAtUTC:          now.Format(time.RFC3339),
		OfflineThresholdSeconds: thresholdSeconds,
		Hosts:                   []model.HostStatus{},
		Items:                   []model.BoardItem{},
		Projects:                []string{},
	}
	projects := map[string]bool{}
	for _, snap := range snaps {
		synced, err := time.Parse(time.RFC3339, snap.SyncedAtUTC)
		if err != nil {
			continue
		}
		age := int(now.Sub(synced).Seconds())
		if age < 0 {
			age = 0
		}
		online := age <= thresholdSeconds
		label := snap.HostLabel
		if label == "" {
			label = snap.HostID
		}
		counts := model.RecomputeCounts(snap.Items)
		state := "offline"
		if online {
			state = "online"
		}
		board.Hosts = append(board.Hosts, model.HostStatus{
			HostID:              snap.HostID,
			HostLabel:           label,
			BotName:             snap.BotName,
			SyncedAtUTC:         snap.SyncedAtUTC,
			SyncIntervalSeconds: snap.SyncIntervalSeconds,
			AgeSeconds:          age,
			OnlineState:         state,
			ActiveWorkersTotal:  snap.ActiveWorkersTotal,
			Counts:              counts,
		})
		for _, it := range snap.Items {
			it := it
			for _, p := range it.Projects {
				projects[p] = true
			}
			board.Counts.Add(it.Status)
			board.Items = append(board.Items, model.BoardItem{
				CardKey:                snap.HostID + ":" + it.UID,
				HostID:                 snap.HostID,
				HostLabel:              label,
				HostOnlineState:        state,
				HostSyncedAtUTC:        snap.SyncedAtUTC,
				EffectiveActivityState: effectiveActivity(online, it.LiveActivity.IsWorking),
				Item:                   it,
			})
		}
	}
	sort.SliceStable(board.Hosts, func(i, j int) bool {
		if board.Hosts[i].OnlineState != board.Hosts[j].OnlineState {
			return board.Hosts[i].OnlineState == "online"
		}
		return board.Hosts[i].HostID < board.Hosts[j].HostID
	})
	sort.SliceStable(board.Items, func(i, j int) bool {
		a, b := board.Items[i], board.Items[j]
		at, bt := itemTime(a.LastActivityAt), itemTime(b.LastActivityAt)
		if !at.Equal(bt) {
			return at.After(bt)
		}
		if a.HostID != b.HostID {
			return a.HostID < b.HostID
		}
		return a.Number > b.Number
	})
	for p := range projects {
		board.Projects = append(board.Projects, p)
	}
	sort.Strings(board.Projects)
	return board, nil
}

func effectiveActivity(online, working bool) string {
	switch {
	case online && working:
		return "working"
	case online && !working:
		return "idle"
	case !online && working:
		return "stale_working"
	default:
		return "host_offline"
	}
}

func itemTime(v *string) time.Time {
	if v == nil || *v == "" {
		return time.Time{}
	}
	t, err := time.Parse(time.RFC3339, *v)
	if err != nil {
		return time.Time{}
	}
	return t
}

// LatestWeek returns the lexicographically greatest valid radar week.
func (s *Store) LatestWeek() (string, error) {
	s.mu.RLock()
	defer s.mu.RUnlock()
	return s.latestWeekLocked()
}

func (s *Store) latestWeekLocked() (string, error) {
	entries, err := os.ReadDir(filepath.Join(s.dir, "radar"))
	if err != nil {
		return "", fmt.Errorf("read radar dir: %w", err)
	}
	latest := ""
	for _, e := range entries {
		if e.IsDir() || !strings.HasSuffix(e.Name(), ".json") {
			continue
		}
		week := strings.TrimSuffix(e.Name(), ".json")
		if model.ValidWeek(week) && week > latest {
			latest = week
		}
	}
	return latest, nil
}

// LoadRadar reads one week, or the latest when week == "latest".
func (s *Store) LoadRadar(week string) (*model.Radar, error) {
	s.mu.RLock()
	defer s.mu.RUnlock()
	if week == "latest" || week == "" {
		latest, err := s.latestWeekLocked()
		if err != nil {
			return nil, err
		}
		if latest == "" {
			return nil, ErrNotFound
		}
		week = latest
	}
	path, err := s.radarPath(week)
	if err != nil {
		return nil, err
	}
	data, err := readLimited(path, maxRadarFileBytes)
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			return nil, ErrNotFound
		}
		return nil, err
	}
	var r model.Radar
	if err := json.Unmarshal(data, &r); err != nil {
		return nil, fmt.Errorf("decode radar %s: %w", week, err)
	}
	return &r, nil
}

// RadarWeeks lists stored weeks newest first.
func (s *Store) RadarWeeks() ([]model.RadarWeekSummary, error) {
	s.mu.RLock()
	defer s.mu.RUnlock()
	entries, err := os.ReadDir(filepath.Join(s.dir, "radar"))
	if err != nil {
		return nil, fmt.Errorf("read radar dir: %w", err)
	}
	out := make([]model.RadarWeekSummary, 0, len(entries))
	for _, e := range entries {
		if e.IsDir() || !strings.HasSuffix(e.Name(), ".json") {
			continue
		}
		week := strings.TrimSuffix(e.Name(), ".json")
		if !model.ValidWeek(week) {
			continue
		}
		data, err := readLimited(filepath.Join(s.dir, "radar", e.Name()), maxRadarFileBytes)
		if err != nil {
			continue
		}
		var r model.Radar
		if json.Unmarshal(data, &r) != nil || r.Week != week {
			continue
		}
		out = append(out, model.RadarWeekSummary{
			Week:            r.Week,
			GeneratedAt:     r.GeneratedAt,
			Action:          r.Decision.Action,
			Headline:        r.Decision.Headline,
			TotalMonthlyCAD: r.ActiveStack.TotalMonthlyCAD,
			MonthlyDeltaCAD: r.Decision.MonthlyDeltaCAD,
		})
	}
	sort.Slice(out, func(i, j int) bool { return out[i].Week > out[j].Week })
	return out, nil
}

// Writable verifies the data root currently accepts file creation.
func (s *Store) Writable() error {
	s.mu.RLock()
	defer s.mu.RUnlock()
	f, err := os.CreateTemp(s.dir, ".readyz-*")
	if err != nil {
		return err
	}
	name := f.Name()
	if err := f.Close(); err != nil {
		os.Remove(name)
		return err
	}
	return os.Remove(name)
}

func readLimited(path string, max int64) ([]byte, error) {
	f, err := os.Open(path)
	if err != nil {
		return nil, err
	}
	defer f.Close()
	data, err := io.ReadAll(io.LimitReader(f, max+1))
	if err != nil {
		return nil, err
	}
	if int64(len(data)) > max {
		return nil, fmt.Errorf("file %s exceeds %d bytes", path, max)
	}
	return data, nil
}

func writeFileAtomic(path string, data []byte) error {
	dir := filepath.Dir(path)
	f, err := os.CreateTemp(dir, ".tmp-*")
	if err != nil {
		return err
	}
	tmp := f.Name()
	cleanup := func() {
		f.Close()
		os.Remove(tmp)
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
		os.Remove(tmp)
		return err
	}
	if err := os.Rename(tmp, path); err != nil {
		os.Remove(tmp)
		return err
	}
	return nil
}
