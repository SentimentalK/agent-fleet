# Item 113: Fleet Board mobile readability and responsive UX

- **Status**: Delivered (merged `23bccc8`, deployed to production; evidence below)
- **Repo**: `agent-fleet` (public; zero external Go/Node/build deps; zero personal hostnames/IPs/usernames/secrets)
- **Cognitive tier**: Two-stage handoff — Brain (Conductor) diagnosed live `390x844` baseline screenshots + computed DOM metrics and froze this blueprint; Hands worker implements & tests; independent Hands reviewer verifies read-only.
- **Writable paths**: `dashboard/web/styles.css`, `dashboard/web/index.html`, `dashboard/web/login.html`, `dashboard/web/app.js`, `dashboard/web/app.test.js`, this ticket.
- **Not in scope**: Go server API/schema changes, authentication/session logic, CSP loosening, external CSS/JS dependencies, deploy manifests.

## Background and baseline diagnosis (`390x844` live audit)

Mobile readers reported that the Fleet Board and item detail pages look too small and hard to read comfortably on phones. Live headless Chrome screenshots and computed DOM measurements at `390x844` across `/`, `/item/<host>/<n>` (dense Markdown tables + long commit URLs, and multi-table audit reports), and `/login` identified six concrete root causes:

1. **Sticky topbar chrome bloat (`179.4 px` = 21.3% of viewport height)**: On `390x844`, `.topbar` wraps into 4 rows (`brand`, `host-summary + refresh-status + Grafana`, `Sign out + Refresh`, `Tasks Board / Model Radar`) and remains `position: sticky; top: 0` while scrolling. On the board view, chrome pushes the first card down to `y = 489 px` (leaving 42% of the screen); on detail pages, `179 px` stays permanently pinned over articles and tables.
2. **Undersized mobile typography (`11 px`–`15 px`)**:
   - Badges & metadata labels at `11 px` (`.host-badge`, `.chip--status`, `.meta-label`) and `12 px` (`.card-number`, `.card-age`, `.activity`, `.chip--project`, `.chip--link`, `.refresh-status`, `.login-label`).
   - Secondary & table text at `12.5 px`–`13 px` (`.card-done`, `.card-summary`, `.item-meta`, `.delivery-body .md-table`, `.delivery-body code` at `12.75 px`, `.mobile-tab`, `.chip--filter`, `.event-actor`). The existing `@media (max-width: 767px)` rule actively shrank `.delivery-body .md-table` down to `13 px`.
   - Main body prose & inputs at `15 px` (`.delivery-body`, `.card-title`, `.event-body`, `.search input` — `< 16 px` triggers iOS Safari input auto-zoom).
   - Headings compressed (`.item-title` shrunk to `20.8 px`, `.delivery-body h4` at `16 px`).
3. **Card-inside-card nesting & narrow reading column**:
   - Mobile board nests `.card` boxes inside a bordered gray `.column` box with a redundant `.column-head` directly under `.mobile-status`, squeezing `.card-title` to `319 px`.
   - Mobile detail view nests `.item-card` padding inside `.item-root` padding, and bordered `.event` cards inside `.timeline-card`, squeezing `.delivery-body` to `328.8 px` and `.event-body` to `300.8 px`.
4. **Small mobile touch targets**: `.chip--filter` (`24.7 px`), `.toggle` (`21 px`), `.mobile-tab` (`31.1 px`), `.tab` (`33.7 px`), `.topbar .button` (`35.8 px`), `.login-submit` (`40.6 px`).
5. **Wide Markdown tables & inline code**: `.md-table td code { white-space: nowrap; }` forces tables to `827–914 px` wide inside a `329 px` box with `13 px` text and no visual scroll affordance.
6. **Palette & mobile card clutter**: Slate-tinted surfaces and drop shadows everywhere; idle cards devote an entire row to muted `○ Idle` gray text.

## Frozen design blueprint

### 1. Visual language (polar.sh monochrome frame + crisp semantic accents)

- Light mode monochrome tokens: `--bg: #fafafa`, `--surface: #ffffff`, `--surface-2: #f4f4f5`, `--surface-3: #e4e4e7`, `--ink: #09090b`, `--ink-2: #3f3f46`, `--muted: #52525b` (strong WCAG AA contrast), `--border: #e4e4e7`, flat subtle shadow (`--shadow: 0 1px 2px rgba(9, 9, 11, 0.04)`).
- Dark mode monochrome tokens: `--bg: #09090b`, `--surface: #111113`, `--surface-2: #18181b`, `--surface-3: #27272a`, `--ink: #fafafa`, `--ink-2: #d4d4d8`, `--muted: #a1a1aa`, `--border: #27272a`.
- Semantic accents reserved for status & key metrics: emerald green (`online` / `working` / `done`), amber (`needs_you` / `stale` / `offline` warning), cobalt blue (`in_progress` / links / active filter), crimson red (errors / negative delta).
- `.button.primary`: crisp monochrome primary CTA (`background: var(--ink); border-color: var(--ink); color: var(--surface);`).
- `.login-page`: clean flat `--bg` (no radial blue gradient).

### 2. Mobile layout & chrome (`@media (max-width: 767px)`)

- **Non-sticky, compact topbar**: `.topbar` uses `position: static; box-shadow: none; padding: 0.625rem 0.875rem; gap: 0.45rem;`. Compact layout keeps total mobile topbar height `<= 128 px` on the board view and hides `.tabs` when `body.is-item-view` is active on detail pages (bringing detail topbar height `<= 96 px`), since detail pages already have `← Back to Board`. All existing element IDs (`#site-title`, `#host-summary`, `#refresh-status`, `#grafana-link`, `#signout`, `#refresh`) remain intact and functional.
- **No card-inside-card on mobile board**:
  - `.board-columns` uses `padding: 0.25rem 0.875rem 0;`.
  - `.column` becomes a transparent, borderless flat container (`background: transparent; border: 0; border-radius: 0;`), `.column-body` uses `padding: 0;`, and `.column-head` is hidden (`display: none`) on `<= 767px` because `.mobile-status` already displays the active column label and count directly above.
  - Each `.card` is a single crisp flat surface (`padding: 0.875rem 1rem; margin-bottom: 0.75rem; box-shadow: none;`).
  - Hide redundant `.card .activity.is-idle` on `<= 767px` so idle cards omit low-value gray clutter while keeping active states (`working`, `stale`, `offline`) prominent.
  - Make `.filter-bar .chip-row` single-row horizontally scrollable (`flex-wrap: nowrap; overflow-x: auto;`) so filter pills stay compact without stacking multiple rows.
- **No card-inside-card on mobile item detail**:
  - `.item-root` uses `padding: 0.35rem 0 2.5rem;` (edge-to-edge reading width on phones).
  - `.item-breadcrumb` uses `padding: 0.35rem 1rem 0.6rem;`.
  - `.item-card` becomes a flat edge-to-edge section (`border-radius: 0; border-left: 0; border-right: 0; box-shadow: none; padding: 1rem; margin-bottom: 0.625rem;`).
  - `.attention-banner` uses `margin: 0 1rem 0.75rem;`.
  - `.timeline-card .event` flattens into hairline-separated rows (`border: 0; border-bottom: 1px solid var(--border); border-left: 3px solid ...; border-radius: 0; padding: 0.75rem 0 0.75rem 0.75rem; background: transparent;`, keeping subtle semantic tint only for `ask`/`answer`).
- **Zero page-level horizontal overflow**:
  - `html, body { overflow-x: clip; }` (uses `clip`, never `hidden`, preserving desktop `position: sticky`).
  - `min-width: 0; max-width: 100%;` on flex/grid containers (`.item-card`, `.item-main`, `.item-sidebar`, `.md`, `.md-table-wrap`, `.md-code`).
  - `.md a, .md code, .reference-link, .item-meta, .card-title, .card-done, .card-summary, .event-body, .event-note` enforce `overflow-wrap: anywhere; word-break: break-word;`.
  - `.md-table-wrap` keeps `overflow-x: auto; -webkit-overflow-scrolling: touch; max-width: 100%;` with subtle visual scroll cue; on `<= 767px`, `.md-table td code` allows wrapping (`white-space: normal; overflow-wrap: anywhere;`) so wide code-heavy tables stay manageable without overflowing the page.
  - `.md pre, .md-code` keep `max-width: 100%; overflow-x: auto; -webkit-overflow-scrolling: touch;`.

### 3. Mobile typography & touch-target floors (`@media (max-width: 767px)`)

| Element | Mobile target (`390x844`) |
| --- | --- |
| `.delivery-body`, `.delivery-body p`, `.delivery-body li` | `1.0625rem` (`17 px`), `line-height: 1.68` |
| `.md` (goal/notes), `.event-body`, `.event-note` | `1rem` (`16 px`), `line-height: 1.6` |
| `.item-title`, `.login-title` | `1.5rem` (`24 px`), `line-height: 1.28` |
| `.delivery-body h3` / `h4` / `h5` | `1.25rem` (`20 px`) / `1.125rem` (`18 px`) / `1.0625rem` (`17 px`) |
| `.brand h1` | `1.125rem` (`18 px`) |
| `.card-title` | `1.0625rem` (`17 px`), `line-height: 1.4` |
| `.card-done`, `.card-summary`, `.item-meta`, `.reference-link`, `.meta-value`, `.login-subtitle`, `.event-actor` | `0.9375rem` (`15 px`), `.card-summary` allows 2-line wrap |
| `.delivery-body .md-table`, `.md-table th`, `.md-table td` | `0.9375rem` (`15 px`), padding `0.55rem 0.7rem` |
| `.delivery-body code` | `0.90625rem` (`14.5 px`) |
| `.delivery-body .md-code`, `.md pre` | `0.875rem` (`14 px`) |
| Badges, chips, card number/age, host summary, refresh status, meta/login labels | `>= 0.8125rem` (`13 px`–`14 px`; zero `11 px` or `12 px` micro-text) |
| `.search input`, `.login-input`, `select` | `1rem` (`16 px`, prevents iOS Safari focus zoom), `min-height: 44 px` |
| `.mobile-tab`, `.chip--filter`, `.tab`, `.button`, `.login-submit`, `.toggle` | `>= 0.9375rem` (`15 px`–`16 px`), touch target `min-height: 40 px`–`48 px` |

### 4. Desktop (`1440x900`) & Item 110 SWR preservation

- Desktop (`>= 1100 px`) keeps its sticky single-row topbar (`~57 px`), 5-column kanban board, 2-column detail layout with sticky sidebar, and refined monochrome+semantic palette.
- `app.js` toggles `document.body.classList.toggle("is-item-view", ...)` safely when entering/leaving item view (guarded for fake-DOM compatibility), leaving Item 110 SWR silent refresh, scroll/details/lightbox preservation, and `#refresh-status` untouched.

## Pre-mortem (3 failure modes)

1. **Fake-DOM test incompatibility**: Calling `document.body.classList` in `app.js` when `app.test.js` fake-DOM lacks `body.classList`. *Signal*: `node --test dashboard/web/app.test.js` fails. *Fallback*: Guard `document.body && document.body.classList` and wire `body` in fake-DOM harness.
2. **Desktop sticky breakage**: Setting `overflow-x: hidden` on `html`/`body` breaks `position: sticky` on desktop `.topbar` and `.item-sidebar`. *Signal*: Desktop verification or CSS check flags `overflow-x: hidden`. *Fallback*: Strictly use `overflow-x: clip` and scope mobile layout flattening inside `@media (max-width: 767px)`.
3. **Unbroken token horizontal overflow**: Wide table, `<pre>`, or unbroken URL/code in a flex/grid child without `min-width: 0` pushes `scrollWidth > 390`. *Signal*: Live `390x844` CDP metrics report `horizontalOverflowPx > 0`. *Fallback*: Enforce `min-width: 0; max-width: 100%` and `overflow-wrap: anywhere` on all text/code/link containers.

## Requirements (user-visible, each with automated or live check)

1. **R1 — Comfortable mobile typography**: On `390x844`, prose (`16–17 px`), titles (`17–24 px`), tables (`15 px`), inputs (`16 px`), and badges/meta (`>= 13 px`) are readable without pinch-zoom; no micro-text `< 13 px` on primary UI.
   - Cases: CSS/HTML mobile regression tests in `dashboard/web/app.test.js` + live `390x844` computed font-size metrics & visual review.
2. **R2 — Zero horizontal page overflow**: On `390x844`, `document.documentElement.scrollWidth <= window.innerWidth` across `/`, dense Markdown table/URL detail pages, attachment detail pages, and `/login`; wide tables and code blocks scroll inside their own containers.
   - Cases: CSS overflow-guard assertions in `dashboard/web/app.test.js` + live `390x844` CDP overflow measurement (`0 px` overflow).
3. **R3 — De-bloated mobile chrome & no card-inside-card**: Mobile topbar is non-sticky and compact (hiding `.tabs` via `body.is-item-view` on detail pages); mobile board flattens `.column` and hides redundant `.column-head` and idle card clutter; mobile detail flattens sections and timeline rows.
   - Cases: `is-item-view` body-class toggle + SWR preservation test and CSS layout regression tests in `dashboard/web/app.test.js` + live before/after screenshots.
4. **R4 — Touch-friendly controls & login ergonomics**: Mobile tabs, filter chips, buttons, search input, and login form controls have `>= 40–48 px` touch targets and `16 px` inputs (preventing iOS Safari auto-zoom).
   - Cases: CSS touch-target checks in `dashboard/web/app.test.js` + live `390x844` bounding-box measurements.
5. **R5 — Desktop & SWR zero regression**: `1440x900` desktop layout, Item 110 silent SWR background refresh, single-token auth, and privacy hygiene remain green.
   - Cases: Full Go/Node/Python test suites + live `1440x900` verification.

## Acceptance commands

```bash
node --test dashboard/web/app.test.js dashboard/web/markdown.test.js
(cd dashboard && go vet ./... && go test -race -count=1 ./...)
python3 -m unittest discover -s tests
```

## Outcome (2026-12-29)

- Blueprint commit `8cdaf6b`; implementation & review rework commits `790f73e` (monochrome polar.sh palette, compact non-sticky mobile topbar with `body.is-item-view` tab hiding, flat edge-to-edge mobile board/detail/login layouts, typography/touch-target floors, `overflow-x: clip` guards, regression tests), `1a419c1` (radar decision-card/policy-diff wrapping, linked/project chip wrapping, decoupled flex topbar rows, WCAG AA light semantic tokens, chip/button floors, `.md` vs `.delivery-body` cascade), and `e464f81` (approval prompt/option/answer/skipped wrapping, item-hero chip wrapping, mobile `.md-table thead th` 15 px specificity, 15 px / 40 px `#grafana-link`).
- Merge commit on `main`: `23bccc8` (`--no-ff`), pushed to `origin/main`.
- Independent read-only reviews (`omp` / `opencode-go/deepseek-v4.1-flash`, distinct from implementation dispatches):
  - Round 1 (`ctx_4b1c7b4f475d`): `FAIL` (P0: 0 / P1: 2 / P2: 6) — all 8 findings fixed in `1a419c1`.
  - Round 2 (`ctx_7dd84d71f7f0`): `FAIL` (P0: 0 / P1: 1 / P2: 4) — confirmed all 8 initial findings closed; found 4 residuals, all fixed in `e464f81`.
  - Final re-review (`ctx_741d359961b3`): **`PASS_WITH_P2` (P0: 0 / P1: 0 / P2: 1)** — confirmed all prior P1/P2 findings closed; single residual non-blocking P2 is an extreme 33–60 char host label wrapping `.host-summary` cleanly without clipping or overflow.
- `merge_gate.py --base main --tier m` (`impl-dispatch ctx_e573c661f233`, `review-dispatch ctx_741d359961b3`): `ok: true`, all 4 checks passed (branch, clean, 3 test suites, independent review).
- Final-tree automated tests: `node --test dashboard/web/app.test.js dashboard/web/markdown.test.js` 40/40 pass; `go vet ./... && go test -race -count=1 ./...` pass (`internal/server`, `internal/store` ok); `python3 -m unittest discover -s tests` 165/165 OK (privacy hygiene included).
- Deploy: `k3s.deploy_image` `ok: true`, `git_sha: 23bccc840212`, image `fleet-dashboard:arm64` (`linux/arm64`), `rollout_seconds: 15.968`, `health_status: 200`.
- Live dual-viewport verification (`390x844` mobile & `1440x900` desktop) across `/`, dense Markdown/URL item detail, multi-table detail, and `/login`:
  - `document.documentElement.scrollWidth <= window.innerWidth` (`0 px` overflow) on every page and viewport.
  - Mobile topbar height reduced from `179 px` sticky to `127 px` non-sticky on board and `83 px` non-sticky on item detail (`56 px` on login).
  - Mobile computed typography improved: `.delivery-body p` `15 px -> 17 px`, `.delivery-body h4` `16 px -> 18 px`, `.item-title` `20.8 px -> 24 px`, `.card-title` `15 px -> 17 px`, `.md-table th/td` `13 px -> 15 px`, `.delivery-body code` `12.75 px -> 14.5 px`, `.search input` `15 px -> 16 px`, badges/labels `11–12 px -> 13 px`, touch targets `24.7–35.8 px -> 40–48.4 px`.
  - Reading width reclaimed on `390 px` mobile: `.delivery-body` `328.8 px -> 358 px`, `.event-body` `300.8 px -> 343 px`.
  - Desktop `1440x900` layout, sticky `57 px` topbar, 5-column kanban, 2-column detail with sticky sidebar, and Item 110 silent SWR indicator (`Updated HH:MM`) preserved with 0 new console/page errors.

## Completion definition

- R1–R5 implemented on feature branch with full automated regression coverage. (done)
- Independent read-only final review returned `PASS_WITH_P2` with 0 P0/P1. (done)
- `merge_gate.py --base main --tier m` passed; merged `--no-ff` into `main`, pushed, and deployed via `k3s.deploy_image`. (done)
- Live headless Chrome verification + multimodal visual sign-off passed across `390x844` and `1440x900` for `/`, dense detail pages, and `/login`, with before/after screenshots and 5-part report saved under `.runtime/deliveries/item-113/`. (done)
