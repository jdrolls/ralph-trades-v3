/**
 * Tests for firm-rules.ts — profit-target lookup (issue #356).
 *
 * Run with `bun test` from the api/ directory.
 *
 * These are pure-function tests against the canonical lookup table; they do
 * not touch the database. End-to-end DB verification of the INSERT path lives
 * in the backfill migration (scripts/sql/2026-05-22-backfill-profit-target.sql)
 * and is exercised on the dora staging deploy.
 */

import { describe, expect, test } from 'bun:test';
import {
  APEX_EOD_DAILY_LOSS_LIMIT,
  deriveSeatLimits,
  deriveConservativeSeatLimits,
  FIRM_DAILY_LOSS_LIMIT,
  FIRM_PROFIT_TARGET,
  FIRM_TRAILING_DRAWDOWN,
  getProfitTargetAmount,
} from './firm-rules';

describe('getProfitTargetAmount', () => {
  test('known firm + known size returns canonical value', () => {
    expect(getProfitTargetAmount('tradeify', 50000)).toBe(3000);
    expect(getProfitTargetAmount('tradeify', 100000)).toBe(6000);
    expect(getProfitTargetAmount('bulenox', 50000)).toBe(3000);
    expect(getProfitTargetAmount('bulenox', 100000)).toBe(6000);
    expect(getProfitTargetAmount('mffu', 50000)).toBe(3000);
    expect(getProfitTargetAmount('lucid', 50000)).toBe(3000);
    expect(getProfitTargetAmount('lucid', 100000)).toBe(6000);
    expect(getProfitTargetAmount('goat', 50000)).toBe(3000);
    expect(getProfitTargetAmount('apex', 50000)).toBe(3000);
    expect(getProfitTargetAmount('apex', 25000)).toBe(1500);
    expect(getProfitTargetAmount('apex', 150000)).toBe(9000);
  });

  test('unknown firm returns null', () => {
    expect(getProfitTargetAmount('topstep', 50000)).toBeNull();
    expect(getProfitTargetAmount('', 50000)).toBeNull();
  });

  test('known firm + unknown size returns null', () => {
    // mffu has only 50K in firm_configs.py
    expect(getProfitTargetAmount('mffu', 100000)).toBeNull();
    expect(getProfitTargetAmount('tradeify', 25000)).toBeNull();
    expect(getProfitTargetAmount('apex', 75000)).toBeNull();
  });

  test('case sensitivity — firm names are lowercase', () => {
    // Mirror the firm_configs.py convention — all-lowercase keys.
    expect(getProfitTargetAmount('Tradeify', 50000)).toBeNull();
    expect(getProfitTargetAmount('BULENOX', 50000)).toBeNull();
  });

  test('every (firm, size) in lookup is a positive integer', () => {
    // Defensive: nothing in the canonical table should be 0 or negative.
    for (const [firm, sizes] of Object.entries(FIRM_PROFIT_TARGET)) {
      for (const [size, target] of Object.entries(sizes)) {
        expect(target).toBeGreaterThan(0);
        expect(Number(size)).toBeGreaterThan(0);
        expect(Number.isInteger(target)).toBe(true);
        expect(Number.isInteger(Number(size))).toBe(true);
        // Helpful failure context if a future edit lands a bad value.
        if (target <= 0) {
          throw new Error(`FIRM_PROFIT_TARGET[${firm}][${size}] = ${target}`);
        }
      }
    }
  });

  test('Tradeify SL50K (issue #356 discovery account) lookup', () => {
    // The account that exposed this bug: TDFYSL50854545642 (tradeify, 50K).
    // Operator manually patched profit_target=3000 — confirms lookup.
    expect(getProfitTargetAmount('tradeify', 50000)).toBe(3000);
  });
});

describe('seat-limit firm mirrors (#565 / #470)', () => {
  test('Apex EOD daily-loss limit pins the canonical 50K value', () => {
    expect(APEX_EOD_DAILY_LOSS_LIMIT[50000]).toBe(1000);
  });

  test('FIRM_DAILY_LOSS_LIMIT mirrors firm_configs.py daily_loss_limit values', () => {
    expect(FIRM_DAILY_LOSS_LIMIT.goat[50000]).toBe(1250);
    expect(FIRM_DAILY_LOSS_LIMIT.goat[100000]).toBe(2500);
    expect(FIRM_DAILY_LOSS_LIMIT.blusky[50000]).toBe(1000);
    expect(FIRM_DAILY_LOSS_LIMIT.blusky[100000]).toBe(2000);

    expect(FIRM_DAILY_LOSS_LIMIT.tradeify[50000]).toBeNull();
    expect(FIRM_DAILY_LOSS_LIMIT.tradeify[100000]).toBeNull();
    expect(FIRM_DAILY_LOSS_LIMIT.bulenox[50000]).toBeNull();
    expect(FIRM_DAILY_LOSS_LIMIT.bulenox[100000]).toBeNull();
    expect(FIRM_DAILY_LOSS_LIMIT.lucid[50000]).toBeNull();
    expect(FIRM_DAILY_LOSS_LIMIT.lucid[100000]).toBeNull();
    expect(FIRM_DAILY_LOSS_LIMIT.mffu[50000]).toBeNull();
    expect(FIRM_DAILY_LOSS_LIMIT.tradeday[50000]).toBeNull();
    expect(FIRM_DAILY_LOSS_LIMIT.tradeday[100000]).toBeNull();
    expect(FIRM_DAILY_LOSS_LIMIT.blueguardian[50000]).toBeNull();
    expect(FIRM_DAILY_LOSS_LIMIT.blueguardian[100000]).toBeNull();
  });

  test('FIRM_TRAILING_DRAWDOWN mirrors live-seat trailing values', () => {
    // All four Apex sizes pinned to apex.py:1469-1490 — an unmapped size would
    // disarm the breaker on a real seat (#565 review / Forge H5).
    expect(FIRM_TRAILING_DRAWDOWN.apex[25000]).toBe(1000);
    expect(FIRM_TRAILING_DRAWDOWN.apex[50000]).toBe(2000);
    expect(FIRM_TRAILING_DRAWDOWN.apex[100000]).toBe(3000);
    expect(FIRM_TRAILING_DRAWDOWN.apex[150000]).toBe(4000);
    expect(FIRM_TRAILING_DRAWDOWN.goat[50000]).toBe(2000);
    expect(FIRM_TRAILING_DRAWDOWN.goat[100000]).toBe(3000);
    expect(FIRM_TRAILING_DRAWDOWN.bulenox[50000]).toBe(2500);
    expect(FIRM_TRAILING_DRAWDOWN.bulenox[100000]).toBe(3000);
    expect(FIRM_TRAILING_DRAWDOWN.blueguardian[50000]).toBe(2500);
    expect(FIRM_TRAILING_DRAWDOWN.blueguardian[100000]).toBe(3500);
    expect(FIRM_TRAILING_DRAWDOWN.tradeify[50000]).toBe(2000);
    expect(FIRM_TRAILING_DRAWDOWN.tradeify[100000]).toBe(3000);
  });
});

describe('deriveSeatLimits (#565 / #470)', () => {
  test('derives Apex EOD and intraday seats without generic defaults', () => {
    expect(deriveSeatLimits('apex', 50000, 'eod')).toEqual({
      dailyLossLimit: 1000,
      maxDrawdown: 2000,
    });
    expect(deriveSeatLimits('apex', 50000, 'intraday')).toEqual({
      dailyLossLimit: null,
      maxDrawdown: 2000,
    });
  });

  test('Apex unknown trail and unmapped EOD size return null limits except mapped max drawdown', () => {
    // 25K EOD: DLL unmapped (only 50K is Apex-confirmed → null, mirroring the
    // python resolver's degrade-to-0) but trailing IS mapped (1000).
    expect(deriveSeatLimits('apex', 25000, 'eod')).toEqual({
      dailyLossLimit: null,
      maxDrawdown: 1000,
    });
    expect(deriveSeatLimits('apex', 100000, 'eod')).toEqual({
      dailyLossLimit: null,
      maxDrawdown: 3000,
    });
    expect(deriveSeatLimits('apex', 50000, null)).toEqual({
      dailyLossLimit: null,
      maxDrawdown: 2000,
    });
    // Truly unmapped size: both null (and loud console.error).
    expect(deriveSeatLimits('apex', 75000, 'eod')).toEqual({
      dailyLossLimit: null,
      maxDrawdown: null,
    });
  });

  test('derives mapped non-Apex firm seats', () => {
    expect(deriveSeatLimits('goat', 50000, null)).toEqual({
      dailyLossLimit: 1250,
      maxDrawdown: 2000,
    });
    expect(deriveSeatLimits('bulenox', 50000, null)).toEqual({
      dailyLossLimit: null,
      maxDrawdown: 2500,
    });
  });

  test('unknown firm or unknown size returns no fabricated 500/2000 defaults', () => {
    expect(deriveSeatLimits('topstep', 50000, null)).toEqual({
      dailyLossLimit: null,
      maxDrawdown: null,
    });
    expect(deriveSeatLimits('goat', 25000, null)).toEqual({
      dailyLossLimit: null,
      maxDrawdown: null,
    });
  });

  test('null firm or size returns no limits', () => {
    expect(deriveSeatLimits(null, 50000, null)).toEqual({
      dailyLossLimit: null,
      maxDrawdown: null,
    });
    expect(deriveSeatLimits('goat', null, null)).toEqual({
      dailyLossLimit: null,
      maxDrawdown: null,
    });
  });
});

describe('deriveConservativeSeatLimits (#839 / H6 per-follower risk)', () => {
  test('no followers → NULL limits, empty diagnostics', () => {
    expect(deriveConservativeSeatLimits([])).toEqual({
      dailyLossLimit: null,
      maxDrawdown: null,
      perFollower: [],
      anyMaxDrawdownNull: false,
    });
  });

  test('single follower is identical to deriveSeatLimits', () => {
    const single = deriveConservativeSeatLimits([
      { firm: 'apex', accountSize: 50000, apexTrailType: 'eod' },
    ]);
    const base = deriveSeatLimits('apex', 50000, 'eod');
    expect(single.dailyLossLimit).toBe(base.dailyLossLimit);
    expect(single.maxDrawdown).toBe(base.maxDrawdown);
    expect(single.anyMaxDrawdownNull).toBe(false);
  });

  test('multiple funded followers → TIGHTEST (smallest non-null) limits win', () => {
    // apex 50k eod: DLL 1000, maxDD 2000.  bulenox 100k: DLL null, maxDD 3000.
    // goat 50k: DLL 1250, maxDD 2000.  Tightest DLL = 1000, tightest maxDD = 2000.
    const merged = deriveConservativeSeatLimits([
      { firm: 'apex', accountSize: 50000, apexTrailType: 'eod' },
      { firm: 'bulenox', accountSize: 100000, apexTrailType: null },
      { firm: 'goat', accountSize: 50000, apexTrailType: null },
    ]);
    expect(merged.dailyLossLimit).toBe(1000);
    expect(merged.maxDrawdown).toBe(2000);
    expect(merged.anyMaxDrawdownNull).toBe(false);
  });

  test('a tighter second follower is NO LONGER invisible to the breaker', () => {
    // The pre-#839 funded-first LIMIT-1 choice would have stored the FIRST
    // follower's looser maxDD (apex 100k = 3000), ignoring the tighter apex 50k
    // (2000). Conservative merge now stores 2000 → the tight follower is enforced.
    const merged = deriveConservativeSeatLimits([
      { firm: 'apex', accountSize: 100000, apexTrailType: 'eod' }, // maxDD 3000
      { firm: 'apex', accountSize: 50000, apexTrailType: 'eod' },  // maxDD 2000 (tighter)
    ]);
    expect(merged.maxDrawdown).toBe(2000);
  });

  test('null-maxDD follower does not loosen the merge but IS surfaced', () => {
    // 'topstep' is unmapped → maxDD null. The armed follower (apex 50k, maxDD
    // 2000) still sets the seat, and anyMaxDrawdownNull flags the disarmed one.
    const merged = deriveConservativeSeatLimits([
      { firm: 'apex', accountSize: 50000, apexTrailType: 'eod' },
      { firm: 'topstep', accountSize: 50000, apexTrailType: null },
    ]);
    expect(merged.maxDrawdown).toBe(2000);
    expect(merged.anyMaxDrawdownNull).toBe(true);
  });

  test('all followers unmapped → NULL limits, anyMaxDrawdownNull true', () => {
    const merged = deriveConservativeSeatLimits([
      { firm: 'topstep', accountSize: 50000, apexTrailType: null },
      { firm: 'does_not_exist', accountSize: 99999, apexTrailType: null },
    ]);
    expect(merged.dailyLossLimit).toBeNull();
    expect(merged.maxDrawdown).toBeNull();
    expect(merged.anyMaxDrawdownNull).toBe(true);
  });
});
