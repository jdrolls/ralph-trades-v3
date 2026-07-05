# Nightly-Batch Settle-Confirm (issue #535, Phase 5)

**Status:** tooling + reference shipped; live empirical run gated on post-close IB Gateway (see §5).
**Companion to:** [`nightly-batch-orchestration.md`](./nightly-batch-orchestration.md) (§2.6, Phase 5).
**Tool:** [`scripts/settle_confirm.py`](../../scripts/settle_confirm.py) · **Tests:** [`scripts/test_settle_confirm.py`](../../scripts/test_settle_confirm.py)

---

## 1. The question Phase 5 exists to answer

Does the nightly batch ever read **non-final or truncated** 1-minute bars? If it
does, every downstream FT verdict (winner-refresh, edge-validate/P1,
execution-verify/P2, post-market audit) is silently wrong. PRD §2.6 flagged the
"bars final at RTH close 14:00 MST" line as an **unconfirmed assumption** and
made confirming it Phase 5.

## 2. Diagnosis against the live system (corrects the PRD prose)

Reading the actual fetch + schedule path, the §2.6 framing is imprecise on three
points:

1. **The backfill fetches full electronic-session bars, not RTH.**
   `scripts/ibkr_backfill.py` calls `reqHistoricalData(useRTH=False,
   formatDate=2, whatToShow="TRADES", barSizeSetting="1 min")` and stores
   **tz-aware UTC** bars in `engine/data/nt_exports/cache/<sym>_stitched.parquet`.
   So "final at RTH close 14:00 MST" is not the bar the pipeline consumes.

2. **The engine's canonical "session close" is 16:59 ET**, not per-product RTH.
   `engine/src/data/loader.py` (`SESSION_CLOSE_HOUR=16`, `SESSION_CLOSE_MINUTE=59`
   — the Apex flatten rule) with per-date `HOLIDAY_EARLY_CLOSES` (13:00 ET). The
   settle-confirm **completeness** floor is this 16:59-ET close (or that date's
   early close), because that is the notion of "session close" the FT pipeline
   itself flags bars against.

3. **The batch never reads same-day bars — so same-day settlement timing is
   moot.** The batch timer fires at `14:05 America/Denver`
   (**20:05 UTC** in MDT, **21:05 UTC** in MST); the daily IBKR backfill timer
   fires at **22:30 UTC**. In *both* DST regimes the batch runs **before** the
   day's backfill, so it consumes a cache last written at the **prior** trading
   day's 22:30-UTC refresh. Today's post-close settlement therefore cannot
   affect batch correctness — the batch always scores over a **completed** day.

**Conclusion:** the 14:05 MST start is safe *by construction of the timer
offsets*, independent of same-day settlement. The residual finality guarantee
reduces to two checkable properties of a **completed** trading date:

| Property | What it proves | How `settle_confirm.py` checks it |
|---|---|---|
| **Stability** | IBKR historical 1-min bars for a past date do not revise | two fetches ~20 s apart are **bit-identical** over the date (same timestamp set + identical OHLCV) |
| **Completeness** | the backfill captured through session close | last **day-session** bar (ET ≤ 17:30, excluding the ~18:00-ET evening reopen) ≥ 16:59 ET (or the date's early close). Hard-FAIL only when an evening reopen is present (proving a normal Mon–Thu full day whose afternoon was truncated); when no evening reopen exists (Fri / pre-holiday / early-close) a shortfall is an advisory WARN and stability governs |
| **Cache consistency** (opt-in `--cache-check`) | the on-disk parquet matches a fresh fetch | fresh fetch == `<sym>_stitched.parquet` over the date |

The tool is **read-only** (never writes the parquet) and **fails loud**
(non-zero exit + `ALARM:` line) on any FAIL, so a cron/operator can trust it.

## 3. CME per-product settlement / RTH-close reference (source of truth)

Official CME **regular-trading-hours settlement** times, as the PRD Phase 5 AC
requests. These are the *official settlement* marks — **distinct from and
earlier than** both the engine's 16:59-ET flatten and the `useRTH=False`
electronic close the cache actually stores. Documented here as the canonical
reference; the pipeline's operational completeness gate remains the engine's
16:59-ET close (§2).

| Product (root) | Class | RTH settle (CT) | = ET | = MT | Globex session (CT) |
|---|---|---|---|---|---|
| ES · NQ · YM · RTY | Equity index | 15:00 | 16:00 | 14:00 | Sun–Fri 17:00 → 16:00 (60-min break 16:00–17:00) |
| ZT · ZN · ZB · UB | US Treasuries | 14:00 | 15:00 | 13:00 | Sun–Fri 17:00 → 16:00 |
| GC · SI · HG (COMEX metals) | Metals | 12:30 | 13:30 | 11:30 | Sun–Fri 17:00 → 16:00 |
| CL · NG (NYMEX energy) | Energy | 13:30 | 14:30 | 12:30 | Sun–Fri 17:00 → 16:00 |
| ZC · ZS · ZW (CBOT grains) | Grains | 13:20 | 14:20 | 12:20 | pit close 13:20; Globex reopens 19:00 |
| 6E · 6B · 6C · 6A · 6J (CME FX) | FX | 14:00 | 15:00 | 13:00 | Sun–Fri 17:00 → 16:00 |

Notes:
- All times are **standard-vs-daylight stable in exchange local time** — CT/ET/MT
  all shift together across US DST, so the CT column is the DST-invariant anchor.
- Early-close holidays (MLK, Presidents, Memorial, Juneteenth, Independence,
  Labor, day-after-Thanksgiving, Dec 24/31) settle ~2 h early; the engine models
  these via `HOLIDAY_EARLY_CLOSES` (13:00 ET) — see `engine/src/data/loader.py`
  and `trading_calendar.py` (#886: CME full-closure holidays are only New Year's,
  Good Friday, Christmas). **Note:** the loader's Thanksgiving early-close dates
  are wrong (list the Wed-before, should be the Fri-after) — issue #922. This
  tool is defensively robust to it: a completeness shortfall on a no-evening-reopen
  day (which the real Fri-after-Thanksgiving is) degrades to WARN, not FAIL, so it
  does not false-alarm; the loader fix is tracked separately as money-path.
- **Nothing in the FT pipeline consumes official settlement PRICES** — the cache
  is TRADES bars. This table is the *timing* source-of-truth for reasoning about
  when a day's bars are final, not a price feed.

## 4. Running the tool

```bash
# Most-recent completed trading day, core instruments:
python scripts/settle_confirm.py

# Specific date + instruments, also cross-check the on-disk cache:
python scripts/settle_confirm.py --date 2026-07-02 \
    --instruments ES.v.0,GC.v.0,CL.v.0 --cache-check
```

Output: a per-instrument PASS/FAIL line, a JSONL row per instrument to
`logs/settle-confirm/<date>.jsonl`, and exit code 1 (+ `ALARM:` line) if any
instrument fails. Runs against IB Gateway on **ralph-live** (`127.0.0.1:4001`),
clientId 55 (reserved band; backfill uses 50–54, executor 10).

## 5. Remaining live-empirical step (factual precondition)

The tool's logic is proven by `scripts/test_settle_confirm.py` (mock frames,
incl. stable-but-truncated / complete-but-unstable / cache-mismatch). The
one-time **empirical confirmation** — run `settle_confirm.py --cache-check`
against live IB Gateway on ralph-live post-close and confirm PASS across the
core set — requires the gateway to be up and a completed trading day, so it is
deferred to a monitored ralph-live session. Once green there for ≥1 run, this
doc's Status flips to "confirmed", closing Phase 5's empirical AC.

Optional hardening (not required to close Phase 5): wire `settle_confirm.py` as
a lightweight guard step inside `nightly-batch.sh` (fail the batch loud, do NOT
block, if the most-recent cache day is unstable/incomplete) — tracked as a
follow-up, since the timer-offset analysis (§2) already makes the batch safe
by construction.
