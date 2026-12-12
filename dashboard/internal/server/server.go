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
	maxHostBodyBytes  = 2 << 20
	maxRadarBodyBytes = 1 << 20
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
	cfg        Config
	store      *store.Store
	index      []byte
	css        []byte
	js         []byte
	login      *template.Template
	sessionKey []byte
	limiter    *loginLimiter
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
	loginRaw, err := webui.WebFS.ReadFile("web/login.html")
	if err != nil {
		return nil, fmt.Errorf("read embedded login page: %w", err)
	}
	login, err := template.New("login").Parse(string(loginRaw))
	if err != nil {
		return nil, fmt.Errorf("parse login template: %w", err)
	}
	s := &Server{
		cfg:     cfg,
		store:   st,
		index:   index,
		css:     css,
		js:      js,
		login:   login,
		limiter: newLoginLimiter(),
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
		writeAsset(w, s.css, "text/css; charset=utf-8", "no-cache")
	case path == "/app.js":
		if !allow(w, r, http.MethodGet, http.MethodHead) {
			return
		}
		writeAsset(w, s.js, "text/javascript; charset=utf-8", "no-cache")
	case path == "/":
		if !allow(w, r, http.MethodGet, http.MethodHead) {
			return
		}
		writeAsset(w, s.index, "text/html; charset=utf-8", "no-cache")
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
		"default-src 'self'; style-src 'self'; script-src 'self'; connect-src 'self'; form-action 'self'")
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
		w.Header().Set("Allow", "POST, DELETE")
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
	writeJSON(w, http.StatusOK, map[string]any{
		"ok":                   true,
		"host_id":              snap.HostID,
		"synced_at_utc":        snap.SyncedAtUTC,
		"item_count":           len(snap.Items),
		"active_workers_total": snap.ActiveWorkersTotal,
		"bytes":                n,
	})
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
