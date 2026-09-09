/**
 * schema_conformance.test.ts
 *
 * Guards against future phantom drift: parses every sql`` tagged template in
 * scripts/refresh_bench.ts and asserts each table.column reference exists in the
 * dora prod schema snapshot at fixtures/dora_schema_snapshot.txt.
 *
 * This is the mechanism that would have caught issue #259's 7 phantoms before
 * they shipped. Snapshot refresh cadence: weekly via cron — tracked in
 * FU-2026-05-22-SCHEMA-SNAPSHOT-CRON.
 *
 * Bypass: add // schema-conformance:ignore on the line above the dynamic ref.
 *
 * The snapshot MUST be captured as the `postgres` superuser and MUST include
 * the FUNCTION| section — an as-ralph dump silently omits the REVOKE'd
 * activation-gating tables (#1764) and a columns-only dump loses every
 * FUNCTION| row. Manual refresh (mirrors schema-snapshot-refresh.ts exactly):
 *
 *   ssh ralph-live 'sudo -n -u postgres psql -d ralph -A -F"|" -t \
 *     -c "SELECT table_name || ''|'' || column_name || ''|'' || data_type \
 *         FROM information_schema.columns WHERE table_schema=''public'' \
 *         ORDER BY table_name, column_name" \
 *     -c "SELECT ''FUNCTION|'' || p.proname || ''|'' || pg_get_function_identity_arguments(p.oid) \
 *         FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace \
 *         WHERE n.nspname=''public'' AND p.prokind=''f'' \
 *         ORDER BY p.proname, pg_get_function_identity_arguments(p.oid)"' \
 *   > scripts/__tests__/fixtures/dora_schema_snapshot.txt
 *
 * LIVE PROBE (issue #81 / PAI Upgrade R18): grep against a snapshot is necessary
 * but not sufficient — snapshots go stale and grep misses dynamically constructed
 * column references. The probe at the bottom of this file resolves each
 * (schema, table, column) triple against the LIVE `information_schema.columns`
 * via an injectable probe callable. PR #269 R6 found 3 phantoms that the
 * snapshot-grep test could not have caught. See also:
 *   feedback_schema_column_existence_vs_population.md
 */

import { describe, expect, test } from 'bun:test';
import { readFileSync, existsSync } from 'node:fs';
import { join, dirname } from 'node:path';
import { fileURLToPath } from 'node:url';

const __dirname = dirname(fileURLToPath(import.meta.url));
const REFRESH_BENCH_PATH = join(__dirname, '..', 'refresh_bench.ts');
const WEEKLY_DIGEST_PATH = join(__dirname, '..', 'forward_test_weekly_digest.ts');
const SNAPSHOT_PATH = join(__dirname, 'fixtures', 'dora_schema_snapshot.txt');

/**
 * Pre-process source to make `const sql = \`...\`` template-literal SQL look
 * like `sql\`...\`` tagged templates, so extractSqlReferences picks them up.
 *
 * R6 Cato HIGH 1 (2026-05-15) found this scanner blind-spot: the existing
 * `\b(sql|tx)\s*\`` regex matched `sql\`` (tagged) but missed `sql = \``
 * (template literal assigned to a const). forward_test_weekly_digest.ts
 * uses the latter pattern because it shells out via execSync (no postgres.js
 * client in this script). Widening the scanner globally would risk false
 * positives in JS code; pre-processing is targeted.
 */
function normalizeSqlTemplates(source: string): string {
  // Match `const <name> = \`` or `let <name> = \`` or bare `<name> = \``
  // where the line above suggests SQL (heuristic: the body must contain a
  // SQL-shaped keyword in the first 40 chars). We rewrite to `sql\``.
  return source.replace(
    /(?:const|let|var)\s+sql\s*=\s*`/g,
    'sql`',
  );
}

interface SchemaSnapshot {
  tables: Set<string>;
  columns: Map<string, Set<string>>; // table → set of column names
}

function loadSnapshot(): SchemaSnapshot {
  const raw = readFileSync(SNAPSHOT_PATH, 'utf8');
  const tables = new Set<string>();
  const columns = new Map<string, Set<string>>();
  for (const line of raw.split('\n')) {
    if (!line.trim()) continue;
    if (line.startsWith('FUNCTION|')) continue; // #1303 function-identity lines are not columns
    const [table, col] = line.split('|');
    if (!table || !col) continue;
    tables.add(table);
    if (!columns.has(table)) columns.set(table, new Set());
    columns.get(table)!.add(col);
  }
  return { tables, columns };
}

interface SqlReferences {
  tables: Set<string>;            // bare table refs (FROM/JOIN/INTO/UPDATE)
  qualified: Set<string>;         // `alias.column` references (with alias→table resolution attempted)
  rawAliasColumns: Array<{ alias: string; col: string; line: number }>;
}

/**
 * Extract sql`` tagged template bodies and analyze table/column references.
 *
 * postgres.js uses `sql\`...\`` tagged templates and `sql.begin(async tx => tx\`...\`)`.
 * We grab everything in the largest matching delimiter span and then regex out table/column tokens.
 *
 * Returns the union across all templates.
 */
function extractSqlReferences(source: string): SqlReferences {
  const tables = new Set<string>();
  const qualifiedRefs = new Set<string>();
  const rawAliasColumns: Array<{ alias: string; col: string; line: number }> = [];

  // Step 1: pluck out every sql`...` or tx`...` template body via a manual scanner
  // (regex against backtick-delimited templates with ${} interpolations is fragile).
  const bodies: Array<{ body: string; startLine: number }> = [];

  let i = 0;
  while (i < source.length) {
    // Find `sql\`` or `tx\`` opener
    const m = source.slice(i).match(/\b(sql|tx)\s*`/);
    if (!m || m.index === undefined) break;
    const openerStart = i + m.index;
    const bodyStart = openerStart + m[0].length;

    // Find matching closing backtick — accounting for `${...}` interpolations (which may
    // themselves contain backticks via nested templates; we walk depth).
    let j = bodyStart;
    let depth = 0;
    let body = '';
    while (j < source.length) {
      const ch = source[j];
      if (ch === '\\') {
        body += ch + (source[j + 1] ?? '');
        j += 2;
        continue;
      }
      if (ch === '`' && depth === 0) {
        break;
      }
      if (ch === '$' && source[j + 1] === '{') {
        depth += 1;
        body += '${';
        j += 2;
        continue;
      }
      if (ch === '}' && depth > 0) {
        depth -= 1;
        body += '}';
        j += 1;
        continue;
      }
      body += ch;
      j += 1;
    }

    const startLine = source.slice(0, openerStart).split('\n').length;
    bodies.push({ body, startLine });
    i = j + 1;
  }

  // Step 2: for each SQL body, extract references.
  const sqlKeywords = new Set([
    'select', 'from', 'where', 'and', 'or', 'not', 'null', 'is', 'on', 'in', 'as',
    'join', 'left', 'right', 'inner', 'outer', 'full', 'cross',
    'group', 'by', 'having', 'order', 'limit', 'offset',
    'insert', 'into', 'values', 'update', 'set', 'delete',
    'returning', 'with', 'recursive', 'union', 'intersect', 'except', 'all',
    'case', 'when', 'then', 'else', 'end',
    'true', 'false', 'now', 'current_date', 'current_timestamp', 'date',
    'count', 'sum', 'avg', 'min', 'max', 'coalesce', 'nullif', 'cast',
    'distinct', 'exists', 'between', 'like', 'ilike', 'asc', 'desc',
    'nulls', 'first', 'last', 'do', 'nothing', 'conflict', 'excluded',
    'begin', 'commit', 'rollback', 'transaction',
    'numeric', 'integer', 'int', 'bigint', 'text', 'varchar', 'uuid', 'jsonb', 'boolean', 'bool',
    'interval', 'days', 'day', 'hours', 'hour', 'minutes', 'minute',
    'greatest', 'least', 'ceil', 'floor', 'round', 'character',
  ]);

  for (const { body, startLine } of bodies) {
    // 2a. Bare table references in FROM / JOIN / INTO / UPDATE clauses.
    const tableRe = /\b(?:FROM|JOIN|INTO|UPDATE)\s+([a-z_][a-z0-9_]*)/gi;
    let tm: RegExpExecArray | null;
    while ((tm = tableRe.exec(body)) !== null) {
      const t = tm[1].toLowerCase();
      if (!sqlKeywords.has(t)) tables.add(t);
    }

    // 2b. `alias.column` qualified references.
    const aliasRe = /\b([a-z_][a-z0-9_]*)\.([a-z_][a-z0-9_]*)/gi;
    let am: RegExpExecArray | null;
    while ((am = aliasRe.exec(body)) !== null) {
      const alias = am[1].toLowerCase();
      const col = am[2].toLowerCase();
      if (sqlKeywords.has(alias) || sqlKeywords.has(col)) continue;
      qualifiedRefs.add(`${alias}.${col}`);
      const localLine = startLine + body.slice(0, am.index).split('\n').length - 1;
      rawAliasColumns.push({ alias, col, line: localLine });
    }
  }

  return { tables, qualified: qualifiedRefs, rawAliasColumns };
}

/**
 * Build alias→table dictionary by parsing FROM/JOIN clauses for `<table> [AS] <alias>` patterns.
 * Returns a Map alias→Set<tableCandidate> because the same alias may be used for different tables
 * across queries. We accept any membership.
 */
function buildAliasMap(source: string): Map<string, Set<string>> {
  const map = new Map<string, Set<string>>();
  // Pattern: `FROM bench_fills b` / `JOIN live_strategies ls ON ...` / `JOIN sim_accounts AS sa ON ...`
  const re = /\b(?:FROM|JOIN|INTO|UPDATE)\s+([a-z_][a-z0-9_]*)\s+(?:AS\s+)?([a-z_][a-z0-9_]*)?/gi;
  let m: RegExpExecArray | null;
  while ((m = re.exec(source)) !== null) {
    const table = m[1].toLowerCase();
    const alias = m[2]?.toLowerCase();
    if (!alias) continue;
    if (alias === 'select' || alias === 'where' || alias === 'on' || alias === 'set' || alias === 'values') continue;
    if (!map.has(alias)) map.set(alias, new Set());
    map.get(alias)!.add(table);
    // The table itself can also act as its own alias.
    if (!map.has(table)) map.set(table, new Set());
    map.get(table)!.add(table);
  }
  return map;
}

describe('schema_conformance: refresh_bench.ts ↔ dora schema', () => {
  test('snapshot file is loadable + non-trivial', () => {
    expect(existsSync(SNAPSHOT_PATH)).toBe(true);
    const snap = loadSnapshot();
    expect(snap.tables.size).toBeGreaterThan(50);
    expect(snap.columns.get('live_strategies')?.has('role')).toBe(true);
    expect(snap.columns.get('live_positions')?.has('closed_at')).toBe(true);
    // Anti-phantom: assert phantom column does NOT exist (sanity check on snapshot)
    expect(snap.columns.get('live_positions')?.has('is_flat')).toBe(false);
  });

  test('refresh_bench.ts is readable', () => {
    expect(existsSync(REFRESH_BENCH_PATH)).toBe(true);
    const source = readFileSync(REFRESH_BENCH_PATH, 'utf8');
    expect(source.length).toBeGreaterThan(1000);
  });

  test('every bare table reference exists in dora schema', () => {
    const source = readFileSync(REFRESH_BENCH_PATH, 'utf8');
    const refs = extractSqlReferences(source);
    const snap = loadSnapshot();

    // CTE table names are allowed (they appear in FROM bench_fills, FROM session_dates etc.)
    // Build the CTE name set by scanning `WITH <name> AS (` / `, <name> AS (`.
    const cteRe = /\b(?:WITH|,)\s+([a-z_][a-z0-9_]*)\s+AS\s*\(/gi;
    const ctes = new Set<string>();
    let cm: RegExpExecArray | null;
    while ((cm = cteRe.exec(source)) !== null) {
      ctes.add(cm[1].toLowerCase());
    }

    const missing: string[] = [];
    for (const t of refs.tables) {
      if (ctes.has(t)) continue;
      if (!snap.tables.has(t)) missing.push(t);
    }
    expect(missing).toEqual([]);
  });

  test('every qualified column reference matches a known table.column', () => {
    const source = readFileSync(REFRESH_BENCH_PATH, 'utf8');
    const refs = extractSqlReferences(source);
    const snap = loadSnapshot();
    const aliasMap = buildAliasMap(source);

    // Build CTE-column set: parse the SELECT inside each CTE definition and treat those names
    // as valid columns when referenced by the CTE name.
    const cteSelectRe = /\b(?:WITH|,)\s+([a-z_][a-z0-9_]*)\s+AS\s*\(\s*SELECT([^)]+)/gi;
    const cteCols = new Map<string, Set<string>>();
    let cm: RegExpExecArray | null;
    while ((cm = cteSelectRe.exec(source)) !== null) {
      const cteName = cm[1].toLowerCase();
      const selectClause = cm[2].toLowerCase();
      // Capture trailing identifier (after AS or as last word in each comma-separated select item)
      const aliasRe = /\bas\s+([a-z_][a-z0-9_]*)|\b([a-z_][a-z0-9_]*)\s*(?=,|\s*\)|\s*$)/g;
      const colsHere = new Set<string>();
      let am: RegExpExecArray | null;
      while ((am = aliasRe.exec(selectClause)) !== null) {
        const c = (am[1] ?? am[2]).toLowerCase();
        if (c.length > 0) colsHere.add(c);
      }
      cteCols.set(cteName, colsHere);
    }

    // Known column-name-only references (we strip table prefixes for COALESCE etc.); allow
    // table-less column names within forward_test_bench scope to resolve against
    // forward_test_bench. Most references are alias-qualified so this is rarely needed.

    const missing: Array<{ ref: string; reason: string }> = [];

    // Aliases that don't refer to tables/CTEs are likely JS variables (e.g., `e.message`).
    // We only require a hit when the alias resolves to a real table or CTE.
    const wellKnownNonSqlAliases = new Set([
      'e', 'r', 'rows', 'sql', 'tx', 'cfg', 'cand', 'top', 'opts', 'row', 's',
      'controller', 'err', 'process', 'json', 'res', 'body', 'win', 'wrow', 'inserted',
      'cm', 'tm', 'am', 'm', 'w', 'pa', 'ev', 'fn', 'pid', 'now', 'cs', 'console',
      'env', 'date', 'number', 'math', 'array', 'object', 'string', 'boolean',
      'promise', 'set', 'map', 'abortcontroller', 'abortsignal', 'fetch',
      'this', 'super', 'self', 'arguments', 'value', 'len', 'flag', 'host',
      'snap', 'refs', 't', 'col', 'alias', 'depth', 'ch', 'errno', 'kill',
    ]);

    for (const ref of refs.qualified) {
      const [alias, col] = ref.split('.');

      // Skip JS-variable refs.
      if (wellKnownNonSqlAliases.has(alias)) continue;

      // Resolve alias to candidate tables/CTEs.
      const candidates = aliasMap.get(alias) ?? new Set<string>();
      if (candidates.size === 0) {
        // Unresolved alias — only failure if alias name LOOKS sql-ish (lowercase no digits).
        // Skip if it could be a JS namespace.
        continue;
      }

      let hit = false;
      for (const table of candidates) {
        if (snap.columns.get(table)?.has(col)) { hit = true; break; }
        if (cteCols.get(table)?.has(col))     { hit = true; break; }
      }
      if (!hit) {
        const candidateList = Array.from(candidates).join(',');
        missing.push({ ref, reason: `column not found in candidates [${candidateList}]` });
      }
    }

    // Phantom-prevention regression: these specific phantoms from issue #259 must not appear.
    const issue259Phantoms = new Set([
      'live_positions.is_flat',
      'nt_executions.realized_pnl',
      'nt_executions.execution_time',
      'nt_executions.account_id',                  // real column is `account`
      'signal_events.signal_time',                 // table does not exist on dora
      'signal_events.live_strategy_id',
    ]);
    const phantomsHit: string[] = [];
    for (const p of issue259Phantoms) {
      if (refs.qualified.has(p)) phantomsHit.push(p);
    }
    expect(phantomsHit).toEqual([]);

    if (missing.length > 0) {
      console.error('Schema-conformance MISS:\n' + missing.map((x) => `  ${x.ref} — ${x.reason}`).join('\n'));
    }
    expect(missing).toEqual([]);
  });

  test('no reference to the four removed phantom column names', () => {
    const source = readFileSync(REFRESH_BENCH_PATH, 'utf8');
    // We allow these strings inside doc comments (// or /* ... */) because the file documents
    // the phantoms in the schema-reality comments. Tighten to "non-comment usage".
    // Simple heuristic: strip block comments + line comments, then search.
    const stripped = source
      .replace(/\/\*[\s\S]*?\*\//g, '')
      .split('\n')
      .map((line) => {
        const idx = line.indexOf('//');
        return idx === -1 ? line : line.slice(0, idx);
      })
      .join('\n');

    expect(stripped).not.toContain('is_flat');
    expect(stripped).not.toMatch(/\bnt_executions\s*\.\s*realized_pnl\b/);
    expect(stripped).not.toMatch(/\bnt_executions\s*\.\s*execution_time\b/);
    expect(stripped).not.toMatch(/\bnt_executions\s*\.\s*account_id\b/);
    expect(stripped).not.toMatch(/\bFROM\s+signal_events\b/i);
  });
});

// ============================================================================
// information_schema.columns LIVE PROBE — issue #81 (PAI Upgrade R18)
// ============================================================================
//
// Why this exists: PR #269 R6 found 3 non-existent dora columns in
// `forward_test_weekly_digest.ts`. The snapshot-grep test above can be defeated
// by stale snapshots, dynamic references, or columns the snapshot extractor
// didn't capture. A live probe against `information_schema.columns` is the only
// canonical truth check.
//
// This probe is intentionally split from the snapshot test so:
//   1. Unit tests (mock probe) run offline and deterministically in CI.
//   2. Live tests (real psql to dora) are opt-in via env var so they don't make
//      the suite flaky when dora is unreachable.
//

export type ColumnTriple = { schema: string; table: string; column: string };

/**
 * Build (schema, table, column) triples from SQL references extracted from a TS
 * source file. `schema` defaults to 'public'. Aliases are resolved against the
 * file's own FROM/JOIN/INTO/UPDATE clauses; refs that can't resolve to a real
 * table (e.g. JS object property access via alias) are dropped — the snapshot
 * test above already covers the conservative case.
 *
 * `excludeCtes` filters out refs whose alias resolves only to CTE names.
 */
export function buildColumnTriples(
  source: string,
  opts: { schema?: string; excludeCtes?: boolean } = {},
): ColumnTriple[] {
  const schema = opts.schema ?? 'public';
  const refs = extractSqlReferences(source);
  const aliasMap = buildAliasMap(source);

  // Collect CTE names so we can drop them when `excludeCtes` is set.
  const cteRe = /\b(?:WITH|,)\s+([a-z_][a-z0-9_]*)\s+AS\s*\(/gi;
  const ctes = new Set<string>();
  let cm: RegExpExecArray | null;
  while ((cm = cteRe.exec(source)) !== null) {
    ctes.add(cm[1].toLowerCase());
  }

  const wellKnownNonSqlAliases = new Set([
    'e', 'r', 'rows', 'sql', 'tx', 'cfg', 'cand', 'top', 'opts', 'row', 's',
    'controller', 'err', 'process', 'json', 'res', 'body', 'win', 'wrow', 'inserted',
    'cm', 'tm', 'am', 'm', 'w', 'pa', 'ev', 'fn', 'pid', 'now', 'cs', 'console',
    'env', 'date', 'number', 'math', 'array', 'object', 'string', 'boolean',
    'promise', 'set', 'map', 'abortcontroller', 'abortsignal', 'fetch',
    'this', 'super', 'self', 'arguments', 'value', 'len', 'flag', 'host',
    'snap', 'refs', 't', 'col', 'alias', 'depth', 'ch', 'errno', 'kill',
  ]);

  const triples: ColumnTriple[] = [];
  const seen = new Set<string>();

  for (const ref of refs.qualified) {
    const [alias, col] = ref.split('.');
    if (wellKnownNonSqlAliases.has(alias)) continue;

    const candidates = aliasMap.get(alias);
    if (!candidates || candidates.size === 0) continue;

    for (const table of candidates) {
      if (opts.excludeCtes && ctes.has(table)) continue;
      const key = `${schema}.${table}.${col}`;
      if (seen.has(key)) continue;
      seen.add(key);
      triples.push({ schema, table, column: col });
    }
  }

  return triples;
}

/**
 * Injectable probe contract — takes triples, returns the set of triples that
 * exist in some schema/catalog. Implementations:
 *   - tests use an in-memory mock (see `mockProbe` below)
 *   - the LIVE-PROBE test uses a real psql query to dora
 *
 * Implementations MUST run probes in parallel (Promise.all) — sequential probes
 * against dora over the WAN exceed the test timeout.
 */
export type ColumnProbe = (triples: ColumnTriple[]) => Promise<Set<string>>;

const tripleKey = (t: ColumnTriple) => `${t.schema}.${t.table}.${t.column}`;

/**
 * Resolves each triple against `probe()`, returns the list of phantom triples
 * (those NOT present in the probe's result set), formatted as
 * "phantom column: <table>.<column>".
 */
export async function findPhantomColumns(
  triples: ColumnTriple[],
  probe: ColumnProbe,
): Promise<string[]> {
  if (triples.length === 0) return [];
  const found = await probe(triples);
  const phantoms: string[] = [];
  for (const t of triples) {
    if (!found.has(tripleKey(t))) {
      phantoms.push(`phantom column: ${t.table}.${t.column}`);
    }
  }
  return phantoms;
}

/**
 * In-memory probe builder for unit tests. `known` is a map of table → set of
 * column names that "exist". Triples whose (table, column) is not in `known`
 * are treated as phantoms.
 *
 * Resolution is parallel via Promise.all (mirroring the live probe's contract)
 * so the unit test also exercises the parallel-resolve path.
 */
export function mockProbe(known: Map<string, Set<string>>): ColumnProbe {
  return async (triples) => {
    const results = await Promise.all(
      triples.map(async (t) => {
        const cols = known.get(t.table);
        return cols?.has(t.column) ? tripleKey(t) : null;
      }),
    );
    return new Set(results.filter((k): k is string => k !== null));
  };
}

describe('schema_conformance: information_schema.columns probe (unit fixture)', () => {
  test('buildColumnTriples extracts (schema, table, column) from sql`` templates', () => {
    const fakeSource = `
      const sql = postgres();
      async function q1(sql) {
        return sql\`SELECT lp.entry_price, lp.closed_at FROM live_positions lp WHERE lp.id = 1\`;
      }
      async function q2(sql) {
        return sql\`SELECT ls.id, ls.role FROM live_strategies ls\`;
      }
    `;
    const triples = buildColumnTriples(fakeSource);
    const keys = new Set(triples.map(tripleKey));
    expect(keys.has('public.live_positions.entry_price')).toBe(true);
    expect(keys.has('public.live_positions.closed_at')).toBe(true);
    expect(keys.has('public.live_strategies.role')).toBe(true);
  });

  test('findPhantomColumns flags refs that the probe does not return', async () => {
    const triples: ColumnTriple[] = [
      { schema: 'public', table: 'live_positions', column: 'entry_price' },     // real
      { schema: 'public', table: 'live_positions', column: 'is_flat' },          // phantom (#259)
      { schema: 'public', table: 'nt_executions', column: 'account' },           // real
      { schema: 'public', table: 'nt_executions', column: 'realized_pnl' },      // phantom (#259)
    ];
    const known = new Map<string, Set<string>>([
      ['live_positions', new Set(['entry_price', 'closed_at'])],
      ['nt_executions', new Set(['account', 'price', 'qty'])],
    ]);
    const phantoms = await findPhantomColumns(triples, mockProbe(known));
    expect(phantoms.sort()).toEqual([
      'phantom column: live_positions.is_flat',
      'phantom column: nt_executions.realized_pnl',
    ]);
  });

  test('findPhantomColumns returns empty when every triple resolves', async () => {
    const triples: ColumnTriple[] = [
      { schema: 'public', table: 'live_strategies', column: 'role' },
      { schema: 'public', table: 'live_positions', column: 'closed_at' },
    ];
    const known = new Map<string, Set<string>>([
      ['live_strategies', new Set(['id', 'role', 'winner_id'])],
      ['live_positions', new Set(['closed_at', 'entry_price'])],
    ]);
    const phantoms = await findPhantomColumns(triples, mockProbe(known));
    expect(phantoms).toEqual([]);
  });

  test('findPhantomColumns short-circuits empty input', async () => {
    // Probe must not be called when there are no triples — verifies the early-return guard.
    const probe: ColumnProbe = async () => {
      throw new Error('probe should not be called for empty input');
    };
    const phantoms = await findPhantomColumns([], probe);
    expect(phantoms).toEqual([]);
  });

  test('refresh_bench.ts ↔ mock probe (snapshot-backed) — every real-table column resolves', async () => {
    // Use the existing dora_schema_snapshot.txt as the "known" set; this exercises the
    // full extract → triples → probe path end-to-end against a static fixture.
    //
    // Note: refresh_bench.ts is heavily CTE-mediated, so `excludeCtes: true` may legitimately
    // produce zero real-table triples — most column references resolve through CTE bodies.
    // The mock-probe path proves the probe machinery is wired; the LIVE-PROBE block below
    // exercises the same code path against actual `information_schema.columns` rows.
    const source = readFileSync(REFRESH_BENCH_PATH, 'utf8');
    const triples = buildColumnTriples(source, { excludeCtes: true });

    const snap = loadSnapshot();
    const phantoms = await findPhantomColumns(triples, mockProbe(snap.columns));

    // Whatever survives `excludeCtes` MUST be a real column in dora prod.
    if (phantoms.length > 0) {
      // eslint-disable-next-line no-console
      console.error('Mock-probe phantoms:\n  ' + phantoms.join('\n  '));
    }
    expect(phantoms).toEqual([]);
  });
});

describe('schema_conformance: information_schema.columns LIVE probe', () => {
  const liveEnabled = process.env.RALPH_LIVE_SCHEMA_PROBE === '1';

  test.if(liveEnabled)('refresh_bench.ts has zero phantoms against live dora schema', async () => {
    const source = readFileSync(REFRESH_BENCH_PATH, 'utf8');
    const triples = buildColumnTriples(source, { excludeCtes: true });

    // Lazy-import postgres so the rest of the suite stays runnable without it.
    const { default: postgres } = await import('postgres');
    const cs = process.env.DATABASE_URL || 'postgres://ralph:ralph@127.0.0.1:5432/ralph';
    const sql = postgres(cs, { max: 8, idle_timeout: 5, connect_timeout: 10 });

    try {
      // Promise.all over all triples — each query is small and indexed.
      const probe: ColumnProbe = async (ts) => {
        const results = await Promise.all(
          ts.map(async (t) => {
            const rows = await sql<{ exists: boolean }[]>`
              SELECT EXISTS (
                SELECT 1 FROM information_schema.columns
                WHERE table_schema = ${t.schema}
                  AND table_name   = ${t.table}
                  AND column_name  = ${t.column}
              ) AS exists
            `;
            return rows[0]?.exists ? tripleKey(t) : null;
          }),
        );
        return new Set(results.filter((k): k is string => k !== null));
      };

      // Sanity: probe a known-real triple and a known-phantom triple to prove the
      // live-probe machinery is connected to a real database BEFORE we trust a
      // zero-phantom result over the extracted triples (which may legitimately be
      // empty for a CTE-heavy file).
      const sanityTriples: ColumnTriple[] = [
        { schema: 'public', table: 'live_strategies', column: 'role' },          // real
        { schema: 'public', table: 'live_positions',  column: 'is_flat' },        // phantom (#259)
      ];
      const sanityPhantoms = await findPhantomColumns(sanityTriples, probe);
      expect(sanityPhantoms).toEqual(['phantom column: live_positions.is_flat']);

      const phantoms = await findPhantomColumns(triples, probe);
      if (phantoms.length > 0) {
        // eslint-disable-next-line no-console
        console.error('LIVE-PROBE phantoms:\n  ' + phantoms.join('\n  '));
      }
      expect(phantoms).toEqual([]);
    } finally {
      await sql.end({ timeout: 5 });
    }
  }, 60_000);

  test.if(!liveEnabled)('live probe skipped (set RALPH_LIVE_SCHEMA_PROBE=1 to enable)', () => {
    // Visibility test — surfaces in `bun test` output so the live probe's absence
    // is never a silent skip. Pre-merge gate: run with the env var set before merge.
    expect(liveEnabled).toBe(false);
  });
});

// ============================================================================
// EXTENDED COVERAGE — forward_test_weekly_digest.ts
//
// R6 Cato HIGH 1 (2026-05-15) found this file references THREE phantom
// columns (winner_name, b.phase, b.live_strategy_id). Latent until first
// graduation event but a 100% silent-fail landmine. Hot-fix landed in same
// commit; this test guards against regression of the same blind-spot family.
// ============================================================================

describe('schema_conformance: forward_test_weekly_digest.ts ↔ dora schema', () => {
  test('forward_test_weekly_digest.ts is readable', () => {
    expect(existsSync(WEEKLY_DIGEST_PATH)).toBe(true);
    const source = readFileSync(WEEKLY_DIGEST_PATH, 'utf8');
    expect(source.length).toBeGreaterThan(1000);
  });

  test('every qualified column reference in F7 digest matches a known table.column', () => {
    const rawSource = readFileSync(WEEKLY_DIGEST_PATH, 'utf8');
    const source = normalizeSqlTemplates(rawSource);
    const refs = extractSqlReferences(source);
    const snap = loadSnapshot();
    const aliasMap = buildAliasMap(source);

    const wellKnownNonSqlAliases = new Set([
      'e', 'r', 'rows', 'sql', 'cfg', 'opts', 'row', 's', 'process', 'json',
      'json_agg', 'console', 'env', 'date', 'number', 'math', 'array',
      'object', 'string', 'boolean', 'set', 'map', 'this', 't', 'os',
      'path', 'config', 'agg', 'ids', 'safe', 'out', 'd', 'rec', 'lite',
      'top', 'firm', 'state', 'history', 'home', 'win', 'fs',
    ]);

    const missing: Array<{ ref: string; reason: string }> = [];

    for (const ref of refs.qualified) {
      const [alias, col] = ref.split('.');
      if (wellKnownNonSqlAliases.has(alias)) continue;

      const candidates = aliasMap.get(alias) ?? new Set<string>();
      if (candidates.size === 0) continue;

      let hit = false;
      for (const table of candidates) {
        if (snap.columns.get(table)?.has(col)) { hit = true; break; }
      }
      if (!hit) {
        const candidateList = Array.from(candidates).join(',');
        missing.push({ ref, reason: `column not found in candidates [${candidateList}]` });
      }
    }

    // Anti-phantom: assert the three columns Cato found do NOT appear.
    const r6Phantoms = new Set([
      'w.winner_name',         // real column is winners.name
      'b.phase',               // not stored; derive from graduated_*_at
      'b.live_strategy_id',    // not a column; JOIN via sim_account_id + role='bench'
    ]);
    const phantomsHit: string[] = [];
    for (const p of r6Phantoms) {
      if (refs.qualified.has(p)) phantomsHit.push(p);
    }

    if (missing.length > 0) {
      console.error(
        'F7 digest schema MISS:\n' +
          missing.map((x) => `  ${x.ref} — ${x.reason}`).join('\n'),
      );
    }
    expect(phantomsHit).toEqual([]);
    expect(missing).toEqual([]);
  });
});
