#!/usr/bin/env bun
/**
 * check_copy_trade_silent.ts — Copy-trade silent-follower watchdog (issue #327)
 *
 * Detects prop_farm_accounts that should be receiving copy-trade fills (their
 * linked sim_master fired trades) but have ZERO or stale lifetime_fills. This
 * is the gap that bit BX103090-04 on 2026-05-13..2026-05-19: linked to
 * SimCT-Bulenox-1, marked status='eval', but received ZERO mirrored fills in
 * its entire 6-day lifetime despite the sim master firing PL trades that lost
 * -$600 on the paper side.
 *
 * Source spec: github.com/jdrolls/ralph-trades-v3 issue #327.
 * Source SQL (from issue body):
 *   SELECT pfa.id, pfa.account_name, ... lifetime_fills, last_fill_date
 *   FROM prop_farm_accounts pfa JOIN sim_accounts sa ON sa.id = pfa.sim_account_id
 *   WHERE pfa.status IN ('eval','eval_passed','pa_active','funded')
 *     AND pfa.created_at < NOW() - INTERVAL '48 hours'
 *   HAVING lifetime_fills = 0 OR last_fill_date < CURRENT_DATE - INTERVAL '7 days';
 *
 * Behavior:
 *   1. Run SQL against the `ralph` postgres (money-path DB on ralph-live), via
 *      `ssh ralph-live` by default (set RALPH_LOCAL_PSQL=1 when running on ralph-live).
 *      Mirrors forward_test_weekly_digest.ts.
 *   2. For each silent account, also probe how many fills its sim_master fired
 *      in the same window — context for the alert ("sim fired N, follower 0").
 *   3. POST single Telegram message per silent account (or one consolidated msg
 *      if multiple). HTML formatting, hard <1500 char cap.
 *   4. Markdown report written to ~/.pai/MEMORY/REPORTS/copy-trade-silent/YYYY-MM-DD.md.
 *
 * Exit codes:
 *   0 = clean — no silent followers detected
 *   1 = Telegram POST failed (alert detected but undelivered)
 *   2 = fatal — postgres unreachable
 *
 * CLI flags:
 *   --dry-run        print to stdout; do NOT POST Telegram or write Markdown
 *   --no-telegram    skip Telegram POST but still write Markdown
 *   --stale-days=N   override stale-fill threshold (default 7)
 *   --min-age-hours=N override new-account exemption (default 48)
 *
 * Anti: do NOT add deps. Built-ins only (fs, child_process, path, os).
 * Anti: do NOT trigger on accounts younger than 48h — new accounts may legitimately
 *       not have fills yet on day 1 (no signal fired) or day 2 (signal fired but
 *       on a non-tradeable bar).
 *
 * Reference patterns:
 *   - scripts/forward_test_weekly_digest.ts (psql via execSync, Telegram POST,
 *     dora-detection, placeholder-creds skip).
 *   - scripts/backfill_silent_watchdog.sh (Telegram HTTP code branching).
 */

import { existsSync, mkdirSync, readFileSync, writeFileSync } from 'node:fs';
import { dirname } from 'node:path';
import { execSync } from 'node:child_process';

// ============================================================================
// TYPES
// ============================================================================

interface SilentRow {
  id: number;
  account_name: string;
  firm: string;
  sim_account_id: number;
  sim_account: string;
  status: string;
  created: string; // YYYY-MM-DD
  age_days: number;
  lifetime_fills: number;
  last_fill_date: string | null; // YYYY-MM-DD or null
  sim_master_fills_7d: number;
}

interface CliOpts {
  dryRun: boolean;
  noTelegram: boolean;
  staleDays: number;
  minAgeHours: number;
}

// ============================================================================
// CLI PARSE
// ============================================================================

function parseCli(argv: string[]): CliOpts {
  const opts: CliOpts = {
    dryRun: false,
    noTelegram: false,
    staleDays: 7,
    minAgeHours: 48,
  };
  for (const a of argv) {
    if (a === '--dry-run') opts.dryRun = true;
    else if (a === '--no-telegram') opts.noTelegram = true;
    else if (a.startsWith('--stale-days=')) {
      const n = parseInt(a.slice('--stale-days='.length), 10);
      if (!Number.isFinite(n) || n < 1 || n > 365) {
        process.stderr.write(
          `check_copy_trade_silent: invalid --stale-days=${a}; must be 1..365\n`,
        );
        process.exit(2);
      }
      opts.staleDays = n;
    } else if (a.startsWith('--min-age-hours=')) {
      const n = parseInt(a.slice('--min-age-hours='.length), 10);
      if (!Number.isFinite(n) || n < 1 || n > 8760) {
        process.stderr.write(
          `check_copy_trade_silent: invalid --min-age-hours=${a}; must be 1..8760\n`,
        );
        process.exit(2);
      }
      opts.minAgeHours = n;
    } else if (a === '--help' || a === '-h') {
      process.stdout.write(
        'Usage: bun check_copy_trade_silent.ts [--dry-run] [--no-telegram] ' +
          '[--stale-days=N] [--min-age-hours=N]\n',
      );
      process.exit(0);
    }
  }
  return opts;
}

// ============================================================================
// DORA PSQL HELPER — mirrors forward_test_weekly_digest.ts pattern
// ============================================================================

/**
 * Run a psql query on dora; return parsed JSON array. Empty array on failure
 * (caller treats this as fatal — exit 2).
 *
 * Default to `ssh ralph-live` (the money-path DB host); set RALPH_LOCAL_PSQL=1 only
 * when running ON ralph-live itself. SQL is fed via stdin to avoid shell-quote
 * escaping. The caller's query is wrapped in `SELECT json_agg(...)` so the
 * entire result set comes back as one parseable JSON token.
 *
 * Anti-injection: this script's only SQL is compiled from string literals; no
 * user-supplied input flows through.
 */
function psqlOnDora(sql: string): { ok: boolean; rows: unknown[] } {
  const wrappedSql = `SELECT COALESCE(json_agg(t), '[]'::json) FROM (${sql}) t;`;
  // DEFAULT to `ssh ralph-live` (the money-path DB host) — correct from Mac and from any
  // box without a local psql client. Set RALPH_LOCAL_PSQL=1 only when running ON ralph-live.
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
    if (!trimmed) return { ok: true, rows: [] };
    const parsed = JSON.parse(trimmed);
    return { ok: true, rows: Array.isArray(parsed) ? parsed : [] };
  } catch (e) {
    const err = e as Error;
    process.stderr.write(
      `check_copy_trade_silent: psqlOnDora failed: ${err.message}\n`,
    );
    return { ok: false, rows: [] };
  }
}

function fetchSilentFollowers(opts: CliOpts): { ok: boolean; rows: SilentRow[] } {
  // The canonical SQL from issue #327, with `sim_master_fills_7d` added as
  // context for the alert (so the operator knows whether silence is meaningful
  // or just a quiet week on the sim side).
  //
  // Note: the issue body uses HAVING, but HAVING without GROUP BY only works
  // in some dialects. Rewritten as a CTE so it works cleanly under postgres.
  const sql = `
    WITH candidates AS (
      SELECT
        pfa.id,
        pfa.account_name,
        pfa.firm,
        pfa.sim_account_id,
        sa.name AS sim_account,
        pfa.status,
        to_char(pfa.created_at::date, 'YYYY-MM-DD') AS created,
        EXTRACT(DAY FROM (NOW() - pfa.created_at))::int AS age_days,
        (SELECT COUNT(*)::int FROM nt_executions WHERE account = pfa.account_name) AS lifetime_fills,
        to_char(
          (SELECT MAX(nt_time)::date FROM nt_executions WHERE account = pfa.account_name),
          'YYYY-MM-DD'
        ) AS last_fill_date,
        (SELECT COUNT(*)::int FROM nt_executions
         -- Broker-side tables use COALESCE(broker_account_name, name); bare sa.name is structurally dead
         -- when broker names differ (SimCT-Apex-3 vs SimCT-Apex3). Ref #1414 item 3.
         WHERE account = COALESCE(sa.broker_account_name, sa.name)
           AND nt_time >= NOW() - INTERVAL '${opts.staleDays} days') AS sim_master_fills_7d
      FROM prop_farm_accounts pfa
      JOIN sim_accounts sa ON sa.id = pfa.sim_account_id
      WHERE pfa.status IN ('eval', 'eval_passed', 'pa_active', 'funded')
        AND pfa.created_at < NOW() - INTERVAL '${opts.minAgeHours} hours'
    )
    SELECT *
    FROM candidates
    WHERE lifetime_fills = 0
       OR last_fill_date IS NULL
       OR last_fill_date < to_char(CURRENT_DATE - INTERVAL '${opts.staleDays} days', 'YYYY-MM-DD')
    ORDER BY lifetime_fills ASC, created ASC
  `;
  const result = psqlOnDora(sql);
  return { ok: result.ok, rows: result.rows as SilentRow[] };
}

// ============================================================================
// REPORT BUILDERS
// ============================================================================

interface RenderedReport {
  telegramHtml: string;
  markdown: string;
  reportPath: string;
}

function fmtToday(): string {
  return new Date().toISOString().slice(0, 10);
}

export function renderReport(rows: SilentRow[], opts: CliOpts): RenderedReport {
  const today = fmtToday();
  const home = process.env.HOME ?? '/home/administrator';
  const reportPath = `${home}/.pai/MEMORY/REPORTS/copy-trade-silent/${today}.md`;

  // ---- Telegram (HTML, <1500 chars hard cap) ----
  const tgLines: string[] = [];
  if (rows.length === 0) {
    // Clean run — silent at the wrapper layer per the established cron pattern.
    // Caller decides whether to send anything.
    tgLines.push(
      '✅ Copy-trade silent-check: all active prop accounts have healthy fills.',
    );
  } else {
    const footer = `Full report: <code>${reportPath}</code>`;
    // Cap at 1500 chars by dropping whole account rows, never mid-tag: a
    // raw slice through <b>/<code> makes Telegram reject the HTML with 400,
    // notify.sh exits 1, and the wrapper fires copy_trade_silent_check_failed
    // CRITICAL — the same operator-visible symptom as issue #1761.
    const header = [
      `⚠️ <b>Copy-trade silent: ${rows.length} account(s) detected</b>`,
      '',
    ];
    const rowLines: string[] = [];
    for (const r of rows) {
      // Distinguish zero-fill (never fired) vs stale-fill (fired then stopped).
      const isZero = r.lifetime_fills === 0;
      const detail = isZero
        ? `0 lifetime fills (created ${r.age_days}d ago)`
        : `${r.lifetime_fills} lifetime fills, last ${r.last_fill_date} (stale ≥${opts.staleDays}d)`;
      const simInfo =
        r.sim_master_fills_7d > 0
          ? `Linked sim <code>${r.sim_account}</code> fired ${r.sim_master_fills_7d} trade${r.sim_master_fills_7d === 1 ? '' : 's'} in last ${opts.staleDays}d.`
          : `Linked sim <code>${r.sim_account}</code> also fired 0 trades in last ${opts.staleDays}d (possibly inactive strategy).`;
      rowLines.push(
        `• <b>${r.account_name}</b> (${r.firm}, ${r.status}): ${detail}. ${simInfo} Check CrossTrade follower config.`,
      );
    }
    const budget = 1500 - header.join('\n').length - footer.length - 80;
    const kept: string[] = [];
    let used = 0;
    for (const line of rowLines) {
      if (used + line.length + 1 > budget && kept.length > 0) break;
      kept.push(line);
      used += line.length + 1;
    }
    // Pathological guard: a lone first row over the whole budget is
    // tag-stripped then sliced — plain text cannot break a tag mid-slice.
    if (kept.length === 1 && used > budget) {
      kept[0] = kept[0].replace(/<[^>]+>/g, '').slice(0, Math.max(0, budget)) + '…';
    }
    const dropped = rowLines.length - kept.length;
    tgLines.push(...header, ...kept);
    if (dropped > 0) {
      tgLines.push(`…+${dropped} more silent account(s) omitted — see full report below`);
    }
    tgLines.push('', footer);
  }

  const telegramHtml = tgLines.join('\n');

  // ---- Markdown (full report) ----
  const mdLines: string[] = [];
  mdLines.push(`# Copy-Trade Silent-Follower Audit — ${today}`);
  mdLines.push('');
  mdLines.push(
    `**Window:** lifetime fills + last ${opts.staleDays}d staleness threshold`,
  );
  mdLines.push(
    `**Exemption:** accounts < ${opts.minAgeHours}h old (new accounts may legitimately have no fills yet)`,
  );
  mdLines.push(`**Status filter:** eval, eval_passed, pa_active, funded`);
  mdLines.push('');

  if (rows.length === 0) {
    mdLines.push('## Result');
    mdLines.push('');
    mdLines.push(
      '✅ All active prop accounts have healthy fills. No silent followers detected.',
    );
    mdLines.push('');
  } else {
    mdLines.push(`## ${rows.length} silent follower(s) detected`);
    mdLines.push('');
    mdLines.push(
      '| Account | Firm | Status | Sim Master | Age (d) | Lifetime Fills | Last Fill | Sim Fills (7d) |',
    );
    mdLines.push(
      '|---------|------|--------|------------|---------|----------------|-----------|----------------|',
    );
    for (const r of rows) {
      mdLines.push(
        `| ${r.account_name} | ${r.firm} | ${r.status} | ${r.sim_account} | ${r.age_days} | ${r.lifetime_fills} | ${r.last_fill_date ?? '—'} | ${r.sim_master_fills_7d} |`,
      );
    }
    mdLines.push('');
    mdLines.push('## Likely causes (operator action)');
    mdLines.push('');
    mdLines.push(
      '1. **CrossTrade follower subscription was never set up.** Add the account as a follower of the sim master in the CrossTrade web UI. This is the most common cause for zero-lifetime-fills accounts.',
    );
    mdLines.push(
      '2. **Instrument trading disabled on the broker.** Some prop firms gate certain instruments (e.g. Bulenox + Platinum futures). Check the firm dashboard.',
    );
    mdLines.push(
      '3. **Account offline at the broker.** Verify the account is connected (Rithmic/Tradovate) in the firm dashboard.',
    );
    mdLines.push(
      '4. **Strategy mismatch.** Cross-check `prop_farm_accounts.notes` to confirm the assigned strategy matches the strategy actually firing on the sim master.',
    );
    mdLines.push('');
    mdLines.push('## Background');
    mdLines.push('');
    mdLines.push(
      'This watchdog was filed as Ralph-side detection for issue #327 (BX103090-04: 0 lifetime fills despite SimCT-Bulenox-1 firing -$600 of PL trades). Ralph reports `status=Filled` on the sim master and has no native visibility into CrossTrade follower mirror status. This script closes that gap by cross-referencing `prop_farm_accounts` against `nt_executions.account`.',
    );
    mdLines.push('');
    mdLines.push('Pairs with V4.1.37/V4.1.38/V4.1.39 silent-failure hardening (PRs #228 / #230 / #234) but on the *follower* axis, not the executor axis.');
    mdLines.push('');
  }

  return { telegramHtml, markdown: mdLines.join('\n'), reportPath };
}

// ============================================================================
// TELEGRAM POST — mirrors forward_test_weekly_digest.ts pattern
// ============================================================================

export async function postTelegram(
  html: string,
): Promise<{ ok: boolean; reason?: string }> {
  const token = process.env.TELEGRAM_BOT_TOKEN;
  const chatId = process.env.TELEGRAM_CHAT_ID;
  if (!token && !chatId) {
    return { ok: false, reason: 'env_unset' };
  }
  if (!token || !chatId) {
    return {
      ok: false,
      reason: `env_half_configured token=${!!token} chat=${!!chatId}`,
    };
  }
  // Placeholder-creds skip — same pattern as forward_test_weekly_digest.ts
  // (FU-2026-05-DORA-TELEGRAM-CREDS). Treats placeholder as ok-but-skipped so
  // the wrapper does not log a false-positive failure.
  if (
    token === 'your_bot_token_here' ||
    chatId === 'your_chat_id_here'
  ) {
    process.stderr.write(
      `check_copy_trade_silent: Telegram POST skipped — placeholder creds (FU-2026-05-DORA-TELEGRAM-CREDS)\n`,
    );
    return { ok: true, reason: 'placeholder_creds_skipped' };
  }
  try {
    const notifier = Bun.spawn([
      `${import.meta.dir}/notify.sh`,
      '--type', 'copy_trade_silent',
      '--subject', '-',
      '--severity', 'WARNING',
      '--source', 'scripts/check_copy_trade_silent.ts',
      '--message-stdin',
      '--parse-mode', 'HTML',
      '--disable-preview',
      '--timeout', '10',
    ], {
      env: process.env,
      // Bun.spawn rejects a string stdin ("stdio must be an array of 'inherit',
      // 'pipe', 'ignore'...") and throws synchronously — feed bytes instead,
      // mirroring forward_test_weekly_digest.ts (issue #1761).
      stdin: new TextEncoder().encode(html),
      stdout: 'ignore',
      stderr: 'inherit',
    });
    const exitCode = await notifier.exited;
    return exitCode === 0
      ? { ok: true }
      : { ok: false, reason: `notify.sh exited ${exitCode}` };
  } catch (e) {
    return { ok: false, reason: (e as Error).message };
  }
}

// ============================================================================
// MAIN
// ============================================================================

async function main(): Promise<number> {
  const opts = parseCli(process.argv.slice(2));

  const { ok, rows } = fetchSilentFollowers(opts);
  if (!ok) {
    // Postgres unreachable — fatal. The wrapper catches this and Telegrams a
    // FAILED line, so silence-of-the-watchdog is itself diagnostic.
    return 2;
  }

  const rendered = renderReport(rows, opts);

  if (opts.dryRun) {
    process.stdout.write('===== TELEGRAM HTML =====\n');
    process.stdout.write(rendered.telegramHtml + '\n');
    process.stdout.write('\n===== MARKDOWN =====\n');
    process.stdout.write(rendered.markdown + '\n');
    process.stdout.write(
      `\n===== REPORT PATH (would write) =====\n${rendered.reportPath}\n`,
    );
    process.stdout.write(`\n===== SILENT_FOLLOWER_COUNT=${rows.length} =====\n`);
    return 0;
  }

  // Markdown write — best-effort. Only write a fresh report when there's
  // something to alert about; daily clean runs don't need filesystem noise.
  if (rows.length > 0) {
    try {
      mkdirSync(dirname(rendered.reportPath), { recursive: true });
      writeFileSync(rendered.reportPath, rendered.markdown);
    } catch (e) {
      process.stderr.write(
        `check_copy_trade_silent: markdown write failed: ${(e as Error).message}\n`,
      );
    }
  }

  // Telegram POST — only fires when there's at least one silent account.
  // Clean runs are wrapper-silent (the wrapper STARTING line is the only
  // operator-visible signal that the cron ran).
  let telegramOk = true;
  if (!opts.noTelegram && rows.length > 0) {
    const result = await postTelegram(rendered.telegramHtml);
    if (!result.ok) {
      telegramOk = false;
      process.stderr.write(
        `check_copy_trade_silent: Telegram POST failed: ${result.reason}\n`,
      );
    }
  }

  // Emit a machine-readable count line for cron-side log inspection.
  process.stdout.write(`SILENT_FOLLOWER_COUNT=${rows.length}\n`);

  if (!telegramOk) return 1;
  return 0;
}

if (import.meta.main) main()
  .then((code) => process.exit(code))
  .catch((e) => {
    process.stderr.write(
      `check_copy_trade_silent: fatal: ${(e as Error).stack || (e as Error).message}\n`,
    );
    process.exit(2);
  });
