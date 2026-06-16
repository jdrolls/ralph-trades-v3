// refresh_bench_nonrth_promote.test.ts — #599 (EPIC #595 P2) promotion deploy-gate.
//
// A winner whose session-grid best_session is non-RTH must be HELD RTH-ONLY at
// promotion (its non-RTH session withheld pending P2 Gates A-E). The pure
// predicate isNonRthBestSession is the single source of truth for "is this seat
// running a non-RTH session?" used by the promotion path. GLOBEX (24/5, full
// overnight) is non-RTH; NULL / "RTH" (any case) are the safe RTH baseline.
import { describe, expect, test } from 'bun:test';
import {
  isNonRthBestSession,
  loadPassingSlippageRecords,
  resolveHeldRthOnly,
  slippageRecordKey,
} from '../refresh_bench.ts';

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

// Gate C (#635) — the held_rth_only promotion wiring now READS a slippage-record
// source. These exercise the pure held-decision predicate and the DB-path loader.
describe('#635 resolveHeldRthOnly — Gate-C slippage-record gating', () => {
  const W = '11111111-1111-1111-1111-111111111111';

  test('slippageRecordKey normalizes the session to upper-case', () => {
    expect(slippageRecordKey(W, 'overlap')).toBe(`${W}|OVERLAP`);
    expect(slippageRecordKey(W, ' ny_ext ')).toBe(`${W}|NY_EXT`);
    expect(slippageRecordKey(W, null)).toBe(`${W}|`);
  });

  test('RTH / null candidate is never held (not gated)', () => {
    for (const s of [null, undefined, 'RTH', 'rth']) {
      const r = resolveHeldRthOnly(s, W, new Set());
      expect(r.heldRthOnly).toBe(false);
      expect(r.slippageCleared).toBe(false);
    }
  });

  test('non-RTH candidate WITHOUT a passing record is HELD (fail-closed)', () => {
    const r = resolveHeldRthOnly('OVERLAP', W, new Set());
    expect(r.heldRthOnly).toBe(true);
    expect(r.slippageCleared).toBe(false);
  });

  test('non-RTH candidate WITH a passing record for its (winner, session) is cleared, not held', () => {
    const passing = new Set([slippageRecordKey(W, 'OVERLAP')]);
    const r = resolveHeldRthOnly('OVERLAP', W, passing);
    expect(r.heldRthOnly).toBe(false);
    expect(r.slippageCleared).toBe(true);
  });

  test('a passing record for a DIFFERENT session does not clear the candidate', () => {
    const passing = new Set([slippageRecordKey(W, 'NY_EXT')]);
    const r = resolveHeldRthOnly('OVERLAP', W, passing);
    expect(r.heldRthOnly).toBe(true);
    expect(r.slippageCleared).toBe(false);
  });

  test('a passing record for a DIFFERENT winner does not clear the candidate', () => {
    const other = '22222222-2222-2222-2222-222222222222';
    const passing = new Set([slippageRecordKey(other, 'OVERLAP')]);
    const r = resolveHeldRthOnly('OVERLAP', W, passing);
    expect(r.heldRthOnly).toBe(true);
  });
});

describe('#635 loadPassingSlippageRecords — DB-path loader', () => {
  const W = '11111111-1111-1111-1111-111111111111';

  test('builds the passing-record key set from DB rows', async () => {
    const fakeSql = (async () => [
      { winner_id: W, session_name: 'OVERLAP' },
      { winner_id: W, session_name: 'NY_EXT' },
      { winner_id: null, session_name: 'ASIA' }, // null winner skipped
    ]) as unknown as Parameters<typeof loadPassingSlippageRecords>[0];
    const set = await loadPassingSlippageRecords(fakeSql);
    expect(set.has(slippageRecordKey(W, 'OVERLAP'))).toBe(true);
    expect(set.has(slippageRecordKey(W, 'NY_EXT'))).toBe(true);
    expect(set.size).toBe(2); // null-winner row dropped
  });

  test('fail-SAFE to empty set when the table is unreadable (un-migrated DB)', async () => {
    const throwingSql = (async () => {
      throw new Error('relation "session_slippage_records" does not exist');
    }) as unknown as Parameters<typeof loadPassingSlippageRecords>[0];
    const set = await loadPassingSlippageRecords(throwingSql);
    expect(set.size).toBe(0); // every non-RTH candidate stays held (fail-closed)
  });
});
