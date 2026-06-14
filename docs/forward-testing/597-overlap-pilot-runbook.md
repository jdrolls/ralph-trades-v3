# OVERLAP-window pilot — gated deploy runbook (#597 / EPIC #595 · P0.5)

> **Status (2026-06-13): NOT YET DEPLOYABLE.** This runbook ships the *safe
> enabling infrastructure* for the OVERLAP pilot (watchdog widen + the gate-3
> slippage instrument) and documents the exact procedure to flip a live seat to
> the OVERLAP window. **The flip itself is deliberately deferred** — two of the
> four gates cannot clear today (see "Blockers" below). Do not flip a funded
> seat onto OVERLAP until every gate in §3 shows ✅.

## 1. Goal
Deploy the **OVERLAP** window (08:00–11:30 ET) to a currently-deployed seat whose
session-grid best window is OVERLAP/NY_EXT, banking the measured +10–22 v5 uplift
and proving the windowed-live mechanism end-to-end before the multi-day P1
(#598) re-score. Live already supports it: set `live_strategies.session_start` /
`session_end` (the executor enforces `SessionConfig.can_enter()` + overnight wrap;
`engine/src/live/session.py`).

OVERLAP first (not LONDON/ASIA/GLOBEX): most liquid non-RTH window, holds **no
overnight position** (flat by 11:30 ET), so it is the lowest-risk way to validate
the mechanism. LONDON's 03:00 pre-cash, ASIA, and GLOBEX stay out — they need the
full P2/P3 gates (#599/#600).

## 2. The HARD pre-deploy invariant (EPIC #595 — non-negotiable)
No live seat gets a non-RTH session until ALL of:
1. per-session cross-broker slippage **measured and passing** in that window;
2. the overnight execution chain **proven through a full CME maintenance cycle**
   in that window — *N/A for OVERLAP* (08:00–11:30 ET holds no overnight position
   and trades only inside the existing CME RTH-adjacent hours; still requires the
   watchdog to cover the pre-RTH portion, §3 gate C);
3. per-account **overnight-hold + flat-by-EOD + news** legality confirmed — for
   OVERLAP this reduces to the **news** leg (the 08:30 ET CPI/NFP print is inside
   the window); no overnight hold;
4. the verification guard treats **session as part of verified identity** (a
   session change drops the seat out of the verified tier).

## 3. Gates (each must be ✅ before the flip)

| Gate | What | This PR | Remaining |
|------|------|---------|-----------|
| **A — seat selection** | A currently-deployed seat with probe `best_session ∈ {OVERLAP, NY_EXT}` | ❌ blocked | needs `winners.best_session` data — **does not exist yet**; created+populated by **#598**, or re-run the one-time 50-config probe and store its output |
| **B — verification reset** | Changing a live seat's session must NOT carry its RTH verdict; either run through the (P3 #600) session-aware guard, or treat as a fresh promotion (drop to `verifying`, re-verify) | ❌ blocked | needs **#600** session-aware guard, OR a manual `execution_status` reset + re-verify before the flip |
| **C — watchdog widen** | `ralph-live-heartbeat.sh in_market_session()` covers 12:00 UTC (08:00 ET) so a pre-open crash auto-recovers | ✅ **done** (this PR) | deploy the script + restart the timer (§4) |
| **D — news lockout** | A news lockout enforced for the seat's firm over the 08:30 ET print | ❌ **not done** | one executor edit (§5) — generalize `_check_bulenox_news_lockout` to the seat's firm; verify `firm_news_calendar` has windows for that firm |
| **E — slippage spot-check** | Realized cross-broker slippage on the 08:00–09:30 portion passes the docs/12 floors | ⚙️ **instrument shipped** (`scripts/session_slippage_check.py`) | **no data yet** — no seat has traded 08:00–09:30, so the tool returns `INSUFFICIENT_DATA` (fail-closed); collect via sim/test trades first (P2 #599 sim-collect-first), then re-run until PASS |

### Blockers (why the flip is deferred today)
- **Gate A** is a real **P0.5→P1 dependency inversion**: identifying the
  OVERLAP-preferring seat needs `winners.best_session`, which #598 produces.
- **Gate E** is chicken-and-egg: the floors need realized 08:00–09:30 fills that
  only exist once a seat trades the window. Per P2 (#599) the intended path is
  **sim-collect-first → fail-closed on no data** — run the OVERLAP window on the
  *sim master only* (no follower) to accumulate fills, then certify with the tool.
- **Gate B** needs #600 (or a manual verified-tier reset).

## 4. Gate C — deploy the widened watchdog (safe to deploy now)
The widen covers BOTH recovery paths (down/failed service AND active-but-stale
heartbeat) into 08:00–09:30 ET. **Pre-pilot** (no OVERLAP seats) nothing trades
before RTH, so a restart in that band has no open position to disrupt. **Once an
OVERLAP seat is live**, a stale-heartbeat restart in 08:00–09:30 ET *can* interrupt
a live OVERLAP position — accepted tradeoff: the executor reloads open positions
on restart, so auto-recovering a wedged executor beats leaving it wedged through
the window. Deploy git-only:
```bash
# from a clean origin/main after this PR merges:
git archive origin/main -- scripts/ralph-live-heartbeat.sh | ssh dora 'cd ~/live/ralph-trades-v3 && tar -x'
ssh dora 'grep -n "MARKET_SESSION_START_UTC" ~/live/ralph-trades-v3/scripts/ralph-live-heartbeat.sh'   # expect :-1200
# the timer re-reads the script each fire (every 2 min); no install/restart needed beyond confirming the file landed.
```
Verify the harness on dora (Linux): `bash scripts/__tests__/test_heartbeat_in_market_session.sh` → `PASS=10 FAIL=0`.

## 5. Gate D — news lockout (one remaining executor edit, do WITH operator)
`engine/src/live/executor.py:_check_bulenox_news_lockout` is already built on the
firm-parameterized `src.core.firm_news_calendar.get_active_window(firm, now_utc)`;
the Bulenox wrapper just hardcodes `"bulenox"`. The remaining change:
- Generalize the gate to iterate the seat's `strategy.follower_firms` (the calendar
  is already keyed by firm), preserving the **fail-CLOSED** contract (an internal
  error suppresses the trade) and the anti-criterion (sim-only seats never
  suppressed).
- **Verify `firm_news_calendar` has 08:30-ET-print windows defined for the target
  firm** before relying on it — an empty calendar would fail-OPEN the news gate.
This edit is money-path and only fires post-deploy, so it is intentionally NOT in
this PR; pair it with the actual pilot flip under operator supervision.

## 6. Gate E — run the slippage spot-check
```bash
# on dora (where the DB lives); read-only.
cd ~/live/ralph-trades-v3
engine/.venv/bin/python scripts/session_slippage_check.py \
    --strategy-id <SEAT_ID> --session-start 08:00 --session-end 09:30 --days 30
# exit 0 + VERDICT: PASS  -> gate clears (but see "directional" note below)
# exit 1 + INSUFFICIENT_DATA -> not enough paired fills; collect more first (sim-collect)
# exit 1 + FAIL           -> a docs/12 floor is violated; seat stays sim-only for this window
# --root MNQ              -> for a full->micro mapped seat whose traded root != winner root
```
Pure-core unit tests: `python3 scripts/__tests__/test_session_slippage_check.py` (16 cases).

**This is a CONSERVATIVE DIRECTIONAL pre-screen, not the sole authority.** Round-trip
entry-fill linkage is infeasible (the entry fills carry no `matched_position_id`;
verified on prod), so it pairs by time+side and keeps the MOST ADVERSE candidate.
That makes its imprecision fail-safe (it can over-report → false FAIL, never under-
report → false PASS). A clean PASS is a strong signal; **before a FUNDED non-RTH
deploy, additionally cross-check the worst pairs against `execution_verify`'s
round-trip data or a manual fill review.**

## 7. The flip (only after A–E all ✅)
```sql
-- OVERLAP = 08:00-11:30 ET. Reset the seat's verification identity per gate B first.
UPDATE live_strategies
   SET session_start = '08:00', session_end = '11:30'
 WHERE id = <SEAT_ID>;
```
The executor hot-reloads `live_strategies` every 60s — no restart needed (the
instrument is already loaded; only the session window changes).

## 8. Verify first few live OVERLAP sessions (PostMarketCheck)
- Fills land **in-window** (08:00–11:30 ET); none before 08:00 or after the
  flatten.
- No watchdog / news / slippage alarm.
- Realized fidelity tracks the windowed backtest (re-run `session_slippage_check`
  → it should now have ≥`--min-pairs` and PASS).

## 9. Rollback (instant, reversible)
```sql
UPDATE live_strategies SET session_start = NULL, session_end = NULL WHERE id = <SEAT_ID>;
```
NULL → the executor's `get_session_config()` default = RTH. Hot-reloads in 60s.
