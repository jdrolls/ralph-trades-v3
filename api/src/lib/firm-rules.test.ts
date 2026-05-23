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
  FIRM_PROFIT_TARGET,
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
