#!/usr/bin/env bun
/**
 * Read-only NT ↔ CrossTrade ↔ Ralph sim-account reconciliation for #1101.
 * The NT input is a result/checkpoint manifest copied from the interactive host.
 */
import type postgresType from 'postgres';

const NAME = /^SimRalph-\d+$/;
const RESERVED = new Set(['SimRalph-test']);

interface Options { ntManifest?: string; from?: number; to?: number; json: boolean; help: boolean }
interface NtManifest { status?: unknown; requested_range?: { from?: unknown; to?: unknown }; nt_accounts?: unknown }
interface CrossTradeAccount { name?: unknown }
type Sql = ReturnType<typeof postgresType>;

function usage(): never {
  console.log('Usage: bun scripts/audit_sim_account_capacity.ts --from N --to N [--nt-manifest <checkpoint.json>] [--json]');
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
  if (!o.help && (!Number.isInteger(o.from) || !Number.isInteger(o.to) || o.from! > o.to!)) usage();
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
function asNames(values: unknown): string[] {
  if (!Array.isArray(values)) return [];
  return values.filter((x): x is string => typeof x === 'string').filter(x => NAME.test(x) && !RESERVED.has(x));
}
function sourceReport(names: string[], want: Set<string>) {
  const inScope = names.filter(name => want.has(name));
  const counts = new Map<string, number>();
  for (const name of inScope) counts.set(name, (counts.get(name) ?? 0) + 1);
  const duplicates = [...counts].filter(([, count]) => count > 1).map(([name]) => name).sort((a, b) => a.localeCompare(b, undefined, { numeric: true }));
  const missing = [...want].filter(name => !counts.has(name)).sort((a, b) => a.localeCompare(b, undefined, { numeric: true }));
  return { count: inScope.length, missing, duplicates, out_of_scope_count: names.length - inScope.length };
}

/**
 * CrossTrade and Ralph are always independently read and compared.  NT is
 * only an independent source when an operator-supplied complete manifest is
 * available; provider evidence must never be relabelled as NT evidence.
 */
export function analyzeExactAgreement(
  from: number,
  to: number,
  ntNames: unknown | undefined,
  ctNames: unknown,
  ralphNames: unknown,
) {
  const want = expected(from, to);
  const crosstrade = sourceReport(asNames(ctNames), want);
  const ralph = sourceReport(asNames(ralphNames), want);
  const provider_db_agreement = [crosstrade, ralph].every(
    source => source.missing.length === 0 && source.duplicates.length === 0,
  );
  const requested = [...want].sort((a, b) => a.localeCompare(b, undefined, { numeric: true }));

  if (ntNames === undefined) {
    return {
      requested,
      verification_scope: 'provider_db' as const,
      crosstrade,
      ralph,
      provider_db_agreement,
      // A provider/DB result is not an NT verification verdict.
      exact_agreement: null,
    };
  }

  const nt = sourceReport(asNames(ntNames), want);
  const exact_agreement = provider_db_agreement
    && nt.missing.length === 0
    && nt.duplicates.length === 0;
  return {
    requested,
    verification_scope: 'three_way' as const,
    nt,
    crosstrade,
    ralph,
    provider_db_agreement,
    exact_agreement,
  };
}

async function main() {
  const o = parse(process.argv.slice(2)); if (o.help) { usage(); }
  let ntNames: unknown | undefined;
  if (o.ntManifest) {
    const manifest = JSON.parse(await Bun.file(o.ntManifest).text()) as NtManifest;
    if (manifest.status !== 'complete') throw new Error(`NT manifest status must be 'complete' (got '${String(manifest.status)}')`);
    if (manifest.requested_range?.from !== o.from || manifest.requested_range?.to !== o.to) {
      throw new Error(`NT manifest requested_range does not match CLI range ${o.from}..${o.to}`);
    }
    ntNames = manifest.nt_accounts;
  }
  const key = requireEnv('CROSSTRADE_SECRET_KEY');
  const response = await fetch('https://app.crosstrade.io/v1/api/accounts', { headers: { Authorization: `Bearer ${key}` }, signal: AbortSignal.timeout(30_000) });
  if (!response.ok) throw new Error(`CrossTrade /accounts HTTP ${response.status}`);
  const payload = await response.json() as { accounts?: CrossTradeAccount[] } | CrossTradeAccount[];
  const ctNames = Array.isArray(payload) ? payload.map(x => x.name) : (payload.accounts ?? []).map(x => x.name);
  const sql = await db();
  try {
    const rows = await sql<{ name: string }[]>`SELECT name FROM sim_accounts WHERE name ~ '^SimRalph-[0-9]+$'`;
    // Existing SimRalph accounts outside this batch are not a discrepancy.
    // Compare exactly the requested namespace, otherwise a second batch would
    // falsely fail merely because the first batch already exists.
    const summary = analyzeExactAgreement(o.from!, o.to!, ntNames, ctNames, rows.map(r => r.name));
    console.log(JSON.stringify({ read_only: true, ...summary }, null, 2));
    process.exitCode = summary.provider_db_agreement && (summary.verification_scope === 'provider_db' || summary.exact_agreement) ? 0 : 2;
  } finally { await sql.end(); }
}
if (import.meta.main) main().catch(error => { console.error(`audit_sim_account_capacity: ${(error as Error).message}`); process.exit(1); });
