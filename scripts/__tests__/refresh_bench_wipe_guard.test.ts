/**
 * refresh_bench_wipe_guard.test.ts — Pure unit tests for the issue #375
 * source-side mass-disable guard.
 *
 * These tests DO NOT require a postgres fixture; they exercise the exported
 * assertDisableCountWithinThreshold function + MASS_DISABLE_THRESHOLD constant
 * with in-memory inputs. Run:
 *
 *   bun test scripts/__tests__/refresh_bench_wipe_guard.test.ts
 *
 * Issue #375 acceptance covered here:
 *   * <= threshold rows disabled without --wipe-bench is allowed (no throw)
 *   * > threshold rows disabled without --wipe-bench ABORTS (throws), so the
 *     caller never runs the UPDATE — refresh_bench can never silently mass-disable
 *     like the 2026-05-25 13:34 UTC event (48 rows, ~24h zero coverage).
 *   * > threshold rows WITH --wipe-bench is allowed (explicit operator opt-in).
 *   * exactly threshold is allowed; threshold+1 is the first refusal.
 *
 * The DB-backed integration of disableBenchLiveStrategies() (scoping by
 * role='bench' AND sim_account_id IN (...), gotcha #83 open-position exclusion)
 * lives in the docker-postgres harness refresh_bench.test.ts — out of scope here.
 */

import { describe, expect, test } from 'bun:test';
import {
  assertDisableCountWithinThreshold,
  MASS_DISABLE_THRESHOLD,
  MassDisableGuardError,
  RealAccountLinkError,
  freshSummary,
  pushRowError,
} from '../refresh_bench.ts';

const OFF = { wipeBench: false };
const ON = { wipeBench: true };

describe('Issue #375: assertDisableCountWithinThreshold', () => {
  test('threshold is 10 (documented blast radius)', () => {
    expect(MASS_DISABLE_THRESHOLD).toBe(10);
  });

  test('zero rows is always allowed', () => {
    expect(() => assertDisableCountWithinThreshold(0, OFF)).not.toThrow();
  });

  test('count below threshold is allowed without --wipe-bench', () => {
    expect(() => assertDisableCountWithinThreshold(5, OFF)).not.toThrow();
  });

  test('count exactly at threshold is allowed without --wipe-bench', () => {
    expect(() => assertDisableCountWithinThreshold(MASS_DISABLE_THRESHOLD, OFF)).not.toThrow();
  });

  test('threshold + 1 is the first refusal without --wipe-bench', () => {
    expect(() => assertDisableCountWithinThreshold(MASS_DISABLE_THRESHOLD + 1, OFF)).toThrow();
  });

  test('the 2026-05-25 event size (48) ABORTS without --wipe-bench', () => {
    expect(() => assertDisableCountWithinThreshold(48, OFF)).toThrow(/refusing to disable 48/);
  });

  test('over-threshold counts are allowed WITH --wipe-bench (explicit opt-in)', () => {
    expect(() => assertDisableCountWithinThreshold(48, ON)).not.toThrow();
    expect(() => assertDisableCountWithinThreshold(1000, ON)).not.toThrow();
  });

  test('a custom threshold argument is honored', () => {
    expect(() => assertDisableCountWithinThreshold(3, OFF, 2)).toThrow();
    expect(() => assertDisableCountWithinThreshold(2, OFF, 2)).not.toThrow();
  });

  test('the thrown error carries the requested count and threshold for diagnostics', () => {
    try {
      assertDisableCountWithinThreshold(48, OFF);
      throw new Error('expected guard to throw');
    } catch (e) {
      const err = e as Error & { requestedCount?: number; threshold?: number };
      expect(err.name).toBe('MassDisableGuardError');
      expect(err.requestedCount).toBe(48);
      expect(err.threshold).toBe(MASS_DISABLE_THRESHOLD);
      expect(err.message).toContain('--wipe-bench');
    }
  });
});

describe('Issue #1099: safety guard refusal classification', () => {
  const summary = () => freshSummary({ command: 'full', dryRun: true });

  test('MassDisableGuardError is a guard refusal, not a systemic or row error', () => {
    const s = summary();
    pushRowError(s, 'retire(edge_rejected_post_verify)', new MassDisableGuardError(31, 10));
    expect(s.guardRefusals).toHaveLength(1);
    expect(s.errors).toHaveLength(0);
    expect(s.rowErrors).toHaveLength(0);
  });

  test('RealAccountLinkError is a guard refusal, not a systemic or row error', () => {
    const s = summary();
    pushRowError(s, 'retire(edge_rejected_post_verify)', new RealAccountLinkError(407));
    expect(s.guardRefusals).toHaveLength(1);
    expect(s.errors).toHaveLength(0);
    expect(s.rowErrors).toHaveLength(0);
  });

  test('ordinary errors remain non-fatal row errors', () => {
    const s = summary();
    pushRowError(s, 'retire(edge_rejected_post_verify)', new Error('ordinary failure'));
    expect(s.guardRefusals).toHaveLength(0);
    expect(s.errors).toHaveLength(0);
    expect(s.rowErrors).toEqual(['retire(edge_rejected_post_verify): ordinary failure']);
  });
});
