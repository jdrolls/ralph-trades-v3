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
