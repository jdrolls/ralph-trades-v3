/**
 * refresh_bench_sl_floor.test.ts — Issue #653 (Component 1): per-instrument minimum
 * stop-loss floor deploy gate.
 *
 * Pure unit tests (no postgres fixture) for the fail-closed sl-floor decision seam plus
 * grep-proofs that the guard is wired into BOTH authoritative deploy paths:
 *   * slFloorVerdict — the pure predicate: ok ONLY when sl_ticks >= floor and both finite;
 *     fail-CLOSED on unknown floor, non-number sl_ticks, and sub-floor.
 *   * Wiring: checkSlFloor is called in tryEnrollOne (enroll choke point) AND
 *     promoteVerifiedBenchRows (promote), and --allow-sub-floor is parsed.
 *   * Floor math contract: the migration computes GREATEST(4, ceil(2*(pess+1))).
 *
 *   bun test scripts/__tests__/refresh_bench_sl_floor.test.ts
 */

import { describe, expect, test } from 'bun:test';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { slFloorVerdict } from '../refresh_bench.ts';

describe('slFloorVerdict — fail-closed sl-floor predicate', () => {
  test('in-floor (sl >= floor) passes', () => {
    expect(slFloorVerdict(6, 6)).toEqual({ ok: true });
    expect(slFloorVerdict(10, 8)).toEqual({ ok: true });
  });

  test('sub-floor (sl < floor) blocks with sub_sl_floor', () => {
    // RTY 5-tick vs floor 10, YM 5-tick vs floor 8 — the named #653 offenders.
    expect(slFloorVerdict(5, 10)).toEqual({ ok: false, reason: 'sub_sl_floor' });
    expect(slFloorVerdict(5, 8)).toEqual({ ok: false, reason: 'sub_sl_floor' });
    expect(slFloorVerdict(0, 4)).toEqual({ ok: false, reason: 'sub_sl_floor' });
  });

  test('boundary: sl == floor passes, sl == floor-1 blocks (off-by-one witness)', () => {
    expect(slFloorVerdict(10, 10)).toEqual({ ok: true });
    expect(slFloorVerdict(9, 10)).toEqual({ ok: false, reason: 'sub_sl_floor' });
  });

  test('issue #1336 seat 755: PL sl_ticks=14 is sub-floor at the measured 20-tick floor', () => {
    expect(slFloorVerdict(14, 20)).toEqual({ ok: false, reason: 'sub_sl_floor' });
  });

  test('PL measured-floor boundary passes at sl_ticks=20', () => {
    expect(slFloorVerdict(20, 20)).toEqual({ ok: true });
  });

  test('RTY remains allowed when its slippage-dominated floor is 10', () => {
    expect(slFloorVerdict(11, 10)).toEqual({ ok: true });
  });

  test('unknown floor fails CLOSED (not allowed)', () => {
    expect(slFloorVerdict(20, null)).toEqual({ ok: false, reason: 'sl_floor_unknown' });
    expect(slFloorVerdict(20, NaN)).toEqual({ ok: false, reason: 'sl_floor_unknown' });
  });

  test('non-number sl_ticks fails CLOSED (floor known but sl unknown)', () => {
    expect(slFloorVerdict(null, 10)).toEqual({ ok: false, reason: 'sl_ticks_unknown' });
    expect(slFloorVerdict(NaN, 10)).toEqual({ ok: false, reason: 'sl_ticks_unknown' });
  });

  test('floor-unknown takes precedence over sl-unknown (both missing -> floor reason)', () => {
    expect(slFloorVerdict(null, null)).toEqual({ ok: false, reason: 'sl_floor_unknown' });
  });
});

describe('wiring — the floor guard is enforced on both deploy paths', () => {
  const src = readFileSync(join(import.meta.dir, '..', 'refresh_bench.ts'), 'utf8');

  test('tryEnrollOne (enroll choke point) calls checkSlFloor', () => {
    const idx = src.indexOf('async function tryEnrollOne');
    expect(idx).toBeGreaterThan(-1);
    const body = src.slice(idx, idx + 4000);
    expect(body).toContain('checkSlFloor(sql, cand.winner_id)');
  });

  test('promoteVerifiedBenchRows withholds sub-floor rows', () => {
    const idx = src.indexOf('export async function promoteVerifiedBenchRows');
    expect(idx).toBeGreaterThan(-1);
    const body = src.slice(idx, idx + 6000);
    expect(body).toContain('checkSlFloor(sql, row.winner_id)');
    expect(body).toContain('WITHHELD sub-floor');
  });

  test('enroll-verification-cohort and re-enroll (the manual enroll paths) are also gated', () => {
    const cohort = src.slice(src.indexOf('async function runEnrollVerificationCohort'));
    expect(cohort.slice(0, 6000)).toContain('checkSlFloor(sql, winnerId)');
    const reEnroll = src.slice(src.indexOf('async function reEnrollOne'));
    expect(reEnroll.slice(0, 2500)).toContain('checkSlFloor(sql, winnerId)');
    // reEnrollOne receives the override flag.
    expect(src).toContain('opts.allowRollTest, opts.allowSubFloor)');
  });

  test('promote withhold is UNCONDITIONAL (no --allow-sub-floor override on the live path)', () => {
    const idx = src.indexOf('export async function promoteVerifiedBenchRows');
    const body = src.slice(idx, idx + 6000);
    // The promote withhold must NOT branch on allowSubFloor (sub-floor live is never casual).
    const withheldBlock = body.slice(body.indexOf('checkSlFloor(sql, row.winner_id)'), body.indexOf('#599/#635 deploy-gate'));
    expect(withheldBlock).not.toContain('opts.allowSubFloor');
  });

  test('--allow-sub-floor override flag is parsed and defaults false', () => {
    expect(src).toContain("case '--allow-sub-floor':");
    expect(src).toContain('opts.allowSubFloor = true;');
    expect(src).toContain('allowSubFloor: false,');
  });

  test('checkSlFloor reads the instrument_sl_floor view via a fresh winner read', () => {
    expect(src).toContain('instrument_sl_floor');
    expect(src).toContain("jsonb_typeof(w.parameters->'sl_ticks') = 'number'");
  });

  test('API enable route (live.ts) enforces the same fail-closed floor before INSERT', () => {
    const api = readFileSync(join(import.meta.dir, '..', '..', 'api', 'src', 'routes', 'live.ts'), 'utf8');
    const enableIdx = api.indexOf("/api/live/strategies/:winnerId/enable");
    const body = api.slice(enableIdx, enableIdx + 8000);
    expect(body).toContain('instrument_sl_floor');
    expect(body).toContain('422');
    // the floor check must sit BEFORE the INSERT INTO live_strategies
    const floorAt = body.indexOf('instrument_sl_floor');
    const insertAt = body.indexOf('INSERT INTO live_strategies');
    expect(insertAt).toBeGreaterThan(-1);
    expect(floorAt).toBeLessThan(insertAt);
  });
});

describe('floor math contract — migration computes GREATEST(4, ceil(2*(pess+1)))', () => {
  const mig = readFileSync(
    join(import.meta.dir, '..', 'migrate_2026-06-16_instrument_sl_floor.sql'),
    'utf8',
  );
  test('view derivation present', () => {
    expect(mig).toContain('CREATE OR REPLACE VIEW instrument_sl_floor');
    expect(mig).toContain('GREATEST(');
    expect(mig).toContain('CEIL(2.0 * (i.slippage_pessimistic_ticks + 1))::int');
    // fail-closed: NULL-pess instruments are excluded so consumers block on missing floor.
    expect(mig).toContain('WHERE i.slippage_pessimistic_ticks IS NOT NULL');
  });
});
