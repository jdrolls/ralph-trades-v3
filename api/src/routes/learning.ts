/**
 * /api/learning/* — score distribution, regime performance, activity timeline.
 *
 * Read-only. No mutations, no auth middleware.
 */

import { Hono } from 'hono';
import { sql } from '../db';

// Per-timeFilter cache for /api/learning/score-distribution.
// Full aggregation scan of the 46GB `runs` table on every request was hitting
// the 10s statement_timeout under engine load (issue #165). Mirrors the
// _statsCache pattern in engine.ts. Four independent buckets keyed by
// timeFilter: '7d' | '30d' | '90d' | 'all'.
type ScoreDistCacheEntry = { data: unknown; ts: number };
const _scoreDistributionCache = new Map<string, ScoreDistCacheEntry>();
const SCORE_DIST_CACHE_TTL = 60_000;

const router = new Hono();

router.get('/api/learning/score-distribution', async (c) => {
  const timeFilter = c.req.query('period') || 'all'; // '7d', '30d', '90d', 'all'

  // Cache hit: serve fresh per-timeFilter result without touching the DB.
  const cached = _scoreDistributionCache.get(timeFilter);
  const now = Date.now();
  if (cached && now - cached.ts < SCORE_DIST_CACHE_TTL) {
    return c.json(cached.data);
  }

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

    // V5: Only use optimization_score, post-reset runs only
    const result = await sql.unsafe(`
      WITH filtered_runs AS (
        SELECT optimization_score as score
        FROM runs
        WHERE optimization_score IS NOT NULL AND optimization_score > 0
          AND run_timestamp >= '2026-03-12 17:26:00' ${timeClause}
      ),
      distribution AS (
        SELECT
          floor(score / 10) * 10 as bucket,
          count(*) as count
        FROM filtered_runs
        GROUP BY floor(score / 10) * 10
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
          (SELECT AVG(score) FROM filtered_runs) as avg_score,
          (SELECT PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY score) FROM filtered_runs) as median_score
        FROM distribution
      ) t
      ORDER BY d.bucket
    `);

    // Extract metadata from first row (all rows have same totals)
    const firstRow = result[0] || { total_count: 0, avg_score: 0, median_score: 0 };

    const response = {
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
    };

    // Cache the final response shape (not the raw SQL result) so subsequent
    // hits within SCORE_DIST_CACHE_TTL skip the aggregation scan entirely.
    _scoreDistributionCache.set(timeFilter, { data: response, ts: Date.now() });

    return c.json(response);
  } catch (error) {
    console.error('Score distribution error:', error);
    // On error: do NOT cache. Return empty payload so the next request retries.
    return c.json({ distribution: [], metadata: { total_count: 0, avg_score: 0, median_score: 0, period: timeFilter } });
  }
});

// Strategy performance by regime (V5: uses optimization_score)
router.get('/api/learning/regime-performance', async (c) => {
  try {
    const performance = await sql`
      SELECT
        r.strategy_type_id,
        r.regime_id,
        reg.name as regime_name,
        COUNT(*) as total_runs,
        SUM(CASE WHEN r.passed_filter = true THEN 1 ELSE 0 END) as wins,
        ROUND(AVG(COALESCE(r.optimization_score, r.apex_potential_score))::numeric, 2) as avg_optimization_score,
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
router.get('/api/learning/activity', async (c) => {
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

export default router;
