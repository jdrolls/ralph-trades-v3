/**
 * /api/stats, /api/engine/*, /api/runs/:id, /api/trades/:runId,
 * /api/bandits, /api/regimes/*, /api/heatmap/*, /api/refinement/*,
 * /api/instruments, /api/strategies, /api/stats/enhanced
 *
 * — engine control surface and core telemetry.
 *
 * Has mutations (engine start/stop, mode set, refinement start/stop).
 * Bearer-auth attached.
 */

import { Hono } from 'hono';
import { sql } from '../db';
import { authMiddleware } from '../middleware/auth';

const router = new Hono();
router.use('*', authMiddleware);

// Helper: CSV-encode trades for /api/trades/:runId.
// Duplicated in winners.ts for /api/export/trades/:id — both use the same
// shape but different lookup keys (run_id vs winner_id) so they live in
// separate routers.
function generateTradesCSV(trades: Array<Record<string, unknown>>): string {
  if (!trades || trades.length === 0) {
    return 'No trades available';
  }

  const headers = Object.keys(trades[0]);
  const rows = trades.map(trade =>
    headers.map(h => {
      const val = trade[h];
      if (val === null || val === undefined) return '';
      if (typeof val === 'string' && val.includes(',')) return `"${val}"`;
      return String(val);
    }).join(',')
  );

  return [headers.join(','), ...rows].join('\n');
}

// V6: Databento data cutoff — the moment the bulk re-score on clean Databento
// bars completed. Top-card aggregates (Total Runs, Winners Found) filter at this
// timestamp so the dashboard reflects post-migration reality, not the contaminated
// NinjaTrader-era backfill from V5.1. Tier card uses the same cutoff (issue #2).
const FRESH_CUTOFF = '2026-04-26 15:11:00';

// Cache stats for 60s — the runs table is 46GB and grows constantly; hitting it with
// 6 independent sub-queries on every dashboard poll causes 12s+ timeouts under engine load.
//
// Issue #168: the heavy COUNT/MAX/PERCENTILE_CONT scan now lives in the
// `runs_stats_cache` materialized view, refreshed every 5 min by
// ralph-stats-refresh.timer. The 60s in-memory cache below is the secondary
// guard — MV stale + cache fresh bounds the longest stale chain at ~6 min.
let _statsCache: { data: Record<string, unknown>; ts: number } | null = null;
const STATS_CACHE_TTL = 60_000;

// Postgres relation-does-not-exist code. Surfaced when the MV migration
// (engine/scripts/migrate_runs_stats_cache.sql) hasn't been applied yet
// — we fall back to the live aggregate so a fresh deploy never hard-fails.
const PG_UNDEFINED_TABLE = '42P01';

function isMvMissing(err: unknown): boolean {
  return typeof err === 'object' && err !== null && (err as { code?: string }).code === PG_UNDEFINED_TABLE;
}

// Live-query fallback — same shape as the cached row in the MV. Used when
// the MV is missing (fresh deploy, dropped by hand, replicated env). Never
// silent: caller logs the fallback at warn level.
async function liveStatsAggregate() {
  const rows = await sql`
    SELECT
      COUNT(*)                                                              AS total_runs,
      COALESCE(MAX(phase1_score) FILTER (WHERE phase1_score > 0) / 100.0, 0) AS apex_phase1_pass_rate,
      COALESCE(MAX(phase2_score) FILTER (WHERE phase2_score > 0) / 100.0, 0) AS apex_phase2_pass_rate,
      COALESCE(MAX(phase3_score) FILTER (WHERE phase3_score > 0) / 100.0, 0) AS apex_phase3_pass_rate,
      COUNT(*) FILTER (WHERE passed_filter = true)                         AS total_winners,
      COUNT(*) FILTER (WHERE run_timestamp > NOW() - INTERVAL '24 hours') AS runs_today,
      AVG(optimization_score) FILTER (WHERE optimization_score > 0)        AS avg_score,
      MAX(optimization_score)                                              AS max_score,
      PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY optimization_score)
        FILTER (WHERE optimization_score > 0)                              AS median_score,
      AVG(optimization_score) FILTER (
        WHERE optimization_score > 0 AND run_timestamp > NOW() - INTERVAL '30 days'
      )                                                                    AS avg_30d
    FROM runs
    WHERE run_timestamp >= ${FRESH_CUTOFF}::timestamp
  `;
  return rows[0] || {};
}

async function readStatsAggregate() {
  try {
    const rows = await sql`SELECT * FROM runs_stats_cache LIMIT 1`;
    if (rows.length > 0) return rows[0];
    // MV exists but is empty (refresh ran before any rows committed, migration
    // from empty runs table). Symmetric with the missing-MV path: log + fall through.
    console.warn('runs_stats_cache MV is empty — falling back to live query');
  } catch (err) {
    if (isMvMissing(err)) {
      const msg = err instanceof Error ? err.message : String(err);
      console.warn(`runs_stats_cache read failed (${msg}) — falling back to live query (apply engine/scripts/migrate_runs_stats_cache.sql if MV is missing)`);
      return liveStatsAggregate();
    }
    throw err;
  }
  return liveStatsAggregate();
}

router.get('/api/stats', async (c) => {
  const now = Date.now();
  if (_statsCache && now - _statsCache.ts < STATS_CACHE_TTL) {
    return c.json(_statsCache.data);
  }

  // Read aggregates from the MV (or live-query fallback). The winners-table
  // count stays a live query — it's a different table and not part of the MV.
  const [statsRow, winnersRow] = await Promise.all([
    readStatsAggregate(),
    sql`
      SELECT COUNT(*) AS apex_winners
      FROM winners
      WHERE status NOT IN ('invalid_contract_size', 'archived')
        AND fresh_score IS NOT NULL
        AND fresh_score_at >= ${FRESH_CUTOFF}::timestamp
    `,
  ]);

  // Drop MV-internal columns that the API doesn't advertise.
  const { singleton: _s, refreshed_at: _ra, avg_score: _avg, max_score: _max,
    median_score: _med, avg_30d: _a30, ...statsForApi } = statsRow as Record<string, unknown>;

  const data = { ...statsForApi, ...winnersRow[0] };
  _statsCache = { data, ts: now };
  return c.json(data);
});

router.get('/api/trades/:runId', async (c) => {
  const runId = c.req.param('runId');
  
  // Try multiple possible locations for trades file
  const possiblePaths = [
    `../engine/data/trades/${runId}.csv`,
    `../engine/trades/${runId}.csv`,
    `../data/trades/${runId}.csv`,
  ];
  
  for (const filePath of possiblePaths) {
    try {
      const file = Bun.file(filePath);
      if (await file.exists()) {
        return new Response(file, {
          headers: {
            'Content-Type': 'text/csv',
            'Content-Disposition': `attachment; filename="trades_${runId}.csv"`,
          },
        });
      }
    } catch (e) {
      // Try next path
    }
  }
  
  // If no file found, generate trades from raw_results if available
  try {
    const runs = await sql`
      SELECT raw_results FROM runs WHERE id = ${runId}
    `;
    
    if (runs.length > 0 && runs[0].raw_results?.trades) {
      const trades = runs[0].raw_results.trades;
      const csv = generateTradesCSV(trades);
      return new Response(csv, {
        headers: {
          'Content-Type': 'text/csv',
          'Content-Disposition': `attachment; filename="trades_${runId}.csv"`,
        },
      });
    }
  } catch (e) {
    console.error('Error generating trades CSV:', e);
  }
  
  return c.json({ 
    error: 'Trades not available', 
    message: 'Trade data is not stored for this run. Try exporting the report instead.' 
  }, 404);
});

// ═══════════════════════════════════════════════════════════════════════════
// ENGINE CONTROL
// ═══════════════════════════════════════════════════════════════════════════

const ENGINE_STALE_MS = 5 * 60 * 1000; // 5 minutes — engine writes every iteration

router.get('/api/engine/status', async (c) => {
  try {
    const statusFile = Bun.file('../engine/state/status.json');
    if (await statusFile.exists()) {
      const status = await statusFile.json();
      // If last_update is older than 5 min the process was killed without updating the file
      if (status.last_update) {
        const age = Date.now() - new Date(status.last_update).getTime();
        if (age > ENGINE_STALE_MS) {
          return c.json({ ...status, running: false });
        }
      }
      return c.json(status);
    }
    return c.json({ running: false, current_task: 'Unknown', last_update: '' });
  } catch (e) {
    return c.json({ running: false, error: String(e) });
  }
});

router.post('/api/engine/start', async (c) => {
  try {
    const statusFile = Bun.file('../engine/state/status.json');
    let data = { running: true, current_task: 'Starting...', last_update: new Date().toISOString() };
    
    if (await statusFile.exists()) {
      const existing = await statusFile.json();
      data = { ...existing, running: true, last_update: new Date().toISOString() };
    }
    
    await Bun.write('../engine/state/status.json', JSON.stringify(data));
    return c.json({ success: true, status: data });
  } catch (e) {
    return c.json({ success: false, error: String(e) }, 500);
  }
});

router.post('/api/engine/stop', async (c) => {
  try {
    const statusFile = Bun.file('../engine/state/status.json');
    let data = { running: false, current_task: 'Stopping...', last_update: new Date().toISOString() };
    
    if (await statusFile.exists()) {
      const existing = await statusFile.json();
      data = { ...existing, running: false, last_update: new Date().toISOString() };
    }
    
    await Bun.write('../engine/state/status.json', JSON.stringify(data));
    return c.json({ success: true, status: data });
  } catch (e) {
    return c.json({ success: false, error: String(e) }, 500);
  }
});

router.get('/api/runs/:id', async (c) => {
  const id = c.req.param('id');
  
  const runs = await sql`
    SELECT * FROM runs WHERE id = ${id}
  `;
  
  if (runs.length === 0) {
    return c.json({ error: 'Run not found' }, 404);
  }
  
  return c.json(runs[0]);
});

// ═══════════════════════════════════════════════════════════════════════════
// BANDITS
// ═══════════════════════════════════════════════════════════════════════════

router.get('/api/bandits', async (c) => {
  // V5.1: Filter by mode ('eval' or 'pa')
  const mode = c.req.query('mode');

  // V3.14.4: Aggregate across regimes for heatmap display
  // Each strategy-instrument pair should show combined stats
  const bandits = await sql`
    SELECT
      b.strategy_type_id,
      b.instrument_id,
      SUM(b.alpha) as alpha,
      SUM(b.beta) as beta,
      SUM(b.total_trials) as total_trials,
      SUM(b.total_wins) as total_wins,
      CASE
        WHEN SUM(b.total_trials) > 0
        THEN SUM(b.total_wins)::numeric / SUM(b.total_trials) * 100
        ELSE 0
      END as win_rate,
      MAX(b.last_updated) as last_updated
    FROM bandit_weights b
    WHERE b.total_trials > 0
    ${mode ? sql`AND b.mode = ${mode}` : sql``}
    GROUP BY b.strategy_type_id, b.instrument_id
    ORDER BY total_wins DESC, total_trials DESC
  `;

  return c.json(bandits);
});

// ═══════════════════════════════════════════════════════════════════════════
// REGIMES
// ═══════════════════════════════════════════════════════════════════════════

router.get('/api/regimes', async (c) => {
  const regimes = await sql`SELECT * FROM regimes ORDER BY id`;
  return c.json(regimes);
});

router.get('/api/regimes/current', async (c) => {
  // Source: most recent run per instrument. The regime_history table is an
  // unpopulated cache layer (no writer ever shipped); runs.regime_id is what
  // the engine actually persists every cycle, so it's the authoritative
  // "current regime" signal. See issue #27.
  const current = await sql`
    SELECT DISTINCT ON (r.instrument_id)
      r.instrument_id,
      r.regime_id,
      r.run_timestamp AS detected_at,
      reg.name AS regime_name,
      reg.color
    FROM runs r
    JOIN regimes reg ON reg.id = r.regime_id
    WHERE r.regime_id IS NOT NULL
    ORDER BY r.instrument_id, r.run_timestamp DESC
  `;

  if (current.length === 0) {
    return c.json({
      status: 'no_data',
      message: 'No regime detections found. Engine may not be running, or no runs have completed yet.',
      data: [],
    });
  }

  return c.json({ status: 'ok', data: current });
});

// ═══════════════════════════════════════════════════════════════════════════
// HEATMAP
// ═══════════════════════════════════════════════════════════════════════════

router.get('/api/heatmap', async (c) => {
  const heatmap = await sql`
    SELECT 
      strategy_type_id,
      instrument_id,
      total_runs,
      wins,
      win_rate,
      avg_sharpe,
      best_sharpe
    FROM heatmap_data
    ORDER BY strategy_type_id, instrument_id
  `;
  
  return c.json(heatmap);
});

router.get('/api/heatmap/phase1', async (c) => {
  const heatmap = await sql`
    SELECT 
      strategy_type_id,
      instrument_id,
      total_runs,
      wins,
      win_rate,
      avg_pass_rate as avg_sharpe,
      best_pass_rate as best_sharpe
    FROM apex_heatmap_phase1
    ORDER BY strategy_type_id, instrument_id
  `;
  return c.json(heatmap);
});

router.get('/api/heatmap/phase2', async (c) => {
  const heatmap = await sql`
    SELECT 
      strategy_type_id,
      instrument_id,
      total_runs,
      wins,
      win_rate,
      avg_pass_rate as avg_sharpe,
      best_pass_rate as best_sharpe
    FROM apex_heatmap_phase2
    ORDER BY strategy_type_id, instrument_id
  `;
  return c.json(heatmap);
});

router.get('/api/heatmap/phase3', async (c) => {
  const heatmap = await sql`
    SELECT 
      strategy_type_id,
      instrument_id,
      total_runs,
      wins,
      win_rate,
      avg_pass_rate as avg_sharpe,
      best_pass_rate as best_sharpe
    FROM apex_heatmap_phase3
    ORDER BY strategy_type_id, instrument_id
  `;
  return c.json(heatmap);
});

// ═══════════════════════════════════════════════════════════════════════════
// WINNERS
// ═══════════════════════════════════════════════════════════════════════════

// Cache for 60s per (status, mode) combo. Same playbook as /api/stats:
// pulling r.raw_results for 100 winners detoasts 50–100MB of jsonb under
// the 10s statement_timeout — exceeding it returns 500 to /explorer.
// Fix: extract only the apex pr30/pr90/pr365 paths via SQL, no big jsonb
// transfer, and cache the result so the engine's parallel load doesn't

router.get('/api/refinement/queue', async (c) => {
  const winners = await sql`
    SELECT 
      w.id,
      w.name,
      w.strategy_type_id,
      w.instrument_id,
      w.apex_pass_rate,
      w.sharpe_ratio,
      w.refinement_status,
      w.created_at
    FROM winners w
    WHERE w.refinement_status = 'pending'
    ORDER BY w.apex_pass_rate DESC
    LIMIT 100
  `;
  
  return c.json(winners);
});

// Get refinement statistics
router.get('/api/refinement/stats', async (c) => {
  const stats = await sql`
    SELECT 
      (SELECT COUNT(*) FROM winners WHERE refinement_status = 'pending' AND status != 'archived') as pending,
      (SELECT COUNT(*) FROM winners WHERE refinement_status = 'in_progress' AND status != 'archived') as in_progress,
      (SELECT COUNT(*) FROM winners WHERE refinement_status = 'completed' AND status != 'archived') as completed,
      (SELECT COUNT(*) FROM winners WHERE refinement_status = 'skipped' AND status != 'archived') as skipped,
      (SELECT AVG(refined_improvement_pct) FROM winners WHERE refined_improvement_pct IS NOT NULL AND status != 'archived') as avg_improvement,
      (SELECT AVG(robustness_score) FROM winners WHERE robustness_score IS NOT NULL AND status != 'archived') as avg_robustness
  `;
  
  return c.json(stats[0]);
});

// ═══════════════════════════════════════════════════════════════════════════
// LEADERBOARD (V3.4.3)
// ═══════════════════════════════════════════════════════════════════════════


let _enhancedStatsCache: { data: Record<string, unknown>; ts: number } | null = null;
const ENHANCED_STATS_CACHE_TTL = 60_000;

router.get('/api/stats/enhanced', async (c) => {
  const now = Date.now();
  if (_enhancedStatsCache && now - _enhancedStatsCache.ts < ENHANCED_STATS_CACHE_TTL) {
    return c.json(_enhancedStatsCache.data);
  }

  // V5_RESET retained for the 30-day score distribution sub-query below — that is a
  // secondary chart aggregating optimization_score across the V5.1 dual-mode regime.
  // V6 top-card aggregates (issue #2) filter on FRESH_CUTOFF (module scope) instead.
  // Issue #168: aggregate scan now reads from runs_stats_cache MV (5-min refresh).
  const V5_RESET = '2026-03-15 13:46:00';
  try {
    const [statsAggregate, winnersRow, distribution, topPerformers, tierRow] = await Promise.all([
      readStatsAggregate(),
      sql`
        SELECT COUNT(*) AS apex_winners
        FROM winners
        WHERE status NOT IN ('invalid_contract_size', 'archived')
          AND fresh_score IS NOT NULL
          AND fresh_score_at >= ${FRESH_CUTOFF}::timestamp
      `,
      // V5: Score distribution using optimization_score (0-100), post-reset only
      sql`
        WITH total AS (
          SELECT COUNT(*) as cnt FROM runs
          WHERE optimization_score IS NOT NULL
            AND run_timestamp >= ${V5_RESET}::timestamp
            AND run_timestamp > NOW() - INTERVAL '30 days'
        )
        SELECT
          floor(LEAST(optimization_score, 100) / 10) * 10 as bucket,
          count(*) as count,
          ROUND((count(*) * 100.0 / NULLIF(t.cnt, 0))::numeric, 1) as percentage
        FROM runs, total t
        WHERE optimization_score IS NOT NULL
          AND run_timestamp >= ${V5_RESET}::timestamp
          AND run_timestamp > NOW() - INTERVAL '30 days'
        GROUP BY floor(LEAST(optimization_score, 100) / 10) * 10, t.cnt
        ORDER BY bucket
      `,
      sql`
        SELECT
          w.id,
          w.strategy_type_id,
          w.instrument_id,
          w.apex_phase,
          COALESCE(r.optimization_score, r.apex_potential_score) as optimization_score
        FROM winners w
        JOIN runs r ON r.id = w.run_id
        WHERE w.status NOT IN ('disqualified', 'invalid_contract_size', 'archived')
        ORDER BY COALESCE(r.optimization_score, r.apex_potential_score) DESC NULLS LAST
        LIMIT 5
      `,
      // V6: Score tiers based on Databento-era fresh_score, active winners only.
      // Stale = fresh_score_at older than FRESH_CUTOFF (or null) — counted separately.
      sql`
        SELECT
          COUNT(*) FILTER (WHERE fresh_score IS NOT NULL AND fresh_score_at >= ${FRESH_CUTOFF}::timestamp AND fresh_score < 30) AS critical,
          COUNT(*) FILTER (WHERE fresh_score IS NOT NULL AND fresh_score_at >= ${FRESH_CUTOFF}::timestamp AND fresh_score >= 30 AND fresh_score < 50) AS degraded,
          COUNT(*) FILTER (WHERE fresh_score IS NOT NULL AND fresh_score_at >= ${FRESH_CUTOFF}::timestamp AND fresh_score >= 50 AND fresh_score < 70) AS passing,
          COUNT(*) FILTER (WHERE fresh_score IS NOT NULL AND fresh_score_at >= ${FRESH_CUTOFF}::timestamp AND fresh_score >= 70) AS strong,
          COUNT(*) FILTER (WHERE fresh_score IS NULL OR fresh_score_at < ${FRESH_CUTOFF}::timestamp) AS stale,
          COUNT(*) AS total_active
        FROM winners
        WHERE status NOT IN ('disqualified', 'invalid_contract_size', 'archived')
      `,
    ]);

    const row = (statsAggregate || {}) as Record<string, unknown>;
    const avgAllTime = Number(row.avg_score) || 0;
    const avg30d = Number(row.avg_30d) || 0;
    const improvementPct = avgAllTime > 0 ? ((avg30d - avgAllTime) / avgAllTime * 100) : 0;

    // Strip MV-internal columns. The previous response intentionally spread
    // avg_score/max_score/median_score/avg_30d at the top level, so those stay.
    const { singleton: _s, refreshed_at: _ra, ...rowForApi } = row;

    const tier = (tierRow[0] || {}) as Record<string, unknown>;
    const data = {
      ...rowForApi,
      ...winnersRow[0],
      score_distribution: distribution.map((r: { bucket: number; count: number; percentage: number }) => ({
        bucket: Number(r.bucket),
        count: Number(r.count),
        percentage: Number(r.percentage) || 0
      })),
      score_metadata: {
        median_score: Number(row.median_score) || 0,
        avg_30d: avg30d,
        avg_all_time: avgAllTime,
        improvement_pct: Math.round(improvementPct * 10) / 10,
        period: '30d'
      },
      top_performers: topPerformers,
      // V6: Databento-era score tiers across active winners. fresh_cutoff is the migration timestamp.
      score_tiers: {
        critical: Number(tier.critical) || 0,
        degraded: Number(tier.degraded) || 0,
        passing: Number(tier.passing) || 0,
        strong: Number(tier.strong) || 0,
        stale: Number(tier.stale) || 0,
        total_active: Number(tier.total_active) || 0,
        fresh_cutoff: FRESH_CUTOFF
      }
    };
    _enhancedStatsCache = { data, ts: now };
    return c.json(data);
  } catch (error) {
    console.error('Enhanced stats error:', error);
    // Fallback: use the same single-pass shape so runs_today is honest even when the
    // distribution/top-performers queries fail. Never hard-code runs_today to 0.
    // V6: matches the primary path — Databento-era runs only.
    const fallback = await sql`
      SELECT
        COUNT(*)                                                              AS total_runs,
        COUNT(*) FILTER (WHERE passed_filter = true)                          AS total_winners,
        COUNT(*) FILTER (WHERE run_timestamp > NOW() - INTERVAL '24 hours')   AS runs_today
      FROM runs
      WHERE run_timestamp >= ${FRESH_CUTOFF}::timestamp
    `;
    const winners = await sql`
      SELECT COUNT(*) AS apex_winners
      FROM winners
      WHERE status NOT IN ('invalid_contract_size', 'archived')
        AND fresh_score IS NOT NULL
        AND fresh_score_at >= ${FRESH_CUTOFF}::timestamp
    `;
    return c.json({ ...fallback[0], ...winners[0], score_distribution: [], score_metadata: null, top_performers: [] });
  }
});

// ═══════════════════════════════════════════════════════════════════════════
// REFINEMENT MODE CONTROL (V3.4.4)
// ═══════════════════════════════════════════════════════════════════════════

// V5.1: Get current engine mode (eval/PA/refinement worker allocation)
router.get('/api/engine/mode', async (c) => {
  try {
    const modeFile = Bun.file('../engine/state/mode.json');
    if (await modeFile.exists()) {
      const mode = await modeFile.json();
      return c.json(mode);
    }
    // V5.1 default
    return c.json({
      eval_workers: 6,
      pa_workers: 10,
      refinement_workers: 0,
      last_update: null
    });
  } catch (e) {
    return c.json({
      eval_workers: 6,
      pa_workers: 10,
      refinement_workers: 0,
      error: String(e)
    });
  }
});

// V5.1: Set engine worker allocation (eval/PA/refinement)
router.post('/api/engine/mode', async (c) => {
  try {
    const body = await c.req.json().catch(() => ({}));
    const evalWorkers = body.eval_workers ?? 6;
    const paWorkers = body.pa_workers ?? 10;
    const refinementWorkers = body.refinement_workers ?? 0;

    const modeData = {
      eval_workers: evalWorkers,
      pa_workers: paWorkers,
      refinement_workers: refinementWorkers,
      auto_robustness: body.auto_robustness ?? true,
      last_update: new Date().toISOString(),
      requested_by: 'dashboard'
    };

    await Bun.write('../engine/state/mode.json', JSON.stringify(modeData, null, 2));

    return c.json({
      success: true,
      message: `Worker allocation updated: ${evalWorkers} eval, ${paWorkers} PA, ${refinementWorkers} refinement. Coordinator will adjust on next cycle.`,
      mode: modeData
    });
  } catch (e) {
    return c.json({ success: false, error: String(e) }, 500);
  }
});

// Start refinement mode (reduces discovery workers, adds refinement workers)
router.post('/api/refinement/start', async (c) => {
  try {
    const body = await c.req.json().catch(() => ({}));
    const discoveryWorkers = body.discovery_workers ?? 4;  // Default: keep 4 discovery
    const refinementWorkers = body.refinement_workers ?? 12; // Default: 12 refinement (16 total)
    
    const modeData = {
      mode: 'refinement',
      discovery_workers: discoveryWorkers,
      refinement_workers: refinementWorkers,
      started_at: new Date().toISOString(),
      last_update: new Date().toISOString(),
      requested_by: 'dashboard'
    };
    
    await Bun.write('../engine/state/mode.json', JSON.stringify(modeData, null, 2));
    
    // V3.11.1: Reset any stale in_progress items from previous crashes
    // This ensures they'll be picked up fresh by the new refinement workers
    await sql`
      UPDATE winners 
      SET refinement_status = 'pending'
      WHERE refinement_status = 'in_progress'
    `;
    
    // Get queue stats
    const stats = await sql`
      SELECT 
        (SELECT COUNT(*) FROM winners WHERE refinement_status = 'pending') as pending,
        (SELECT COUNT(*) FROM winners WHERE refinement_status = 'in_progress') as in_progress,
        (SELECT COUNT(*) FROM winners WHERE refinement_status = 'completed') as completed
    `;
    
    return c.json({ 
      success: true, 
      message: 'Refinement mode started. Coordinator will adjust workers on next cycle.',
      mode: modeData,
      queue: stats[0]
    });
  } catch (e) {
    return c.json({ success: false, error: String(e) }, 500);
  }
});

// Stop refinement mode (return to full discovery)
router.post('/api/refinement/stop', async (c) => {
  try {
    const body = await c.req.json().catch(() => ({}));
    const discoveryWorkers = body.discovery_workers ?? 16;  // Default: back to 16
    
    // V3.14.3: Set auto_robustness: false to prevent engine from overriding manual stop
    const modeData = {
      mode: 'discovery',
      discovery_workers: discoveryWorkers,
      refinement_workers: 0,
      auto_robustness: false,  // Disable auto-switching when manually stopped
      stopped_at: new Date().toISOString(),
      last_update: new Date().toISOString(),
      requested_by: 'dashboard'
    };
    
    await Bun.write('../engine/state/mode.json', JSON.stringify(modeData, null, 2));
    
    // V3.11.1: Reset orphaned in_progress items back to pending
    // These were left stranded when refinement workers were terminated
    const resetResult = await sql`
      UPDATE winners 
      SET refinement_status = 'pending'
      WHERE refinement_status = 'in_progress'
      RETURNING id
    `;
    const resetCount = resetResult.length;
    
    return c.json({ 
      success: true, 
      message: `Discovery mode resumed. ${resetCount > 0 ? `Reset ${resetCount} orphaned in_progress items.` : ''} Coordinator will adjust workers on next cycle.`,
      mode: modeData,
      reset_count: resetCount
    });
  } catch (e) {
    return c.json({ success: false, error: String(e) }, 500);
  }
});

// ═══════════════════════════════════════════════════════════════════════════
// INSTRUMENTS & STRATEGIES
// ═══════════════════════════════════════════════════════════════════════════

router.get('/api/instruments', async (c) => {
  const instruments = await sql`
    SELECT * FROM instruments 
    WHERE active = true
    ORDER BY symbol
  `;
  return c.json(instruments);
});

router.get('/api/strategies', async (c) => {
  const strategies = await sql`
    SELECT * FROM strategy_types 
    WHERE active = true
    ORDER BY name
  `;
  return c.json(strategies);
});

export default router;
