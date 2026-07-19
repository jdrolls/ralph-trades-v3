# BetterDora Documentation Sync Plan

## Context

The session wrap-up’s GPT read-only audit found several operational documents describing retired topology: a fixed 16-worker discovery engine, Tradovate as the primary execution route, three-host parity coverage, and legacy post-market audit scheduling. These discrepancies make real-money operations harder to run safely. The goal is to align the authoritative operational documentation with the tracked implementation, without touching unrelated working-tree artifacts.

## Scope

- Leave `Plans/modular-brewing-eich.md` and `interceptor-screenshot-1784204459418.jpg` untouched; they are pre-existing untracked artifacts unrelated to this documentation pass.
- Correct only source-verified drift. Do not invent a new process or claim deployment coverage the scripts do not currently provide.
- Preserve the repo’s existing documentation style and links.

## Implementation

1. Update `AGENTS.md` and root `CLAUDE.md` operational guidance:
   - Replace fixed 16-worker/17-process claims with the actual sizing precedence: environment overrides, then `mode.json`, then box-derived sizing through `resolve_box_sizing()`.
   - Correct engine deployment language so it does not claim `scripts/deploy.sh all` deploys/restarts discovery.
   - Remove the duplicated API/dashboard deployment commands in the root deployment example.
   - State the actual present parity-check scope rather than implying discovery is checked when the active script checks one `DORA_HOST` (normally `ralph-live`).

2. Update documentation navigation and architecture in `docs/INDEX.md` and `docs/PROJECT_OVERVIEW.md`:
   - Replace stale root paths with their current archived paths.
   - Replace the retired five-`SimRalph` and static-metals descriptions with current DB-driven availability and current provisioning references.
   - Describe CrossTrade as the default live execution path, with Tradovate retained only as fallback.
   - Replace the legacy three-phase Apex simulator description with the current Eval/PA model.
   - Fix source-map paths: `engine/src/learning/bayesian.py` and modular API route mounts under `api/src/routes/`.

3. Update operations documents:
   - In `docs/RUNBOOK.md`, eliminate fixed worker-count synchronization instructions and document the box-aware sizing precedence.
   - Make the ralph-live `post-market-audit-standalone.sh` timer the primary producer; note that discovery’s nightly batch excludes it by default.
   - In `docs/GIT_WORKFLOW.md` and `docs/DEPLOYMENT_PARITY.md`, accurately state present parity coverage and replace obsolete every-30-minute/Telegram-success guidance with the daily Mac self-heal behavior and exception-only alerts.

4. Verification:
   - Search each updated claim against `engine/src/config.py::resolve_box_sizing`, `scripts/deploy.sh`, `scripts/autodeploy.sh::deploy_engine`, `engine/src/live/executor.py`, `engine/src/core/apex.py`, `scripts/check-deploy-parity.sh`, and the relevant systemd/timer scripts.
   - Check all edited Markdown links point to tracked paths.
   - Inspect the final diff and ensure only the planned docs are modified.
   - Do not stage, commit, or push without a separate explicit approval of the proposed commit message.
