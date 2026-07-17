import { describe, expect, test } from 'bun:test';
import {
  assertCandidatesInRange,
  insertSimAccountsTransaction,
  isReserved,
  isSimRalphName,
  numberedSimRalphInRange,
  validateCompleteCrossTradeRange,
} from '../reconcile_sim_accounts.ts';

describe('#1101 bounded SimRalph reconciliation', () => {
  const range = { from: 53, to: 56 };

  async function runCli(args: string[]) {
    const proc = Bun.spawn([process.execPath, `${import.meta.dir}/../reconcile_sim_accounts.ts`, ...args], {
      stdout: 'pipe',
      stderr: 'pipe',
    });
    const [exitCode, stdout, stderr] = await Promise.all([
      proc.exited,
      new Response(proc.stdout).text(),
      new Response(proc.stderr).text(),
    ]);
    return { exitCode, stdout, stderr };
  }

  test('CLI accepts the intended closed range and cap', async () => {
    const result = await runCli(['--help', '--from', '53', '--to', '56', '--limit', '4']);
    expect(result.exitCode).toBe(0);
    expect(result.stdout).toContain('--from N');
    expect(result.stderr).toBe('');
  });

  test('CLI fails closed on incomplete, reversed, or over-cap ranges', async () => {
    const incomplete = await runCli(['--from', '53']);
    expect(incomplete.exitCode).toBe(1);
    expect(incomplete.stderr).toContain('--from and --to must be supplied together');

    const reversed = await runCli(['--from', '56', '--to', '53']);
    expect(reversed.exitCode).toBe(1);
    expect(reversed.stderr).toContain('--from (56) must be <= --to (53)');

    const overCap = await runCli(['--from', '53', '--to', '56', '--limit', '3']);
    expect(overCap.exitCode).toBe(1);
    expect(overCap.stderr).toContain('range contains 4 names, exceeding --limit 3');
  });

  test('CLI rejects --limit 51 before CrossTrade or database access', async () => {
    const result = await runCli(['--limit', '51']);
    expect(result.exitCode).toBe(1);
    expect(result.stdout).toBe('');
    expect(result.stderr).toContain('--limit must be <= 50 (got \'51\')');
    expect(result.stderr).not.toContain('missing required env var');
    expect(result.stderr).not.toContain('CrossTrade /accounts');
  });

  test('accepts exactly the requested numbered names', () => {
    for (const n of [53, 54, 55, 56]) {
      expect(numberedSimRalphInRange(`SimRalph-${n}`, range)).toBe(true);
    }
    for (const name of ['SimRalph-52', 'SimRalph-57', 'SimRalph', 'SimAccountRalph-54', 'SimSimRalph-54']) {
      expect(numberedSimRalphInRange(name, range)).toBe(false);
    }
  });

  test('final range invariant fails closed on any widened candidate', () => {
    expect(() => assertCandidatesInRange(['SimRalph-53', 'SimRalph-56'], range)).not.toThrow();
    expect(() => assertCandidatesInRange(['SimRalph-53', 'SimRalph-21'], range)).toThrow(
      /outside SimRalph-53\.\.SimRalph-56: SimRalph-21/,
    );
    expect(() => assertCandidatesInRange(['SimAccountRalph-54'], range)).toThrow(/range invariant failed/);
  });

  test('requires a complete, duplicate-free CrossTrade range', () => {
    const accounts = [53, 54, 55, 56].map(n => ({ name: `SimRalph-${n}` }));
    expect(validateCompleteCrossTradeRange(accounts, range)).toEqual(accounts.map(a => a.name));
    expect(() => validateCompleteCrossTradeRange(accounts.slice(0, 3), range)).toThrow(/missing=\[SimRalph-56\]/);
    expect(() => validateCompleteCrossTradeRange([...accounts, { name: 'SimRalph-54' }], range)).toThrow(/duplicates=\[SimRalph-54\]/);
  });

  test('legacy and reserved guards remain intact outside explicit range mode', () => {
    expect(isSimRalphName('SimRalph')).toBe(true);
    expect(isSimRalphName('SimAccountRalph-35')).toBe(true);
    expect(isSimRalphName('SimCT-Apex-1')).toBe(false);
    expect(isReserved('SimRalph-test')).toBe(true);
  });
});

describe('#1101 transactional batch', () => {
  function fakeSql(failOn?: string, initial: string[] = []) {
    const committed = [...initial];
    const events: string[] = [];
    const sql = Object.assign(
      () => Promise.resolve([]),
      {
        committed, events,
        async begin<T>(callback: (tx: unknown) => Promise<T>): Promise<T> {
          const pending = [...committed];
          const tx = async (strings: TemplateStringsArray, ...values: unknown[]) => {
            const statement = strings.join('?').replace(/\s+/g, ' ').trim();
            if (statement.startsWith('LOCK TABLE')) { events.push('lock'); return []; }
            if (statement.startsWith('SELECT name')) {
              events.push('select');
              const requested = values[0] as string[];
              return pending.filter(name => requested.includes(name)).map(name => ({ name }));
            }
            const name = String(values[0]);
            if (name === failOn) throw new Error(`fixture failure for ${name}`);
            events.push(`insert:${name}`);
            pending.push(name);
            return [{ id: pending.length }];
          };
          const result = await callback(tx);
          committed.splice(0, committed.length, ...pending);
          return result;
        },
      },
    );
    return sql;
  }

  test('commits the complete batch together', async () => {
    const sql = fakeSql();
    const inserted = await insertSimAccountsTransaction(
      sql as never,
      ['SimRalph-53', 'SimRalph-54', 'SimRalph-55', 'SimRalph-56'],
    );
    expect(inserted).toEqual(['SimRalph-53', 'SimRalph-54', 'SimRalph-55', 'SimRalph-56']);
    expect(sql.committed).toEqual(inserted);
    expect(sql.events.slice(0, 2)).toEqual(['lock', 'select']);
  });

  test('rolls back the entire batch when one insert fails', async () => {
    const sql = fakeSql('SimRalph-55');
    await expect(
      insertSimAccountsTransaction(
        sql as never,
        ['SimRalph-53', 'SimRalph-54', 'SimRalph-55', 'SimRalph-56'],
      ),
    ).rejects.toThrow(/fixture failure for SimRalph-55/);
    expect(sql.committed).toEqual([]);
  });

  test('locked re-read skips existing names and rejects duplicates', async () => {
    const sql = fakeSql(undefined, ['SimRalph-53']);
    expect(await insertSimAccountsTransaction(sql as never, ['SimRalph-53', 'SimRalph-54'])).toEqual(['SimRalph-54']);
    expect(sql.committed).toEqual(['SimRalph-53', 'SimRalph-54']);

    const duplicate = fakeSql(undefined, ['SimRalph-53', 'SimRalph-53']);
    await expect(insertSimAccountsTransaction(duplicate as never, ['SimRalph-53'])).rejects.toThrow(/duplicate existing/);
    expect(duplicate.committed).toEqual(['SimRalph-53', 'SimRalph-53']);
  });
});
