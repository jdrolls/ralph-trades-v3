/**
 * refresh_bench_picker.test.ts — Pure unit tests for the diversified picker.
 *
 * These tests DO NOT require a postgres fixture; they exercise the exported
 * pickDiversifiedCandidates function with in-memory snapshots. Run:
 *
 *   bun test scripts/__tests__/refresh_bench_picker.test.ts
 *
 * Issue #374 acceptance criteria covered here:
 *   * No winner is duplicated across bench seats
 *   * Per-instrument count <= ceil(0.20 * target_bench_size) (floor 1)
 *   * Per-strategy-type count <= ceil(0.25 * target_bench_size) (floor 1)
 *   * Pre-existing bench composition is honored (counts seed the diversity ledger)
 *   * Diverse pool of 26 candidates → resulting bench has >=5 unique instruments
 *     and >=4 unique strategy types (matches issue acceptance criteria).
 *
 * The DB-backed CLI tests live in refresh_bench.test.ts (Scenario 8) — those
 * exercise --target-bench-size / --diversification-strict flag parsing and the
 * --dry-run preview path against a docker postgres fixture.
 */

import { describe, expect, test } from 'bun:test';
import {
  pickDiversifiedCandidates,
  DIVERSITY_INSTRUMENT_CAP_FRACTION,
  DIVERSITY_STRATEGY_TYPE_CAP_FRACTION,
  DIVERSITY_MIN_UNIQUE_INSTRUMENTS,
  DIVERSITY_MIN_UNIQUE_STRATEGY_TYPES,
} from '../refresh_bench.ts';

function makeCandidate(overrides: Partial<{
  winner_id: string;
  instrument_id: string;
  strategy_type_id: string;
  score: number;
}>) {
  return {
    winner_id: overrides.winner_id ?? 'WIN_X',
    firm: 'apex',
    phase: 'eval' as const,
    backtest_expectancy_per_trade: 5,
    backtest_pa_score_at_enrollment: 0.9,
    backtest_eval_score_at_enrollment: 0.9,
    backtest_training_end_date: '2026-04-01',
    expected_weekly_trades: 10,
    instrument_id: overrides.instrument_id ?? 'PL.v.0',
    strategy_type_id: overrides.strategy_type_id ?? 'orb',
    score: overrides.score ?? 100,
  };
}

function emptySnap() {
  return {
    enrolledWinnerIds: new Set<string>(),
    instrumentCount: new Map<string, number>(),
    strategyTypeCount: new Map<string, number>(),
    benchRows: [] as Array<{ winner_id: string; instrument_id: string; strategy_type_id: string }>,
  };
}

describe('Diversified picker — constants', () => {
  test('exports the diversity floor constants', () => {
    expect(DIVERSITY_INSTRUMENT_CAP_FRACTION).toBe(0.20);
    expect(DIVERSITY_STRATEGY_TYPE_CAP_FRACTION).toBe(0.25);
    expect(DIVERSITY_MIN_UNIQUE_INSTRUMENTS).toBe(5);
    expect(DIVERSITY_MIN_UNIQUE_STRATEGY_TYPES).toBe(4);
  });
});

describe('Diversified picker — no winner duplication', () => {
  test('five copies of same winner_id → picker keeps exactly one', () => {
    const cands = Array.from({ length: 5 }, (_, i) =>
      makeCandidate({ winner_id: 'WIN_SAME', instrument_id: `I${i}.v.0`, strategy_type_id: `st${i}`, score: 100 - i })
    );
    const result = pickDiversifiedCandidates(cands, emptySnap(), 5, 25);
    expect(result.picked.length).toBe(1);
    expect(result.rejected.length).toBe(4);
    expect(result.rejected.every((r) => r.reason === 'duplicate_winner')).toBe(true);
  });

  test('candidate already in bench → rejected as duplicate', () => {
    const snap = emptySnap();
    snap.enrolledWinnerIds.add('WIN_EXISTING');
    snap.instrumentCount.set('PL.v.0', 1);
    snap.strategyTypeCount.set('orb', 1);
    const cands = [makeCandidate({ winner_id: 'WIN_EXISTING' })];
    const result = pickDiversifiedCandidates(cands, snap, 5, 25);
    expect(result.picked.length).toBe(0);
    expect(result.rejected[0].reason).toBe('duplicate_winner');
  });
});

describe('Diversified picker — instrument cap', () => {
  test('10 unique winners same instrument, target 25 → cap 5, picker keeps 5', () => {
    const cands = Array.from({ length: 10 }, (_, i) =>
      makeCandidate({ winner_id: `WIN_${i}`, instrument_id: 'PL.v.0', strategy_type_id: `st${i % 4}`, score: 100 - i })
    );
    const result = pickDiversifiedCandidates(cands, emptySnap(), 25, 25);
    expect(result.instrumentCap).toBe(5);
    expect(result.picked.length).toBe(5);
    expect(result.rejected.length).toBe(5);
    expect(result.rejected.every((r) => r.reason === 'instrument_cap')).toBe(true);
  });

  test('instrument cap floors to 1 even on small target_bench_size', () => {
    // target 1 → ceil(0.20 * 1) = 1. Cap is exactly 1.
    const cands = [
      makeCandidate({ winner_id: 'A', score: 200 }),
      makeCandidate({ winner_id: 'B', score: 100 }),
    ];
    const result = pickDiversifiedCandidates(cands, emptySnap(), 2, 1);
    expect(result.instrumentCap).toBe(1);
    expect(result.picked.length).toBe(1);
  });

  test('pre-existing bench instrument counts are honored', () => {
    // Bench already has 5 PL.v.0 rows (at cap for target 25). Next PL candidate rejected.
    const snap = emptySnap();
    for (const w of ['W1', 'W2', 'W3', 'W4', 'W5']) snap.enrolledWinnerIds.add(w);
    snap.instrumentCount.set('PL.v.0', 5);
    snap.strategyTypeCount.set('orb', 5);
    const cands = [makeCandidate({ winner_id: 'WIN_NEW', instrument_id: 'PL.v.0', strategy_type_id: 'breakout' })];
    const result = pickDiversifiedCandidates(cands, snap, 5, 25);
    expect(result.picked.length).toBe(0);
    expect(result.rejected[0].reason).toBe('instrument_cap');
  });

  test('snapshot with pinned cohort excluded from counts leaves instrument cap room', () => {
    const snap = emptySnap();
    for (const w of ['PIN_1', 'PIN_2', 'PIN_3']) snap.enrolledWinnerIds.add(w);
    const cands = [
      makeCandidate({ winner_id: 'WIN_NEW_A', instrument_id: 'PL.v.0', strategy_type_id: 'breakout', score: 100 }),
      makeCandidate({ winner_id: 'PIN_1', instrument_id: 'PL.v.0', strategy_type_id: 'trend', score: 99 }),
    ];

    const result = pickDiversifiedCandidates(cands, snap, 2, 10);

    expect(result.instrumentCap).toBe(2);
    expect(result.picked.map((c) => c.winner_id)).toEqual(['WIN_NEW_A']);
    expect(result.rejected[0].winner_id).toBe('PIN_1');
    expect(result.rejected[0].reason).toBe('duplicate_winner');
  });
});

describe('Diversified picker — strategy_type cap', () => {
  test('10 unique winners same strategy_type, target 20 → cap 5, picker keeps 5', () => {
    const cands = Array.from({ length: 10 }, (_, i) =>
      makeCandidate({ winner_id: `WIN_${i}`, instrument_id: `I${i}.v.0`, strategy_type_id: 'orb', score: 100 - i })
    );
    const result = pickDiversifiedCandidates(cands, emptySnap(), 20, 20);
    expect(result.strategyTypeCap).toBe(5);
    expect(result.picked.length).toBe(5);
    expect(result.rejected.every((r) => r.reason === 'strategy_type_cap')).toBe(true);
  });

  test('strategy_type cap floors to 1', () => {
    const cands = [
      makeCandidate({ winner_id: 'A', instrument_id: 'I1.v.0', score: 200 }),
      makeCandidate({ winner_id: 'B', instrument_id: 'I2.v.0', score: 100 }),
    ];
    // target=1 → ceil(0.25*1)=1. Only one strategy_type=orb candidate fits.
    const result = pickDiversifiedCandidates(cands, emptySnap(), 2, 1);
    expect(result.strategyTypeCap).toBe(1);
    expect(result.picked.length).toBe(1);
  });
});

describe('Diversified picker — issue #374 acceptance', () => {
  test('pool of 30 across 8 instruments × 6 strategy types, target 26 → >=5 inst, >=4 strat, no dup', () => {
    const instruments = ['PL.v.0', 'NQ.v.0', 'ES.v.0', 'RTY.v.0', 'YM.v.0', 'CL.v.0', 'GC.v.0', 'ZN.v.0'];
    const strategyTypes = ['orb', 'breakout', 'mean_revert', 'trend', 'momentum', 'pullback'];
    const cands = Array.from({ length: 30 }, (_, i) =>
      makeCandidate({
        winner_id: `WIN_${i}`,
        instrument_id: instruments[i % instruments.length],
        strategy_type_id: strategyTypes[i % strategyTypes.length],
        score: 100 - i,
      })
    );
    const result = pickDiversifiedCandidates(cands, emptySnap(), 26, 26);
    // No winner duplicated
    const uniqueWinners = new Set(result.picked.map((c) => c.winner_id));
    expect(uniqueWinners.size).toBe(result.picked.length);
    // >=5 unique instruments
    const uniqueInst = new Set(result.picked.map((c) => c.instrument_id));
    expect(uniqueInst.size).toBeGreaterThanOrEqual(5);
    // >=4 unique strategy types
    const uniqueSt = new Set(result.picked.map((c) => c.strategy_type_id));
    expect(uniqueSt.size).toBeGreaterThanOrEqual(4);
  });

  test('regression: 6 copies of one winner (2026-05-26 Cosmic Hawk-51bb concentration bug) → picker outputs 1', () => {
    // Pre-fix the picker just enrolled the top winner across 6 sims.
    // Verify the new picker collapses to a single accepted row.
    const cands = Array.from({ length: 6 }, () =>
      makeCandidate({ winner_id: 'cosmic_hawk_51bb', instrument_id: 'PL.v.0', strategy_type_id: 'orb', score: 92.4 })
    );
    const result = pickDiversifiedCandidates(cands, emptySnap(), 6, 6);
    expect(result.picked.length).toBe(1);
    expect(result.rejected.length).toBe(5);
    expect(result.rejected.every((r) => r.reason === 'duplicate_winner')).toBe(true);
  });

  test('projected counts reflect post-enroll composition', () => {
    const cands = [
      makeCandidate({ winner_id: 'A', instrument_id: 'NQ.v.0', strategy_type_id: 'orb', score: 100 }),
      makeCandidate({ winner_id: 'B', instrument_id: 'PL.v.0', strategy_type_id: 'breakout', score: 95 }),
      makeCandidate({ winner_id: 'C', instrument_id: 'ES.v.0', strategy_type_id: 'trend', score: 90 }),
    ];
    const result = pickDiversifiedCandidates(cands, emptySnap(), 3, 25);
    expect(result.projectedUniqueWinners).toBe(3);
    expect(result.projectedUniqueInstruments).toBe(3);
    expect(result.projectedUniqueStrategyTypes).toBe(3);
  });
});

describe('Diversified picker — slot accounting', () => {
  test('stops at slotsToFill even when more candidates fit', () => {
    const cands = Array.from({ length: 20 }, (_, i) =>
      makeCandidate({ winner_id: `WIN_${i}`, instrument_id: `I${i % 10}.v.0`, strategy_type_id: `st${i % 8}`, score: 100 - i })
    );
    const result = pickDiversifiedCandidates(cands, emptySnap(), 3, 50);
    expect(result.picked.length).toBe(3);
  });

  test('empty candidate pool → empty picked, empty rejected', () => {
    const result = pickDiversifiedCandidates([], emptySnap(), 5, 25);
    expect(result.picked.length).toBe(0);
    expect(result.rejected.length).toBe(0);
  });
});

describe('Diversified picker — issue #406 cross-firm dedup', () => {
  // The bug: the picker ran once per firm against the same global top-N pool with a
  // per-firm-only enrolled set, so the global #1 winner was independently enrolled by
  // every firm → N byte-identical clones. The fix threads ONE cross-firm Set through
  // every per-firm call; the picker mutates it in place so later firms see earlier picks.

  test('same winner top-ranked for 6 firms → exactly 1 deployment, firms = 6 attribution', () => {
    // Simulate the live regression directly: Alpha Monk-1ebd qualified for all 6 firms.
    const firms = ['apex', 'bulenox', 'goat', 'lucid', 'mffu', 'tradeify'];
    const crossFirm = new Set<string>();
    let totalPicked = 0;
    const firmsServed: string[] = [];
    for (const firm of firms) {
      // Each firm draws the SAME global top candidate (winner cloned across the pool).
      const cands = [makeCandidate({ winner_id: 'alpha_monk_1ebd', instrument_id: 'CL.v.0', strategy_type_id: 'donchian', score: 95 })];
      const result = pickDiversifiedCandidates(cands, emptySnap(), 1, 6, crossFirm);
      if (result.picked.length === 1) {
        totalPicked += 1;
        firmsServed.push(firm);
      }
    }
    // Exactly ONE firm enrolls the winner; the other 5 reject it cross-firm.
    expect(totalPicked).toBe(1);
    // The winner is attributed to the FIRST firm that picked it (acceptance: 1 row, K firms qualified).
    expect(firmsServed).toEqual(['apex']);
    expect(crossFirm.size).toBe(1);
    expect(crossFirm.has('alpha_monk_1ebd')).toBe(true);
  });

  test('cross-firm rejection is labelled cross_firm_duplicate_winner (distinct from per-firm duplicate_winner)', () => {
    const crossFirm = new Set<string>(['WIN_GLOBAL']);
    const cands = [makeCandidate({ winner_id: 'WIN_GLOBAL', instrument_id: 'NQ.v.0', strategy_type_id: 'orb' })];
    const result = pickDiversifiedCandidates(cands, emptySnap(), 5, 25, crossFirm);
    expect(result.picked.length).toBe(0);
    expect(result.rejected.length).toBe(1);
    expect(result.rejected[0].reason).toBe('cross_firm_duplicate_winner');
  });

  test('5 unique global winners, 6 firms each see all 5 → 5 unique deployments total, no clones', () => {
    // The board should fill with UNIQUE winners across firms. Five distinct winners
    // available globally; six firms each able to pick. Expect 5 total picks (each winner
    // once), NOT 30 (5 winners × 6 firms cloned).
    const winners = ['W1', 'W2', 'W3', 'W4', 'W5'];
    const firms = ['apex', 'bulenox', 'goat', 'lucid', 'mffu', 'tradeify'];
    const crossFirm = new Set<string>();
    const allPicked: string[] = [];
    for (const _firm of firms) {
      const cands = winners.map((w, i) =>
        makeCandidate({ winner_id: w, instrument_id: `I${i}.v.0`, strategy_type_id: `st${i}`, score: 100 - i })
      );
      const result = pickDiversifiedCandidates(cands, emptySnap(), 5, 25, crossFirm);
      for (const c of result.picked) allPicked.push(c.winner_id);
    }
    expect(allPicked.length).toBe(5);
    expect(new Set(allPicked).size).toBe(5); // all unique — no cross-firm clones
  });

  test('diversity caps still hold under cross-firm dedup (single firm, same-instrument flood)', () => {
    // Regression guard: adding the cross-firm path must not weaken the per-firm caps.
    const crossFirm = new Set<string>();
    const cands = Array.from({ length: 10 }, (_, i) =>
      makeCandidate({ winner_id: `WIN_${i}`, instrument_id: 'PL.v.0', strategy_type_id: `st${i % 4}`, score: 100 - i })
    );
    const result = pickDiversifiedCandidates(cands, emptySnap(), 25, 25, crossFirm);
    expect(result.instrumentCap).toBe(5);
    expect(result.picked.length).toBe(5); // instrument cap binds, not weakened by cross-firm path
    expect(result.rejected.every((r) => r.reason === 'instrument_cap')).toBe(true);
  });

  test('omitting the cross-firm arg preserves issue-#374 per-firm behavior (back-compat)', () => {
    const cands = Array.from({ length: 5 }, (_, i) =>
      makeCandidate({ winner_id: 'WIN_SAME', instrument_id: `I${i}.v.0`, strategy_type_id: `st${i}`, score: 100 - i })
    );
    const result = pickDiversifiedCandidates(cands, emptySnap(), 5, 25); // no cross-firm arg
    expect(result.picked.length).toBe(1);
    expect(result.rejected.every((r) => r.reason === 'duplicate_winner')).toBe(true);
  });

  test('winner already enrolled on another firm (seeded set) is never re-deployed, leaving room for the next unique winner', () => {
    // Live scenario: refresh_bench --firm bulenox runs while Golden Eagle is already on apex.
    const crossFirm = new Set<string>(['golden_eagle_0b12']); // already on apex
    const cands = [
      makeCandidate({ winner_id: 'golden_eagle_0b12', instrument_id: 'ES.v.0', strategy_type_id: 'trend', score: 99 }),
      makeCandidate({ winner_id: 'fresh_winner', instrument_id: 'NQ.v.0', strategy_type_id: 'orb', score: 80 }),
    ];
    const result = pickDiversifiedCandidates(cands, emptySnap(), 1, 25, crossFirm);
    // The slot goes to the fresh unique winner, not a Golden Eagle clone.
    expect(result.picked.length).toBe(1);
    expect(result.picked[0].winner_id).toBe('fresh_winner');
    expect(result.rejected[0].reason).toBe('cross_firm_duplicate_winner');
  });
});
