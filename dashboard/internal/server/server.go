// Package server implements the fleet-board HTTP contract: read routes for the
// SPA, Bearer-authenticated ingest routes, probes, and hardened headers.
package server

import (
	"crypto/sha256"
	"crypto/subtle"
	"encoding/json"
	"errors"
	"fmt"
	"html/template"
	"io"
	"mime"
	"net/http"
	"strconv"
	"strings"
	"time"

	webui "fleet-board"
	"fleet-board/internal/model"
	"fleet-board/internal/store"
)

const (
	maxHostBodyBytes       = 2 << 20
	maxRadarBodyBytes      = 1 << 20
	maxDetailBodyBytes     = 1 << 20
	maxMediaCheckBodyBytes = 256 << 10
	maxMediaCheckHashes    = 500
)

// Config is the resolved process configuration.
type Config struct {
	Addr           string
	DataDir        string
	IngestToken    string
	OfflineSeconds int
	SiteTitle      string
	GrafanaURL     string
	Version        string

	// UIToken is the read-only UI access token (FLEET_UI_TOKEN). When set, all
	// UI and read routes require a signed session cookie.
	UIToken string
	// UIAuthRequired fails the UI closed with 503 when UIToken is empty.
	UIAuthRequired bool
	// SessionTTLDays is the session cookie lifetime; defaults to 30 days.
	SessionTTLDays int
}

// Server is the root http.Handler.
type Server struct {
	cfg             Config
	store           *store.Store
	index           []byte
	css             []byte
	js              []byte
	markdown        []byte
	cssVersion      string
	appVersion      string
	markdownVersion string
	login           *template.Template
	sessionKey      []byte
	limiter         *loginLimiter
}

// New loads the embedded assets and returns a ready handler.
func New(cfg Config, st *store.Store) (*Server, error) {
	index, err := webui.WebFS.ReadFile("web/index.html")
	if err != nil {
		return nil, fmt.Errorf("read embedded index: %w", err)
	}
	css, err := webui.WebFS.ReadFile("web/styles.css")
	if err != nil {
		return nil, fmt.Errorf("read embedded css: %w", err)
	}
	js, err := webui.WebFS.ReadFile("web/app.js")
	if err != nil {
		return nil, fmt.Errorf("read embedded js: %w", err)
	}
	markdown, err := webui.WebFS.ReadFile("web/markdown.js")
	if err != nil {
		return nil, fmt.Errorf("read embedded markdown renderer: %w", err)
	}
	loginRaw, err := webui.WebFS.ReadFile("web/login.html")
	if err != nil {
		return nil, fmt.Errorf("read embedded login page: %w", err)
	}
	login, err := template.New("login").Parse(string(loginRaw))
	if err != nil {
		return nil, fmt.Errorf("parse login template: %w", err)
	}
	cssVersion := assetVersion(css)
	appVersion := assetVersion(js)
	markdownVersion := assetVersion(markdown)
	indexHTML := strings.ReplaceAll(string(index), "__CSS_VERSION__", cssVersion)
	indexHTML = strings.ReplaceAll(indexHTML, "__MARKDOWN_VERSION__", markdownVersion)
	indexHTML = strings.ReplaceAll(indexHTML, "__APP_VERSION__", appVersion)
	for _, token := range []string{"__CSS_VERSION__", "__MARKDOWN_VERSION__", "__APP_VERSION__"} {
		if strings.Contains(indexHTML, token) {
			return nil, fmt.Errorf("index HTML contains unresolved asset version token %s", token)
		}
	}
	s := &Server{
		cfg:             cfg,
		store:           st,
		index:           []byte(indexHTML),
		css:             css,
		js:              js,
		markdown:        markdown,
		cssVersion:      cssVersion,
		appVersion:      appVersion,
		markdownVersion: markdownVersion,
		login:           login,
		limiter:         newLoginLimiter(),
	}
	if cfg.UIToken != "" {
		s.sessionKey = deriveSessionKey(cfg.UIToken)
	}
	return s, nil
}

// OfflineThreshold is the configured heartbeat cutoff.
func (s *Server) OfflineThreshold() time.Duration {
	secs := s.cfg.OfflineSeconds
	if secs <= 0 {
		secs = 600
	}
	return time.Duration(secs) * time.Second
}

func (s *Server) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	setSecurityHeaders(w)
	path := r.URL.Path

	if s.uiAuthMisconfigured() && !uiAuthMisconfigExempt(path) {
		writeError(w, http.StatusServiceUnavailable, "ui_auth_misconfigured",
			"FLEET_UI_TOKEN is required when FLEET_UI_AUTH_REQUIRED=true")
		return
	}
	if !s.gateUI(w, r) {
		return
	}

	switch {
	case path == "/healthz":
		s.handleHealthz(w, r)
	case path == "/readyz":
		s.handleReadyz(w, r)
	case path == "/login":
		s.handleLoginPage(w, r)
	case path == "/auth/login":
		s.handleLogin(w, r)
	case path == "/auth/logout":
		s.handleLogout(w, r)
	case path == "/styles.css":
		if !allow(w, r, http.MethodGet, http.MethodHead) {
			return
		}
		writeVersionedAsset(w, r, s.css, "text/css; charset=utf-8", s.cssVersion)
	case path == "/app.js":
		if !allow(w, r, http.MethodGet, http.MethodHead) {
			return
		}
		writeVersionedAsset(w, r, s.js, "text/javascript; charset=utf-8", s.appVersion)
	case path == "/markdown.js":
		if !allow(w, r, http.MethodGet, http.MethodHead) {
			return
		}
		writeVersionedAsset(w, r, s.markdown, "text/javascript; charset=utf-8", s.markdownVersion)
	case path == "/metrics":
		s.handleMetrics(w, r)
	case strings.HasPrefix(path, "/item/"):
		s.handleItemPage(w, r)
	case path == "/":
		if !allow(w, r, http.MethodGet, http.MethodHead) {
			return
		}
		writeAsset(w, s.index, "text/html; charset=utf-8", "no-cache")
	case strings.HasPrefix(path, "/api/items/"):
		s.handleItemDetail(w, r)
	case strings.HasPrefix(path, "/api/media/"):
		s.handleMedia(w, r)
	case strings.HasPrefix(path, "/api/ingest/media/"):
		s.handleIngestMedia(w, r)
	case path == "/api/config":
		s.handleConfig(w, r)
	case path == "/api/status":
		s.handleStatus(w, r)
	case path == "/api/board":
		s.handleBoard(w, r)
	case path == "/api/radar" || path == "/api/radar/latest":
		s.handleRadarWeek(w, r, "latest")
	case path == "/api/radar/weeks":
		s.handleRadarWeeks(w, r)
	case strings.HasPrefix(path, "/api/radar/"):
		s.handleRadarWeek(w, r, strings.TrimPrefix(path, "/api/radar/"))
	case strings.HasPrefix(path, "/api/ingest/hosts/"):
		s.handleIngestHost(w, r, strings.TrimPrefix(path, "/api/ingest/hosts/"))
	case strings.HasPrefix(path, "/api/ingest/radar/"):
		s.handleIngestRadar(w, r, strings.TrimPrefix(path, "/api/ingest/radar/"))
	default:
		writeError(w, http.StatusNotFound, "not_found", "unknown route")
	}
}

func setSecurityHeaders(w http.ResponseWriter) {
	h := w.Header()
	h.Set("X-Content-Type-Options", "nosniff")
	h.Set("Referrer-Policy", "no-referrer")
	h.Set("X-Robots-Tag", "noindex, nofollow")
	h.Set("X-Frame-Options", "DENY")
	h.Set("Permissions-Policy", "geolocation=(), camera=(), microphone=()")
	h.Set("Content-Security-Policy",
		"default-src 'self'; img-src 'self'; style-src 'self'; script-src 'self'; connect-src 'self'; form-action 'self'; object-src 'none'; base-uri 'self'; frame-ancestors 'none'")
}

func allow(w http.ResponseWriter, r *http.Request, methods ...string) bool {
	for _, m := range methods {
		if r.Method == m {
			return true
		}
	}
	w.Header().Set("Allow", strings.Join(methods, ", "))
	writeError(w, http.StatusMethodNotAllowed, "method_not_allowed", "method not allowed")
	return false
}

func writeAsset(w http.ResponseWriter, body []byte, contentType, cacheControl string) {
	w.Header().Set("Content-Type", contentType)
	w.Header().Set("Cache-Control", cacheControl)
	w.WriteHeader(http.StatusOK)
	_, _ = w.Write(body)
}

func writeVersionedAsset(w http.ResponseWriter, r *http.Request, body []byte, contentType, version string) {
	cacheControl := "no-cache"
	if version != "" && r.URL.Query().Get("v") == version {
		cacheControl = "public, max-age=31536000, immutable"
	}
	writeAsset(w, body, contentType, cacheControl)
}

func assetVersion(body []byte) string {
	sum := sha256.Sum256(body)
	return fmt.Sprintf("%x", sum[:6])
}

func writeJSON(w http.ResponseWriter, status int, v any) {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.WriteHeader(status)
	enc := json.NewEncoder(w)
	enc.SetEscapeHTML(true)
	_ = enc.Encode(v)
}

type errorBody struct {
	Error errorDetail `json:"error"`
}

type errorDetail struct {
	Code    string `json:"code"`
	Message string `json:"message"`
}

func writeError(w http.ResponseWriter, status int, code, message string) {
	writeJSON(w, status, errorBody{Error: errorDetail{Code: code, Message: message}})
}

func (s *Server) handleHealthz(w http.ResponseWriter, r *http.Request) {
	if !allow(w, r, http.MethodGet, http.MethodHead) {
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{"status": "ok", "version": s.cfg.Version})
}

func (s *Server) handleReadyz(w http.ResponseWriter, r *http.Request) {
	if !allow(w, r, http.MethodGet, http.MethodHead) {
		return
	}
	if err := s.store.Writable(); err != nil {
		writeJSON(w, http.StatusServiceUnavailable, map[string]any{
			"status":            "not_ready",
			"data_dir_writable": false,
			"error":             err.Error(),
		})
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{
		"status":            "ready",
		"data_dir_writable": true,
		"version":           s.cfg.Version,
	})
}

type configResponse struct {
	SiteTitle               string `json:"site_title"`
	GrafanaURL              string `json:"grafana_url"`
	Version                 string `json:"version"`
	HostCount               int    `json:"host_count"`
	OnlineHostCount         int    `json:"online_host_count"`
	LatestRadarWeek         string `json:"latest_radar_week"`
	OfflineThresholdSeconds int    `json:"offline_threshold_seconds"`
	UIAuthEnabled           bool   `json:"ui_auth_enabled"`
}

func (s *Server) configSnapshot(w http.ResponseWriter) (configResponse, bool) {
	board, err := s.store.Board(s.OfflineThreshold())
	if err != nil {
		writeError(w, http.StatusInternalServerError, "store_error", "unable to read host snapshots")
		return configResponse{}, false
	}
	online := 0
	for _, h := range board.Hosts {
		if h.OnlineState == "online" {
			online++
		}
	}
	latest := ""
	if w, err := s.store.LatestWeek(); err == nil {
		latest = w
	}
	return configResponse{
		SiteTitle:               s.cfg.SiteTitle,
		GrafanaURL:              s.cfg.GrafanaURL,
		Version:                 s.cfg.Version,
		HostCount:               len(board.Hosts),
		OnlineHostCount:         online,
		LatestRadarWeek:         latest,
		OfflineThresholdSeconds: int(s.OfflineThreshold() / time.Second),
		UIAuthEnabled:           s.uiAuthEnabled(),
	}, true
}

func (s *Server) handleConfig(w http.ResponseWriter, r *http.Request) {
	if !allow(w, r, http.MethodGet, http.MethodHead) {
		return
	}
	resp, ok := s.configSnapshot(w)
	if !ok {
		return
	}
	w.Header().Set("Cache-Control", "no-store")
	writeJSON(w, http.StatusOK, resp)
}

func (s *Server) handleStatus(w http.ResponseWriter, r *http.Request) {
	if !allow(w, r, http.MethodGet, http.MethodHead) {
		return
	}
	cfg, ok := s.configSnapshot(w)
	if !ok {
		return
	}
	stats := s.store.MediaStats()
	w.Header().Set("Cache-Control", "no-store")
	writeJSON(w, http.StatusOK, map[string]any{
		"status":                    "ok",
		"version":                   cfg.Version,
		"site_title":                cfg.SiteTitle,
		"grafana_url":               cfg.GrafanaURL,
		"host_count":                cfg.HostCount,
		"online_host_count":         cfg.OnlineHostCount,
		"offline_host_count":        cfg.HostCount - cfg.OnlineHostCount,
		"latest_radar_week":         cfg.LatestRadarWeek,
		"offline_threshold_seconds": cfg.OfflineThresholdSeconds,
		"generated_at_utc":          time.Now().UTC().Format(time.RFC3339),
		"media": map[string]any{
			"bytes":           stats.Bytes,
			"count":           stats.Count,
			"quota_bytes":     stats.QuotaBytes,
			"usage_ratio":     stats.UsageRatio,
			"eviction_policy": stats.EvictionPolicy,
		},
	})
}

func (s *Server) handleBoard(w http.ResponseWriter, r *http.Request) {
	if !allow(w, r, http.MethodGet, http.MethodHead) {
		return
	}
	board, err := s.store.Board(s.OfflineThreshold())
	if err != nil {
		writeError(w, http.StatusInternalServerError, "store_error", "unable to read host snapshots")
		return
	}
	w.Header().Set("Cache-Control", "no-store")
	writeJSON(w, http.StatusOK, board)
}

func (s *Server) handleRadarWeeks(w http.ResponseWriter, r *http.Request) {
	if !allow(w, r, http.MethodGet, http.MethodHead) {
		return
	}
	weeks, err := s.store.RadarWeeks()
	if err != nil {
		writeError(w, http.StatusInternalServerError, "store_error", "unable to read radar snapshots")
		return
	}
	latest := ""
	if len(weeks) > 0 {
		latest = weeks[0].Week
	}
	w.Header().Set("Cache-Control", "no-store")
	writeJSON(w, http.StatusOK, map[string]any{"latest": latest, "weeks": weeks})
}

func (s *Server) handleRadarWeek(w http.ResponseWriter, r *http.Request, week string) {
	if !allow(w, r, http.MethodGet, http.MethodHead) {
		return
	}
	if week != "latest" && !model.ValidWeek(week) {
		writeError(w, http.StatusBadRequest, "invalid_week", "week must be latest or YYYY-Www")
		return
	}
	radar, err := s.store.LoadRadar(week)
	if err != nil {
		if errors.Is(err, store.ErrNotFound) {
			writeError(w, http.StatusNotFound, "radar_not_found", "no radar snapshot for that week")
			return
		}
		writeError(w, http.StatusInternalServerError, "store_error", "unable to read radar snapshot")
		return
	}
	w.Header().Set("Cache-Control", "no-store")
	writeJSON(w, http.StatusOK, radar)
}

func (s *Server) handleIngestHost(w http.ResponseWriter, r *http.Request, rest string) {
	parts := strings.Split(rest, "/")
	if len(parts) == 0 || !model.ValidHostID(parts[0]) {
		writeError(w, http.StatusBadRequest, "invalid_host_id", "host_id must match ^[a-z0-9][a-z0-9_-]{0,31}$")
		return
	}
	hostID := parts[0]

	switch r.Method {
	case http.MethodPost:
		if len(parts) != 2 || parts[1] != "items" {
			writeError(w, http.StatusBadRequest, "invalid_path", "expected /api/ingest/hosts/{host_id}/items")
			return
		}
		if !s.requireBearer(w, r) {
			return
		}
		s.ingestHostItems(w, r, hostID)
	case http.MethodPut:
		if len(parts) != 4 || parts[1] != "items" || parts[3] != "detail" {
			writeError(w, http.StatusBadRequest, "invalid_path", "expected /api/ingest/hosts/{host_id}/items/{number}/detail")
			return
		}
		number, err := parseItemNumber(parts[2])
		if err != nil {
			writeError(w, http.StatusBadRequest, "invalid_number", "number must be in 1..9999999999")
			return
		}
		if !s.requireBearer(w, r) {
			return
		}
		s.ingestItemDetail(w, r, hostID, number)
	case http.MethodDelete:
		if len(parts) != 1 {
			writeError(w, http.StatusBadRequest, "invalid_path", "expected /api/ingest/hosts/{host_id}")
			return
		}
		if !s.requireBearer(w, r) {
			return
		}
		if err := s.store.DeleteHost(hostID); err != nil {
			if errors.Is(err, store.ErrNotFound) {
				writeError(w, http.StatusNotFound, "host_not_found", "unknown host_id")
				return
			}
			writeError(w, http.StatusInternalServerError, "store_error", "unable to delete host snapshot")
			return
		}
		writeJSON(w, http.StatusOK, map[string]any{"ok": true, "deleted_host_id": hostID})
	default:
		w.Header().Set("Allow", "POST, PUT, DELETE")
		writeError(w, http.StatusMethodNotAllowed, "method_not_allowed", "method not allowed")
	}
}

func (s *Server) ingestHostItems(w http.ResponseWriter, r *http.Request, hostID string) {
	var snap model.HostSnapshot
	if err := decodeJSON(w, r, maxHostBodyBytes, &snap); err != nil {
		writeDecodeError(w, err)
		return
	}
	if snap.HostID != hostID {
		writeError(w, http.StatusBadRequest, "host_id_mismatch", "body host_id must match the path host_id")
		return
	}
	if err := model.ValidateSnapshot(&snap); err != nil {
		writeError(w, http.StatusBadRequest, "invalid_payload", err.Error())
		return
	}
	n, err := s.store.SaveHost(&snap)
	if err != nil {
		writeError(w, http.StatusInternalServerError, "store_error", "unable to persist host snapshot")
		return
	}
	versions, err := s.store.HostDetailVersions(hostID)
	if err != nil {
		versions = map[string]int{}
	}
	stats := s.store.MediaStats()
	writeJSON(w, http.StatusOK, map[string]any{
		"ok":                   true,
		"host_id":              snap.HostID,
		"synced_at_utc":        snap.SyncedAtUTC,
		"item_count":           len(snap.Items),
		"active_workers_total": snap.ActiveWorkersTotal,
		"bytes":                n,
		"detail_versions":      versions,
		"media": map[string]any{
			"bytes":       stats.Bytes,
			"count":       stats.Count,
			"quota_bytes": stats.QuotaBytes,
		},
	})
}

func parseItemNumber(raw string) (int, error) {
	if len(raw) == 0 || len(raw) > 10 || raw[0] == '0' {
		return 0, fmt.Errorf("invalid item number")
	}
	number, err := strconv.Atoi(raw)
	if err != nil || number < 1 || number > 9999999999 {
		return 0, fmt.Errorf("invalid item number")
	}
	return number, nil
}

func (s *Server) handleIngestRadar(w http.ResponseWriter, r *http.Request, week string) {
	if !allow(w, r, http.MethodPost) {
		return
	}
	if !model.ValidWeek(week) {
		writeError(w, http.StatusBadRequest, "invalid_week", "week must match YYYY-Www")
		return
	}
	if !s.requireBearer(w, r) {
		return
	}
	var radar model.Radar
	if err := decodeJSON(w, r, maxRadarBodyBytes, &radar); err != nil {
		writeDecodeError(w, err)
		return
	}
	if radar.Week != week {
		writeError(w, http.StatusBadRequest, "week_mismatch", "body week must match the path week")
		return
	}
	if err := model.ValidateRadar(&radar); err != nil {
		writeError(w, http.StatusBadRequest, "invalid_payload", err.Error())
		return
	}
	n, err := s.store.SaveRadar(&radar)
	if err != nil {
		writeError(w, http.StatusInternalServerError, "store_error", "unable to persist radar snapshot")
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{
		"ok":          true,
		"week":        radar.Week,
		"model_count": len(radar.Models),
		"bytes":       n,
	})
}

func (s *Server) requireBearer(w http.ResponseWriter, r *http.Request) bool {
	if s.cfg.IngestToken == "" {
		writeError(w, http.StatusServiceUnavailable, "ingest_disabled", "FLEET_INGEST_TOKEN is not configured")
		return false
	}
	given := sha256.Sum256([]byte(r.Header.Get("Authorization")))
	want := sha256.Sum256([]byte("Bearer " + s.cfg.IngestToken))
	if subtle.ConstantTimeCompare(given[:], want[:]) != 1 {
		w.Header().Set("WWW-Authenticate", "Bearer")
		writeError(w, http.StatusUnauthorized, "unauthorized", "missing or invalid Bearer token")
		return false
	}
	return true
}

var (
	errUnsupportedMedia = errors.New("content type must be application/json")
	errBodyTooLarge     = errors.New("request body too large")
)

func decodeJSON(w http.ResponseWriter, r *http.Request, maxBytes int64, dst any) error {
	ct := r.Header.Get("Content-Type")
	if ct == "" {
		return errUnsupportedMedia
	}
	mediaType, _, err := mime.ParseMediaType(ct)
	if err != nil || mediaType != "application/json" {
		return errUnsupportedMedia
	}
	r.Body = http.MaxBytesReader(w, r.Body, maxBytes)
	dec := json.NewDecoder(r.Body)
	if err := dec.Decode(dst); err != nil {
		var tooLarge *http.MaxBytesError
		if errors.As(err, &tooLarge) {
			return errBodyTooLarge
		}
		return fmt.Errorf("invalid JSON: %w", err)
	}
	if err := dec.Decode(&struct{}{}); err != io.EOF {
		return fmt.Errorf("invalid JSON: trailing data")
	}
	return nil
}

func writeDecodeError(w http.ResponseWriter, err error) {
	switch {
	case errors.Is(err, errUnsupportedMedia):
		writeError(w, http.StatusUnsupportedMediaType, "unsupported_media_type", err.Error())
	case errors.Is(err, errBodyTooLarge):
		writeError(w, http.StatusRequestEntityTooLarge, "body_too_large", err.Error())
	default:
		writeError(w, http.StatusBadRequest, "invalid_json", err.Error())
	}
}

// ParseOfflineSeconds converts the env string, falling back to 600.
func ParseOfflineSeconds(raw string) int {
	v, err := strconv.Atoi(strings.TrimSpace(raw))
	if err != nil || v <= 0 || v > 86400 {
		return 600
	}
	return v
}

// ParseSessionTTLDays converts the env string, falling back to 30 days.
func ParseSessionTTLDays(raw string) int {
	v, err := strconv.Atoi(strings.TrimSpace(raw))
	if err != nil || v <= 0 {
		return defaultTTLDays
	}
	return v
}

// parseItemPath accepts exactly /item/<host_id>/<number> with a canonical
// positive number (no leading zero) and no trailing slash.
func parseItemPath(path string) (string, int, bool) {
	if !strings.HasPrefix(path, "/item/") {
		return "", 0, false
	}
	rest := strings.TrimPrefix(path, "/item/")
	parts := strings.Split(rest, "/")
	if len(parts) != 2 || !model.ValidHostID(parts[0]) {
		return "", 0, false
	}
	if len(parts[1]) == 0 || len(parts[1]) > 10 || parts[1][0] == '0' {
		return "", 0, false
	}
	number, err := strconv.Atoi(parts[1])
	if err != nil || number < 1 {
		return "", 0, false
	}
	return parts[0], number, true
}

// safeNextPath only allows "/" or a canonical item deep link.
func safeNextPath(raw string) string {
	if raw == "/" {
		return "/"
	}
	if strings.Contains(raw, "//") || strings.ContainsAny(raw, "\\\r\n") {
		return "/"
	}
	if _, _, ok := parseItemPath(raw); ok {
		return raw
	}
	return "/"
}

func (s *Server) handleItemPage(w http.ResponseWriter, r *http.Request) {
	if !allow(w, r, http.MethodGet, http.MethodHead) {
		return
	}
	if _, _, ok := parseItemPath(r.URL.Path); !ok {
		writeError(w, http.StatusNotFound, "not_found", "unknown route")
		return
	}
	writeAsset(w, s.index, "text/html; charset=utf-8", "no-cache")
}

func (s *Server) handleItemDetail(w http.ResponseWriter, r *http.Request) {
	if !allow(w, r, http.MethodGet, http.MethodHead) {
		return
	}
	rest := strings.TrimPrefix(r.URL.Path, "/api/items/")
	parts := strings.Split(rest, "/")
	if len(parts) != 2 {
		writeError(w, http.StatusBadRequest, "invalid_path", "expected /api/items/{host_id}/{number}")
		return
	}
	if !model.ValidHostID(parts[0]) {
		writeError(w, http.StatusBadRequest, "invalid_host_id", "host_id must match ^[a-z0-9][a-z0-9_-]{0,31}$")
		return
	}
	number, err := parseItemNumber(parts[1])
	if err != nil {
		writeError(w, http.StatusBadRequest, "invalid_number", "number must be in 1..9999999999")
		return
	}
	board, err := s.store.Board(s.OfflineThreshold())
	if err != nil {
		writeError(w, http.StatusInternalServerError, "store_error", "unable to read board")
		return
	}
	var found *model.BoardItem
	for i := range board.Items {
		if board.Items[i].HostID == parts[0] && board.Items[i].Number == number {
			found = &board.Items[i]
			break
		}
	}
	if found == nil {
		writeError(w, http.StatusNotFound, "item_not_found", "item not found on this host")
		return
	}
	resp := model.ItemDetailResponse{
		SchemaVersion:   model.SchemaVersion,
		GeneratedAtUTC:  time.Now().UTC().Format(time.RFC3339),
		DetailAvailable: false,
		Item:            *found,
	}
	detail, err := s.store.ItemDetail(parts[0], number)
	if err == nil {
		resp.Detail = detail
		resp.DetailAvailable = true
		s.markMediaAvailability(detail)
	} else if !errors.Is(err, store.ErrNotFound) {
		writeError(w, http.StatusInternalServerError, "store_error", "unable to read item detail")
		return
	}
	w.Header().Set("Cache-Control", "no-store")
	writeJSON(w, http.StatusOK, resp)
}

func (s *Server) markMediaAvailability(detail *model.ItemDetail) {
	mark := func(refs []model.MediaRef) {
		for i := range refs {
			if !refs[i].Available {
				continue
			}
			if !model.ValidSHA256(refs[i].SHA256) || !s.store.HasMedia(refs[i].SHA256) {
				refs[i].Available = false
				refs[i].Note = "evicted"
			}
		}
	}
	mark(detail.Media)
	if detail.DeliveryReport != nil {
		mark(detail.DeliveryReport.Images)
	}
	for i := range detail.Events {
		mark(detail.Events[i].Images)
	}
}

func (s *Server) handleMedia(w http.ResponseWriter, r *http.Request) {
	if !allow(w, r, http.MethodGet, http.MethodHead) {
		return
	}
	sha := strings.TrimPrefix(r.URL.Path, "/api/media/")
	if strings.Contains(sha, "/") || !model.ValidSHA256(sha) {
		writeError(w, http.StatusBadRequest, "invalid_sha256", "sha256 must match ^[0-9a-f]{64}$")
		return
	}
	entry, data, ok := s.store.MediaBlob(sha)
	if !ok {
		writeError(w, http.StatusNotFound, "media_not_found", "media blob is not stored")
		return
	}
	etag := `"` + sha + `"`
	h := w.Header()
	h.Set("ETag", etag)
	h.Set("Cache-Control", "private, max-age=86400, immutable")
	h.Set("Content-Security-Policy", "default-src 'none'; sandbox")
	h.Set("Content-Type", entry.MIME)
	name := store.SanitizeMediaName(entry.Name)
	if name == "" {
		name = sha + "." + entry.Ext
	}
	h.Set("Content-Disposition", `inline; filename="`+name+`"`)
	if inm := strings.TrimSpace(r.Header.Get("If-None-Match")); inm != "" && (inm == etag || inm == sha) {
		w.WriteHeader(http.StatusNotModified)
		return
	}
	w.WriteHeader(http.StatusOK)
	if r.Method != http.MethodHead {
		_, _ = w.Write(data)
	}
}

func (s *Server) handleIngestMedia(w http.ResponseWriter, r *http.Request) {
	rest := strings.TrimPrefix(r.URL.Path, "/api/ingest/media/")
	if rest == "check" {
		if !allow(w, r, http.MethodPost) {
			return
		}
		if !s.requireBearer(w, r) {
			return
		}
		s.handleMediaCheck(w, r)
		return
	}
	if !allow(w, r, http.MethodPut) {
		return
	}
	if strings.Contains(rest, "/") || !model.ValidSHA256(rest) {
		writeError(w, http.StatusBadRequest, "invalid_sha256", "sha256 must match ^[0-9a-f]{64}$")
		return
	}
	if !s.requireBearer(w, r) {
		return
	}
	s.ingestMediaPut(w, r, rest)
}

func (s *Server) handleMediaCheck(w http.ResponseWriter, r *http.Request) {
	var payload struct {
		Hashes []string `json:"hashes"`
	}
	if err := decodeJSON(w, r, maxMediaCheckBodyBytes, &payload); err != nil {
		writeDecodeError(w, err)
		return
	}
	if len(payload.Hashes) > maxMediaCheckHashes {
		writeError(w, http.StatusBadRequest, "too_many_hashes", "at most 500 hashes per request")
		return
	}
	for _, sha := range payload.Hashes {
		if !model.ValidSHA256(sha) {
			writeError(w, http.StatusBadRequest, "invalid_sha256", "hashes must match ^[0-9a-f]{64}$")
			return
		}
	}
	missing := s.store.MediaMissing(payload.Hashes)
	writeJSON(w, http.StatusOK, map[string]any{
		"missing":        missing,
		"existing_count": len(payload.Hashes) - len(missing),
		"media":          mediaJSON(s.store.MediaStats()),
	})
}

func (s *Server) ingestMediaPut(w http.ResponseWriter, r *http.Request, sha string) {
	maxBytes := s.store.MediaConfig().MaxFileBytes
	r.Body = http.MaxBytesReader(w, r.Body, maxBytes+1)
	data, err := io.ReadAll(r.Body)
	if err != nil {
		var tooLarge *http.MaxBytesError
		if errors.As(err, &tooLarge) {
			writeError(w, http.StatusRequestEntityTooLarge, "media_too_large", "upload exceeds FLEET_MEDIA_MAX_FILE_BYTES")
			return
		}
		writeError(w, http.StatusBadRequest, "invalid_body", "unable to read image body")
		return
	}
	if int64(len(data)) > maxBytes {
		writeError(w, http.StatusRequestEntityTooLarge, "media_too_large", "upload exceeds FLEET_MEDIA_MAX_FILE_BYTES")
		return
	}
	result, err := s.store.SaveMedia(sha, r.Header.Get("X-Media-Name"), data)
	if err != nil {
		switch {
		case errors.Is(err, store.ErrMediaDisabled):
			writeError(w, http.StatusServiceUnavailable, "media_disabled", "media storage is disabled")
		case errors.Is(err, store.ErrMediaQuotaExceeded):
			writeError(w, http.StatusInsufficientStorage, "media_quota_exceeded", "media quota exhausted")
		case errors.Is(err, store.ErrUnsupportedImage):
			writeError(w, http.StatusUnsupportedMediaType, "unsupported_image_format", "only PNG, JPEG, WebP and GIF images are accepted")
		case errors.Is(err, store.ErrMediaTooLarge):
			writeError(w, http.StatusRequestEntityTooLarge, "media_too_large", "upload exceeds FLEET_MEDIA_MAX_FILE_BYTES")
		case errors.Is(err, store.ErrSHA256Mismatch):
			writeError(w, http.StatusBadRequest, "sha256_mismatch", "body digest does not match the path sha256")
		default:
			writeError(w, http.StatusInternalServerError, "store_error", "unable to store media blob")
		}
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{
		"ok":            true,
		"sha256":        result.SHA256,
		"mime":          result.MIME,
		"bytes":         result.Bytes,
		"deduplicated":  result.Deduplicated,
		"evicted_count": result.EvictedCount,
		"media":         mediaJSON(result.Stats),
	})
}

func (s *Server) ingestItemDetail(w http.ResponseWriter, r *http.Request, hostID string, number int) {
	var detail model.ItemDetail
	if err := decodeJSON(w, r, maxDetailBodyBytes, &detail); err != nil {
		writeDecodeError(w, err)
		return
	}
	if detail.HostID != hostID {
		writeError(w, http.StatusBadRequest, "host_id_mismatch", "body host_id must match the path host_id")
		return
	}
	if detail.Number != number {
		writeError(w, http.StatusBadRequest, "number_mismatch", "body number must match the path number")
		return
	}
	if err := model.ValidateItemDetail(&detail); err != nil {
		writeError(w, http.StatusBadRequest, "invalid_payload", err.Error())
		return
	}
	n, err := s.store.SaveItemDetail(&detail)
	if err != nil {
		writeError(w, http.StatusInternalServerError, "store_error", "unable to persist item detail")
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{
		"ok":          true,
		"host_id":     detail.HostID,
		"number":      detail.Number,
		"version":     detail.Version,
		"event_count": len(detail.Events),
		"bytes":       n,
	})
}

func (s *Server) bearerValid(r *http.Request) bool {
	if s.cfg.IngestToken == "" {
		return false
	}
	given := sha256.Sum256([]byte(r.Header.Get("Authorization")))
	want := sha256.Sum256([]byte("Bearer " + s.cfg.IngestToken))
	return subtle.ConstantTimeCompare(given[:], want[:]) == 1
}

func (s *Server) handleMetrics(w http.ResponseWriter, r *http.Request) {
	if !allow(w, r, http.MethodGet, http.MethodHead) {
		return
	}
	if !s.bearerValid(r) && !s.sessionValid(r) {
		writeError(w, http.StatusUnauthorized, "unauthorized", "Bearer token or fleet_session required")
		return
	}
	stats := s.store.MediaStats()
	hosts, items := 0, 0
	if board, err := s.store.Board(s.OfflineThreshold()); err == nil {
		hosts = len(board.Hosts)
		items = len(board.Items)
	}
	var b strings.Builder
	fmt.Fprintf(&b, "# HELP fleet_board_media_bytes Total bytes stored in fleet-board media directory.\n")
	fmt.Fprintf(&b, "# TYPE fleet_board_media_bytes gauge\nfleet_board_media_bytes %d\n", stats.Bytes)
	fmt.Fprintf(&b, "# HELP fleet_board_media_count Total number of stored media files.\n")
	fmt.Fprintf(&b, "# TYPE fleet_board_media_count gauge\nfleet_board_media_count %d\n", stats.Count)
	fmt.Fprintf(&b, "# HELP fleet_board_media_quota_bytes Configured maximum bytes for media storage.\n")
	fmt.Fprintf(&b, "# TYPE fleet_board_media_quota_bytes gauge\nfleet_board_media_quota_bytes %d\n", stats.QuotaBytes)
	fmt.Fprintf(&b, "# HELP fleet_board_media_usage_ratio Ratio of used media bytes to quota bytes.\n")
	fmt.Fprintf(&b, "# TYPE fleet_board_media_usage_ratio gauge\nfleet_board_media_usage_ratio %g\n", stats.UsageRatio)
	fmt.Fprintf(&b, "# HELP fleet_board_media_evictions_total Total media files evicted due to quota enforcement.\n")
	fmt.Fprintf(&b, "# TYPE fleet_board_media_evictions_total counter\nfleet_board_media_evictions_total %d\n", stats.EvictionsTotal)
	fmt.Fprintf(&b, "# HELP fleet_board_media_evicted_bytes_total Total media bytes evicted due to quota enforcement.\n")
	fmt.Fprintf(&b, "# TYPE fleet_board_media_evicted_bytes_total counter\nfleet_board_media_evicted_bytes_total %d\n", stats.EvictedBytesTotal)
	fmt.Fprintf(&b, "# HELP fleet_board_media_quota_rejections_total Total media uploads rejected due to quota exhaustion.\n")
	fmt.Fprintf(&b, "# TYPE fleet_board_media_quota_rejections_total counter\nfleet_board_media_quota_rejections_total %d\n", stats.QuotaRejectionsTotal)
	fmt.Fprintf(&b, "# HELP fleet_board_hosts_total Total host snapshots stored.\n")
	fmt.Fprintf(&b, "# TYPE fleet_board_hosts_total gauge\nfleet_board_hosts_total %d\n", hosts)
	fmt.Fprintf(&b, "# HELP fleet_board_items_total Total Orca items stored across hosts.\n")
	fmt.Fprintf(&b, "# TYPE fleet_board_items_total gauge\nfleet_board_items_total %d\n", items)
	w.Header().Set("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
	w.WriteHeader(http.StatusOK)
	if r.Method != http.MethodHead {
		_, _ = io.WriteString(w, b.String())
	}
}

func mediaJSON(stats store.MediaStats) map[string]any {
	return map[string]any{
		"bytes":       stats.Bytes,
		"count":       stats.Count,
		"quota_bytes": stats.QuotaBytes,
	}
}
