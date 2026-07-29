/**
 * refresh_bench_firm_instrument_ban.test.ts — issue #1324.
 *
 * Tradeify carries no US treasury products. Seat 560 was enrolled with a ZN strategy
 * anyway and had every order broker-rejected ("max order quantity ... Limit: 0 ...
 * Scope: ZNU6 Rule #3527"). Nothing stopped the assignment because ZN is GLOBALLY
 * ACTIVE — `instruments.active` structurally cannot express a per-firm ban.
 *
 * These tests pin the two things that make the per-firm gate real rather than
 * decorative:
 *   1. EVERY path that creates a bench seat consults it.
 *   2. It is consulted BEFORE the two-ledger write, not after.
 *
 * The behavioral proof (does the ban actually block, and only on the right firm) lives
 * in the migration's own structural verify block and in
 * engine/tests/test_firm_matrix_sql_equivalence.py. This file guards the wiring —
 * which is precisely what was missing in #1324, where a DISALLOWED state existed in
 * the matrix but no assignment path ever asked about it.
 */

import { describe, expect, test } from 'bun:test';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';

const SRC = readFileSync(join(import.meta.dir, '..', 'refresh_bench.ts'), 'utf8');

describe('#1324 per-firm instrument ban — the gate exists and is shared', () => {
  test('a single helper owns the check (one source of truth, not a copy-pasted predicate)', () => {
    expect(SRC).toContain('async function firmInstrumentBlockReason(');
    // It must delegate to the SQL function, NOT reimplement the ban list in TS —
    // a TS-side copy would drift from the Python matrix the moment a firm changes.
    expect(SRC).toContain('firm_instrument_block_reason');
  });

  test('the helper checks the seat account binding, not just the caller-declared firm', () => {
    const start = SRC.indexOf('async function firmInstrumentBlockReason(');
    const body = SRC.slice(start, start + 2000);
    // The declared firm is a label; prop_farm_accounts is the fact. A caller passing a
    // mismatched firm must not smuggle a banned pair onto a real account.
    expect(body).toContain('prop_farm_accounts');
    expect(body).toContain('sim_account_id');
  });

  test('the helper is feature-detected so an unmigrated DB degrades instead of crashing', () => {
    const start = SRC.indexOf('async function firmInstrumentBlockReason(');
    const body = SRC.slice(start, start + 2000);
    expect(body).toContain('pg_proc');
  });
});

describe('#1324 the gate is wired into EVERY bench-assignment path', () => {
  test('enrollCandidateIntoVerifiedFreeSeat gates before the two-ledger write', () => {
    const start = SRC.indexOf('async function enrollCandidateIntoVerifiedFreeSeat(');
    expect(start).toBeGreaterThan(-1);
    const body = SRC.slice(start, start + 6000);

    const gateAt = body.indexOf('firmInstrumentBlockReason');
    const benchInsertAt = body.indexOf('INSERT INTO forward_test_bench');
    const seatInsertAt = body.indexOf('INSERT INTO live_strategies');

    expect(gateAt).toBeGreaterThan(-1);
    expect(benchInsertAt).toBeGreaterThan(-1);
    expect(seatInsertAt).toBeGreaterThan(-1);
    // A banned pair must never reach EITHER ledger.
    expect(gateAt).toBeLessThan(benchInsertAt);
    expect(gateAt).toBeLessThan(seatInsertAt);
  });

  test('--re-enroll gates too (it bypasses the chokepoint helper entirely)', () => {
    const start = SRC.indexOf('async function reEnrollOne(');
    expect(start).toBeGreaterThan(-1);
    const body = SRC.slice(start, SRC.indexOf('\nasync function ', start + 10) + 1 || undefined);

    const gateAt = body.indexOf('firmInstrumentBlockReason');
    const insertAt = body.indexOf('INSERT INTO forward_test_bench');
    expect(gateAt).toBeGreaterThan(-1);
    expect(insertAt).toBeGreaterThan(-1);
    expect(gateAt).toBeLessThan(insertAt);
  });

  test('--re-enroll resolves the seat before checking, so the real binding is covered', () => {
    const start = SRC.indexOf('async function reEnrollOne(');
    const body = SRC.slice(start, start + 9000);
    const seatAt = body.indexOf('const seat = await findFreeBenchSeat(sql)');
    const gateAt = body.indexOf('firmInstrumentBlockReason');
    expect(seatAt).toBeGreaterThan(-1);
    // Checking before seat selection would only test the firm recorded on the retired
    // row, missing a seat that belongs to a different (banning) firm.
    expect(gateAt).toBeGreaterThan(seatAt);
  });

  test('the gate refuses loudly — it never logs-and-continues', () => {
    const start = SRC.indexOf('async function enrollCandidateIntoVerifiedFreeSeat(');
    const body = SRC.slice(start, start + 6000);
    const gateAt = body.indexOf('firmInstrumentBlockReason');
    const after = body.slice(gateAt, gateAt + 500);
    expect(after).toContain('throw new Error');
  });
});

describe('#1324 the migration is the single source of the ban', () => {
  const MIG = readFileSync(
    join(import.meta.dir, '..', 'migrate_2026-07-29_firm_instrument_policy.sql'),
    'utf8',
  );

  test('seeds the tradeify rates family', () => {
    for (const sym of ['ZN', 'ZB', 'ZF', 'ZT', 'UB']) {
      expect(MIG).toContain(`'tradeify', '${sym}', 'disallowed'`);
    }
  });

  test('re-apply re-asserts the matrix rather than preserving hand edits', () => {
    // Unlike firm_hft_policy (operator-editable, ON CONFLICT DO NOTHING), this table is a
    // materialized view of the Python matrix — a re-run must overwrite local drift.
    expect(MIG).toContain('ON CONFLICT (firm, symbol) DO UPDATE');
  });

  test('the structural verify exercises real behavior, not mere presence', () => {
    // The verifier-fidelity rule: a presence check would pass on a function that
    // silently fails open on suffixed or lower-case instrument ids.
    expect(MIG).toContain("firm_instrument_block_reason('tradeify', 'zn.v.0')");
    expect(MIG).toContain("firm_instrument_block_reason('apex', 'ZN.v.0')");
  });
});
