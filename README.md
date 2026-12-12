# agent-fleet

Public-safe personal AI control plane: bot definitions, minimal static model/compute policies, secret path contracts, local-only override overlays, and deterministic on-the-fly probing & health checks.

## Design Principle

- **Static files hold ONLY minimal, slow-changing policies and templates.**
- **Live state** (installed agents, active subscriptions, quotas, Antigravity buckets, 429 cooldowns, Instabox/Modal/Infisical/telemetry health) is **always calculated on the fly** via deterministic CLI scripts.
- **Public-repo safe by default:** no usernames, private hostnames, Tailscale IPs, or secret values are tracked in git. Host-specific overrides live in gitignored `*.local.yaml` files (`policy/models.local.yaml`, `policy/compute.local.yaml`, `secrets/layout.local.yaml`) which are deep-merged automatically at runtime.
- **Cost & privacy routing defaults:** when `--profile` is omitted, `--repo public` defaults to `lite` (`OpenCode Go / opencode-go/deepseek-v4.1-flash`) and `--repo private` defaults to `pro` (`allowed_repos: all`, e.g. `Antigravity`).
- **Runtime directory contract:** unpublished dev projects and orchestration scratch artifacts (specs, logs, caches, local run data) stay in the target repo's gitignored `.runtime/`, never in `$HOME` / `~/.local/state/`; published desktop apps or long-running services may live under `$HOME`, but each product owns exactly one single-root directory (OS-conventional, `<APP>_HOME`-overridable) and must not scatter across multiple dirs.
- **Clean-context dispatch:** Home Chat stays high-level (alignment, routing, risk checks, final summaries) and asks the owner to start a fresh chat when it gets long. S-sized single-file/config tweaks go to one Worker; M+ multi-module or cross-repo work fans out to an independent project Conductor (per the target repo's `ceo-orchestration/roles/conductor.md`, with new top-level worktrees under the target repo when isolation helps) instead of micromanaging from Home Chat. Every dispatch carries **What** (business goal + success criteria), **Guardrails** (`.runtime/` scratch, zero secrets, visibility-based model tier), and **Oracle** (objective acceptance checks) — never low-level schema/function/implementation *How*.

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
│   └── fleet                          # Unified CLI wrapper (probe | doctor | cooldown | bootstrap)
├── bots/
│   ├── bootstrap.py                   # Idempotent bot symlink & template installer (--dry-run / --apply)
│   └── chief-of-staff/
│       ├── SOUL.md                    # Canonical Chief of Staff bot persona & routing rules
│       └── MEMORY.template.md         # Minimal pointer template for ~/.orca/bots/chief-of-staff/MEMORY.md
├── policy/
│   ├── models.yaml                    # Static model plans, privacy constraints, and pro/lite/brain profiles with profile_matrix
│   ├── compute.yaml                   # Generic 4-environment compute routing policy
│   └── compute.local.example.yaml     # Example gitignored policy/compute.local.yaml override
├── secrets/
│   ├── layout.yaml                    # Generic Infisical project/path contract (zero values)
│   └── layout.local.example.yaml      # Example gitignored secrets/layout.local.yaml override
├── tools/
│   ├── probe.py                       # On-the-fly live discovery & dispatch candidate selector
│   ├── doctor.py                      # Deterministic health checker (--json / --quiet-ok)
│   └── cooldown.py                    # Short-TTL 429 / transient error circuit breaker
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
```

## Two-axis routing (visibility × cognitive tier)

Repo visibility is the privacy hard gate; cognitive tier (`hands` execution vs. `brain` 0→1 thinking) is the
capability/cost selector. When `--profile` is omitted, the matrix picks the profile:

| repo \ tier | `hands` | `brain` |
| --- | --- | --- |
| `public` | `lite` | `brain` |
| `private` | `pro` | `brain` |

Precedence: explicit `--profile` > matrix > legacy repo default. Tier comes from `--cognitive-tier`, else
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
