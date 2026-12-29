# agent-fleet

Public-safe personal AI control plane: bot definitions, minimal static model/compute policies, secret path contracts, local-only override overlays, and deterministic on-the-fly probing & health checks.

## Design Principle

- **Static files hold ONLY minimal, slow-changing policies and templates.**
- **Live state** (installed agents, active subscriptions, quotas, Antigravity buckets, 429 cooldowns, Instabox/Modal/Infisical/telemetry health) is **always calculated on the fly** via deterministic CLI scripts.
- **Public-repo safe by default:** no usernames, private hostnames, Tailscale IPs, or secret values are tracked in git. Host-specific overrides live in gitignored `*.local.yaml` files (`policy/models.local.yaml`, `policy/compute.local.yaml`, `secrets/layout.local.yaml`) which are deep-merged automatically at runtime.
- **Cost & privacy routing defaults (opt-out confidentiality):** when `--profile` is omitted, public repos and ordinary private code repos default to `lite` (`OpenCode Go / opencode-go/deepseek-v4.1-flash`) for `hands` tasks; repos marked confidential in gitignored `policy/repos.local.yaml` (`confidential: true` / `allow_public_models: false`) or matching `confidential_patterns` stay strictly blocked from `public_only` and route to `pro` (`allowed_repos: all`, e.g. `Antigravity`). Explicit legacy `--repo private` remains a fail-closed override.
- **Runtime directory contract:** unpublished dev projects and orchestration scratch artifacts (specs, logs, caches, local run data) stay in the target repo's gitignored `.runtime/`, never in `$HOME` / `~/.local/state/`; published desktop apps or long-running services may live under `$HOME`, but each product owns exactly one single-root directory (OS-conventional, `<APP>_HOME`-overridable) and must not scatter across multiple dirs.
- **Clean-context dispatch:** Home Chat stays high-level (alignment, routing, risk checks, final summaries) and rotates to a fresh chat at a quiet boundary when it gets long — never cutting off a substantive reply, and carrying any `Pending reply` in `memory/handover.md` into the new chat so no user message goes unanswered. S-sized single-file/config tweaks go to one Worker; M+ multi-module or cross-repo work fans out to an independent project Conductor (per the target repo's `ceo-orchestration/roles/conductor.md`, with new top-level worktrees under the target repo when isolation helps) instead of micromanaging from Home Chat. Every dispatch carries **What** (business goal + success criteria), **Guardrails** (`.runtime/` scratch, zero secrets, visibility-based model tier), and **Oracle** (objective acceptance checks) — never low-level schema/function/implementation *How*.

## Repository Boundaries

| Repository | Responsibility |
| --- | --- |
| `agent-fleet` (this repo) | Bot SOUL/MEMORY templates, model/compute policies, secret layout contract, live probe/doctor/bootstrap CLIs |
| `LifeOS` | Personal memory, preferences, decisions, and high-level project goals |
| `ceo-orchestration` | Generic multi-agent orchestration protocol (`roles/conductor.md`, etc.) |
| `ceo-agent-runtime` | Reusable business automation capabilities |

## Layout

```text
agent-fleet/
├── bin/
│   └── fleet                          # Unified CLI wrapper (probe | doctor | cooldown | bootstrap | sync-board | publish-radar)
├── bots/
│   ├── bootstrap.py                   # Idempotent bot symlink & template installer (--dry-run / --apply)
│   └── chief-of-staff/
│       ├── SOUL.md                    # Canonical Chief of Staff bot persona & routing rules
│       └── MEMORY.template.md         # Minimal pointer template for ~/.orca/bots/chief-of-staff/MEMORY.md
├── dashboard/
│   ├── cmd/fleet-board/main.go        # Go stdlib server: env config, timeouts, graceful shutdown
│   ├── internal/model/                # Schema-v1 types + fail-closed validators
│   ├── internal/store/                # Atomic per-host/per-week JSON store + multi-host merge
│   ├── internal/server/               # HTTP contract, Bearer auth, security headers
│   ├── web/                           # Embedded zero-build SPA (index.html, styles.css, app.js)
│   ├── Dockerfile                     # Multi-stage ARM64 static binary on distroless nonroot
│   └── README.md                      # Build/run/env/API/storage docs
├── policy/
│   ├── models.yaml                    # Static model plans, privacy constraints, and pro/lite/brain profiles with profile_matrix
│   ├── repos.example.yaml             # Example gitignored repo confidentiality registry (opt-out default-allow + confidential blocks)
│   ├── compute.yaml                   # Generic 4-environment compute + board publishing policy
│   └── compute.local.example.yaml     # Example gitignored policy/compute.local.yaml override
├── secrets/
│   ├── layout.yaml                    # Generic Infisical project/path contract (zero values)
│   └── layout.local.example.yaml      # Example gitignored secrets/layout.local.yaml override
├── tools/
│   ├── probe.py                       # On-the-fly live discovery & dispatch candidate selector
│   ├── doctor.py                      # Deterministic health checker (--json / --quiet-ok)
│   ├── cooldown.py                    # Short-TTL 429 / transient error circuit breaker
│   ├── sync_board.py                  # Publish this host's Orca Items + live workers to the board
│   └── publish_radar.py               # Validate weekly radar JSON; push board + VictoriaMetrics
└── tests/                             # Unit test suite (python3 -m unittest)
```

## Local Overrides (`*.local.yaml`)

Copy the example templates and customize locally (gitignored automatically):

```bash
cp policy/compute.local.example.yaml policy/compute.local.yaml
cp secrets/layout.local.example.yaml secrets/layout.local.yaml
```

`tools/probe.py` and `tools/doctor.py` automatically deep-merge sibling `*.local.yaml` files when present (`policy/models.local.yaml`, `policy/compute.local.yaml`, `secrets/layout.local.yaml`).

## Quick Usage

```bash
# Full live snapshot (installed agents, quotas/buckets, cooldowns, compute, auth)
./bin/fleet probe --all
./bin/fleet probe --all --json
# Same snapshot with repo provenance (visibility source + exemption metadata)
./bin/fleet probe --all --repo-path .

# Pick ranked runnable dispatch candidates (public defaults to lite, private defaults to pro)
./bin/fleet probe --role Master --repo public
./bin/fleet probe --role Master --repo private
./bin/fleet probe --profile pro --role Master --repo public

# Probe compute & auth readiness only
./bin/fleet probe --compute

# Deterministic health check (exit 0 when healthy; --quiet-ok prints nothing if healthy)
./bin/fleet doctor
./bin/fleet doctor --quiet-ok
./bin/fleet doctor --json

# Manage 429 / transient error circuit-breaker cooldowns
./bin/fleet cooldown set "Antigravity / gemini-4-neon" --seconds 600 --reason "HTTP 429"
./bin/fleet cooldown list
./bin/fleet cooldown clear "Antigravity / gemini-4-neon"
# Cooldown state defaults to <main-repo-root>/.runtime/cooldown.json (FLEET_STATE_DIR overrides)

# Preview or apply bot symlinks and templates (supports FLEET_CODES_DIR override)
./bin/fleet bootstrap --list
./bin/fleet bootstrap --bot chief-of-staff --dry-run
./bin/fleet bootstrap --bot chief-of-staff --apply

# Publish this host's Orca Items to the fleet board (token comes from env only)
FLEET_INGEST_TOKEN=... ./bin/fleet sync-board --url https://fleet.example.com --host-id workstation-a
./bin/fleet sync-board --dry-run

# Validate and publish a weekly model-market radar snapshot
FLEET_INGEST_TOKEN=... ./bin/fleet publish-radar --file .runtime/radar/2026-W50.json
./bin/fleet publish-radar --file .runtime/radar/2026-W50.json --dry-run
```

## Fleet Dashboard (`dashboard/`)

A Go stdlib single-binary service serves two read views and accepts independent
per-host pushes. The SPA is embedded with `go:embed`; there is no Node build.

- **Tasks Board:** five Orca status columns merged across hosts, a host
  online/offline strip, per-card host badges, and `working` / `idle` /
  `stale_working` / `host_offline` activity derived at request time.
- **Model Radar:** weekly decision card, USD/CAD summary, sortable three-tier
  model table, week history switcher, and an optional Grafana link from
  `FLEET_GRAFANA_URL`.
- **Storage:** one atomic JSON file per host (`/data/hosts/<host_id>.json`) and
  per ISO week (`/data/radar/YYYY-Www.json`). Offline hosts never lose cards and
  publishers never clobber each other.
- **Auth:** read routes sit behind Traefik BasicAuth in the cluster; ingest
  routes use a constant-time `Authorization: Bearer` check inside the app on a
  separate Ingress rule, avoiding the BasicAuth/Bearer header collision.

Configure publishing in gitignored `policy/compute.local.yaml` (`board.url`,
`board.host_id`, `board.host_label`, optional `board.project_rules` and
`board.exclude_title_regex`). `FLEET_INGEST_TOKEN` is read from the environment
only, never from YAML or argv. See `dashboard/README.md` for the full API,
environment, and build contract.

## Two-axis routing (visibility × cognitive tier)

Repo visibility is the privacy hard gate; cognitive tier (`hands` execution vs. `brain` 0→1 thinking) is the
capability/cost selector. When `--profile` is omitted, the matrix picks the profile:

| repo \ tier | `hands` | `brain` |
| --- | --- | --- |
| `public` | `lite` | `brain` |
| ordinary `private` (`default_allow`) | `lite` | `brain` |
| confidential `private` (`confidential_blocked`) | `pro` | `brain` |

Confidentiality is opt-out for ordinary code repos: `--repo-path` resolves actual
visibility via `gh` and defaults ordinary private repos to `default_allow` (DeepSeek
permitted for `hands`). Repos marked `confidential: true` or `allow_public_models: false`
in `policy/repos.local.yaml` (or matching `confidential_patterns`, plus built-in
`*confidential*`) resolve to `confidential_blocked` and strictly block `public_only`.

Precedence: explicit `--profile` > matrix > legacy repo default. Legacy `--repo private` (without
`--repo-path`) stays fail-closed (`pro`, `public_only` blocked). Tier comes from `--cognitive-tier`, else
`--task-nature`, else a brain-native role. The `brain` profile is pro-tier only and never falls back to
`lite`: with no frontier candidate the probe exits 1 (fails closed) rather than silently handing Brain work
to Hands.

```bash
./bin/fleet probe --task-nature research --repo public
./bin/fleet probe --cognitive-tier brain --role Conductor --repo private
./bin/fleet probe --task-nature implement --repo public
```

## Testing

```bash
python3 -m unittest discover -s tests -v
```
