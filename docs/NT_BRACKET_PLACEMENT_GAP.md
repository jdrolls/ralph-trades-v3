# NT order-log bracket placement gap analysis (issue #661, AC-5)

**Parent:** #654 (event-driven fill detection). **Sibling:** `executor._measure_bracket_atomicity`
(PR #659), which probes the stop-**EXECUTION** gap for FAST trades (close within 10 s).

AC-5 asked: for slower trades, *how long after NinjaTrader fills the entry does it take NT to
**place** (not execute) the bracket stop/TP?* — the window where the position is unprotected.

## TL;DR — the literal "placement gap" is not recorded anywhere today

Investigation against the live nt-windows host (2026-06-21) found the bracket stop/TP
**placement** timestamp is recorded in **no existing log**. A naive "parse the logs for the
stop submission" would measure a signal that isn't there. The tool we shipped measures every
order-timing latency that *is* wire-observable, and documents the path to capturing the true
placement gap.

## What's actually on nt-windows

| Source | Path | Contains | Useful for AC-5? |
|--------|------|----------|------------------|
| NT internal trace | `…\NinjaTrader 8\trace\trace.YYYYMMDD.NNNNN.txt` | socket/proxy noise; **Order/ATM trace is DISABLED** (zero order events) | No — no order data |
| Broker order-routing trace | `…\trace\Rithmic.<conn> - Rithmic.YYYYMMDD.NNN` (no extension) | epoch-µs order lifecycle: `sendOrderList` / `StatusReport` / `FillReport` / `PnlUpdate` | **Partial** — entry submit/fill + triggered exits only |
| Ralph addon | `…\bin\Custom\AddOns\RalphFillsExporter.cs` → `nt_executions` (fills) **and** `nt_order_events` (order submissions, since #752) | fills (`ExecutionUpdate`) **plus** order-state transitions (`OrderUpdate`, incl. stop/TP submit/accept) | **Yes (forward-looking)** — the direct placement signal |

(The issue body said `trace\*.log`; the real files are `.txt` / no-extension.)

## Why the broker trace can't show placement

Ralph submits the bracket **atomically**: `crosstrade.trading.place_bracket` sends **one**
CrossTrade webhook carrying the entry plus `take_profit=Nticks; stop_loss=Nticks`. CrossTrade
materializes a NinjaTrader-side bracket whose stop/TP are **local NT orders** — they are
transmitted to the broker only when **triggered**. So the broker order-routing trace shows the
entry submit→fill and, much later, the triggered exit — but **never** a stop/TP placement event.

Evidence (Bulenox/Rithmic, 2026-06-17): a held position shows entry→fill then only PnL
updates — no second order, no OCO, and **zero** cancel/reject events in the entire file. If the
brackets were wire-transmitted, the filled leg's sibling would generate a cancel; none exists.

## What the tool measures — `engine/scripts/analyze_nt_bracket_placement.py`

```bash
scp "nt-windows:C:/Users/Administrator/Documents/NinjaTrader 8/trace/Rithmic.* - Rithmic.*" /tmp/
python3 engine/scripts/analyze_nt_bracket_placement.py "/tmp/Rithmic.Bulenox - Rithmic.20260617.000"
```

It reconstructs each position cycle from the `PnlUpdate` net-position step function (matching
each fill to the transition it caused, consuming each transition once; a scaled position —
entry + adds + close — collapses to one round-trip; a direct long↔short flip is split into two
cycles), attributes instrument from the matched transition (never a global nearest-PnL guess),
classifies fast/slow by a configurable threshold (`--slow-threshold`, default 10 s), and reports:

- **entry submit → ack** and **entry submit → fill** (the entry round-trip latency; relates to #409)
- **entry fill → exit submit** ("managed window" — the broker-side unprotected interval's
  upper bound; for slow trades this is dominated by holding time, not placement latency)
- **entry fill → exit fill** (round-trip duration)

### Real numbers (Bulenox/Rithmic, 2026-06-17 — 3 round-trips, all slow)

| Metric | p50 | p90 | max |
|--------|-----|-----|-----|
| entry submit → ack | 47.7 ms | 66.0 ms | 70.6 ms |
| entry submit → fill | 259.6 ms | 305.5 ms | 317.0 ms |
| managed window (entry fill → exit submit) | 170.0 s | 608.6 s | 718.3 s |

The entry round-trip is ~260 ms; the managed windows are minutes (holding time), confirming
these were genuinely slow trades whose protection is the **local** NT stop, not a wire order.

Any fill or submit the tool can't confidently classify (unmatched submit, no position
transition, instrument ambiguous across ≥2 symbols, or alternation-fallback) is surfaced as a
loud **COVERAGE GAP** line rather than silently dropped, so a misleadingly-clean report can't
hide a parsing gap. The 06-17 sample had zero coverage gaps.

## Capturing the TRUE entry-fill → stop-placement gap — DELIVERED (issue #752)

The recommended option 2 below is now built: `RalphFillsExporter.cs` subscribes to
`Account.OrderUpdate` and emits every order-state transition (incl. the stop/TP legs'
`Submitted`/`Accepted` instants) to a durable, queryable series.

**Pipeline (all in this repo):**

1. **Producer** — `RalphFillsExporter.cs` (`services/nt-webhook/`) subscribes to
   `Account.OrderUpdate` alongside `ExecutionUpdate`. On each state transition it POSTs
   `{order_id, account, instrument, order_name, order_type, order_action, order_state,
   oco_id, quantity, limit_price, stop_price, timestamp}` to `/order_update`, deduped
   client-side per `(order_id, order_state)` so a trailing stop's `Working` re-emits don't
   spam. Read-only — it never mutates or cancels an order, and the handler is fire-and-forget
   (never blocks/throws on the NT event thread).
2. **Receiver** — `services/nt-webhook/server.py` `/order_update` (same Bearer secret as
   `/fills`) inserts into `nt_order_events` with `ON CONFLICT (account, order_id, order_state,
   nt_time) DO NOTHING` — dedups exact retries without dropping a recycled NT OrderId's event
   on a later session (a bare OrderId is not durably unique across daily NT restarts).
3. **Table** — `scripts/migrate_2026-07-03_nt_order_events.sql` (idempotent).
4. **Analyzer** — `engine/scripts/analyze_bracket_placement_latency.py` joins each stop leg's
   earliest placement time (`Submitted`/`Accepted`/`Working` — `Working` is the truest "active"
   instant for a LOCAL stop and guards against silent no-capture if the earlier states don't
   appear) against the fill it protects (the latest fill on the same `(account, instrument)` at
   or before the stop submit, within `--window` seconds) and reports **per-instrument**
   p50/p90/max. Any stop with no matching fill is a loud **COVERAGE GAP**; stop orders present
   but never reaching a placement state are surfaced distinctly (not conflated with "no data").
   `nt_executions` has no entry/exit flag, so the matched fill can be a prior trade's exit on a
   rapid re-entry — an accepted sim approximation; scope with `--since`.

**Measure it:**

```bash
python3 engine/scripts/analyze_bracket_placement_latency.py --since 2026-07-03 [--account <name>] [--window 120]
```

Or straight SQL (earliest stop placement vs. its preceding entry fill):

```sql
SELECT oe.instrument,
       COUNT(*)                                   AS n,
       percentile_cont(0.5) WITHIN GROUP (ORDER BY EXTRACT(EPOCH FROM oe.nt_time - f.fill_time)) AS p50_s,
       MAX(EXTRACT(EPOCH FROM oe.nt_time - f.fill_time)) AS max_s
FROM (
    SELECT order_id, account, instrument, MIN(nt_time) AS nt_time
    FROM nt_order_events
    WHERE order_type IN ('StopMarket','StopLimit') AND order_state IN ('Submitted','Accepted','Working')
    GROUP BY order_id, account, instrument
) oe
JOIN LATERAL (
    SELECT nt_time AS fill_time FROM nt_executions e
    WHERE e.account = oe.account AND e.instrument = oe.instrument
      AND e.nt_time <= oe.nt_time AND e.nt_time >= oe.nt_time - INTERVAL '120 seconds'
    ORDER BY e.nt_time DESC LIMIT 1
) f ON true
GROUP BY oe.instrument;
```

**Deploy (operator step — not auto-run):**

1. Apply the migration on ralph-live: `psql -f scripts/migrate_2026-07-03_nt_order_events.sql`.
2. Restart the webhook receiver so `server.py` serves `/order_update`.
3. On `nt-windows`: copy `RalphFillsExporter.cs` into
   `%USERPROFILE%\Documents\NinjaTrader 8\bin\Custom\AddOns\`, set `AUTH_TOKEN`, press **F5**
   in the NinjaScript editor, then **restart NinjaTrader** (a recompile briefly interrupts the
   running addon, i.e. fill export — do it outside RTH). Confirm the new
   `version=v2026-07-03-issue752-orderupdate` line + `ORDER …` log lines in the NT Output tab.

**Forward-looking:** no historical data — the series accumulates going forward, so an empty
analyzer result before any `OrderUpdate` rows have been captured is expected, not an error.
This confirms the tight-stop placeability window for the #653 stop-floor work once the sim
brackets have run for a session or two.

**Alternative (not taken):** enabling NinjaTrader's own Order trace (Tools ▸ Options ▸ General ▸
Trace ▸ Order) would emit order lines in a different format than the Rithmic API trace, needing a
new parser branch + fixture. The OrderUpdate addon path above supersedes it — durable, queryable,
and structured at the source.
