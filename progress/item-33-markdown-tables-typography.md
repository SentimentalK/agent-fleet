# Item 33: GFM pipe tables in delivery reports & delivery-report typography

- **Status**: Delivered (merged `f4decf3`, deployed; evidence below)
- **Repo**: `agent-fleet` (public; zero external Go/Node/build deps; zero personal hostnames/IPs/usernames/secrets)
- **Writable paths**: `dashboard/web/markdown.js`, `dashboard/web/styles.css`, `dashboard/web/markdown.test.js`, `tests/test_markdown_js.py`, this ticket.
- **Not in scope**: server-side asset/caching code, `dashboard/web/app.js` and its tests, the `.model-table` responsive card layout, new dependencies, deployment manifests.

## Background and evidence (observed before the change)

- Delivery reports render through `FleetMarkdown.render` (`dashboard/web/app.js` → `markdownNode(body, "md delivery-body")`). The renderer has blocks for fences, headings, rules, quotes, lists and paragraphs but no table block, so GFM pipe tables become paragraph lines joined with `<br>`.
- Live item #31's delivery report contains a 7-row `| 请求 | Cache-Control | cf-cache-status |` matrix; item #18's report contains a deliverable table. Both currently display as literal pipe text (baseline screenshot `.runtime/deliveries/item-33/item31-before.png`).

## Requirements (user-visible, each with one end-to-end case)

1. **R1 — A GFM pipe table in a delivery report renders as a real table.** Opening an item whose report contains a header row, a delimiter row and body rows shows a bordered table with a distinct header row and one table row per source row; an explicit `:---`/`:---:`/`---:` alignment column is aligned accordingly.
   - Case: `dashboard/web/markdown.test.js` “GFM pipe table builds thead/tbody, alignment classes and inline cells”.
2. **R2 — Wide tables scroll inside their own container.** On a narrow viewport the table scrolls horizontally inside its wrapper while the page itself never overflows; cell contents keep their inline formatting (code, bold, italic, links, bare URLs after CJK punctuation).
   - Case: the same JS suite’s wrapper/class assertions plus the live 390×844 and 1440×900 screenshots in the delivery.
3. **R3 — Table markup can never become executable HTML.** A cell containing `<script>`, `<img onerror=...>`, or `[x](javascript:...)` renders as inert text: no script/img/iframe node is created and only `http(s)` URLs become links.
   - Case: `dashboard/web/markdown.test.js` XSS table test plus the static sink scan in `tests/test_markdown_js.py`.
4. **R4 — Five-section delivery reports read cleanly.** Numbered `h3`/`h4` sections, lists and code blocks get consistent vertical rhythm, indentation and padding in both light and dark themes on desktop and mobile widths.
   - Case: the live screenshots above (the renders are the acceptance surface; no automated visual oracle exists).

## Acceptance commands

```bash
cd dashboard && go vet ./... && go test -race -count=1 ./...
cd .. && python3 -m unittest discover -s tests -v
node --test dashboard/web/markdown.test.js
```

`tests/test_privacy_hygiene.py` must stay green: no hostnames, IPs, usernames or secrets in tracked files.

## Completion definition

- R1–R4 implemented on the feature branch with the tests above; independent read-only Review returns `PASS` or `PASS_WITH_P2` with 0 P0/P1.
- `merge_gate.py --tier m` passes; branch merged `--no-ff` into `main` and pushed.
- Live deployment succeeds; item #31's report shows the rendered table with zero console/CSP errors; desktop and narrow screenshots recorded under `.runtime/deliveries/item-33/`.
- Delivery report (`## 交付汇报`, five sections) written under `.runtime/deliveries/item-33/delivery-report.md`.

## Outcome (2026-12-12)

- Merge commit on `main`: `f4decf36f3274c88e0f7b74daefae6f7a7575bec` (`--no-ff`); feature commits `fa59d23`, `d45e5db`, `99f1716`, `e49cd01`.
- Independent read-only Review, four rounds: `fa59d23` → `PASS_WITH_P2` (0 P0/P1; trailing-whitespace rows); `d45e5db` → `FAIL` (P1: ≤1023px cards stayed fit-content, so a wide table widened the page); `99f1716` → `PASS_WITH_P2` (P2: sibling cards shared the same geometry); `e49cd01` → `PASS` (P0=0/P1=0/P2=0). `merge_gate.py --tier m` → PASS, implementation dispatch ≠ review dispatch.
- GFM tables: `splitTableRow` (outer pipes optional, `\|` escapes, code-span pipes kept, ≤3 leading spaces, trailing whitespace allowed), `delimiterAlignments` (`:---`/`:---:`/`---:` → `md-align-left/center/right` classes), 1+ body rows with ragged-cell padding/truncation, `<div class="md-table-wrap"><table class="md-table">` wrapper. Zero HTML sinks; every node is `createElement`/`createTextNode`/`textContent`.
- Narrow layout root cause fixed once: `@media (max-width: 1023px) .item-layout { align-items: stretch }` so every item card (delivery, goal, timeline, references, metadata) gets the line width and wide tables scroll inside their wrapper instead of widening the page.
- Evidence: `go vet` clean; `go test -race -count=1 ./...` ok; `python3 -m unittest discover -s tests` 118 tests OK; `node --test dashboard/web/markdown.test.js` 17 pass. Live deployment `git_sha=f4decf36f327`, `health_status=200`; item page renders 2 tables (report + the same comment in the timeline), 0 page overflow at 390/768/1024/1440, wrapper scrolls on mobile, dark theme header `rgb(23,32,51)` on `rgb(203,213,225)`. Artifacts: `.runtime/deliveries/item-33/` (`deploy.json`, `live-verification.json`, `live-assets.json`, screenshots). The only console entry is the edge-injected Cloudflare beacon blocked by `script-src 'self'`; it appears identically on the untouched board page.
- Known deviation: a header + delimiter row with no body row stays a paragraph (the ticket requires 1+ body rows), locked by the `malformed pipe lines stay plain paragraphs` case.
