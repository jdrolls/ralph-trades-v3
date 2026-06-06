import { describe, expect, test } from 'bun:test';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';

// #488 source-contract regression guards (pr-test-analyzer gaps 1 + 2).
//
// These are deliberately STATIC guards over refresh_bench.ts source — they catch the
// two "a regression passes all green behavioural tests" classes the test-coverage audit
// flagged: (1) silently re-introducing the >=14-day calendar graduation clause, and
// (2) swapping the guarded promote_live_strategy() call for a raw role='live' UPDATE that
// bypasses the scope/cap/lock/audit guard. The DB-backed behavioural tests can't see
// these (the graduate predicate bodies don't run in --dry-run; no integration test binds
// the promote call site). This is the canonical "named anti-pattern must not return" guard.

const SRC = readFileSync(join(import.meta.dir, '..', 'refresh_bench.ts'), 'utf8');

function sliceFn(name: string, nextMarker: string): string {
  const start = SRC.indexOf(`async function ${name}`);
  expect(start).toBeGreaterThanOrEqual(0);
  const end = SRC.indexOf(nextMarker, start + 1);
  expect(end).toBeGreaterThan(start);
  return SRC.slice(start, end);
}

describe('#488 source-contract regressions', () => {
  test('the >=14-day calendar graduation clause is GONE from refresh_bench.ts', () => {
    // The exact SQL shape of the dropped clause: `(CURRENT_DATE - enrolled_at::date) >= 14`.
    // Retire predicates legitimately use `>= 7` / `> 60`; only the graduation 14 is removed.
    expect(SRC).not.toMatch(/enrolled_at::date\)\s*>=\s*14/);
  });

  test('promoteVerifiedBenchRows writes ONLY through the guarded promote_live_strategy fn', () => {
    const fn = sliceFn('promoteVerifiedBenchRows', 'async function runAutoBump');
    // Must call the guarded fn...
    expect(fn).toContain('promote_live_strategy(');
    // ...and must NOT contain a raw role='live' UPDATE that bypasses the guard.
    expect(fn).not.toMatch(/UPDATE\s+live_strategies[\s\S]*?role\s*=\s*'live'/i);
  });

  test('no module-wide raw promotion: only promote_live_strategy flips a row to role=live', () => {
    // Defense-in-depth across the whole file: refresh_bench.ts must never directly
    // ASSIGN role='live' in an UPDATE — that promotion write belongs solely to the
    // guarded promote_live_strategy() SQL fn (in the separate migration .sql). A bare
    // `WHERE ls.role = 'live'` read filter is fine; only a `SET role = 'live'` write
    // is forbidden. (Precise SET-assignment match, not a cross-statement span.)
    expect(SRC).not.toMatch(/SET\s+role\s*=\s*'live'/i);
    expect(SRC).not.toMatch(/\brole\s*=\s*'live'\s*,/i); // role='live', ... (mid-SET-list)
  });
});
