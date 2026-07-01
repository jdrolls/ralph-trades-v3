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
 *   1. Dumps live `information_schema.columns` from dora's public schema
 *      (locally if running on the box; via `ssh ralph-live` otherwise).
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
 * scripts/__tests__/schema_conformance.test.ts (lines 12-16) and opens a PR.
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

// Locality detection — same pattern as scripts/forward_test_weekly_digest.ts.
// On dora we hit local psql directly; on Mac we shell out via ssh.
const ON_DORA = hostname() === 'dora';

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

interface SnapshotRow {
  table: string;
  column: string;
  type: string;
  raw: string;
}

function parseRows(blob: string): Map<string, SnapshotRow> {
  // Map keyed by "table|column" so we can detect type-only changes too.
  const out = new Map<string, SnapshotRow>();
  for (const line of blob.split('\n')) {
    const trimmed = line.trim();
    if (!trimmed) continue;
    const parts = trimmed.split('|');
    if (parts.length < 3) continue;
    const [table, column, ...typeParts] = parts;
    const type = typeParts.join('|'); // defensive — types can theoretically contain |, never seen in practice
    const key = `${table}|${column}`;
    out.set(key, { table, column, type, raw: `${table}|${column}|${type}` });
  }
  return out;
}

function dumpLiveSchema(): string {
  // psql -A (unaligned), -F'|' (delim), -t (tuples-only), -c (single query).
  // Returns blob exactly matching dora_schema_snapshot.txt format.
  const psqlCmd = `PGPASSWORD=ralph psql -h localhost -U ralph -d ralph -A -F'|' -t -c "${DUMP_SQL}"`;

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

function diffSnapshots(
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

interface TgPostResult {
  ok: boolean;
  status: number;
  detail: string;
}

async function postTelegram(text: string): Promise<TgPostResult> {
  if (!TG_TOKEN || !TG_CHAT) {
    return { ok: false, status: 0, detail: 'missing TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID' };
  }

  // Follow feedback_curl_silent_telegram_failure.md: capture HTTP status, do
  // NOT trust curl exit code (curl returns 0 on 401/404/429/5xx).
  // Using fetch() with explicit status check is the cleanest equivalent.
  let res: Response;
  try {
    res = await fetch(`https://api.telegram.org/bot${TG_TOKEN}/sendMessage`, {
      method: 'POST',
      headers: { 'content-type': 'application/x-www-form-urlencoded' },
      body: new URLSearchParams({ chat_id: TG_CHAT, text }).toString(),
    });
  } catch (e) {
    return { ok: false, status: 0, detail: `network failure: ${(e as Error).message}` };
  }

  const body = await res.text();
  if (res.status < 200 || res.status >= 300) {
    return { ok: false, status: res.status, detail: body.slice(0, 300) };
  }
  return { ok: true, status: res.status, detail: 'sent' };
}

function formatDriftMessage(
  added: SnapshotRow[],
  removed: SnapshotRow[],
  changed: Array<{ key: string; from: string; to: string }>,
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

  lines.push('Refresh: see scripts/__tests__/schema_conformance.test.ts header (lines 12-16) for the one-liner.');
  lines.push('Tracking: issue #263.');
  return lines.join('\n');
}

async function main(): Promise<number> {
  if (!existsSync(SNAPSHOT_PATH)) {
    console.error(`FATAL: snapshot file not found at ${SNAPSHOT_PATH}`);
    return 2;
  }

  const committedBlob = readFileSync(SNAPSHOT_PATH, 'utf8');
  const committed = parseRows(committedBlob);
  if (committed.size === 0) {
    console.error(`FATAL: committed snapshot parsed to zero rows — file may be corrupt at ${SNAPSHOT_PATH}`);
    return 2;
  }

  let live: Map<string, SnapshotRow>;
  try {
    const liveBlob = dumpLiveSchema();
    live = parseRows(liveBlob);
  } catch (e) {
    console.error(`FATAL: ${(e as Error).message}`);
    return 3;
  }

  if (live.size === 0) {
    console.error('FATAL: live schema parsed to zero rows — psql output unexpected');
    return 3;
  }

  // Sanity: dora schema has ~840 rows. If live has <50, something is wrong upstream.
  if (live.size < 50) {
    console.error(`FATAL: live schema only has ${live.size} rows (<50 floor) — refusing to compare`);
    return 3;
  }

  const { added, removed, changed } = diffSnapshots(live, committed);
  const driftCount = added.length + removed.length + changed.length;

  if (driftCount === 0) {
    if (VERBOSE) {
      console.log(`schema-snapshot OK — ${live.size} rows match committed snapshot`);
    }
    return 0;
  }

  // Drift detected.
  const msg = formatDriftMessage(added, removed, changed);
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

main()
  .then((code) => process.exit(code))
  .catch((e) => {
    console.error(`FATAL (uncaught): ${(e as Error).stack ?? String(e)}`);
    process.exit(5);
  });
