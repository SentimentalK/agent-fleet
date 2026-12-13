# Item 31: Fleet Board stale-asset blank page & narrow-viewport default tab

- **Status**: In progress (implementation branch `sentimentalk/item31-cache-bust-default-tab`)
- **Repo**: `agent-fleet` (public; zero external Go/Node/build deps; zero personal hostnames/IPs/usernames)
- **Writable paths**: `dashboard/web/index.html`, `dashboard/web/app.js`, `dashboard/web/app.test.js` (new), `dashboard/internal/server/server.go`, `dashboard/internal/server/server_test.go`, `tests/test_app_js.py` (new), this ticket.
- **Not in scope**: `dashboard/web/markdown.js`, `dashboard/web/styles.css` content, login-page asset versioning, new dependencies, deployment manifests.

## Background and evidence (observed before the change)

- The embedded SPA is served from Go with `Cache-Control: no-cache` for `/app.js`, `/markdown.js`, `/styles.css`, but the public edge in front of the board rewrites the browser cache TTL to `max-age=14400` (4 h). Verified live: `/` returned `no-store`/`DYNAMIC`, while `/app.js`, `/markdown.js`, `/styles.css` returned `max-age=14400`, unversioned URLs.
- `index.html` references `/styles.css`, `/markdown.js` and `/app.js` with no version token, so after a deploy that changes DOM structure a returning browser can run a 4-hour-old `app.js` against a fresh `index.html` and paint a blank board.
- On narrow viewports the board collapses into status tabs and the initial tab is hard-defaulted to `needs_you`; when `needs_you` has 0 cards and `planned`/`done` have cards, the first screen is the literal text “Nothing here.”.

## Requirements (user-visible, each with one end-to-end case)

1. **R1 — A returning browser never mixes old JS/CSS with a new page.** After a deploy that changes the SPA, reloading the board renders the new UI instead of a blank page: the served `index.html` links every asset with a content-derived `?v=<12-hex>` token, and asset responses with a matching token are cacheable-forever while unversioned or mismatched requests always revalidate.
   - Case: `TestIndexAssetVersionsAndCacheHeaders` in `dashboard/internal/server/server_test.go` (index body has `?v=<12-hex>` for all three assets; matching `v` → `public, max-age=31536000, immutable`; missing/wrong `v` → `no-cache`; `/item/<host>/<n>` serves the same versioned HTML).
2. **R2 — A narrow-screen visitor sees real content, not “Nothing here.”.** With no explicit tab choice stored and `needs_you` empty, the board opens on the first non-empty column in the order `needs_you → in_progress → waiting → planned → done`; an explicit tab click still wins and survives a reload.
   - Case: `dashboard/web/app.test.js` (run by `tests/test_app_js.py`) asserting `pickDefaultMobileStatus` for empty/`needs_you`/priority/stored-selection inputs, plus the manual narrow-viewport screenshot recorded in the delivery.

## Acceptance commands

```bash
cd dashboard && go vet ./... && go test -race ./...
cd .. && python3 -m unittest discover -s tests -v
```

`tests/test_privacy_hygiene.py` must stay green: no hostnames, IPs, usernames or secrets in tracked files.

## Completion definition

- Both requirements implemented on `sentimentalk/item31-cache-bust-default-tab` with the tests above.
- Independent read-only Review returns `PASS` or `PASS_WITH_P2` with 0 P0/P1.
- `merge_gate.py` passes; branch merged `--no-ff` into `main`, pushed, and deployed; live response headers and a narrow-viewport screenshot recorded under `.runtime/deliveries/item-31/`.
