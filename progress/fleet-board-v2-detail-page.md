# Stage-1 Design Blueprint: Fleet Board v2 — Standalone Item Detail Page, Rich Delivery Reports, Incremental Sync & Quota-Bounded Media

- **Status**: FROZEN (Stage-1 Brain Blueprint, ready for review & Stage-2 Hands execution)
- **Target Repo**: `agent-fleet` (`public`, Go stdlib single-binary + zero-build `go:embed` SPA + Python stdlib sync CLI)
- **Owner Decision Points**: **0 blockers** (all tradeoffs have clear, configurable defaults; see Section 10)

---

## 1. Goal & Scope

Upgrade Fleet Board from a sparse 5-column kanban board + cramped slide-over drawer into a **standalone-URL ticket acceptance surface** (`/item/<host>/<number>`) capable of serving as the single human-readable record for every Orca Item:

1. **Standalone Item Detail Page (`/item/<host>/<number>`)**: Clean, shareable, browser-back-friendly URL for deep links from Home Chat, preserving board filters/scroll on return, readable in 3 seconds on desktop and mobile.
2. **Rich Delivery Reports, Evidence Screenshots & Activity Timeline**: Surface the 5-part plain-language delivery report at the top when present, display uploaded Orca screenshot attachments in a thumbnail gallery + lightbox, aggregate clickable GitHub/live URLs, and render the complete approval & activity timeline with strict XSS-safe Markdown (zero raw HTML).
3. **Incremental Full-Detail Sync (`tools/sync_board.py`)**: Add `item.version`-keyed incremental `orca bot item show <n> --json` fetching and one-way SHA-256 deduplicated screenshot uploading, keeping steady-state 2-minute sync `< 2s`.
4. **Media Storage, Security & Disk-Safety Guardrails**: Store validated image blobs in the existing `fleet-board` PVC with strict Bearer write auth, cookie-only `private` read auth (`401` fail-closed), magic-byte validation, per-file size limit, configurable total quota, deterministic eviction, and VictoriaMetrics/Prometheus metrics.
5. **Chief Of Staff Writeback Convention (`bots/chief-of-staff/SOUL.md`)**: Single-source-of-truth delivery writeback into Orca Item comments + concise 2–3 line Home Chat summary with direct `/item/<host>/<number>` link.

### Explicit Non-Goals (Out of Scope for This Phase)
- Private Git Markdown backup/export repository (deferred to Phase 2).
- Deploying a separate Orca Bot instance on a cluster node (deferred).
- Adding Node.js, npm, webpack/Vite build steps, or third-party Go/Python dependencies (`go.mod` stays stdlib-only; `sync_board.py` stays Python stdlib + existing `probe.load_yaml`).
- Adding write/mutation actions (commenting, approving, changing status) from Fleet Board UI — Fleet Board remains strictly read-only for humans.
- Modifying external k3s deployment repositories in this ticket (required cluster manifest checks are documented in Section 9 as a separate deploy checklist).

---

## 2. Verified Live `orca bot item show <n> --json` Schema

Grounded via read-only inspection across all 29 live items (297 total events, 18 image attachments totaling `4.73 MiB` / ~`263 KiB` avg, `372.8 KiB` combined `item show` JSON, max 39 events on one item).

### 2.1 Measured CLI Latency
- `orca bot item list --bot "<bot>" --all --limit 100 --json` (29 items): **~685 ms**
- `orca bot item show <n> --json` (single item): **~700 ms** (~20–23s sequential for 29 items; ~3–5s at concurrency 4)
- **Implication**: Uncached `item show` on every 2-minute tick would violate the `< 2s` steady-state budget. `item.version`-keyed local caching + server version reconciliation is mandatory.

### 2.2 Observed Envelope & Top-Level Fields
```json
{
  "id": "<uuid>",
  "ok": true,
  "result": {
    "item": { "...22 fields, identical key set to `orca bot item list`..." },
    "events": [
      {
        "id": "e283",
        "kind": "commented",
        "actor": { "...actor object..." },
        "data": { "...kind-specific object..." },
        "at": 1797117133228
      }
    ]
  }
}
```
On error: `{"id": "<uuid>", "ok": false, "error": {"code": "...", "message": "..."}}`.

### 2.3 Observed `actor` Shapes
| `actor.kind` | Observed Fields | Normalized Author Label |
| --- | --- | --- |
| `"bot"` | `kind`, `botId`, `chatId` | Bot display name (from `item.owner.name` or `bot_name`) |
| `"owner"` | `kind` | `"Owner"` |
| `"orca"` | `kind`, `why` (e.g. `"wait"`) | `"Orca"` |

### 2.4 Observed `event.kind` Values & `data` Shapes
Events are ordered chronologically (oldest → newest) with monotonically increasing `id` (`"e1"`, `"e2"`, ...) and epoch-millisecond `at`.

| `event.kind` | Observed `data` Keys | Exact Meaning & Fields |
| --- | --- | --- |
| `"made"` | `title`, `status`, `doneMeans`, `description?` | Item created. |
| `"commented"` | `text`, `images?`, `ask?`, `answers?`, `requestId?`, `skipped?` | Free-form Markdown comment, delivery report, approval request, or owner approval reply (see below). |
| `"status"` | `from`, `to`, `note?`, `cause?`, `actsFor?` | State transition (e.g. `in_progress -> needs_you`, `needs_you -> in_progress` with `cause: "answer"`, `in_progress -> done` with `actsFor: [{"kind":"owner"}]`). |
| `"linked"` | `links`, `automations?` | Attached dispatches/automations: `links: ["dispatch:ctx_...", "automation:<uuid>"]`, optional `automations: [{id, name}]`. |
| `"wait_ended"` | `id`, `name`, `ending: {kind, at}`, `chatId`, `runId` | Scheduled wait/deadline fired by Orca. |

Unknown future `event.kind` values MUST be preserved gracefully as generic timeline notes (never crash or reject ingest).

### 2.5 Observed `commented` Sub-Structures
1. **Image attachments (`data.images`)**:
   ```json
   "images": [
     {
       "path": "~/.config/orca/agent-session-attachments/<uuid>/example-screenshot.png",
       "name": "example-screenshot.png",
       "bytes": 210503
     }
   ]
   ```
   > **Privacy invariant**: Local `path` values MUST be stripped in `sync_board.py` and NEVER transmitted to `fleet-board` or stored on the server PVC. Only `{sha256, name, bytes, mime, available}` cross the wire.
2. **Approval request (`data.ask`)**:
   ```json
   "ask": {
     "context": "Summary context paragraph...",
     "questions": [
       {
         "prompt": "Decision question?",
         "options": [
           {"label": "(Recommended) Option A"},
           {"label": "Option B"}
         ],
         "recommended": 0
       }
     ]
   }
   ```
3. **Owner approval answer (`data.answers`)**:
   ```json
   {
     "text": "Question prompt? → Selected option label",
     "requestId": "<uuid>",
     "answers": "e278",
     "skipped": ["Optional skipped prompt text"]
   }
   ```
   `data.answers` holds the event ID (e.g. `"e278"`) of the corresponding `ask` event.

### 2.6 Observed `item.links` Kinds
- `"dispatch"`: `{kind, ref, title, state, agent, host, startedAt, settledAt, report: {subject, body} | null, reason, latest, pr}`
- `"automation"`: `{kind, ref, name, active}`
- Plus `"pr"` and `"url"` already supported by `sync_board.py`.

---

## 3. UX & Information Architecture (`/item/<host>/<number>`)

### 3.1 Routing, Navigation & Return Behavior
- **Canonical URL**: `/item/<host>/<number>` (e.g. `/item/workstation-a/26`).
- **Card interaction on `/` (Board)**:
  - Replace `<article role="button">` drawer trigger with a card link (`<a class="card-link" href="/item/<host>/<number>">`) that intercepts unmodified primary clicks (`button === 0 && !metaKey && !ctrlKey && !shiftKey && !altKey`) via `history.pushState` so:
    - Normal click transitions instantaneously in-SPA without full reload, preserving all board filters (`host`, `project`, `search`, `showCanceled`, `mobileStatus`, `doneExpanded`) and saved window + per-column scroll positions.
    - Middle-click / Cmd+Click / right-click "Copy link address" work natively as standard browser links.
- **Browser Back & `← Back to Board`**:
  - `popstate` restores `#view-board` with exact previous filters and scroll offsets (also persisted in `sessionStorage` under `fleet_board_state_v2` as fallback).
  - Direct landing on `/item/<host>/<number>` (e.g. clicked from Home Chat) renders the detail page immediately by calling `GET /api/items/{host}/{number}` + `GET /api/config` (does NOT wait for `/api/board`); clicking `← Back to Board` navigates to `/` and loads `/api/board` on demand.
- **Drawer removal**: Remove `<aside id="drawer">` and `<div id="drawer-backdrop">` completely from `index.html`, `styles.css`, and `app.js` (replaced by `#view-item` and the screenshot `#lightbox` modal).
- **Deep-link authentication flow**:
  - Unauthenticated `GET /item/<host>/<number>` (matching strict path syntax) serves the styled login page (`200 text/html`, no `WWW-Authenticate`, zero store lookup so non-existent items cannot be enumerated) with `<input type="hidden" name="next" value="/item/<host>/<number>">`.
  - Submitting valid `FLEET_UI_TOKEN` via `POST /auth/login` sets `fleet_session` and responds `303 See Other` with `Location: /item/<host>/<number>` (after strict same-origin path allowlist validation; see Section 4.2).
  - If an active SPA session expires while viewing `/item/<host>/<number>`, `fetchJSON` redirects to `/login?next=<encoded-pathname>`.

### 3.2 Three-Second Visual Hierarchy (Desktop & Mobile)

Centered reading container: `max-width: 1120px; margin: 0 auto; padding: 1rem 1.25rem 3rem;`.

```text
Desktop (>= 1024px): Two-column asymmetric layout [ Main 1fr (~740px) | Sticky Sidebar 320px ]
+-----------------------------------------------------------------------------------+
| Topbar: [◈ Fleet Board]  [Tasks Board | Model Radar]  [Host summary] [Sign out]   |
+-----------------------------------------------------------------------------------+
| Breadcrumb: [← Back to Board]                          [Copy link] [Synced 1m ago]|
+-----------------------------------------------------------------------------------+
| HERO HEADER CARD                                                                  |
| [DONE] [#26] [● workstation-a] [● Working · agent (if live)]  [agent-fleet]       |
| Title (1.5rem bold, full wrap, never truncated)                                   |
| Created Dec 12 · Updated 4m ago · Closed Dec 12 · v14 · 14 events · 2 screenshots |
+-----------------------------------------------------------------------------------+
| (Conditional) ATTENTION BANNER: Needs Your Decision / Stale Working / Waiting On  |
+------------------------------------------------+----------------------------------+
| MAIN COLUMN                                    | RIGHT SIDEBAR (sticky)           |
| 1. PINNED DELIVERY REPORT (when present)       | A. LIVE & LINKED WORKERS         |
|    - Accent top border + "Delivery Report" tag |    - Live workers (green pulse)  |
|    - Safe Markdown body (5-part structure)     |    - Settled dispatches +        |
|    - Author + timestamp                        |      collapsible worker reports  |
| 2. EVIDENCE SCREENSHOT GALLERY (when present)  | B. CLICKABLE REFERENCES          |
|    - Responsive thumbnail grid (2-3 cols)      |    - Grouped: Live URLs, PRs,    |
|    - Click -> full-res Lightbox (←/→/Esc)      |      Commits/Tags, Other         |
|    - Missing/evicted -> graceful tile          |    - Auto-extracted from links   |
| 3. ORIGINAL GOAL & DONE MEANS                  |      & comment text              |
|    - Goal / Description (safe Markdown)        | C. TICKET METADATA               |
|    - Done Means / Oracle (safe Markdown)       |    - Host, Bot, Card Key,        |
| 4. FULL ACTIVITY & APPROVAL TIMELINE           |      Version, Timestamps         |
|    - Filter pills: [All] [Comments & Q&A]      |                                  |
|      [Status & Links] + [Oldest/Newest]        |                                  |
|    - Chronological cards:                      |                                  |
|      * Bot comment (+ inline thumbnails)       |                                  |
|      * Approval Ask (context + options list,   |                                  |
|        marking Recommended & chosen answer)    |                                  |
|      * Owner Decision (highlighted reply)      |                                  |
|      * Status transition pill                  |                                  |
|      * Linked dispatch / automation pill       |                                  |
+------------------------------------------------+----------------------------------+
```

**Mobile (`< 1024px`)**: Single-column stack in priority order:
1. Breadcrumb (`← Back` + `Copy link`)
2. Hero Header Card + Attention Banner (if active)
3. Pinned Delivery Report (if present)
4. Evidence Screenshot Gallery (2-col on tablet, 1-col on narrow phone, tap for full-screen Lightbox)
5. Clickable References (compact link list)
6. Original Goal & Done Means
7. Live & Linked Workers
8. Full Activity & Approval Timeline
9. Ticket Metadata (collapsed or compact footer card)

### 3.3 Graceful Degradation Rules
- **No delivery report yet (`planned` / `in_progress` / `waiting`)**: Omit the Pinned Delivery Report card completely so Original Goal & Done Means starts immediately above the fold.
- **Legacy `done` item without rich bot comment**: If `close_note` or a settled dispatch `report_body` exists, render a compact **"Completion Summary"** card using that text; otherwise omit cleanly.
- **Older host without detail sync (`detail_available: false`)**: Render header, Goal, Done Means, Links, and `recent_comments` from the board snapshot, plus a subtle muted note (`"Detailed timeline not yet synced from this host"`).
- **Item not found (`404`)**: Render a clean in-page "Item not found" state with a `← Back to Board` button (never a blank screen or raw JSON).
- **Evicted or unreadable screenshot (`available: false` or `<img>` `404`)**: Render a styled placeholder card (`"Screenshot unavailable · <filename>"`) instead of a broken image icon.

### 3.4 Deterministic Pinned Delivery Report Selection
Computed in `sync_board.py` and persisted as `ItemDetail.delivery_report` (also deterministic on the client if needed):
1. Candidate pool: events with `kind == "commented"`, `actor.kind == "bot"`, `ask == null`, and non-empty `text`.
2. **Priority 1 (Explicit marker — applies in ANY status including `needs_you` and `done`)**: Latest candidate whose `text` contains:
   - A heading matching `(?im)^#{1,4}\s*(delivery report|交付汇报)\b`, **OR**
   - At least 3 of the 5-part markers (`①`, `②`, `③`, `④`, `⑤`) or at least 3 of (`原始目标`, `交付物`, `客观证据`, `遗留风险`).
3. **Priority 2 (Done-item compatibility fallback for historical items)**: If `item.status == "done"` and Priority 1 did not match, pick the latest candidate with `len(text) >= 120` OR `len(images) > 0`.
4. **Priority 3 (Legacy fallback)**: If `item.status == "done"` and no candidate qualifies, use `close_note` (if non-empty) or latest settled dispatch `report_body` with `source: "close_note" | "dispatch_report"`.
5. **Otherwise**: `delivery_report = null`.

When a comment is pinned as the Delivery Report, it remains in chronological order in the Activity Timeline with a subtle `Pinned above` pill so history stays complete without confusion.

### 3.5 Safe Markdown Renderer (`dashboard/web/markdown.js`)
Zero external libraries; loaded via `<script src="/markdown.js" defer></script>` before `/app.js` (same `script-src 'self'` CSP).

**Non-negotiable XSS invariants**:
1. **Zero HTML string injection**: NEVER call `innerHTML`, `outerHTML`, `insertAdjacentHTML`, `document.write`, or `eval`. Every element is built via `document.createElement` and `document.createTextNode` / `.textContent`.
2. **Zero raw HTML passthrough**: Strings like `<script>alert(1)</script>`, `<img src=x onerror=alert(1)>`, or `<svg onload=...>` MUST render as literal visible text.
3. **Strict URL protocol allowlist**: Only `http:` and `https:` URLs validated via `new URL(raw)` become `<a href="..." target="_blank" rel="noopener noreferrer">`. `javascript:`, `data:`, `vbscript:`, `file:` render as plain text.
4. **No external `<img>` rendering**: Markdown image syntax `![alt](https://...)` renders as a safe external link (`[Image: alt]`), never an `<img>` element. Only verified same-origin `/api/media/<sha256>` attachments render `<img>`.

**Supported Markdown syntax (linear-time parser, no catastrophic backtracking)**:
- Block elements: `#`–`####` headings (mapped to `h3`–`h5` inside detail cards), fenced code blocks (```` ``` ````), `>` blockquotes, unordered (`- `, `* `) and ordered (`1. `) lists with 1-level nested sub-lists, horizontal rules (`---`), and paragraphs (single line breaks preserved as `<br>`).
- Inline elements (precedence order): inline code `` `...` `` → Markdown links `[label](url)` → bare `http(s)://...` URLs (trimming trailing prose punctuation `.,;:!?）)」』` and unmatched trailing `)`) → bold `**...**` → strikethrough `~~...~~` → italic `*...*` (NOT underscore `_..._` so `snake_case` tokens stay intact).

### 3.6 Rejected Alternatives & Rationale

| Decision Area | Rejected Alternative | Why Rejected | Chosen Design |
| --- | --- | --- | --- |
| Detail surface | Widen slide-over drawer to `50vw` | No shareable deep-link URL for Home Chat; cramped on laptops for screenshots + approval tables; poor mobile Back-gesture ergonomics; cannot open multiple tickets in tabs. | Dedicated `/item/<host>/<number>` SPA route with History API back/filter/scroll preservation and native `<a href>` link semantics. |
| Detail storage & API | Embed full `events` into `hosts/<host_id>.json` and `GET /api/board` | Payload grows past the `2 MiB` ingest cap as ticket count scales (~372 KB at 29 items → ~3.8 MiB at 300 items) and wastes bandwidth on every 60s board refresh and 2-min sync. | Lean `hosts/<host_id>.json` for board cards + per-item `details/<host_id>/<number>.json` pushed incrementally on `version` change, merged on `GET /api/items/{host}/{number}`. |
| Media backend | MinIO / S3 / SQLite blob store | Adds extra daemon, ops surface, or CGO/external Go dependency, breaking the single-binary Go stdlib stack. | Content-addressed flat files `media/objects/<2-hex>/<sha256>.<ext>` + atomic `media/index.json` on the existing PVC. |
| Media quota policy | Hard-reject only (`507`) | Once quota fills, brand-new acceptance screenshots fail until manual SSH cleanup. | Deterministic eviction default (`evict`: unreferenced orphans first, then oldest `created_at` down to 85% watermark) with `reject` opt-in env var. |
| Media read auth | Public `/api/media/<sha256>` or `Cache-Control: public` | Leaks private delivery screenshots if URL is logged/shared; allows CDN/proxy caching of private assets. | Cookie-gated `fleet_session` (`401` fail-closed), `Cache-Control: private, max-age=86400, immutable`, `nosniff`, sandbox CSP, SVG forbidden. |
| Markdown rendering | Bundle `marked` + `DOMPurify` or `innerHTML` | Requires Node/npm toolchain or risks XSS sanitizer bypasses. | ~200-line zero-dependency DOM-builder `web/markdown.js` (`createElement` + `textContent` only). |

---

## 4. Frozen Server & API Contracts (`dashboard/`)

### 4.1 Environment Variables (Additive; 100% Backward Compatible)

| Variable | Default | Validation / Range | Purpose |
| --- | --- | --- | --- |
| `FLEET_MEDIA_QUOTA_BYTES` | `536870912` (`512 MiB`) | `>= 0` (`0` disables media uploads with `503 media_disabled`) | Hard cap on total bytes stored under `<FLEET_DATA_DIR>/media/objects/` |
| `FLEET_MEDIA_MAX_FILE_BYTES` | `5242880` (`5 MiB`) | `65536` (`64 KiB`) .. `20971520` (`20 MiB`); invalid falls back to `5 MiB` | Max size of a single uploaded screenshot |
| `FLEET_MEDIA_EVICTION_POLICY` | `evict` | `evict` \| `reject` (invalid falls back to `evict`) | Behavior when an incoming upload would exceed `FLEET_MEDIA_QUOTA_BYTES` |

Existing env vars (`FLEET_ADDR`, `FLEET_DATA_DIR`, `FLEET_INGEST_TOKEN`, `FLEET_UI_TOKEN`, `FLEET_UI_AUTH_REQUIRED`, `FLEET_SESSION_TTL_DAYS`, `FLEET_HOST_OFFLINE_SECONDS`, `FLEET_SITE_TITLE`, `FLEET_GRAFANA_URL`, `FLEET_VERSION`) remain unchanged.

### 4.2 HTTP Route Matrix & Auth Boundaries

All error responses use the existing envelope `{"error":{"code":"...","message":"..."}}`.

#### HTML / Static Read Routes
| Method | Path | Auth | Behavior |
| --- | --- | --- | --- |
| `GET`, `HEAD` | `/` | `fleet_session` (when UI auth enabled) | Serves `index.html`; unauthenticated returns `200` styled login page. |
| `GET`, `HEAD` | `/item/{host_id}/{number}` | `fleet_session` (when UI auth enabled) | Path must match `ValidHostID(host_id)` and `number` in `1..9999999999` (else `404`). Authenticated: serves `index.html` (`Cache-Control: no-cache`). Unauthenticated: serves `200` styled login page with hidden `next="/item/{host_id}/{number}"` (never queries store before auth; never sends `WWW-Authenticate`). |
| `GET`, `HEAD` | `/login` | Public (503 if misconfigured) | Reads optional `?next=...`, validates via `safeNextPath`, renders login page. If already authenticated, `303` to `safeNextPath(next)`. |
| `POST` | `/auth/login` | Public (rate-limited 10/min/IP) | Accepts optional `next` form/JSON field; on form success redirects `303` to `safeNextPath(next)` (default `"/"`); JSON returns `200 {"ok":true,"next":"..."}`. |
| `GET`, `HEAD` | `/markdown.js` | Same as `/app.js`, `/styles.css` | Embedded zero-build Markdown renderer (`text/javascript; charset=utf-8`, `Cache-Control: no-cache`). |

**`safeNextPath(raw string) string` (Open-Redirect Guard)**:
- Returns `raw` ONLY if `raw == "/"` OR `raw` matches `^/item/[a-z0-9][a-z0-9_-]{0,31}/[1-9][0-9]{0,9}$`.
- Rejects anything containing `//`, `\`, `\r`, `\n`, scheme, query, or other paths → returns `"/"`.

#### Protected Read API & Media Routes (Strictly `fleet_session` Cookie; Fail-Closed `401`)
| Method | Path | Auth | Response / Notes |
| --- | --- | --- | --- |
| `GET`, `HEAD` | `/api/items/{host_id}/{number}` | `fleet_session` (`401` JSON unauth) | Validates `host_id` & positive `number` (`400` on invalid syntax). Looks up item in `hosts/<host_id>.json` (`404 item_not_found` if absent) and merges `details/<host_id>/<number>.json` if present (`detail_available: true|false`). For each `MediaRef` with `available: true`, checks in-memory media index in `O(1)` and marks `available: false, note: "evicted"` if the blob is no longer on disk. `Cache-Control: no-store`. |
| `GET`, `HEAD` | `/api/media/{sha256}` | `fleet_session` (`401` JSON unauth; NEVER public) | Validates `sha256` matches `^[0-9a-f]{64}$` (`400 invalid_sha256`). Missing blob → `404 media_not_found`. Supports `If-None-Match: "<sha256>"` → `304`. Headers: validated `Content-Type`, `ETag: "<sha256>"`, `Cache-Control: private, max-age=86400, immutable`, `Content-Disposition: inline; filename="<sanitized>"`, `X-Content-Type-Options: nosniff`, `Content-Security-Policy: default-src 'none'; sandbox`. |
| `GET`, `HEAD` | `/api/status` | `fleet_session` (`401` JSON unauth) | Existing fields PLUS additive `"media": {"bytes": int64, "count": int, "quota_bytes": int64, "usage_ratio": float64, "eviction_policy": string}`. |
| `GET`, `HEAD` | `/metrics` | Valid `FLEET_INGEST_TOKEN` Bearer **OR** valid `fleet_session` cookie (`401` otherwise; never public on internet ingress) | Prometheus text format `text/plain; version=0.0.4; charset=utf-8` (see Section 5.4). |

#### Ingest Routes (Strictly `FLEET_INGEST_TOKEN` Bearer; Fail-Closed `503` if Unset, `401` on UI Token/Cookie)
| Method | Path | Body Limit | Response / Notes |
| --- | --- | --- | --- |
| `POST` | `/api/ingest/hosts/{host_id}/items` | `2 MiB` (unchanged) | Existing behavior + additive fields in `200` response: `"detail_versions": {"<num>": <ver>, ...}` and `"media": {"bytes": ..., "count": ..., "quota_bytes": ...}`. |
| `DELETE` | `/api/ingest/hosts/{host_id}` | — | Deletes `hosts/<host_id>.json` AND `details/<host_id>/` directory. |
| `PUT` | `/api/ingest/hosts/{host_id}/items/{number}/detail` | `1 MiB` | `Content-Type: application/json`. Validates `host_id` match, `number` match, `schema_version == 1`, event & media schemas. Persists atomically to `details/<host_id>/<number>.json`. Returns `200 {"ok":true,"host_id":"...","number":26,"version":14,"event_count":14,"bytes":...}`. |
| `POST` | `/api/ingest/media/check` | `256 KiB` | `Content-Type: application/json`, body `{"hashes":["<64-hex>",...]}` (max `500` hashes). Returns `200 {"missing":["<64-hex>",...],"existing_count":N,"media":{...}}`. |
| `PUT` | `/api/ingest/media/{sha256}` | `FLEET_MEDIA_MAX_FILE_BYTES` (default `5 MiB`) | Raw image bytes in request body. Optional `X-Media-Name` header (sanitized to basename `<= 120` chars). Validates hex `sha256`, enforces size limit (`413`), sniffs magic bytes (`415` if not PNG/JPEG/WebP/GIF), verifies `sha256(body) == path sha256` (`400 sha256_mismatch`), deduplicates if already stored (`200 deduplicated: true`), enforces quota + eviction (`507 media_quota_exceeded` if cannot fit), stores atomically. Returns `200 {"ok":true,"sha256":"...","mime":"image/png","bytes":210503,"deduplicated":false,"evicted_count":0,"media":{...}}`. |

### 4.3 Security & CSP Headers
Keep all existing headers in `setSecurityHeaders(w)` and make `img-src` / framing explicit:
```text
X-Content-Type-Options: nosniff
Referrer-Policy: no-referrer
X-Robots-Tag: noindex, nofollow
X-Frame-Options: DENY
Permissions-Policy: geolocation=(), camera=(), microphone=()
Content-Security-Policy: default-src 'self'; img-src 'self'; style-src 'self'; script-src 'self'; connect-src 'self'; form-action 'self'; object-src 'none'; base-uri 'self'; frame-ancestors 'none'
```
On `/api/media/{sha256}` specifically, override `Content-Security-Policy` to `default-src 'none'; sandbox` so direct navigation to an image URL executes inside a strict sandbox.

### 4.4 Wire Data Contracts (`dashboard/internal/model/types.go`)

#### Additive Optional Hints on `model.Item` (Schema v1 Compatible)
```go
// Optional additive hints populated by sync_board.py v2 (zero-value safe for v1 publishers)
CommentCount      int  `json:"comment_count,omitempty"`
ImageCount        int  `json:"image_count,omitempty"`
HasDeliveryReport bool `json:"has_delivery_report,omitempty"`
```

#### New Detail Types (`ItemDetail` & `ItemDetailResponse`)
```go
type MediaRef struct {
    SHA256    string `json:"sha256"`              // "" allowed only when Available == false
    Name      string `json:"name"`                // sanitized filename, <= 120 chars
    MIME      string `json:"mime,omitempty"`      // image/png | image/jpeg | image/webp | image/gif
    Bytes     int64  `json:"bytes"`
    Available bool   `json:"available"`           // false if missing/unreadable/oversized on source host
    Note      string `json:"note,omitempty"`      // short reason when Available == false (<= 160 chars)
}

type AskQuestion struct {
    Prompt      string   `json:"prompt"`
    Options     []string `json:"options"`
    Recommended *int     `json:"recommended,omitempty"`
}

type AskBlock struct {
    Context   string        `json:"context,omitempty"`
    Questions []AskQuestion `json:"questions"`
}

type ItemEvent struct {
    ID          string     `json:"id"`                     // e.g. "e283", <= 64 chars
    Kind        string     `json:"kind"`                   // made | commented | status | linked | wait_ended | ...
    ActorKind   string     `json:"actor_kind"`             // bot | owner | orca | unknown
    ActorLabel  string     `json:"actor_label"`            // e.g. "Chief Of Staff", "Owner", "Orca"
    At          *string    `json:"at"`                     // RFC3339 UTC
    Text        string     `json:"text,omitempty"`         // comment body or status note (<= 32000 chars)
    StatusFrom  string     `json:"status_from,omitempty"`
    StatusTo    string     `json:"status_to,omitempty"`
    Cause       string     `json:"cause,omitempty"`
    Links       []string   `json:"links,omitempty"`        // linked refs / automation names
    Images      []MediaRef `json:"images,omitempty"`
    Ask         *AskBlock  `json:"ask,omitempty"`
    AnswersID   string     `json:"answers_id,omitempty"`   // event ID of answered ask
    Skipped     []string   `json:"skipped,omitempty"`
}

type DeliveryReport struct {
    Source      string     `json:"source"`                 // "comment" | "close_note" | "dispatch_report"
    EventID     string     `json:"event_id,omitempty"`
    AuthorLabel string     `json:"author_label"`
    At          *string    `json:"at"`
    Body        string     `json:"body"`                   // Markdown text (<= 32000 chars)
    Images      []MediaRef `json:"images,omitempty"`
}

type Reference struct {
    Kind  string `json:"kind"`   // "live_url" | "github_pr" | "github_commit" | "github_tag" | "url"
    Label string `json:"label"`  // concise display label (e.g. "owner/repo@f62c90b")
    URL   string `json:"url"`    // validated http(s) URL only
}

type ItemDetail struct {
    SchemaVersion  int             `json:"schema_version"` // 1
    HostID         string          `json:"host_id"`
    UID            string          `json:"uid"`
    Number         int             `json:"number"`
    Version        int             `json:"version"`
    FetchedAtUTC   string          `json:"fetched_at_utc"`
    DeliveryReport *DeliveryReport `json:"delivery_report"`
    References     []Reference     `json:"references"`
    Media          []MediaRef      `json:"media"`          // flattened unique gallery list across events
    Events         []ItemEvent     `json:"events"`         // capped at 500 events per item
}

type ItemDetailResponse struct {
    SchemaVersion   int             `json:"schema_version"`
    GeneratedAtUTC  string          `json:"generated_at_utc"`
    DetailAvailable bool            `json:"detail_available"`
    Item            BoardItem       `json:"item"`
    Detail          *ItemDetail     `json:"detail"`
}
```

**Validation bounds (`model.ValidateItemDetail`)**:
- `schema_version == 1`, `ValidHostID(host_id)`, `number >= 1`, `version >= 0`, `FetchedAtUTC` RFC3339.
- `len(events) <= 500`, each `event.text <= 32000`, `len(references) <= 200` (each URL passes `ValidHTTPURL`; invalid URLs dropped during normalization), `len(media) <= 100`.
- Every `MediaRef` with `Available == true` MUST have `SHA256` matching `^[0-9a-f]{64}$`.

---

## 5. On-Disk PVC Layout, Quota, Eviction & Metrics

### 5.1 PVC Directory Layout (`<FLEET_DATA_DIR>`, default `/data`)
```text
<FLEET_DATA_DIR>/
├── hosts/
│   └── <host_id>.json                     # Existing per-host board snapshot (atomic tmp+fsync+rename)
├── radar/
│   └── <YYYY-Www>.json                    # Existing weekly model radar snapshots
├── details/
│   └── <host_id>/
│       └── <number>.json                  # Per-item rich detail JSON (atomic tmp+fsync+rename)
└── media/
    ├── index.json                         # Atomic manifest of stored media blobs
    └── objects/
        └── <sha256[0:2]>/
            └── <sha256>.<ext>             # Immutable content-addressed image blob (png|jpg|webp|gif)
```

`media/index.json` schema:
```json
{
  "version": 1,
  "entries": {
    "<64-char-hex-sha256>": {
      "ext": "png",
      "mime": "image/png",
      "bytes": 210503,
      "name": "example-screenshot.png",
      "created_at": "2026-12-12T23:55:00Z"
    }
  }
}
```

### 5.2 Startup Reconciliation & Atomic Durability
On `store.New(dir, mediaCfg)`:
1. Create `hosts/`, `radar/`, `details/`, `media/objects/`.
2. Load `media/index.json` (if missing/corrupt, start with empty map and rebuild from disk).
3. Walk `media/objects/`:
   - Remove leftover `.tmp-*` files.
   - Verify every indexed entry exists on disk and update its `bytes` from `os.Stat` (drop entries whose blob is missing).
   - Adopt any valid `<64-hex>.<ext>` blob on disk missing from `index.json` using file mtime as `created_at`.
4. Persist reconciled `media/index.json` atomically and cache live `mediaBytes` and `mediaCount` in memory under `s.mu`.

### 5.3 Magic-Byte Validation & Quota / Eviction Mechanics
1. **Strict image magic-byte validation** (ignoring client `Content-Type` for security):
   - PNG: `len >= 8 && bytes.Equal(b[:8], []byte{0x89, 'P', 'N', 'G', '\r', '\n', 0x1a, '\n'})` → `image/png`, `.png`
   - JPEG: `len >= 3 && b[0] == 0xff && b[1] == 0xd8 && b[2] == 0xff` → `image/jpeg`, `.jpg`
   - WebP: `len >= 12 && string(b[0:4]) == "RIFF" && string(b[8:12]) == "WEBP"` → `image/webp`, `.webp`
   - GIF: `len >= 6 && (string(b[:6]) == "GIF87a" || string(b[:6]) == "GIF89a")` → `image/gif`, `.gif`
   - Anything else (including SVG, HTML, PDF, empty body) → `415 Unsupported Media Type` (`unsupported_image_format`).
2. **Quota check & deterministic eviction** (under `s.mu.Lock()`):
   - If `quotaBytes == 0`: return `503 media_disabled`.
   - If `sha256` already exists in `index`: return `200` with `deduplicated: true` (zero bytes added).
   - If `incomingBytes > quotaBytes`: increment `quotaRejections` and return `507 media_quota_exceeded`.
   - If `currentBytes + incomingBytes > quotaBytes`:
     - If `evictionPolicy == "reject"`: increment `quotaRejections` and return `507 media_quota_exceeded`.
     - If `evictionPolicy == "evict"`:
       - Compute `targetBytes = min(quotaBytes - incomingBytes, quotaBytes * 85 / 100)` (85% hysteresis watermark avoids thrashing on every upload; clamp `>= 0`).
       - Scan `details/*/*.json` to build `referencedHashes` set (fast; typically dozens to hundreds of tiny JSON files).
       - Build eviction candidate list sorted deterministically:
         1. **Unreferenced (orphan) blobs first**, ordered by `(created_at ASC, sha256 ASC)`.
         2. **Oldest referenced blobs next**, ordered by `(created_at ASC, sha256 ASC)`.
       - Delete blobs one by one (removing blob file + index entry, incrementing `evictionsTotal` and `evictedBytesTotal`) until `currentBytes <= targetBytes`.
       - Persist updated `media/index.json` atomically after writing the new blob (`writeFileAtomic`).
   - **Disk-safety budget**: Default `512 MiB` cap holds ~`1,950` typical screenshots (`263 KiB` avg) while bounding disk usage to `< 1.1%` of a `46 GiB` available volume.

### 5.4 Prometheus & VictoriaMetrics Metrics
1. **Exposed at `GET /metrics`** (Bearer `FLEET_INGEST_TOKEN` OR `fleet_session` cookie):
   ```prometheus
   # HELP fleet_board_media_bytes Total bytes stored in fleet-board media directory.
   # TYPE fleet_board_media_bytes gauge
   fleet_board_media_bytes 4733095
   # HELP fleet_board_media_count Total number of stored media files.
   # TYPE fleet_board_media_count gauge
   fleet_board_media_count 18
   # HELP fleet_board_media_quota_bytes Configured maximum bytes for media storage.
   # TYPE fleet_board_media_quota_bytes gauge
   fleet_board_media_quota_bytes 536870912
   # HELP fleet_board_media_usage_ratio Ratio of used media bytes to quota bytes.
   # TYPE fleet_board_media_usage_ratio gauge
   fleet_board_media_usage_ratio 0.008816
   # HELP fleet_board_media_evictions_total Total media files evicted due to quota enforcement.
   # TYPE fleet_board_media_evictions_total counter
   fleet_board_media_evictions_total 0
   # HELP fleet_board_media_evicted_bytes_total Total media bytes evicted due to quota enforcement.
   # TYPE fleet_board_media_evicted_bytes_total counter
   fleet_board_media_evicted_bytes_total 0
   # HELP fleet_board_media_quota_rejections_total Total media uploads rejected due to quota exhaustion.
   # TYPE fleet_board_media_quota_rejections_total counter
   fleet_board_media_quota_rejections_total 0
   # HELP fleet_board_hosts_total Total host snapshots stored.
   # TYPE fleet_board_hosts_total gauge
   fleet_board_hosts_total 1
   # HELP fleet_board_items_total Total Orca items stored across hosts.
   # TYPE fleet_board_items_total gauge
   fleet_board_items_total 29
   ```
2. **Pushed via `sync_board.py --push-vm`**:
   - Reads the `media` object returned by `POST /api/ingest/hosts/{host_id}/items` and appends `fleet_board_media_bytes`, `fleet_board_media_count`, and `fleet_board_media_quota_bytes` to the existing VictoriaMetrics Prometheus push payload so Grafana dashboards immediately track PVC media usage with zero extra scrape configuration.
3. **Health JSON (`GET /api/status`)**: Includes `"media": {"bytes", "count", "quota_bytes", "usage_ratio", "eviction_policy"}`.

---

## 6. Incremental Sync & Media Upload Contract (`tools/sync_board.py`)

### 6.1 Local Cache Path & Schema
- Path: `${FLEET_STATE_DIR:-<main-repo-root>/.runtime}/sync-board-cache/<host_id>.json` (reusing the linked-worktree resolution pattern in `tools/cooldown.py`; overrideable via `--cache-file` or `FLEET_SYNC_CACHE_FILE`).
- Never written inside `$HOME`; never committed (`.runtime/` is gitignored).
- Atomic write via `<cache>.tmp` + `os.replace`. Corrupt/missing cache files log a warning and rebuild cleanly.

```json
{
  "cache_version": 1,
  "host_id": "workstation-a",
  "items": {
    "26": {
      "uid": "fd33faa8-...",
      "version": 14,
      "fetched_at_utc": "2026-12-12T23:55:00Z",
      "detail": { "...normalized ItemDetail wire payload (zero local paths)..." },
      "local_media": {
        "<64-hex-sha256>": {
          "path": "/local/abs/path/to/screenshot.png",
          "name": "screenshot.png",
          "bytes": 210503,
          "mime": "image/png"
        }
      }
    }
  }
}
```

### 6.2 CLI Flags (Additive; Existing Flags Unchanged)
- `--no-details`: Skip `orca bot item show` and detail pushes (board-only mode).
- `--no-media`: Skip screenshot hashing/uploading (still pushes detail text/timeline).
- `--cache-file PATH`: Override local incremental cache file path.
- `--max-detail-fetches N`: Max `orca bot item show` calls per run (default `15`; `0` = unlimited). Prioritizes most recently active items so cold-start backfill never times out.
- `--detail-workers N`: Bounded thread pool size for `item show` calls (default `4`, clamped `1..8`).
- `--max-media-bytes N`: Local client pre-check limit matching server default (`5242880` = `5 MiB`).

### 6.3 Exact Sync Tick Flow
1. **List & Workers**: Call `fetch_item_pages(runner, bot)` and `fetch_workers(runner)`.
2. **Diff against local cache**:
   - Filter out items matching `exclude_title_regex`.
   - Find items where `cache.items[str(num)]` is missing, `cached.version != item.version`, or `cached.uid != item.uid`.
   - Sort stale items by `lastActivityAt DESC`, slice to `--max-detail-fetches` (unless `0`), and fetch via `orca bot item show <num> --json` in parallel (`--detail-workers`).
   - Any individual `item show` error logs a warning to stderr and leaves the item out of this tick's detail batch without failing the sync.
3. **Normalize Detail & Hash Local Media**:
   - Normalize `events` (actor labels, RFC3339 timestamps, `ask` questions/options, `answers` linkage, `skipped`, `status`, `linked`).
   - Extract deduplicated `references` from `item.links` + URLs found in `description`, `doneMeans`, and comment `text` (classifying `github_pr`, `github_commit`, `github_tag`, `live_url`, `url`; rejecting non-`http(s)` URLs).
   - Compute `delivery_report` using Section 3.4 rules.
   - For each `img` in `event.data.images`:
     - Verify local file exists, is a regular file, size `<= --max-media-bytes`, and starts with valid PNG/JPEG/WebP/GIF magic bytes.
     - Compute `sha256` streaming in `64 KiB` chunks; record `{sha256, name: sanitized_basename, mime, bytes, available: true}` in `detail` and map `sha256 -> local path` ONLY in local cache `local_media`.
     - If missing, unreadable, oversized, or unsupported format: log warning, emit `{sha256: "", name, bytes, available: false, note: "<reason>"}` — **never fail the sync**.
4. **Attach Board Card Hints & Push Board Snapshot**:
   - Populate optional `comment_count`, `image_count`, `has_delivery_report` on `HostSnapshot.items` from cached details.
   - If `--dry-run`: print JSON summary (`endpoint`, `payload`, `stale_detail_numbers`, `media_count`) without network I/O or mutating cache, and exit `0`.
   - `POST /api/ingest/hosts/{host_id}/items` → parse `detail_versions` and `media` from response. (If `detail_versions` is absent — e.g. older v1 server — skip steps 5–6 cleanly.)
5. **Reconcile & Upload Missing Media (At-Most-Once)**:
   - Identify `items_to_push`: cached items whose `version != server_detail_versions.get(str(num))` (self-heals automatically after PVC wipe or fresh deployment).
   - If `--no-media` is not set and `items_to_push` references any `available == true` hashes:
     - Call `POST /api/ingest/media/check` with unique referenced hashes → receive `missing`.
     - For each `sha256` in `missing`: read local file from `local_media[sha256]`, verify current SHA-256 still matches, `PUT /api/ingest/media/{sha256}` with `Content-Type: <mime>` and `X-Media-Name: <name>`.
     - On missing file or HTTP `413`/`415`/`507`/network error: log warning and continue (never abort detail sync).
6. **Push Pending Item Details**:
   - For each item in `items_to_push`: `PUT /api/ingest/hosts/{host_id}/items/{number}/detail`. Log warning on individual failure without aborting remaining items.
7. **Prune & Save Local Cache**: Remove cache entries for items no longer present in `item list`; write cache atomically.
8. **Push Metrics (`--push-vm`)**: Emit existing host/item/worker lines plus `fleet_board_media_bytes`, `fleet_board_media_count`, and `fleet_board_media_quota_bytes` if returned by server.

**Performance Profile**:
- **Steady state (0 changed items)**: 0 `item show`, 0 `media/check`, 0 `PUT media`, 0 `PUT detail` → **~1.4s total (< 2s)**.
- **Incremental delivery (1 changed item + 2 screenshots)**: 1 `item show` + 1 `media/check` + 2 `PUT media` + 1 `PUT detail` → **~2.5s total**.

---

## 7. Chief Of Staff Delivery Writeback Convention (`bots/chief-of-staff/SOUL.md`)

Insert the following bullet directly under Section 6 (`先读再动与异步汇报`) immediately after the existing `平实交付汇报与实证契约` bullet (note: uses generic `<board.url>` / `<host_id>` placeholders to keep the public `agent-fleet` repo free of personal domains or hostnames):

```markdown
   - **交付写回单一真相源（Orca Item 详报 + Home Chat 摘要直链）**：
     - 每次交付验收或结单时，必须将完整的五段平实交付汇报（以 `## 交付汇报` 开头，含 ①–⑤ 全部内容）、**真实截图附件**与可点击的 GitHub Commit / PR / Tag 及在线链接，直接写入对应 Orca Item 评论（`orca bot item comment`）作为唯一真相源。
     - Home Chat 只发 **2–3 行精炼中文摘要**（交付结果、核心验收结论、是否需要拍板/下一步）并附直达详情页链接 `<board.url>/item/<host_id>/<number>`（`board.url` 与 `board.host_id` 从 `policy/compute.local.yaml` 读取），不在 Home Chat 重复粘贴大段正文或重复发图。
     - 例外：若用户明确要求在 Home Chat 展开全文，或该任务未配置看板同步，则直接在 Home Chat 输出精简五段汇报。
```

---

## 8. Stage-2 Hands Handoff Contract

This blueprint is frozen and self-contained for direct execution by a Stage-2 **Hands** worker. If any assumption below fails against reality, stop and escalate back to Stage 1 rather than redesigning inline.

### 8.1 Exact Writable File Scope (Inside `agent-fleet` Only)
- **Go Backend**:
  - `dashboard/cmd/fleet-board/main.go` (wire new `FLEET_MEDIA_*` env vars)
  - `dashboard/internal/model/types.go` (add `ItemDetail`, `ItemEvent`, `DeliveryReport`, `MediaRef`, `Reference`, `ItemDetailResponse`, `ValidateItemDetail`, `NormalizeItemDetail`, additive card hints on `Item`)
  - `dashboard/internal/store/store.go` (per-item `details/<host_id>/<number>.json` persistence, `HostDetailVersions`, `ItemDetail`, `DeleteHost` detail cleanup)
  - `dashboard/internal/store/media.go` *(new)* (content-addressed media store, magic-byte validation, SHA-256 verification, `index.json` reconciliation, quota & deterministic orphan-first/oldest-first eviction, thread-safe stats/counters)
  - `dashboard/internal/store/store_test.go` & `dashboard/internal/store/media_test.go` *(new)*
  - `dashboard/internal/server/auth.go` (deep-link login page for `/item/{host}/{number}`, `safeNextPath` open-redirect guard, `/metrics` dual auth Bearer-or-cookie, `/markdown.js` static allowlist)
  - `dashboard/internal/server/server.go` (route `/item/{host}/{number}`, `/markdown.js`, `GET /api/items/{host}/{number}`, `PUT /api/ingest/hosts/{host}/items/{number}/detail`, `POST /api/ingest/media/check`, `PUT /api/ingest/media/{sha256}`, `GET /api/media/{sha256}`, `GET /metrics`, updated `POST /api/ingest/hosts/{host}/items` & `GET /api/status` responses, explicit CSP)
  - `dashboard/internal/server/server_test.go` (unit + integration tests covering every new route, auth gate, open-redirect defense, magic-byte rejection, SHA-256 mismatch, quota eviction/rejection, `/metrics`)
  - `dashboard/webui.go` (add `web/markdown.js` to `//go:embed`)
  - `dashboard/README.md` (document new routes, env vars, storage layout, metrics)
- **Zero-Build Embedded Web UI**:
  - `dashboard/web/index.html` (replace `#drawer` / `#drawer-backdrop` with `#view-item`, `#lightbox`, and `<script src="/markdown.js" defer>`)
  - `dashboard/web/login.html` (add `<input type="hidden" name="next" value="{{.Next}}" />` inside login form)
  - `dashboard/web/markdown.js` *(new)* (strict zero-HTML DOM-builder Markdown renderer + URL extractor)
  - `dashboard/web/app.js` (History API `/item/<host>/<number>` routing, board filter & scroll restoration, card `<a>` links, standalone detail renderer with 3-second hierarchy, pinned delivery report, screenshot gallery + accessible Lightbox, approval Q&A rendering, timeline filters, graceful 404/degraded states)
  - `dashboard/web/styles.css` (remove dead drawer styles; add desktop 2-col + mobile single-col detail page, delivery report highlight, screenshot gallery + lightbox, approval Q&A & timeline styles in light + dark themes)
- **Sync CLI & Policy Docs**:
  - `tools/sync_board.py` (incremental version-keyed cache under `.runtime/sync-board-cache/<host_id>.json`, bounded concurrent `orca bot item show`, detail normalization, delivery report detection, reference extraction, SHA-256 media hashing/upload, VM media metrics push, local path stripping)
  - `tests/test_sync_board.py` (tests for cache hit/miss, version bump, PVC wipe self-healing via `detail_versions`, missing/oversized/bad-magic local image resilience, local path stripping, delivery report selection, reference extraction, VM media metrics)
  - `bots/chief-of-staff/SOUL.md` (apply exact wording from Section 7)

### 8.2 Automated Acceptance Commands (Oracle)

Every command below MUST pass cleanly before Stage-2 reports done:

1. **Go static analysis & race-enabled test suite**:
   ```bash
   cd dashboard && go vet ./... && go test -race -v ./...
   ```
   Required test coverage in Go:
   - `GET /item/<host>/<number>` unauthenticated returns `200` login page with `next="/item/<host>/<number>"` (no SPA leak, no `WWW-Authenticate`, no item existence leak); valid form login redirects `303` to `/item/<host>/<number>`.
   - `safeNextPath` rejects `https://evil.example`, `//evil.example`, `/\evil`, `/api/board`, CRLF injection → falls back to `/`.
   - `GET /api/items/<host>/<number>` and `GET /api/media/<sha256>` return `401` JSON without valid `fleet_session` (and `503` when `FLEET_UI_AUTH_REQUIRED=true` without token).
   - `PUT /api/ingest/hosts/<host>/items/<n>/detail`, `POST /api/ingest/media/check`, and `PUT /api/ingest/media/<sha256>` reject UI token & session cookies (`401`), fail closed `503` without `FLEET_INGEST_TOKEN`, and succeed with `FLEET_INGEST_TOKEN`.
   - `PUT /api/ingest/media/<sha256>`:
     - Accepts valid PNG, JPEG, WebP, GIF; rejects SVG (`image/svg+xml`), HTML, and fake PNG headers (`415`).
     - Rejects SHA-256 mismatch (`400`), invalid hex/path traversal (`400`), oversized body (`413`).
     - Deduplicates repeated uploads (`deduplicated: true`, zero extra bytes).
     - Enforces `FLEET_MEDIA_QUOTA_BYTES`: under `evict`, evicts unreferenced orphans before oldest referenced blobs down to 85% watermark; under `reject`, returns `507 media_quota_exceeded` and increments rejection counter.
   - `GET /api/media/<sha256>` returns `Cache-Control: private, max-age=86400, immutable`, `X-Content-Type-Options: nosniff`, `Content-Security-Policy: default-src 'none'; sandbox`, `ETag`, and `304` on matching `If-None-Match`.
   - `GET /metrics` returns `401` unauthenticated, `200` with Bearer or session cookie, and includes `fleet_board_media_bytes`, `fleet_board_media_count`, `fleet_board_media_quota_bytes`.
   - `GET /api/items/<host>/<number>` degrades gracefully (`200`, `detail_available: false`) when no detail file exists yet, and merges live board state with stored detail when present.
   - Startup reconciliation recovers `media/index.json` accurately after simulated restart / missing index / leftover `.tmp-*`.

2. **Full Python test suite & public-repo privacy hygiene**:
   ```bash
   python3 -m unittest discover -s tests -v
   ```
   Must include `tests/test_privacy_hygiene.py` passing with zero violations and new `tests/test_sync_board.py` coverage for:
   - Steady-state cache hit executes **0** `orca bot item show` calls.
   - Item `version` increment triggers `item show` for **only** that item.
   - Empty `detail_versions` from server triggers re-push of cached details without re-running `item show`.
   - Local image filesystem paths never appear anywhere in serialized detail JSON.
   - Missing, unreadable, oversized, or non-image local attachment degrades to `available: false` and never fails the sync.
   - Delivery report selection matches explicit `## 交付汇报` / `## Delivery Report`, 5-part markers, and legacy `done` fallback, while leaving in-progress progress notes unpinned.

3. **ARM64 static binary build check (no CGO, zero external deps)**:
   ```bash
   cd dashboard && CGO_ENABLED=0 GOOS=linux GOARCH=arm64 go build -trimpath -o ../.runtime/fleet-board-arm64 ./cmd/fleet-board && rm -f ../.runtime/fleet-board-arm64
   ```

4. **Local end-to-end smoke + auth + quota + XSS verification**:
   - Start `fleet-board` against `FLEET_DATA_DIR=.runtime/smoke-data` with `FLEET_INGEST_TOKEN=dev-ingest`, `FLEET_UI_TOKEN=dev-ui`, `FLEET_MEDIA_QUOTA_BYTES=1048576` (`1 MiB`).
   - Run `tools/sync_board.py --dry-run` (exit 0) and push synthetic fixture with Markdown XSS payloads (`<script>alert(1)</script>`, `<img src=x onerror=alert(1)>`, `[x](javascript:alert(1))`) + 2 PNG attachments.
   - Verify with `curl`:
     - Unauthenticated `GET /api/items/workstation-a/26` → `401`
     - Unauthenticated `GET /api/media/<sha256>` → `401`
     - Unauthenticated `GET /metrics` → `401`
     - Unauthenticated `GET /item/workstation-a/26` → `200` login HTML containing `name="next" value="/item/workstation-a/26"`
     - Authenticated `GET /api/media/<sha256>` → `200 image/png` with `Cache-Control: private`
     - Authenticated `GET /metrics` → `200` containing `fleet_board_media_bytes`, `fleet_board_media_count`, `fleet_board_media_quota_bytes`

5. **Live headless browser & visual screenshot verification checklist** (capture into `.runtime/verify-screenshots/` and attach to Orca Item comment):
   - Desktop (`1440×900`) and Mobile (`390×844`) screenshots of `/item/<host>/<number>` for a `done` ticket with pinned 5-part delivery report, 2+ screenshots, approval Q&A, clickable GitHub links, and timeline.
   - Screenshot of open screenshot Lightbox modal.
   - Screenshot of an `in_progress` or `planned` ticket showing clean degradation (no empty delivery box).
   - Verify browser console has **0 errors** and **0 CSP violations**, XSS payload text renders literally (no `<script>` execution), and clicking `← Back to Board` restores filters + scroll position.

---

## 9. Deployment & Cluster Follow-Up Checklist (Separate From Stage-2 `agent-fleet` Repo PR)

Before rolling out the rebuilt container image on the k3s cluster, verify these items in the cluster GitOps repo:
1. **Ingress routing**: Ensure `/` `PathPrefix("/")` forwards `/item/*`, `/api/items/*`, `/api/media/*`, and `/metrics` to `fleet-board` (and verify no Traefik `buffering.maxRequestBodyBytes` middleware caps uploads below `5 MiB` for `/api/ingest/media/*`).
2. **CSP header alignment**: If Traefik adds/overrides `Content-Security-Policy`, ensure `img-src 'self'` and `form-action 'self'` are permitted.
3. **Deployment env vars**: Explicitly set `FLEET_MEDIA_QUOTA_BYTES=536870912`, `FLEET_MEDIA_MAX_FILE_BYTES=5242880`, and `FLEET_MEDIA_EVICTION_POLICY=evict` on the `fleet-board` Deployment so disk bounds are visible in GitOps manifests.
4. **PVC sizing**: Confirm the existing `fleet-board` PVC has at least `1 GiB` capacity (`512 MiB` media cap + `hosts/` + `details/` + `radar/` headroom).
5. **Host sync timer**: No systemd unit edits required (incremental detail + media sync is on by default); after deploying the new container, run one manual `sync_board.py --max-detail-fetches 0 --push-vm` to backfill all historical items and verify `< 2s` on the immediate second run.

---

## 10. Owner Decision Points

**0 blocking decisions.** Every architectural and UX tradeoff has a clean default baked into this blueprint:

- **Configurable default worth noting (non-blocking)**: Media storage defaults to **`512 MiB` quota**, **`5 MiB` max per file**, and **`evict` policy** (unreferenced orphans evicted first, then oldest blobs down to 85% watermark). If you prefer a tighter cap (e.g. `256 MiB`) or hard `reject` instead of automatic eviction, adjust `FLEET_MEDIA_QUOTA_BYTES` / `FLEET_MEDIA_EVICTION_POLICY` in the k3s Deployment manifest at deploy time — zero code change required.
