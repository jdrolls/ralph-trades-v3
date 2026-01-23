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
  const stats = await sql`
    SELECT 
      COUNT(*) as total_runs,
      MAX(apex_phase1_pr90) as apex_phase1_pass_rate,
      MAX(apex_phase2_pr90) as apex_phase2_pass_rate,
      MAX(apex_phase3_pr365) as apex_phase3_pass_rate,
      COUNT(*) FILTER (WHERE apex_best_pr >= 0.5) as apex_winners,
      COUNT(*) FILTER (WHERE passed_filter = true) as total_winners,
      COUNT(*) FILTER (WHERE run_timestamp > NOW() - INTERVAL '24 hours') as runs_today
    FROM runs
  `;
  return c.json(stats[0]);
});

app.get('/api/trades/:runId', async (c) => {
  const runId = c.req.param('runId');
  const filePath = `public/trades/${runId}.csv`;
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
// RUNS
// ═══════════════════════════════════════════════════════════════════════════

app.get('/api/runs', async (c) => {
  const limit = parseInt(c.req.query('limit') || '50');
  const offset = parseInt(c.req.query('offset') || '0');
  const strategy = c.req.query('strategy');
  const instrument = c.req.query('instrument');
  const passed = c.req.query('passed');
  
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
      r.execution_time_ms
    FROM runs r
    WHERE 1=1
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
  
  query = sql`${query} ORDER BY r.run_timestamp DESC LIMIT ${limit} OFFSET ${offset}`;
  
  const runs = await query;
  
  // Get total count
  const countResult = await sql`SELECT COUNT(*) as count FROM runs`;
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
      ROUND(b.total_wins::numeric / NULLIF(b.total_trials, 0) * 100, 1) as win_rate,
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

app.get('/api/regimes/history', async (c) => {
  const days = parseInt(c.req.query('days') || '30');
  const instrument = c.req.query('instrument');
  
  let query;
  if (instrument) {
    query = sql`
      SELECT 
        rh.date,
        rh.instrument_id,
        rh.regime_id,
        r.name as regime_name,
        r.color
      FROM regime_history rh
      JOIN regimes r ON r.id = rh.regime_id
      WHERE rh.date > NOW() - INTERVAL '${days} days'
        AND rh.instrument_id = ${instrument}
      ORDER BY rh.date DESC
    `;
  } else {
    query = sql`
      SELECT 
        rh.date,
        rh.instrument_id,
        rh.regime_id,
        r.name as regime_name,
        r.color
      FROM regime_history rh
      JOIN regimes r ON r.id = rh.regime_id
      WHERE rh.date > NOW() - INTERVAL '${days} days'
      ORDER BY rh.date DESC
      LIMIT 500
    `;
  }
  
  const history = await query;
  return c.json(history);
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
  console.log(`Phase 1 Heatmap Rows: ${heatmap.length}`);
  if (heatmap.length > 0) {
    console.log('Sample row:', heatmap[0]);
  }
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
  
  let query;
  if (status) {
    query = sql`
      SELECT * FROM winners 
      WHERE status = ${status}
      ORDER BY created_at DESC
    `;
  } else {
    query = sql`
      SELECT * FROM winners 
      ORDER BY created_at DESC
      LIMIT 100
    `;
  }
  
  const winners = await query;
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

app.post('/api/winners/:id/validate', async (c) => {
  const id = c.req.param('id');
  
  await sql`
    UPDATE winners 
    SET status = 'validated', validated_at = NOW()
    WHERE id = ${id}
  `;
  
  return c.json({ success: true });
});

app.post('/api/winners/:id/deploy', async (c) => {
  const id = c.req.param('id');
  
  await sql`
    UPDATE winners 
    SET status = 'deployed', deployed_at = NOW()
    WHERE id = ${id}
  `;
  
  return c.json({ success: true });
});

// ═══════════════════════════════════════════════════════════════════════════
// APEX
// ═══════════════════════════════════════════════════════════════════════════

app.get('/api/apex/phase1', async (c) => {
  const winners = await sql`
    SELECT * FROM winners 
    WHERE apex_phase = 1 AND apex_pass_rate > 0.50
    ORDER BY apex_pass_rate DESC
    LIMIT 100
  `;
  return c.json(winners);
});

app.get('/api/apex/phase2', async (c) => {
  const winners = await sql`
    SELECT * FROM winners 
    WHERE apex_phase = 2 AND apex_pass_rate > 0.50
    ORDER BY apex_pass_rate DESC
    LIMIT 100
  `;
  return c.json(winners);
});

app.get('/api/apex/phase3', async (c) => {
  const winners = await sql`
    SELECT * FROM winners 
    WHERE apex_phase = 3 AND apex_pass_rate > 0.50
    ORDER BY apex_pass_rate DESC
    LIMIT 100
  `;
  return c.json(winners);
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
// EXHAUSTION
// ═══════════════════════════════════════════════════════════════════════════

app.get('/api/exhaustion', async (c) => {
  const trigger = await sql`SELECT * FROM research_trigger`;
  
  const spaces = await sql`
    SELECT 
      se.strategy_type_id,
      se.instrument_id,
      se.regime_id,
      se.total_possible,
      se.total_tested,
      se.coverage_pct,
      se.exhausted_at,
      r.name as regime_name
    FROM space_exhaustion se
    LEFT JOIN regimes r ON r.id = se.regime_id
    ORDER BY se.coverage_pct DESC
    LIMIT 50
  `;
  
  return c.json({
    trigger: trigger[0],
    spaces
  });
});

// ═══════════════════════════════════════════════════════════════════════════
// RESEARCH
// ═══════════════════════════════════════════════════════════════════════════

app.get('/api/research/papers', async (c) => {
  const papers = await sql`
    SELECT 
      id, title, authors, source, url, 
      summary, relevance_score, reviewed,
      fetched_at, analyzed_at
    FROM research_papers
    ORDER BY fetched_at DESC
    LIMIT 50
  `;
  return c.json(papers);
});

app.get('/api/research/ideas', async (c) => {
  const implemented = c.req.query('implemented');
  
  let query;
  if (implemented !== undefined) {
    query = sql`
      SELECT * FROM strategy_ideas
      WHERE implemented = ${implemented === 'true'}
      ORDER BY created_at DESC
    `;
  } else {
    query = sql`
      SELECT * FROM strategy_ideas
      ORDER BY created_at DESC
      LIMIT 50
    `;
  }
  
  const ideas = await query;
  return c.json(ideas);
});

// ═══════════════════════════════════════════════════════════════════════════
// START SERVER
// ═══════════════════════════════════════════════════════════════════════════

const port = parseInt(process.env.PORT || '4000');

console.log(`Ralph API starting on port ${port}`);
console.log(`DB URL set: ${!!process.env.DATABASE_URL}`);
if (process.env.DATABASE_URL) {
  console.log(`DB URL: ${process.env.DATABASE_URL.replace(/:[^:@]+@/, ':***@')}`);
}

export default {
  port,
  fetch: app.fetch,
};
