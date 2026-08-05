import { describe, expect, test } from 'bun:test';
import {
  NEVER_SEEDED_GRACE_HOURS,
  TERMINAL_ACCOUNT_STATUSES,
  benchCoverageOffenders,
  classifyFirmCoverage,
  formatCoverageGapMessage,
  formatUncoveredHeldReason,
  isNeverSeededOffender,
  loadFirmCoverage,
  uncoveredHeldFirms,
  type FirmCoverageRow,
} from '../refresh_bench.ts';

function coverage(overrides: Partial<FirmCoverageRow> = {}): FirmCoverageRow {
  return {
    firm: 'apex',
    configured: true,
    enabled: true,
    target_bench_size: 25,
    held_accounts: 1,
    active_bench_rows: 1,
    ever_bench_rows: 1,
    held_account_age_hours: 1,
    ...overrides,
  };
}

describe('firm held-account bench coverage (#1431/#1441)', () => {
  test('fails held firms that are disabled, unconfigured, or zero-target', () => {
    expect(classifyFirmCoverage(coverage({ firm: 'lucid', enabled: false, target_bench_size: 0 }))).toBe('uncovered_held');
    expect(classifyFirmCoverage(coverage({ firm: 'blusky', configured: false, enabled: false, target_bench_size: 0 }))).toBe('uncovered_held');
    expect(classifyFirmCoverage(coverage({ firm: 'zero-target', target_bench_size: 0 }))).toBe('uncovered_held');
  });

  test('does not flag idle disabled, unconfigured, or zero-target firms', () => {
    expect(classifyFirmCoverage(coverage({ enabled: false, target_bench_size: 0, held_accounts: 0 }))).toBe('idle');
    expect(classifyFirmCoverage(coverage({ configured: false, enabled: false, target_bench_size: 0, held_accounts: 0 }))).toBe('idle');
    expect(classifyFirmCoverage(coverage({ target_bench_size: 0, held_accounts: 0 }))).toBe('idle');
  });

  test('distinguishes decayed and never-seeded zero active benches from covered capacity', () => {
    expect(classifyFirmCoverage(coverage({ active_bench_rows: 0, ever_bench_rows: 40 }))).toBe('bench_decayed');
    expect(classifyFirmCoverage(coverage({ active_bench_rows: 0, ever_bench_rows: 0 }))).toBe('never_seeded');
    expect(classifyFirmCoverage(coverage({ active_bench_rows: 12 }))).toBe('ok');
  });

  test('returns only sorted uncovered held firms from a mixed fleet', () => {
    const offenders = uncoveredHeldFirms([
      coverage({ firm: 'apex', active_bench_rows: 2 }),
      coverage({ firm: 'bulenox', active_bench_rows: 2 }),
      coverage({ firm: 'tradeify', active_bench_rows: 2 }),
      coverage({ firm: 'goat', held_accounts: 0 }),
      coverage({ firm: 'lucid', enabled: false, target_bench_size: 0 }),
      coverage({ firm: 'mffu', enabled: false, target_bench_size: 0, held_accounts: 0 }),
      coverage({ firm: 'blusky', configured: false, enabled: false, target_bench_size: 0 }),
    ]);

    expect(offenders.map((row) => row.firm)).toEqual(['blusky', 'lucid']);
  });

  test('does not page a never-seeded firm until its grace expires', () => {
    expect(isNeverSeededOffender(coverage({ active_bench_rows: 0, ever_bench_rows: 0, held_account_age_hours: 1 }))).toBe(false);
    expect(isNeverSeededOffender(coverage({ active_bench_rows: 0, ever_bench_rows: 0, held_account_age_hours: NEVER_SEEDED_GRACE_HOURS }))).toBe(true);
    expect(isNeverSeededOffender(coverage({ active_bench_rows: 0, ever_bench_rows: 0, held_account_age_hours: 100 }))).toBe(true);
    expect(isNeverSeededOffender(coverage({ active_bench_rows: 0, ever_bench_rows: 0, held_account_age_hours: null }))).toBe(true);
  });

  test('returns every paging coverage gap, sorted, but excludes clean and within-grace firms', () => {
    const offenders = benchCoverageOffenders([
      coverage({ firm: 'clean', active_bench_rows: 1 }),
      coverage({ firm: 'idle', held_accounts: 0, active_bench_rows: 0, ever_bench_rows: 0 }),
      coverage({ firm: 'within-grace', active_bench_rows: 0, ever_bench_rows: 0, held_account_age_hours: 1 }),
      coverage({ firm: 'decayed', active_bench_rows: 0, ever_bench_rows: 4 }),
      coverage({ firm: 'never-seeded-old', active_bench_rows: 0, ever_bench_rows: 0, held_account_age_hours: 48 }),
      coverage({ firm: 'uncovered', enabled: false, target_bench_size: 0 }),
    ]);

    expect(offenders.map((row) => row.firm)).toEqual(['decayed', 'never-seeded-old', 'uncovered']);
  });

  test('formats distinct coverage-gap reasons and rejects clean firms', () => {
    expect(formatCoverageGapMessage(coverage({ configured: false, enabled: false }))).toContain('UNCOVERED HELD FIRM');
    expect(formatCoverageGapMessage(coverage({ active_bench_rows: 0, ever_bench_rows: 40 }))).toContain('BENCH DECAYED TO ZERO');
    expect(formatCoverageGapMessage(coverage({ active_bench_rows: 0, ever_bench_rows: 0, held_account_age_hours: 48 }))).toContain('FIRM NEVER SEEDED');
    expect(() => formatCoverageGapMessage(coverage())).toThrow();
  });

  test('formats distinct uncovered-held reasons', () => {
    expect(formatUncoveredHeldReason(coverage({ configured: false, enabled: false }))).toBe('no forward_test_config row');
    expect(formatUncoveredHeldReason(coverage({ enabled: false, target_bench_size: 0 }))).toBe('forward_test_config.enabled = false');
    expect(formatUncoveredHeldReason(coverage({ target_bench_size: 0 }))).toBe('target_bench_size = 0');
  });

  test('keeps only blown and closed terminal so future statuses default to held', () => {
    expect([...TERMINAL_ACCOUNT_STATUSES].sort()).toEqual(['blown', 'closed']);
    for (const status of ['eval', 'eval_passed', 'pa_pending', 'pa_active', 'funded', 'payout_received']) {
      expect(TERMINAL_ACCOUNT_STATUSES).not.toContain(status);
    }
  });

  test('exports the database loader behind the pure classifier seam', () => {
    expect(typeof loadFirmCoverage).toBe('function');
  });
});
