import { describe, expect, test } from 'bun:test';
import { readdirSync, readFileSync } from 'node:fs';
import { join } from 'node:path';

// #726 Session-Grid promotion-gate guard (PRD §11: "MUST NOT be load-bearing for
// promotion — Do not add it to the promotion predicate").
//
// Session Grid (winners.best_session / session_verdict_kind, written by the non-blocking
// nightly session_grid_score.py job) is a TUNING input: it re-ranks using the SAME backtest
// whose realism is on trial, so it is a hint, never a proof. Surfacing it on the dashboard
// (this issue's other half) makes it tempting for a future change to fold it into the live-
// promotion predicate. That is exactly the regression this guard catches.
//
// This is a STATIC source-contract guard over the promote_live_strategy() SQL — the same
// shape as promote_source_contract.test.ts. The promotion-predicate bodies don't run in
// --dry-run and no integration test binds the promote call site, so a behavioural test can't
// see a session column quietly added to the proc. The guard reads every migration that
// (re)defines promote_live_strategy and asserts NONE of those function bodies reference any
// session-grid column.

const MIGRATIONS_DIR = join(import.meta.dir, '..');

// The winners.* session-grid columns. None of these may appear inside promote_live_strategy.
const FORBIDDEN_SESSION_COLS = [
  'best_session',
  'session_verdict_kind',
  'session_scored_at',
  'session_grid_version',
  'session_grid',
  'sessions_tried',
  'session_defer_count',
  'session_last_attempt_at',
];

const FORBIDDEN_RE = new RegExp(`\\b(${FORBIDDEN_SESSION_COLS.join('|')})\\b`, 'i');

/**
 * Slice every promote_live_strategy() function body out of a migration's SQL.
 * A definition runs from `CREATE OR REPLACE FUNCTION promote_live_strategy`
 * to the first `$$ LANGUAGE plpgsql` terminator after it. Returns [] when the
 * file does not (re)define the proc.
 */
function promoteFnBodies(sql: string): string[] {
  const bodies: string[] = [];
  const startRe = /CREATE OR REPLACE FUNCTION\s+promote_live_strategy/gi;
  let m: RegExpExecArray | null;
  while ((m = startRe.exec(sql)) !== null) {
    const start = m.index;
    const endIdx = sql.indexOf('$$ LANGUAGE plpgsql', start);
    expect(endIdx).toBeGreaterThan(start); // a malformed/unterminated proc must fail loud
    bodies.push(sql.slice(start, endIdx));
  }
  return bodies;
}

function migrationFiles(): string[] {
  return readdirSync(MIGRATIONS_DIR)
    .filter((f) => f.startsWith('migrate_') && f.endsWith('.sql'))
    .map((f) => join(MIGRATIONS_DIR, f));
}

describe('#726 session grid is NOT a promotion gate', () => {
  test('at least one migration defines promote_live_strategy (sanity — the guard has a target)', () => {
    const defining = migrationFiles().filter((f) => promoteFnBodies(readFileSync(f, 'utf8')).length > 0);
    expect(defining.length).toBeGreaterThan(0);
  });

  test('no promote_live_strategy() body references any session-grid column', () => {
    for (const file of migrationFiles()) {
      const sql = readFileSync(file, 'utf8');
      for (const body of promoteFnBodies(sql)) {
        const hit = body.match(FORBIDDEN_RE);
        expect(hit, `${file}: promote_live_strategy must not reference session-grid column "${hit?.[0]}" — session grid is a tuning input, not a promotion gate (#726)`).toBeNull();
      }
    }
  });

  test('the guard actually catches an injected session gate (mutation self-check)', () => {
    // Prove the guard FAILS on the bug it exists to catch — a static guard that can only
    // pass is verified-by-coincidence. Synthesize a promote proc with a session predicate
    // and assert the slicer + matcher flag it.
    const mutated = `
CREATE OR REPLACE FUNCTION promote_live_strategy(p_winner_id INTEGER)
RETURNS TABLE(id INTEGER, promoted BOOLEAN, reason TEXT) AS $$
BEGIN
  -- regression: a session gate sneaks into the promotion predicate
  IF (SELECT best_session FROM winners WHERE id = p_winner_id) IS NULL THEN
    RETURN QUERY SELECT p_winner_id, FALSE, 'no_session_verdict'::TEXT;
    RETURN;
  END IF;
END;
$$ LANGUAGE plpgsql;
`;
    const bodies = promoteFnBodies(mutated);
    expect(bodies.length).toBe(1);
    expect(bodies[0]).toMatch(FORBIDDEN_RE);
  });
});
