/**
 * /api/learning/* — score distribution, regime performance, activity timeline.
 *
 * Read-only. No mutations, no auth middleware.
 */

import { Hono } from 'hono';
import { sql } from '../db';

// Cache keyed by mode:period:metricVersion (gotcha #12 — never mix eval/PA).
// Full aggregation scan of the 46GB `runs` table on every request was hitting
// the 10s statement_timeout under engine load (issue #165).
type ScoreDistCacheEntry = { data: unknown; ts: number };
const _scoreDistributionCache = new Map<string, ScoreDistCacheEntry>();
const SCORE_DIST_CACHE_TTL = 60_000;

// Gotcha #9: V5.1 dual-mode reset. Previous 2026-03-12 stamp was V5.0 and mixed
// a few days of pre-mode runs into period=all histograms.
const V5_RESET = '2026-03-15 13:46:00';
const SCORE_DIST_CACHE_MAX = 16;
const PA_NICE_WIDTHS = [1, 2, 5, 10, 20, 50, 100, 200, 500, 1000, 2000, 5000, 10000, 20000, 50000] as const;

type LearningMode = 'eval' | 'pa';
type ScoreUnits = 'eval_score' | 'pa_extraction_ev';
type Period = '7d' | '30d' | '90d' | 'all';

const router = new Hono();

function parseMode(raw: string | undefined): LearningMode | null {
  return raw === 'eval' || raw === 'pa' ? raw : null;
}

function parsePeriod(raw: string | undefined): Period {
  return raw === '7d' || raw === '30d' || raw === '90d' || raw === 'all' ? raw : 'all';
}

function scoreUnits(mode: LearningMode): ScoreUnits {
  return mode === 'eval' ? 'eval_score' : 'pa_extraction_ev';
}

function modeSqlLiteral(mode: LearningMode): 'eval' | 'pa' {
  return mode === 'eval' ? 'eval' : 'pa';
}

function periodClause(period: Period): string {
  switch (period) {
    case '7d':
      return "AND run_timestamp > NOW() - INTERVAL '7 days'";
    case '30d':
      return "AND run_timestamp > NOW() - INTERVAL '30 days'";
    case '90d':
      return "AND run_timestamp > NOW() - INTERVAL '90 days'";
    default:
      return '';
  }
}

function asBool(value: unknown): boolean {
  return value === true || value === 't' || value === 'true' || value === 1;
}

function emptyScorePayload(mode: LearningMode, period: Period) {
  return {
    distribution: [] as Array<{ bucket: number; count: number; percentage: number }>,
    metadata: {
      total_count: 0,
      avg_score: 0,
      median_score: 0,
      period,
      mode,
      score_units: scoreUnits(mode),
      metric_version: null as string | null,
      metric_version_mixed: false,
      bin_width: mode === 'eval' ? 10 : 1,
      max_bucket: 0,
    },
  };
}

router.get('/api/learning/score-distribution', async (c) => {
  const mode = parseMode(c.req.query('mode'));
  if (!mode) {
    return c.json({ error: 'mode must be eval or pa' }, 400);
  }

  const period = parsePeriod(c.req.query('period'));
  const metricVersion = c.req.query('metric_version') || '';
  // Optional metric_version is raw user input — do not put it in the cache key
  // (unbounded cardinality on a public endpoint). Dashboard callers omit it.
  const cacheable = metricVersion === '';
  const cacheKey = `${mode}:${period}`;

  if (cacheable) {
    const cached = _scoreDistributionCache.get(cacheKey);
    const now = Date.now();
    if (cached && now - cached.ts < SCORE_DIST_CACHE_TTL) {
      return c.json(cached.data);
    }
  }

  const modeLiteral = modeSqlLiteral(mode);
  const timeClause = periodClause(period);
  const queryParams: string[] = [];
  const metricVersionClause = metricVersion
    ? (queryParams.push(metricVersion), 'AND metric_version = $1')
    : '';

  const widthSelect = mode === 'eval'
    ? '10::numeric AS bin_width'
    : `COALESCE((
        SELECT w FROM (VALUES ${PA_NICE_WIDTHS.map((w) => `(${w})`).join(',')}) AS widths(w)
        WHERE w >= GREATEST(COALESCE(s.max_score, 0) / 15.0, 1)
        ORDER BY w
        LIMIT 1
      ), 50000)::numeric AS bin_width`;

  const bucketExpr = mode === 'eval'
    ? 'floor(score / 10) * 10'
    : 'floor(fr.score / w.bin_width) * w.bin_width';

  try {
    const result = await sql.unsafe(`
      WITH filtered_runs AS (
        SELECT optimization_score as score, metric_version
        FROM runs
        WHERE optimization_score IS NOT NULL AND optimization_score > 0
          AND optimization_mode = '${modeLiteral}'
          AND run_timestamp >= '${V5_RESET}' ${timeClause}
          ${metricVersionClause}
      ),
      stats AS (
        SELECT
          COUNT(*)::bigint AS total_count,
          AVG(score) AS avg_score,
          PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY score) AS median_score,
          MAX(score) AS max_score,
          MAX(metric_version) AS metric_version,
          (COUNT(DISTINCT metric_version) > 1) AS metric_version_mixed
        FROM filtered_runs
      ),
      width AS (
        SELECT ${widthSelect} FROM stats s
      ),
      distribution AS (
        SELECT
          ${bucketExpr} as bucket,
          count(*) as count
        FROM filtered_runs fr
        CROSS JOIN width w
        GROUP BY 1
      )
      SELECT
        d.bucket,
        d.count,
        ROUND((d.count * 100.0 / NULLIF(s.total_count, 0))::numeric, 1) as percentage,
        s.total_count,
        ROUND(s.avg_score::numeric, 1) as avg_score,
        ROUND(s.median_score::numeric, 1) as median_score,
        s.metric_version,
        s.metric_version_mixed,
        w.bin_width
      FROM stats s
      CROSS JOIN width w
      LEFT JOIN distribution d ON TRUE
      ORDER BY d.bucket
    `, queryParams);

    const firstRow = result[0] || {};
    const distribution = result
      .filter((r: { bucket: unknown }) => r.bucket !== null && r.bucket !== undefined)
      .map((r: { bucket: number; count: number; percentage: number }) => ({
        bucket: Number(r.bucket),
        count: Number(r.count),
        percentage: Number(r.percentage),
      }));

    const binWidth = mode === 'eval' ? 10 : (Number(firstRow.bin_width) || 1);
    const maxBucket = distribution.reduce((max, row) => Math.max(max, row.bucket), 0);
    const totalCount = Number(firstRow.total_count) || 0;

    const response = {
      distribution,
      metadata: {
        total_count: totalCount,
        avg_score: Number(firstRow.avg_score) || 0,
        median_score: Number(firstRow.median_score) || 0,
        period,
        mode,
        score_units: scoreUnits(mode),
        metric_version: firstRow.metric_version == null ? null : String(firstRow.metric_version),
        metric_version_mixed: asBool(firstRow.metric_version_mixed),
        bin_width: binWidth,
        max_bucket: maxBucket,
      },
    };

    if (cacheable) {
      if (_scoreDistributionCache.size >= SCORE_DIST_CACHE_MAX) {
        const oldest = _scoreDistributionCache.keys().next().value;
        if (oldest !== undefined) _scoreDistributionCache.delete(oldest);
      }
      _scoreDistributionCache.set(cacheKey, { data: response, ts: Date.now() });
    }
    return c.json(response);
  } catch (error) {
    console.error('Score distribution error:', error);
    return c.json(emptyScorePayload(mode, period));
  }
});

router.get('/api/learning/regime-performance', async (c) => {
  const mode = parseMode(c.req.query('mode'));
  if (!mode) {
    return c.json({ error: 'mode must be eval or pa' }, 400);
  }

  const metricVersion = c.req.query('metric_version');
  const modeLiteral = modeSqlLiteral(mode);

  try {
    const rows = await sql`
      SELECT
        r.strategy_type_id,
        r.regime_id,
        reg.name as regime_name,
        COUNT(*) as total_runs,
        SUM(CASE WHEN r.passed_filter = true THEN 1 ELSE 0 END) as wins,
        ROUND(AVG(r.optimization_score)::numeric, 2) as avg_optimization_score,
        ROUND((SUM(CASE WHEN r.passed_filter = true THEN 1 ELSE 0 END)::numeric / NULLIF(COUNT(*), 0) * 100)::numeric, 1) as win_rate,
        MAX(r.metric_version) as metric_version
      FROM runs r
      LEFT JOIN regimes reg ON reg.id = r.regime_id
      WHERE r.optimization_score IS NOT NULL
        AND r.optimization_mode = ${modeLiteral}
        ${metricVersion ? sql`AND r.metric_version = ${metricVersion}` : sql``}
      GROUP BY r.strategy_type_id, r.regime_id, reg.name
      ORDER BY avg_optimization_score DESC NULLS LAST
    `;

    const versions = [...new Set(
      rows
        .map((row: { metric_version?: string | null }) => row.metric_version)
        .filter((value: string | null | undefined): value is string => Boolean(value)),
    )];
    const performance = rows.map(({ metric_version: _metricVersion, ...rest }: { metric_version?: string | null }) => rest);

    return c.json({
      mode,
      score_units: scoreUnits(mode),
      metric_version: versions.length ? versions.reduce((a, b) => (a > b ? a : b)) : null,
      metric_version_mixed: versions.length > 1,
      performance,
    });
  } catch (error) {
    console.error('Regime performance error:', error);
    return c.json({
      mode,
      score_units: scoreUnits(mode),
      metric_version: null,
      metric_version_mixed: false,
      performance: [],
    });
  }
});

router.get('/api/learning/activity', async (c) => {
  const limit = parseInt(c.req.query('limit') || '20');
  const rawMode = c.req.query('mode');
  const mode = rawMode ? parseMode(rawMode) : null;
  if (rawMode && !mode) {
    return c.json({ error: 'mode must be eval or pa' }, 400);
  }

  try {
    const activity = await sql`
      SELECT
        r.id as run_id,
        r.strategy_type_id,
        r.instrument_id,
        r.passed_filter as passed,
        r.apex_potential_score as score,
        r.run_timestamp as timestamp,
        r.failure_reason,
        r.optimization_mode
      FROM runs r
      WHERE r.apex_potential_score IS NOT NULL
        ${mode ? sql`AND r.optimization_mode = ${mode}` : sql``}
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
