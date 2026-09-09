#!/usr/bin/env bun
/**
 * schema-snapshot-refresh.ts
 *
 * Weekly drift detector for scripts/__tests__/fixtures/dora_schema_snapshot.txt.
 *
 * The schema_conformance.test.ts asserts that every table.column reference in
 * scripts/refresh_bench.ts exists in the committed snapshot. As new migrations
 * land on dora, the snapshot drifts out of date and the test slowly turns into
 * noise — "phantom column" detection only works if the snapshot reflects reality.
 *
 * This script:
 *   1. Dumps live `information_schema.columns` + pg_proc function identities
 *      from dora's public schema as the `postgres` superuser (locally if
 *      running on the box; via `ssh dora` otherwise). Superuser is REQUIRED:
 *      role ralph is deliberately REVOKEd on the activation-gating tables, and
 *      an as-ralph dump misreports them as removed drift (#1764).
 *   2. Diffs the live dump against the committed snapshot file.
 *   3. On drift: POSTs Telegram alert with summary (N added, M removed, samples)
 *      and exits 1.
 *   4. On no-drift: exits 0 silently.
 *
 * Cron: scripts/ralph-schema-snapshot-refresh.{service,timer}
 *       Sunday 04:00 UTC (clear of all existing timers per FU-2026-05-22).
 *
 * Source: docs/GOTCHAS.md #81 (silent cron failure) + feedback memo
 *         `feedback_curl_silent_telegram_failure.md` (HTTP status checking).
 *         schema_conformance.test.ts inline header documents the manual psql
 *         dump invocation — this script automates the same query.
 *
 * Resolution path on drift: operator runs the documented refresh command from
 * scripts/__tests__/schema_conformance.test.ts header and opens a PR.
 * Auto-PR was rejected in scope per issue #263 ("Telegram preferred — simpler").
 */

import { spawnSync } from 'node:child_process';
import { readFileSync, existsSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { hostname } from 'node:os';

const __dirname = dirname(fileURLToPath(import.meta.url));
const PROJECT_ROOT = join(__dirname, '..');
const SNAPSHOT_PATH = join(
  PROJECT_ROOT,
  'scripts',
  '__tests__',
  'fixtures',
  'dora_schema_snapshot.txt',
);

const DRY_RUN = process.argv.includes('--dry-run');
const VERBOSE = process.argv.includes('--verbose');

// Locality detection. RALPH_DB_LOCAL=1 is set by the systemd service on ralph-live:
// that box's hostname is vps-20eea485, NOT "dora", so the hostname check alone never
// selects the local branch in production and the unit would ssh-to-self (#1303).
// The hostname fallback covers any legacy box literally named dora; Mac dev runs
// (neither condition true) shell out via `ssh dora`.
const ON_DORA = process.env.RALPH_DB_LOCAL === '1' || hostname() === 'dora';

// Telegram creds — wrapper script also reads .env via systemd EnvironmentFile,
// but allow process-env injection for stub-harness testing.
const TG_TOKEN = process.env.TELEGRAM_BOT_TOKEN ?? '';
const TG_CHAT = process.env.TELEGRAM_CHAT_ID ?? '';

// Verbatim SELECT from scripts/__tests__/schema_conformance.test.ts header
// (the file the snapshot anchors). Keeping it byte-identical means a manual
// snapshot refresh and an automated drift detection use the same source query.
const DUMP_SQL = [
  "SELECT table_name || '|' || column_name || '|' || data_type",
  "FROM information_schema.columns",
  "WHERE table_schema='public'",
  'ORDER BY table_name, column_name',
].join(' ');

const FUNCTION_LINE_PREFIX = 'FUNCTION|';

// pg_proc identity dump — the half information_schema.columns cannot see (#1303).
// prokind='f' matches the 93 plain functions in public; identity_arguments is part of
// the key so a signature change or a dropped OVERLOAD is loud, not silently collapsed.
const FUNCTION_DUMP_SQL = [
  "SELECT 'FUNCTION|' || p.proname || '|' || pg_get_function_identity_arguments(p.oid)",
  'FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace',
  "WHERE n.nspname='public' AND p.prokind='f'",
  'ORDER BY p.proname, pg_get_function_identity_arguments(p.oid)',
].join(' ');

export interface SnapshotRow {
  table: string;
  column: string;
  type: string;
  raw: string;
}

export interface FunctionRow {
  proname: string;
  args: string;
  raw: string;
}

export function parseSnapshot(blob: string): {
  columns: Map<string, SnapshotRow>;
  functions: Map<string, FunctionRow>;
} {
  // Columns are keyed by "table|column"; functions by "proname(args)" so overloads remain distinct.
  const columns = new Map<string, SnapshotRow>();
  const functions = new Map<string, FunctionRow>();
  for (const line of blob.split('\n')) {
    const trimmed = line.trim();
    if (!trimmed) continue;

    if (line.startsWith(FUNCTION_LINE_PREFIX)) {
      const [, proname, ...argParts] = line.split('|');
      const args = argParts.join('|');
      if (proname === undefined) continue;
      functions.set(`${proname}(${args})`, { proname, args, raw: line });
      continue;
    }

    const parts = trimmed.split('|');
    if (parts.length < 3) continue;
    const [table, column, ...typeParts] = parts;
    const type = typeParts.join('|'); // defensive — types can theoretically contain |, never seen in practice
    const key = `${table}|${column}`;
    columns.set(key, { table, column, type, raw: `${table}|${column}|${type}` });
  }
  return { columns, functions };
}

function dumpLiveSchema(): string {
  // psql -A (unaligned), -F'|' (delim), -t (tuples-only), -c (both queries).
  // Returns blob exactly matching dora_schema_snapshot.txt format.
  //
  // MUST run as the `postgres` superuser (sudo -n -u postgres, peer auth over the
  // unix socket — no password). Issue #1764: migrate_2026-08-05 deliberately
  // REVOKEs ALL on campaign_activation_controller_runs / controller_state /
  // drill_sessions from role ralph (activation gating is reachable only via
  // SECURITY DEFINER functions). information_schema.columns filters out
  // tables the calling role cannot see, so an as-ralph dump reports those
  // tables as "removed" drift forever. The snapshot is defined as the full
  // prod schema, which only the superuser view captures. If passwordless
  // sudo is unavailable this fails loudly as exit 3 (psql dump failed).
  const psqlCmd = `sudo -n -u postgres psql -d ralph -A -F'|' -t -c "${DUMP_SQL}" -c "${FUNCTION_DUMP_SQL}"`;

  const result = ON_DORA
    ? spawnSync('bash', ['-c', psqlCmd], { encoding: 'utf8' })
    : spawnSync('ssh', ['dora', psqlCmd], { encoding: 'utf8' });

  if (result.status !== 0) {
    const err = result.stderr ?? String(result.error ?? 'unknown');
    throw new Error(
      `psql dump failed (status=${result.status}, on_dora=${ON_DORA}): ${err.slice(0, 500)}`,
    );
  }

  if (!result.stdout || result.stdout.trim().length === 0) {
    throw new Error('psql dump returned empty output — schema query unexpectedly empty');
  }

  return result.stdout;
}

export function diffSnapshots(
  live: Map<string, SnapshotRow>,
  committed: Map<string, SnapshotRow>,
): {
  added: SnapshotRow[];
  removed: SnapshotRow[];
  changed: Array<{ key: string; from: string; to: string }>;
} {
  const added: SnapshotRow[] = [];
  const removed: SnapshotRow[] = [];
  const changed: Array<{ key: string; from: string; to: string }> = [];

  for (const [key, liveRow] of live) {
    const committedRow = committed.get(key);
    if (!committedRow) {
      added.push(liveRow);
    } else if (committedRow.type !== liveRow.type) {
      changed.push({ key, from: committedRow.type, to: liveRow.type });
    }
  }

  for (const [key, committedRow] of committed) {
    if (!live.has(key)) removed.push(committedRow);
  }

  return { added, removed, changed };
}

export function diffFunctions(
  live: Map<string, FunctionRow>,
  committed: Map<string, FunctionRow>,
): { added: FunctionRow[]; removed: FunctionRow[] } {
  const added: FunctionRow[] = [];
  const removed: FunctionRow[] = [];

  for (const [key, liveRow] of live) {
    if (!committed.has(key)) added.push(liveRow);
  }

  for (const [key, committedRow] of committed) {
    if (!live.has(key)) removed.push(committedRow);
  }

  return { added, removed };
}

interface TgPostResult {
  ok: boolean;
  status: number;
  detail: string;
}

// notifierPath is injectable so tests can exercise the real stdin plumbing
// against a stub script (#1764: a raw-string `stdin:` makes Bun.spawn throw
// synchronously, so every drift alert since #1314 died as "network failure"
// and every drift run compounded into a CRITICAL exit-4 FAILED alert).
export async function postTelegram(
  text: string,
  notifierPath: string = join(__dirname, 'notify.sh'),
): Promise<TgPostResult> {
  if (!TG_TOKEN || !TG_CHAT) {
    return { ok: false, status: 0, detail: 'missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID' };
  }

  try {
    const notifier = Bun.spawn([
      notifierPath,
      '--type', 'schema_snapshot_drift',
      '--subject', 'dora',
      '--severity', 'WARNING',
      '--source', 'scripts/schema-snapshot-refresh.ts',
      '--message-stdin',
      '--parse-mode', 'none',
    ], {
      env: process.env,
      // Bun.spawn rejects a string stdin and throws synchronously — feed bytes
      // (same bug class as check_copy_trade_silent.ts, issue #1761).
      stdin: new TextEncoder().encode(text),
      stdout: 'ignore',
      stderr: 'inherit',
    });
    const exitCode = await notifier.exited;
    return exitCode === 0
      ? { ok: true, status: 200, detail: 'sent' }
      : { ok: false, status: 0, detail: `notify.sh exited ${exitCode}` };
  } catch (e) {
    return { ok: false, status: 0, detail: `network failure: ${(e as Error).message}` };
  }
}

export function formatDriftMessage(
  added: SnapshotRow[],
  removed: SnapshotRow[],
  changed: Array<{ key: string; from: string; to: string }>,
  functionsAdded: FunctionRow[],
  functionsRemoved: FunctionRow[],
): string {
  const lines: string[] = [];
  lines.push('⚠️ schema-snapshot DRIFT detected (dora vs scripts/__tests__/fixtures/dora_schema_snapshot.txt)');
  lines.push('');
  lines.push(`  +${added.length} added`);
  lines.push(`  -${removed.length} removed`);
  lines.push(`  ~${changed.length} type-changed`);
  lines.push('');

  const sample = (arr: string[], limit = 10): string[] =>
    arr.length <= limit ? arr : [...arr.slice(0, limit), `… (+${arr.length - limit} more)`];

  if (added.length > 0) {
    lines.push('Added:');
    for (const s of sample(added.map((r) => `  + ${r.table}.${r.column} (${r.type})`))) lines.push(s);
    lines.push('');
  }
  if (removed.length > 0) {
    lines.push('Removed:');
    for (const s of sample(removed.map((r) => `  - ${r.table}.${r.column} (${r.type})`))) lines.push(s);
    lines.push('');
  }
  if (changed.length > 0) {
    lines.push('Type-changed:');
    for (const s of sample(changed.map((c) => `  ~ ${c.key}: ${c.from} → ${c.to}`))) lines.push(s);
    lines.push('');
  }
  if (functionsAdded.length > 0) {
    lines.push('Functions added:');
    for (const s of sample(functionsAdded.map((f) => `  + ${f.proname}(${f.args})`))) lines.push(s);
    lines.push('');
  }
  if (functionsRemoved.length > 0) {
    lines.push('Functions REMOVED (a migration may be unapplied or a function was dropped — see #1303):');
    for (const s of sample(functionsRemoved.map((f) => `  - ${f.proname}(${f.args})`))) lines.push(s);
    lines.push('');
  }

  lines.push('Refresh: see the manual-refresh one-liner in the header of scripts/__tests__/schema_conformance.test.ts.');
  lines.push('Tracking: issues #263, #1303.');
  return lines.join('\n');
}

async function main(): Promise<number> {
  if (!existsSync(SNAPSHOT_PATH)) {
    console.error(`FATAL: snapshot file not found at ${SNAPSHOT_PATH}`);
    return 2;
  }

  const committedBlob = readFileSync(SNAPSHOT_PATH, 'utf8');
  const committed = parseSnapshot(committedBlob);
  if (committed.columns.size === 0) {
    console.error(`FATAL: committed snapshot parsed to zero rows — file may be corrupt at ${SNAPSHOT_PATH}`);
    return 2;
  }

  let live: ReturnType<typeof parseSnapshot>;
  try {
    const liveBlob = dumpLiveSchema();
    live = parseSnapshot(liveBlob);
  } catch (e) {
    console.error(`FATAL: ${(e as Error).message}`);
    return 3;
  }

  if (live.columns.size === 0) {
    console.error('FATAL: live schema parsed to zero rows — psql output unexpected');
    return 3;
  }

  // Sanity: dora schema has ~840 rows. If live has <50, something is wrong upstream.
  if (live.columns.size < 50) {
    console.error(`FATAL: live schema only has ${live.columns.size} rows (<50 floor) — refusing to compare`);
    return 3;
  }

  // A broken or permission-denied second -c must not masquerade as every function being dropped.
  if (committed.functions.size > 0 && live.functions.size === 0) {
    console.error('FATAL: function dump returned zero rows — refusing to report 93 phantom removals');
    return 3;
  }

  const { added, removed, changed } = diffSnapshots(live.columns, committed.columns);
  const { added: functionsAdded, removed: functionsRemoved } = diffFunctions(live.functions, committed.functions);
  const driftCount = added.length + removed.length + changed.length + functionsAdded.length + functionsRemoved.length;

  if (driftCount === 0) {
    if (VERBOSE) {
      console.log(`schema-snapshot OK — ${live.columns.size} rows match committed snapshot`);
    }
    return 0;
  }

  // Drift detected.
  const msg = formatDriftMessage(added, removed, changed, functionsAdded, functionsRemoved);
  console.error(msg);

  if (DRY_RUN) {
    console.error('--dry-run: skipping Telegram POST');
    return 1;
  }

  const tgResult = await postTelegram(msg);
  if (!tgResult.ok) {
    console.error(
      `FATAL: drift detected AND Telegram POST failed (status=${tgResult.status}): ${tgResult.detail}`,
    );
    // Compound failure — exit 4 so wrapper FAILED alert can distinguish from clean drift (1).
    return 4;
  }

  return 1; // exit non-zero on drift so systemd marks the unit failed and wrapper sends FAILED.
}

if (import.meta.main) {
  main()
    .then((code) => process.exit(code))
    .catch((e) => {
      console.error(`FATAL (uncaught): ${(e as Error).stack ?? String(e)}`);
      process.exit(5);
    });
}
