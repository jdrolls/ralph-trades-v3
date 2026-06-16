/**
 * refresh_bench_session_gate.test.ts — Issue #630 vintage-gated, session-aware enrollment.
 *
 * Pure unit tests (no postgres fixture) for the FIRST behavioral consumer of
 * winners.best_session. Covers:
 *   * sessionEnrollIneligibleReason — the single shared eligibility predicate.
 *   * pickDiversifiedCandidates with a SessionGate — proves a mixed-vintage pool
 *     (current / stale-version / NULL) yields picks ONLY from current-vintage winners
 *     (AC2), that no cross-vintage comparison can lift a stale winner over a current
 *     one regardless of score (AC3), and that ASIA is excluded only when the flag is set
 *     (AC5).
 *   * Grep-proof that the executor does NOT read best_session (AC6) — live session
 *     windows are unchanged; this issue touches the bench picker only.
 *
 *   bun test scripts/__tests__/refresh_bench_session_gate.test.ts
 */

import { describe, expect, test } from 'bun:test';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import {
  pickDiversifiedCandidates,
  sessionEnrollIneligibleReason,
  tryEnrollSessionReason,
  sessionGateFromMaxRow,
  type SessionGate,
} from '../refresh_bench.ts';

const CUR = 3; // current SESSION_GRID_VERSION at the time of writing (engine/src/live/session.py).

function makeCandidate(overrides: Partial<{
  winner_id: string;
  instrument_id: string;
  strategy_type_id: string;
  score: number;
  best_session: string | null;
  session_scored_at: string | null;
  session_grid_version: number | null;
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
    best_session: overrides.best_session === undefined ? 'RTH' : overrides.best_session,
    session_scored_at: overrides.session_scored_at === undefined ? '2026-06-15T00:00:00.000Z' : overrides.session_scored_at,
    session_grid_version: overrides.session_grid_version === undefined ? CUR : overrides.session_grid_version,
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

const gate = (over: Partial<SessionGate> = {}): SessionGate => ({
  currentVintage: over.currentVintage === undefined ? CUR : over.currentVintage,
  excludeAsia: over.excludeAsia ?? false,
});

// ---------------------------------------------------------------------------
// Predicate — sessionEnrollIneligibleReason
// ---------------------------------------------------------------------------

describe('#630 vintage predicate — sessionEnrollIneligibleReason', () => {
  test('current-vintage scored winner is eligible (returns null)', () => {
    expect(sessionEnrollIneligibleReason(
      { best_session: 'RTH', session_scored_at: '2026-06-15T00:00:00Z', session_grid_version: CUR },
      gate(),
    )).toBeNull();
  });

  test('stale-vintage winner is ineligible', () => {
    expect(sessionEnrollIneligibleReason(
      { best_session: 'RTH', session_scored_at: '2026-06-01T00:00:00Z', session_grid_version: CUR - 1 },
      gate(),
    )).toBe('session_stale_vintage');
  });

  test('never-scored winner (all NULL) is ineligible', () => {
    expect(sessionEnrollIneligibleReason(
      { best_session: null, session_scored_at: null, session_grid_version: null },
      gate(),
    )).toBe('session_unscored');
  });

  test('partially-scored winner (version set but scored_at NULL) is ineligible', () => {
    expect(sessionEnrollIneligibleReason(
      { best_session: 'RTH', session_scored_at: null, session_grid_version: CUR },
      gate(),
    )).toBe('session_unscored');
  });

  test('fail-CLOSED when the fleet has no vintage at all (currentVintage null)', () => {
    // A never-run / wiped grid must NOT silently enroll on stale data — every winner ineligible.
    expect(sessionEnrollIneligibleReason(
      { best_session: 'RTH', session_scored_at: '2026-06-15T00:00:00Z', session_grid_version: CUR },
      gate({ currentVintage: null }),
    )).toBe('session_no_fleet_vintage');
  });

  test('GLOBEX (incl. #625 fdr_rejected reset) winner is eligible when current-vintage', () => {
    // fdr_rejected winners have best_session reset to GLOBEX — they are normal eligible winners.
    expect(sessionEnrollIneligibleReason(
      { best_session: 'GLOBEX', session_scored_at: '2026-06-15T00:00:00Z', session_grid_version: CUR },
      gate(),
    )).toBeNull();
  });

  test('ASIA winner is eligible by default (excludeAsia=false, #629 merged)', () => {
    expect(sessionEnrollIneligibleReason(
      { best_session: 'ASIA', session_scored_at: '2026-06-15T00:00:00Z', session_grid_version: CUR },
      gate({ excludeAsia: false }),
    )).toBeNull();
  });

  test('ASIA winner is excluded when excludeAsia=true', () => {
    expect(sessionEnrollIneligibleReason(
      { best_session: 'ASIA', session_scored_at: '2026-06-15T00:00:00Z', session_grid_version: CUR },
      gate({ excludeAsia: true }),
    )).toBe('session_asia_excluded');
  });
});

// ---------------------------------------------------------------------------
// Picker behavior — pickDiversifiedCandidates with a SessionGate
// ---------------------------------------------------------------------------

describe('#630 vintage picker — pickDiversifiedCandidates', () => {
  test('AC2: mixed-vintage pool → only current-vintage winners are picked', () => {
    const cands = [
      makeCandidate({ winner_id: 'CUR_A', instrument_id: 'NQ.v.0', strategy_type_id: 'orb', session_grid_version: CUR }),
      makeCandidate({ winner_id: 'STALE_B', instrument_id: 'ES.v.0', strategy_type_id: 'trend', session_grid_version: CUR - 1 }),
      makeCandidate({ winner_id: 'NULL_C', instrument_id: 'CL.v.0', strategy_type_id: 'donchian', best_session: null, session_scored_at: null, session_grid_version: null }),
      makeCandidate({ winner_id: 'CUR_D', instrument_id: 'MGC.v.0', strategy_type_id: 'breakout', session_grid_version: CUR }),
    ];
    const res = pickDiversifiedCandidates(cands, emptySnap(), 10, 30, undefined, gate());
    const picked = res.picked.map((c) => c.winner_id).sort();
    expect(picked).toEqual(['CUR_A', 'CUR_D']);
    // Stale + NULL appear as session-reason rejections.
    const reasons = new Map(res.rejected.map((r) => [r.winner_id, r.reason]));
    expect(reasons.get('STALE_B')).toBe('session_stale_vintage');
    expect(reasons.get('NULL_C')).toBe('session_unscored');
  });

  test('AC3: a stale winner with a HIGHER score never outranks a current-vintage one', () => {
    // If any cross-vintage score comparison drove the pick, STALE_HI (score 999) would win.
    const cands = [
      makeCandidate({ winner_id: 'STALE_HI', instrument_id: 'NQ.v.0', score: 999, session_grid_version: CUR - 1 }),
      makeCandidate({ winner_id: 'CUR_LO', instrument_id: 'ES.v.0', score: 1, session_grid_version: CUR }),
    ];
    const res = pickDiversifiedCandidates(cands, emptySnap(), 1, 30, undefined, gate());
    expect(res.picked.map((c) => c.winner_id)).toEqual(['CUR_LO']);
  });

  test('AC5: ASIA winner excluded only when excludeAsia=true', () => {
    const cands = [makeCandidate({ winner_id: 'ASIA_W', instrument_id: 'NQ.v.0', best_session: 'ASIA', session_grid_version: CUR })];
    // Default (included):
    expect(pickDiversifiedCandidates(cands, emptySnap(), 5, 30, undefined, gate({ excludeAsia: false }))
      .picked.map((c) => c.winner_id)).toEqual(['ASIA_W']);
    // Excluded:
    const excluded = pickDiversifiedCandidates(cands, emptySnap(), 5, 30, undefined, gate({ excludeAsia: true }));
    expect(excluded.picked).toHaveLength(0);
    expect(excluded.rejected[0]?.reason).toBe('session_asia_excluded');
  });

  test('fail-CLOSED: currentVintage null → no winner is picked even if all look scored', () => {
    const cands = [
      makeCandidate({ winner_id: 'A', instrument_id: 'NQ.v.0', session_grid_version: CUR }),
      makeCandidate({ winner_id: 'B', instrument_id: 'ES.v.0', session_grid_version: CUR }),
    ];
    const res = pickDiversifiedCandidates(cands, emptySnap(), 5, 30, undefined, gate({ currentVintage: null }));
    expect(res.picked).toHaveLength(0);
    expect(res.rejected.every((r) => r.reason === 'session_no_fleet_vintage')).toBe(true);
  });

  test('AC4 reversible: NO sessionGate passed → picker behaves exactly as pre-#630 (no session gate)', () => {
    // Stale + NULL + ASIA winners all enroll when the gate is absent (sessionAware off).
    const cands = [
      makeCandidate({ winner_id: 'STALE', instrument_id: 'NQ.v.0', session_grid_version: CUR - 5 }),
      makeCandidate({ winner_id: 'NULLW', instrument_id: 'ES.v.0', best_session: null, session_scored_at: null, session_grid_version: null }),
      makeCandidate({ winner_id: 'ASIA', instrument_id: 'CL.v.0', best_session: 'ASIA' }),
    ];
    const res = pickDiversifiedCandidates(cands, emptySnap(), 10, 30 /* no gate arg */);
    expect(res.picked.map((c) => c.winner_id).sort()).toEqual(['ASIA', 'NULLW', 'STALE']);
    expect(res.rejected.some((r) => String(r.reason).startsWith('session_'))).toBe(false);
  });
});

// ---------------------------------------------------------------------------
// Authoritative tryEnrollOne re-check seam — tryEnrollSessionReason
// (the bypass-proof layer; pure seam so its wiring is testable without a DB)
// ---------------------------------------------------------------------------

describe('#630 authoritative re-check — tryEnrollSessionReason', () => {
  const row = (over: Partial<{ best_session: string | null; session_scored_at: string | null; session_grid_version: number | null; currentVintage: number | null }> = {}) => ({
    best_session: over.best_session === undefined ? 'RTH' : over.best_session,
    session_scored_at: over.session_scored_at === undefined ? '2026-06-15T00:00:00Z' : over.session_scored_at,
    session_grid_version: over.session_grid_version === undefined ? CUR : over.session_grid_version,
    currentVintage: over.currentVintage === undefined ? CUR : over.currentVintage,
  });

  test('sessionAware off → null (no-op) even on a stale/missing row', () => {
    expect(tryEnrollSessionReason({ sessionAware: false, excludeAsia: false }, undefined)).toBeNull();
    expect(tryEnrollSessionReason({ sessionAware: false, excludeAsia: false }, row({ session_grid_version: 1 }))).toBeNull();
  });

  test('winner row missing on the FRESH read → fail closed (session_winner_missing)', () => {
    expect(tryEnrollSessionReason({ sessionAware: true, excludeAsia: false }, undefined)).toBe('session_winner_missing');
  });

  test('current-vintage winner → eligible (null)', () => {
    expect(tryEnrollSessionReason({ sessionAware: true, excludeAsia: false }, row())).toBeNull();
  });

  test('stale-vintage winner → session_stale_vintage', () => {
    expect(tryEnrollSessionReason({ sessionAware: true, excludeAsia: false }, row({ session_grid_version: CUR - 1 }))).toBe('session_stale_vintage');
  });

  test('fresh read with currentVintage null (fleet unscored) → fail closed', () => {
    expect(tryEnrollSessionReason({ sessionAware: true, excludeAsia: false }, row({ currentVintage: null }))).toBe('session_no_fleet_vintage');
  });

  test('ASIA respected per excludeAsia flag on the authoritative path', () => {
    expect(tryEnrollSessionReason({ sessionAware: true, excludeAsia: false }, row({ best_session: 'ASIA' }))).toBeNull();
    expect(tryEnrollSessionReason({ sessionAware: true, excludeAsia: true }, row({ best_session: 'ASIA' }))).toBe('session_asia_excluded');
  });
});

// ---------------------------------------------------------------------------
// Gate resolution seam — sessionGateFromMaxRow (fail-closed null vintage)
// ---------------------------------------------------------------------------

describe('#630 gate resolution — sessionGateFromMaxRow', () => {
  test('undefined row (no query result) → currentVintage null (fail closed)', () => {
    expect(sessionGateFromMaxRow(undefined, false)).toEqual({ currentVintage: null, excludeAsia: false });
  });

  test('{max: null} (no winner scored) → currentVintage null (fail closed)', () => {
    expect(sessionGateFromMaxRow({ max: null }, false)).toEqual({ currentVintage: null, excludeAsia: false });
  });

  test('{max: N} → currentVintage N, with excludeAsia threaded through', () => {
    expect(sessionGateFromMaxRow({ max: CUR }, true)).toEqual({ currentVintage: CUR, excludeAsia: true });
  });

  test('numeric coercion: string max (postgres bigint) → number', () => {
    expect(sessionGateFromMaxRow({ max: '3' as unknown as number }, false)).toEqual({ currentVintage: 3, excludeAsia: false });
  });
});

// ---------------------------------------------------------------------------
// AC6 — executor must NOT read best_session (live session windows unchanged)
// ---------------------------------------------------------------------------

describe('#630 AC6 — executor does not consume best_session', () => {
  test('engine/src/live/executor.py contains no best_session reference', () => {
    const executorPath = join(import.meta.dir, '..', '..', 'engine', 'src', 'live', 'executor.py');
    const src = readFileSync(executorPath, 'utf8');
    expect(src.includes('best_session')).toBe(false);
  });
});
