import { describe, expect, test } from 'bun:test';
import {
  TERMINAL_ACCOUNT_STATUSES,
  classifyFirmCoverage,
  formatUncoveredHeldReason,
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
    ...overrides,
  };
}

describe('firm held-account bench coverage (#1431)', () => {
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

  test('distinguishes no active bench rows from covered held capacity', () => {
    expect(classifyFirmCoverage(coverage({ active_bench_rows: 0 }))).toBe('no_bench_rows');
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

  test('formats distinct coverage-gap reasons', () => {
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
