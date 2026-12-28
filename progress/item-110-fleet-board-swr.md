# Item 110: Fleet Board silent background refresh (SWR, zero loading flash)

- **Status**: Delivered (merged `957ea57`, deployed to production; evidence below)
- **Repo**: `agent-fleet` (public; zero external Go/Node/build deps; zero personal hostnames/IPs/usernames)
- **Writable paths**: `dashboard/web/app.js`, `dashboard/web/app.test.js`, `dashboard/web/index.html`, `dashboard/web/styles.css`, this ticket.
- **Not in scope**: server API/schema changes, authentication, storage, deploy manifests, new frontend dependencies.

## Background and evidence

The board view polls `/api/board` every 60 s and the item detail view
(`/item/<host>/<number>`) polls `/api/items/<host>/<number>` every 60 s.
Before this change:

- `loadItem()` unconditionally set `state.itemLoading = true`, cleared
  `state.item`/`state.gallery`, and re-rendered the root as the
  `Loading ticket…` paragraph on every refresh, collapsing page scroll and
  replacing the article the owner was reading.
- Board refresh unconditionally called `renderBoard()`, clearing and
  rebuilding `#board-columns` and resetting per-column scroll offsets.
- Radar refresh unconditionally rebuilt its table and toolbar.
- All background fetch failures surfaced through a toast, and refresh kept
  rendering even when the payload was data-equal except for server clock fields
  (`generated_at_utc`, `age_seconds`).

## Requirements (user-visible, each with one automated case)

1. **R1 — Cold load only shows the skeleton.** The `Loading ticket…` paragraph
   appears only on the first item fetch when no item is rendered yet; every
   subsequent auto-refresh tick keeps the rendered item in place while fetching.
   - Case: `item auto-refresh stays silent, preserves scroll/modal/state, and degrades to a stale badge` in `dashboard/web/app.test.js`.
2. **R2 — Unchanged data skips DOM work.** When the fetched payload differs only
   in volatile server fields (`generated_at_utc`, `age_seconds`), neither the
   board columns nor the item root is re-rendered.
   - Case: `board background refresh skips unchanged renders and preserves scroll on change` plus `content signature ignores server clock and age fields` in `dashboard/web/app.test.js`.
3. **R3 — Changed data updates in place without losing reading context.**
   Board window/column scroll, item window scroll, open `<details>`, open
   screenshot lightbox, timeline filter/order, board search/filter/mobile-tab
   state all survive a changed background refresh with no loading flash.
   - Case: `board background refresh skips unchanged renders and preserves scroll on change` and `item auto-refresh stays silent, preserves scroll/modal/state, and degrades to a stale badge` in `dashboard/web/app.test.js`.
4. **R4 — Hidden tabs do not poll.** The 60 s timer skips refresh when
   `document.hidden` / `visibilityState === "hidden"`.
   - Case: `scheduled refresh is skipped while the document is hidden` in `dashboard/web/app.test.js`.
5. **R5 — Transient background errors stay silent.** A failed background
   fetch keeps last good data in place, shows a subtle `Stale · updated HH:MM`
   header badge instead of an error screen or toast, and clears on the next
   successful refresh. Successful refreshes show a subtle `Updated HH:MM`.
   - Case: item stale-badge and stale-clear assertions in `dashboard/web/app.test.js`, plus `background retry after an initial error stays silent and replaces the error screen on success` and `leaving the item view cancels an in-flight background refresh and restores board context`; UI element is `#refresh-status` in `dashboard/web/index.html` / `styles.css`.

## Acceptance commands

```bash
node --test dashboard/web/app.test.js
cd dashboard && go vet ./... && go test -race ./...
python3 -m unittest discover -s tests
```

`tests/test_privacy_hygiene.py` must stay green: no hostnames, IPs, usernames or
secrets in tracked files.

## Outcome (2026-12-28)

- Implementation commits `11e67c0` (SWR refresh, signature skip, scroll/state
  preservation, subtle indicator, fake-DOM frontend tests) and `59dc703`
  (review follow-ups: item-leave race cancellation, silent error-recovery
  retries, radar week-select reset, stable details keys, manual refresh toast,
  aria-live only for stale/recovery, extra regression tests).
- Merge commit on `main`: `957ea57` (`--no-ff`), pushed to `origin/main`.
- Independent read-only reviews: first `ctx_9100c8897978` (PASS_WITH_P2, 0 P0/P1,
  7 P2), final fresh reviewer `ctx_b7fb01403201` (PASS_WITH_P2, 0 P0/P1; all
  7 prior P2s verified resolved; residual P2s are non-blocking edge polish).
- `merge_gate.py --tier m` (`impl-dispatch ctx_1e10e13c2c38`, `review-dispatch
  ctx_b7fb01403201`): `ok: true`, 3 test commands passed, worktree clean.
- Final-tree tests: `node --test dashboard/web/app.test.js` 16 pass / 0 fail;
  `go vet ./...` clean; `go test -race -count=1 ./...` server/store OK; `python3
  -m unittest discover -s tests` 165 tests OK (privacy hygiene included).
- Deploy: `k3s.deploy_image` `ok: true`, `git_sha: 957ea5769aa0`, image
  `fleet-dashboard:arm64` (linux/arm64), `rollout_seconds: 15.639`,
  `health_status: 200`.
- Live headless Chrome verification across real 60 s auto-refresh ticks:
  board desktop (1440x900) 2 ticks at 63.7 s / 123.7 s, item detail desktop
  2 ticks at 61.9 s / 121.9 s, board mobile (390x844) 1 tick, item mobile
  1 tick — all 0 loading flashes, 0 scroll resets (board column scrollTop 160
  preserved; item scrollY 450 preserved across in-place updates), 0 new
  console/page errors, and header shows `Updated HH:MM`. Pre-existing console
  noise observed identically before and after: edge-injected Cloudflare
  beacon blocked by CSP and `favicon.ico` 401/404. Screenshots and JSON live
  evidence are under `.runtime/deliveries/item-110/`.

## Completion definition

- R1–R5 implemented on the feature branch with the tests above. (done)
- Independent read-only Review returns `PASS` or `PASS_WITH_P2` with 0 P0/P1. (done)
- `merge_gate.py` passes; branch merged `--no-ff` into `main`, pushed, and
  deployed with the repository's container deploy flow. (done)
- Live headless Chrome verification covers the board and an item detail page
  across at least one full auto-refresh interval: 0 loading flashes, 0 scroll
  resets, 0 new console/page errors, with desktop/mobile screenshots and the
  5-part delivery report under `.runtime/deliveries/item-110/`. (done)
