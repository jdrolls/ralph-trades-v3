/**
 * promotion_cap_fraction_drift.test.ts — issue #724 (ISC-8).
 *
 * The promotion diversity caps reuse the refresh_bench.ts cap fractions (the owner's
 * ground-truth instruction: "reuse the refresh_bench.ts cap fractions — don't redefine
 * them"). Because the guarded SQL function promotion_cap_block_reason() cannot import the
 * TypeScript constants, it carries them as DEFAULT NUMERIC parameters. This test pins those
 * SQL defaults in lockstep with the TS exports so the two homes can never silently drift —
 * if someone retunes one without the other, this fails LOUD.
 *
 * Pure (no DB): parses the migration's DEFAULT literals and compares to the exports.
 */
import { describe, expect, test } from 'bun:test';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { DIVERSITY_INSTRUMENT_CAP_FRACTION, DIVERSITY_STRATEGY_TYPE_CAP_FRACTION } from '../refresh_bench.ts';

const MIGRATION = join(import.meta.dir, '..', 'migrate_2026-06-20_promotion_diversity_caps.sql');

function defaultFor(param: string, sql: string): number {
  // Matches e.g. `p_instrument_cap_fraction    NUMERIC DEFAULT 0.20,`
  const re = new RegExp(`${param}\\s+NUMERIC\\s+DEFAULT\\s+([0-9.]+)`, 'i');
  const m = sql.match(re);
  if (!m) throw new Error(`could not find NUMERIC DEFAULT for ${param} in the migration`);
  return Number(m[1]);
}

describe('#724 promotion cap fractions stay in lockstep with refresh_bench.ts', () => {
  const sql = readFileSync(MIGRATION, 'utf8');

  test('SQL instrument-cap default == DIVERSITY_INSTRUMENT_CAP_FRACTION', () => {
    expect(defaultFor('p_instrument_cap_fraction', sql)).toBe(DIVERSITY_INSTRUMENT_CAP_FRACTION);
  });

  test('SQL strategy-type-cap default == DIVERSITY_STRATEGY_TYPE_CAP_FRACTION', () => {
    expect(defaultFor('p_strategy_type_cap_fraction', sql)).toBe(DIVERSITY_STRATEGY_TYPE_CAP_FRACTION);
  });
});
