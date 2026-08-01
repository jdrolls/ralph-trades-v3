# #1388 — session-entry model parity panel

**Produced by** `scripts/session_entry_parity_panel.py` (DB-free), run on **ralph-discovery**
against the real stitched 1m bar cache on **2026-08-01**.

```
scripts/session_entry_parity_panel.py \
  --instruments GC,ES,NQ --strategies trend_mtf,donchian,orb,mr,session_mom \
  --days 365 --timeframe 5m
```

Panel: **15/15 cells succeeded, 0 failed.**
Raw report: [`1388-session-entry-parity-panel.json`](1388-session-entry-parity-panel.json).

`old` = the calendar-day model shipped today (`RALPH_TRADING_DAY_ENTRIES` unset).
`new` = the trading-day model (`trading_day_entries=True`), which admits entries during the
18:00-23:59 ET Globex reopen and narrows the force-exit window to `[close, 18:00) ET`.

## What the mask change actually removes

Across the panel, the entry block collapses from **23.3%** of bars to **0.39%** —
independently reproducing the 21.9%/21.8pp split measured in the issue. Essentially the entire
old block was the Globex reopen, not the 17:00-17:59 ET CME maintenance halt.

## Per-cell results

| Instrument | Strategy | Masked bars old/new | Trades old/new | Net profit old/new | Max DD old/new | Trade Δ | Profit Δ | MaxDD Δ | New 18:00-23:59 ET entries |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|
| GC | trend_mtf | 77,621/1,205 | 2,375/3,097 | 6,006/13,141 | 38,957/47,898 | +30.40% | +118.81% | +22.95% | 731 |
| GC | donchian | 77,621/1,205 | 2,473/3,274 | 31,174/42,293 | 37,112/56,525 | +32.39% | +35.67% | +52.31% | 808 |
| GC | orb | 77,621/1,205 | 2,180/2,871 | 37,266/47,418 | 29,244/47,176 | +31.70% | +27.24% | +61.32% | 696 |
| GC | mr | 77,621/1,205 | 3,277/4,454 | 66,488/60,554 | 56,129/80,528 | +35.92% | -8.92% | +43.47% | 1,269 |
| GC | session_mom | 77,621/1,205 | 305/305 | 5,000/5,000 | 8,349/8,349 | +0.00% | +0.00% | +0.00% | 0 |
| ES | trend_mtf | 46,387/896 | 1,106/1,385 | -16,379/-18,234 | 31,995/36,771 | +25.23% | -11.33% | +14.93% | 315 |
| ES | donchian | 46,387/896 | 1,189/1,298 | -5,789/-8,272 | 36,025/38,427 | +9.17% | -42.88% | +6.67% | 114 |
| ES | orb | 46,387/896 | 1,033/1,128 | -4,407/-8,569 | 32,349/34,944 | +9.20% | -94.47% | +8.02% | 99 |
| ES | mr | 46,387/896 | 1,330/1,601 | 11,820/11,212 | 15,447/21,095 | +20.38% | -5.14% | +36.56% | 338 |
| ES | session_mom | 46,387/896 | 115/115 | -4,142/-4,142 | 7,082/7,082 | +0.00% | +0.00% | +0.00% | 0 |
| NQ | trend_mtf | 39,486/660 | 1,479/1,916 | -36,682/-37,029 | 50,324/57,080 | +29.55% | -0.95% | +13.42% | 438 |
| NQ | donchian | 39,486/660 | 1,609/1,815 | -44,244/-46,236 | 57,234/63,055 | +12.80% | -4.50% | +10.17% | 206 |
| NQ | orb | 39,486/660 | 1,420/1,597 | -41,314/-40,720 | 51,989/55,803 | +12.46% | +1.44% | +7.34% | 177 |
| NQ | mr | 39,486/660 | 2,070/2,820 | -47,641/-66,719 | 63,996/84,748 | +36.23% | -40.05% | +32.43% | 782 |
| NQ | session_mom | 39,486/660 | 344/344 | -8,352/-8,352 | 11,019/11,019 | +0.00% | +0.00% | +0.00% | 0 |

## Delta distribution (min / p25 / median / p75 / max)

| Metric | min | p25 | median | p75 | max |
|---|---:|---:|---:|---:|---:|
| `trades_delta_pct` | +0.00% | +9.17% | +20.38% | +31.70% | +36.23% |
| `net_profit_delta_pct` | -94.47% | -11.33% | -0.95% | +1.44% | +118.81% |
| `max_dd_delta_pct` | +0.00% | +6.67% | +13.42% | +36.56% | +61.32% |

## Reading

1. **The occupancy change is large and one-directional.** Median **+20.4%** more trades;
   every non-control cell gains entries. This is a materially different fill/occupancy model,
   not a rounding change — which is why every stored winner metric computed under the old model
   is stale the moment the flag flips.

2. **More entries is NOT more profit.** Median net-profit delta is **-0.95%** with a
   spread of **-94% to +119%**. GC/`trend_mtf` nearly doubles; ES/`orb` loses
   94% of its (already negative) P&L. The Globex band is genuinely tradeable for
   some pairs and actively harmful for others. **Nothing here justifies flipping the flag
   globally.**

3. **Drawdown gets worse on the median** (`max_dd_delta_pct` median +13.4%). Overnight
   holds through the reopen carry risk the calendar-day model never expressed. Apex DLL
   headroom is the binding constraint on every funded seat, so this is the metric that decides
   whether a pair is eligible at all.

4. **`session_mom` is the control and it reads exactly 0.00% on all three instruments.** Its own
   session-window parameters already exclude the Globex band, so the mask change cannot reach it.
   A non-zero delta there would have meant the harness was measuring something else.

## Gate

The panel is the evidence AC-1 asked for; it is **not** an approval to flip. On this data the
correct next step is a **per-pair** eligibility decision (does this instrument/strategy gain edge
in the reopen without widening max DD past its DLL headroom?), not a population-wide model swap.
The remaining acceptance criteria — re-baselining `execution_verify` for the enabled+active live
seats (**106** as of 2026-08-01, up from the 90 quoted in the issue) and re-scoring the ~28k
winner population — only become meaningful once that decision is made, and are inert while
`RALPH_TRADING_DAY_ENTRIES` is unset.
