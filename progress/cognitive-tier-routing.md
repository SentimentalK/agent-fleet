# Ticket: Two-Axis Routing — Repo Visibility × Cognitive Tier

- Status: IN REVIEW (feature branch `cognitive-tier-conductor`, not merged)
- Owner: Frontier Brain Conductor (design, contracts, acceptance); Hands workers (code, tests, review)
- Sibling ticket: `ceo-orchestration` `progress/cognitive-tier-v1.6.md` (rules `v1.6`, `tools/model_pool.py` passthrough)

## Why

Routing used one axis: repo visibility (`public` → `lite`, `private` → `pro`). Practice shows a second,
orthogonal axis — the *cognitive nature* of the work:

| Cognitive tier | Nature | Token profile | Best pool |
| --- | --- | --- | --- |
| `hands` (Execution Hands) | Spec-driven, verifiable: implement/test from a crisp blueprint, debug against clear failure signals, k8s/CI packaging, mechanical search & data gathering, routine independent review | High volume, objective oracle exists | `lite` (DeepSeek Flash, ~1/10–1/20 cost) |
| `brain` (Frontier Brain) | 0→1, high ambiguity, no unit test yet: open-ended research & hypothesis framing, product/UX/IA design ("would a human get this in 3 seconds?"), architecture trade-offs with no existing wheel, high-level Conductor from a bare goal | Low volume, judgment-bound | frontier `pro` (Antigravity `claude-opus-5-5` / `gemini-4-neon`, Claude) |

Decision test: **can an acceptance command be written before work starts?** Yes → `hands`. No → `brain`.

## Frozen design (blueprint)

### D1. Two orthogonal axes, two different jobs

- **Visibility = privacy hard gate.** Unchanged and enforced per candidate on *every* profile:
  `private` admits only plans with `allowed_repos: all`; `public_only` plans are never eligible.
- **Cognitive tier = capability/cost selector.** Chooses the profile (which model class leads).

### D2. Profile matrix (only when `--profile` is omitted and a tier resolves)

| repo \ tier | `hands` | `brain` |
| --- | --- | --- |
| `public` | `lite` | `brain` |
| `private` | `pro` | `brain` |

Stored in `policy/models.yaml` as `profile_matrix`. New profile `brain`: `allowed_tiers: [pro]`, frontier
models only, every role defined. **Brain fails closed**: no lite fallback, so a Brain task is never
silently handed to Hands; when no frontier candidate is available the probe exits 1 and the caller waits
for quota or asks the owner (an explicit downgrade is a human decision).

### D3. Tier resolution precedence (first match wins)

1. `--cognitive-tier brain|hands` (explicit).
2. `--task-nature <name>` → `task_natures.<name>.cognitive_tier`.
3. Role default → `role_cognitive_tier` (only the new brain-native roles `调研`, `设计`).
4. None → legacy behaviour (`default_profile_by_repo`), byte-for-byte identical to before.

Profile precedence: explicit `--profile` > `profile_matrix[repo][tier]` > `default_profile_by_repo`.
Conflicts (explicit profile vs. tier, explicit tier vs. task nature) are allowed but reported as
`routing_warnings`.

### D4. Task natures (`--task-nature`)

| Task nature | Tier | Default role |
| --- | --- | --- |
| `research` | brain | `调研` |
| `design` | brain | `设计` |
| `architecture` | brain | `设计` |
| `frontier-conductor` | brain | `Conductor` |
| `implement` | hands | `编码、测试、脚本` |
| `debug` | hands | `编码、测试、脚本` |
| `packaging` | hands | `编码、测试、脚本` |
| `gathering` | hands | `采集` |
| `review` | hands | `独立 Review` |
| `execution-conductor` | hands | `Conductor` |

`--role` still wins over a task nature's default role. New roles (aliases): `调研` (`research`),
`设计` (`design`), `采集` (`gathering`) — defined in `pro`, `lite`, `brain`.

### D5. Backward compatibility contract

- Every existing invocation (`--profile pro|lite`, `--role`, `--repo`, `--all`, `--compute`, `--threshold`,
  `--json`) yields the same profile, candidates, exit code and text header as before.
- New JSON keys are additive: `cognitive_tier`, `cognitive_tier_source`, `task_nature`, `profile_source`,
  `routing_warnings` (role mode); `profile_matrix` (`--all`).
- Text header gains ` cognitive_tier=… task_nature=…` **only** when a tier resolves.
- `--cognitive-tier` without `--role`/`--task-nature` and unknown task natures exit 2.

### D6. Two-Stage Handoff (Brain → Hands)

Default for new/exploratory projects: Stage 1 Frontier Brain produces a validated Design Blueprint /
Research Decision (chosen option + rationale, rejected options, contracts, acceptance commands, non-goals)
committed to the target repo `progress/`; owner signs off where judgment is needed. Stage 2 Hands
Conductor/Workers execute the frozen blueprint. If Hands finds the blueprint wrong, stop and return to
Stage 1 — never redesign inside execution.

## CLI examples

```bash
bin/fleet probe --task-nature research --repo public            # profile=brain role=调研
bin/fleet probe --cognitive-tier brain --role Conductor --repo private   # profile=brain (all-repo plans only)
bin/fleet probe --task-nature implement --repo public           # profile=lite (DeepSeek)
bin/fleet probe --task-nature implement --repo private          # profile=pro (DeepSeek skipped)
bin/fleet probe --role Master --repo public                     # legacy: profile=lite, unchanged
```

## Oracle

- `python3 -m unittest discover -s tests -v` green, incl. `test_privacy_hygiene.py` and new matrix /
  backward-compat / private-never-public_only / brain-fails-closed tests.
- Independent read-only review `APPROVE`, zero open P0/P1, recorded in `progress/reviews/`.

## Progress

- [x] Blueprint frozen (this file).
- [x] `policy/models.yaml` + `tools/probe.py` + tests + README (Hands worker, `248be58`).
- [x] `bots/chief-of-staff/SOUL.md` dispatcher rules + standing rules (plain-language delivery & evidence contract, proactive rule-capture, `host-telemetry` capacity truth).
- [x] Independent review recorded (`progress/reviews/2026-12-12-cognitive-tier-routing-review.md`, `APPROVE`, 0 P0/P1; P1 fixes in `2ad2175`).
