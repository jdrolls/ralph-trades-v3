/**
 * /api/forward-test/* — read-only Forward-Test Bench views.
 *
 * Three GET endpoints power the dashboard `/forward-test` route (F4):
 *   1. summary    — per-firm rollup of bench size + status counts
 *   2. bench      — full bench rows with winner JOIN + days_on_bench
 *   3. learnings  — recent forward-test learning records from JSONL log
 *
 * No mutations, no auth middleware (matches `leaderboard.ts` pattern).
 *
 * Schema notes (verified live on dora 2026-05-15):
 *   - `forward_test_bench` has `winner_id`, `firm`, `sim_account_id`, `status`,
 *     `forward_score_pa`, `forward_score_eval`, `sim_trade_count`,
 *     `sim_session_count`, `sim_eligible_session_count`, `enrolled_at`,
 *     `retired_at`, `retire_reason`, etc. Status check: testing | graduated |
 *     retired | failed | re_evaluate.
 *   - `forward_test_config` has 6 firms with `target_bench_size`,
 *     `target_pa_slots`, `target_eval_slots`.
 *   - `winners` JOIN columns used: `name`, `instrument_id`, `strategy_type_id`.
 *     Avoid `phase1_score`/`phase2_score`/`validated_at` (0%-populated; see
 *     PR #260 / #266 follow-up).
 */

import { Hono } from 'hono';
import * as fs from 'fs';
import { sql } from '../db';

const router = new Hono();

// ────────────────────────────────────────────────────────────────────────
// GET /api/forward-test/summary
// Returns per-firm rollup: target size + status counts + ready-to-deploy
// counts (graduated rows split by phase).
// ────────────────────────────────────────────────────────────────────────
router.get('/api/forward-test/summary', async (c) => {
  try {
    // Single query: LEFT JOIN config against bench-aggregated counts.
    // ready_pa = graduated rows with forward_score_pa NOT NULL
    // ready_eval = graduated rows with forward_score_eval NOT NULL
    const rows = await sql`
      SELECT
        cfg.firm,
        cfg.target_bench_size,
        COALESCE(SUM(CASE WHEN b.status = 'testing'   THEN 1 ELSE 0 END), 0)::int AS current_testing,
        COALESCE(SUM(CASE WHEN b.status = 'graduated' THEN 1 ELSE 0 END), 0)::int AS current_graduated,
        COALESCE(SUM(CASE WHEN b.status = 'retired'   THEN 1 ELSE 0 END), 0)::int AS current_retired,
        COALESCE(SUM(CASE WHEN b.status = 'failed'    THEN 1 ELSE 0 END), 0)::int AS current_failed,
        COALESCE(SUM(CASE WHEN b.status = 'graduated' AND b.forward_score_pa   IS NOT NULL THEN 1 ELSE 0 END), 0)::int AS ready_pa,
        COALESCE(SUM(CASE WHEN b.status = 'graduated' AND b.forward_score_eval IS NOT NULL THEN 1 ELSE 0 END), 0)::int AS ready_eval
      FROM forward_test_config cfg
      LEFT JOIN forward_test_bench b ON b.firm = cfg.firm
      WHERE cfg.enabled = true
      GROUP BY cfg.firm, cfg.target_bench_size
      ORDER BY cfg.firm
    `;

    return c.json({ firms: rows });
  } catch (error) {
    console.error('Forward-test summary error:', error);
    return c.json({ firms: [], error: String(error) });
  }
});

// ────────────────────────────────────────────────────────────────────────
// GET /api/forward-test/bench?firm=<firm>&status=<status>
// Returns array of bench rows JOINed to winners. Optional firm/status filter.
// `days_on_bench` computed from enrolled_at (rounded to whole days).
// ────────────────────────────────────────────────────────────────────────
router.get('/api/forward-test/bench', async (c) => {
  const firm = c.req.query('firm');
  const status = c.req.query('status');

  // Validate status against the CHECK constraint values; ignore garbage.
  const validStatuses = new Set(['testing', 'graduated', 'retired', 'failed', 're_evaluate']);
  const statusFilter = status && validStatuses.has(status) ? sql`AND b.status = ${status}` : sql``;
  const firmFilter = firm ? sql`AND b.firm = ${firm}` : sql``;

  try {
    const rows = await sql`
      SELECT
        b.id                                   AS bench_row_id,
        b.winner_id,
        b.firm,
        b.sim_account_id,
        b.status,
        b.forward_score_pa,
        b.forward_score_eval,
        b.graduated_pa_at,
        b.graduated_eval_at,
        b.sim_trade_count,
        b.sim_session_count,
        b.sim_eligible_session_count,
        b.last_fill_at,
        b.quarantine_events,
        b.dll_breaches,
        b.enrolled_at,
        b.retired_at,
        b.retire_reason,
        ROUND(EXTRACT(EPOCH FROM (now() - b.enrolled_at)) / 86400.0)::int AS days_on_bench,
        w.name             AS winner_name,
        w.instrument_id,
        w.strategy_type_id,
        sa.name            AS sim_account_name
      FROM forward_test_bench b
      JOIN winners w ON w.id = b.winner_id
      LEFT JOIN sim_accounts sa ON sa.id = b.sim_account_id
      WHERE 1 = 1
      ${firmFilter}
      ${statusFilter}
      ORDER BY b.firm ASC, b.enrolled_at DESC
    `;

    return c.json(rows);
  } catch (error) {
    console.error('Forward-test bench error:', error);
    return c.json([]);
  }
});

// ────────────────────────────────────────────────────────────────────────
// GET /api/forward-test/learnings?days=<n>
// Reads ~/.pai/MEMORY/LEARNING/forward_test/forward_test_learnings.jsonl
// and filters records by `ts` timestamp newer than now - days*86400 sec.
//
// Defensive: file may not exist yet (returns []); malformed lines skipped.
// `days` clamped to [1, 90], default 14.
// ────────────────────────────────────────────────────────────────────────
router.get('/api/forward-test/learnings', async (c) => {
  const daysRaw = parseInt(c.req.query('days') || '14');
  const days = Number.isFinite(daysRaw)
    ? Math.min(90, Math.max(1, daysRaw))
    : 14;

  const home = process.env.HOME || '';
  const jsonlPath = `${home}/.pai/MEMORY/LEARNING/forward_test/forward_test_learnings.jsonl`;

  try {
    if (!fs.existsSync(jsonlPath)) {
      // File not seeded yet; that's expected before F7 weekly digest fires.
      return c.json([]);
    }

    const cutoffMs = Date.now() - days * 86400 * 1000;
    const raw = fs.readFileSync(jsonlPath, 'utf-8');
    const lines = raw.split('\n').filter((l) => l.trim().length > 0);

    const records: Array<Record<string, unknown>> = [];
    for (const line of lines) {
      try {
        const parsed = JSON.parse(line) as Record<string, unknown>;
        const tsRaw = parsed.ts;
        let tsMs: number | null = null;
        if (typeof tsRaw === 'string') {
          const parsedDate = Date.parse(tsRaw);
          if (Number.isFinite(parsedDate)) tsMs = parsedDate;
        } else if (typeof tsRaw === 'number') {
          // Treat as epoch seconds vs ms heuristically.
          tsMs = tsRaw < 1e12 ? tsRaw * 1000 : tsRaw;
        }
        if (tsMs === null || tsMs >= cutoffMs) {
          // Include records with no ts (best-effort) and recent ones.
          records.push(parsed);
        }
      } catch {
        // Skip malformed JSONL line silently.
      }
    }

    return c.json(records);
  } catch (error) {
    console.error('Forward-test learnings error:', error);
    return c.json([]);
  }
});

export default router;
