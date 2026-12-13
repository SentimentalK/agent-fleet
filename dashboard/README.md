# fleet-board

Single-binary Go service for a multi-host Orca Items 5-column board plus a
weekly model-market radar view. Standard library only; the SPA is embedded with
`go:embed`, so there is no Node toolchain and no build step for the frontend.

## Run locally

```bash
cd dashboard
FLEET_DATA_DIR=../.runtime/fleet-data \
FLEET_INGEST_TOKEN=dev-token \
FLEET_UI_TOKEN=dev-ui-token \
FLEET_ADDR=127.0.0.1:8080 \
go run ./cmd/fleet-board
```

Open `http://127.0.0.1:8080/` and sign in with `dev-ui-token`. Leave
`FLEET_UI_TOKEN` unset to run the UI open for local development.

## Build

```bash
cd dashboard
CGO_ENABLED=0 GOOS=linux GOARCH=arm64 \
  go build -trimpath -ldflags="-s -w -X main.version=$(git rev-parse --short HEAD)" \
  -o ../.runtime/fleet-board-arm64 ./cmd/fleet-board
```

Container (multi-stage, distroless nonroot):

```bash
docker buildx build --platform linux/arm64 --load -f Dockerfile -t fleet-board:arm64 .
```

## Environment

| Variable | Default | Purpose |
| --- | --- | --- |
| `FLEET_ADDR` | `:8080` | Listen address |
| `FLEET_DATA_DIR` | `/data` | PVC mount; contains `hosts/`, `radar/`, `details/` and `media/` |
| `FLEET_MEDIA_QUOTA_BYTES` | `536870912` (512 MiB) | Hard cap for `media/objects/`. `0` disables uploads with `503 media_disabled` |
| `FLEET_MEDIA_MAX_FILE_BYTES` | `5242880` (5 MiB) | Per-screenshot cap, clamped to 64 KiB..20 MiB |
| `FLEET_MEDIA_EVICTION_POLICY` | `evict` | `evict` (orphans first, then oldest, down to 85% watermark) or `reject` (`507`) |
| `FLEET_INGEST_TOKEN` | _(empty)_ | Bearer token for `/api/ingest/*` and `/metrics`. Empty means ingest fails closed with `503` |
| `FLEET_UI_TOKEN` | _(empty)_ | Read-only UI access token. When set, the SPA and read APIs require a signed `fleet_session` cookie |
| `FLEET_UI_AUTH_REQUIRED` | `false` | `true`/`1` fails the UI closed with `503` when `FLEET_UI_TOKEN` is empty. Unset with an empty token leaves local dev open |
| `FLEET_SESSION_TTL_DAYS` | `30` | Session cookie lifetime in days |
| `FLEET_HOST_OFFLINE_SECONDS` | `600` | Heartbeat age after which a host is `offline` |
| `FLEET_SITE_TITLE` | `Fleet Board` | UI header title |
| `FLEET_GRAFANA_URL` | _(empty)_ | Optional Grafana link; hidden when empty |
| `FLEET_VERSION` | `dev` | Overridden with `-ldflags "-X main.version=..."` |

## HTTP API

Read routes (protected by the `fleet_session` cookie when `FLEET_UI_TOKEN` is set;
open only when UI auth is disabled for local dev):

| Method | Path | Notes |
| --- | --- | --- |
| `GET` | `/healthz` | Liveness (always unauthenticated for k3s probes) |
| `GET` | `/readyz` | Verifies the data directory is writable (always unauthenticated) |
| `GET` | `/` | Embedded SPA, or the login page when there is no valid session |
| `GET` | `/item/{host_id}/{number}` | Standalone ticket detail page. Unauthenticated requests get the styled login page with `next` set to this path |
| `GET` | `/markdown.js` | Embedded zero-build XSS-safe Markdown renderer |
| `GET` | `/api/config` | Site title, Grafana URL, host counts, latest radar week, `ui_auth_enabled` |
| `GET` | `/api/status` | Status summary plus live `media` quota usage |
| `GET` | `/api/board` | Merged multi-host board (`Cache-Control: no-store`) |
| `GET` | `/api/items/{host_id}/{number}` | Live board item merged with stored detail; `detail_available:false` before first sync |
| `GET` | `/api/media/{sha256}` | Cookie-gated image blob (`private, max-age=86400, immutable`, `nosniff`, sandbox CSP, `ETag`/`304`) |
| `GET` | `/api/radar/weeks` | Stored weeks, newest first |
| `GET` | `/api/radar/latest` | Latest radar snapshot |
| `GET` | `/api/radar/{YYYY-Www}` | One radar snapshot |
| `GET` | `/metrics` | Prometheus text format; Bearer `FLEET_INGEST_TOKEN` or `fleet_session` |

Unauthenticated read APIs return `401` JSON with
`{"error":{"code":"unauthorized","message":"sign in required"}}` and never send
a `WWW-Authenticate: Basic` challenge.

UI authentication routes:

| Method | Path | Notes |
| --- | --- | --- |
| `GET` | `/login` | Styled single-token login page (same embedded design system) |
| `POST` | `/auth/login` | JSON `{"token":"...","next":"/item/host/1"}` or form `token=...&next=...`; sets `fleet_session` and `303` redirects to a strictly validated same-origin item path (or `/`); `401` on a wrong token, `429` after 10 attempts/min per IP |
| `POST` | `/auth/logout` | Clears `fleet_session` (`Max-Age=-1`) and returns `200 {"ok":true}` |

The session cookie is `HttpOnly`, `Path=/`, `SameSite=Lax`, `Max-Age` from
`FLEET_SESSION_TTL_DAYS`, and `Secure` behind TLS or
`X-Forwarded-Proto: https`. Its value is
`v1.<exp_unix>.<hex_hmac>` signed with
`HMAC-SHA256(SHA256("fleet-ui-session-v1:" + FLEET_UI_TOKEN))`, so rotating
`FLEET_UI_TOKEN` invalidates every existing session. When
`FLEET_UI_AUTH_REQUIRED=true` and `FLEET_UI_TOKEN` is empty, the UI and read
routes fail closed with `503` instead of opening.

Ingest routes (Bearer authenticated inside the app, never BasicAuth, and
independent of `FLEET_UI_TOKEN`):

| Method | Path | Body limit |
| --- | --- | --- |
| `POST` | `/api/ingest/hosts/{host_id}/items` | 2 MiB; response adds `detail_versions` and `media` usage |
| `DELETE` | `/api/ingest/hosts/{host_id}` | Removes the host snapshot and `details/{host_id}/` |
| `PUT` | `/api/ingest/hosts/{host_id}/items/{number}/detail` | 1 MiB; schema-v1 normalized timeline, report and references |
| `POST` | `/api/ingest/media/check` | 256 KiB; `{"hashes":[...]}` up to 500 → `{"missing":[...]}` |
| `PUT` | `/api/ingest/media/{sha256}` | `FLEET_MEDIA_MAX_FILE_BYTES`; raw bytes only after magic-byte and SHA-256 validation |
| `POST` | `/api/ingest/radar/{YYYY-Www}` | 1 MiB |

Errors use `{"error":{"code":"...","message":"..."}}`. All responses carry
`X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`,
`X-Robots-Tag: noindex, nofollow`, `X-Frame-Options: DENY`, and a strict CSP
(`default-src 'self'; img-src 'self'; style-src 'self'; script-src 'self';
connect-src 'self'; form-action 'self'; object-src 'none'; base-uri 'self';
frame-ancestors 'none'`). Media responses override CSP with
`default-src 'none'; sandbox`.

Media uploads reject anything that is not PNG/JPEG/WebP/GIF (SVG is explicitly
unsupported), verify `sha256(body)` against the path, deduplicate existing
blobs, and enforce the quota with deterministic eviction or hard rejection.

## Storage

```text
/data/
├── hosts/
│   ├── <host_id>.json
│   └── ...
├── details/
│   └── <host_id>/
│       └── <number>.json
├── radar/
│   └── YYYY-Www.json
└── media/
    ├── index.json
    └── objects/
        └── <sha256[0:2]>/
            └── <sha256>.<png|jpg|webp|gif>
```

Startup reconciles `media/index.json` with the blobs on disk (removing leftover
`.tmp-*`, dropping missing entries, adopting valid unindexed blobs using mtime).
Eviction uses referenced hashes scanned from `details/*/*.json`, so unreferenced
orphans go first and referenced blobs are removed oldest-first down to the 85%
watermark. `/metrics` exposes `fleet_board_media_bytes`,
`fleet_board_media_count`, `fleet_board_media_quota_bytes`,
`fleet_board_media_usage_ratio`, eviction/rejection counters, and host/item
gauges.

Each host writes only its own file, so a sleeping or offline host never erases
another host's cards. Writes use a temporary file in the same directory, `fsync`,
and `os.Rename`. Reads merge all valid host files and derive
`online`/`offline` plus per-card `working`/`idle`/`stale_working`/`host_offline`
from the snapshot age at request time.

Card identity is `"{host_id}:{uid}"`, so equal per-host item numbers never
collide. Item timestamps are RFC 3339 UTC strings.

## Tests

```bash
go vet ./...
go test -race ./...
```

Coverage includes multi-host number collisions, the exact offline threshold
boundary, `stale_working` downgrade, path-traversal rejection on host IDs and
weeks, Bearer fail-closed behavior, body limits, URL sanitation, radar schema
validation, UI fail-closed misconfiguration, login page rendering, session
cookie signing/rotation, login rate limiting, logout, and separation of
`FLEET_UI_TOKEN` from `FLEET_INGEST_TOKEN`.
