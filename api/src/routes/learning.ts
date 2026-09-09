/**
 * /api/learning/* — score distribution, regime performance, activity timeline.
 *
 * Read-only. No mutations, no auth middleware.
 */

import { Hono } from 'hono';
import { sql } from '../db';
import { MODES, PERIODS, parseBoundedInt, parseEnum, type Mode, type Period } from '../lib/query-params';
import { createReadCache } from '../lib/read-cache';

type ScoreUnits = 'eval_score' | 'pa_extraction_ev';

type ScoreDistPayload = {
  distribution: Array<{ bucket: number; count: number; percentage: number }>;
  metadata: {
    total_count: number;
    avg_score: number;
    median_score: number;
    period: Period;
    mode: Mode;
    score_units: ScoreUnits;
    metric_version: string | null;
    metric_version_mixed: boolean;
    bin_width: number;
    max_bucket: number;
    stale?: boolean;
  };
};

// Cache keyed by mode:period (gotcha #12 — never mix eval/PA).
// Full aggregation scan of the 46GB `runs` table on every request was hitting
// the 10s statement_timeout under engine load (issue #165).
const SCORE_DIST_CACHE_TTL = 60_000;
const SCORE_DIST_CACHE_MAX = 16;
export const _scoreDistributionCache = createReadCache<ScoreDistPayload>({
  ttlMs: SCORE_DIST_CACHE_TTL,
  maxEntries: SCORE_DIST_CACHE_MAX,
});

// Gotcha #9: V5.1 dual-mode reset. Previous 2026-03-12 stamp was V5.0 and mixed
// a few days of pre-mode runs into period=all histograms.
const V5_RESET = '2026-03-15 13:46:00';
const PA_NICE_WIDTHS = [1, 2, 5, 10, 20, 50, 100, 200, 500, 1000, 2000, 5000, 10000, 20000, 50000] as const;

const router = new Hono();

function scoreUnits(mode: Mode): ScoreUnits {
  return mode === 'eval' ? 'eval_score' : 'pa_extraction_ev';
}

function modeSqlLiteral(mode: Mode): 'eval' | 'pa' {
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

async function loadScoreDistribution(
  mode: Mode,
  period: Period,
  metricVersion: string,
): Promise<ScoreDistPayload> {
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

  return {
    distribution,
    metadata: {
      total_count: Number(firstRow.total_count) || 0,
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
}

router.get('/api/learning/score-distribution', async (c) => {
  const modeParsed = parseEnum(c.req.query('mode'), MODES, { name: 'mode' });
  if (!modeParsed.ok) {
    return c.json({ error: modeParsed.error }, 400);
  }
  const mode = modeParsed.value;

  const periodParsed = parseEnum(c.req.query('period'), PERIODS, { default: 'all', name: 'period' });
  if (!periodParsed.ok) {
    return c.json({ error: periodParsed.error }, 400);
  }
  const period = periodParsed.value;

  const metricVersion = c.req.query('metric_version') || '';
  // Optional metric_version is raw user input — do not put it in the cache key
  // (unbounded cardinality on a public endpoint). Dashboard callers omit it.
  const cacheable = metricVersion === '';
  const cacheKey = `${mode}:${period}`;

  try {
    const payload = cacheable
      ? await _scoreDistributionCache.coalesce(cacheKey, () => loadScoreDistribution(mode, period, metricVersion))
      : await loadScoreDistribution(mode, period, metricVersion);
    return c.json(payload);
  } catch (error) {
    console.error('Score distribution error:', error);
    const stale = cacheable ? _scoreDistributionCache.getStale(cacheKey) : undefined;
    if (stale) {
      return c.json({
        ...stale,
        metadata: { ...stale.metadata, stale: true },
      });
    }
    return c.json({ error: 'score distribution query failed' }, 500);
  }
});

router.get('/api/learning/regime-performance', async (c) => {
  const modeParsed = parseEnum(c.req.query('mode'), MODES, { name: 'mode' });
  if (!modeParsed.ok) {
    return c.json({ error: modeParsed.error }, 400);
  }
  const mode = modeParsed.value;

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
    return c.json({ error: 'regime performance query failed', mode }, 500);
  }
});

router.get('/api/learning/activity', async (c) => {
  const limit = parseBoundedInt(c.req.query('limit'), { default: 20, min: 1, max: 100 });
  const rawMode = c.req.query('mode');
  const modeParsed = rawMode ? parseEnum(rawMode, MODES, { name: 'mode' }) : null;
  if (modeParsed && !modeParsed.ok) {
    return c.json({ error: modeParsed.error }, 400);
  }
  const mode = modeParsed?.ok ? modeParsed.value : null;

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
    return c.json({ error: 'activity query failed' }, 500);
  }
});

export default router;
