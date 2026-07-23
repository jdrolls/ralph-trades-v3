import { describe, expect, test } from 'bun:test';
import { readFileSync } from 'fs';
import { join } from 'path';
import { EXACT_TARGET_LANE_CAP, laneCapVerdict } from '../refresh_bench.ts';

describe('laneCapVerdict — per-exact-target four-lane predicate', () => {
  test('allows candidates outside the current catalog', () => {
    expect(laneCapVerdict(null)).toEqual({ ok: true });
  });

  test('allows every count below the cap', () => {
    for (const currentLanes of [0, 1, 3]) {
      expect(laneCapVerdict(currentLanes)).toEqual({ ok: true });
    }
  });

  test('blocks at and above the cap', () => {
    expect(laneCapVerdict(4)).toEqual({ ok: false, reason: 'exact_target_lane_cap' });
    expect(laneCapVerdict(5)).toEqual({ ok: false, reason: 'exact_target_lane_cap' });
  });

  test('keeps the 3-versus-4 boundary explicit', () => {
    expect(laneCapVerdict(3)).toEqual({ ok: true });
    expect(laneCapVerdict(4)).toEqual({ ok: false, reason: 'exact_target_lane_cap' });
  });

  test('fails closed on non-finite input', () => {
    expect(laneCapVerdict(NaN)).toEqual({ ok: false, reason: 'exact_target_lane_cap' });
  });
});

describe('wiring — both authoritative enrollment paths enforce the exact-target cap', () => {
  const src = readFileSync(join(import.meta.dir, '..', 'refresh_bench.ts'), 'utf8');
  const tryBody = src.slice(
    src.indexOf('async function tryEnrollOne'),
    src.indexOf('interface VerificationSeat'),
  );
  const cohortBody = src.slice(
    src.indexOf('async function runEnrollVerificationCohort'),
    src.indexOf('async function resolveVerificationCohortFirm'),
  );
  const helper = src.slice(
    src.indexOf('async function checkExactTargetLaneCap'),
    src.indexOf('type EnrollmentScope'),
  );

  test('the shared cap is four', () => {
    expect(EXACT_TARGET_LANE_CAP).toBe(4);
  });

  test('tryEnrollOne checks the cap after zombie detection and before leakage checks', () => {
    expect(tryBody).toContain('checkExactTargetLaneCap(sql, cand.winner_id)');
    expect(tryBody.indexOf('zombie_enabled_seat')).toBeLessThan(tryBody.indexOf('checkExactTargetLaneCap'));
    expect(tryBody.indexOf('checkExactTargetLaneCap')).toBeLessThan(tryBody.indexOf('assertNoLookAheadLeakage'));
  });

  test('runEnrollVerificationCohort checks the cap after its sl-floor guard', () => {
    expect(cohortBody).toContain('checkExactTargetLaneCap(sql, winnerId)');
    expect(cohortBody.indexOf('checkSlFloor(sql, winnerId)')).toBeLessThan(cohortBody.indexOf('checkExactTargetLaneCap'));
  });

  test('helper mirrors the authoritative exact-lane discriminators', () => {
    expect(helper).toMatch(/cls\.role\s*=\s*'bench'/);
    expect(helper).toMatch(/cls\.is_enabled\s*=\s*true/);
    expect(helper).toMatch(/cw\.strategy_type_id\s*=\s*t\.strategy_type_id/);
    expect(helper).toMatch(/cw\.instrument_id\s*=\s*t\.instrument_id/);
    expect(helper).toContain('archetype_catalog_snapshots WHERE is_current=true');
    expect(helper).toContain('laneCapVerdict(currentLanes)');
  });
});
