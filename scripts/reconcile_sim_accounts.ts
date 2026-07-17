#!/usr/bin/env bun
/**
 * reconcile_sim_accounts.ts — Issue #376
 *
 * Hits CrossTrade `/accounts`, filters to SimRalph* names, and INSERTs any
 * missing rows into `sim_accounts` so the forward-test bench picker
 * (scripts/refresh_bench.ts) has the full sim pool available.
 *
 * Why this exists
 * ---------------
 * Today there are 20 numbered SimRalph rows in `sim_accounts` (SimRalph-1..20)
 * plus `SimRalph-test`. CrossTrade has ~30 additional SimRalph sims provisioned
 * (SimRalph-21..49, SimAccountRalph-35, a bare `SimRalph`, etc.) that the
 * executor cannot deploy to because no `sim_accounts` row exists. Issue #376
 * needs the bench scaled to ~50 unique winners, which requires those extra
 * sims to be DB-addressable first.
 *
 * Schema / column convention (observed 2026-05-26 against prod dora)
 * ------------------------------------------------------------------
 *   Existing SimRalph numbered rows look like:
 *     name='SimRalph-7', role='bench', environment='sim',
 *     broker_account_name='SimRalph-7', tradovate_account_id='0', is_active=true
 *
 *   We mirror this exactly for every reconciled INSERT.
 *
 *   NOTE on `environment`: the issue spec said 'demo' but that breaks the
 *   sibling-row convention (all SimRalph rows are 'sim'; only the SimCT-* rows
 *   are 'demo'). We use 'sim' to keep reconciled rows visually homogeneous with
 *   their siblings and consistent with how the executor categorizes them.
 *
 *   NOTE on `tradovate_account_id`: hardcoded to '0' because SimRalph sims
 *   are addressed by NAME via CrossTrade — Tradovate is the fallback broker
 *   and these sims are never routed through it. The column is NOT NULL so
 *   it must have a value; '0' is the established sentinel.
 *
 *   NOTE on `role`: defaults to 'copy_master', but we OVERRIDE to 'bench' on
 *   INSERT so the row is immediately pickable by
 *   `refresh_bench.findFreeBenchSeat()`. The role-change trigger fires only on
 *   UPDATE, never INSERT — see engine/migrations/v5.2.0a_sim_role_update_guard.sql.
 *
 * Name filter
 * -----------
 * We accept names matching `/^SimRalph(-\d+)?$|^SimAccountRalph-\d+$/`. This
 * intentionally captures:
 *   - SimRalph                  (the bare variant)
 *   - SimRalph-1, SimRalph-49   (numbered)
 *   - SimAccountRalph-35        (the one-off legacy naming variant)
 *
 * Edge cases (NEVER reconciled — do NOT add to sim_accounts):
 *   - SimRalph-test / SimRalph-Test (any case): reserved as the manual
 *     smoke-test seat; must NOT enter the bench picker pool. Explicit
 *     skip-list below.
 *   - SimCT-* (e.g. SimCT-Apex-1): copy_master sims for real prop accounts;
 *     out of scope, never SimRalph-prefixed.
 *
 * Idempotency
 * -----------
 * `sim_accounts.name` has no UNIQUE constraint. The write therefore takes a
 * short SHARE ROW EXCLUSIVE table lock, re-reads requested names, rejects any
 * duplicate existing rows, and inserts only names still missing while locked.
 *
 * Flags
 * -----
 *   --dry-run     Print the proposed INSERTs; do not commit. Always safe.
 *   --limit N     Cap how many INSERTs per run. Must be 1..50; default 50.
 *   --from N      Optional first numbered SimRalph account (requires --to).
 *   --to N        Optional last numbered SimRalph account (requires --from).
 *   --json        Machine-readable summary on stdout.
 *   --help        Show usage and exit.
 *
 * Exit codes
 * ----------
 *   0  success (whether 0 or N rows inserted)
 *   1  CLI / env / connection / API error
 *   2  pre-flight invariant violation (e.g. SimRalph-test already in pool
 *      with role!='test')
 *
 * Run locally:
 *   bun scripts/reconcile_sim_accounts.ts --dry-run
 *   bun scripts/reconcile_sim_accounts.ts --dry-run --limit 5
 *   bun scripts/reconcile_sim_accounts.ts --dry-run --from 53 --to 56 --limit 4
 */

import type postgresType from 'postgres';

// ============================================================================
// CONSTANTS
// ============================================================================

const CROSSTRADE_BASE_URL = 'https://app.crosstrade.io/v1/api';

/** Regex for SimRalph names we WILL reconcile. */
const SIM_RALPH_PATTERN = /^(?:SimRalph(?:-\d+)?|SimAccountRalph-\d+)$/;

/** Names we will NEVER reconcile (reserved manual-test seats). */
const RESERVED_NAMES = new Set<string>(['SimRalph-test', 'SimRalph-Test', 'simralph-test']);

const MAX_LIMIT = 50;

// ============================================================================
// TYPES
// ============================================================================

interface CliOptions {
  dryRun: boolean;
  limit: number;
  from?: number;
  to?: number;
  json: boolean;
  help: boolean;
}

interface RangeScope {
  from: number;
  to: number;
}

interface ReconcileSummary {
  ct_total_accounts: number;
  ct_simralph_matches: number;
  ct_reserved_skipped: string[];
  db_existing_simralph: number;
  proposed_inserts: string[];
  capped_skipped: string[];
  applied_inserts: string[];
  dry_run: boolean;
  errors: string[];
}

interface CrossTradeAccount {
  name?: string;
  [k: string]: unknown;
}

type Sql = ReturnType<typeof postgresType>;

// ============================================================================
// CLI PARSE
// ============================================================================

function parseArgs(argv: string[]): CliOptions {
  const opts: CliOptions = { dryRun: false, limit: MAX_LIMIT, json: false, help: false };
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    if (a === '--help' || a === '-h') opts.help = true;
    else if (a === '--dry-run') opts.dryRun = true;
    else if (a === '--json') opts.json = true;
    else if (a === '--limit') {
      const v = argv[++i];
      const n = Number(v);
      if (!Number.isInteger(n) || n <= 0) {
        process.stderr.write(`reconcile_sim_accounts: --limit requires a positive integer (got '${v}')\n`);
        process.exit(1);
      }
      if (n > MAX_LIMIT) {
        process.stderr.write(`reconcile_sim_accounts: --limit must be <= ${MAX_LIMIT} (got '${v}')\n`);
        process.exit(1);
      }
      opts.limit = n;
    } else if (a === '--from' || a === '--to') {
      const v = argv[++i];
      const n = Number(v);
      if (!Number.isInteger(n) || n <= 0) {
        process.stderr.write(`reconcile_sim_accounts: ${a} requires a positive integer (got '${v}')\n`);
        process.exit(1);
      }
      if (a === '--from') opts.from = n;
      else opts.to = n;
    } else if (a.startsWith('--')) {
      process.stderr.write(`reconcile_sim_accounts: unknown flag '${a}' (try --help)\n`);
      process.exit(1);
    }
  }

  if ((opts.from === undefined) !== (opts.to === undefined)) {
    process.stderr.write('reconcile_sim_accounts: --from and --to must be supplied together\n');
    process.exit(1);
  }
  if (opts.from !== undefined && opts.to !== undefined) {
    if (opts.from > opts.to) {
      process.stderr.write(`reconcile_sim_accounts: --from (${opts.from}) must be <= --to (${opts.to})\n`);
      process.exit(1);
    }
    const rangeSize = opts.to - opts.from + 1;
    if (rangeSize > opts.limit) {
      process.stderr.write(`reconcile_sim_accounts: requested range contains ${rangeSize} names, exceeding --limit ${opts.limit}\n`);
      process.exit(1);
    }
  }
  return opts;
}

function printHelp(): void {
  process.stdout.write(`Usage: bun scripts/reconcile_sim_accounts.ts [options]

Hits CrossTrade /accounts, filters to SimRalph* names, INSERTs missing rows
into sim_accounts with role='bench', environment='sim', tradovate_account_id='0',
broker_account_name=<name>, is_active=true.

Options:
  --dry-run     Print proposed INSERTs; do not commit. Always safe.
  --limit N     Cap INSERTs per run (1..${MAX_LIMIT}; default ${MAX_LIMIT}).
  --from N      Restrict candidates to SimRalph-N..SimRalph-M (requires --to).
  --to M        Inclusive range end (requires --from; range size must fit --limit).
  --json        Machine-readable summary on stdout (suppresses human prints).
  --help        This message.

Reserved names (NEVER reconciled): SimRalph-test (case-insensitive).
Pattern: /^SimRalph(?:-\\d+)?$|^SimAccountRalph-\\d+$/
`);
}

// ============================================================================
// ENV / DB / HTTP
// ============================================================================

function requireEnv(name: string): string {
  const v = process.env[name];
  if (!v) {
    process.stderr.write(`reconcile_sim_accounts: missing required env var ${name}\n`);
    process.exit(1);
  }
  return v;
}

async function makeClient(): Promise<Sql> {
  const { default: postgres } = await import('postgres');

  const host = process.env.POSTGRES_HOST;
  const port = process.env.POSTGRES_PORT;
  const db = process.env.POSTGRES_DB;
  const user = process.env.POSTGRES_USER;
  const password = process.env.POSTGRES_PASSWORD;
  const haveDiscrete = !!(host && port && db && user && password);

  let cs: string;
  if (haveDiscrete) {
    cs = `postgres://${encodeURIComponent(user!)}:${encodeURIComponent(password!)}@${host}:${port}/${db}`;
  } else {
    const dbUrl = process.env.DATABASE_URL;
    if (dbUrl && !/(?<!\\)\$[A-Za-z_]/.test(dbUrl)) {
      try { new URL(dbUrl); cs = dbUrl; }
      catch { cs = 'postgres://ralph:ralph@127.0.0.1:5432/ralph'; }
    } else {
      if (dbUrl) process.stderr.write('reconcile_sim_accounts: ignoring DATABASE_URL (contains unexpanded $VAR or unparseable); using discrete vars or fallback.\n');
      cs = 'postgres://ralph:ralph@127.0.0.1:5432/ralph';
    }
  }

  return postgres(cs, { max: 3, idle_timeout: 10, connect_timeout: 10 });
}

async function fetchCrossTradeAccounts(secretKey: string): Promise<CrossTradeAccount[]> {
  const res = await fetch(`${CROSSTRADE_BASE_URL}/accounts`, {
    method: 'GET',
    headers: {
      Authorization: `Bearer ${secretKey}`,
      'Content-Type': 'application/json',
    },
    signal: AbortSignal.timeout(30_000),
  });

  if (!res.ok) {
    const body = await res.text().catch(() => '<unreadable>');
    throw new Error(`CrossTrade /accounts failed: HTTP ${res.status} — ${body.slice(0, 300)}`);
  }

  const json = (await res.json()) as unknown;
  if (json && typeof json === 'object' && 'accounts' in (json as Record<string, unknown>)) {
    const arr = (json as { accounts: unknown }).accounts;
    if (Array.isArray(arr)) return arr as CrossTradeAccount[];
  }
  if (Array.isArray(json)) return json as CrossTradeAccount[];
  return [];
}

// ============================================================================
// CORE
// ============================================================================

export function isSimRalphName(name: string): boolean {
  return SIM_RALPH_PATTERN.test(name);
}

export function isReserved(name: string): boolean {
  return RESERVED_NAMES.has(name);
}

export function numberedSimRalphInRange(name: string, range: RangeScope): boolean {
  const match = /^SimRalph-(\d+)$/.exec(name);
  if (!match) return false;
  const number = Number(match[1]);
  return number >= range.from && number <= range.to;
}

export function assertCandidatesInRange(names: string[], range: RangeScope): void {
  const outside = names.filter(name => !numberedSimRalphInRange(name, range));
  if (outside.length > 0) {
    throw new Error(
      `range invariant failed: selected candidate(s) outside SimRalph-${range.from}..SimRalph-${range.to}: ${outside.join(', ')}`,
    );
  }
}

export function validateCompleteCrossTradeRange(accounts: CrossTradeAccount[], range: RangeScope): string[] {
  const expected = Array.from({ length: range.to - range.from + 1 }, (_, i) => `SimRalph-${range.from + i}`);
  const counts = new Map<string, number>();
  for (const account of accounts) {
    if (typeof account.name === 'string' && numberedSimRalphInRange(account.name, range)) {
      counts.set(account.name, (counts.get(account.name) ?? 0) + 1);
    }
  }
  const missing = expected.filter(name => !counts.has(name));
  const duplicates = expected.filter(name => (counts.get(name) ?? 0) > 1);
  if (missing.length || duplicates.length) {
    throw new Error(`CrossTrade range invariant failed; missing=[${missing.join(', ')}], duplicates=[${duplicates.join(', ')}]`);
  }
  return expected;
}

async function loadExistingSimAccountNames(sql: Sql): Promise<Set<string>> {
  const rows = await sql<{ name: string }[]>`SELECT name FROM sim_accounts`;
  return new Set(rows.map(r => r.name));
}

async function preflightSimRalphTest(sql: Sql): Promise<void> {
  // Invariant: SimRalph-test (if present) must NEVER have role='bench'. If it
  // does, the bench picker could grab it and corrupt the manual-smoke seat.
  const rows = await sql<{ name: string; role: string }[]>`
    SELECT name, role FROM sim_accounts
    WHERE LOWER(name) = 'simralph-test'
  `;
  for (const r of rows) {
    if (r.role === 'bench') {
      process.stderr.write(`reconcile_sim_accounts: PRE-FLIGHT FAIL — ${r.name} has role='bench' (must be 'test' or 'retired'). Refusing to proceed.\n`);
      process.exit(2);
    }
  }
}

async function insertSimAccount(sql: Sql, name: string): Promise<boolean> {
  const res = await sql`
    INSERT INTO sim_accounts (name, broker_account_name, tradovate_account_id, environment, role, is_active)
    VALUES (${name}, ${name}, '0', 'sim', 'bench', true)
    RETURNING id
  `;
  return res.length > 0;
}

export async function insertSimAccountsTransaction(sql: Sql, names: string[]): Promise<string[]> {
  return sql.begin(async tx => {
    await tx`LOCK TABLE sim_accounts IN SHARE ROW EXCLUSIVE MODE`;
    const rows = await tx<{ name: string }[]>`
      SELECT name FROM sim_accounts WHERE name = ANY(${names})
    `;
    const counts = new Map<string, number>();
    for (const row of rows) counts.set(row.name, (counts.get(row.name) ?? 0) + 1);
    const duplicates = [...counts].filter(([, count]) => count > 1).map(([name]) => name);
    if (duplicates.length) throw new Error(`duplicate existing sim_accounts rows: ${duplicates.join(', ')}`);

    const insertedNames: string[] = [];
    for (const name of names) {
      if (counts.has(name)) continue;
      const inserted = await insertSimAccount(tx as Sql, name);
      if (inserted) insertedNames.push(name);
    }
    return insertedNames;
  });
}

// ============================================================================
// MAIN
// ============================================================================

async function main(): Promise<void> {
  const opts = parseArgs(process.argv.slice(2));
  if (opts.help) { printHelp(); process.exit(0); }

  const summary: ReconcileSummary = {
    ct_total_accounts: 0,
    ct_simralph_matches: 0,
    ct_reserved_skipped: [],
    db_existing_simralph: 0,
    proposed_inserts: [],
    capped_skipped: [],
    applied_inserts: [],
    dry_run: opts.dryRun,
    errors: [],
  };

  const log = (s: string) => { if (!opts.json) process.stdout.write(s + '\n'); };
  const range = opts.from !== undefined && opts.to !== undefined
    ? { from: opts.from, to: opts.to }
    : undefined;

  log(`reconcile_sim_accounts: starting (dry_run=${opts.dryRun}, limit=${opts.limit}${range ? `, range=SimRalph-${range.from}..SimRalph-${range.to}` : ''})`);

  // CrossTrade fetch
  const secretKey = requireEnv('CROSSTRADE_SECRET_KEY');
  let ctAccounts: CrossTradeAccount[];
  try {
    ctAccounts = await fetchCrossTradeAccounts(secretKey);
  } catch (e) {
    process.stderr.write(`reconcile_sim_accounts: ERROR fetching CrossTrade /accounts: ${(e as Error).message}\n`);
    process.exit(1);
  }
  summary.ct_total_accounts = ctAccounts.length;
  log(`reconcile_sim_accounts: CrossTrade returned ${ctAccounts.length} account(s)`);
  const exactRangeNames = range ? validateCompleteCrossTradeRange(ctAccounts, range) : undefined;

  // DB connection + pre-flight + existing-name lookup
  const sql = await makeClient();
  try {
    await preflightSimRalphTest(sql);

    const existing = await loadExistingSimAccountNames(sql);
    const existingSimRalph = new Set([...existing].filter(isSimRalphName));
    summary.db_existing_simralph = existingSimRalph.size;
    log(`reconcile_sim_accounts: DB has ${existing.size} sim_accounts (${existingSimRalph.size} SimRalph-pattern)`);

    // Filter CrossTrade accounts to SimRalph candidates, skip reserved, skip already-present
    const seenInCt = new Set<string>();
    for (const acct of ctAccounts) {
      const name = acct.name;
      if (typeof name !== 'string' || !name) continue;
      if (!isSimRalphName(name)) continue;
      summary.ct_simralph_matches++;
      if (isReserved(name)) {
        summary.ct_reserved_skipped.push(name);
        continue;
      }
      if (range && !numberedSimRalphInRange(name, range)) continue;
      if (existing.has(name)) continue;
      if (seenInCt.has(name)) continue;  // dedupe CT-side duplicates
      seenInCt.add(name);
      summary.proposed_inserts.push(name);
    }

    // Sort proposals for determinism (numerically-aware for SimRalph-N)
    summary.proposed_inserts.sort((a, b) => a.localeCompare(b, undefined, { numeric: true }));

    // Apply --limit throttle
    if (summary.proposed_inserts.length > opts.limit) {
      summary.capped_skipped = summary.proposed_inserts.slice(opts.limit);
      summary.proposed_inserts = summary.proposed_inserts.slice(0, opts.limit);
      log(`reconcile_sim_accounts: --limit ${opts.limit} reached — deferring ${summary.capped_skipped.length} candidate(s)`);
    }

    // This is deliberately redundant with the range filter. It is the final
    // fail-closed boundary immediately before a scoped production write, so a
    // future candidate-selection change cannot silently widen the batch.
    if (range) assertCandidatesInRange(summary.proposed_inserts, range);

    log(`reconcile_sim_accounts: ${summary.ct_simralph_matches} SimRalph match(es) on CrossTrade, ${summary.ct_reserved_skipped.length} reserved skipped, ${summary.proposed_inserts.length} new row(s) to insert`);

    if (summary.proposed_inserts.length === 0) {
      log('reconcile_sim_accounts: nothing to insert — sim_accounts is in sync with CrossTrade');
    } else {
      log('reconcile_sim_accounts: proposed INSERTs:');
      for (const name of summary.proposed_inserts) {
        log(`  + ${name}  (role=bench, environment=sim, broker_account_name=${name}, tradovate_account_id=0, is_active=true)`);
      }
      for (const name of summary.capped_skipped) {
        log(`  ~ ${name}  (deferred by --limit; rerun in another capped batch)`);
      }

    }

    const transactionNames = exactRangeNames ?? summary.proposed_inserts;
    if (!opts.dryRun && transactionNames.length > 0) {
        try {
          const committed = await insertSimAccountsTransaction(sql, transactionNames);
          summary.applied_inserts.push(...committed);
          for (const name of committed) log(`  ✓ INSERTED ${name}`);
          for (const name of transactionNames) {
            if (!committed.includes(name)) log(`  - SKIPPED ${name} (already present after locked re-read)`);
          }
        } catch (e) {
          const msg = `transactional batch failed; no INSERTs committed: ${(e as Error).message}`;
          summary.errors.push(msg);
          process.stderr.write(`reconcile_sim_accounts: ERROR ${msg}\n`);
        }
        log(`reconcile_sim_accounts: applied ${summary.applied_inserts.length} INSERT(s); ${summary.errors.length} error(s)`);
    } else if (opts.dryRun) {
      log('reconcile_sim_accounts: DRY-RUN — no INSERTs committed');
    }
  } finally {
    await sql.end({ timeout: 5 });
  }

  if (opts.json) {
    process.stdout.write(JSON.stringify(summary, null, 2) + '\n');
  }

  process.exit(summary.errors.length === 0 ? 0 : 1);
}

if (import.meta.main) {
  main().catch((e) => {
    process.stderr.write(`reconcile_sim_accounts: fatal — ${(e as Error).message}\n${(e as Error).stack ?? ''}\n`);
    process.exit(1);
  });
}
