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
| Ralph addon | `…\bin\Custom\AddOns\RalphFillsExporter.cs` → `nt_executions` | fills (`ExecutionUpdate`) only — **not** order submissions (`OrderUpdate`) | No — fills only |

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

## To capture the TRUE entry-fill → stop-placement gap (follow-up)

1. **Enable NinjaTrader Order trace** — Tools ▸ Options ▸ General ▸ Trace ▸ Order. Those order
   lines use a different format than the Rithmic API trace this tool parses, so a parser branch
   (+ fixture) would need to be added here before re-running. Forward-looking data only.
2. **Extend `RalphFillsExporter.cs` to subscribe to `Account.OrderUpdate`** (today: only
   `ExecutionUpdate`) and emit `OrderState.Submitted` timestamps for stop/TP orders to the DB.
   ← recommended; gives a durable, queryable placement-latency series. Forward-looking.

Both are out of scope for a "parse existing logs" issue and are filed as a follow-up.
