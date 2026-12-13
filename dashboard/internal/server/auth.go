package server

import (
	"bytes"
	"crypto/hmac"
	"crypto/sha256"
	"crypto/subtle"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"mime"
	"net"
	"net/http"
	"net/url"
	"strconv"
	"strings"
	"sync"
	"time"
)

const (
	sessionCookieName = "fleet_session"
	sessionVersion    = "v1"
	sessionKeyPrefix  = "fleet-ui-session-v1:"
	defaultTTLDays    = 30
	maxLoginBodyBytes = 8 << 10

	loginAttemptsPerMinute = 10
	loginWindow            = time.Minute
	maxLoginBuckets        = 4096
)

// deriveSessionKey binds every session to FLEET_UI_TOKEN: rotating the token
// changes the HMAC key and invalidates all previously issued cookies.
func deriveSessionKey(token string) []byte {
	sum := sha256.Sum256([]byte(sessionKeyPrefix + token))
	return sum[:]
}

func (s *Server) sessionTTL() time.Duration {
	days := s.cfg.SessionTTLDays
	if days <= 0 {
		days = defaultTTLDays
	}
	return time.Duration(days) * 24 * time.Hour
}

func signSession(key []byte, exp int64) []byte {
	mac := hmac.New(sha256.New, key)
	_, _ = fmt.Fprintf(mac, "%s.%d", sessionVersion, exp)
	return mac.Sum(nil)
}

func sessionValue(key []byte, exp int64) string {
	return fmt.Sprintf("%s.%d.%s", sessionVersion, exp, hex.EncodeToString(signSession(key, exp)))
}

func (s *Server) uiAuthEnabled() bool {
	return s.cfg.UIToken != "" || s.cfg.UIAuthRequired
}

func (s *Server) uiAuthMisconfigured() bool {
	return s.cfg.UIToken == "" && s.cfg.UIAuthRequired
}

// uiAuthMisconfigExempt lists routes that keep working for k3s probes and
// machine ingest even when the UI token is required but missing.
func uiAuthMisconfigExempt(path string) bool {
	return path == "/healthz" || path == "/readyz" || path == "/metrics" || strings.HasPrefix(path, "/api/ingest/")
}

// gateUI enforces UI sessions for the SPA and every read API. When a session
// is missing, GET / serves the styled login page instead of a BasicAuth
// challenge; API calls get 401 JSON with no WWW-Authenticate header.
func (s *Server) gateUI(w http.ResponseWriter, r *http.Request) bool {
	path := r.URL.Path
	switch {
	case path == "/healthz", path == "/readyz",
		path == "/login", path == "/auth/login", path == "/auth/logout",
		path == "/styles.css", path == "/app.js", path == "/markdown.js":
		return true
	case path == "/metrics":
		// The handler enforces Bearer-or-cookie auth itself.
		return true
	case strings.HasPrefix(path, "/api/ingest/"):
		return true
	}
	if !s.uiAuthEnabled() || s.sessionValid(r) {
		return true
	}
	if path == "/" {
		s.writeLoginPage(w, http.StatusOK, "", "/")
		return false
	}
	if strings.HasPrefix(path, "/item/") {
		if _, _, ok := parseItemPath(path); !ok {
			writeError(w, http.StatusNotFound, "not_found", "unknown route")
			return false
		}
		s.writeLoginPage(w, http.StatusOK, "", path)
		return false
	}
	writeError(w, http.StatusUnauthorized, "unauthorized", "sign in required")
	return false
}

func (s *Server) sessionValid(r *http.Request) bool {
	if len(s.sessionKey) == 0 {
		return false
	}
	cookie, err := r.Cookie(sessionCookieName)
	if err != nil {
		return false
	}
	parts := strings.Split(cookie.Value, ".")
	if len(parts) != 3 || parts[0] != sessionVersion {
		return false
	}
	exp, err := strconv.ParseInt(parts[1], 10, 64)
	if err != nil || exp <= time.Now().Unix() {
		return false
	}
	given, err := hex.DecodeString(parts[2])
	if err != nil {
		return false
	}
	return subtle.ConstantTimeCompare(given, signSession(s.sessionKey, exp)) == 1
}

func requestIsHTTPS(r *http.Request) bool {
	if r.TLS != nil {
		return true
	}
	proto := strings.TrimSpace(strings.Split(r.Header.Get("X-Forwarded-Proto"), ",")[0])
	return strings.EqualFold(proto, "https")
}

func (s *Server) setSessionCookie(w http.ResponseWriter, r *http.Request) {
	ttl := s.sessionTTL()
	http.SetCookie(w, &http.Cookie{
		Name:     sessionCookieName,
		Value:    sessionValue(s.sessionKey, time.Now().Add(ttl).Unix()),
		Path:     "/",
		MaxAge:   int(ttl / time.Second),
		HttpOnly: true,
		Secure:   requestIsHTTPS(r),
		SameSite: http.SameSiteLaxMode,
	})
}

// clearSessionCookie writes the deletion cookie by hand so the wire format is
// exactly Max-Age=-1 (http.SetCookie normalizes negative MaxAge to 0).
func (s *Server) clearSessionCookie(w http.ResponseWriter, r *http.Request) {
	value := sessionCookieName + "=; Path=/; Max-Age=-1; Expires=Thu, 01 Jan 1970 00:00:00 GMT; HttpOnly; SameSite=Lax"
	if requestIsHTTPS(r) {
		value += "; Secure"
	}
	w.Header().Add("Set-Cookie", value)
}

func isJSONRequest(r *http.Request) bool {
	mediaType, _, err := mime.ParseMediaType(r.Header.Get("Content-Type"))
	return err == nil && mediaType == "application/json"
}

func isFormRequest(r *http.Request) bool {
	mediaType, _, err := mime.ParseMediaType(r.Header.Get("Content-Type"))
	return err == nil && mediaType == "application/x-www-form-urlencoded"
}

func constantTimeEqual(a, b string) bool {
	ah := sha256.Sum256([]byte(a))
	bh := sha256.Sum256([]byte(b))
	return subtle.ConstantTimeCompare(ah[:], bh[:]) == 1
}

func parseLoginToken(w http.ResponseWriter, r *http.Request) (token, next string, isForm bool, err error) {
	r.Body = http.MaxBytesReader(w, r.Body, maxLoginBodyBytes)
	if isJSONRequest(r) {
		var payload struct {
			Token string `json:"token"`
			Next  string `json:"next"`
		}
		if err := json.NewDecoder(r.Body).Decode(&payload); err != nil {
			return "", "", false, fmt.Errorf("invalid JSON body")
		}
		return payload.Token, payload.Next, false, nil
	}
	body, err := io.ReadAll(r.Body)
	if err != nil {
		return "", "", true, fmt.Errorf("unable to read request body")
	}
	values, err := url.ParseQuery(string(body))
	if err != nil {
		return "", "", true, fmt.Errorf("invalid form body")
	}
	return values.Get("token"), values.Get("next"), true, nil
}

func clientIP(r *http.Request) string {
	if v := strings.TrimSpace(r.Header.Get("CF-Connecting-IP")); v != "" {
		return v
	}
	if v := r.Header.Get("X-Forwarded-For"); v != "" {
		if first := strings.TrimSpace(strings.Split(v, ",")[0]); first != "" {
			return first
		}
	}
	if host, _, err := net.SplitHostPort(r.RemoteAddr); err == nil {
		return host
	}
	return r.RemoteAddr
}

type loginBucket struct {
	start time.Time
	count int
}

type loginLimiter struct {
	mu      sync.Mutex
	buckets map[string]*loginBucket
	now     func() time.Time
}

func newLoginLimiter() *loginLimiter {
	return &loginLimiter{buckets: make(map[string]*loginBucket), now: time.Now}
}

func (l *loginLimiter) allow(ip string) bool {
	now := l.now()
	l.mu.Lock()
	defer l.mu.Unlock()
	bucket := l.buckets[ip]
	if bucket == nil || now.Sub(bucket.start) >= loginWindow {
		bucket = &loginBucket{start: now}
		l.buckets[ip] = bucket
	}
	bucket.count++
	if len(l.buckets) > maxLoginBuckets {
		for key, b := range l.buckets {
			if now.Sub(b.start) >= loginWindow {
				delete(l.buckets, key)
			}
		}
	}
	return bucket.count <= loginAttemptsPerMinute
}

type loginPageData struct {
	Error string
	Next  string
}

func (s *Server) writeLoginPage(w http.ResponseWriter, status int, message, next string) {
	var buf bytes.Buffer
	if err := s.login.Execute(&buf, loginPageData{Error: message, Next: safeNextPath(next)}); err != nil {
		writeError(w, http.StatusInternalServerError, "template_error", "unable to render login page")
		return
	}
	w.Header().Set("Content-Type", "text/html; charset=utf-8")
	w.Header().Set("Cache-Control", "no-store")
	w.WriteHeader(status)
	_, _ = w.Write(buf.Bytes())
}

func (s *Server) handleLoginPage(w http.ResponseWriter, r *http.Request) {
	if !allow(w, r, http.MethodGet, http.MethodHead) {
		return
	}
	next := safeNextPath(r.URL.Query().Get("next"))
	if !s.uiAuthEnabled() || s.sessionValid(r) {
		w.Header().Set("Location", next)
		w.WriteHeader(http.StatusSeeOther)
		return
	}
	s.writeLoginPage(w, http.StatusOK, "", next)
}

func (s *Server) handleLogin(w http.ResponseWriter, r *http.Request) {
	if !allow(w, r, http.MethodPost) {
		return
	}
	if !s.uiAuthEnabled() {
		writeError(w, http.StatusServiceUnavailable, "ui_auth_disabled", "FLEET_UI_TOKEN is not configured")
		return
	}
	if !s.limiter.allow(clientIP(r)) {
		if isJSONRequest(r) {
			writeError(w, http.StatusTooManyRequests, "rate_limited", "too many login attempts, try again shortly")
			return
		}
		s.writeLoginPage(w, http.StatusTooManyRequests, "Too many attempts. Wait a minute and try again.", "")
		return
	}
	token, next, isForm, err := parseLoginToken(w, r)
	if err != nil {
		writeError(w, http.StatusBadRequest, "invalid_request", err.Error())
		return
	}
	next = safeNextPath(next)
	if !constantTimeEqual(token, s.cfg.UIToken) {
		if isForm {
			s.writeLoginPage(w, http.StatusUnauthorized, "Invalid access token. Try again.", next)
			return
		}
		writeError(w, http.StatusUnauthorized, "unauthorized", "invalid access token")
		return
	}
	s.setSessionCookie(w, r)
	if isForm {
		w.Header().Set("Location", next)
		w.WriteHeader(http.StatusSeeOther)
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{"ok": true, "next": next})
}

func (s *Server) handleLogout(w http.ResponseWriter, r *http.Request) {
	if !allow(w, r, http.MethodPost) {
		return
	}
	s.clearSessionCookie(w, r)
	if isFormRequest(r) {
		w.Header().Set("Location", "/login")
		w.WriteHeader(http.StatusSeeOther)
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{"ok": true})
}
