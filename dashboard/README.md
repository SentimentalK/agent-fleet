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
| `FLEET_DATA_DIR` | `/data` | PVC mount; contains `hosts/` and `radar/` |
| `FLEET_INGEST_TOKEN` | _(empty)_ | Bearer token for `/api/ingest/*`. Empty means ingest fails closed with `503` |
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
| `GET` | `/api/config` | Site title, Grafana URL, host counts, latest radar week, `ui_auth_enabled` |
| `GET` | `/api/status` | Status summary alias used by the protected read ingress |
| `GET` | `/api/board` | Merged multi-host board (`Cache-Control: no-store`) |
| `GET` | `/api/radar/weeks` | Stored weeks, newest first |
| `GET` | `/api/radar/latest` | Latest radar snapshot |
| `GET` | `/api/radar/{YYYY-Www}` | One radar snapshot |

Unauthenticated read APIs return `401` JSON with
`{"error":{"code":"unauthorized","message":"sign in required"}}` and never send
a `WWW-Authenticate: Basic` challenge.

UI authentication routes:

| Method | Path | Notes |
| --- | --- | --- |
| `GET` | `/login` | Styled single-token login page (same embedded design system) |
| `POST` | `/auth/login` | JSON `{"token":"..."}` or form `token=...`; sets `fleet_session`; `401` on a wrong token, `429` after 10 attempts/min per IP |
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
| `POST` | `/api/ingest/hosts/{host_id}/items` | 2 MiB |
| `DELETE` | `/api/ingest/hosts/{host_id}` | — |
| `POST` | `/api/ingest/radar/{YYYY-Www}` | 1 MiB |

Errors use `{"error":{"code":"...","message":"..."}}`. All responses carry
`X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`,
`X-Robots-Tag: noindex, nofollow`, `X-Frame-Options: DENY`, and a strict CSP
(`default-src 'self'; style-src 'self'; script-src 'self'; connect-src 'self';
form-action 'self'`).

## Storage

```text
/data/
├── hosts/
│   ├── <host_id>.json
│   └── ...
└── radar/
    └── YYYY-Www.json
```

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
