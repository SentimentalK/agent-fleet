# Item 110: Fleet Board silent background refresh (SWR, zero loading flash)

- **Status**: In Progress (implementation on feature branch; deploy + live verification pending)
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
   - Case: same test plus `board background refresh skips unchanged renders and preserves scroll on change` in `dashboard/web/app.test.js`; signature unit test `content signature ignores server clock and age fields`.
3. **R3 — Changed data updates in place without losing reading context.**
   Board window/column scroll, item window scroll, open `<details>`, open
   screenshot lightbox, timeline filter/order, board search/filter/mobile-tab
   state all survive a changed background refresh with no loading flash.
   - Case: `board background refresh skips unchanged renders and preserves scroll on change` and `item auto-refresh stays silent, preserves scroll/modal/state, and degrades to a stale badge`.
4. **R4 — Hidden tabs do not poll.** The 60 s timer skips refresh when
   `document.hidden` / `visibilityState === "hidden"`.
   - Case: `scheduled refresh is skipped while the document is hidden` in `dashboard/web/app.test.js`.
5. **R5 — Transient background errors stay silent.** A failed background
   fetch keeps last good data in place, shows a subtle `Stale · updated HH:MM`
   header badge instead of an error screen or toast, and clears on the next
   successful refresh. Successful refreshes show a subtle `Updated HH:MM`.
   - Case: item stale-badge assertions in `dashboard/web/app.test.js` plus the
     `#refresh-status` element in `dashboard/web/index.html` / `styles.css`.

## Acceptance commands

```bash
node --test dashboard/web/app.test.js
cd dashboard && go vet ./... && go test -race ./...
python3 -m unittest discover -s tests
```

`tests/test_privacy_hygiene.py` must stay green: no hostnames, IPs, usernames or
secrets in tracked files.

## Completion definition

- R1–R5 implemented on the feature branch with the tests above.
- Independent read-only Review returns `PASS` or `PASS_WITH_P2` with 0 P0/P1.
- `merge_gate.py` passes; branch merged `--no-ff` into `main`, pushed, and
  deployed with the repository's container deploy flow.
- Live headless Chrome verification covers the board and an item detail page
  across at least one full auto-refresh interval: 0 loading flashes, 0 scroll
  resets, 0 console/page errors, with desktop/mobile screenshots and the
  5-part delivery report under `.runtime/deliveries/item-110/`.
