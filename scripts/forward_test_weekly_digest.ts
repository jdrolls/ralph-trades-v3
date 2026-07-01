#!/usr/bin/env bun
/**
 * forward_test_weekly_digest.ts — F7 of the Forward-Test Pipeline
 *
 * Source spec: docs/forward-testing/PRD.md §7.8 (Learning Loop, Mon 12:00 UTC).
 * Source ISA:  ~/.claude/PAI/MEMORY/WORK/20260515-f4-through-f7-finishline/ISA.md
 *              ISCs ISC-81..ISC-87 + ISC-103..ISC-105.
 *
 * Behavior:
 *  1. Compute window: last 7 days (now - 7*86400*1000 ms).
 *  2. Read ~/.pai/MEMORY/LEARNING/forward_test/forward_test_learnings.jsonl.
 *     - Each line is a `RefreshSummary`-shaped record produced by appendLearning()
 *       in scripts/refresh_bench.ts (see §7.3 step 6 of PRD; actual on-disk
 *       schema differs from the §7.8 example which is per-event, not per-run).
 *     - File absent → graceful empty-data path: emit "🌱 no learnings yet" message.
 *  3. Filter records by ts >= window_start; aggregate per PRD §7.8:
 *       • top 5 backtest-over-optimistic strategies (gap_pct DESC, retire reason='decay')
 *       • graduation count per firm
 *       • retirement count per firm (broken out by reason)
 *       • average gap_pct trend (or "insufficient data" if 0 retirements)
 *  4. Query LIVE `forward_test_bench` (money-path DB on ralph-live) via `ssh ralph-live "psql ..."` for current
 *     bench state (current_testing / graduated / retired per firm + targets).
 *  5. POST single Telegram message (HTML, <1500 chars) via api.telegram.org.
 *  6. Write Markdown summary to ~/.pai/MEMORY/LEARNING/forward_test/weekly/<YYYY-MM-DD>.md.
 *
 * Exit codes:
 *  0 = success (or graceful empty-data path)
 *  1 = partial (Telegram POST failed but Markdown write succeeded)
 *  2 = fatal (postgres unreachable for live bench query)
 *
 * CLI flags:
 *  --window-days=N   override 7-day window (default: 7)
 *  --dry-run         print to stdout; do NOT POST Telegram or write Markdown
 *  --no-telegram     skip Telegram POST but still write Markdown
 *
 * Anti: do NOT add deps. Built-ins only (fs, child_process, path).
 * Anti: do NOT register the timer on dora — orchestrator deploys after R1-R4 finish.
 */

import { existsSync, mkdirSync, readFileSync, writeFileSync } from 'node:fs';
import { dirname } from 'node:path';
import { execSync } from 'node:child_process';

// ============================================================================
// TYPES — mirror the on-disk schema of forward_test_learnings.jsonl as written
// by appendLearning() in scripts/refresh_bench.ts (lines ~683-715).
// ============================================================================

type RetireReason =
  | 'decay'
  | 'timeout'
  | 'quarantine'
  | 'dll_breach'
  | 'rotated_out'
  | 'upstream_demoted';

type Phase = 'pa' | 'eval';

interface RetireDelta {
  bench_row_id: number;
  reason: RetireReason;
  was_graduated: boolean;
}

interface GraduationDelta {
  bench_row_id: number;
  phase: Phase;
}

interface EnrollmentResult {
  firm: string;
  phase: Phase;
  winner_id: string;
  sim_account_id: number;
  bench_row_id: number;
  status: 'enrolled' | 'skipped' | 'deferred';
  reason?: string;
}

interface RotationResult {
  firm: string;
  retired_bench_row_id: number;
  enrolled_winner_id: string;
  enrolled_bench_row_id: number;
}

interface LearningRecord {
  ts: string;
  command: string;
  dry_run: boolean;
  counts: {
    updates: number;
    retirements: number;
    enrollments: number;
    rotations: number;
    graduations: number;
    errors: number;
    bypass: number;
  };
  retirements: RetireDelta[];
  graduations: GraduationDelta[];
  enrollments: EnrollmentResult[];
  rotations: RotationResult[];
  errors: string[];
}

interface BenchRowLite {
  bench_row_id: number;
  firm: string;
  winner_name: string | null;
  phase: Phase;
  backtest_expectancy_per_trade: number | null;
  // Approximation of sim expectancy = total_pnl / sim_trade_count when both present.
  sim_expectancy_per_trade: number | null;
  forward_score_pa: number | null;
  forward_score_eval: number | null;
  retire_reason: RetireReason | null;
  retired_at: string | null;
}

interface FirmState {
  firm: string;
  current_testing: number;
  current_graduated: number;
  current_retired: number;
  target_bench_size: number;
}

// ============================================================================
// CLI PARSE
// ============================================================================

interface CliOpts {
  windowDays: number;
  dryRun: boolean;
  noTelegram: boolean;
}

function parseCli(argv: string[]): CliOpts {
  const opts: CliOpts = { windowDays: 7, dryRun: false, noTelegram: false };
  for (const a of argv) {
    if (a === '--dry-run') opts.dryRun = true;
    else if (a === '--no-telegram') opts.noTelegram = true;
    else if (a.startsWith('--window-days=')) {
      const n = parseInt(a.slice('--window-days='.length), 10);
      if (!Number.isFinite(n) || n < 1 || n > 365) {
        process.stderr.write(`forward_test_weekly_digest: invalid --window-days=${a}; must be 1..365\n`);
        process.exit(2);
      }
      opts.windowDays = n;
    } else if (a === '--help' || a === '-h') {
      process.stdout.write(
        'Usage: bun forward_test_weekly_digest.ts [--window-days=N] [--dry-run] [--no-telegram]\n'
      );
      process.exit(0);
    }
  }
  return opts;
}

// ============================================================================
// JSONL READ + FILTER
// ============================================================================

function jsonlPath(): string {
  const home = process.env.HOME ?? '/Users/jdrolls';
  return `${home}/.pai/MEMORY/LEARNING/forward_test/forward_test_learnings.jsonl`;
}

function readLearnings(windowStartMs: number): { present: boolean; records: LearningRecord[] } {
  const path = jsonlPath();
  if (!existsSync(path)) return { present: false, records: [] };
  const raw = readFileSync(path, 'utf-8');
  const records: LearningRecord[] = [];
  for (const line of raw.split('\n')) {
    const trimmed = line.trim();
    if (!trimmed) continue;
    try {
      const r = JSON.parse(trimmed) as LearningRecord;
      const t = Date.parse(r.ts);
      if (Number.isFinite(t) && t >= windowStartMs) records.push(r);
    } catch {
      // Malformed line — skip but keep going. JSONL is append-only and a partial
      // write at process kill could leave a half-line; do not abort the digest.
    }
  }
  return { present: true, records };
}

// ============================================================================
// AGGREGATIONS — PRD §7.8
// ============================================================================

interface AggregateResult {
  graduationsByFirm: Map<string, number>;
  retirementsByReason: Map<RetireReason, number>;
  retirementBenchRowIds: number[];
  graduationBenchRowIds: number[];
  totalGraduations: number;
  totalRetirements: number;
  totalEnrollments: number;
  totalRotations: number;
  totalErrors: number;
  errorMessages: string[];
}

function aggregate(records: LearningRecord[]): AggregateResult {
  const graduationsByFirm = new Map<string, number>();
  const retirementsByReason = new Map<RetireReason, number>();
  const retirementBenchRowIds: number[] = [];
  const graduationBenchRowIds: number[] = [];
  let totalGraduations = 0;
  let totalRetirements = 0;
  let totalEnrollments = 0;
  let totalRotations = 0;
  let totalErrors = 0;
  const errorMessages: string[] = [];

  for (const r of records) {
    for (const g of r.graduations ?? []) {
      graduationBenchRowIds.push(g.bench_row_id);
      totalGraduations += 1;
    }
    // Graduations array doesn't carry firm — we look it up from the live bench
    // table after aggregation. enrollments DO carry firm; surface graduation-by-firm
    // best-effort by joining bench_row_id → firm in fetchBenchRowDetails().
    for (const e of r.enrollments ?? []) {
      if (e.status === 'enrolled') {
        totalEnrollments += 1;
      }
    }
    for (const ret of r.retirements ?? []) {
      retirementBenchRowIds.push(ret.bench_row_id);
      retirementsByReason.set(ret.reason, (retirementsByReason.get(ret.reason) ?? 0) + 1);
      totalRetirements += 1;
    }
    for (const _rot of r.rotations ?? []) {
      totalRotations += 1;
    }
    for (const err of r.errors ?? []) {
      totalErrors += 1;
      errorMessages.push(err);
    }
  }

  return {
    graduationsByFirm,
    retirementsByReason,
    retirementBenchRowIds,
    graduationBenchRowIds,
    totalGraduations,
    totalRetirements,
    totalEnrollments,
    totalRotations,
    totalErrors,
    errorMessages,
  };
}

// ============================================================================
// DORA PSQL HELPER — live bench state + bench-row joins
// ============================================================================

/**
 * Run a psql query on dora over SSH; return parsed JSON. Empty array on failure.
 *
 * Implementation note: we feed the SQL via stdin instead of `-c '<sql>'` so we
 * never have to shell-escape single quotes (and 'testing'/'graduated' status
 * literals would otherwise break naive single-quote wrapping). We wrap the
 * caller's query in `SELECT json_agg(t)` so the entire result set comes back
 * as one parseable JSON token.
 *
 * Anti-injection: the SQL is compiled in this file from string literals only;
 * no caller-provided input flows into psqlOnDora. The only dynamic value is
 * `idList` in fetchBenchRowDetails, which is filtered to positive integers.
 */
function psqlOnDora(sql: string): unknown[] {
  const wrappedSql = `SELECT COALESCE(json_agg(t), '[]'::json) FROM (${sql}) t;`;
  // -A unaligned, -t tuples-only, -X no .psqlrc, -q quiet. Read SQL from stdin.
  // The money-path DB lives on ralph-live. DEFAULT to `ssh ralph-live` — this is correct
  // from the Mac (smoke test) AND from ralph-discovery, where this digest's timer runs and
  // which has an ssh path to ralph-live but NO local psql client. Only when running ON
  // ralph-live itself (DB + psql local; no self-ssh) set RALPH_LOCAL_PSQL=1 to go direct.
  const useLocalPsql = process.env.RALPH_LOCAL_PSQL === '1';
  const cmd = useLocalPsql
    ? `PGPASSWORD=${process.env.PGPASSWORD || 'ralph'} psql -h 127.0.0.1 -U ralph -d ralph -A -t -X -q -f -`
    : `ssh ralph-live "PGPASSWORD=ralph psql -h 127.0.0.1 -U ralph -d ralph -A -t -X -q -f -"`;
  try {
    const out = execSync(cmd, {
      encoding: 'utf-8',
      timeout: 30_000,
      input: wrappedSql,
      stdio: ['pipe', 'pipe', 'pipe'],
    });
    const trimmed = out.trim();
    if (!trimmed) return [];
    const parsed = JSON.parse(trimmed);
    return Array.isArray(parsed) ? parsed : [];
  } catch (e) {
    const err = e as Error;
    process.stderr.write(`forward_test_weekly_digest: psqlOnDora failed: ${err.message}\n`);
    return [];
  }
}

function fetchFirmState(): FirmState[] {
  // Rolls up forward_test_bench by firm + status, joining target_bench_size from
  // forward_test_config. Returns one row per firm in config.enabled=true.
  const sql = `
    SELECT
      c.firm AS firm,
      c.target_bench_size AS target_bench_size,
      COALESCE(SUM(CASE WHEN b.status = 'testing'    THEN 1 ELSE 0 END), 0)::int AS current_testing,
      COALESCE(SUM(CASE WHEN b.status = 'graduated'  THEN 1 ELSE 0 END), 0)::int AS current_graduated,
      COALESCE(SUM(CASE WHEN b.status = 'retired'    THEN 1 ELSE 0 END), 0)::int AS current_retired
    FROM forward_test_config c
    LEFT JOIN forward_test_bench b ON b.firm = c.firm
    WHERE c.enabled = true
    GROUP BY c.firm, c.target_bench_size
    ORDER BY c.firm
  `;
  const rows = psqlOnDora(sql) as FirmState[];
  return rows;
}

function fetchBenchRowDetails(ids: number[]): Map<number, BenchRowLite> {
  const out = new Map<number, BenchRowLite>();
  if (ids.length === 0) return out;
  // Anti-injection: validate every id is a positive integer before interpolation.
  const safe = ids.filter((n) => Number.isInteger(n) && n > 0);
  if (safe.length === 0) return out;
  const idList = safe.join(',');
  // R6 Cato HIGH 1 hot-fix (2026-05-15):
  //   - winners.winner_name does NOT exist on dora — use winners.name AS winner_name
  //   - forward_test_bench.phase does NOT exist — derive via CASE on graduated_*_at
  //     (mirrors refresh_bench.ts:1112-1117 derivation)
  //   - forward_test_bench.live_strategy_id does NOT exist — JOIN via
  //     live_strategies.sim_account_id = b.sim_account_id AND ls.role = 'bench'
  //
  // Same blind-spot family as feedback_schema_column_existence_vs_population.md.
  // schema_conformance.test.ts widened (separate commit) to scan this file too.
  const sql = `
    SELECT
      b.id AS bench_row_id,
      b.firm AS firm,
      w.name AS winner_name,
      CASE
        WHEN b.graduated_pa_at   IS NOT NULL THEN 'pa'
        WHEN b.graduated_eval_at IS NOT NULL THEN 'eval'
        ELSE 'eval'
      END AS phase,
      b.backtest_expectancy_per_trade AS backtest_expectancy_per_trade,
      CASE
        WHEN b.sim_trade_count > 0 AND ls.total_pnl IS NOT NULL
          THEN ls.total_pnl / b.sim_trade_count
        ELSE NULL
      END AS sim_expectancy_per_trade,
      b.forward_score_pa AS forward_score_pa,
      b.forward_score_eval AS forward_score_eval,
      b.retire_reason AS retire_reason,
      to_char(b.retired_at, 'YYYY-MM-DD"T"HH24:MI:SSZ') AS retired_at
    FROM forward_test_bench b
    LEFT JOIN winners w ON w.id = b.winner_id
    LEFT JOIN live_strategies ls
      ON ls.sim_account_id = b.sim_account_id
     AND ls.role = 'bench'
    WHERE b.id IN (${idList})
  `;
  const rows = psqlOnDora(sql) as BenchRowLite[];
  for (const r of rows) out.set(r.bench_row_id, r);
  return out;
}

// ============================================================================
// REPORT BUILDERS
// ============================================================================

interface TopOptimisticRow {
  rank: number;
  winner_name: string;
  firm: string;
  phase: Phase;
  backtest_per_trade: number;
  sim_per_trade: number;
  gap_pct: number;
}

function computeTopOptimistic(
  retirementIds: number[],
  details: Map<number, BenchRowLite>
): TopOptimisticRow[] {
  const rows: TopOptimisticRow[] = [];
  for (const id of retirementIds) {
    const d = details.get(id);
    if (!d) continue;
    if (d.retire_reason !== 'decay') continue;
    if (d.backtest_expectancy_per_trade == null || d.sim_expectancy_per_trade == null) continue;
    const bt = Number(d.backtest_expectancy_per_trade);
    const sim = Number(d.sim_expectancy_per_trade);
    if (!Number.isFinite(bt) || !Number.isFinite(sim) || bt === 0) continue;
    // gap_pct: how much WORSE sim is vs backtest, as a percent of |backtest|.
    // Negative gap_pct = sim underperforms backtest (the backtest was over-optimistic).
    // We sort by most-negative (largest underperformance) first.
    const gap_pct = ((sim - bt) / Math.abs(bt)) * 100;
    rows.push({
      rank: 0,
      winner_name: d.winner_name ?? `bench_row_${id}`,
      firm: d.firm,
      phase: d.phase,
      backtest_per_trade: bt,
      sim_per_trade: sim,
      gap_pct,
    });
  }
  rows.sort((a, b) => a.gap_pct - b.gap_pct); // most-negative first
  const top5 = rows.slice(0, 5);
  top5.forEach((r, i) => (r.rank = i + 1));
  return top5;
}

function computeAvgGapPct(top: TopOptimisticRow[]): number | null {
  if (top.length === 0) return null;
  const sum = top.reduce((acc, r) => acc + r.gap_pct, 0);
  return sum / top.length;
}

function computeGraduationsByFirm(
  ids: number[],
  details: Map<number, BenchRowLite>
): Map<string, number> {
  const m = new Map<string, number>();
  for (const id of ids) {
    const d = details.get(id);
    if (!d) continue;
    m.set(d.firm, (m.get(d.firm) ?? 0) + 1);
  }
  return m;
}

function computeRetirementsByFirm(
  ids: number[],
  details: Map<number, BenchRowLite>
): Map<string, number> {
  const m = new Map<string, number>();
  for (const id of ids) {
    const d = details.get(id);
    if (!d) continue;
    m.set(d.firm, (m.get(d.firm) ?? 0) + 1);
  }
  return m;
}

// ============================================================================
// MESSAGE FORMATTERS
// ============================================================================

function fmtDate(ms: number): string {
  return new Date(ms).toISOString().slice(0, 10);
}

function fmtMapInline(m: Map<string, number>): string {
  if (m.size === 0) return '';
  return [...m.entries()]
    .sort((a, b) => a[0].localeCompare(b[0]))
    .map(([k, v]) => `${k}:${v}`)
    .join(', ');
}

interface RenderedDigest {
  telegramHtml: string;
  markdown: string;
  reportPath: string;
}

function renderEmptyDataDigest(today: string, reportPath: string): RenderedDigest {
  const msg =
    '🌱 Forward-test bench has no learnings yet (first F3 timer fires Sat 2026-05-16 00:00 UTC; check back next week)';
  const md = [
    `# Forward-Test Weekly Digest — ${today}`,
    '',
    msg,
    '',
    '## Notes',
    '- JSONL source: `~/.pai/MEMORY/LEARNING/forward_test/forward_test_learnings.jsonl` (absent)',
    '- This is the expected first-firing state per ISA Decision 2026-05-15T12:36Z.',
    '',
  ].join('\n');
  return { telegramHtml: msg, markdown: md, reportPath };
}

function renderDigest(args: {
  today: string;
  reportPath: string;
  windowStartMs: number;
  windowEndMs: number;
  firmState: FirmState[];
  agg: AggregateResult;
  graduationsByFirm: Map<string, number>;
  retirementsByFirm: Map<string, number>;
  topOptimistic: TopOptimisticRow[];
  avgGapPct: number | null;
  recordCount: number;
  records: LearningRecord[];
}): RenderedDigest {
  const {
    today,
    reportPath,
    windowStartMs,
    windowEndMs,
    firmState,
    agg,
    graduationsByFirm,
    retirementsByFirm,
    topOptimistic,
    avgGapPct,
    recordCount,
    records,
  } = args;

  const winStart = fmtDate(windowStartMs);
  const winEnd = fmtDate(windowEndMs);

  // ----- Telegram (HTML, target <1500 chars) -----
  const tgLines: string[] = [];
  tgLines.push('🪑 <b>Forward-Test Weekly Digest</b>');
  tgLines.push(`Window: ${winStart} — ${winEnd} (last ${Math.round((windowEndMs - windowStartMs) / 86_400_000)}d)`);
  tgLines.push('');

  tgLines.push('📊 <b>Bench state (current):</b>');
  if (firmState.length === 0) {
    tgLines.push('• (no data — postgres unreachable or config empty)');
  } else {
    for (const f of firmState) {
      tgLines.push(
        `• ${f.firm}: ${f.current_testing}/${f.target_bench_size} testing, ${f.current_graduated} graduated, ${f.current_retired} retired`
      );
    }
  }
  tgLines.push('');

  tgLines.push('📈 <b>Last 7d activity:</b>');
  const gradByFirmStr = fmtMapInline(graduationsByFirm);
  const retByReasonStr = fmtMapInline(agg.retirementsByReason);
  tgLines.push(
    `Graduations: ${agg.totalGraduations}` +
      (gradByFirmStr ? ` (${gradByFirmStr})` : '')
  );
  tgLines.push(
    `Retirements: ${agg.totalRetirements}` +
      (retByReasonStr ? ` (${retByReasonStr})` : '')
  );
  tgLines.push(`Enrollments: ${agg.totalEnrollments}`);
  tgLines.push(`Rotations: ${agg.totalRotations}`);
  tgLines.push(`Errors: ${agg.totalErrors}`);
  tgLines.push('');

  tgLines.push('⚠️ <b>Top 5 backtest-over-optimistic (last 7d):</b>');
  if (topOptimistic.length === 0) {
    tgLines.push('Insufficient data');
  } else {
    for (const r of topOptimistic) {
      tgLines.push(
        `${r.rank}. ${r.winner_name} (${r.firm}, ${r.phase}) — backtest $${r.backtest_per_trade.toFixed(2)}/trade vs sim $${r.sim_per_trade.toFixed(2)}/trade — gap ${r.gap_pct.toFixed(1)}%`
      );
    }
  }
  tgLines.push('');
  if (avgGapPct == null) {
    tgLines.push('avg gap_pct trend: insufficient data');
  } else {
    tgLines.push(`avg gap_pct (top5): ${avgGapPct.toFixed(1)}%`);
  }
  tgLines.push('');
  tgLines.push(`📁 Full report: ${reportPath}`);

  let telegramHtml = tgLines.join('\n');
  // Truncate to 1500 chars hard cap (Telegram limit is 4096 but we want a digest, not a dump).
  if (telegramHtml.length > 1500) {
    telegramHtml = telegramHtml.slice(0, 1497) + '...';
  }

  // ----- Markdown (full report) -----
  const mdLines: string[] = [];
  mdLines.push(`# Forward-Test Weekly Digest — ${today}`);
  mdLines.push('');
  mdLines.push(`**Window:** ${winStart} — ${winEnd}`);
  mdLines.push(`**Records aggregated:** ${recordCount}`);
  mdLines.push('');
  mdLines.push('## Bench state (current, from dora `forward_test_bench`)');
  mdLines.push('');
  mdLines.push('| Firm | Testing | Target | Graduated | Retired |');
  mdLines.push('|------|---------|--------|-----------|---------|');
  if (firmState.length === 0) {
    mdLines.push('| — | — | — | — | — |');
  } else {
    for (const f of firmState) {
      mdLines.push(
        `| ${f.firm} | ${f.current_testing} | ${f.target_bench_size} | ${f.current_graduated} | ${f.current_retired} |`
      );
    }
  }
  mdLines.push('');
  mdLines.push('## Last-7d activity');
  mdLines.push('');
  mdLines.push(`- Graduations: ${agg.totalGraduations} (${gradByFirmStr || 'none'})`);
  mdLines.push(`- Retirements: ${agg.totalRetirements} (${retByReasonStr || 'none'})`);
  mdLines.push(`- Retirements by firm: ${fmtMapInline(retirementsByFirm) || 'none'}`);
  mdLines.push(`- Enrollments: ${agg.totalEnrollments}`);
  mdLines.push(`- Rotations: ${agg.totalRotations}`);
  mdLines.push(`- Errors: ${agg.totalErrors}`);
  mdLines.push('');

  mdLines.push('## Top 5 backtest-over-optimistic strategies');
  mdLines.push('');
  if (topOptimistic.length === 0) {
    mdLines.push('Insufficient data — no `decay`-reason retirements in window with both backtest and sim expectancy populated.');
  } else {
    mdLines.push('| Rank | Winner | Firm | Phase | Backtest $/trade | Sim $/trade | Gap % |');
    mdLines.push('|------|--------|------|-------|------------------|-------------|-------|');
    for (const r of topOptimistic) {
      mdLines.push(
        `| ${r.rank} | ${r.winner_name} | ${r.firm} | ${r.phase} | ${r.backtest_per_trade.toFixed(2)} | ${r.sim_per_trade.toFixed(2)} | ${r.gap_pct.toFixed(1)} |`
      );
    }
    if (avgGapPct != null) {
      mdLines.push('');
      mdLines.push(`**Avg gap_pct (top 5): ${avgGapPct.toFixed(1)}%**`);
    }
  }
  mdLines.push('');

  if (agg.errorMessages.length > 0) {
    mdLines.push('## Errors observed');
    mdLines.push('');
    for (const e of agg.errorMessages) mdLines.push(`- ${e}`);
    mdLines.push('');
  }

  mdLines.push('## Raw learning records (per refresh run)');
  mdLines.push('');
  mdLines.push('```jsonl');
  for (const r of records) mdLines.push(JSON.stringify(r));
  mdLines.push('```');
  mdLines.push('');

  return { telegramHtml, markdown: mdLines.join('\n'), reportPath };
}

// ============================================================================
// TELEGRAM POST
// ============================================================================

async function postTelegram(html: string): Promise<{ ok: boolean; reason?: string }> {
  const token = process.env.TELEGRAM_BOT_TOKEN;
  const chatId = process.env.TELEGRAM_CHAT_ID;
  if (!token && !chatId) {
    return { ok: false, reason: 'env_unset' };
  }
  if (!token || !chatId) {
    return { ok: false, reason: `env_half_configured token=${!!token} chat=${!!chatId}` };
  }
  // CATO-R6 HIGH 1 hot-fix (2026-05-17, post-real-Cato re-audit):
  // Mirror wrapper hot-fix — detect placeholder values from .env.example.
  // Without this, inner script hits api.telegram.org with placeholder token,
  // gets 401, sets telegramOk=false, main returns 1. F7 wrapper then exits 1
  // and produces journalctl noise without any Telegram delivery. Treating
  // placeholder as ok-but-skipped matches wrapper semantics; operator-side
  // fix is FU-2026-05-DORA-TELEGRAM-CREDS (write real creds to dora .env).
  if (token === 'your_bot_token_here' || chatId === 'your_chat_id_here') {
    process.stderr.write(
      `forward_test_weekly_digest: Telegram POST skipped — placeholder creds (FU-2026-05-DORA-TELEGRAM-CREDS)\n`,
    );
    return { ok: true, reason: 'placeholder_creds_skipped' };
  }
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 10_000);
  try {
    const res = await fetch(`https://api.telegram.org/bot${token}/sendMessage`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        chat_id: chatId,
        text: html,
        parse_mode: 'HTML',
        disable_web_page_preview: true,
      }),
      signal: controller.signal,
    });
    if (!res.ok) {
      const body = await res.text().catch(() => '');
      return { ok: false, reason: `non-2xx ${res.status}: ${body.slice(0, 200)}` };
    }
    return { ok: true };
  } catch (e) {
    return { ok: false, reason: (e as Error).message };
  } finally {
    clearTimeout(timer);
  }
}

// ============================================================================
// MAIN
// ============================================================================

async function main(): Promise<number> {
  const opts = parseCli(process.argv.slice(2));
  const now = Date.now();
  const windowStartMs = now - opts.windowDays * 86_400_000;
  const today = fmtDate(now);

  const home = process.env.HOME ?? '/Users/jdrolls';
  const reportPath = `${home}/.pai/MEMORY/LEARNING/forward_test/weekly/${today}.md`;

  const { present, records } = readLearnings(windowStartMs);

  let rendered: RenderedDigest;
  let psqlReachable = true;

  if (!present) {
    // Empty-data graceful path. Still attempt the bench-state query so the digest
    // shows current bench composition even before any refresh has run, but do not
    // hard-fail if dora is unreachable from a local dry-run on the Mac.
    const firmState = fetchFirmState();
    if (firmState.length === 0) {
      // Couldn't reach dora and JSONL absent — pure empty-data path.
      rendered = renderEmptyDataDigest(today, reportPath);
    } else {
      // We have current bench state but no learnings yet — render a minimal digest
      // that still surfaces the bench composition.
      rendered = renderDigest({
        today,
        reportPath,
        windowStartMs,
        windowEndMs: now,
        firmState,
        agg: aggregate([]),
        graduationsByFirm: new Map(),
        retirementsByFirm: new Map(),
        topOptimistic: [],
        avgGapPct: null,
        recordCount: 0,
        records: [],
      });
    }
  } else {
    const agg = aggregate(records);
    const allBenchRowIds = [...new Set([...agg.graduationBenchRowIds, ...agg.retirementBenchRowIds])];
    const details = fetchBenchRowDetails(allBenchRowIds);
    const firmState = fetchFirmState();
    if (firmState.length === 0 && allBenchRowIds.length > 0) {
      // Dora is unreachable but we have records to summarize. Mark non-fatal.
      psqlReachable = false;
    }
    const graduationsByFirm = computeGraduationsByFirm(agg.graduationBenchRowIds, details);
    const retirementsByFirm = computeRetirementsByFirm(agg.retirementBenchRowIds, details);
    const topOptimistic = computeTopOptimistic(agg.retirementBenchRowIds, details);
    const avgGapPct = computeAvgGapPct(topOptimistic);

    rendered = renderDigest({
      today,
      reportPath,
      windowStartMs,
      windowEndMs: now,
      firmState,
      agg,
      graduationsByFirm,
      retirementsByFirm,
      topOptimistic,
      avgGapPct,
      recordCount: records.length,
      records,
    });
  }

  if (opts.dryRun) {
    process.stdout.write('===== TELEGRAM HTML =====\n');
    process.stdout.write(rendered.telegramHtml + '\n');
    process.stdout.write('\n===== MARKDOWN =====\n');
    process.stdout.write(rendered.markdown + '\n');
    process.stdout.write(`\n===== REPORT PATH (would write) =====\n${rendered.reportPath}\n`);
    return 0;
  }

  // Markdown write — best-effort but loud on failure.
  try {
    mkdirSync(dirname(rendered.reportPath), { recursive: true });
    writeFileSync(rendered.reportPath, rendered.markdown);
  } catch (e) {
    process.stderr.write(`forward_test_weekly_digest: markdown write failed: ${(e as Error).message}\n`);
  }

  // Telegram POST.
  let telegramOk = true;
  if (!opts.noTelegram) {
    const result = await postTelegram(rendered.telegramHtml);
    if (!result.ok) {
      telegramOk = false;
      process.stderr.write(`forward_test_weekly_digest: Telegram POST failed: ${result.reason}\n`);
    }
  }

  // Exit-code priority: postgres unreachable (when JSONL has data) > telegram fail > ok.
  if (!psqlReachable) return 2;
  if (!telegramOk) return 1;
  return 0;
}

main()
  .then((code) => process.exit(code))
  .catch((e) => {
    process.stderr.write(`forward_test_weekly_digest: fatal: ${(e as Error).stack || (e as Error).message}\n`);
    process.exit(2);
  });
