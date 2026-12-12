// Command fleet-board serves the multi-host Orca board and weekly model radar.
package main

import (
	"context"
	"errors"
	"log"
	"net/http"
	"os"
	"os/signal"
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

func main() {
	cfg := server.Config{
		Addr:           env("FLEET_ADDR", ":8080"),
		DataDir:        env("FLEET_DATA_DIR", "/data"),
		IngestToken:    os.Getenv("FLEET_INGEST_TOKEN"),
		OfflineSeconds: server.ParseOfflineSeconds(os.Getenv("FLEET_HOST_OFFLINE_SECONDS")),
		SiteTitle:      env("FLEET_SITE_TITLE", "Fleet Board"),
		GrafanaURL:     strings.TrimSpace(os.Getenv("FLEET_GRAFANA_URL")),
		Version:        version,
	}

	st, err := store.New(cfg.DataDir)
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
