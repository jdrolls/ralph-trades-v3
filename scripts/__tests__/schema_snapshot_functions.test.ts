import { describe, expect, test } from 'bun:test';
import { readFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import {
  diffFunctions,
  diffSnapshots,
  formatDriftMessage,
  parseSnapshot,
  type FunctionRow,
} from '../schema-snapshot-refresh.ts';

const __dirname = dirname(fileURLToPath(import.meta.url));
const FIXTURE_PATH = join(__dirname, 'fixtures', 'dora_schema_snapshot.txt');
const fixture = readFileSync(FIXTURE_PATH, 'utf8');
const real = parseSnapshot(fixture);

function removeLine(blob: string, lineToRemove: string): string {
  return blob.split('\n').filter((line) => line !== lineToRemove).join('\n');
}

describe('schema snapshot function identities (#1303)', () => {
  test('fixture carries functions', () => {
    const functionLineCount = fixture.split('\n').filter((line) => line.startsWith('FUNCTION|')).length;
    expect(functionLineCount).toBeGreaterThanOrEqual(90);
    expect(real.functions.size).toBe(functionLineCount);
  });

  test('demote_inherited_bench_strategy is represented', () => {
    expect([...real.functions.keys()].some((key) => key.startsWith('demote_inherited_bench_strategy('))).toBe(true);
  });

  test('columns and functions do not contaminate each other', () => {
    expect([...real.columns.keys()].some((key) => key.startsWith('FUNCTION|'))).toBe(false);
    expect(real.columns.size).toBeGreaterThan(1000);
    expect(real.columns.has('alert_dedup|alert_type')).toBe(true);
  });

  test('MUTATION: a dropped function is loud', () => {
    const dropped = [...real.functions.values()].find((row) => row.proname === 'demote_inherited_bench_strategy');
    expect(dropped).toBeDefined();
    if (!dropped) throw new Error('fixture is missing demote_inherited_bench_strategy');

    const mutatedLive = parseSnapshot(removeLine(fixture, dropped.raw));
    const diff = diffFunctions(mutatedLive.functions, real.functions);
    const message = formatDriftMessage([], [], [], diff.added, diff.removed);

    expect(diff.removed).toHaveLength(1);
    expect(diff.removed[0].proname).toBe('demote_inherited_bench_strategy');
    expect(diff.added).toHaveLength(0);
    expect(message).toContain('demote_inherited_bench_strategy');
    expect(message).toContain('REMOVED');
  });

  test('MUTATION: a dropped overload is loud', () => {
    const byName = new Map<string, FunctionRow[]>();
    for (const row of real.functions.values()) {
      const rows = byName.get(row.proname) ?? [];
      rows.push(row);
      byName.set(row.proname, rows);
    }
    const overloads = [...byName.values()].find((rows) => rows.length >= 2);
    expect(overloads).toBeDefined();
    if (!overloads) throw new Error('fixture has no overloaded functions');

    const diff = diffFunctions(parseSnapshot(removeLine(fixture, overloads[0].raw)).functions, real.functions);
    expect(diff.removed).toHaveLength(1);
    expect(diff.removed[0].raw).toBe(overloads[0].raw);
    expect(diff.added).toHaveLength(0);
  });

  test('signature change is a removed function plus an added function', () => {
    const original = [...real.functions.values()][0];
    const changed = `${original.raw}, p_signature_change integer`;
    const mutated = parseSnapshot(fixture.replace(original.raw, changed));
    const diff = diffFunctions(mutated.functions, real.functions);

    expect(diff.removed).toHaveLength(1);
    expect(diff.added).toHaveLength(1);
  });

  test('zero-arg function round-trips', () => {
    expect(parseSnapshot('FUNCTION|foo|').functions.has('foo()')).toBe(true);
  });

  test('no false drift for the committed fixture', () => {
    expect(diffFunctions(real.functions, real.functions)).toEqual({ added: [], removed: [] });
    expect(diffSnapshots(real.columns, real.columns)).toEqual({ added: [], removed: [], changed: [] });
  });
});
