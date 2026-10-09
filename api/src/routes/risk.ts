/**
 * /api/firm-score/* — risk / capital-efficiency endpoints.
 *
 * Read-only. No mutations, no auth middleware.
 */

import { Hono } from 'hono';
import { sql } from '../db';

const router = new Hono();

router.get('/api/firm-score/coverage', async (c) => {
  const totalRow = await sql`
    SELECT COUNT(*)::int as total
    FROM winners
    WHERE status != 'archived' AND winner_mode IS NOT NULL
  `;
  const total = totalRow[0]?.total || 0;

  const byFirm = await sql`
    WITH latest_data AS (
      SELECT firm, MAX(data_end_timestamp) AS latest
      FROM winner_firm_scores_current
      WHERE error_message IS NULL
      GROUP BY firm
    )
    SELECT
      wfs.firm,
      wfs.account_size,
      COUNT(*)::int as scored,
      COUNT(*) FILTER (WHERE wfs.error_message IS NOT NULL)::int as errors,
      COUNT(*) FILTER (WHERE wfs.contract_compatible = false)::int as incompatible,
      COUNT(*) FILTER (
        WHERE ld.latest IS NOT NULL
          AND wfs.data_end_timestamp IS NOT NULL
          AND wfs.data_end_timestamp < ld.latest - interval '1 day'
      )::int as stale,
      MAX(wfs.scored_at) as last_scored
    FROM winner_firm_scores_current wfs
    LEFT JOIN latest_data ld ON ld.firm = wfs.firm
    GROUP BY wfs.firm, wfs.account_size
    ORDER BY wfs.firm, wfs.account_size
  `;

  // The nightly unit runs a second single-firm `--firm apex` pass after the
  // all-firms sweep (#2126). Its row would otherwise become the "latest run" and
  // mask the all-firms backlog/time-cap, so last_run skips single-firm scopes
  // (notes = 'scope=firms:<one firm>;...'). Rows without a scope predate #1232.
  const lastRun = await sql`
    SELECT id, started_at, finished_at, scored, errors, skipped,
           time_budget_hit, unscored_remaining, run_mode, notes AS scope,
           EXTRACT(EPOCH FROM (finished_at - started_at))/60 as duration_min
    FROM firm_score_runs
    WHERE finished_at IS NOT NULL
      AND COALESCE(notes, '') !~ '^scope=firms:[^,;]*;'
    ORDER BY started_at DESC
    LIMIT 1
  `;

  const recentRuns = await sql`
    SELECT started_at, scored, errors, unscored_remaining, run_mode, notes AS scope
    FROM firm_score_runs
    WHERE finished_at IS NOT NULL
    ORDER BY started_at DESC
    LIMIT 14
  `;

  return c.json({
    total_active_winners: total,
    by_firm: byFirm.map((r: any) => ({
      firm: r.firm,
      account_size: r.account_size,
      scored: r.scored,
      errors: r.errors,
      incompatible: r.incompatible,
      stale: r.stale,
      pending: Math.max(total - r.scored, 0),
      coverage_pct: total > 0 ? +(r.scored * 100 / total).toFixed(1) : 0,
      last_scored: r.last_scored,
    })),
    last_run: lastRun[0] || null,
    recent_runs: recentRuns,
  });
});

router.get('/api/risk/correlation', async (c) => {
  // Pre-filter to strategies that are currently enabled OR had ≥3 closed
  // positions in the window. Drops one-shot test strategies (1–2 trades) from
  // the matrix, which would otherwise add zero signal but inflate the grid
  // from ~15 to 50+ rows. Keeps recently-blown strategies (e.g. Alpha Monk
  // with 24 trades) visible so the matrix explains correlated outcomes.
  const rows = await sql`
    WITH eligible AS (
      SELECT ls.id
      FROM live_strategies ls
      WHERE ls.is_enabled = TRUE
         OR (
           SELECT COUNT(*) FROM live_positions lp
           WHERE lp.live_strategy_id = ls.id
             AND lp.closed_at > NOW() - INTERVAL '30 days'
             AND lp.realized_pnl IS NOT NULL
         ) >= 3
    )
    SELECT
      ls.id AS strategy_id,
      COALESCE(w.name, 'Winner ' || substr(w.id::text, 1, 8)) AS winner_name,
      w.strategy_type_id,
      w.instrument_id,
      sa.name AS account_name,
      ls.is_enabled,
      DATE(lp.closed_at) AS day,
      SUM(lp.realized_pnl)::float AS daily_pnl,
      COUNT(*)::int AS trade_count
    FROM live_positions lp
    JOIN live_strategies ls ON ls.id = lp.live_strategy_id
    JOIN winners w ON w.id = ls.winner_id
    JOIN sim_accounts sa ON sa.id = ls.sim_account_id
    WHERE lp.closed_at IS NOT NULL
      AND lp.closed_at > NOW() - INTERVAL '30 days'
      AND lp.realized_pnl IS NOT NULL
      AND ls.id IN (SELECT id FROM eligible)
    GROUP BY ls.id, w.id, w.name, w.strategy_type_id, w.instrument_id, sa.name, ls.is_enabled, DATE(lp.closed_at)
    ORDER BY ls.id, day
  `;

  // Build per-strategy daily P&L series keyed by ISO day, plus the union of days.
  const seriesByStrategy = new Map<number, {
    id: number;
    winner_name: string;
    strategy_type: string;
    instrument: string;
    account: string;
    is_enabled: boolean;
    daily: Map<string, number>;
    trade_count: number;
  }>();
  const allDays = new Set<string>();

  for (const r of rows as any[]) {
    const id = Number(r.strategy_id);
    const day = (r.day as Date).toISOString().slice(0, 10);
    allDays.add(day);
    let s = seriesByStrategy.get(id);
    if (!s) {
      s = {
        id,
        winner_name: r.winner_name,
        strategy_type: r.strategy_type_id,
        instrument: r.instrument_id,
        account: r.account_name,
        is_enabled: r.is_enabled,
        daily: new Map(),
        trade_count: 0,
      };
      seriesByStrategy.set(id, s);
    }
    s.daily.set(day, Number(r.daily_pnl));
    s.trade_count += Number(r.trade_count);
  }

  const days = Array.from(allDays).sort();
  const strategies = Array.from(seriesByStrategy.values()).sort((a, b) => a.id - b.id);

  // Materialise each strategy's series aligned across the union of days.
  // Missing days = 0 P&L (strategy was idle that day, not "no data").
  const aligned = strategies.map((s) => ({
    ...s,
    series: days.map((d) => s.daily.get(d) ?? 0),
  }));

  // Pearson correlation. Returns null when either series has zero variance —
  // typically a strategy that was flat every day in the window. NaN would render
  // as a ghost cell; null lets the dashboard label it n/a explicitly.
  function pearson(a: number[], b: number[]): number | null {
    const n = a.length;
    if (n < 2) return null;
    let sumA = 0, sumB = 0;
    for (let i = 0; i < n; i++) { sumA += a[i]; sumB += b[i]; }
    const meanA = sumA / n;
    const meanB = sumB / n;
    let cov = 0, varA = 0, varB = 0;
    for (let i = 0; i < n; i++) {
      const da = a[i] - meanA;
      const db = b[i] - meanB;
      cov += da * db;
      varA += da * da;
      varB += db * db;
    }
    if (varA === 0 || varB === 0) return null;
    return cov / Math.sqrt(varA * varB);
  }

  const matrix: (number | null)[][] = aligned.map((row) =>
    aligned.map((col) => (row.id === col.id ? 1 : pearson(row.series, col.series))),
  );

  return c.json({
    days,
    strategies: aligned.map(({ series, daily, ...rest }) => rest),
    matrix,
  });
});

// GET /api/risk/instrument-concentration
// How many enabled strategies touch each instrument. Issue #38's smoking gun:
// two enabled donchian-CL strategies on different accounts looked diversified
// in the live tab but were the same signal source on the same instrument.
router.get('/api/risk/instrument-concentration', async (c) => {
  const rows = await sql`
    SELECT
      w.instrument_id,
      w.strategy_type_id,
      COALESCE(w.name, 'Winner ' || substr(w.id::text, 1, 8)) AS winner_name,
      sa.name AS account_name,
      ls.id AS strategy_id,
      ls.is_enabled
    FROM live_strategies ls
    JOIN winners w ON w.id = ls.winner_id
    JOIN sim_accounts sa ON sa.id = ls.sim_account_id
    WHERE ls.is_enabled = TRUE
    ORDER BY w.instrument_id, w.strategy_type_id
  `;

  const byInstrument = new Map<string, {
    instrument: string;
    enabled_count: number;
    strategies: Array<{ strategy_id: number; winner_name: string; strategy_type: string; account: string }>;
  }>();

  for (const r of rows as any[]) {
    const inst = r.instrument_id as string;
    let bucket = byInstrument.get(inst);
    if (!bucket) {
      bucket = { instrument: inst, enabled_count: 0, strategies: [] };
      byInstrument.set(inst, bucket);
    }
    bucket.enabled_count += 1;
    bucket.strategies.push({
      strategy_id: Number(r.strategy_id),
      winner_name: r.winner_name,
      strategy_type: r.strategy_type_id,
      account: r.account_name,
    });
  }

  const result = Array.from(byInstrument.values()).sort((a, b) => b.enabled_count - a.enabled_count);
  return c.json(result);
});

// GET /api/risk/strategy-type-concentration
// Same as instrument concentration, bucketed by strategy_type_id. Catches the
// case where 4 enabled strategies are all donchian — different instruments,
// but same logic family, so the same regime shift hits all of them.
router.get('/api/risk/strategy-type-concentration', async (c) => {
  const rows = await sql`
    SELECT
      w.strategy_type_id,
      w.instrument_id,
      COALESCE(w.name, 'Winner ' || substr(w.id::text, 1, 8)) AS winner_name,
      sa.name AS account_name,
      ls.id AS strategy_id
    FROM live_strategies ls
    JOIN winners w ON w.id = ls.winner_id
    JOIN sim_accounts sa ON sa.id = ls.sim_account_id
    WHERE ls.is_enabled = TRUE
    ORDER BY w.strategy_type_id, w.instrument_id
  `;

  const byType = new Map<string, {
    strategy_type: string;
    enabled_count: number;
    strategies: Array<{ strategy_id: number; winner_name: string; instrument: string; account: string }>;
  }>();

  for (const r of rows as any[]) {
    const t = r.strategy_type_id as string;
    let bucket = byType.get(t);
    if (!bucket) {
      bucket = { strategy_type: t, enabled_count: 0, strategies: [] };
      byType.set(t, bucket);
    }
    bucket.enabled_count += 1;
    bucket.strategies.push({
      strategy_id: Number(r.strategy_id),
      winner_name: r.winner_name,
      instrument: r.instrument_id,
      account: r.account_name,
    });
  }

  const result = Array.from(byType.values()).sort((a, b) => b.enabled_count - a.enabled_count);
  return c.json(result);
});

// GET /api/risk/exposure-timeline
// For each minute of the 24h day, average count of positions open (across the
// last 30 days). LATERAL generate_series expands each position's [open, close]
// interval into per-minute rows; we then SUM by (day, minute) and divide by
// the day count to get the per-minute average.
router.get('/api/risk/exposure-timeline', async (c) => {
  const rows = await sql`
    WITH expanded AS (
      SELECT
        moment::date AS day,
        EXTRACT(HOUR FROM moment)::int * 60 + EXTRACT(MINUTE FROM moment)::int AS minute_of_day
      FROM live_positions lp,
      LATERAL generate_series(
        date_trunc('minute', lp.opened_at),
        COALESCE(date_trunc('minute', lp.closed_at), NOW()),
        INTERVAL '1 minute'
      ) AS moment
      WHERE lp.opened_at > NOW() - INTERVAL '30 days'
        AND moment > NOW() - INTERVAL '30 days'
        AND moment <= NOW()
    ),
    per_day AS (
      SELECT day, minute_of_day, COUNT(*)::float AS positions_open
      FROM expanded
      GROUP BY day, minute_of_day
    ),
    day_count AS (
      SELECT GREATEST(COUNT(DISTINCT day), 1)::float AS n FROM per_day
    )
    SELECT
      pd.minute_of_day,
      ROUND((SUM(pd.positions_open) / dc.n)::numeric, 3)::float AS avg_positions,
      MAX(pd.positions_open)::int AS max_positions
    FROM per_day pd CROSS JOIN day_count dc
    GROUP BY pd.minute_of_day, dc.n
    ORDER BY pd.minute_of_day
  `;

  return c.json(
    (rows as any[]).map((r) => ({
      minute_of_day: Number(r.minute_of_day),
      avg_positions: Number(r.avg_positions),
      max_positions: Number(r.max_positions),
    })),
  );
});


export default router;
