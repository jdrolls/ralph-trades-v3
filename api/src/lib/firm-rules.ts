/**
 * Firm drawdown rules — single source of truth for prop-firm DD math.
 *
 * Source: engine/src/core/firm_configs.py — every firm uses drawdown_type="eod"
 * with a `trailing_drawdown` dollar value. EOD interpretation is conservative
 * (the floor is anchored to starting balance, not trailing high). Apex uses
 * intraday trailing in production but the EOD/starting-balance floor is the
 * pessimistic estimate and matches how the dashboard treats it elsewhere.
 *
 * Imported by:
 *   - api/src/routes/prop-farm.ts (existing — was the original home)
 *   - api/src/routes/live.ts (added by issue #240 Part A)
 *
 * Do NOT add firm-specific math anywhere else. If a new firm needs a different
 * floor formula, extend this file and surface drawdown_type per firm.
 *
 * --- Profit target lookup (issue #356) ---
 *
 * `FIRM_PROFIT_TARGET` mirrors the `profit_target` field on every FirmConfig
 * in engine/src/core/firm_configs.py. The Python side is canonical; if you
 * add a firm or account_size there, mirror it here OR scoring/threshold
 * monitoring will silently regress.
 *
 * Apex isn't in firm_configs.py (native discovery target), but its profit
 * targets are defined in engine/src/core/apex.py:1461-1482 — mirrored here
 * because operators add apex accounts through this same POST endpoint.
 */

// Firm drawdown limits by (firm, account_size). Mirrors firm_configs.py
// trailing_drawdown fields. Apex is not in firm_configs.py (it's the native
// discovery target), but its 50K/100K trailing DD is $2,500 per project memory.
export const FIRM_DRAWDOWN: Record<string, Record<number, number>> = {
  apex:         { 25000: 1500, 50000: 2500, 100000: 2500 },
  tradeify:     { 50000: 2000, 100000: 3000 },
  mffu:         { 50000: 2000, 100000: 3000 },
  bulenox:      { 50000: 2500, 100000: 3000 },
  lucid:        { 50000: 2000, 100000: 3000 },
  blusky:       { 50000: 2000, 100000: 3000 },
  goat:         { 50000: 2000, 100000: 3000 },
  tradeday:     { 50000: 2000, 100000: 3000 },
  blueguardian: { 50000: 2500, 100000: 3500 },
};

/**
 * Dollar distance from current balance to the firm-rule drawdown floor.
 *
 * Returns null when firm/size is unknown or balance is missing — callers
 * should render an em dash rather than fabricating a number.
 *
 * EOD floor = account_size - trailing_drawdown. This is the same shape every
 * firm in firm_configs.py uses (drawdown_type="eod"). The result can go
 * negative if the account is already past the floor (blown).
 */
export function computeDrawdownRemaining(
  firm: string,
  accountSize: number,
  currentBalance: number | null,
): number | null {
  if (currentBalance === null || currentBalance === undefined) return null;
  const drawdownLimit = FIRM_DRAWDOWN[firm]?.[accountSize];
  if (!drawdownLimit) return null;
  const drawdownFloor = accountSize - drawdownLimit;
  return Number(currentBalance) - drawdownFloor;
}

/**
 * Percentage of the firm's allowed drawdown the account has consumed.
 *
 * 0.0 = account at starting balance (no DD consumed).
 * 1.0 = account exactly at the DD floor (one tick from blown).
 * >1.0 = account already past the floor (blown — clamped to 1.0 for display).
 *
 * For accounts ABOVE starting balance (cash_value > account_size), DD consumed
 * is 0.0 — the trailing floor moves up with the high-water mark, but EOD
 * interpretation pins the floor to start, so headroom is bigger than 100% of
 * allowed DD. We report 0.0 here so the color tier stays green.
 *
 * Returns null when firm/size is unknown or balance is missing.
 *
 * Color tiers (per issue #240):
 *   <0.40 → green
 *   0.40..0.70 → yellow
 *   >0.70 → red
 */
export function computeDrawdownConsumedPct(
  firm: string,
  accountSize: number,
  currentBalance: number | null,
): number | null {
  if (currentBalance === null || currentBalance === undefined) return null;
  const drawdownLimit = FIRM_DRAWDOWN[firm]?.[accountSize];
  if (!drawdownLimit) return null;
  const consumed = accountSize - Number(currentBalance);
  if (consumed <= 0) return 0;
  return Math.min(1, consumed / drawdownLimit);
}

// ============================================================================
// Profit-target lookup (issue #356)
// ============================================================================
//
// Canonical source: engine/src/core/firm_configs.py (FirmConfig.profit_target)
// + engine/src/core/apex.py:1461-1482 (apex sizes — not in firm_configs.py).
//
// Used by POST /api/prop-farm/accounts INSERT to populate
// `profit_target_amount` so eval_threshold_monitor (which alerts on NULL —
// engine/src/jobs/eval_threshold_monitor.py:593) doesn't fire on every new row.
//
// DRIFT RISK: if engine/src/core/firm_configs.py FirmConfig.profit_target
// changes for any (firm, account_size) pair, this table MUST be updated. The
// Python side is single source of truth — this is a deliberate JS mirror, not
// a fork. Same shape may exist on high_water_mark / trailing_drawdown /
// max_drawdown columns (audit deferred per issue #356 acceptance criteria).
export const FIRM_PROFIT_TARGET: Record<string, Record<number, number>> = {
  apex:         { 25000: 1500, 50000: 3000, 100000: 6000, 150000: 9000 },
  tradeify:     { 50000: 3000, 100000: 6000 },
  bulenox:      { 50000: 3000, 100000: 6000 },
  mffu:         { 50000: 3000 },
  lucid:        { 50000: 3000, 100000: 6000 },
  blusky:       { 50000: 3000, 100000: 6000 },
  goat:         { 50000: 3000, 100000: 6000 },
  tradeday:     { 50000: 3000, 100000: 6000 },
  blueguardian: { 50000: 3000, 100000: 6000 },
};

/**
 * Look up the canonical `profit_target_amount` for a (firm, account_size) tuple.
 *
 * Returns null when the firm or size is unknown — caller should still allow
 * the INSERT (the row will be NULL and eval_threshold_monitor will alert,
 * which is the existing behavior for unknown firms). Logging unknown lookups
 * is the caller's responsibility.
 */
export function getProfitTargetAmount(
  firm: string,
  accountSize: number,
): number | null {
  return FIRM_PROFIT_TARGET[firm]?.[accountSize] ?? null;
}

// ============================================================================
// Live-seat limit lookup (issues #565 / #470)
// ============================================================================
//
// Canonical source: engine/src/core/firm_configs.py daily_loss_limit and
// trailing_drawdown fields:
//   tradeify      lines 83-135
//   bulenox       lines 137-202
//   lucid         lines 204-254
//   mffu          lines 259-289
//   blusky        lines 300-353
//   goat          lines 364-418
//   tradeday      lines 429-483
//   blueguardian  lines 493-549
// Apex EOD daily-loss limits are canonical in engine/src/core/apex.py:1534-1537,
// with trail-type behavior in apex.py:1539-1568. Apex 50K trailing_drawdown is
// canonical in engine/src/core/apex.py:1475-1481.
//
// Python daily_loss_limit=0 means no modeled daily-loss limit. Mirror it as null
// here so deploy-time inserts do not fabricate generic 500/2000 seat limits.
export const APEX_EOD_DAILY_LOSS_LIMIT: Record<number, number> = {
  50000: 1000,
};

export const FIRM_DAILY_LOSS_LIMIT: Record<string, Record<number, number | null>> = {
  tradeify:     { 50000: null, 100000: null },
  bulenox:      { 50000: null, 100000: null },
  lucid:        { 50000: null, 100000: null },
  mffu:         { 50000: null },
  blusky:       { 50000: 1000, 100000: 2000 },
  goat:         { 50000: 1250, 100000: 2500 },
  tradeday:     { 50000: null, 100000: null },
  blueguardian: { 50000: null, 100000: null },
};

// This is the #470 live-seat trailing-DD mirror. It intentionally differs from
// FIRM_DRAWDOWN for Apex: FIRM_DRAWDOWN keeps an older dashboard EOD-pessimism
// convention, while live-seat risk limits must match apex.py:1475-1481 exactly.
export const FIRM_TRAILING_DRAWDOWN: Record<string, Record<number, number>> = {
  // All four Apex sizes per apex.py:1469-1490 — an unmapped size would derive
  // maxDrawdown=null = breaker DISABLED on a real seat (#565 review / Forge H5).
  apex:         { 25000: 1000, 50000: 2000, 100000: 3000, 150000: 4000 },
  tradeify:     { 50000: 2000, 100000: 3000 },
  bulenox:      { 50000: 2500, 100000: 3000 },
  lucid:        { 50000: 2000, 100000: 3000 },
  mffu:         { 50000: 2000 },
  blusky:       { 50000: 2000, 100000: 3000 },
  goat:         { 50000: 2000, 100000: 3000 },
  tradeday:     { 50000: 2000, 100000: 3000 },
  blueguardian: { 50000: 2500, 100000: 3500 },
};

export function deriveSeatLimits(
  firm: string | null,
  accountSize: number | null,
  apexTrailType: string | null,
): { dailyLossLimit: number | null; maxDrawdown: number | null } {
  if (firm === null || accountSize === null) {
    console.error('deriveSeatLimits_unknown_seat', { firm, accountSize, apexTrailType });
    return { dailyLossLimit: null, maxDrawdown: null };
  }

  // Defensive normalization (#565 review / silent-failure H3): the migration
  // lowercases firm; this surface must agree with it even for non-SQL callers.
  firm = firm.toLowerCase().trim();

  if (firm === 'apex') {
    const maxDrawdown = FIRM_TRAILING_DRAWDOWN.apex?.[accountSize] ?? null;
    if (apexTrailType === 'eod') {
      const dailyLossLimit = APEX_EOD_DAILY_LOSS_LIMIT[accountSize] ?? null;
      if (dailyLossLimit === null) {
        console.error('deriveSeatLimits_apex_eod_size_unmapped', { firm, accountSize, apexTrailType });
      }
      return { dailyLossLimit, maxDrawdown };
    }
    if (apexTrailType === 'intraday') {
      return { dailyLossLimit: null, maxDrawdown };
    }

    console.error('deriveSeatLimits_apex_trail_type_unknown', { firm, accountSize, apexTrailType });
    return { dailyLossLimit: null, maxDrawdown };
  }

  const firmDailyLossLimits = FIRM_DAILY_LOSS_LIMIT[firm];
  const firmTrailingDrawdowns = FIRM_TRAILING_DRAWDOWN[firm];
  if (firmDailyLossLimits === undefined || firmTrailingDrawdowns === undefined) {
    console.error('deriveSeatLimits_firm_unknown', { firm, accountSize, apexTrailType });
    return { dailyLossLimit: null, maxDrawdown: null };
  }

  const dailyLossLimit = firmDailyLossLimits[accountSize] ?? null;
  const maxDrawdown = firmTrailingDrawdowns[accountSize] ?? null;
  if (maxDrawdown === null && firmDailyLossLimits[accountSize] === undefined) {
    console.error('deriveSeatLimits_account_size_unmapped', { firm, accountSize, apexTrailType });
  }

  return { dailyLossLimit, maxDrawdown };
}
