/**
 * refresh_bench_over_capacity.test.ts — pure planner coverage for issue #1223.
 * No postgres is required here; DB integration belongs in the docker harness.
 */

import { describe, expect, test } from 'bun:test';
import {
  MASS_DISABLE_THRESHOLD,
  planOverCapacityDrain,
  type DrainCandidate,
} from '../refresh_bench.ts';

const candidate = (id: number, firm = 'alpha', overrides: Partial<DrainCandidate> = {}): DrainCandidate => ({
  bench_row_id: id, firm, winner_id: `00000000-0000-0000-0000-${String(id).padStart(12, '0')}`,
  sim_account_id: id, verification_pin: false, execution_verified: false,
  matched_trades: id, open_position: false, enrolled_at: '2026-01-01T00:00:00Z', ...overrides,
});
const cfg = (firm: string, target_bench_size: number, enabled = true) => ({ firm, target_bench_size, enabled });
const ids = (plan: ReturnType<typeof planOverCapacityDrain>) => plan.retire.map((row) => row.bench_row_id);

describe('Issue #1223: planOverCapacityDrain', () => {
  test('drains to target lowest-evidence-first', () => {
    const plan = planOverCapacityDrain([cfg('alpha', 2)], [{ firm: 'alpha', active_total: 5 }], [
      candidate(1, 'alpha', { matched_trades: 9 }), candidate(2, 'alpha', { matched_trades: 1 }),
      candidate(3, 'alpha', { matched_trades: 4 }),
    ], { wipeBench: true });
    expect(ids(plan)).toEqual([2, 3, 1]);
    expect(plan.perFirm[0]).toMatchObject({ excess: 3, planned: 3, shortfall: 0 });
  });

  test('occupancy includes graduated rows while retiring only testing candidates', () => {
    const plan = planOverCapacityDrain([cfg('alpha', 8)], [{ firm: 'alpha', active_total: 14 }],
      Array.from({ length: 8 }, (_, i) => candidate(i + 1)), { wipeBench: true });
    expect(ids(plan)).toHaveLength(6);
    expect(plan.perFirm[0]).toMatchObject({ active_total: 14, excess: 6 });
  });

  test('disabled firms drain eligible verified seats too, ranked last', () => {
    const plan = planOverCapacityDrain([cfg('off', 99, false)], [{ firm: 'off', active_total: 3 }], [
      candidate(1, 'off', { execution_verified: true, matched_trades: 0 }),
      candidate(2, 'off', { matched_trades: 8 }), candidate(3, 'off', { matched_trades: 1 }),
    ], { wipeBench: true });
    expect(ids(plan)).toEqual([3, 2, 1]);
  });

  test('enabled firms protect execution-verified seats and report shortfall', () => {
    const plan = planOverCapacityDrain([cfg('alpha', 0)], [{ firm: 'alpha', active_total: 2 }], [
      candidate(1), candidate(2, 'alpha', { execution_verified: true }),
    ], { wipeBench: true });
    expect(ids(plan)).toEqual([1]);
    expect(plan.perFirm[0].shortfall).toBe(1);
    expect(plan.notes.join(' ')).toContain('short 1 retirable');
  });

  test('pins and open positions are protected and contribute to shortfall', () => {
    const plan = planOverCapacityDrain([cfg('alpha', 0)], [{ firm: 'alpha', active_total: 3 }], [
      candidate(1), candidate(2, 'alpha', { verification_pin: true }), candidate(3, 'alpha', { open_position: true }),
    ], { wipeBench: true });
    expect(ids(plan)).toEqual([1]);
    expect(plan.perFirm[0].shortfall).toBe(2);
  });

  test('global cap defers overflow unless wipeBench is explicit', () => {
    const rows = Array.from({ length: 25 }, (_, i) => candidate(i + 1, i < 13 ? 'a' : 'b'));
    const configs = [cfg('a', 0), cfg('b', 0)];
    const occupancy = [{ firm: 'a', active_total: 13 }, { firm: 'b', active_total: 12 }];
    const capped = planOverCapacityDrain(configs, occupancy, rows, { wipeBench: false });
    const wiped = planOverCapacityDrain(configs, occupancy, rows, { wipeBench: true });
    expect(ids(capped)).toHaveLength(MASS_DISABLE_THRESHOLD);
    expect(ids(wiped)).toHaveLength(25);
    expect(capped.perFirm.reduce((sum, row) => sum + row.deferred, 0)).toBe(15);
  });

  test('firms without configuration are skipped with a note', () => {
    const plan = planOverCapacityDrain([], [{ firm: 'unknown', active_total: 1 }], [candidate(1, 'unknown')], { wipeBench: true });
    expect(ids(plan)).toEqual([]);
    expect(plan.notes).toEqual(['over_capacity: firm unknown has bench rows but no forward_test_config row; skipped']);
  });

  test('uses deterministic newest-enrollment then bench-row-id tie breaks', () => {
    const plan = planOverCapacityDrain([cfg('alpha', 0)], [{ firm: 'alpha', active_total: 3 }], [
      candidate(9, 'alpha', { matched_trades: 1, enrolled_at: '2026-01-01T00:00:00Z' }),
      candidate(3, 'alpha', { matched_trades: 1, enrolled_at: '2026-02-01T00:00:00Z' }),
      candidate(2, 'alpha', { matched_trades: 1, enrolled_at: '2026-02-01T00:00:00Z' }),
    ], { wipeBench: true });
    expect(ids(plan)).toEqual([2, 3, 9]);
  });

  test('at-or-under-target firms produce no plan or note', () => {
    const plan = planOverCapacityDrain([cfg('alpha', 3)], [{ firm: 'alpha', active_total: 3 }], [candidate(1)], { wipeBench: false });
    expect(ids(plan)).toEqual([]);
    expect(plan.notes).toEqual([]);
    expect(plan.perFirm[0]).toMatchObject({ excess: 0, planned: 0, deferred: 0, shortfall: 0 });
  });
});
