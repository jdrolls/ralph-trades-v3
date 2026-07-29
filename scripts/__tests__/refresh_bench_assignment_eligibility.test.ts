/**
 * refresh_bench_assignment_eligibility.test.ts — issue #1325.
 *
 * A hard-degraded winner keeps trading on the account it already holds, but must be
 * refused by EVERY path that would put it on a NEW account. That "every" is the whole
 * fix: #1325 happened because degradation had exactly one lever (rip the seat off),
 * and the replacement lever is worthless if some assignment path skips it.
 *
 * These tests enumerate the assignment paths and pin that each consults
 * `assignment_eligible`. The behavioral proof (does marking actually preserve the
 * seat) lives in engine/tests/test_winner_reeval_money_seat_kept.py and in the
 * migration's own behavioral verify block.
 */

import { describe, expect, test } from 'bun:test';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';

const SRC = readFileSync(join(import.meta.dir, '..', 'refresh_bench.ts'), 'utf8');
const API = readFileSync(
  join(import.meta.dir, '..', '..', 'api', 'src', 'routes', 'leaderboard.ts'),
  'utf8',
);
const MIG = readFileSync(
  join(import.meta.dir, '..', 'migrate_2026-07-29_winner_assignment_eligibility.sql'),
  'utf8',
);

describe('#1325 every new-assignment path consults assignment_eligible', () => {
  test('all four candidate-selection queries carry the filter', () => {
    // The picker, the verification cohort, the bench->live promotion list, and the
    // auto-bump waiting list. Bumping this count is a deliberate act: a fifth
    // assignment path must ALSO be gated, not just counted.
    const hits = SRC.match(/assignment_eligible IS NOT FALSE/g) ?? [];
    expect(hits.length).toBe(4);
  });

  test('the enrollment chokepoint re-checks before writing', () => {
    const start = SRC.indexOf('async function enrollCandidateIntoVerifiedFreeSeat(');
    const body = SRC.slice(start, start + 7000);
    const gateAt = body.indexOf('assignment_eligible = FALSE');
    const insertAt = body.indexOf('INSERT INTO forward_test_bench');
    expect(gateAt).toBeGreaterThan(-1);
    expect(insertAt).toBeGreaterThan(-1);
    // A winner can be marked ineligible by the nightly job BETWEEN candidate
    // selection and this write, so the query-level filter alone is not sufficient.
    expect(gateAt).toBeLessThan(insertAt);
  });

  test('--re-enroll refuses an ineligible winner', () => {
    const start = SRC.indexOf('async function reEnrollOne(');
    const body = SRC.slice(start, start + 9000);
    expect(body).toContain('assignment_eligible = FALSE');
    expect(body).toContain('assignment-ineligible');
    // It must name the way back, or the operator is stuck guessing.
    expect(body).toContain('restore_winner_assignment_eligibility');
  });

  test("FindStrategy's pick source (the candidates endpoint) is gated", () => {
    expect(API).toContain('assignmentEligibleFilter');
    // Both the rows query AND the count query, or pagination reports phantom totals.
    const uses = API.match(/\$\{assignmentEligibleFilter\}/g) ?? [];
    expect(uses.length).toBe(2);
  });
});

describe('#1325 the eligibility primitive cannot disable a seat', () => {
  test('mark_winner_assignment_ineligible never updates live_strategies', () => {
    const start = MIG.indexOf('CREATE OR REPLACE FUNCTION mark_winner_assignment_ineligible');
    const end = MIG.indexOf('CREATE OR REPLACE FUNCTION restore_winner_assignment_eligibility');
    expect(start).toBeGreaterThan(-1);
    expect(end).toBeGreaterThan(start);
    // Strip `--` comments before asserting: the function legitimately MENTIONS
    // demote_live_strategy in a comment (it shares its advisory-lock key). The
    // invariant is about executable statements, not prose.
    const body = MIG.slice(start, end)
      .split('\n')
      .map((l) => l.replace(/--.*$/, ''))
      .join('\n');

    // The structural guarantee: the function that blocks assignment is incapable of
    // removing a seat, so no future caller can re-introduce #1325 by passing the
    // wrong argument. It may COUNT seats; it must never write to them.
    expect(body).not.toMatch(/UPDATE\s+live_strategies/i);
    expect(body).not.toMatch(/demote_live_strategy\s*\(/i);
    expect(body).toContain('SELECT COUNT(*) INTO v_seats');
  });

  test('the migration defaults to eligible, so applying it changes nothing', () => {
    expect(MIG).toContain('assignment_eligible          BOOLEAN NOT NULL DEFAULT TRUE');
  });

  test('the new audit action was added to the closed CHECK set before being written', () => {
    // Writing a literal the CHECK rejects would fail at runtime, in the nightly job,
    // on the money path.
    expect(MIG).toContain("'assignment_blocked'::character varying::text");
    const constraintAt = MIG.indexOf('l3_fidelity_events_action_check');
    const writeAt = MIG.indexOf("'assignment_blocked',");
    expect(constraintAt).toBeGreaterThan(-1);
    expect(writeAt).toBeGreaterThan(constraintAt);
  });

  test('the migration behavior-verifies that the seat survives', () => {
    // A presence-only verify would pass on an implementation that disabled the seat.
    expect(MIG).toContain('that is the #1325 bug');
    expect(MIG).toContain('restore_winner_assignment_eligibility');
  });
});
