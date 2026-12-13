// Command fleet-board serves the multi-host Orca board and weekly model radar.
package main

import (
	"context"
	"errors"
	"log"
	"net/http"
	"os"
	"os/signal"
	"strconv"
	"strings"
	"syscall"
	"time"

	"fleet-board/internal/server"
	"fleet-board/internal/store"
)

var version = "dev"

func env(key, fallback string) string {
	if v := strings.TrimSpace(os.Getenv(key)); v != "" {
		return v
	}
	return fallback
}

func envInt64(key string, fallback int64, min, max int64) int64 {
	raw := strings.TrimSpace(os.Getenv(key))
	if raw == "" {
		return fallback
	}
	v, err := strconv.ParseInt(raw, 10, 64)
	if err != nil || v < min || v > max {
		return fallback
	}
	return v
}

func envBool(key string) bool {
	switch strings.ToLower(strings.TrimSpace(os.Getenv(key))) {
	case "true", "1":
		return true
	default:
		return false
	}
}

func main() {
	cfg := server.Config{
		Addr:           env("FLEET_ADDR", ":8080"),
		DataDir:        env("FLEET_DATA_DIR", "/data"),
		IngestToken:    os.Getenv("FLEET_INGEST_TOKEN"),
		OfflineSeconds: server.ParseOfflineSeconds(os.Getenv("FLEET_HOST_OFFLINE_SECONDS")),
		SiteTitle:      env("FLEET_SITE_TITLE", "Fleet Board"),
		GrafanaURL:     strings.TrimSpace(os.Getenv("FLEET_GRAFANA_URL")),
		Version:        version,
		UIToken:        strings.TrimSpace(os.Getenv("FLEET_UI_TOKEN")),
		UIAuthRequired: envBool("FLEET_UI_AUTH_REQUIRED"),
		SessionTTLDays: server.ParseSessionTTLDays(os.Getenv("FLEET_SESSION_TTL_DAYS")),
	}

	mediaCfg := store.DefaultMediaConfig()
	mediaCfg.QuotaBytes = envInt64("FLEET_MEDIA_QUOTA_BYTES", mediaCfg.QuotaBytes, 0, 1<<40)
	mediaCfg.MaxFileBytes = envInt64("FLEET_MEDIA_MAX_FILE_BYTES", mediaCfg.MaxFileBytes, 64<<10, 20<<20)
	switch strings.ToLower(strings.TrimSpace(os.Getenv("FLEET_MEDIA_EVICTION_POLICY"))) {
	case store.MediaPolicyReject:
		mediaCfg.EvictionPolicy = store.MediaPolicyReject
	default:
		mediaCfg.EvictionPolicy = store.MediaPolicyEvict
	}

	st, err := store.New(cfg.DataDir, mediaCfg)
	if err != nil {
		log.Fatalf("fleet-board: init store: %v", err)
	}
	handler, err := server.New(cfg, st)
	if err != nil {
		log.Fatalf("fleet-board: init server: %v", err)
	}

	srv := &http.Server{
		Addr:              cfg.Addr,
		Handler:           handler,
		ReadHeaderTimeout: 5 * time.Second,
		ReadTimeout:       15 * time.Second,
		WriteTimeout:      15 * time.Second,
		IdleTimeout:       60 * time.Second,
		MaxHeaderBytes:    1 << 20,
	}

	errCh := make(chan error, 1)
	go func() {
		log.Printf("fleet-board %s listening on %s (data=%s)", version, cfg.Addr, cfg.DataDir)
		if cfg.IngestToken == "" {
			log.Printf("fleet-board: FLEET_INGEST_TOKEN is unset; ingest routes fail closed with 503")
		}
		log.Printf("fleet-board: media quota=%d bytes max_file=%d bytes eviction=%s",
			mediaCfg.QuotaBytes, mediaCfg.MaxFileBytes, mediaCfg.EvictionPolicy)
		switch {
		case cfg.UIToken != "":
			log.Printf("fleet-board: UI token auth enabled; sessions last %d day(s)", cfg.SessionTTLDays)
		case cfg.UIAuthRequired:
			log.Printf("fleet-board: FLEET_UI_AUTH_REQUIRED=true but FLEET_UI_TOKEN is unset; UI fails closed with 503")
		default:
			log.Printf("fleet-board: FLEET_UI_TOKEN is unset; UI auth disabled (local dev)")
		}
		if err := srv.ListenAndServe(); err != nil && !errors.Is(err, http.ErrServerClosed) {
			errCh <- err
		}
	}()

	stop := make(chan os.Signal, 1)
	signal.Notify(stop, syscall.SIGINT, syscall.SIGTERM)

	select {
	case sig := <-stop:
		log.Printf("fleet-board: received %s, shutting down", sig)
	case err := <-errCh:
		log.Fatalf("fleet-board: serve: %v", err)
	}

	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	if err := srv.Shutdown(ctx); err != nil {
		log.Printf("fleet-board: shutdown: %v", err)
	}
}
