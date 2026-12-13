package store

import (
	"errors"
	"os"
	"path/filepath"
	"sync"
	"testing"
	"time"

	"fleet-board/internal/model"
)

func item(uid string, number int, status string, working bool) model.Item {
	started := "2026-12-12T20:10:57Z"
	activity := model.LiveActivity{IsWorking: working, ActiveWorkers: []model.LiveWorker{}}
	if working {
		activity.ActiveCount = 1
		activity.ActiveWorkers = []model.LiveWorker{{
			DispatchID: "ctx_" + uid,
			Agent:      "test/worker",
			Host:       "test",
			StartedAt:  &started,
		}}
	}
	return model.Item{
		UID:            uid,
		Number:         number,
		Title:          "item " + uid,
		Description:    "description",
		DoneMeans:      "done means",
		Status:         status,
		Projects:       []string{"general"},
		LiveActivity:   activity,
		Links:          []model.Link{},
		CreatedAt:      &started,
		UpdatedAt:      &started,
		LastActivityAt: &started,
	}
}

func snapshot(hostID, syncedAt string, items ...model.Item) *model.HostSnapshot {
	return &model.HostSnapshot{
		SchemaVersion:       model.SchemaVersion,
		HostID:              hostID,
		HostLabel:           hostID,
		BotName:             "test bot",
		SyncedAtUTC:         syncedAt,
		SyncIntervalSeconds: 180,
		WorkerProbeOK:       true,
		ActiveWorkersTotal:  0,
		Items:               items,
	}
}

func ago(now time.Time, seconds int) string {
	return now.Add(-time.Duration(seconds) * time.Second).UTC().Format(time.RFC3339)
}

func newTestStore(t *testing.T, now time.Time) *Store {
	t.Helper()
	st, err := New(t.TempDir(), DefaultMediaConfig())
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	st.SetClock(func() time.Time { return now })
	return st
}

func mustSaveHost(t *testing.T, st *Store, snap *model.HostSnapshot) {
	t.Helper()
	if _, err := st.SaveHost(snap); err != nil {
		t.Fatalf("SaveHost(%s): %v", snap.HostID, err)
	}
}

func TestBoardMergesHostsAndDerivesActivity(t *testing.T) {
	now := time.Date(2026, 12, 12, 20, 20, 0, 0, time.UTC)
	st := newTestStore(t, now)

	online := snapshot("workstation-a", ago(now, 60),
		item("a1", 10, "in_progress", true),
		item("a2", 11, "planned", false),
	)
	offline := snapshot("server-arm64", ago(now, 7200),
		item("b1", 10, "in_progress", true),
		item("b2", 12, "waiting", false),
	)
	mustSaveHost(t, st, online)
	mustSaveHost(t, st, offline)

	board, err := st.Board(600 * time.Second)
	if err != nil {
		t.Fatalf("Board: %v", err)
	}
	if len(board.Hosts) != 2 {
		t.Fatalf("hosts = %d, want 2", len(board.Hosts))
	}
	if board.Hosts[0].HostID != "workstation-a" || board.Hosts[0].OnlineState != "online" {
		t.Errorf("first host = %+v, want online workstation-a first", board.Hosts[0])
	}
	if board.Hosts[1].HostID != "server-arm64" || board.Hosts[1].OnlineState != "offline" {
		t.Errorf("second host = %+v, want offline server-arm64 second", board.Hosts[1])
	}
	if len(board.Items) != 4 {
		t.Fatalf("items = %d, want 4 (offline cards must remain readable)", len(board.Items))
	}

	got := map[string]string{}
	for _, it := range board.Items {
		got[it.CardKey] = it.EffectiveActivityState
		if it.HostID == "" || it.HostLabel == "" || it.HostSyncedAtUTC == "" {
			t.Errorf("missing host routing fields on %+v", it)
		}
	}
	want := map[string]string{
		"workstation-a:a1": "working",
		"workstation-a:a2": "idle",
		"server-arm64:b1":  "stale_working",
		"server-arm64:b2":  "host_offline",
	}
	for key, state := range want {
		if got[key] != state {
			t.Errorf("%s state = %q, want %q", key, got[key], state)
		}
	}
	if board.Counts.Total != 4 || board.Counts.InProgress != 2 || board.Counts.Planned != 1 || board.Counts.Waiting != 1 {
		t.Errorf("counts = %+v", board.Counts)
	}
	if len(board.Projects) != 1 || board.Projects[0] != "general" {
		t.Errorf("projects = %v", board.Projects)
	}
}

func TestOfflineThresholdBoundaryIsInclusive(t *testing.T) {
	now := time.Date(2026, 12, 12, 20, 0, 0, 0, time.UTC)
	st := newTestStore(t, now)
	mustSaveHost(t, st, snapshot("at-limit", ago(now, 600), item("x", 1, "planned", false)))
	mustSaveHost(t, st, snapshot("past-limit", ago(now, 601), item("y", 1, "planned", false)))

	board, err := st.Board(600 * time.Second)
	if err != nil {
		t.Fatalf("Board: %v", err)
	}
	states := map[string]model.HostStatus{}
	for _, host := range board.Hosts {
		states[host.HostID] = host
	}
	if states["at-limit"].OnlineState != "online" {
		t.Errorf("age %ds mark online at limit", states["at-limit"].AgeSeconds)
	}
	if states["past-limit"].OnlineState != "offline" {
		t.Errorf("age %ds mark offline past limit", states["past-limit"].AgeSeconds)
	}
}

func TestBoardCountsAreRecomputedFromItems(t *testing.T) {
	now := time.Date(2026, 12, 12, 20, 0, 0, 0, time.UTC)
	st := newTestStore(t, now)
	snap := snapshot("host-a", ago(now, 10), item("x", 1, "done", false))
	snap.Counts = model.Counts{Total: 99, NeedsYou: 99}
	mustSaveHost(t, st, snap)

	board, err := st.Board(600 * time.Second)
	if err != nil {
		t.Fatalf("Board: %v", err)
	}
	if board.Counts.Total != 1 || board.Counts.Done != 1 || board.Counts.NeedsYou != 0 {
		t.Fatalf("counts = %+v, want only the actual done item", board.Counts)
	}
}

func TestDeleteHostAndUnknownHost(t *testing.T) {
	now := time.Date(2026, 12, 12, 20, 0, 0, 0, time.UTC)
	st := newTestStore(t, now)
	mustSaveHost(t, st, snapshot("host-a", ago(now, 1), item("x", 1, "planned", false)))

	if err := st.DeleteHost("host-a"); err != nil {
		t.Fatalf("DeleteHost: %v", err)
	}
	if err := st.DeleteHost("host-a"); !errors.Is(err, ErrNotFound) {
		t.Fatalf("second delete = %v, want ErrNotFound", err)
	}
	hosts, err := st.LoadHosts()
	if err != nil {
		t.Fatalf("LoadHosts: %v", err)
	}
	if len(hosts) != 0 {
		t.Fatalf("hosts = %d after delete, want 0", len(hosts))
	}
}

func TestPathTraversalAndBadIDsAreRejected(t *testing.T) {
	now := time.Date(2026, 12, 12, 20, 0, 0, 0, time.UTC)
	st := newTestStore(t, now)

	bad := snapshot("../evil", ago(now, 1), item("x", 1, "planned", false))
	if _, err := st.SaveHost(bad); err == nil {
		t.Fatal("SaveHost accepted traversal host id")
	}
	if _, err := st.LoadRadar("../../etc/passwd"); err == nil {
		t.Fatal("LoadRadar accepted traversal week")
	}
	if _, err := st.SaveRadar(&model.Radar{SchemaVersion: 1, Week: "../evil"}); err == nil {
		t.Fatal("SaveRadar accepted traversal week")
	}
	if err := st.DeleteHost("../../etc"); err == nil {
		t.Fatal("DeleteHost accepted traversal host id")
	}
}

func TestConcurrentSavesRemainConsistent(t *testing.T) {
	now := time.Date(2026, 12, 12, 20, 0, 0, 0, time.UTC)
	st := newTestStore(t, now)
	const hosts = 24
	var wg sync.WaitGroup
	errs := make(chan error, hosts)
	for i := 0; i < hosts; i++ {
		wg.Add(1)
		go func(n int) {
			defer wg.Done()
			hostID := "host-" + string(rune('a'+n%26))
			if n >= 26 {
				hostID = "host-z1"
			}
			_, err := st.SaveHost(snapshot(hostID, ago(now, n), item("u"+hostID, n, "planned", false)))
			errs <- err
		}(i)
	}
	wg.Wait()
	close(errs)
	for err := range errs {
		if err != nil {
			t.Fatalf("concurrent SaveHost: %v", err)
		}
	}
	hostsNow, err := st.LoadHosts()
	if err != nil {
		t.Fatalf("LoadHosts: %v", err)
	}
	if len(hostsNow) != hosts {
		t.Fatalf("hosts = %d, want %d", len(hostsNow), hosts)
	}
	entries, err := os.ReadDir(filepath.Join(st.Dir(), "hosts"))
	if err != nil {
		t.Fatalf("ReadDir: %v", err)
	}
	for _, entry := range entries {
		if filepath.Ext(entry.Name()) != ".json" {
			t.Fatalf("leftover non-json temp file %q", entry.Name())
		}
	}
}

func TestCorruptFilesAreSkipped(t *testing.T) {
	now := time.Date(2026, 12, 12, 20, 0, 0, 0, time.UTC)
	st := newTestStore(t, now)
	if err := os.WriteFile(filepath.Join(st.Dir(), "hosts", "corrupt.json"), []byte("{not json"), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(st.Dir(), "hosts", "Bad Host.json"), []byte("{}"), 0o644); err != nil {
		t.Fatal(err)
	}
	mustSaveHost(t, st, snapshot("good-host", ago(now, 5), item("x", 1, "planned", false)))
	hosts, err := st.LoadHosts()
	if err != nil {
		t.Fatalf("LoadHosts: %v", err)
	}
	if len(hosts) != 1 || hosts[0].HostID != "good-host" {
		t.Fatalf("hosts = %+v, want only good-host", hosts)
	}
}

func radar(week string) *model.Radar {
	return &model.Radar{
		SchemaVersion:  model.SchemaVersion,
		Week:           week,
		GeneratedAt:    "2026-12-13T15:05:00Z",
		FXRateUSDToCAD: 1.42,
		FXSource:       "reference",
		FXDate:         "2026-12-12",
		ActiveStack: model.ActiveStack{
			Brain:           model.StackRole{Plan: "brain", Models: []string{"m1"}, MonthlyUSD: 20, MonthlyCAD: 28.4},
			Hands:           model.StackRole{Plan: "hands", Models: []string{"m2"}, MonthlyUSD: 10, MonthlyCAD: 14.2},
			TotalMonthlyUSD: 30,
			TotalMonthlyCAD: 42.6,
		},
		Decision: model.Decision{
			Action:          "keep",
			BadgeLabel:      "Keep",
			Headline:        "Keep the stack",
			Rationale:       []string{"cheapest"},
			Confidence:      "high",
			VerifiedByBrain: true,
		},
		Models: []model.RadarModel{{
			ID:           "provider/model-1",
			Name:         "Model One",
			Provider:     "Provider",
			Tier:         "frontier_brain",
			Status:       "active",
			PrivacyScope: "all_repos",
			Pricing:      model.Pricing{BillingType: "subscription", SubscriptionUSDMonthly: ptrFloat(20)},
		}},
		NotableChanges: []model.NotableChange{},
		Sources:        []model.Source{{Name: "Source", URL: "https://example.com/pricing", CheckedAt: "2026-12-12"}},
	}
}

func ptrFloat(v float64) *float64 { return &v }

func TestRadarLatestAndWeeks(t *testing.T) {
	now := time.Date(2026, 12, 12, 20, 0, 0, 0, time.UTC)
	st := newTestStore(t, now)
	for _, week := range []string{"2026-W49", "2026-W50"} {
		r := radar(week)
		if _, err := st.SaveRadar(r); err != nil {
			t.Fatalf("SaveRadar(%s): %v", week, err)
		}
	}
	latest, err := st.LoadRadar("latest")
	if err != nil {
		t.Fatalf("LoadRadar: %v", err)
	}
	if latest.Week != "2026-W50" {
		t.Fatalf("latest = %s, want 2026-W50", latest.Week)
	}
	weeks, err := st.RadarWeeks()
	if err != nil {
		t.Fatalf("RadarWeeks: %v", err)
	}
	if len(weeks) != 2 || weeks[0].Week != "2026-W50" || weeks[1].Week != "2026-W49" {
		t.Fatalf("weeks = %+v, want newest first", weeks)
	}
}

func TestWritableDataDirectory(t *testing.T) {
	now := time.Date(2026, 12, 12, 20, 0, 0, 0, time.UTC)
	st := newTestStore(t, now)
	if err := st.Writable(); err != nil {
		t.Fatalf("Writable: %v", err)
	}
	if err := os.Chmod(st.Dir(), 0o500); err != nil {
		t.Skipf("cannot chmod temp dir: %v", err)
	}
	defer os.Chmod(st.Dir(), 0o700)
	if err := st.Writable(); err == nil {
		t.Fatal("Writable succeeded on a read-only directory")
	}
}
