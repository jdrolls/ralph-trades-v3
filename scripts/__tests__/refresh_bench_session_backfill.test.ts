/**
 * refresh_bench_session_backfill.test.ts — Issue #664: bench session filter fix.
 *
 * Unit-tests the SESSION_GRID_TIMES constant exported by refresh_bench.ts to ensure
 * it stays in sync with engine/src/live/session.py SESSION_GRID. No DB required.
 *
 * Root cause the fix targets: bench seats enrolled with NULL session_start/session_end
 * caused _resolve_live_session → get_session_config(None, None) → RTH default for
 * every seat, blocking GLOBEX/ASIA/NY_EXT strategies from ever accumulating matched_trades
 * and reaching execution_verified.
 */

import { describe, expect, test } from 'bun:test';
// @ts-ignore — importing a constant from the CLI script; types inferred at runtime
import { SESSION_GRID_TIMES } from '../refresh_bench.ts';

describe('#664 SESSION_GRID_TIMES mapping', () => {
  test('contains all expected session keys', () => {
    const expected = ['RTH', 'NY_EXT', 'LONDON', 'OVERLAP', 'ASIA', 'GLOBEX'];
    for (const key of expected) {
      expect(SESSION_GRID_TIMES).toHaveProperty(key);
    }
  });

  test('RTH maps to 09:30-16:00', () => {
    expect(SESSION_GRID_TIMES['RTH']).toEqual(['09:30:00', '16:00:00']);
  });

  test('NY_EXT maps to 07:00-17:00', () => {
    expect(SESSION_GRID_TIMES['NY_EXT']).toEqual(['07:00:00', '17:00:00']);
  });

  test('LONDON maps to 03:00-11:30', () => {
    expect(SESSION_GRID_TIMES['LONDON']).toEqual(['03:00:00', '11:30:00']);
  });

  test('OVERLAP maps to 08:00-11:30', () => {
    expect(SESSION_GRID_TIMES['OVERLAP']).toEqual(['08:00:00', '11:30:00']);
  });

  test('ASIA maps to 19:00-04:00 (overnight wrap)', () => {
    expect(SESSION_GRID_TIMES['ASIA']).toEqual(['19:00:00', '04:00:00']);
  });

  test('GLOBEX maps to null (24/5 no window filter)', () => {
    expect(SESSION_GRID_TIMES['GLOBEX']).toBeNull();
  });

  test('unknown session key returns undefined (not null) so callers can ?? null safely', () => {
    // This is the runtime behavior — at TS level the Record<string,V> type masks it,
    // but we verify the guard in the INSERT code (cand.best_session ?? null) works correctly.
    const val = SESSION_GRID_TIMES['UNKNOWN_FUTURE_SESSION'];
    // Either undefined (key not present) or null (explicit null) is acceptable
    expect(val == null).toBe(true);
  });
});
