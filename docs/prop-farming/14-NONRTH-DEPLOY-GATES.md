# Non-RTH Deployment Safety Gates — EPIC #595 P2

**Issue:** [#599](https://github.com/jdrolls/ralph-trades-v3/issues/599) (EPIC [#595](https://github.com/jdrolls/ralph-trades-v3/issues/595) Phase P2)
**Status:** FOUNDATION + Gates C/D/E shipped. All P2 deploy-gate predicates are present
(fail-closed, research-only); the funded cutover wiring is P3 (#600).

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

## Gate D — window-scoped tight-stop floor (#636, this PR)

Doc-12 slippage floors were calibrated to silver's ~35-tick median, NOT the 4–8-tick
stops common in thin non-RTH hours where **one adverse tick ≈ 25% premature-stop
probability**. Gate D rejects a non-RTH deploy whose stop is too tight to survive the
window's OWN measured adverse execution:

```
reject when  sl_ticks <= K × (in-window P95 entry slip + spread_ticks)     K ≥ 2
```

- **P95 entry slip** is Gate C's per-session, ET-hour-stratified measurement
  (`session_slippage_records.p95_ticks` / `SlippageRecord.p95_ticks`) — **not** the
  all-hours silver floor in doc-12.
- **K** defaults to 2 and is **clamped up** (a misconfigured caller can never weaken it
  below the K≥2 safety floor).
- **spread_ticks** — Gate C measures cross-broker **entry slip only**; there is no
  spread series anywhere in the engine (verified against `session_slippage_record.py` +
  `session_slippage_check.py`). The issue's "+ spread" term is honored with a
  conservative **1-tick structural-minimum constant** (no market is tighter than one
  tick, so it can only ADD to the floor). The gate reads a record-published
  `spread_ticks` automatically if a future Gate C measures one — no contract change.
- **Fail-closed:** a missing stop width (`sl_ticks` None) OR a missing in-window P95
  slip (`p95_ticks` None) → `no_tight_stop_stats` (blocked).

Wired into `evaluate_nonrth_deploy_gate` (`engine/src/core/session_deploy_gate.py`)
**after** the legality (Gate A) and slippage-record (Gate C) checks; `all_gates_pass`
now also requires a stop that clears the tight-stop floor.

> NB: the issue listed `scripts/execution_verify.py` as a Gate-D file "(reads Gate C
> stats)", but `execution_verify.py` does not read `session_slippage_records` — the
> deploy decision lives in the pure `evaluate_nonrth_deploy_gate` predicate, which is
> where Gate D belongs. Caller wiring (refresh_bench promotion / Gate-13 canary) reads
> the persisted `passing` column and remains the cutover scope (#600).

## Gate E — max-adverse-gap kill-test for held/overnight windows (#637, this PR)

Intra-fill slippage (Gate C/D) says nothing about a price GAPPING a position **held**
across a session boundary — session-open gap, Sunday CME reopen, mid-session halt. A held
position is filled at the **gapped** reopen price, not its resting stop (the gap jumps past
it), so the realized loss is the full gap. Gate E BLOCKS a held/overnight deploy when a
single worst historical adverse gap could breach the firm drawdown floor:

```
reject when  K × max_adverse_gap_ticks >= drawdown_floor_ticks      K >= 1
```

- **Producer** — `engine/src/backtest/vectorized.py::max_adverse_session_gap_ticks(data,
  tick_size)` measures, over the supplied bars, the largest absolute jump between a bar's
  Close and the next bar's Open across a real session break (a bar-interval gap >
  `min_boundary_minutes`, default 20 — overnight halt / weekend / Sunday reopen), in ticks.
  **Direction-agnostic** (`abs` — long gaps down / short gaps up; the kill-test assumes the
  gap goes against the held position, the conservative worst case).
- **`drawdown_floor_ticks`** — the seat's available drawdown room (firm DLL / maxDD room ÷
  tick_value ÷ contract_size). Caller-computed; consumed by the pure predicate.
- **K** defaults to 1 (the literal "a single gap could breach the floor" test) and is
  **clamped up** (a caller cannot weaken it below break-even).
- **Fires ONLY for held/overnight windows** — `is_overnight_window` (GLOBEX 24/5, or a
  window that WRAPS past midnight ET like ASIA 19:00→04:00). RTH and bounded same-day non-RTH
  windows (OVERLAP/NY_EXT/LONDON) flatten within the session and are **unaffected**.
- **Fail-closed:** no gap history / uncomputable gap or floor / negative gap / non-positive
  floor → `no_gap_history` (blocked). The producer returns `None` (not 0) when it has no
  session boundary to measure, so the gate fail-closes rather than assume-safe.

Wired into `evaluate_nonrth_deploy_gate` **after** Gates A/C/D. **Wired-but-dormant today:**
under the current 2-field firm legality model EVERY overnight window already fail-closes at
Gate A (`overnight_hold_prohibited` / `globex_overnight_prohibited` /
`window_crosses_flat_deadline`), so Gate E is unreachable in the integrated flow until the P3
cutover (#600) adds the firm signal that admits a legal overnight window — at which point Gate
E enforces the gap floor. Its reachability in that target case is proven by an integration
test that stubs a passing legality (`engine/tests/test_session_deploy_gate.py`).

### ASIA `execution_verify` reconciliation (#637, with #629)
The #599 foundation asked to exclude ASIA (`start>end` wrap) from `scripts/execution_verify.py`
until its cross-midnight keying was fixed. **#629 fixed the keying** (session-aware
`session_date` re-keying + wrap-aware bar keying), so an ASIA seat's BT and live legs now pair
with zero key-space drift — **there is no exclusion left to lift** (none was re-added after
#629). The remaining ASIA concern is the **flatten** side (a held overnight position crossing
the wrap), but `execution_verify` is a backtest-vs-live **fidelity scorer** — it never holds or
flattens a position, so it has no flatten side to gate. Overnight flatten/gap safety is enforced
by the **deploy gate** (Gate A legality + Gate E gap kill-test), gated to the P3 cutover (#600)
by the hard invariant. ASIA is therefore fully handled in the scorer; nothing there is deferred.

## Hard invariant
No funded non-RTH deploy until per-session slippage is measured + passing (Gate C) AND
the window's stop clears the tight-stop floor (Gate D) AND — for a held/overnight window —
no single max-adverse historical gap could breach the firm drawdown floor (Gate E) AND the
overnight chain is proven through a CME cycle AND per-firm legality (Gate A) is verified.
Gates A–E are the data/predicate legs; the CME-cycle overnight-chain proof and the funded
cutover wiring remain P3 (#600).
