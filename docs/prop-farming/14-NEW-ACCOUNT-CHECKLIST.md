# New Prop Account — End-to-End Checklist

**Issue:** [#327](https://github.com/jdrolls/ralph-trades-v3/issues/327)
**Date:** 2026-05-19
**Status:** Active runbook — required for every new eval / PA / funded account.

---

## Why this checklist exists

On 2026-05-13, `BX103090-04` (Bulenox eval, linked to `SimCT-Bulenox-1`) was added to `prop_farm_accounts`. The Ralph-side wiring was complete: row created, sim master assigned, strategy notes populated. But the CrossTrade follower subscription was **never set up in the web UI** — and Ralph has no native visibility into CrossTrade follower mirror status.

For 6 days the account silently received zero fills while the sim master fired trades on the same strategy. The pattern only surfaced when the operator manually inspected `nt_executions` after a -$600 loss day (2026-05-19 sid=138 PL JUL26 trades) and noticed the follower side was completely empty.

**Root cause classification:** the new-account workflow lived in operator memory, not in a written checklist. The Ralph-side and CrossTrade-side wiring are independent and there was no forcing function ensuring both were completed before the account was marked active.

**Detection — ⚠️ NOT CURRENTLY WIRED (verified 2026-07-27, issue #1243).** `scripts/check_copy_trade_silent.ts` and its wrapper `scripts/copy_trade_silent_check.sh` exist in the repo and implement exactly the right predicate: Telegram the operator if any account in `status IN (eval, eval_passed, pa_active, funded)` older than 48 hours has zero lifetime fills or stale-fill silence ≥ 7 days. **But no schedule invokes them.** There is no systemd timer (user or system) on `ralph-live` or `ralph-discovery`, no crontab entry on either box or the Mac, and no Mac LaunchAgent. The "06:45 MT daily" cadence described below and in this doc's history was written as intent and never deployed — which is why the 2026-07-10 → 2026-07-27 Tradeify blackout ran 17 days with no page. **Until this is scheduled, treat step 7's manual end-to-end verification as the only forcing function.** Wiring it is tracked with the copy-path canary in [#1268](https://github.com/jdrolls/ralph-trades-v3/issues/1268).

---

## Checklist — complete IN ORDER before marking the account `active`

### 1. Buy the eval / activate the PA

- Purchase eval through the firm's site, OR pay the PA activation fee.
- Save the receipt to `~/.pai/MEMORY/REPORTS/prop-farming-receipts/` (filename: `YYYY-MM-DD_<firm>_<account-id>.pdf`).

### 2. Get the account credentials from the firm

- Account ID (firm-specific format — Bulenox uses `BX#########-##`, Apex uses `APEX#############`, etc.)
- Broker (Rithmic or Tradovate depending on firm)
- Username + password (file under `~/.pai/USER/SECURITY/prop-firms/<firm>-<account>.txt`, mode 600)
- Verify the account appears in the firm's web dashboard. **No Ralph-side wiring until the account exists at the broker.**

### 3. Pick which SimCT-* master to assign

Use `/findstrategy compare-firms` or read the dashboard's `/forward-test` page. The decision is:

- Each PA account runs a *different* winner (avoid correlated blowouts — see `STRATEGIES.md`).
- The SimCT-* master must already be running the chosen winner via the existing `live_strategies` table and have a recent fill history (within the last 7 days).
- Cross-broker slippage gate (per `docs/prop-farming/12-COPY-TRADE-SLIPPAGE.md`): if the instrument is SI or anything with median cross-broker slip > 2 × `sl_ticks`, sim-only — do NOT deploy to real accounts.

### 4. Add the account to CrossTrade as a follower

**This is the step that bit BX103090-04 — do it BEFORE the Ralph-side row.**

1. Log in to CrossTrade (`https://app.crosstrade.io`).
2. Navigate to the SimCT-* master account → "Followers" tab.
3. Click "Add Follower":
   - Account ID: the firm account from step 2
   - Broker: Rithmic or Tradovate per the firm
   - Risk multiplier: 1.0 (most cases) or as noted in `live_strategies.contracts_mult`
   - Enable: yes
4. Verify the follower row shows status `connected` (green dot) within ~30 seconds.

If the follower shows `disconnected` or `error`:
- Confirm the account credentials are correct in the broker's CrossTrade integration page.
- Confirm the account is logged in at the broker (Rithmic Trader / Tradovate Trader app).
- If still failing, file a CrossTrade support ticket — do NOT proceed.

### 4b. Select the traded instrument(s) in the Apex Copier — REQUIRED, and silently fails if skipped

**This is the step that caused the 2026-07-10 → 2026-07-27 Tradeify blackout (issue #1243).**

CrossTrade only delivers orders to the *sim master*. The fan-out from the sim master to real
follower accounts is done by the **Apex Copier addon** (NinjaTrader, v10.7.x — the "Copy Trading" window, NOT the CrossTrade web UI) running inside NinjaTrader on `nt-windows` — no Ralph DB row controls
it, and Ralph has no visibility into its routing table.

Since the copier's mid-2026 update there is **no "copy all instruments" option**. Each follower
account carries an explicit instrument list, and an account with the copier enabled but **no
instrument selected mirrors nothing, with no error anywhere** — the sim master fills normally
and the follower side stays empty.

1. RDP/console into `nt-windows` and open NinjaTrader → the Apex Copier "Copy Trading" window. Its tab list is persisted in `CopyTrading.xml`.
2. For the follower account added in step 4, add **every instrument the assigned strategy trades**
   (e.g. `MNQ` for a Donchian MNQ seat). Base symbol, matching what the strategy actually sends.
3. Confirm the account shows enabled *and* the instrument list is non-empty. An enabled account
   with an empty list looks correctly configured at a glance — read the list, not the toggle.

**Re-run this step whenever a follower's strategy is swapped to a different instrument.** The
selection is per-account *and* per-instrument, so an account can copy MNQ correctly while
silently dropping every ES trade — which presents as intermittent copying, not a clean outage.

See gotcha #103 in `docs/GOTCHAS.md` for the diagnostic signature.

### 5. Verify the instrument is enabled at the firm

Some prop firms gate certain instruments (e.g. Bulenox + Platinum futures historically required a request to enable). Check the firm's dashboard:

- Bulenox: Dashboard → Accounts → `<account>` → Allowed Instruments
- Apex: Dashboard → Account Settings → Instrument Permissions
- Tradeify: Dashboard → Account → Trading Profile
- Lucid: Contact support (no self-service UI as of 2026-05)
- Goat (GFT): Dashboard → Account → Markets

If the assigned strategy's instrument is NOT enabled, request enablement BEFORE proceeding to step 6.

### 6. Insert the Ralph-side row

```sql
INSERT INTO prop_farm_accounts (
  account_name, firm, account_size, sim_account_id, status,
  drawdown_type, eval_cost, instrument, strategy_type, notes, created_at,
  current_balance, high_water_mark
) VALUES (
  'BX103090-04', 'bulenox', 50000, 32, 'eval',
  'trailing', 39.50, 'PL', 'orb',
  'Quantum Phoenix (PL.v.0 orb 5m 2x). Copy-trades from SimCT-Bulenox-1.',
  NOW(),
  50000, 50000  -- #576: starting balance = account_size; NEVER leave NULL
);
```

The `notes` column is the source of truth for "what strategy is supposed to be running" — keep it current when strategies are swapped.

**Always seed `current_balance` and `high_water_mark` to `account_size` (#576).** A
NULL `current_balance` makes the account unmeasurable: the #550b real-account risk
gate (`engine/src/live/risk.py`) soft-blocks every entry on the account's live seats
until a balance loads, and the balance updater can't populate it until NT publishes
`nt_account_snapshots` rows for the new account (which often lags the first session).
Seat 278 (APEX2573690000057) sat out its entire first day this way on 2026-06-11.
The DB `BEFORE INSERT` trigger (`scripts/migrate_2026-06-11_seed_pfa_balance_on_insert.sql`)
now auto-seeds these when omitted, but be explicit anyway. (`drawdown_type` must be
`'trailing'` or `'eod'` — the live CHECK constraint rejects other values.)

### 7. Verify the wiring end-to-end

Wait for the next live signal on the assigned strategy (check `live_strategies.last_signal_time` for the SimCT master). When it fires:

1. Confirm the sim master gets the fill in `nt_executions`.
2. Confirm the follower account gets the mirrored fill in `nt_executions` (same `matched_order_id`, different `account`).
3. Confirm the follower fill landed at the broker (firm dashboard → recent trades).

If steps 2 or 3 fail and step 1 succeeded:
- The CrossTrade subscription is broken (re-check step 4).
- OR the instrument is disabled at the broker (re-check step 5).
- OR the account is offline (firm dashboard → connection status).

**Do not mark the account "verified" until all three checks pass.**

### 8. Confirm with the silent-follower watchdog — ⚠️ currently manual

**The watchdog is not scheduled** (see the warning at the top of this doc). Until it is wired,
run it by hand the morning after setup:

```bash
ssh ralph-live "cd ~/live/ralph-trades-v3 && bash scripts/copy_trade_silent_check.sh"
```

It alerts if the account is still silent 48 hours later. A clean run means the wiring is healthy.

If it DOES alert despite a completed checklist, re-trace steps 4–7. Two most common causes, in
order: (1) the Apex Copier instrument list for this account is empty or missing the traded symbol
(step 4b — this is the #1243 signature and by far the most likely), or (2) a CrossTrade follower
that shows green-dot connected but is actually paused due to a firm-side disconnect the
CrossTrade UI doesn't reflect in real-time.

---

## Why the watchdog catches forgotten steps

`scripts/check_copy_trade_silent.ts` runs a single SQL query (intended cadence: 06:45 MT daily — not currently scheduled):

```sql
WITH candidates AS (
  SELECT pfa.id, pfa.account_name, ...
         (SELECT COUNT(*) FROM nt_executions WHERE account = pfa.account_name) AS lifetime_fills,
         (SELECT MAX(nt_time)::date FROM nt_executions WHERE account = pfa.account_name) AS last_fill_date,
         (SELECT COUNT(*) FROM nt_executions
          WHERE account = COALESCE(sa.broker_account_name, sa.name)
            AND nt_time >= NOW() - INTERVAL '7 days') AS sim_master_fills_7d
  FROM prop_farm_accounts pfa
  JOIN sim_accounts sa ON sa.id = pfa.sim_account_id
  WHERE pfa.status IN ('eval', 'eval_passed', 'pa_active', 'funded')
    AND pfa.created_at < NOW() - INTERVAL '48 hours'
)
SELECT * FROM candidates
WHERE lifetime_fills = 0
   OR last_fill_date < CURRENT_DATE - INTERVAL '7 days';
```

Broker-side `nt_executions.account` is keyed on `COALESCE(sa.broker_account_name, sa.name)`, not bare `sa.name`, so divergent broker names still match.

When the result set is non-empty, the wrapper POSTs a Telegram message like:

> ⚠️ Copy-trade silent: 1 account(s) detected
>
> • **BX103090-04** (bulenox, eval): 0 lifetime fills (created 6d ago). Linked sim `SimCT-Bulenox-1` fired 5 trades in last 7d. Check CrossTrade follower config.

The 48-hour exemption avoids false positives on accounts created same-day. The 7-day stale threshold catches accounts that were once active but stopped mirroring (e.g. CrossTrade follower expired, broker disconnected).

---

## Related

- `06-FIRM-SCORING-PRD.md` — how to pick the SimCT master / strategy combination
- `07-ADD-NEW-FIRM-RUNBOOK.md` — adding a whole new prop firm vs adding an account at an existing firm
- `09-FIRM-VERIFICATION-GATE.md` — no real-money exposure until $500+ has been paid out from that firm
- `12-COPY-TRADE-SLIPPAGE.md` — instrument-level slippage gate before any new account deployment
- `13-FIRM-RISK-GATE.md` — firm-level risk concentration caps
- Issue [#327](https://github.com/jdrolls/ralph-trades-v3/issues/327) — original silent-follower incident
