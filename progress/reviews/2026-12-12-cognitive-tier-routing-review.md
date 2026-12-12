# Independent Read-Only Review — Two-Axis Routing & Standing Rules (`agent-fleet`)

- **Date**: 2026-12-12
- **Branch**: feature branch `cognitive-tier-conductor`
- **Reviewed range**: `6ddb4b3..2ad2175` (`main..HEAD`)
- **Reviewer**: Independent read-only Hands worker (`omp / opencode-go/deepseek-v4.1-flash`, effort `high`, dispatches `ctx_bb1cc3f86665` → `ctx_805ad8b74bfa`)
- **Verdict**: **APPROVE** (`P0: 0`, `P1: 0`)

## Review Rounds & Resolution

### Round 1 (`6ddb4b3..9253da3`) — `REQUEST_CHANGES`
- **P0**: None.
- **P1 #1 (sibling repo `ceo-orchestration`)**: Invalid inputs in `tools/model_pool.py` exited `1` instead of `2` (conflating invalid arguments with quota exhaustion). **Resolved** in `ceo-orchestration` commit `ddbeb07`.
- **P1 #2 (pre-existing on `main` in `tests/test_privacy_hygiene.py`)**: Tracked privacy test previously embedded split string literals of personal/host tokens. **Resolved** in `agent-fleet` commit `2ad2175` by replacing hardcoded tokens with generic structural regexes (absolute home paths, RFC 6598 CGNAT IPs, non-example emails), dynamic runtime identity checks, optional `FLEET_PRIVACY_FORBIDDEN` env var, and synthetic leak self-tests.

### Round 2 (`9253da3..2ad2175`) — `APPROVE`
- **P0**: None.
- **P1**: None. All P1 findings independently re-verified against live diffs and test suites.
- **Non-blocking P2 notes tracked for future follow-up**:
  - Document `FLEET_PRIVACY_FORBIDDEN` in `README.md` Testing section if CI customization is needed.
  - Explicit `--profile lite --cognitive-tier brain` remains a documented escape hatch (D3) that emits `routing_warnings` / `note:`; consider tightening if human-override escapes should require an additional flag later.
  - `lite` profile lacks `看图` role (pre-existing); document or add if needed.
  - Pre-existing placeholder cleanup opportunity noted in sibling repo `ceo-orchestration` (`tools/host_capacity.py` and `tools/remote_clean_check.py` example flags, outside this branch's diff).

## Verification Run by Reviewer
- `git status --short`: clean before and after review.
- `python3 -m unittest discover -s tests -v`: 37 tests, `OK` (including `test_privacy_hygiene.py` and `TwoAxisRoutingTests`).
- Live CLI smokes verified:
  - `--role Master --repo public` → `profile=lite`, `OpenCode Go` (exit 0)
  - `--cognitive-tier brain --role Conductor --repo public` → `profile=brain`, `Antigravity / gemini-4-neon` (exit 0; exhausted 3p bucket and unauthenticated plans skipped)
  - `--cognitive-tier hands --role Master --repo public` → `profile=lite`, `OpenCode Go` (exit 0)
  - `--profile lite --role Master --repo private` → 0 candidates (`public_only plan disallowed for private repo`, exit 1)
  - `--task-nature implement --repo private` → `profile=pro`, `Antigravity` (zero `public_only` candidates)
