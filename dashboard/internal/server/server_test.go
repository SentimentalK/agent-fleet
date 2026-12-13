package server

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"regexp"
	"strings"
	"testing"
	"time"

	"fleet-board/internal/model"
	"fleet-board/internal/store"
)

func testServer(t *testing.T, token string) (*Server, *store.Store, time.Time) {
	t.Helper()
	now := time.Now().UTC().Truncate(time.Second)
	st, err := store.New(t.TempDir(), store.DefaultMediaConfig())
	if err != nil {
		t.Fatalf("store.New: %v", err)
	}
	st.SetClock(func() time.Time { return now })
	srv, err := New(Config{
		Addr:           ":0",
		DataDir:        st.Dir(),
		IngestToken:    token,
		OfflineSeconds: 600,
		SiteTitle:      "Test Fleet",
		GrafanaURL:     "https://grafana.example.com/d/fleet",
		Version:        "test-version",
	}, st)
	if err != nil {
		t.Fatalf("server.New: %v", err)
	}
	return srv, st, now
}

func ago(now time.Time, seconds int) string {
	return now.Add(-time.Duration(seconds) * time.Second).UTC().Format(time.RFC3339)
}

func sampleItem(uid string, number int, status string, working bool) model.Item {
	started := "2026-12-12T20:10:57Z"
	activity := model.LiveActivity{ActiveWorkers: []model.LiveWorker{}}
	if working {
		activity.IsWorking = true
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
		RecentComments: []model.Comment{},
		Version:        1,
		CreatedAt:      &started,
		UpdatedAt:      &started,
		LastActivityAt: &started,
	}
}

func hostPayload(hostID, syncedAt string, items ...model.Item) *model.HostSnapshot {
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

func radarPayload(week string) *model.Radar {
	score := 78.5
	return &model.Radar{
		SchemaVersion:  model.SchemaVersion,
		Week:           week,
		GeneratedAt:    "2026-12-13T15:05:00Z",
		FXRateUSDToCAD: 1.42,
		FXSource:       "reference",
		FXDate:         "2026-12-12",
		ActiveStack: model.ActiveStack{
			Brain:           model.StackRole{Plan: "brain-plan", Models: []string{"model-a"}, MonthlyUSD: 20, MonthlyCAD: 28.4},
			Hands:           model.StackRole{Plan: "hands-plan", Models: []string{"model-b"}, MonthlyUSD: 10, MonthlyCAD: 14.2},
			Local:           model.LocalStack{HardwareProfile: "test hardware", UpgradeTarget: "test upgrade"},
			TotalMonthlyUSD: 30,
			TotalMonthlyCAD: 42.6,
		},
		Decision: model.Decision{
			Action:          "keep",
			BadgeLabel:      "Keep Current Stack",
			Headline:        "Keep the current stack",
			Rationale:       []string{"cheapest"},
			Confidence:      "high",
			VerifiedByBrain: true,
		},
		Models: []model.RadarModel{{
			ID:           "provider/model-a",
			Name:         "Model A",
			Provider:     "Provider",
			Tier:         "frontier_brain",
			Status:       "active",
			PrivacyScope: "all_repos",
			Pricing:      model.Pricing{BillingType: "subscription", SubscriptionUSDMonthly: floatPtr(20)},
			Capabilities: model.Capabilities{CodingScore: &score, BenchmarkName: "bench"},
		}},
		NotableChanges: []model.NotableChange{},
		Sources:        []model.Source{{Name: "Pricing", URL: "https://example.com/pricing", CheckedAt: "2026-12-12"}},
	}
}

func floatPtr(v float64) *float64 { return &v }

type requestOptions struct {
	token       string
	authHeader  string
	contentType string
	body        []byte
	cookie      *http.Cookie
	headers     map[string]string
}

func do(srv *Server, method, path string, opts requestOptions) *httptest.ResponseRecorder {
	var body io.Reader
	if opts.body != nil {
		body = bytes.NewReader(opts.body)
	}
	req := httptest.NewRequest(method, path, body)
	contentType := opts.contentType
	if contentType == "" && opts.body != nil {
		contentType = "application/json"
	}
	if contentType != "" {
		req.Header.Set("Content-Type", contentType)
	}
	for key, value := range opts.headers {
		req.Header.Set(key, value)
	}
	if opts.token != "" {
		req.Header.Set("Authorization", "Bearer "+opts.token)
	}
	if opts.authHeader != "" {
		req.Header.Set("Authorization", opts.authHeader)
	}
	if opts.cookie != nil {
		req.AddCookie(opts.cookie)
	}
	rr := httptest.NewRecorder()
	srv.ServeHTTP(rr, req)
	return rr
}

func doJSON(t *testing.T, srv *Server, method, path, token string, payload any) *httptest.ResponseRecorder {
	t.Helper()
	var body []byte
	if payload != nil {
		var err error
		body, err = json.Marshal(payload)
		if err != nil {
			t.Fatalf("marshal: %v", err)
		}
	}
	return do(srv, method, path, requestOptions{token: token, body: body})
}

func decode[T any](t *testing.T, rr *httptest.ResponseRecorder) T {
	t.Helper()
	var out T
	if err := json.Unmarshal(rr.Body.Bytes(), &out); err != nil {
		t.Fatalf("decode %q: %v", rr.Body.String(), err)
	}
	return out
}

func TestProbesAndAssets(t *testing.T) {
	srv, _, _ := testServer(t, "secret")

	health := doJSON(t, srv, http.MethodGet, "/healthz", "", nil)
	if health.Code != http.StatusOK {
		t.Fatalf("healthz = %d", health.Code)
	}
	if got := health.Header().Get("X-Robots-Tag"); got != "noindex, nofollow" {
		t.Errorf("X-Robots-Tag = %q", got)
	}
	if got := health.Header().Get("X-Content-Type-Options"); got != "nosniff" {
		t.Errorf("X-Content-Type-Options = %q", got)
	}
	if got := health.Header().Get("Content-Security-Policy"); !strings.Contains(got, "default-src 'self'") {
		t.Errorf("CSP = %q", got)
	}
	if body := decode[map[string]any](t, health); body["status"] != "ok" || body["version"] != "test-version" {
		t.Errorf("healthz body = %v", body)
	}

	ready := doJSON(t, srv, http.MethodGet, "/readyz", "", nil)
	if ready.Code != http.StatusOK {
		t.Fatalf("readyz = %d: %s", ready.Code, ready.Body.String())
	}
	if body := decode[map[string]any](t, ready); body["data_dir_writable"] != true {
		t.Errorf("readyz body = %v", body)
	}

	index := doJSON(t, srv, http.MethodGet, "/", "", nil)
	if index.Code != http.StatusOK || !strings.Contains(index.Body.String(), "Tasks Board") || !strings.Contains(index.Body.String(), "Model Radar") {
		t.Fatalf("index = %d: %s", index.Code, index.Body.String())
	}
	if ct := index.Header().Get("Content-Type"); !strings.HasPrefix(ct, "text/html") {
		t.Errorf("index content type = %q", ct)
	}
	css := doJSON(t, srv, http.MethodGet, "/styles.css", "", nil)
	if css.Code != http.StatusOK || !strings.Contains(css.Body.String(), "--bg") {
		t.Fatalf("styles.css = %d", css.Code)
	}
	js := doJSON(t, srv, http.MethodGet, "/app.js", "", nil)
	if js.Code != http.StatusOK || !strings.Contains(js.Body.String(), "renderBoard") {
		t.Fatalf("app.js = %d", js.Code)
	}
	if strings.Contains(js.Body.String(), "innerHTML") {
		t.Error("app.js must not use innerHTML")
	}

	missing := doJSON(t, srv, http.MethodGet, "/does-not-exist", "", nil)
	if missing.Code != http.StatusNotFound {
		t.Fatalf("missing asset = %d, want 404", missing.Code)
	}
	method := doJSON(t, srv, http.MethodPost, "/api/board", "", nil)
	if method.Code != http.StatusMethodNotAllowed {
		t.Fatalf("POST /api/board = %d, want 405", method.Code)
	}
}

func indexAssetToken(t *testing.T, body, asset string) string {
	t.Helper()
	pattern := regexp.MustCompile(`(?:href|src)="` + regexp.QuoteMeta(asset) + `\?v=([0-9a-f]{12})"`)
	match := pattern.FindStringSubmatch(body)
	if match == nil {
		t.Fatalf("index HTML has no versioned %s reference: %s", asset, body)
	}
	return match[1]
}

func TestIndexAssetVersionsAndCacheHeaders(t *testing.T) {
	srv, _, _ := testServer(t, "secret")

	index := doJSON(t, srv, http.MethodGet, "/", "", nil)
	if index.Code != http.StatusOK {
		t.Fatalf("index = %d: %s", index.Code, index.Body.String())
	}
	indexBody := index.Body.String()
	for _, token := range []string{"__CSS_VERSION__", "__APP_VERSION__", "__MARKDOWN_VERSION__"} {
		if strings.Contains(indexBody, token) {
			t.Errorf("index HTML still contains %s", token)
		}
	}
	if got := index.Header().Get("Cache-Control"); got != "no-cache" {
		t.Errorf("index Cache-Control = %q", got)
	}

	tokens := map[string]string{
		"/styles.css":  indexAssetToken(t, indexBody, "/styles.css"),
		"/markdown.js": indexAssetToken(t, indexBody, "/markdown.js"),
		"/app.js":      indexAssetToken(t, indexBody, "/app.js"),
	}
	owners := map[string]string{}
	for asset, token := range tokens {
		if other, ok := owners[token]; ok {
			t.Errorf("%s and %s share version %q", asset, other, token)
		}
		owners[token] = asset
	}

	for asset, token := range tokens {
		served := doJSON(t, srv, http.MethodGet, asset, "", nil)
		if served.Code != http.StatusOK {
			t.Fatalf("GET %s = %d: %s", asset, served.Code, served.Body.String())
		}
		if got := assetVersion(served.Body.Bytes()); got != token {
			t.Errorf("assetVersion(served %s) = %q, want index token %q", asset, got, token)
		}
		cases := []struct {
			query string
			want  string
		}{
			{"?v=" + token, "public, max-age=31536000, immutable"},
			{"", "no-cache"},
			{"?v=000000000000", "no-cache"},
		}
		for _, tc := range cases {
			rr := doJSON(t, srv, http.MethodGet, asset+tc.query, "", nil)
			if rr.Code != http.StatusOK {
				t.Fatalf("GET %s%s = %d: %s", asset, tc.query, rr.Code, rr.Body.String())
			}
			if got := rr.Header().Get("Cache-Control"); got != tc.want {
				t.Errorf("GET %s%s Cache-Control = %q, want %q", asset, tc.query, got, tc.want)
			}
		}
		head := do(srv, http.MethodHead, asset+"?v="+token, requestOptions{})
		if head.Code != http.StatusOK {
			t.Fatalf("HEAD %s?v=%s = %d", asset, token, head.Code)
		}
		if got := head.Header().Get("Cache-Control"); got != "public, max-age=31536000, immutable" {
			t.Errorf("HEAD %s?v=%s Cache-Control = %q", asset, token, got)
		}
	}

	item := doJSON(t, srv, http.MethodGet, "/item/workstation-a/1", "", nil)
	if item.Code != http.StatusOK {
		t.Fatalf("item page = %d: %s", item.Code, item.Body.String())
	}
	itemBody := item.Body.String()
	for asset, token := range tokens {
		if !strings.Contains(itemBody, asset+"?v="+token) {
			t.Errorf("item page is missing %s?v=%s", asset, token)
		}
	}
}

func TestAssetVersionDerivesFromBody(t *testing.T) {
	hexPattern := regexp.MustCompile(`^[0-9a-f]{12}$`)
	seen := map[string]string{}
	for _, tc := range []struct {
		name string
		body string
	}{
		{"empty", ""},
		{"css", "body{color:red}"},
		{"css-whitespace", "body{color:red} "},
		{"js", "renderBoard();"},
	} {
		version := assetVersion([]byte(tc.body))
		if len(version) != 12 {
			t.Errorf("assetVersion(%s) = %q, want 12 hex chars", tc.name, version)
		}
		if !hexPattern.MatchString(version) {
			t.Errorf("assetVersion(%s) = %q, want lowercase hex", tc.name, version)
		}
		if other, ok := seen[version]; ok {
			t.Errorf("assetVersion(%s) and assetVersion(%s) both hash to %q", tc.name, other, version)
		}
		seen[version] = tc.name
	}
}

func TestBearerFailClosedAndAuth(t *testing.T) {
	payload := hostPayload("workstation-a", time.Now().UTC().Format(time.RFC3339), sampleItem("a", 1, "planned", false))

	disabled, _, _ := testServer(t, "")
	rr := doJSON(t, disabled, http.MethodPost, "/api/ingest/hosts/workstation-a/items", "anything", payload)
	if rr.Code != http.StatusServiceUnavailable {
		t.Fatalf("unconfigured token = %d, want 503", rr.Code)
	}

	srv, _, _ := testServer(t, "secret")
	rr = doJSON(t, srv, http.MethodPost, "/api/ingest/hosts/workstation-a/items", "", payload)
	if rr.Code != http.StatusUnauthorized {
		t.Fatalf("missing token = %d, want 401", rr.Code)
	}
	rr = doJSON(t, srv, http.MethodPost, "/api/ingest/hosts/workstation-a/items", "wrong", payload)
	if rr.Code != http.StatusUnauthorized {
		t.Fatalf("wrong token = %d, want 401", rr.Code)
	}
	rr = do(srv, http.MethodPost, "/api/ingest/hosts/workstation-a/items", requestOptions{
		authHeader:  "Basic abc",
		contentType: "application/json",
		body:        mustJSON(t, payload),
	})
	if rr.Code != http.StatusUnauthorized {
		t.Fatalf("basic auth on ingest = %d, want 401", rr.Code)
	}

	rr = doJSON(t, srv, http.MethodPost, "/api/ingest/hosts/workstation-a/items", "secret", payload)
	if rr.Code != http.StatusOK {
		t.Fatalf("valid push = %d: %s", rr.Code, rr.Body.String())
	}
	body := decode[map[string]any](t, rr)
	if body["ok"] != true || body["host_id"] != "workstation-a" || body["item_count"] != float64(1) {
		t.Errorf("push body = %v", body)
	}
}

func mustJSON(t *testing.T, v any) []byte {
	t.Helper()
	data, err := json.Marshal(v)
	if err != nil {
		t.Fatalf("marshal: %v", err)
	}
	return data
}

func TestIngestValidationAndLimits(t *testing.T) {
	srv, _, now := testServer(t, "secret")
	valid := hostPayload("workstation-a", now.Format(time.RFC3339), sampleItem("a", 1, "planned", false))

	mismatch := hostPayload("other-host", now.Format(time.RFC3339), sampleItem("b", 1, "planned", false))
	rr := doJSON(t, srv, http.MethodPost, "/api/ingest/hosts/workstation-a/items", "secret", mismatch)
	if rr.Code != http.StatusBadRequest {
		t.Fatalf("host mismatch = %d, want 400", rr.Code)
	}

	badSchema := hostPayload("workstation-a", now.Format(time.RFC3339), sampleItem("a", 1, "planned", false))
	badSchema.SchemaVersion = 2
	rr = doJSON(t, srv, http.MethodPost, "/api/ingest/hosts/workstation-a/items", "secret", badSchema)
	if rr.Code != http.StatusBadRequest {
		t.Fatalf("bad schema = %d, want 400", rr.Code)
	}

	badStatus := hostPayload("workstation-a", now.Format(time.RFC3339), sampleItem("a", 1, "PLANNED", false))
	rr = doJSON(t, srv, http.MethodPost, "/api/ingest/hosts/workstation-a/items", "secret", badStatus)
	if rr.Code != http.StatusBadRequest {
		t.Fatalf("bad status = %d, want 400", rr.Code)
	}

	rr = doJSON(t, srv, http.MethodPost, "/api/ingest/hosts/Workstation-A/items", "secret", valid)
	if rr.Code != http.StatusBadRequest {
		t.Fatalf("uppercase host id = %d, want 400", rr.Code)
	}

	rr = doJSON(t, srv, http.MethodPost, "/api/ingest/hosts/../evil/items", "secret", valid)
	if rr.Code != http.StatusBadRequest {
		t.Fatalf("host traversal = %d, want 400", rr.Code)
	}

	rr = doJSON(t, srv, http.MethodPost, "/api/ingest/radar/../../etc", "secret", radarPayload("2026-W50"))
	if rr.Code != http.StatusBadRequest {
		t.Fatalf("radar traversal = %d, want 400", rr.Code)
	}

	rr = do(srv, http.MethodPost, "/api/ingest/hosts/workstation-a/items", requestOptions{
		token:       "secret",
		contentType: "text/plain",
		body:        mustJSON(t, valid),
	})
	if rr.Code != http.StatusUnsupportedMediaType {
		t.Fatalf("wrong content type = %d, want 415", rr.Code)
	}

	rr = do(srv, http.MethodPost, "/api/ingest/hosts/workstation-a/items", requestOptions{
		token: "secret",
		body:  []byte("{not json"),
	})
	if rr.Code != http.StatusBadRequest {
		t.Fatalf("invalid json = %d, want 400", rr.Code)
	}

	oversized := []byte(`{"schema_version":1,"host_id":"workstation-a","padding":"` + strings.Repeat("x", maxHostBodyBytes) + `"}`)
	rr = do(srv, http.MethodPost, "/api/ingest/hosts/workstation-a/items", requestOptions{token: "secret", body: oversized})
	if rr.Code != http.StatusRequestEntityTooLarge {
		t.Fatalf("oversized body = %d, want 413", rr.Code)
	}

	rr = do(srv, http.MethodPut, "/api/ingest/hosts/workstation-a/items", requestOptions{token: "secret", body: mustJSON(t, valid)})
	if rr.Code != http.StatusBadRequest {
		t.Fatalf("PUT ingest with bad path = %d, want 400", rr.Code)
	}

	rr = doJSON(t, srv, http.MethodDelete, "/api/ingest/hosts/workstation-a", "secret", nil)
	if rr.Code != http.StatusNotFound {
		t.Fatalf("delete unknown = %d, want 404", rr.Code)
	}

	rr = doJSON(t, srv, http.MethodPost, "/api/ingest/hosts/workstation-a/items", "secret", valid)
	if rr.Code != http.StatusOK {
		t.Fatalf("valid push = %d: %s", rr.Code, rr.Body.String())
	}
	rr = doJSON(t, srv, http.MethodDelete, "/api/ingest/hosts/workstation-a", "secret", nil)
	if rr.Code != http.StatusOK {
		t.Fatalf("delete = %d: %s", rr.Code, rr.Body.String())
	}
	rr = doJSON(t, srv, http.MethodDelete, "/api/ingest/hosts/workstation-a", "secret", nil)
	if rr.Code != http.StatusNotFound {
		t.Fatalf("delete twice = %d, want 404", rr.Code)
	}
}

func TestBoardMergesMultiHostAndDowngradesStaleWork(t *testing.T) {
	srv, _, now := testServer(t, "secret")

	online := hostPayload("workstation-a", ago(now, 60),
		sampleItem("a1", 10, "in_progress", true),
		sampleItem("a2", 11, "planned", false),
	)
	offline := hostPayload("server-arm64", ago(now, 7200),
		sampleItem("b1", 10, "in_progress", true),
	)
	for _, payload := range []*model.HostSnapshot{online, offline} {
		rr := doJSON(t, srv, http.MethodPost, "/api/ingest/hosts/"+payload.HostID+"/items", "secret", payload)
		if rr.Code != http.StatusOK {
			t.Fatalf("push %s = %d: %s", payload.HostID, rr.Code, rr.Body.String())
		}
	}

	rr := doJSON(t, srv, http.MethodGet, "/api/board", "", nil)
	if rr.Code != http.StatusOK {
		t.Fatalf("board = %d: %s", rr.Code, rr.Body.String())
	}
	if got := rr.Header().Get("Cache-Control"); got != "no-store" {
		t.Errorf("Cache-Control = %q", got)
	}
	if got := rr.Header().Get("X-Robots-Tag"); got != "noindex, nofollow" {
		t.Errorf("X-Robots-Tag = %q", got)
	}
	board := decode[model.Board](t, rr)
	if len(board.Hosts) != 2 || board.Hosts[0].HostID != "workstation-a" || board.Hosts[0].OnlineState != "online" {
		t.Fatalf("hosts = %+v", board.Hosts)
	}
	if board.Hosts[1].HostID != "server-arm64" || board.Hosts[1].OnlineState != "offline" {
		t.Fatalf("offline host = %+v", board.Hosts[1])
	}
	if len(board.Items) != 3 {
		t.Fatalf("items = %d, want 3", len(board.Items))
	}
	states := map[string]string{}
	numbers := map[string]int{}
	for _, it := range board.Items {
		states[it.CardKey] = it.EffectiveActivityState
		numbers[it.CardKey] = it.Number
	}
	if states["workstation-a:a1"] != "working" || states["workstation-a:a2"] != "idle" {
		t.Errorf("online states = %v", states)
	}
	if states["server-arm64:b1"] != "stale_working" {
		t.Errorf("offline working state = %q, want stale_working", states["server-arm64:b1"])
	}
	if numbers["workstation-a:a1"] != 10 || numbers["server-arm64:b1"] != 10 {
		t.Errorf("colliding numbers must be preserved per host: %v", numbers)
	}
	if board.Counts.Total != 3 {
		t.Errorf("counts = %+v", board.Counts)
	}
}

func TestEmptyBoardReturnsArrays(t *testing.T) {
	srv, _, _ := testServer(t, "secret")
	rr := doJSON(t, srv, http.MethodGet, "/api/board", "", nil)
	if rr.Code != http.StatusOK {
		t.Fatalf("board = %d", rr.Code)
	}
	var raw map[string]json.RawMessage
	if err := json.Unmarshal(rr.Body.Bytes(), &raw); err != nil {
		t.Fatal(err)
	}
	if string(raw["hosts"]) != "[]" || string(raw["items"]) != "[]" || string(raw["projects"]) != "[]" {
		t.Fatalf("empty skeleton = %s", rr.Body.String())
	}
}

func TestXSSUrlsRejectedAndTitlesEscaped(t *testing.T) {
	srv, _, now := testServer(t, "secret")

	badLink := sampleItem("a", 1, "planned", false)
	badLink.Links = []model.Link{{Kind: "url", Ref: "x", Title: "x", URL: stringPtr("javascript:alert(1)")}}
	rr := doJSON(t, srv, http.MethodPost, "/api/ingest/hosts/workstation-a/items", "secret",
		hostPayload("workstation-a", now.Format(time.RFC3339), badLink))
	if rr.Code != http.StatusBadRequest {
		t.Fatalf("javascript URL = %d, want 400", rr.Code)
	}

	payload := hostPayload("workstation-a", now.Format(time.RFC3339), sampleItem("a", 1, "planned", false))
	payload.Items[0].Title = `<img src=x onerror=alert(1)>`
	rr = doJSON(t, srv, http.MethodPost, "/api/ingest/hosts/workstation-a/items", "secret", payload)
	if rr.Code != http.StatusOK {
		t.Fatalf("push = %d: %s", rr.Code, rr.Body.String())
	}
	board := doJSON(t, srv, http.MethodGet, "/api/board", "", nil)
	body := board.Body.String()
	if strings.Contains(body, "<img src=x") {
		t.Error("board JSON contains a raw script-tag-like title")
	}
	if !strings.Contains(body, `\u003cimg`) {
		t.Errorf("expected JSON-escaped title, got %s", body)
	}
}

func stringPtr(v string) *string { return &v }

func TestRadarLifecycle(t *testing.T) {
	srv, _, _ := testServer(t, "secret")
	week := "2026-W50"

	rr := doJSON(t, srv, http.MethodPost, "/api/ingest/radar/"+week, "secret", radarPayload(week))
	if rr.Code != http.StatusOK {
		t.Fatalf("radar push = %d: %s", rr.Code, rr.Body.String())
	}
	if body := decode[map[string]any](t, rr); body["week"] != week || body["model_count"] != float64(1) {
		t.Errorf("radar push body = %v", body)
	}

	weeks := doJSON(t, srv, http.MethodGet, "/api/radar/weeks", "", nil)
	if weeks.Code != http.StatusOK {
		t.Fatalf("radar weeks = %d", weeks.Code)
	}
	payload := decode[struct {
		Latest string                   `json:"latest"`
		Weeks  []model.RadarWeekSummary `json:"weeks"`
	}](t, weeks)
	if payload.Latest != week || len(payload.Weeks) != 1 || payload.Weeks[0].Week != week {
		t.Fatalf("weeks = %+v", payload)
	}

	for _, path := range []string{"/api/radar/latest", "/api/radar/" + week, "/api/radar"} {
		rr = doJSON(t, srv, http.MethodGet, path, "", nil)
		if rr.Code != http.StatusOK {
			t.Fatalf("GET %s = %d", path, rr.Code)
		}
		radar := decode[model.Radar](t, rr)
		if radar.Week != week || len(radar.Models) != 1 {
			t.Errorf("GET %s radar = %+v", path, radar)
		}
	}

	rr = doJSON(t, srv, http.MethodGet, "/api/radar/2026-W49", "", nil)
	if rr.Code != http.StatusNotFound {
		t.Fatalf("missing week = %d, want 404", rr.Code)
	}
	rr = doJSON(t, srv, http.MethodGet, "/api/radar/../../../etc", "", nil)
	if rr.Code != http.StatusBadRequest {
		t.Fatalf("radar read traversal = %d, want 400", rr.Code)
	}

	mismatch := radarPayload("2026-W49")
	rr = doJSON(t, srv, http.MethodPost, "/api/ingest/radar/"+week, "secret", mismatch)
	if rr.Code != http.StatusBadRequest {
		t.Fatalf("week mismatch = %d, want 400", rr.Code)
	}
	invalid := radarPayload(week)
	invalid.Decision.Action = "buy"
	rr = doJSON(t, srv, http.MethodPost, "/api/ingest/radar/"+week, "secret", invalid)
	if rr.Code != http.StatusBadRequest {
		t.Fatalf("invalid action = %d, want 400", rr.Code)
	}
	badURL := radarPayload(week)
	badURL.Sources[0].URL = "file:///etc/passwd"
	rr = doJSON(t, srv, http.MethodPost, "/api/ingest/radar/"+week, "secret", badURL)
	if rr.Code != http.StatusBadRequest {
		t.Fatalf("invalid source URL = %d, want 400", rr.Code)
	}
	rr = doJSON(t, srv, http.MethodPost, "/api/ingest/radar/not-a-week", "secret", radarPayload(week))
	if rr.Code != http.StatusBadRequest {
		t.Fatalf("invalid week = %d, want 400", rr.Code)
	}
	rr = doJSON(t, srv, http.MethodGet, "/api/ingest/radar/"+week, "secret", nil)
	if rr.Code != http.StatusMethodNotAllowed {
		t.Fatalf("GET ingest radar = %d, want 405", rr.Code)
	}

	oversized := []byte(`{"schema_version":1,"week":"2026-W50","padding":"` + strings.Repeat("x", maxRadarBodyBytes) + `"}`)
	rr = do(srv, http.MethodPost, "/api/ingest/radar/"+week, requestOptions{token: "secret", body: oversized})
	if rr.Code != http.StatusRequestEntityTooLarge {
		t.Fatalf("oversized radar = %d, want 413", rr.Code)
	}
}

func TestConfigAndStatus(t *testing.T) {
	srv, _, now := testServer(t, "secret")
	for _, payload := range []*model.HostSnapshot{
		hostPayload("workstation-a", ago(now, 30), sampleItem("a", 1, "in_progress", true)),
		hostPayload("server-arm64", ago(now, 7200), sampleItem("b", 1, "planned", false)),
	} {
		rr := doJSON(t, srv, http.MethodPost, "/api/ingest/hosts/"+payload.HostID+"/items", "secret", payload)
		if rr.Code != http.StatusOK {
			t.Fatalf("push: %d", rr.Code)
		}
	}
	rr := doJSON(t, srv, http.MethodPost, "/api/ingest/radar/2026-W50", "secret", radarPayload("2026-W50"))
	if rr.Code != http.StatusOK {
		t.Fatalf("radar push: %d", rr.Code)
	}

	cfgRR := doJSON(t, srv, http.MethodGet, "/api/config", "", nil)
	if cfgRR.Code != http.StatusOK {
		t.Fatalf("config = %d", cfgRR.Code)
	}
	cfg := decode[configResponse](t, cfgRR)
	if cfg.SiteTitle != "Test Fleet" || cfg.GrafanaURL != "https://grafana.example.com/d/fleet" {
		t.Errorf("config = %+v", cfg)
	}
	if cfg.HostCount != 2 || cfg.OnlineHostCount != 1 || cfg.LatestRadarWeek != "2026-W50" {
		t.Errorf("config counts = %+v", cfg)
	}
	if cfg.OfflineThresholdSeconds != 600 || cfg.Version != "test-version" {
		t.Errorf("config defaults = %+v", cfg)
	}

	statusRR := doJSON(t, srv, http.MethodGet, "/api/status", "", nil)
	if statusRR.Code != http.StatusOK {
		t.Fatalf("status = %d", statusRR.Code)
	}
	status := decode[map[string]any](t, statusRR)
	if status["status"] != "ok" || status["offline_host_count"] != float64(1) || status["online_host_count"] != float64(1) {
		t.Errorf("status = %v", status)
	}
}

func newUIServer(t *testing.T, ingestToken, uiToken string, required bool) *Server {
	t.Helper()
	st, err := store.New(t.TempDir(), store.DefaultMediaConfig())
	if err != nil {
		t.Fatalf("store.New: %v", err)
	}
	srv, err := New(Config{
		Addr:           ":0",
		DataDir:        st.Dir(),
		IngestToken:    ingestToken,
		OfflineSeconds: 600,
		SiteTitle:      "Test Fleet",
		Version:        "test-version",
		UIToken:        uiToken,
		UIAuthRequired: required,
	}, st)
	if err != nil {
		t.Fatalf("server.New: %v", err)
	}
	return srv
}

func responseCookie(t *testing.T, rr *httptest.ResponseRecorder, name string) *http.Cookie {
	t.Helper()
	for _, c := range rr.Result().Cookies() {
		if c.Name == name {
			return c
		}
	}
	t.Fatalf("cookie %q missing from Set-Cookie %v", name, rr.Header().Values("Set-Cookie"))
	return nil
}

func assertNoBasicChallenge(t *testing.T, rr *httptest.ResponseRecorder, label string) {
	t.Helper()
	if got := rr.Header().Get("WWW-Authenticate"); got != "" {
		t.Errorf("%s must not send WWW-Authenticate, got %q", label, got)
	}
}

func loginJSON(srv *Server, token string, opts requestOptions) *httptest.ResponseRecorder {
	body, _ := json.Marshal(map[string]string{"token": token})
	opts.contentType = "application/json"
	opts.body = body
	return do(srv, http.MethodPost, "/auth/login", opts)
}

func TestUIAuthRequiredWithoutTokenFailsClosed(t *testing.T) {
	srv := newUIServer(t, "ingest-secret", "", true)

	for _, path := range []string{"/", "/login", "/styles.css", "/api/board", "/api/config", "/api/status", "/api/radar/latest", "/api/items/workstation-a/1", "/api/media/" + strings.Repeat("a", 64)} {
		rr := doJSON(t, srv, http.MethodGet, path, "", nil)
		if rr.Code != http.StatusServiceUnavailable {
			t.Fatalf("GET %s = %d, want 503", path, rr.Code)
		}
	}

	if rr := doJSON(t, srv, http.MethodGet, "/healthz", "", nil); rr.Code != http.StatusOK {
		t.Fatalf("healthz = %d, want 200", rr.Code)
	}
	if rr := doJSON(t, srv, http.MethodGet, "/readyz", "", nil); rr.Code != http.StatusOK {
		t.Fatalf("readyz = %d, want 200", rr.Code)
	}

	payload := hostPayload("workstation-a", time.Now().UTC().Format(time.RFC3339), sampleItem("a", 1, "planned", false))
	if rr := doJSON(t, srv, http.MethodPost, "/api/ingest/hosts/workstation-a/items", "ingest-secret", payload); rr.Code != http.StatusOK {
		t.Fatalf("ingest with separate token = %d, want 200: %s", rr.Code, rr.Body.String())
	}
}

func TestUILoginFlow(t *testing.T) {
	srv := newUIServer(t, "ingest-secret", "ui-secret", false)

	rr := doJSON(t, srv, http.MethodGet, "/", "", nil)
	if rr.Code != http.StatusOK {
		t.Fatalf("unauthenticated / = %d, want 200 login page", rr.Code)
	}
	if ct := rr.Header().Get("Content-Type"); !strings.HasPrefix(ct, "text/html") {
		t.Errorf("login page content type = %q", ct)
	}
	loginHTML := rr.Body.String()
	if !strings.Contains(loginHTML, "Access Token") || !strings.Contains(loginHTML, `autocomplete="current-password"`) {
		t.Errorf("login page missing token field: %s", loginHTML)
	}
	if strings.Contains(loginHTML, "Tasks Board") {
		t.Error("unauthenticated / leaked the SPA shell")
	}
	assertNoBasicChallenge(t, rr, "unauthenticated /")

	rr = doJSON(t, srv, http.MethodGet, "/login", "", nil)
	if rr.Code != http.StatusOK || !strings.Contains(rr.Body.String(), "Sign in") {
		t.Fatalf("GET /login = %d: %s", rr.Code, rr.Body.String())
	}

	for _, path := range []string{"/api/board", "/api/config", "/api/status", "/api/radar/latest", "/api/radar/weeks"} {
		rr = doJSON(t, srv, http.MethodGet, path, "", nil)
		if rr.Code != http.StatusUnauthorized {
			t.Fatalf("GET %s = %d, want 401", path, rr.Code)
		}
		assertNoBasicChallenge(t, rr, "GET "+path)
		body := decode[errorBody](t, rr)
		if body.Error.Code != "unauthorized" || body.Error.Message != "sign in required" {
			t.Errorf("GET %s error = %+v", path, body.Error)
		}
	}

	rr = do(srv, http.MethodPost, "/auth/login", requestOptions{
		contentType: "application/json",
		body:        []byte(`{"token":"wrong"}`),
	})
	if rr.Code != http.StatusUnauthorized {
		t.Fatalf("wrong token = %d, want 401", rr.Code)
	}
	assertNoBasicChallenge(t, rr, "wrong token")

	rr = loginJSON(srv, "ui-secret", requestOptions{})
	if rr.Code != http.StatusOK {
		t.Fatalf("login = %d: %s", rr.Code, rr.Body.String())
	}
	if body := decode[map[string]any](t, rr); body["ok"] != true {
		t.Errorf("login body = %v", body)
	}
	cookie := responseCookie(t, rr, "fleet_session")
	if !cookie.HttpOnly || cookie.Path != "/" || cookie.SameSite != http.SameSiteLaxMode {
		t.Errorf("session cookie = %+v", cookie)
	}
	if cookie.Secure {
		t.Error("session cookie must not be Secure over plain http")
	}
	if cookie.MaxAge != 30*24*60*60 {
		t.Errorf("session cookie MaxAge = %d, want 2592000", cookie.MaxAge)
	}

	rr = do(srv, http.MethodGet, "/", requestOptions{cookie: cookie})
	if rr.Code != http.StatusOK || !strings.Contains(rr.Body.String(), "Tasks Board") {
		t.Fatalf("authenticated / = %d: %s", rr.Code, rr.Body.String())
	}
	if rr = do(srv, http.MethodGet, "/api/board", requestOptions{cookie: cookie}); rr.Code != http.StatusOK {
		t.Fatalf("authenticated /api/board = %d: %s", rr.Code, rr.Body.String())
	}
	cfgRR := do(srv, http.MethodGet, "/api/config", requestOptions{cookie: cookie})
	if cfgRR.Code != http.StatusOK {
		t.Fatalf("authenticated /api/config = %d", cfgRR.Code)
	}
	if cfg := decode[configResponse](t, cfgRR); !cfg.UIAuthEnabled {
		t.Errorf("config ui_auth_enabled = false, want true")
	}

	radar := radarPayload("2026-W50")
	if rr = doJSON(t, srv, http.MethodPost, "/api/ingest/radar/2026-W50", "ingest-secret", radar); rr.Code != http.StatusOK {
		t.Fatalf("radar ingest = %d: %s", rr.Code, rr.Body.String())
	}
	if rr = do(srv, http.MethodGet, "/api/radar/latest", requestOptions{cookie: cookie}); rr.Code != http.StatusOK {
		t.Fatalf("authenticated /api/radar/latest = %d", rr.Code)
	}

	formRR := do(srv, http.MethodPost, "/auth/login", requestOptions{
		contentType: "application/x-www-form-urlencoded",
		body:        []byte("token=ui-secret"),
	})
	if formRR.Code != http.StatusSeeOther || formRR.Header().Get("Location") != "/" {
		t.Fatalf("form login = %d location %q", formRR.Code, formRR.Header().Get("Location"))
	}
	if responseCookie(t, formRR, "fleet_session").Value == "" {
		t.Error("form login did not set a session cookie")
	}

	logoutRR := do(srv, http.MethodPost, "/auth/logout", requestOptions{cookie: cookie})
	if logoutRR.Code != http.StatusOK {
		t.Fatalf("logout = %d", logoutRR.Code)
	}
	if body := decode[map[string]any](t, logoutRR); body["ok"] != true {
		t.Errorf("logout body = %v", body)
	}
	setCookie := logoutRR.Header().Get("Set-Cookie")
	if !strings.Contains(setCookie, "fleet_session=;") || !strings.Contains(setCookie, "Max-Age=-1") {
		t.Errorf("logout Set-Cookie = %q, want an expiring fleet_session", setCookie)
	}
}

func TestUISessionCookieSecureBehindForwardedHTTPS(t *testing.T) {
	srv := newUIServer(t, "", "ui-secret", false)
	rr := loginJSON(srv, "ui-secret", requestOptions{headers: map[string]string{"X-Forwarded-Proto": "https"}})
	if rr.Code != http.StatusOK {
		t.Fatalf("login = %d: %s", rr.Code, rr.Body.String())
	}
	cookie := responseCookie(t, rr, "fleet_session")
	if !cookie.Secure {
		t.Error("session cookie must be Secure when X-Forwarded-Proto is https")
	}
}

func TestUILoginRateLimit(t *testing.T) {
	srv := newUIServer(t, "", "ui-secret", false)
	for i := 0; i < 10; i++ {
		rr := loginJSON(srv, "wrong", requestOptions{})
		if rr.Code != http.StatusUnauthorized {
			t.Fatalf("attempt %d = %d, want 401", i+1, rr.Code)
		}
	}
	rr := loginJSON(srv, "ui-secret", requestOptions{})
	if rr.Code != http.StatusTooManyRequests {
		t.Fatalf("11th attempt = %d, want 429 even with a valid token", rr.Code)
	}
	assertNoBasicChallenge(t, rr, "rate limited login")
}

func TestUISessionRotationAndTamperingInvalidateCookies(t *testing.T) {
	first := newUIServer(t, "", "ui-token-one", false)
	rr := loginJSON(first, "ui-token-one", requestOptions{})
	if rr.Code != http.StatusOK {
		t.Fatalf("login = %d", rr.Code)
	}
	cookie := responseCookie(t, rr, "fleet_session")

	rotated := newUIServer(t, "", "ui-token-two", false)
	if rr = do(rotated, http.MethodGet, "/api/board", requestOptions{cookie: cookie}); rr.Code != http.StatusUnauthorized {
		t.Fatalf("rotated token board = %d, want 401", rr.Code)
	}
	rr = do(rotated, http.MethodGet, "/", requestOptions{cookie: cookie})
	if rr.Code != http.StatusOK || !strings.Contains(rr.Body.String(), "Access Token") {
		t.Fatalf("rotated token / = %d, want login page", rr.Code)
	}

	tampered := *cookie
	tampered.Value = "v1.9999999999." + strings.Repeat("0", 64)
	if rr = do(first, http.MethodGet, "/api/board", requestOptions{cookie: &tampered}); rr.Code != http.StatusUnauthorized {
		t.Fatalf("tampered cookie = %d, want 401", rr.Code)
	}
}

func TestUIIngestIgnoresUITokenAndSession(t *testing.T) {
	srv := newUIServer(t, "ingest-secret", "ui-secret", false)
	payload := hostPayload("workstation-a", time.Now().UTC().Format(time.RFC3339), sampleItem("a", 1, "planned", false))

	rr := doJSON(t, srv, http.MethodPost, "/api/ingest/hosts/workstation-a/items", "ui-secret", payload)
	if rr.Code != http.StatusUnauthorized {
		t.Fatalf("ingest with UI token = %d, want 401", rr.Code)
	}

	loginRR := loginJSON(srv, "ui-secret", requestOptions{})
	if loginRR.Code != http.StatusOK {
		t.Fatalf("login = %d", loginRR.Code)
	}
	cookie := responseCookie(t, loginRR, "fleet_session")
	rr = do(srv, http.MethodPost, "/api/ingest/hosts/workstation-a/items", requestOptions{
		cookie: cookie,
		body:   mustJSON(t, payload),
	})
	if rr.Code != http.StatusUnauthorized {
		t.Fatalf("ingest with session cookie = %d, want 401", rr.Code)
	}

	rr = doJSON(t, srv, http.MethodPost, "/api/ingest/hosts/workstation-a/items", "ingest-secret", payload)
	if rr.Code != http.StatusOK {
		t.Fatalf("ingest with ingest token = %d: %s", rr.Code, rr.Body.String())
	}
}

// ---------------------------------------------------------------- v2 detail/media

func newServerWithMedia(t *testing.T, ingestToken, uiToken string, required bool, media store.MediaConfig) (*Server, *store.Store) {
	t.Helper()
	st, err := store.New(t.TempDir(), media)
	if err != nil {
		t.Fatalf("store.New: %v", err)
	}
	srv, err := New(Config{
		Addr:           ":0",
		DataDir:        st.Dir(),
		IngestToken:    ingestToken,
		OfflineSeconds: 600,
		SiteTitle:      "Test Fleet",
		Version:        "test-version",
		UIToken:        uiToken,
		UIAuthRequired: required,
	}, st)
	if err != nil {
		t.Fatalf("server.New: %v", err)
	}
	return srv, st
}

func shaHex(data []byte) string {
	sum := sha256.Sum256(data)
	return hex.EncodeToString(sum[:])
}

func pngBytes(seed byte, extra int) []byte {
	data := []byte{0x89, 'P', 'N', 'G', '\r', '\n', 0x1a, '\n'}
	for i := 0; i < extra; i++ {
		data = append(data, seed+byte(i%251))
	}
	return data
}

func jpegBytes(extra int) []byte {
	data := []byte{0xff, 0xd8, 0xff, 0xe0}
	for i := 0; i < extra; i++ {
		data = append(data, byte(i))
	}
	return data
}

func webpBytes(extra int) []byte {
	data := []byte("RIFF\x00\x00\x00\x00WEBP")
	for i := 0; i < extra; i++ {
		data = append(data, byte(i))
	}
	return data
}

func gifBytes(extra int) []byte {
	data := []byte("GIF89a")
	for i := 0; i < extra; i++ {
		data = append(data, byte(i))
	}
	return data
}

func detailPayload(hostID string, number, version int, media ...model.MediaRef) model.ItemDetail {
	return model.ItemDetail{
		SchemaVersion: model.SchemaVersion,
		HostID:        hostID,
		UID:           "uid-" + strings.Repeat("x", 4),
		Number:        number,
		Version:       version,
		FetchedAtUTC:  "2026-12-13T00:00:00Z",
		References: []model.Reference{{
			Kind: "github_pr", Label: "owner/repo#1", URL: "https://github.com/owner/repo/pull/1",
		}},
		Media: media,
		Events: []model.ItemEvent{{
			ID: "e1", Kind: "commented", ActorKind: "bot", ActorLabel: "Chief Of Staff",
			At: stringPtr("2026-12-13T00:00:00Z"), Text: "## Delivery Report\n\n① goal\n② shipped",
			Images: media,
			Ask: &model.AskBlock{Context: "ctx", Questions: []model.AskQuestion{{
				Prompt: "Ship it?", Options: []string{"Yes", "No"}, Recommended: intPtr(0),
			}}},
		}},
	}
}

func intPtr(v int) *int { return &v }

func TestSafeNextPath(t *testing.T) {
	cases := map[string]string{
		"/":                           "/",
		"/item/workstation-a/26":      "/item/workstation-a/26",
		"https://evil.example":        "/",
		"//evil.example":              "/",
		"/\\evil":                     "/",
		"/api/board":                  "/",
		"/item/workstation-a/26?x=1":  "/",
		"/item/workstation-a/0":       "/",
		"/item/Workstation/26":        "/",
		"/item/workstation-a/26\r\nX": "/",
		"/item/workstation-a/26/":     "/",
		"javascript:alert(1)":         "/",
	}
	for raw, want := range cases {
		if got := safeNextPath(raw); got != want {
			t.Errorf("safeNextPath(%q) = %q, want %q", raw, got, want)
		}
	}
}

func TestItemDeepLinkLoginFlow(t *testing.T) {
	srv := newUIServer(t, "ingest-secret", "ui-secret", false)
	path := "/item/workstation-a/26"

	unauth := doJSON(t, srv, http.MethodGet, path, "", nil)
	if unauth.Code != http.StatusOK {
		t.Fatalf("unauth item page = %d", unauth.Code)
	}
	body := unauth.Body.String()
	if !strings.Contains(body, `name="next" value="/item/workstation-a/26"`) {
		t.Fatalf("login page missing next field: %s", body)
	}
	if strings.Contains(body, "Tasks Board") {
		t.Fatal("unauthenticated item page must not leak the SPA")
	}
	assertNoBasicChallenge(t, unauth, "item login page")

	bad := do(srv, http.MethodGet, "/item/workstation-a/026", requestOptions{})
	if bad.Code != http.StatusNotFound {
		t.Fatalf("invalid item number = %d, want 404", bad.Code)
	}

	form := do(srv, http.MethodPost, "/auth/login", requestOptions{
		contentType: "application/x-www-form-urlencoded",
		body:        []byte("token=ui-secret&next=%2Fitem%2Fworkstation-a%2F26"),
	})
	if form.Code != http.StatusSeeOther {
		t.Fatalf("form login = %d: %s", form.Code, form.Body.String())
	}
	if loc := form.Header().Get("Location"); loc != path {
		t.Fatalf("login Location = %q", loc)
	}
	cookie := responseCookie(t, form, sessionCookieName)

	authed := do(srv, http.MethodGet, path, requestOptions{cookie: cookie})
	if authed.Code != http.StatusOK || !strings.Contains(authed.Body.String(), "Tasks Board") {
		t.Fatalf("authenticated item page = %d", authed.Code)
	}
}

func TestUISessionRequiredForItemAndMediaAPI(t *testing.T) {
	srv := newUIServer(t, "ingest-secret", "ui-secret", false)
	data := pngBytes(1, 32)
	for _, path := range []string{"/api/items/workstation-a/1", "/api/media/" + shaHex(data)} {
		rr := doJSON(t, srv, http.MethodGet, path, "", nil)
		if rr.Code != http.StatusUnauthorized {
			t.Fatalf("GET %s unauth = %d, want 401", path, rr.Code)
		}
		if strings.Contains(rr.Body.String(), "Tasks Board") {
			t.Fatalf("API 401 leaked SPA for %s", path)
		}
		assertNoBasicChallenge(t, rr, path)
	}
}

func TestIngestDetailAuthAndPersistence(t *testing.T) {
	detail := detailPayload("workstation-a", 26, 14)
	path := "/api/ingest/hosts/workstation-a/items/26/detail"

	disabled, _ := newServerWithMedia(t, "", "", false, store.DefaultMediaConfig())
	if rr := doJSON(t, disabled, http.MethodPut, path, "anything", detail); rr.Code != http.StatusServiceUnavailable {
		t.Fatalf("detail without ingest token = %d, want 503", rr.Code)
	}

	srv, st := newServerWithMedia(t, "ingest-secret", "ui-secret", false, store.DefaultMediaConfig())
	if rr := doJSON(t, srv, http.MethodPut, path, "", detail); rr.Code != http.StatusUnauthorized {
		t.Fatalf("detail without bearer = %d, want 401", rr.Code)
	}
	login := loginJSON(srv, "ui-secret", requestOptions{})
	cookie := responseCookie(t, login, sessionCookieName)
	rr := do(srv, http.MethodPut, path, requestOptions{
		cookie: cookie, contentType: "application/json", body: mustJSON(t, detail),
	})
	if rr.Code != http.StatusUnauthorized {
		t.Fatalf("detail with UI cookie = %d, want 401", rr.Code)
	}

	rr = doJSON(t, srv, http.MethodPut, path, "ingest-secret", detail)
	if rr.Code != http.StatusOK {
		t.Fatalf("detail push = %d: %s", rr.Code, rr.Body.String())
	}
	body := decode[map[string]any](t, rr)
	if body["version"] != float64(14) || body["event_count"] != float64(1) {
		t.Fatalf("detail response = %v", body)
	}
	stored, err := st.ItemDetail("workstation-a", 26)
	if err != nil || stored.Version != 14 || len(stored.Events) != 1 {
		t.Fatalf("stored detail = %+v err=%v", stored, err)
	}
	versions, err := st.HostDetailVersions("workstation-a")
	if err != nil || versions["26"] != 14 {
		t.Fatalf("versions = %v err=%v", versions, err)
	}
}

func TestItemDetailMergeAndGracefulDegradation(t *testing.T) {
	srv, _ := newServerWithMedia(t, "ingest-secret", "ui-secret", false, store.DefaultMediaConfig())
	snap := hostPayload("workstation-a", time.Now().UTC().Format(time.RFC3339), sampleItem("a", 26, "done", false))
	if rr := doJSON(t, srv, http.MethodPost, "/api/ingest/hosts/workstation-a/items", "ingest-secret", snap); rr.Code != http.StatusOK {
		t.Fatalf("host push = %d", rr.Code)
	}
	login := loginJSON(srv, "ui-secret", requestOptions{})
	cookie := responseCookie(t, login, sessionCookieName)

	rr := do(srv, http.MethodGet, "/api/items/workstation-a/26", requestOptions{cookie: cookie})
	if rr.Code != http.StatusOK {
		t.Fatalf("item detail = %d: %s", rr.Code, rr.Body.String())
	}
	before := decode[model.ItemDetailResponse](t, rr)
	if before.DetailAvailable || before.Detail != nil || before.Item.Number != 26 {
		t.Fatalf("degraded response = %+v", before)
	}

	data := pngBytes(2, 32)
	ref := model.MediaRef{SHA256: shaHex(data), Name: "shot.png", MIME: "image/png", Bytes: int64(len(data)), Available: true}
	detail := detailPayload("workstation-a", 26, 2, ref)
	if rr := doJSON(t, srv, http.MethodPut, "/api/ingest/hosts/workstation-a/items/26/detail", "ingest-secret", detail); rr.Code != http.StatusOK {
		t.Fatalf("detail push = %d: %s", rr.Code, rr.Body.String())
	}
	rr = do(srv, http.MethodGet, "/api/items/workstation-a/26", requestOptions{cookie: cookie})
	after := decode[model.ItemDetailResponse](t, rr)
	if !after.DetailAvailable || after.Detail == nil || after.Detail.Version != 2 {
		t.Fatalf("merged response = %+v", after)
	}
	if after.Detail.Media[0].Available {
		t.Fatal("unstored media must be marked unavailable")
	}

	snap2 := hostPayload("workstation-a", time.Now().UTC().Format(time.RFC3339), sampleItem("a", 27, "planned", false))
	if rr := doJSON(t, srv, http.MethodPost, "/api/ingest/hosts/workstation-a/items", "ingest-secret", snap2); rr.Code != http.StatusOK {
		t.Fatalf("host push 2 = %d", rr.Code)
	}
	rr = do(srv, http.MethodGet, "/api/items/workstation-a/26", requestOptions{cookie: cookie})
	if rr.Code != http.StatusNotFound {
		t.Fatalf("deleted item = %d, want 404", rr.Code)
	}
	if strings.Contains(rr.Body.String(), "Tasks Board") {
		t.Fatal("404 must stay JSON")
	}
}

func TestIngestMediaValidationAndAuth(t *testing.T) {
	srv, _ := newServerWithMedia(t, "ingest-secret", "ui-secret", false, store.DefaultMediaConfig())
	png := pngBytes(3, 64)
	sha := shaHex(png)
	path := "/api/ingest/media/" + sha

	disabled, _ := newServerWithMedia(t, "", "", false, store.DefaultMediaConfig())
	if rr := do(disabled, http.MethodPut, path, requestOptions{token: "x", contentType: "image/png", body: png}); rr.Code != http.StatusServiceUnavailable {
		t.Fatalf("media disabled = %d, want 503", rr.Code)
	}
	if rr := do(srv, http.MethodPut, path, requestOptions{contentType: "image/png", body: png}); rr.Code != http.StatusUnauthorized {
		t.Fatalf("media without bearer = %d, want 401", rr.Code)
	}
	login := loginJSON(srv, "ui-secret", requestOptions{})
	cookie := responseCookie(t, login, sessionCookieName)
	if rr := do(srv, http.MethodPut, path, requestOptions{cookie: cookie, contentType: "image/png", body: png}); rr.Code != http.StatusUnauthorized {
		t.Fatalf("media with UI cookie = %d, want 401", rr.Code)
	}

	for name, data := range map[string][]byte{
		"png":  png,
		"jpeg": jpegBytes(64),
		"webp": webpBytes(64),
		"gif":  gifBytes(64),
	} {
		digest := shaHex(data)
		rr := do(srv, http.MethodPut, "/api/ingest/media/"+digest, requestOptions{
			token: "ingest-secret", contentType: "image/png", body: data,
			headers: map[string]string{"X-Media-Name": name + "-shot"},
		})
		if rr.Code != http.StatusOK {
			t.Fatalf("%s upload = %d: %s", name, rr.Code, rr.Body.String())
		}
	}

	for name, data := range map[string][]byte{
		"svg":      []byte(`<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>`),
		"html":     []byte(`<html><script>alert(1)</script></html>`),
		"fake png": []byte("PNG-not-really"),
		"empty":    {},
	} {
		rr := do(srv, http.MethodPut, "/api/ingest/media/"+shaHex(data), requestOptions{
			token: "ingest-secret", contentType: "image/png", body: data,
		})
		if rr.Code != http.StatusUnsupportedMediaType {
			t.Fatalf("%s upload = %d, want 415", name, rr.Code)
		}
	}

	wrong := shaHex(pngBytes(4, 32))
	rr := do(srv, http.MethodPut, "/api/ingest/media/"+wrong, requestOptions{
		token: "ingest-secret", contentType: "image/png", body: png,
	})
	if rr.Code != http.StatusBadRequest || !strings.Contains(rr.Body.String(), "sha256_mismatch") {
		t.Fatalf("sha mismatch = %d: %s", rr.Code, rr.Body.String())
	}
	traversal := do(srv, http.MethodPut, "/api/ingest/media/../evil", requestOptions{token: "ingest-secret", contentType: "image/png", body: png})
	if traversal.Code != http.StatusBadRequest {
		t.Fatalf("path traversal = %d, want 400", traversal.Code)
	}

	dedup := do(srv, http.MethodPut, path, requestOptions{token: "ingest-secret", contentType: "image/png", body: png})
	if dedup.Code != http.StatusOK {
		t.Fatalf("dedup = %d", dedup.Code)
	}
	body := decode[map[string]any](t, dedup)
	if body["deduplicated"] != true {
		t.Fatalf("dedup body = %v", body)
	}
}

func TestIngestMediaOversizedAndQuotaModes(t *testing.T) {
	small := store.MediaConfig{QuotaBytes: 1700, MaxFileBytes: 64 << 10, EvictionPolicy: store.MediaPolicyReject}
	srv, _ := newServerWithMedia(t, "ingest-secret", "", false, small)
	huge := pngBytes(5, (64<<10)+1)
	rr := do(srv, http.MethodPut, "/api/ingest/media/"+shaHex(huge), requestOptions{token: "ingest-secret", contentType: "image/png", body: huge})
	if rr.Code != http.StatusRequestEntityTooLarge {
		t.Fatalf("oversized = %d, want 413", rr.Code)
	}

	a := pngBytes(6, 900)
	b := pngBytes(7, 900)
	if rr := do(srv, http.MethodPut, "/api/ingest/media/"+shaHex(a), requestOptions{token: "ingest-secret", contentType: "image/png", body: a}); rr.Code != http.StatusOK {
		t.Fatalf("first upload = %d", rr.Code)
	}
	rr = do(srv, http.MethodPut, "/api/ingest/media/"+shaHex(b), requestOptions{token: "ingest-secret", contentType: "image/png", body: b})
	if rr.Code != http.StatusInsufficientStorage || !strings.Contains(rr.Body.String(), "media_quota_exceeded") {
		t.Fatalf("reject mode = %d: %s", rr.Code, rr.Body.String())
	}
	if rr := doJSON(t, srv, http.MethodGet, "/metrics", "", nil); rr.Code != http.StatusUnauthorized {
		t.Fatalf("metrics without auth = %d", rr.Code)
	}
	metrics := do(srv, http.MethodGet, "/metrics", requestOptions{token: "ingest-secret"})
	if metrics.Code != http.StatusOK || !strings.Contains(metrics.Body.String(), "fleet_board_media_quota_rejections_total 1") {
		t.Fatalf("metrics = %d: %s", metrics.Code, metrics.Body.String())
	}

	evictCfg := store.MediaConfig{QuotaBytes: 2048, MaxFileBytes: 64 << 10, EvictionPolicy: store.MediaPolicyEvict}
	evictSrv, _ := newServerWithMedia(t, "ingest-secret", "", false, evictCfg)
	c := pngBytes(8, 900)
	d := pngBytes(9, 900)
	e := pngBytes(10, 900)
	for _, data := range [][]byte{c, d, e} {
		rr := do(evictSrv, http.MethodPut, "/api/ingest/media/"+shaHex(data), requestOptions{token: "ingest-secret", contentType: "image/png", body: data})
		if rr.Code != http.StatusOK {
			t.Fatalf("evict upload = %d: %s", rr.Code, rr.Body.String())
		}
	}
	evictMetrics := do(evictSrv, http.MethodGet, "/metrics", requestOptions{token: "ingest-secret"})
	if !strings.Contains(evictMetrics.Body.String(), "fleet_board_media_evictions_total 1") {
		t.Fatalf("eviction metrics = %s", evictMetrics.Body.String())
	}
}

func TestMediaGetHeadersAnd304(t *testing.T) {
	srv, _ := newServerWithMedia(t, "ingest-secret", "ui-secret", false, store.DefaultMediaConfig())
	data := pngBytes(11, 128)
	sha := shaHex(data)
	if rr := do(srv, http.MethodPut, "/api/ingest/media/"+sha, requestOptions{
		token: "ingest-secret", contentType: "image/png", body: data,
		headers: map[string]string{"X-Media-Name": `evil";.png`},
	}); rr.Code != http.StatusOK {
		t.Fatalf("upload = %d", rr.Code)
	}
	login := loginJSON(srv, "ui-secret", requestOptions{})
	cookie := responseCookie(t, login, sessionCookieName)

	rr := do(srv, http.MethodGet, "/api/media/"+sha, requestOptions{cookie: cookie})
	if rr.Code != http.StatusOK {
		t.Fatalf("media get = %d: %s", rr.Code, rr.Body.String())
	}
	if got := rr.Header().Get("Cache-Control"); got != "private, max-age=86400, immutable" {
		t.Fatalf("Cache-Control = %q", got)
	}
	if got := rr.Header().Get("X-Content-Type-Options"); got != "nosniff" {
		t.Fatalf("nosniff = %q", got)
	}
	if got := rr.Header().Get("Content-Security-Policy"); got != "default-src 'none'; sandbox" {
		t.Fatalf("media CSP = %q", got)
	}
	if got := rr.Header().Get("ETag"); got != `"`+sha+`"` {
		t.Fatalf("ETag = %q", got)
	}
	if got := rr.Header().Get("Content-Disposition"); !strings.Contains(got, "inline; filename=") || strings.ContainsAny(got, "\r\n") {
		t.Fatalf("Content-Disposition = %q", got)
	}

	notModified := do(srv, http.MethodGet, "/api/media/"+sha, requestOptions{
		cookie: cookie, headers: map[string]string{"If-None-Match": `"` + sha + `"`},
	})
	if notModified.Code != http.StatusNotModified {
		t.Fatalf("304 = %d", notModified.Code)
	}
	if rr := do(srv, http.MethodGet, "/api/media/not-a-sha", requestOptions{cookie: cookie}); rr.Code != http.StatusBadRequest {
		t.Fatalf("invalid sha = %d", rr.Code)
	}
	if rr := do(srv, http.MethodGet, "/api/media/"+shaHex(pngBytes(12, 8)), requestOptions{cookie: cookie}); rr.Code != http.StatusNotFound {
		t.Fatalf("missing media = %d", rr.Code)
	}
}

func TestMediaCheckAndMetrics(t *testing.T) {
	srv, _ := newServerWithMedia(t, "ingest-secret", "ui-secret", false, store.DefaultMediaConfig())
	data := pngBytes(13, 64)
	sha := shaHex(data)
	if rr := do(srv, http.MethodPut, "/api/ingest/media/"+sha, requestOptions{token: "ingest-secret", contentType: "image/png", body: data}); rr.Code != http.StatusOK {
		t.Fatalf("upload = %d", rr.Code)
	}
	missingSha := shaHex(pngBytes(14, 64))
	rr := doJSON(t, srv, http.MethodPost, "/api/ingest/media/check", "ingest-secret", map[string]any{
		"hashes": []string{sha, missingSha},
	})
	if rr.Code != http.StatusOK {
		t.Fatalf("check = %d: %s", rr.Code, rr.Body.String())
	}
	body := decode[map[string]any](t, rr)
	missing, _ := body["missing"].([]any)
	if len(missing) != 1 || missing[0] != missingSha || body["existing_count"] != float64(1) {
		t.Fatalf("check body = %v", body)
	}

	if rr := doJSON(t, srv, http.MethodPost, "/api/ingest/media/check", "", map[string]any{"hashes": []string{sha}}); rr.Code != http.StatusUnauthorized {
		t.Fatalf("check unauth = %d", rr.Code)
	}
	login := loginJSON(srv, "ui-secret", requestOptions{})
	cookie := responseCookie(t, login, sessionCookieName)
	if rr := do(srv, http.MethodGet, "/metrics", requestOptions{cookie: cookie}); rr.Code != http.StatusOK {
		t.Fatalf("metrics cookie = %d", rr.Code)
	}
	metrics := do(srv, http.MethodGet, "/metrics", requestOptions{cookie: cookie})
	text := metrics.Body.String()
	for _, want := range []string{"fleet_board_media_bytes", "fleet_board_media_count", "fleet_board_media_quota_bytes"} {
		if !strings.Contains(text, want) {
			t.Fatalf("metrics missing %s: %s", want, text)
		}
	}
}
