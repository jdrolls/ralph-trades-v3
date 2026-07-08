/**
 * Tests for `computeSelectionReason` and the `/api/forward-test/bench`
 * `verification_pin` + `selection_reason` fields (issue #961).
 *
 * Two layers:
 *   1. Unit tests — `computeSelectionReason` is a pure exported function.
 *      Each precedence branch is tested in isolation with plain object
 *      inputs (no DB mock needed), varying ONLY the field that triggers
 *      that branch while siblings are held at values that would NOT
 *      trigger an earlier or later branch.
 *   2. One integration-style smoke test — mirrors the DB-mocking pattern in
 *      `forward-test-provisional.test.ts` — proving the live route actually
 *      returns `verification_pin` and `selection_reason` on each row.
 *
 * Run: `bun test api/src/routes/__tests__/forward-test-selection-reason.test.ts`
 *      (from repo root, OR `bun test` inside api/)
 *
 * Does NOT require a live database. Does NOT mutate state.
 */

import { describe, expect, test, mock, beforeAll } from 'bun:test';
import { computeSelectionReason, type BenchRowForReason } from '../forward-test';

// A fully "neutral" baseline row: testing status, no retire reason, not
// pinned, no execution_status, has some fills, not zero. Each branch test
// below overrides only the field(s) needed to trigger that branch, keeping
// everything else at a value that would NOT satisfy an earlier branch.
function baseRow(overrides: Partial<BenchRowForReason> = {}): BenchRowForReason {
  return {
    status: 'testing',
    retire_reason: null,
    verification_pin: false,
    execution_status: null,
    matched_trades: 5,
    t0_count: 3,
    ...overrides,
  };
}

describe('computeSelectionReason — precedence branches', () => {
  test('branch 1a: status=retired with a retire_reason', () => {
    const reason = computeSelectionReason(
      baseRow({ status: 'retired', retire_reason: 'decay' })
    );
    expect(reason).toBe('Retired: decay');
  });

  test('branch 1a: status=retired with NO retire_reason falls back to placeholder', () => {
    const reason = computeSelectionReason(
      baseRow({ status: 'retired', retire_reason: null })
    );
    expect(reason).toBe('Retired: reason not recorded');
  });

  test('branch 1b: status=failed with a retire_reason uses "Failed:" not "Retired:"', () => {
    const reason = computeSelectionReason(
      baseRow({ status: 'failed', retire_reason: 'timeout' })
    );
    expect(reason).toBe('Failed: timeout');
  });

  test('branch 1c: status=re_evaluate with a retire_reason uses "Re-evaluation:"', () => {
    const reason = computeSelectionReason(
      baseRow({ status: 're_evaluate', retire_reason: 'quarantine' })
    );
    expect(reason).toBe('Re-evaluation: quarantine');
  });

  test('branch 2: verification_pin=true wins over execution_status/matched_trades', () => {
    const reason = computeSelectionReason(
      baseRow({
        status: 'testing',
        verification_pin: true,
        execution_status: null,
        matched_trades: 0,
      })
    );
    expect(reason).toBe('Pinned verification cohort seat — protected from rotation');
  });

  test('branch 3: execution_status=execution_verified (not pinned, not terminal)', () => {
    const reason = computeSelectionReason(
      baseRow({
        status: 'testing',
        verification_pin: false,
        execution_status: 'execution_verified',
      })
    );
    expect(reason).toBe('Execution-verified — retained as proven coverage for its category');
  });

  test('branch 4a: execution_status=exec_failed reports the specific status', () => {
    const reason = computeSelectionReason(
      baseRow({ status: 'testing', execution_status: 'exec_failed' })
    );
    expect(reason).toBe('Execution issue detected (exec_failed) — under investigation');
  });

  test('branch 4b: execution_status=quarantined reports the specific status', () => {
    const reason = computeSelectionReason(
      baseRow({ status: 'testing', execution_status: 'quarantined' })
    );
    expect(reason).toBe('Execution issue detected (quarantined) — under investigation');
  });

  test('branch 5: matched_trades=0 (and null execution_status) → awaiting first fill', () => {
    const reason = computeSelectionReason(
      baseRow({ status: 'testing', execution_status: null, matched_trades: 0 })
    );
    expect(reason).toBe('Awaiting first fill evidence');
  });

  test('branch 5: matched_trades=null is treated the same as 0', () => {
    const reason = computeSelectionReason(
      baseRow({ status: 'testing', execution_status: null, matched_trades: null })
    );
    expect(reason).toBe('Awaiting first fill evidence');
  });

  test('branch 6 (default): has fills, not verified/failed/pinned/terminal', () => {
    const reason = computeSelectionReason(
      baseRow({
        status: 'testing',
        verification_pin: false,
        execution_status: null,
        matched_trades: 12,
      })
    );
    expect(reason).toBe('Accumulating execution evidence toward verification');
  });
});

// ─── Integration-style smoke test ──────────────────────────────────────────
// Mirrors the mocking pattern in forward-test-provisional.test.ts: stub the
// `sql` tagged-template export of `../db` before importing the route, so the
// handler runs against known fixture rows with no live database.

type FixtureRow = Record<string, unknown>;

const fixtureBenchRows: FixtureRow[] = [
  {
    bench_row_id: 2001,
    winner_id: 'aa11bb22-cc33-dd44-ee55-ff6677889900',
    firm: 'apex',
    sim_account_id: 3,
    status: 'testing',
    forward_score_pa: null,
    forward_score_eval: null,
    graduated_pa_at: null,
    graduated_eval_at: null,
    sim_trade_count: 4,
    sim_session_count: 3,
    sim_eligible_session_count: 3,
    last_fill_at: '2026-07-01T00:00:00.000Z',
    quarantine_events: 0,
    dll_breaches: 0,
    enrolled_at: '2026-06-20T00:00:00.000Z',
    retired_at: null,
    retire_reason: null,
    verification_pin: false,
    days_on_bench: 18,
    winner_name: 'Golden Eagle-9f2a',
    instrument_id: 'ES.v.0',
    strategy_type_id: 'trend_mtf',
    sim_account_name: 'SimRalph-3',
    execution_status: 'execution_verified',
    matched_trades: 14,
    t0_count: 6,
  },
];

function makeSqlStub() {
  const stub = ((strings: TemplateStringsArray, ..._vals: unknown[]) => {
    const joined = strings.join(' ');
    if (joined.includes('bench_row_id') && joined.includes('FROM forward_test_bench')) {
      return Promise.resolve(fixtureBenchRows);
    }
    return Promise.resolve([]);
  }) as any;
  return stub;
}

import { resolve as pathResolve } from 'node:path';
const dbAbsPath = pathResolve(import.meta.dir, '..', '..', 'db.ts');
mock.module('../db', () => ({ sql: makeSqlStub() }));
mock.module(dbAbsPath, () => ({ sql: makeSqlStub() }));
mock.module(dbAbsPath.replace(/\.ts$/, ''), () => ({ sql: makeSqlStub() }));

let router: any;
beforeAll(async () => {
  const mod = await import('../forward-test');
  router = mod.default;
});

describe('GET /api/forward-test/bench — verification_pin + selection_reason (smoke)', () => {
  test('every row carries verification_pin and a non-empty selection_reason', async () => {
    const res = await router.request('/api/forward-test/bench?firm=apex');
    expect(res.status).toBe(200);
    const body = await res.json();
    expect(Array.isArray(body)).toBe(true);
    expect(body.length).toBe(1);
    for (const row of body) {
      expect('verification_pin' in row).toBe(true);
      expect(typeof row.selection_reason).toBe('string');
      expect(row.selection_reason.length).toBeGreaterThan(0);
    }
    // This fixture row is execution_verified → assert the specific reason too.
    expect(body[0].selection_reason).toBe(
      'Execution-verified — retained as proven coverage for its category'
    );
  });
});
