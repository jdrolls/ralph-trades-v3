// refresh_bench_nonrth_promote.test.ts — #599 (EPIC #595 P2) promotion deploy-gate.
//
// A winner whose session-grid best_session is non-RTH must be HELD RTH-ONLY at
// promotion (its non-RTH session withheld pending P2 Gates A-E). The pure
// predicate isNonRthBestSession is the single source of truth for "is this seat
// running a non-RTH session?" used by the promotion path. GLOBEX (24/5, full
// overnight) is non-RTH; NULL / "RTH" (any case) are the safe RTH baseline.
import { describe, expect, test } from 'bun:test';
import { isNonRthBestSession } from '../refresh_bench.ts';

describe('#599 isNonRthBestSession — promotion deploy-gate predicate', () => {
  test('NULL best_session is the RTH baseline (not gated)', () => {
    expect(isNonRthBestSession(null)).toBe(false);
    expect(isNonRthBestSession(undefined)).toBe(false);
  });

  test('empty/whitespace best_session is treated as RTH baseline (fail-safe to not-gated, executor defaults RTH)', () => {
    expect(isNonRthBestSession('')).toBe(false);
    expect(isNonRthBestSession('   ')).toBe(false);
  });

  test('"RTH" (any case) is the baseline (not gated)', () => {
    expect(isNonRthBestSession('RTH')).toBe(false);
    expect(isNonRthBestSession('rth')).toBe(false);
    expect(isNonRthBestSession(' Rth ')).toBe(false);
  });

  test('GLOBEX (24/5 full overnight) IS non-RTH and gated', () => {
    expect(isNonRthBestSession('GLOBEX')).toBe(true);
    expect(isNonRthBestSession('globex')).toBe(true);
  });

  test('OVERLAP / NY_EXT / LONDON / ASIA are non-RTH and gated', () => {
    for (const s of ['OVERLAP', 'NY_EXT', 'LONDON', 'ASIA']) {
      expect(isNonRthBestSession(s)).toBe(true);
      expect(isNonRthBestSession(s.toLowerCase())).toBe(true);
    }
  });

  test('an unknown session name is non-RTH (fail-closed — not the RTH baseline)', () => {
    expect(isNonRthBestSession('SOME_FUTURE_WINDOW')).toBe(true);
  });
});
