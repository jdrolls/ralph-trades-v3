/**
 * refresh_bench_sl_floor.test.ts — Issue #653 (Component 1): per-instrument minimum
 * stop-loss floor risk diagnostics.
 *
 * Pure unit tests (no postgres fixture) for the model-floor risk decision seam plus
 * deterministic promotion-stub proof that the risk is diagnostic, not a veto:
 *   * slFloorVerdict — `ok:false` identifies unknown/sl-unknown/sub-floor broker risk.
 *   * Wiring: every enrollment path retains a fresh check; promote proceeds through
 *     promote_live_strategy for both sub-floor and unknown-floor evidence.
 *   * Floor math contract: the migration computes GREATEST(4, ceil(2*(pess+1))).
 *
 *   bun test scripts/__tests__/refresh_bench_sl_floor.test.ts
 */

import { describe, expect, spyOn, test } from 'bun:test';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import {
  freshSummary,
  promoteVerifiedBenchRows,
  slFloorVerdict,
  tryEnrollOne,
  type Candidate,
} from '../refresh_bench.ts';

describe('slFloorVerdict — conservative model-floor risk predicate', () => {
  test('in-floor (sl >= floor) passes', () => {
    expect(slFloorVerdict(6, 6)).toEqual({ ok: true });
    expect(slFloorVerdict(10, 8)).toEqual({ ok: true });
  });

  test('sub-floor (sl < floor) reports sub_sl_floor risk', () => {
    // RTY 5-tick vs floor 10, YM 5-tick vs floor 8 — the named #653 offenders.
    expect(slFloorVerdict(5, 10)).toEqual({ ok: false, reason: 'sub_sl_floor' });
    expect(slFloorVerdict(5, 8)).toEqual({ ok: false, reason: 'sub_sl_floor' });
    expect(slFloorVerdict(0, 4)).toEqual({ ok: false, reason: 'sub_sl_floor' });
  });

  test('boundary: sl == floor passes, sl == floor-1 reports risk (off-by-one witness)', () => {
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

  test('unknown floor reports sl_floor_unknown risk', () => {
    expect(slFloorVerdict(20, null)).toEqual({ ok: false, reason: 'sl_floor_unknown' });
    expect(slFloorVerdict(20, NaN)).toEqual({ ok: false, reason: 'sl_floor_unknown' });
  });

  test('non-number sl_ticks reports sl_ticks_unknown risk (floor known)', () => {
    expect(slFloorVerdict(null, 10)).toEqual({ ok: false, reason: 'sl_ticks_unknown' });
    expect(slFloorVerdict(NaN, 10)).toEqual({ ok: false, reason: 'sl_ticks_unknown' });
  });

  test('floor-unknown takes precedence over sl-unknown (both missing -> floor reason)', () => {
    expect(slFloorVerdict(null, null)).toEqual({ ok: false, reason: 'sl_floor_unknown' });
  });
});

describe('wiring — model-floor evidence is diagnostic, not an activation veto', () => {
  const src = readFileSync(join(import.meta.dir, '..', 'refresh_bench.ts'), 'utf8');
  type Opts = Parameters<typeof freshSummary>[0];
  const opts = {
    command: 'promote', firm: null, dryRun: false, wipeBench: false, json: false,
  } as unknown as Opts;

  function promotionSql(
    slTicks: number | null,
    floor: number | null,
    promotion: { promoted: boolean; reason: string } = { promoted: true, reason: 'promoted' },
    dryRunBlockReason: string | null = null,
  ): Parameters<typeof promoteVerifiedBenchRows>[0] {
    return (async (parts: TemplateStringsArray) => {
      const query = parts.join(' ');
      if (query.includes('session_slippage_records')) return [];
      if (query.includes('FROM live_strategies ls') && query.includes("ls.execution_status = 'execution_verified'")) {
        return [{ id: 700, winner_id: '11111111-1111-1111-1111-111111111111', instrument_id: 'RTY.v.0', strategy_type_id: 'orb', best_session: 'RTH' }];
      }
      if (query.includes('LEFT JOIN instrument_sl_floor')) return [{ sl_ticks: slTicks, floor }];
      if (query.includes('promotion_cap_block_reason')) return [{ reason: dryRunBlockReason }];
      if (query.includes('promote_live_strategy')) return [{ id: 700, ...promotion }];
      throw new Error(`unexpected promotion query: ${query}`);
    }) as unknown as Parameters<typeof promoteVerifiedBenchRows>[0];
  }

  function enrollmentCandidate(): Candidate {
    return {
      winner_id: '11111111-1111-1111-1111-111111111111',
      firm: 'apex',
      phase: 'eval',
      backtest_expectancy_per_trade: 5,
      backtest_pa_score_at_enrollment: 0.9,
      backtest_eval_score_at_enrollment: 0.9,
      backtest_training_end_date: '2026-04-01',
      expected_weekly_trades: 10,
      instrument_id: 'RTY.v.0',
      strategy_type_id: 'orb',
      score: 100,
    };
  }

  /**
   * A deterministic postgres-tag mock that drives the actual tryEnrollOne happy
   * path, including its two-ledger transaction. This proves the JSON result that
   * callers receive, rather than inferring behavior from source text.
   */
  function enrollmentSql(
    slTicks: number | null,
    floor: number | null,
    instrumentActive = true,
  ): Parameters<typeof tryEnrollOne>[0] {
    const sql = (async (parts: TemplateStringsArray) => {
      const query = parts.join(' ');
      if (query.includes('LEFT JOIN instrument_sl_floor')) return [{ sl_ticks: slTicks, floor }];
      if (query.includes('FROM archetype_catalog_targets')) return [{ current_lanes: null }];
      if (query.includes('SELECT w.instrument_id') && query.includes('FROM winners w')) {
        return [{ instrument_id: 'RTY.v.0', strategy_type_id: 'orb', contract_size: 1, sl_ticks: slTicks }];
      }
      if (query.includes('SELECT r.backtest_end')) return [{ backtest_end: new Date('2026-01-01T00:00:00.000Z') }];
      if (query.includes('FROM instrument_roll_calendar')) return [];
      if (query.includes('SELECT active FROM instruments')) return [{ active: instrumentActive }];
      if (query.includes("pfa.status = 'blown'")) return [{ exists: false }];
      if (query.includes("pfa.status IN ('pa_active','funded')")) return [{ exists: false }];
      if (query.includes('SELECT id FROM sim_accounts')) return [{ id: 700 }];
      if (query.includes('FROM pg_proc')) return [{ present: false }];
      if (query.includes('assignment_ineligible_reason')) return [];
      if (query.includes('INSERT INTO forward_test_bench')) return [{ id: 900 }];
      if (query.includes('INSERT INTO live_strategies')) return [{ id: 901 }];
      if (query.includes("role = 'live'\n      FOR UPDATE")) return [];
      if (query.includes('SELECT EXISTS')) return [{ exists: false }];
      throw new Error(`unexpected enrollment query: ${query}`);
    }) as unknown as Parameters<typeof tryEnrollOne>[0] & {
      begin: (callback: (tx: Parameters<typeof tryEnrollOne>[0]) => Promise<unknown>) => Promise<unknown>;
    };
    sql.begin = async (callback) => callback(sql);
    return sql;
  }

  test.each([
    ['sub-floor', 5, 10, { reason: 'sub_sl_floor', sl_ticks: 5, floor: 10 }],
    ['unknown floor', 5, null, { reason: 'sl_floor_unknown', sl_ticks: 5, floor: null }],
  ])('tryEnrollOne enrolls for %s and carries structured model-floor evidence', async (_case, slTicks, floor, diagnostic) => {
    const warn = spyOn(console, 'warn').mockImplementation(() => {});
    try {
      const result = await tryEnrollOne(enrollmentSql(slTicks, floor), opts, enrollmentCandidate(), 'apex', 'eval');
      const expected = {
        firm: 'apex',
        phase: 'eval',
        winner_id: '11111111-1111-1111-1111-111111111111',
        sim_account_id: 700,
        bench_row_id: 900,
        status: 'enrolled',
        model_floor_risk: diagnostic,
      };
      expect(result).toEqual(expected);
      // `RefreshSummary.enrollments` is JSON-serialized for CLI/learning consumers.
      expect(JSON.parse(JSON.stringify(result))).toEqual(expected);
      expect(warn).toHaveBeenCalledWith(expect.stringContaining(
        'WARNING model-floor risk (candidate evaluation before remaining enrollment gates):',
      ));
    } finally {
      warn.mockRestore();
    }
  });

  test('tryEnrollOne warns during candidate evaluation but omits risk from an unrelated-gate skip result', async () => {
    const warn = spyOn(console, 'warn').mockImplementation(() => {});
    try {
      const result = await tryEnrollOne(enrollmentSql(5, 10, false), opts, enrollmentCandidate(), 'apex', 'eval');
      expect(result).toEqual({
        firm: 'apex',
        phase: 'eval',
        winner_id: '11111111-1111-1111-1111-111111111111',
        sim_account_id: -1,
        bench_row_id: -1,
        status: 'skipped',
        reason: 'instrument_inactive',
      });
      expect(result).not.toHaveProperty('model_floor_risk');
      expect(warn).toHaveBeenCalledWith(expect.stringContaining(
        'candidate evaluation before remaining enrollment gates',
      ));
      expect(warn).toHaveBeenCalledWith(expect.stringContaining(
        'may still be skipped by configured stop/quantity/session or other readiness gates',
      ));
    } finally {
      warn.mockRestore();
    }
  });

  test.each([
    ['sub-floor', 5, 10, 'sub_sl_floor'],
    ['unknown floor', 5, null, 'sl_floor_unknown'],
  ])('promotion proceeds for %s while retaining measured risk in warning and summary', async (_case, slTicks, floor, risk) => {
    const warn = spyOn(console, 'warn').mockImplementation(() => {});
    try {
      const summary = freshSummary(opts);
      await promoteVerifiedBenchRows(promotionSql(slTicks, floor), opts, summary);

      expect(summary.promotions).toEqual([{
        live_strategy_id: 700,
        winner_id: '11111111-1111-1111-1111-111111111111',
        promoted: true,
        reason: `promoted; WARNING model_floor_risk=${risk}(sl_ticks=${slTicks} floor=${floor ?? 'UNKNOWN'})`,
      }]);
      expect(warn).toHaveBeenCalledWith(expect.stringContaining(
        'WARNING model-floor risk (candidate evaluation before dry-run/guarded promotion decision)',
      ));
      expect(warn).toHaveBeenCalledWith(expect.stringContaining('live_strategy_id=700'));
      expect(warn).toHaveBeenCalledWith(expect.stringContaining(`sl_ticks=${slTicks} floor=${floor ?? 'UNKNOWN'}`));
    } finally {
      warn.mockRestore();
    }
  });

  test('promotion risk warning remains a candidate evaluation when the guarded promotion declines', async () => {
    const warn = spyOn(console, 'warn').mockImplementation(() => {});
    try {
      const summary = freshSummary(opts);
      await promoteVerifiedBenchRows(
        promotionSql(5, 10, { promoted: false, reason: 'skipped: promotion cap' }),
        opts,
        summary,
      );
      expect(summary.promotions).toEqual([{
        live_strategy_id: 700,
        winner_id: '11111111-1111-1111-1111-111111111111',
        promoted: false,
        reason: 'skipped: promotion cap; WARNING model_floor_risk=sub_sl_floor(sl_ticks=5 floor=10)',
      }]);
      expect(warn).toHaveBeenCalledWith(expect.stringContaining(
        'candidate evaluation before dry-run/guarded promotion decision',
      ));
      expect(warn).toHaveBeenCalledWith(expect.stringContaining(
        'promote_live_strategy may still decline this candidate',
      ));
    } finally {
      warn.mockRestore();
    }
  });

  test('dry-run risk warning does not claim the candidate will be promoted', async () => {
    const warn = spyOn(console, 'warn').mockImplementation(() => {});
    const dryRunOpts = { ...opts, dryRun: true };
    try {
      const summary = freshSummary(dryRunOpts);
      await promoteVerifiedBenchRows(
        promotionSql(5, 10, undefined, 'promotion cap'),
        dryRunOpts,
        summary,
      );
      expect(summary.promotions).toEqual([{
        live_strategy_id: 700,
        winner_id: '11111111-1111-1111-1111-111111111111',
        promoted: false,
        reason: 'dry-run: would skip — promotion cap; WARNING model_floor_risk=sub_sl_floor(sl_ticks=5 floor=10)',
      }]);
      expect(warn).toHaveBeenCalledWith(expect.stringContaining(
        'candidate evaluation before dry-run/guarded promotion decision',
      ));
    } finally {
      warn.mockRestore();
    }
  });

  test('promote uses the normal guarded promotion function after its fresh floor read', () => {
    const idx = src.indexOf('export async function promoteVerifiedBenchRows');
    const body = src.slice(idx, idx + 6500);
    expect(body).toContain('checkSlFloor(sql, row.winner_id)');
    expect(body).toContain('WARNING model-floor risk');
    expect(body).toContain('candidate evaluation before dry-run/guarded promotion decision');
    expect(body).toContain('promote_live_strategy');
    expect(body).not.toContain('Proceeding with authorized promotion');
    expect(body).not.toContain('WITHHELD sub-floor');
  });

  test('--allow-sub-floor remains a deprecated compatibility flag, not a live-path override', () => {
    expect(src).toContain("case '--allow-sub-floor':");
    expect(src).toContain('opts.allowSubFloor = true;');
    expect(src).toContain('Deprecated compatibility flag');
  });

  test('checkSlFloor reads the instrument_sl_floor view via a fresh winner read', () => {
    expect(src).toContain('instrument_sl_floor');
    expect(src).toContain("jsonb_typeof(w.parameters->'sl_ticks') = 'number'");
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
    // NULL-pess instruments remain excluded; consumers report an unknown-floor risk.
    expect(mig).toContain('WHERE i.slippage_pessimistic_ticks IS NOT NULL');
  });
});
