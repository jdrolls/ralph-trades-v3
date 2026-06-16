# Non-RTH Deployment Safety Gates — EPIC #595 P2

**Issue:** [#599](https://github.com/jdrolls/ralph-trades-v3/issues/599) (EPIC [#595](https://github.com/jdrolls/ralph-trades-v3/issues/595) Phase P2)
**Status:** FOUNDATION slice shipped. Gates C/D/E are follow-up PRs (see "Deferred" below).

## Why

P1 (session-grid scoring, #598) discovers each winner's `best_session`
(`winners.best_session` ∈ `RTH | GLOBEX | OVERLAP | NY_EXT | LONDON | ASIA | NULL`).
The live executor today only trades RTH (09:30–16:00 ET — `SessionConfig.can_enter`,
`engine/src/live/session.py`). A winner whose edge lives in a NON-RTH window cannot
be deployed funded with that session until it clears per-session slippage + per-firm
legality + tight-stop + gap gates. **Invariant: missing data = BLOCKED, never
assumed-safe (fail-closed).**

"Non-RTH" for the deploy gate = `best_session` NOT in `{RTH, NULL}`. **GLOBEX (the
24/5 baseline, no session filter) is non-RTH** — deploying it means full overnight
exposure, the most dangerous case.

## Foundation gates (this PR)

### Gate A — per-firm overnight legality
`engine/src/core/firm_configs.py` `FirmConfig` carries two deploy-gate fields:
- `overnight_holds_allowed: bool = False` — firm permits holding past session / overnight.
- `mandatory_flat_time: Optional[str] = None` — "HH:MM" ET flat deadline; `None` = unverified.

Defaults are conservative/fail-closed. **Per-firm verified values are NOT guessed** —
operators populate them from authoritative firm docs (overnight-hold + EOD-trail flat
deadline) before any real non-RTH deploy. The pure predicate lives in
`engine/src/core/session_deploy_gate.py`:
- `evaluate_legality(firm, best_session)` — rejects a window that wraps overnight (ASIA)
  or is GLOBEX when the firm prohibits overnight, or whose end crosses the firm's
  `mandatory_flat_time`. Fail-closed on unknown firm or unknown flat-time for a non-RTH
  window. **RTH / NULL are never blocked.**
- `evaluate_nonrth_deploy_gate(...)` — a non-RTH session requires session-specific
  edge validation AND legality AND a passing per-session slippage record; the slippage
  record producer is Gate C (deferred), so every non-RTH candidate currently fails
  closed here.

### Gate B — per-firm news lockout (generalized)
`engine/src/core/firm_news_calendar.py` is now firm-keyed via `_NEWS_ENFORCED_FIRMS`
and a shared `_build_macro_windows()` (FOMC / CPI / NFP / ECB / Treasury). Today only
`bulenox` is enrolled, so executor behavior is **identical** to the prior Bulenox-only
gate. The executor method generalized from `_check_bulenox_news_lockout` to
`_check_firm_news_lockout` (`engine/src/live/executor.py`), keyed on every follower
firm. To enforce news lockout for another firm, add it to `_NEWS_ENFORCED_FIRMS`.
See [11-BULENOX-NEWS-LOCKOUTS.md](11-BULENOX-NEWS-LOCKOUTS.md).

### Promotion predicate — held RTH-only
`scripts/refresh_bench.ts` `promoteVerifiedBenchRows` reads `winners.best_session`.
A non-RTH candidate is logged + annotated `held_rth_only` (`isNonRthBestSession`): the
seat still promotes as a standard RTH seat (the executor only trades RTH); its non-RTH
session is **withheld** pending P2 gates.

### Canary — runtime hard block
`scripts/live-trading-check.sh` **Gate 13** fail-closed-blocks (CRITICAL, exit 2) any
enabled `role != 'bench'` live seat carrying a non-RTH session window
(`session_start`/`session_end` set and not 09:30–16:00). Bench seats are excluded —
forward-test is exactly where a non-RTH window is meant to be sim-deployed first. Since
no slippage+legality record source exists yet, ANY non-RTH live seat is blocked until a
follow-up PR (Gate C) supplies a verified record.

## Deferred (follow-up PRs)

- **Gate C** — survivorship-aware per-session slippage measurement (count unfilled +
  fill-then-instant-stop signals; ET-hour-stratified floors; `n<30` = fail-closed).
  Chicken-and-egg: no non-RTH live fills exist yet, so the candidate window must be
  sim/bench-deployed first to accrue ≥30 in-window paired fills.
  See [12-COPY-TRADE-SLIPPAGE.md](12-COPY-TRADE-SLIPPAGE.md).
- **Gate D** — window-scoped tight-stop floor (`sl_ticks > K×(in-window P95 entry slip +
  spread)`, K≥2).
- **Gate E** — max-adverse-gap kill-test for HELD overnight windows; ASIA `start>end`
  handling in `scripts/execution_verify.py` (ASIA keying landed in #629).

When Gate C ships the record source, the promotion predicate and the Gate 13 canary
read it and ALLOW a non-RTH seat only on a passing record — until then both stay
fail-closed.
