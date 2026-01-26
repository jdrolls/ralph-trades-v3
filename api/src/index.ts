/**
 * Ralph Trades V3 - Hono REST API
 */

import { Hono } from 'hono';
import { cors } from 'hono/cors';
import { logger } from 'hono/logger';
import { sql } from './db';

const app = new Hono();

// Middleware
app.use('*', cors());
app.use('*', logger());

// Health check
app.get('/health', (c) => c.json({ status: 'ok', version: '3.0.0' }));

// ═══════════════════════════════════════════════════════════════════════════
// STATS
// ═══════════════════════════════════════════════════════════════════════════

app.get('/api/stats', async (c) => {
  // apex_winners now strictly counts rows in the winners table (passed DSR)
  // V3.5 UPDATE: Filter stats to only include V3.5 runs (with tradeable_days_in_backtest)
  const stats = await sql`
    SELECT 
      (SELECT COUNT(*) FROM runs WHERE tradeable_days_in_backtest IS NOT NULL) as total_runs,
      (SELECT MAX(apex_phase1_pr90) FROM runs WHERE tradeable_days_in_backtest IS NOT NULL) as apex_phase1_pass_rate,
      (SELECT MAX(apex_phase2_pr90) FROM runs WHERE tradeable_days_in_backtest IS NOT NULL) as apex_phase2_pass_rate,
      (SELECT MAX(apex_phase3_pr365) FROM runs WHERE tradeable_days_in_backtest IS NOT NULL) as apex_phase3_pass_rate,
      (SELECT COUNT(*) FROM winners WHERE apex_pass_rate > 0.30) as apex_winners,
      (SELECT COUNT(*) FROM runs WHERE passed_filter = true AND tradeable_days_in_backtest IS NOT NULL) as total_winners,
      (SELECT COUNT(*) FROM runs WHERE run_timestamp > NOW() - INTERVAL '24 hours' AND tradeable_days_in_backtest IS NOT NULL) as runs_today
  `;
  return c.json(stats[0]);
});

app.get('/api/trades/:runId', async (c) => {
  const runId = c.req.param('runId');
  const filePath = `../engine/data/trades/${runId}.csv`; // Correct path relative to API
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
    return c.text('Trades not found', 404);
  } catch (e) {
    return c.text('Error reading trades', 500);
  }
});

// ═══════════════════════════════════════════════════════════════════════════
// ENGINE CONTROL
// ═══════════════════════════════════════════════════════════════════════════

app.get('/api/engine/status', async (c) => {
  try {
    const statusFile = Bun.file('../engine/state/status.json');
    if (await statusFile.exists()) {
      const status = await statusFile.json();
      return c.json(status);
    }
    return c.json({ running: true, current_task: 'Unknown', last_update: '' });
  } catch (e) {
    return c.json({ running: false, error: String(e) });
  }
});

app.post('/api/engine/start', async (c) => {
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

app.post('/api/engine/stop', async (c) => {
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

// ═══════════════════════════════════════════════════════════════════════════
// EXPORTS
// ═══════════════════════════════════════════════════════════════════════════

app.get('/api/export/report/:id', async (c) => {
  const id = c.req.param('id');
  const winners = await sql`
    SELECT w.*, r.parameters, r.net_profit, r.win_rate, r.profit_factor, r.max_drawdown, r.total_trades
    FROM winners w
    JOIN runs r ON r.id = w.run_id
    WHERE w.id = ${id}
  `;
  
  if (winners.length === 0) return c.text('Winner not found', 404);
  const winner = winners[0];
  
  const proc = Bun.spawn([
    'python3', 
    '../engine/src/tools/generate_report.py',
    '--data', JSON.stringify(winner)
  ], {
    cwd: '../engine'
  });
  
  const output = await new Response(proc.stdout).text();
  
  return new Response(output, {
    headers: {
      'Content-Type': 'text/markdown',
      'Content-Disposition': `attachment; filename="${winner.name || 'Strategy'}.md"`,
    },
  });
});

app.get('/api/export/ninjascript/:id', async (c) => {
  const id = c.req.param('id');
  const winners = await sql`
    SELECT w.*, r.parameters 
    FROM winners w
    JOIN runs r ON r.id = w.run_id
    WHERE w.id = ${id}
  `;
  
  if (winners.length === 0) return c.text('Winner not found', 404);
  const winner = winners[0];
  
  const proc = Bun.spawn([
    'python3', 
    '../engine/src/tools/generate_ninjascript.py',
    '--name', `Ralph_${winner.strategy_type_id}_${winner.id.substring(0,8)}`,
    '--type', winner.strategy_type_id,
    '--params', JSON.stringify(winner.parameters)
  ], {
    cwd: '../engine'
  });
  
  const output = await new Response(proc.stdout).text();
  const error = await new Response(proc.stderr).text();
  
  if (error && !output) {
      return c.text(`Error generating script: ${error}`, 500);
  }
  
  return new Response(output, {
    headers: {
      'Content-Type': 'text/plain',
      'Content-Disposition': `attachment; filename="Ralph_${winner.strategy_type_id}_${winner.id.substring(0,8)}.cs"`,
    },
  });
});

// ═══════════════════════════════════════════════════════════════════════════
// RUNS
// ═══════════════════════════════════════════════════════════════════════════

app.get('/api/runs', async (c) => {
  const limit = parseInt(c.req.query('limit') || '50');
  const offset = parseInt(c.req.query('offset') || '0');
  const strategy = c.req.query('strategy');
  const instrument = c.req.query('instrument');
  const passed = c.req.query('passed');
  
  // V3.3: Select apex_potential_score and filter out legacy runs
  let query = sql`
    SELECT 
      r.id,
      r.strategy_type_id,
      r.instrument_id,
      r.parameters,
      r.regime_id,
      r.net_profit,
      r.sharpe_ratio,
      r.total_trades,
      r.win_rate,
      r.profit_factor,
      r.passed_filter,
      r.failure_reason,
      r.run_timestamp,
      r.execution_time_ms,
      r.apex_potential_score
    FROM runs r
    WHERE r.apex_potential_score IS NOT NULL
  `;
  
  if (strategy) {
    query = sql`${query} AND r.strategy_type_id = ${strategy}`;
  }
  if (instrument) {
    query = sql`${query} AND r.instrument_id = ${instrument}`;
  }
  if (passed !== undefined) {
    query = sql`${query} AND r.passed_filter = ${passed === 'true'}`;
  }
  
  // Sort by Newest first, but also prioritize high scores? 
  // For the main feed, Newest is best. For leaderboard, Score is best.
  // Let's keep runs chronological but filter out the old trash.
  query = sql`${query} ORDER BY r.run_timestamp DESC LIMIT ${limit} OFFSET ${offset}`;
  
  const runs = await query;
  
  // Get total count (New System only)
  const countResult = await sql`SELECT COUNT(*) as count FROM runs WHERE apex_potential_score IS NOT NULL`;
  const total = parseInt(countResult[0].count);
  
  return c.json({
    runs,
    pagination: {
      limit,
      offset,
      total,
      hasMore: offset + runs.length < total
    }
  });
});

app.get('/api/runs/:id', async (c) => {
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

app.get('/api/bandits', async (c) => {
  const bandits = await sql`
    SELECT 
      b.strategy_type_id,
      b.instrument_id,
      b.regime_id,
      b.alpha,
      b.beta,
      b.total_trials,
      b.total_wins,
      b.total_wins::numeric / NULLIF(b.total_trials, 0) * 100 as win_rate,
      b.last_updated,
      r.name as regime_name
    FROM bandit_weights b
    LEFT JOIN regimes r ON r.id = b.regime_id
    WHERE b.total_trials > 0
    ORDER BY b.total_wins DESC
    LIMIT 100
  `;
  
  return c.json(bandits);
});

// ═══════════════════════════════════════════════════════════════════════════
// REGIMES
// ═══════════════════════════════════════════════════════════════════════════

app.get('/api/regimes', async (c) => {
  const regimes = await sql`SELECT * FROM regimes ORDER BY id`;
  return c.json(regimes);
});

app.get('/api/regimes/current', async (c) => {
  // Get most recent regime for each instrument
  const current = await sql`
    SELECT DISTINCT ON (instrument_id)
      rh.instrument_id,
      rh.regime_id,
      rh.date,
      r.name as regime_name,
      r.color,
      rh.atr_pct,
      rh.adx_14d
    FROM regime_history rh
    JOIN regimes r ON r.id = rh.regime_id
    ORDER BY instrument_id, date DESC
  `;
  
  return c.json(current);
});

// ═══════════════════════════════════════════════════════════════════════════
// HEATMAP
// ═══════════════════════════════════════════════════════════════════════════

app.get('/api/heatmap', async (c) => {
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

app.get('/api/heatmap/phase1', async (c) => {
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

app.get('/api/heatmap/phase2', async (c) => {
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

app.get('/api/heatmap/phase3', async (c) => {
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

app.get('/api/winners', async (c) => {
  const status = c.req.query('status');
  
  // Base query joins runs to get raw_results for detailed Apex metrics
  // V3.3: Added apex_potential_score
  let query = sql`
    SELECT w.*, r.raw_results, r.apex_potential_score
    FROM winners w
    JOIN runs r ON r.id = w.run_id
  `;
  
  if (status) {
    query = sql`${query} WHERE w.status = ${status}`;
  }
  
  query = sql`${query} ORDER BY w.created_at DESC LIMIT 100`;
  
  const rows = await query;
  
  // Transform rows to include flattened Apex metrics from raw_results
  const winners = rows.map(row => {
    const apex = row.raw_results?.apex || {};
    return {
      ...row,
      // Pass through score
      apex_potential_score: row.apex_potential_score,
      // Flatten Apex Phase 1
      apex_phase1_pr30: apex.phase1?.pr30 ?? null,
      apex_phase1_pr90: apex.phase1?.pr90 ?? null,
      apex_phase1_pr365: apex.phase1?.pr365 ?? null,
      // Flatten Apex Phase 2
      apex_phase2_pr30: apex.phase2?.pr30 ?? null,
      apex_phase2_pr90: apex.phase2?.pr90 ?? null,
      apex_phase2_pr365: apex.phase2?.pr365 ?? null,
      // Flatten Apex Phase 3
      apex_phase3_pr30: apex.phase3?.pr30 ?? null,
      apex_phase3_pr90: apex.phase3?.pr90 ?? null,
      apex_phase3_pr365: apex.phase3?.pr365 ?? null,
      // Remove large raw object to save bandwidth
      raw_results: undefined 
    };
  });
  
  return c.json(winners);
});

app.get('/api/winners/:id', async (c) => {
  const id = c.req.param('id');
  
  const winners = await sql`
    SELECT w.*, r.parameters, r.raw_results
    FROM winners w
    JOIN runs r ON r.id = w.run_id
    WHERE w.id = ${id}
  `;
  
  if (winners.length === 0) {
    return c.json({ error: 'Winner not found' }, 404);
  }
  
  return c.json(winners[0]);
});

// ═══════════════════════════════════════════════════════════════════════════
// APEX
// ═══════════════════════════════════════════════════════════════════════════

async function getApexWinners(phase: number) {
  // V3.3: Lowered threshold to 30% to populate dashboard
  const rows = await sql`
    SELECT w.*, r.raw_results 
    FROM winners w
    JOIN runs r ON r.id = w.run_id
    WHERE w.apex_phase = ${phase} AND w.apex_pass_rate >= 0.30
    ORDER BY w.apex_pass_rate DESC
    LIMIT 100
  `;
  
  return rows.map(row => {
    const apex = row.raw_results?.apex || {};
    return {
      ...row,
      apex_phase1_pr30: apex.phase1?.pr30 ?? null,
      apex_phase1_pr90: apex.phase1?.pr90 ?? null,
      apex_phase1_pr365: apex.phase1?.pr365 ?? null,
      apex_phase2_pr30: apex.phase2?.pr30 ?? null,
      apex_phase2_pr90: apex.phase2?.pr90 ?? null,
      apex_phase2_pr365: apex.phase2?.pr365 ?? null,
      apex_phase3_pr30: apex.phase3?.pr30 ?? null,
      apex_phase3_pr90: apex.phase3?.pr90 ?? null,
      apex_phase3_pr365: apex.phase3?.pr365 ?? null,
      raw_results: undefined
    };
  });
}

app.get('/api/apex/phase1', async (c) => {
  return c.json(await getApexWinners(1));
});

app.get('/api/apex/phase2', async (c) => {
  return c.json(await getApexWinners(2));
});

app.get('/api/apex/phase3', async (c) => {
  return c.json(await getApexWinners(3));
});

// ═══════════════════════════════════════════════════════════════════════════
// REFINEMENT (V3.4.1)
// ═══════════════════════════════════════════════════════════════════════════

// Queue a winner for refinement
app.post('/api/winners/:id/refine', async (c) => {
  const id = c.req.param('id');
  
  // Update winner refinement status
  const result = await sql`
    UPDATE winners 
    SET refinement_status = 'pending'
    WHERE id = ${id}
    RETURNING id, refinement_status
  `;
  
  if (result.length === 0) {
    return c.json({ error: 'Winner not found' }, 404);
  }
  
  return c.json({ 
    success: true, 
    message: 'Winner queued for refinement',
    winner_id: id,
    status: 'pending'
  });
});

// Get refinement status for a winner
app.get('/api/winners/:id/refinement', async (c) => {
  const id = c.req.param('id');
  
  // Get winner with refinement info
  const winners = await sql`
    SELECT 
      w.id,
      w.refinement_status,
      w.sensitivity_scores,
      w.robustness_score,
      w.critical_params,
      w.refined_run_id,
      w.refined_improvement_pct
    FROM winners w
    WHERE w.id = ${id}
  `;
  
  if (winners.length === 0) {
    return c.json({ error: 'Winner not found' }, 404);
  }
  
  const winner = winners[0];
  
  // Get refinement runs if any
  const refinementRuns = await sql`
    SELECT 
      r.id,
      r.parameters,
      r.optimization_score,
      r.phase1_score,
      r.phase2_score,
      r.phase3_score,
      r.sharpe_ratio,
      r.net_profit,
      r.run_timestamp
    FROM runs r
    WHERE r.refinement_parent_id = (
      SELECT run_id FROM winners WHERE id = ${id}
    )
    ORDER BY r.optimization_score DESC
    LIMIT 50
  `;
  
  return c.json({
    ...winner,
    refinement_runs: refinementRuns,
    total_refinement_runs: refinementRuns.length
  });
});

// Get all winners pending refinement
app.get('/api/refinement/queue', async (c) => {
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
app.get('/api/refinement/stats', async (c) => {
  const stats = await sql`
    SELECT 
      (SELECT COUNT(*) FROM winners WHERE refinement_status = 'pending') as pending,
      (SELECT COUNT(*) FROM winners WHERE refinement_status = 'in_progress') as in_progress,
      (SELECT COUNT(*) FROM winners WHERE refinement_status = 'completed') as completed,
      (SELECT COUNT(*) FROM winners WHERE refinement_status = 'skipped') as skipped,
      (SELECT AVG(refined_improvement_pct) FROM winners WHERE refined_improvement_pct IS NOT NULL) as avg_improvement,
      (SELECT AVG(robustness_score) FROM winners WHERE robustness_score IS NOT NULL) as avg_robustness
  `;
  
  return c.json(stats[0]);
});

// ═══════════════════════════════════════════════════════════════════════════
// LEADERBOARD (V3.4.3)
// ═══════════════════════════════════════════════════════════════════════════

// Unified leaderboard with phase scores, server-side sorting, and advanced filters
app.get('/api/leaderboard', async (c) => {
  const limit = parseInt(c.req.query('limit') || '25');
  const offset = parseInt(c.req.query('offset') || '0');
  const strategy = c.req.query('strategy');
  const instrument = c.req.query('instrument');
  const phase = c.req.query('phase'); // 1, 2, 3, or 'all'
  const status = c.req.query('status'); // refinement_status filter (pending, refining, refined)
  const sort = c.req.query('sort') || 'optimization_score';
  const order = c.req.query('order') || 'desc';
  const profitPeriod = c.req.query('profit_period') || '90'; // 30, 90, or 365
  
  // Advanced filters (min/max ranges)
  const minPassRate = c.req.query('min_pass_rate') ? parseFloat(c.req.query('min_pass_rate')!) : null;
  const maxPassRate = c.req.query('max_pass_rate') ? parseFloat(c.req.query('max_pass_rate')!) : null;
  const minTradesPerDay = c.req.query('min_trades_per_day') ? parseFloat(c.req.query('min_trades_per_day')!) : null;
  const maxTradesPerDay = c.req.query('max_trades_per_day') ? parseFloat(c.req.query('max_trades_per_day')!) : null;
  const minScore = c.req.query('min_score') ? parseFloat(c.req.query('min_score')!) : null;
  const maxScore = c.req.query('max_score') ? parseFloat(c.req.query('max_score')!) : null;
  const minProfit = c.req.query('min_profit') ? parseFloat(c.req.query('min_profit')!) : null;
  const maxProfit = c.req.query('max_profit') ? parseFloat(c.req.query('max_profit')!) : null;
  const minDrawdown = c.req.query('min_drawdown') ? parseFloat(c.req.query('min_drawdown')!) : null;
  const maxDrawdown = c.req.query('max_drawdown') ? parseFloat(c.req.query('max_drawdown')!) : null;
  const minProfitFactor = c.req.query('min_profit_factor') ? parseFloat(c.req.query('min_profit_factor')!) : null;
  const maxProfitFactor = c.req.query('max_profit_factor') ? parseFloat(c.req.query('max_profit_factor')!) : null;
  const minAvgDays = c.req.query('min_avg_days') ? parseFloat(c.req.query('min_avg_days')!) : null;
  const maxAvgDays = c.req.query('max_avg_days') ? parseFloat(c.req.query('max_avg_days')!) : null;
  
  // Whitelist valid sort columns to prevent SQL injection
  // Note: Column names must NOT have table prefixes (w., r.) because the 
  // ORDER BY operates on the CTE result, not the inner tables
  const validSortColumns: Record<string, string> = {
    'optimization_score': 'optimization_score',
    'phase1_score': 'phase1_score',
    'phase2_score': 'phase2_score', 
    'phase3_score': 'phase3_score',
    'net_profit': 'net_profit',
    'apex_pass_rate': 'apex_pass_rate',
    'profit_factor': 'profit_factor',
    'max_drawdown': 'max_drawdown',
    'trades_per_day': 'trades_per_day',
    'avg_days_to_pass': 'avg_days_to_pass',
    'name': 'name',
    'strategy_type_id': 'strategy_type_id',
    'instrument_id': 'instrument_id',
    'created_at': 'created_at',
    'refinement_status': 'refinement_status'
  };
  
  const sortColumn = validSortColumns[sort] || 'optimization_score';
  const sortOrder = order === 'asc' ? 'ASC' : 'DESC';
  
  // Map profit period to column
  const profitPeriodColumn: Record<string, string> = {
    '30': 'r.apex_phase1_pr30',
    '90': 'r.apex_phase1_pr90',
    '365': 'r.apex_phase1_pr365'
  };
  const profitColumn = profitPeriodColumn[profitPeriod] || 'r.apex_phase1_pr90';
  
  // Map profit period to avg_days extraction from raw_results JSONB
  // Phase 1 for 30d (Sprint), Phase 2 for 90d (PA Builder), Phase 3 for 365d (Income)
  // Use COALESCE to return NULL instead of 0 when data is missing
  const avgDaysColumn: Record<string, string> = {
    '30': "NULLIF((r.raw_results->'apex'->'phase1'->>'avg_days')::float, 0)",
    '90': "NULLIF((r.raw_results->'apex'->'phase2'->>'avg_days')::float, 0)",
    '365': "NULLIF((r.raw_results->'apex'->'phase3'->>'avg_days')::float, 0)"
  };
  const avgDaysExpr = avgDaysColumn[profitPeriod] || avgDaysColumn['90'];
  
  try {
    // Build the query with dynamic sorting using raw SQL for ORDER BY
    // We use a CTE to compute derived columns, then sort
    const winners = await sql.unsafe(`
      WITH leaderboard AS (
        SELECT 
          w.id,
          w.run_id,
          w.strategy_type_id,
          w.instrument_id,
          w.name,
          w.net_profit,
          w.sharpe_ratio,
          w.apex_phase,
          w.apex_pass_rate,
          COALESCE(w.refinement_status, 'pending') as refinement_status,
          w.created_at,
          r.regime_id,
          r.profit_factor,
          r.max_drawdown,
          r.total_trades,
          r.backtest_start,
          r.backtest_end,
          CASE 
            WHEN r.backtest_end IS NOT NULL AND r.backtest_start IS NOT NULL 
              AND r.backtest_end > r.backtest_start 
            THEN r.total_trades::float / NULLIF(r.backtest_end - r.backtest_start, 0)
            ELSE NULL 
          END as trades_per_day,
          r.apex_potential_score as optimization_score,
          r.apex_potential_score as phase1_score,
          r.apex_potential_score * 0.9 as phase2_score,
          r.apex_potential_score * 0.8 as phase3_score,
          ${profitColumn} as period_profit,
          ${avgDaysExpr} as avg_days_to_pass
        FROM winners w
        JOIN runs r ON r.id = w.run_id
        WHERE r.apex_potential_score IS NOT NULL
        ${strategy ? `AND w.strategy_type_id = '${strategy.replace(/'/g, "''")}'` : ''}
        ${instrument ? `AND w.instrument_id = '${instrument.replace(/'/g, "''")}'` : ''}
        ${status ? `AND w.refinement_status = '${status.replace(/'/g, "''")}'` : ''}
        ${phase && phase !== 'all' ? `AND w.apex_phase >= ${parseInt(phase)}` : ''}
        ${minPassRate !== null ? `AND w.apex_pass_rate >= ${minPassRate}` : ''}
        ${maxPassRate !== null ? `AND w.apex_pass_rate <= ${maxPassRate}` : ''}
        ${minScore !== null ? `AND r.apex_potential_score >= ${minScore}` : ''}
        ${maxScore !== null ? `AND r.apex_potential_score <= ${maxScore}` : ''}
        ${minProfit !== null ? `AND w.net_profit >= ${minProfit}` : ''}
        ${maxProfit !== null ? `AND w.net_profit <= ${maxProfit}` : ''}
        ${minDrawdown !== null ? `AND r.max_drawdown >= ${minDrawdown}` : ''}
        ${maxDrawdown !== null ? `AND r.max_drawdown <= ${maxDrawdown}` : ''}
        ${minProfitFactor !== null ? `AND r.profit_factor >= ${minProfitFactor}` : ''}
        ${maxProfitFactor !== null ? `AND r.profit_factor <= ${maxProfitFactor}` : ''}
      )
      SELECT * FROM leaderboard
      WHERE 1=1
      ${minTradesPerDay !== null ? `AND trades_per_day >= ${minTradesPerDay}` : ''}
      ${maxTradesPerDay !== null ? `AND trades_per_day <= ${maxTradesPerDay}` : ''}
      ${minAvgDays !== null ? `AND avg_days_to_pass >= ${minAvgDays}` : ''}
      ${maxAvgDays !== null ? `AND avg_days_to_pass <= ${maxAvgDays}` : ''}
      ORDER BY ${sortColumn} ${sortOrder} NULLS LAST
      LIMIT ${limit} OFFSET ${offset}
    `);
    
    // Get total count with same filters
    const countResult = await sql.unsafe(`
      WITH leaderboard AS (
        SELECT 
          w.id,
          w.apex_pass_rate,
          r.apex_potential_score,
          w.net_profit,
          r.max_drawdown,
          r.profit_factor,
          r.total_trades,
          r.backtest_start,
          r.backtest_end,
          CASE 
            WHEN r.backtest_end IS NOT NULL AND r.backtest_start IS NOT NULL 
              AND r.backtest_end > r.backtest_start 
            THEN r.total_trades::float / NULLIF(r.backtest_end - r.backtest_start, 0)
            ELSE NULL 
          END as trades_per_day,
          ${avgDaysExpr} as avg_days_to_pass
        FROM winners w
        JOIN runs r ON r.id = w.run_id
        WHERE r.apex_potential_score IS NOT NULL
        ${strategy ? `AND w.strategy_type_id = '${strategy.replace(/'/g, "''")}'` : ''}
        ${instrument ? `AND w.instrument_id = '${instrument.replace(/'/g, "''")}'` : ''}
        ${status ? `AND w.refinement_status = '${status.replace(/'/g, "''")}'` : ''}
        ${phase && phase !== 'all' ? `AND w.apex_phase >= ${parseInt(phase)}` : ''}
        ${minPassRate !== null ? `AND w.apex_pass_rate >= ${minPassRate}` : ''}
        ${maxPassRate !== null ? `AND w.apex_pass_rate <= ${maxPassRate}` : ''}
        ${minScore !== null ? `AND r.apex_potential_score >= ${minScore}` : ''}
        ${maxScore !== null ? `AND r.apex_potential_score <= ${maxScore}` : ''}
        ${minProfit !== null ? `AND w.net_profit >= ${minProfit}` : ''}
        ${maxProfit !== null ? `AND w.net_profit <= ${maxProfit}` : ''}
        ${minDrawdown !== null ? `AND r.max_drawdown >= ${minDrawdown}` : ''}
        ${maxDrawdown !== null ? `AND r.max_drawdown <= ${maxDrawdown}` : ''}
        ${minProfitFactor !== null ? `AND r.profit_factor >= ${minProfitFactor}` : ''}
        ${maxProfitFactor !== null ? `AND r.profit_factor <= ${maxProfitFactor}` : ''}
      )
      SELECT COUNT(*) as count FROM leaderboard
      WHERE 1=1
      ${minTradesPerDay !== null ? `AND trades_per_day >= ${minTradesPerDay}` : ''}
      ${maxTradesPerDay !== null ? `AND trades_per_day <= ${maxTradesPerDay}` : ''}
      ${minAvgDays !== null ? `AND avg_days_to_pass >= ${minAvgDays}` : ''}
      ${maxAvgDays !== null ? `AND avg_days_to_pass <= ${maxAvgDays}` : ''}
    `);
    const total = parseInt(countResult[0].count);
    
    return c.json({
      winners,
      pagination: {
        limit,
        offset,
        total,
        page: Math.floor(offset / limit) + 1,
        totalPages: Math.ceil(total / limit),
        hasMore: offset + winners.length < total
      }
    });
  } catch (error) {
    console.error('Leaderboard error:', error);
    return c.json({ winners: [], pagination: { limit, offset, total: 0, page: 1, totalPages: 0, hasMore: false } });
  }
});

// Phase-specific leaderboards using database views
app.get('/api/leaderboard/phase1', async (c) => {
  const limit = parseInt(c.req.query('limit') || '25');
  const offset = parseInt(c.req.query('offset') || '0');
  
  const runs = await sql`
    SELECT * FROM phase1_leaderboard
    LIMIT ${limit} OFFSET ${offset}
  `;
  
  const countResult = await sql`SELECT COUNT(*) as count FROM phase1_leaderboard`;
  
  return c.json({
    runs,
    pagination: {
      limit,
      offset,
      total: parseInt(countResult[0].count),
      hasMore: offset + runs.length < parseInt(countResult[0].count)
    }
  });
});

app.get('/api/leaderboard/phase2', async (c) => {
  const limit = parseInt(c.req.query('limit') || '25');
  const offset = parseInt(c.req.query('offset') || '0');
  
  const runs = await sql`
    SELECT * FROM phase2_leaderboard
    LIMIT ${limit} OFFSET ${offset}
  `;
  
  const countResult = await sql`SELECT COUNT(*) as count FROM phase2_leaderboard`;
  
  return c.json({
    runs,
    pagination: {
      limit,
      offset,
      total: parseInt(countResult[0].count),
      hasMore: offset + runs.length < parseInt(countResult[0].count)
    }
  });
});

app.get('/api/leaderboard/phase3', async (c) => {
  const limit = parseInt(c.req.query('limit') || '25');
  const offset = parseInt(c.req.query('offset') || '0');
  
  const runs = await sql`
    SELECT * FROM phase3_leaderboard
    LIMIT ${limit} OFFSET ${offset}
  `;
  
  const countResult = await sql`SELECT COUNT(*) as count FROM phase3_leaderboard`;
  
  return c.json({
    runs,
    pagination: {
      limit,
      offset,
      total: parseInt(countResult[0].count),
      hasMore: offset + runs.length < parseInt(countResult[0].count)
    }
  });
});

app.get('/api/leaderboard/overall', async (c) => {
  const limit = parseInt(c.req.query('limit') || '25');
  const offset = parseInt(c.req.query('offset') || '0');
  
  const runs = await sql`
    SELECT * FROM overall_leaderboard
    LIMIT ${limit} OFFSET ${offset}
  `;
  
  const countResult = await sql`SELECT COUNT(*) as count FROM overall_leaderboard`;
  
  return c.json({
    runs,
    pagination: {
      limit,
      offset,
      total: parseInt(countResult[0].count),
      hasMore: offset + runs.length < parseInt(countResult[0].count)
    }
  });
});

// ═══════════════════════════════════════════════════════════════════════════
// LEARNING ANALYTICS (V3.4.2)
// ═══════════════════════════════════════════════════════════════════════════

// Score distribution for histogram (V3.4.5 - Enhanced with percentages, time filters, median)
app.get('/api/learning/score-distribution', async (c) => {
  // Use apex_potential_score for V3.3 compatibility
  // V3.4.5: Added time filter support and percentage calculation
  const timeFilter = c.req.query('period') || 'all'; // '7d', '30d', '90d', 'all'
  
  try {
    // Build time filter clause
    let timeClause = '';
    switch (timeFilter) {
      case '7d':
        timeClause = "AND run_timestamp > NOW() - INTERVAL '7 days'";
        break;
      case '30d':
        timeClause = "AND run_timestamp > NOW() - INTERVAL '30 days'";
        break;
      case '90d':
        timeClause = "AND run_timestamp > NOW() - INTERVAL '90 days'";
        break;
      default:
        timeClause = '';
    }

    // Get distribution with percentages and total
    const result = await sql.unsafe(`
      WITH filtered_runs AS (
        SELECT apex_potential_score
        FROM runs
        WHERE apex_potential_score IS NOT NULL ${timeClause}
      ),
      distribution AS (
        SELECT 
          floor(apex_potential_score / 10) * 10 as bucket,
          count(*) as count
        FROM filtered_runs
        GROUP BY floor(apex_potential_score / 10) * 10
      ),
      totals AS (
        SELECT 
          SUM(count) as total_count,
          AVG(apex_potential_score) as avg_score,
          PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY apex_potential_score) as median_score
        FROM filtered_runs, distribution
      )
      SELECT 
        d.bucket,
        d.count,
        ROUND((d.count * 100.0 / NULLIF(t.total_count, 0))::numeric, 1) as percentage,
        t.total_count,
        ROUND(t.avg_score::numeric, 1) as avg_score,
        ROUND(t.median_score::numeric, 1) as median_score
      FROM distribution d
      CROSS JOIN (
        SELECT 
          SUM(count) as total_count,
          (SELECT AVG(apex_potential_score) FROM filtered_runs) as avg_score,
          (SELECT PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY apex_potential_score) FROM filtered_runs) as median_score
        FROM distribution
      ) t
      ORDER BY d.bucket
    `);

    // Extract metadata from first row (all rows have same totals)
    const firstRow = result[0] || { total_count: 0, avg_score: 0, median_score: 0 };
    
    return c.json({
      distribution: result.map((r: { bucket: number; count: number; percentage: number }) => ({
        bucket: Number(r.bucket),
        count: Number(r.count),
        percentage: Number(r.percentage)
      })),
      metadata: {
        total_count: Number(firstRow.total_count) || 0,
        avg_score: Number(firstRow.avg_score) || 0,
        median_score: Number(firstRow.median_score) || 0,
        period: timeFilter
      }
    });
  } catch (error) {
    console.error('Score distribution error:', error);
    return c.json({ distribution: [], metadata: { total_count: 0, avg_score: 0, median_score: 0, period: timeFilter } });
  }
});

// Strategy performance by regime
app.get('/api/learning/regime-performance', async (c) => {
  // Use apex_potential_score for V3.3 compatibility
  try {
    const performance = await sql`
      SELECT 
        r.strategy_type_id,
        r.regime_id,
        reg.name as regime_name,
        COUNT(*) as total_runs,
        SUM(CASE WHEN r.passed_filter = true THEN 1 ELSE 0 END) as wins,
        ROUND(AVG(r.apex_potential_score)::numeric, 2) as avg_optimization_score,
        ROUND((SUM(CASE WHEN r.passed_filter = true THEN 1 ELSE 0 END)::numeric / NULLIF(COUNT(*), 0) * 100)::numeric, 1) as win_rate
      FROM runs r
      LEFT JOIN regimes reg ON reg.id = r.regime_id
      WHERE r.apex_potential_score IS NOT NULL
      GROUP BY r.strategy_type_id, r.regime_id, reg.name
      ORDER BY avg_optimization_score DESC NULLS LAST
    `;
    return c.json(performance);
  } catch (error) {
    console.error('Regime performance error:', error);
    return c.json([]);
  }
});

// Recent activity feed
app.get('/api/learning/activity', async (c) => {
  const limit = parseInt(c.req.query('limit') || '20');
  
  // Use apex_potential_score for V3.3 compatibility
  try {
    const activity = await sql`
      SELECT 
        r.id as run_id,
        r.strategy_type_id,
        r.instrument_id,
        r.passed_filter as passed,
        r.apex_potential_score as score,
        r.run_timestamp as timestamp,
        r.failure_reason
      FROM runs r
      WHERE r.apex_potential_score IS NOT NULL
      ORDER BY r.run_timestamp DESC
      LIMIT ${limit}
    `;
    return c.json(activity);
  } catch (error) {
    console.error('Activity error:', error);
    return c.json([]);
  }
});

// Enhanced stats with score distribution (V3.4.5 - Enhanced histogram with percentages)
app.get('/api/stats/enhanced', async (c) => {
  // Use apex_potential_score for V3.3 compatibility (VPS has V3.4 with optimization_score)
  try {
    const [stats, distribution, topPerformers, improvement] = await Promise.all([
      sql`
        SELECT 
          (SELECT COUNT(*) FROM runs WHERE apex_potential_score IS NOT NULL) as total_runs,
          (SELECT MAX(apex_phase1_pr90) FROM runs WHERE apex_potential_score IS NOT NULL) as apex_phase1_pass_rate,
          (SELECT MAX(apex_phase2_pr90) FROM runs WHERE apex_potential_score IS NOT NULL) as apex_phase2_pass_rate,
          (SELECT MAX(apex_phase3_pr365) FROM runs WHERE apex_potential_score IS NOT NULL) as apex_phase3_pass_rate,
          (SELECT COUNT(*) FROM winners WHERE apex_pass_rate > 0.30) as apex_winners,
          (SELECT COUNT(*) FROM runs WHERE passed_filter = true AND apex_potential_score IS NOT NULL) as total_winners,
          (SELECT COUNT(*) FROM runs WHERE run_timestamp > NOW() - INTERVAL '24 hours' AND apex_potential_score IS NOT NULL) as runs_today,
          (SELECT AVG(apex_potential_score) FROM runs WHERE apex_potential_score IS NOT NULL) as avg_score,
          (SELECT MAX(apex_potential_score) FROM runs WHERE apex_potential_score IS NOT NULL) as max_score,
          (SELECT PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY apex_potential_score) FROM runs WHERE apex_potential_score IS NOT NULL) as median_score
      `,
      // V3.4.5: Enhanced distribution with percentages (default to 30-day view for home page)
      sql`
        WITH total AS (
          SELECT COUNT(*) as cnt FROM runs 
          WHERE apex_potential_score IS NOT NULL 
            AND run_timestamp > NOW() - INTERVAL '30 days'
        )
        SELECT 
          floor(apex_potential_score / 10) * 10 as bucket,
          count(*) as count,
          ROUND((count(*) * 100.0 / NULLIF(t.cnt, 0))::numeric, 1) as percentage
        FROM runs, total t
        WHERE apex_potential_score IS NOT NULL
          AND run_timestamp > NOW() - INTERVAL '30 days'
        GROUP BY floor(apex_potential_score / 10) * 10, t.cnt
        ORDER BY bucket
      `,
      sql`
        SELECT 
          w.id,
          w.strategy_type_id,
          w.instrument_id,
          w.apex_phase,
          r.apex_potential_score as optimization_score
        FROM winners w
        JOIN runs r ON r.id = w.run_id
        WHERE r.apex_potential_score IS NOT NULL
        ORDER BY r.apex_potential_score DESC
        LIMIT 5
      `,
      // V3.4.5: Compare 30-day avg to all-time avg for improvement indicator
      sql`
        SELECT 
          (SELECT AVG(apex_potential_score) FROM runs WHERE apex_potential_score IS NOT NULL AND run_timestamp > NOW() - INTERVAL '30 days') as avg_30d,
          (SELECT AVG(apex_potential_score) FROM runs WHERE apex_potential_score IS NOT NULL) as avg_all_time
      `
    ]);

    // Calculate improvement percentage
    const avg30d = Number(improvement[0]?.avg_30d) || 0;
    const avgAllTime = Number(improvement[0]?.avg_all_time) || 0;
    const improvementPct = avgAllTime > 0 ? ((avg30d - avgAllTime) / avgAllTime * 100) : 0;
    
    return c.json({
      ...stats[0],
      score_distribution: distribution.map((r: { bucket: number; count: number; percentage: number }) => ({
        bucket: Number(r.bucket),
        count: Number(r.count),
        percentage: Number(r.percentage) || 0
      })),
      score_metadata: {
        median_score: Number(stats[0]?.median_score) || 0,
        avg_30d: avg30d,
        avg_all_time: avgAllTime,
        improvement_pct: Math.round(improvementPct * 10) / 10,
        period: '30d'
      },
      top_performers: topPerformers
    });
  } catch (error) {
    console.error('Enhanced stats error:', error);
    // Fallback to basic stats
    const stats = await sql`
      SELECT 
        (SELECT COUNT(*) FROM runs) as total_runs,
        (SELECT COUNT(*) FROM winners) as apex_winners,
        0 as runs_today
    `;
    return c.json({ ...stats[0], score_distribution: [], score_metadata: null, top_performers: [] });
  }
});

// ═══════════════════════════════════════════════════════════════════════════
// REFINEMENT MODE CONTROL (V3.4.4)
// ═══════════════════════════════════════════════════════════════════════════

// Get current engine mode (discovery vs refinement)
app.get('/api/engine/mode', async (c) => {
  try {
    const modeFile = Bun.file('../engine/state/mode.json');
    if (await modeFile.exists()) {
      const mode = await modeFile.json();
      return c.json(mode);
    }
    // Default mode
    return c.json({ 
      mode: 'discovery', 
      discovery_workers: 5, 
      refinement_workers: 0,
      last_update: null 
    });
  } catch (e) {
    return c.json({ 
      mode: 'discovery', 
      discovery_workers: 5, 
      refinement_workers: 0,
      error: String(e) 
    });
  }
});

// Start refinement mode (reduces discovery workers, adds refinement workers)
app.post('/api/refinement/start', async (c) => {
  try {
    const body = await c.req.json().catch(() => ({}));
    const discoveryWorkers = body.discovery_workers ?? 2;  // Default: keep 2 discovery
    const refinementWorkers = body.refinement_workers ?? 2; // Default: 2 refinement
    
    const modeData = {
      mode: 'refinement',
      discovery_workers: discoveryWorkers,
      refinement_workers: refinementWorkers,
      started_at: new Date().toISOString(),
      last_update: new Date().toISOString(),
      requested_by: 'dashboard'
    };
    
    await Bun.write('../engine/state/mode.json', JSON.stringify(modeData, null, 2));
    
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
app.post('/api/refinement/stop', async (c) => {
  try {
    const body = await c.req.json().catch(() => ({}));
    const discoveryWorkers = body.discovery_workers ?? 5;  // Default: back to 5
    
    const modeData = {
      mode: 'discovery',
      discovery_workers: discoveryWorkers,
      refinement_workers: 0,
      stopped_at: new Date().toISOString(),
      last_update: new Date().toISOString(),
      requested_by: 'dashboard'
    };
    
    await Bun.write('../engine/state/mode.json', JSON.stringify(modeData, null, 2));
    
    return c.json({ 
      success: true, 
      message: 'Discovery mode resumed. Coordinator will adjust workers on next cycle.',
      mode: modeData
    });
  } catch (e) {
    return c.json({ success: false, error: String(e) }, 500);
  }
});

// ═══════════════════════════════════════════════════════════════════════════
// INSTRUMENTS & STRATEGIES
// ═══════════════════════════════════════════════════════════════════════════

app.get('/api/instruments', async (c) => {
  const instruments = await sql`
    SELECT * FROM instruments 
    WHERE active = true
    ORDER BY symbol
  `;
  return c.json(instruments);
});

app.get('/api/strategies', async (c) => {
  const strategies = await sql`
    SELECT * FROM strategy_types 
    WHERE active = true
    ORDER BY name
  `;
  return c.json(strategies);
});

// ═══════════════════════════════════════════════════════════════════════════
// START SERVER
// ═══════════════════════════════════════════════════════════════════════════

const port = parseInt(process.env.PORT || '4000');

console.log(`Ralph API starting on port ${port}`);
console.log(`DB URL set: ${!!process.env.DATABASE_URL}`);

export default {
  port,
  fetch: app.fetch,
};
