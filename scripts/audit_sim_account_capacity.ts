#!/usr/bin/env bun
/**
 * Read-only NT ↔ CrossTrade ↔ Ralph sim-account reconciliation for #1101.
 * The NT input is a result/checkpoint manifest copied from the interactive host.
 */
import type postgresType from 'postgres';

const NAME = /^SimRalph-\d+$/;
const RESERVED = new Set(['SimRalph-test']);

interface Options { ntManifest?: string; from?: number; to?: number; json: boolean; help: boolean }
interface NtManifest { nt_accounts?: unknown }
interface CrossTradeAccount { name?: unknown }
type Sql = ReturnType<typeof postgresType>;

function usage(): never {
  console.log('Usage: bun scripts/audit_sim_account_capacity.ts --nt-manifest <checkpoint.json> --from N --to N [--json]');
  process.exit(1);
}
function parse(argv: string[]): Options {
  const o: Options = { json: false, help: false };
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    if (a === '--nt-manifest') o.ntManifest = argv[++i];
    else if (a === '--from') o.from = Number(argv[++i]);
    else if (a === '--to') o.to = Number(argv[++i]);
    else if (a === '--json') o.json = true;
    else if (a === '--help' || a === '-h') o.help = true;
    else usage();
  }
  if (!o.help && (!o.ntManifest || !Number.isInteger(o.from) || !Number.isInteger(o.to) || o.from! > o.to!)) usage();
  return o;
}
function requireEnv(name: string): string { const v = process.env[name]; if (!v) throw new Error(`missing required env var ${name}`); return v; }
async function db(): Promise<Sql> {
  const { default: postgres } = await import('postgres');
  const url = process.env.DATABASE_URL;
  if (!url) throw new Error('missing DATABASE_URL; audit does not fall back to a production default host');
  return postgres(url, { max: 1, connect_timeout: 10, idle_timeout: 10 });
}
function expected(from: number, to: number): Set<string> { return new Set(Array.from({ length: to - from + 1 }, (_, k) => `SimRalph-${from + k}`)); }
function asNames(values: unknown): Set<string> {
  if (!Array.isArray(values)) return new Set();
  return new Set(values.filter((x): x is string => typeof x === 'string').filter(x => NAME.test(x) && !RESERVED.has(x)));
}
function within(names: Set<string>, scope: Set<string>): Set<string> { return new Set([...names].filter(name => scope.has(name))); }
function diff(want: Set<string>, actual: Set<string>): string[] { return [...want].filter(x => !actual.has(x)).sort((a, b) => a.localeCompare(b, undefined, { numeric: true })); }

async function main() {
  const o = parse(process.argv.slice(2)); if (o.help) { usage(); }
  const want = expected(o.from!, o.to!);
  const manifest = JSON.parse(await Bun.file(o.ntManifest!).text()) as NtManifest;
  const nt = asNames(manifest.nt_accounts);
  const key = requireEnv('CROSSTRADE_SECRET_KEY');
  const response = await fetch('https://app.crosstrade.io/v1/api/accounts', { headers: { Authorization: `Bearer ${key}` }, signal: AbortSignal.timeout(30_000) });
  if (!response.ok) throw new Error(`CrossTrade /accounts HTTP ${response.status}`);
  const payload = await response.json() as { accounts?: CrossTradeAccount[] } | CrossTradeAccount[];
  const ct = asNames(Array.isArray(payload) ? payload.map(x => x.name) : (payload.accounts ?? []).map(x => x.name));
  const sql = await db();
  try {
    const rows = await sql<{ name: string }[]>`SELECT name FROM sim_accounts WHERE name ~ '^SimRalph-[0-9]+$'`;
    const ralph = asNames(rows.map(r => r.name));
    // Existing SimRalph accounts outside this batch are not a discrepancy.
    // Compare exactly the requested namespace, otherwise a second batch would
    // falsely fail merely because the first batch already exists.
    const ntInScope = within(nt, want);
    const ctInScope = within(ct, want);
    const ralphInScope = within(ralph, want);
    const summary = {
      read_only: true, requested: [...want].sort((a, b) => a.localeCompare(b, undefined, { numeric: true })),
      nt: { count: ntInScope.size, missing: diff(want, ntInScope), out_of_scope_count: nt.size - ntInScope.size },
      crosstrade: { count: ctInScope.size, missing: diff(want, ctInScope), out_of_scope_count: ct.size - ctInScope.size },
      ralph: { count: ralphInScope.size, missing: diff(want, ralphInScope), out_of_scope_count: ralph.size - ralphInScope.size },
    };
    const ok = summary.nt.missing.length === 0 && summary.crosstrade.missing.length === 0 && summary.ralph.missing.length === 0;
    console.log(JSON.stringify({ ...summary, exact_agreement: ok }, null, 2));
    process.exitCode = ok ? 0 : 2;
  } finally { await sql.end(); }
}
main().catch(error => { console.error(`audit_sim_account_capacity: ${(error as Error).message}`); process.exit(1); });
