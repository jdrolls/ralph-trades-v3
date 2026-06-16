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

### Promotion predicate — held RTH-only (reads Gate C record, #635)
`scripts/refresh_bench.ts` `promoteVerifiedBenchRows` reads `winners.best_session` and
the Gate-C slippage records (`loadPassingSlippageRecords`). A non-RTH candidate is
`held_rth_only` UNLESS a passing per-`(winner_id, session)` slippage record clears the
slippage leg (`resolveHeldRthOnly`); when cleared it is annotated `slippage_cleared`.
Either way the seat still promotes as a standard RTH seat (the executor only trades RTH);
the non-RTH session is **withheld** until the P3 cutover (#600), which also applies
legality + edge gates. The table is fail-SAFE to absent → all candidates stay held.

### Canary — runtime hard block (stays fail-closed)
`scripts/live-trading-check.sh` **Gate 13** fail-closed-blocks (CRITICAL, exit 2) **every**
enabled `role != 'bench'` live seat carrying a non-RTH session window
(`session_start`/`session_end` set and not 09:30–16:00). Bench seats are excluded —
forward-test is where a non-RTH window is sim-deployed first.

A passing Gate-C slippage record is **necessary-but-not-sufficient**: the canary does NOT
soften on the slippage leg alone, because legality (Gate A), tight-stop/gap (D/E), and the
overnight-chain proof are deferred. Allowing a slippage-passing-but-illegal seat at the
runtime canary would be a fail-open (cross-vendor review, Forge CRITICAL). The slippage
record IS consumed at the **deploy-decision** layer (`refresh_bench` held_rth_only +
`evaluate_nonrth_deploy_gate`, which also enforce legality + edge). **Follow-up:** once
Gates D/E + the #600 cutover land, wire the canary to a single all-gates attestation so a
fully-certified non-RTH seat can be allowed here.

## Gate C — survivorship-aware per-session slippage (#635, this PR)

**Producer:** `scripts/session_slippage_record.py` measures one sim/bench seat's
candidate window and UPSERTs a `session_slippage_records` row. It reuses the #597
cross-broker pairing/floors and ADDS:
- **Survivorship** — beyond both-filled-within-5s pairs, it counts the adverse signals
  the naive pairing hides: **unfilled** (`nt_rejection_events`) + **fill-then-instant-stop**
  (`live_positions` opened+closed within `--instant-stop-secs` at a loss).
  `survivorship_rate = (unfilled + instant_stop) / n_total`; `> --max-survivorship`
  (default 0.20) fails the window even when the survivors look clean (the 2026-05-07
  silver killer). **Premise correction:** the issue named a `signal_emit` table — none
  exists (it is a journalctl marker); these are the durable survivorship sources.
- **Per-ET-hour stratification** — floors + survivorship applied per ET hour; any
  populated hour that violates fails the whole window (thin-hour floors differ from the
  silver-calibrated ~35t all-hours floor — docs/12).
- **Fail-closed** — `n_total < 30`, missing floor inputs, or any error → INSUFFICIENT/
  ERROR → **no record written** → consumers stay blocked. Only terminal PASS/FAIL with
  `n≥30` persist; `passing` is CHECK-tied to `verdict = 'PASS'`.

**Record shape** (`session_slippage_records`, migration
`migrate_2026-06-15_session_slippage_records.sql`): `strategy_id` (FK), `winner_id`,
`session_name`, `session_start_et`/`session_end_et`, sample counts, `survivorship_rate`,
`verdict`, `passing`, `confidence` (medium|high), `per_hour` JSONB. Unique on
`(strategy_id, session_start_et, session_end_et)` — latest measurement wins.

**Contract** — `engine/src/core/session_deploy_gate.py` publishes the `SlippageRecord`
Protocol (`.passing`); `evaluate_nonrth_deploy_gate` returns `all_gates_pass` only when
the record is present + passing AND legality (Gate A) ok AND session-edge-validated.

**Chicken-and-egg:** no non-RTH live fills exist yet, so the candidate window must be
sim/bench-deployed first to accrue ≥30 in-window samples before this gate can pass.

## Deferred (follow-up PRs)

- **Gate D** — window-scoped tight-stop floor (`sl_ticks > K×(in-window P95 entry slip +
  spread)`, K≥2).
- **Gate E** — max-adverse-gap kill-test for HELD overnight windows; ASIA `start>end`
  handling in `scripts/execution_verify.py` (ASIA keying landed in #629).

## Hard invariant
No funded non-RTH deploy until per-session slippage is measured + passing (Gate C) AND
the overnight chain is proven through a CME cycle AND per-firm legality (Gate A) is
verified. Gate C satisfies the slippage leg only.
