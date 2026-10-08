/**
 * /api/leaderboard/* and /api/categories/* — read-only ranking views.
 *
 * No mutations, no auth middleware.
 */

import { Hono } from 'hono';
import { sql } from '../db';
import {
  assessFreshness,
  STALE_DATA_DAYS,
  type FreshnessAssessment,
} from '../lib/leaderboard-freshness';
import {
  toCandidateEntry,
  CANDIDATE_SORT_COLUMNS,
  DEFAULT_CANDIDATE_SORT,
  type CandidateLeaderboardRow,
} from '../lib/candidate-leaderboard';
import {
  CANDIDATE_PAGE_MAX,
  DEFAULT_OFFSET_MAX,
  DEFAULT_PAGE,
  MODES,
  PROFIT_PERIODS,
  parseBoundedInt,
  parseEnum,
} from '../lib/query-params';

const router = new Hono();

type FreshnessTimestamp = Date | string | null | undefined;
type FirmCategoryRow = Record<string, unknown> & {
  fresh_data_end?: FreshnessTimestamp;
};

function decorateFirmCategoryFreshness<T extends FirmCategoryRow>(
  categories: T[],
): Array<Omit<T, keyof FreshnessAssessment> & FreshnessAssessment> {
  return categories.map((category) => ({
    ...category,
    ...assessFreshness(category.fresh_data_end),
  }));
}

// Epic #405 Phase 0 — funded (PA) ranking source.
//
// When the funded-seat picker (FindStrategy / RecommendPA reads this endpoint as
// its source of truth) selects winners for FUNDED seats it must rank PA-MODE
// winners (`winner_mode='pa'`, MODE-1 "Survival/Income") by the firm-faithful
// `winner_firm_scores` table — NOT cross-deploy eval-sprint winners
// (`winner_mode='eval'`, MODE-0 "Target Reach/Sprint") into funded seats.
//
// The non-apex branch of /api/categories/firm already ranks by winner_firm_scores
// (wfs.pa_score), but historically applied NO winner_mode filter, so eval-mode
// winners leaked into the funded leaderboard (verified 2026-05-31: bulenox phase=pa
// surfaced 1,957 eval-mode winners alongside 4,270 pa-mode, and the top categories
// were ranked by eval-mode winners). This flag gates the fix:
//   firm_table (default) → filter funded (phase='pa') ranking to winner_mode='pa'
//   legacy               → prior behavior (no winner_mode filter) for rollback
//
// Apex is intentionally excluded: winner_firm_scores has zero apex rows by design
// (Apex is the native discovery target, scored by apex_potential_score), so the
// apex branch is unaffected by this flag.
const CATEGORY_FIRMS = new Set(['apex', 'tradeify', 'bulenox', 'mffu', 'lucid']);

type FirmCategoryStatus = 'Eligible' | 'Ineligible' | 'Pending' | 'Unscored' | 'Stale';

type NormalizedFirmCategoryRow = FirmCategoryRow & {
  eligibility_status?: FirmCategoryStatus;
  status_reason?: string;
};

function normalizeFirmCategoryFreshness(
  categories: NormalizedFirmCategoryRow[],
): Array<NormalizedFirmCategoryRow & FreshnessAssessment> {
  return decorateFirmCategoryFreshness(categories).map((category) => {
    if (category.eligibility_status === 'Eligible' && category.stale) {
      return {
        ...category,
        eligibility_status: 'Stale' as const,
        status_reason: category.fresh_data_end
          ? `Current score data is more than ${STALE_DATA_DAYS} days old`
          : 'Current score data cutoff is unknown',
      };
    }
    return category;
  });
}

router.get('/api/leaderboard', async (c) => {
  const limit = parseBoundedInt(c.req.query('limit'), DEFAULT_PAGE);
  const offset = parseBoundedInt(c.req.query('offset'), { default: 0, min: 0, max: DEFAULT_OFFSET_MAX });
  const strategy = c.req.query('strategy');
  const instrument = c.req.query('instrument');
  const phase = c.req.query('phase'); // 1, 2, 3, or 'all'
  const status = c.req.query('status'); // refinement_status filter (pending, refining, refined)
  const winnerModeParsed = c.req.query('mode')
    ? parseEnum(c.req.query('mode'), MODES, { name: 'mode' })
    : null;
  if (winnerModeParsed && !winnerModeParsed.ok) {
    return c.json({ error: winnerModeParsed.error }, 400);
  }
  const winnerMode = winnerModeParsed?.ok ? winnerModeParsed.value : undefined;
  const metricVersion = c.req.query('metric_version');
  const includeLegacy = c.req.query('include_legacy') === 'true';
  const sort = c.req.query('sort') || 'optimization_score';
  const order = c.req.query('order') || 'desc';
  const profitPeriodParsed = parseEnum(c.req.query('profit_period'), PROFIT_PERIODS, {
    default: '90',
    name: 'profit_period',
  });
  if (!profitPeriodParsed.ok) {
    return c.json({ error: profitPeriodParsed.error }, 400);
  }
  const profitPeriod = profitPeriodParsed.value;
  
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

  // V6: hide_stale=true filters to fresh_score_at >= Databento cutoff. Defaults OFF here;
  // the dashboard sets it ON by default. Stale = NULL fresh_score_at OR older than cutoff.
  const hideStale = c.req.query('hide_stale') === 'true';
  const FRESH_CUTOFF = '2026-04-26 15:11:00';

  // #1489: verdict filter — orthogonal to eligibility (#1460). Whitelisted to a
  // fixed set, so the filter is a static fragment (never interpolated from input).
  const verdictParam = c.req.query('verdict') || 'exclude_rejected';
  const verdictFilter: string =
    verdictParam === 'validated_only'
      ? `AND w.edge_status = 'edge_validated'`
      : verdictParam === 'all'
        ? ''
        : `AND w.edge_status IS DISTINCT FROM 'edge_rejected' AND w.edge_status IS DISTINCT FROM 'edge_rejected_final'`;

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
    'refinement_status': 'refinement_status',
    'fresh_score': 'fresh_score',
    'fresh_score_at': 'fresh_score_at',
    'edge_status': 'edge_status'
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
  
  // Map profit period to avg_days columns (already exist in runs table)
  // V5: 30d = Eval pass rate, 90d = PA sustainability, 365d = Payout cycles
  const avgDaysColumn: Record<string, string> = {
    '30': 'r.apex_phase1_avg_days',
    '90': 'r.apex_phase2_avg_days',
    '365': 'r.apex_phase3_avg_days'
  };
  const avgDaysExpr = avgDaysColumn[profitPeriod] || avgDaysColumn['90'];
  
  try {
    // Build the query with dynamic sorting using raw SQL for ORDER BY
    // We use a CTE to compute derived columns, then sort
    // V3.8: Added base_timeframe, required_timeframes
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
          w.metric_version AS winner_metric_version,
          w.apex_phase,
          w.apex_pass_rate,
          COALESCE(w.refinement_status, 'pending') as refinement_status,
          w.winner_mode,
          w.created_at,
          r.regime_id,
          r.profit_factor,
          r.max_drawdown,
          r.total_trades,
          r.backtest_start,
          r.backtest_end,
          r.metric_version AS run_metric_version,
          COALESCE(w.base_timeframe, r.base_timeframe, '1m') as base_timeframe,
          COALESCE(w.required_timeframes, r.required_timeframes, ARRAY['1m']) as required_timeframes,
          COALESCE(w.trades_per_tradeable_day, 
            CASE 
              WHEN r.backtest_end IS NOT NULL AND r.backtest_start IS NOT NULL 
                AND r.backtest_end > r.backtest_start 
              THEN r.total_trades::float / NULLIF(r.backtest_end - r.backtest_start, 0)
              ELSE NULL 
            END
          ) as trades_per_day,
          COALESCE(r.optimization_score, r.apex_potential_score) as optimization_score,
          COALESCE(r.phase1_score, r.apex_potential_score) as phase1_score,
          COALESCE(r.phase2_score, r.apex_potential_score * 0.9) as phase2_score,
          COALESCE(r.phase3_score, r.apex_potential_score * 0.8) as phase3_score,
          w.fresh_score,
          w.fresh_score_at,
          w.rth_realizable_net,
          w.rth_fresh_score,
          w.rth_forward_score,
          w.rth_total_trades,
          w.rth_net_ratio,
          w.rth_scored_at,
          w.apex_potential_score as winner_apex_potential_score,
          w.live_enabled,
          -- #726 Session Grid: display-only TUNING attribute (which session window the
          -- backtest re-ranked best). NOT a promotion signal — see the promotion proc
          -- guard in scripts/__tests__/session_grid_not_promotion_gate.test.ts.
          w.best_session,
          w.session_scored_at,
          w.session_grid_version,
          w.edge_status,
          ${profitColumn} as period_profit,
          ${avgDaysExpr} as avg_days_to_pass
        FROM winners w
        JOIN runs r ON r.id = w.run_id AND r.optimization_mode = w.winner_mode
        WHERE r.apex_potential_score IS NOT NULL
          AND w.status NOT IN ('disqualified', 'invalid_contract_size'${includeLegacy ? '' : ", 'archived'"})
        ${verdictFilter}
        ${hideStale ? `AND w.fresh_score_at >= '${FRESH_CUTOFF}'::timestamp` : ''}
        ${strategy ? `AND w.strategy_type_id = '${strategy.replace(/'/g, "''")}'` : ''}
        ${instrument ? `AND w.instrument_id = '${instrument.replace(/'/g, "''")}'` : ''}
        ${status ? `AND w.refinement_status = '${status.replace(/'/g, "''")}'` : ''}
        ${phase && phase !== 'all' ? `AND w.apex_phase >= ${parseInt(phase)}` : ''}
        ${winnerMode ? `AND w.winner_mode = '${winnerMode.replace(/'/g, "''")}'` : ''}
        ${metricVersion ? `AND w.metric_version = '${metricVersion.replace(/'/g, "''")}'` : ''}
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
          w.metric_version AS winner_metric_version,
          r.max_drawdown,
          r.profit_factor,
          r.total_trades,
          r.backtest_start,
          r.backtest_end,
          r.metric_version AS run_metric_version,
          COALESCE(w.trades_per_tradeable_day,
            CASE 
              WHEN r.backtest_end IS NOT NULL AND r.backtest_start IS NOT NULL 
                AND r.backtest_end > r.backtest_start 
              THEN r.total_trades::float / NULLIF(r.backtest_end - r.backtest_start, 0)
              ELSE NULL 
            END
          ) as trades_per_day,
          ${avgDaysExpr} as avg_days_to_pass
        FROM winners w
        JOIN runs r ON r.id = w.run_id AND r.optimization_mode = w.winner_mode
        WHERE r.apex_potential_score IS NOT NULL
          AND w.status NOT IN ('disqualified', 'invalid_contract_size'${includeLegacy ? '' : ", 'archived'"})
        ${verdictFilter}
        ${hideStale ? `AND w.fresh_score_at >= '${FRESH_CUTOFF}'::timestamp` : ''}
        ${strategy ? `AND w.strategy_type_id = '${strategy.replace(/'/g, "''")}'` : ''}
        ${instrument ? `AND w.instrument_id = '${instrument.replace(/'/g, "''")}'` : ''}
        ${status ? `AND w.refinement_status = '${status.replace(/'/g, "''")}'` : ''}
        ${phase && phase !== 'all' ? `AND w.apex_phase >= ${parseInt(phase)}` : ''}
        ${winnerMode ? `AND w.winner_mode = '${winnerMode.replace(/'/g, "''")}'` : ''}
        ${metricVersion ? `AND w.metric_version = '${metricVersion.replace(/'/g, "''")}'` : ''}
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
router.get('/api/leaderboard/phase1', async (c) => {
  const limit = parseBoundedInt(c.req.query('limit'), DEFAULT_PAGE);
  const offset = parseBoundedInt(c.req.query('offset'), { default: 0, min: 0, max: DEFAULT_OFFSET_MAX });
  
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

router.get('/api/leaderboard/phase2', async (c) => {
  const limit = parseBoundedInt(c.req.query('limit'), DEFAULT_PAGE);
  const offset = parseBoundedInt(c.req.query('offset'), { default: 0, min: 0, max: DEFAULT_OFFSET_MAX });
  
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

router.get('/api/leaderboard/phase3', async (c) => {
  const limit = parseBoundedInt(c.req.query('limit'), DEFAULT_PAGE);
  const offset = parseBoundedInt(c.req.query('offset'), { default: 0, min: 0, max: DEFAULT_OFFSET_MAX });
  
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

router.get('/api/leaderboard/overall', async (c) => {
  const limit = parseBoundedInt(c.req.query('limit'), DEFAULT_PAGE);
  const offset = parseBoundedInt(c.req.query('offset'), { default: 0, min: 0, max: DEFAULT_OFFSET_MAX });
  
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
// CATEGORY LEADERBOARD (V3.6)
// Groups strategies by (strategy_type, instrument, timeframe)
// ═══════════════════════════════════════════════════════════════════════════

// Get all categories with aggregated data
router.get('/api/categories', async (c) => {
  const limit = parseBoundedInt(c.req.query('limit'), DEFAULT_PAGE);
  const offset = parseBoundedInt(c.req.query('offset'), { default: 0, min: 0, max: DEFAULT_OFFSET_MAX });
  const strategy = c.req.query('strategy');
  const instrument = c.req.query('instrument');
  const minVariantsRaw = c.req.query('min_variants');
  const minVariants = minVariantsRaw
    ? parseBoundedInt(minVariantsRaw, { default: 0, min: 0, max: DEFAULT_OFFSET_MAX })
    : null;
  const minScore = c.req.query('min_score') ? parseFloat(c.req.query('min_score')!) : null;
  const sort = c.req.query('sort') || 'score';
  const order = c.req.query('order') || 'desc';
  const phase = c.req.query('phase') || 'combined'; // 'combined', '1', '2', '3'
  const includeLegacy = c.req.query('include_legacy') === 'true';
  const categoryView = includeLegacy ? sql`category_leaderboard_all` : sql`category_leaderboard`;

  // Map sort param to column based on phase
  const phaseScoreMap: Record<string, string> = {
    'combined': 'best_score',
    '1': 'phase1_score',
    '2': 'phase2_score',
    '3': 'phase3_score'
  };

  const sortMap: Record<string, string> = {
    'score': phaseScoreMap[phase] || 'best_score',
    'variants': 'variant_count',
    'newest': 'last_discovered',
    'name': 'strategy_type_id',
    'pass_rate': phase === '1' ? 'phase1_pass_rate' : phase === '2' ? 'phase2_pass_rate' : phase === '3' ? 'phase3_pass_rate' : 'phase1_pass_rate',
    'avg_days': phase === '1' ? 'phase1_avg_days' : phase === '2' ? 'phase2_avg_days' : phase === '3' ? 'phase3_avg_days' : 'phase1_avg_days'
  };

  const sortColumn = sortMap[sort] || phaseScoreMap[phase] || 'best_score';
  const sortOrder = order === 'asc' ? sql`ASC` : sql`DESC`;

  // V3.14.3: Filter by phase pass rate when phase tab selected
  // Only show categories that actually PASS the selected phase (>= 30%)
  const phasePassRateFilter: Record<string, ReturnType<typeof sql>> = {
    '1': sql`AND c.phase1_pass_rate >= 30`,
    '2': sql`AND c.phase2_pass_rate >= 30`,
    '3': sql`AND c.phase3_pass_rate >= 30`,
    'combined': sql``,
  };
  const passRateFilter = phasePassRateFilter[phase] || sql``;

  // V5.1: For PA phase, use PA-specific best winner and filter out categories with no PA winners
  const isPaPhase = phase === '2' || phase === '3';
  const paFilter = isPaPhase ? sql`AND c.phase2_score IS NOT NULL` : sql``;
  // For PA phase, override best_winner columns with PA winner data
  const winnerColumns = isPaPhase
    ? sql`COALESCE(c.best_pa_winner_id, c.best_winner_id) AS best_winner_id,
          COALESCE(c.best_pa_winner_name, c.best_winner_name) AS best_winner_name,
          c.best_winner_params,
          c.apex_pass_rate, c.apex_phase,
          COALESCE(c.pa_profit_factor, c.profit_factor) AS profit_factor,
          COALESCE(c.pa_max_drawdown, c.max_drawdown) AS max_drawdown`
    : sql`c.best_winner_id, c.best_winner_name, c.best_winner_params,
          c.apex_pass_rate, c.apex_phase, c.profit_factor, c.max_drawdown`;
  // V4.1.9: Join winner's fresh score (use best winner for the active phase)
  const bestWinnerIdExpr = isPaPhase
    ? sql`COALESCE(c.best_pa_winner_id, c.best_winner_id)`
    : sql`c.best_winner_id`;

  // User-controlled filters — fragments parameterize the value via tagged template
  const strategyFilter = strategy ? sql`AND c.strategy_type_id = ${strategy}` : sql``;
  const instrumentFilter = instrument ? sql`AND c.instrument_id = ${instrument}` : sql``;
  const minVariantsFilter = minVariants !== null && Number.isFinite(minVariants)
    ? sql`AND c.variant_count >= ${minVariants}` : sql``;
  const minScoreFilter = minScore !== null && Number.isFinite(minScore)
    ? sql`AND c.best_score >= ${minScore}` : sql``;

  try {
    const categories = await sql`
      SELECT
        c.strategy_type_id, c.instrument_id, c.timeframe, c.category_key,
        c.variant_count, c.refined_count, c.best_score, c.avg_score,
        c.phase1_score, c.phase1_pass_rate, c.phase1_avg_days,
        c.phase2_score, c.phase2_pass_rate, c.phase2_avg_days,
        c.phase3_score, c.phase3_pass_rate, c.phase3_avg_days,
        c.first_discovered, c.last_discovered,
        ${winnerColumns},
        c.refinement_status, c.confidence_tier,
        w.fresh_score, w.fresh_score_at, w.recent_score, w.forward_score
      FROM ${categoryView} c
      LEFT JOIN winners w ON w.id = ${bestWinnerIdExpr}
      WHERE 1=1
      ${strategyFilter}
      ${instrumentFilter}
      ${minVariantsFilter}
      ${minScoreFilter}
      ${passRateFilter}
      ${paFilter}
      ORDER BY c.${sql(sortColumn)} ${sortOrder} NULLS LAST
      LIMIT ${limit} OFFSET ${offset}
    `;

    const countResult = await sql`
      SELECT COUNT(*) as count FROM ${categoryView} c
      WHERE 1=1
      ${strategyFilter}
      ${instrumentFilter}
      ${minVariantsFilter}
      ${minScoreFilter}
      ${passRateFilter}
      ${paFilter}
    `;
    
    const total = parseInt(countResult[0].count);
    
    return c.json({
      categories,
      pagination: {
        limit,
        offset,
        total,
        page: Math.floor(offset / limit) + 1,
        totalPages: Math.ceil(total / limit),
        hasMore: offset + categories.length < total
      }
    });
  } catch (error) {
    console.error('Categories error:', error);
    return c.json({ 
      categories: [], 
      pagination: { limit, offset, total: 0, page: 1, totalPages: 0, hasMore: false },
      error: 'Category view may not exist yet. Run migrate_category_leaderboard.sql'
    });
  }
});

// Get all variants within a specific category
router.get('/api/categories/:strategy/:instrument/:timeframe/variants', async (c) => {
  const { strategy, instrument, timeframe } = c.req.param();
  const limit = parseBoundedInt(c.req.query('limit'), { default: 50, min: 1, max: DEFAULT_PAGE.max });
  
  try {
    const variants = await sql`
      SELECT 
        w.id,
        w.name,
        w.parameters,
        w.apex_pass_rate,
        w.apex_phase,
        COALESCE(w.refinement_status, 'pending') as refinement_status,
        w.created_at,
        r.optimization_score AS apex_potential_score,
        r.profit_factor,
        r.max_drawdown
      FROM winners w
      JOIN runs r ON r.id = w.run_id AND r.optimization_mode = w.winner_mode
      WHERE w.strategy_type_id = ${strategy}
        AND w.instrument_id = ${instrument}
        AND COALESCE(w.base_timeframe, extract_timeframe(w.parameters), '1m') = ${timeframe}
        AND w.status NOT IN ('disqualified', 'archived')
        AND COALESCE(r.optimization_score, r.apex_potential_score) IS NOT NULL
      ORDER BY COALESCE(r.optimization_score, r.apex_potential_score) DESC
      LIMIT ${limit}
    `;
    
    return c.json({ variants });
  } catch (error) {
    console.error('Category variants error:', error);
    return c.json({ variants: [], error: String(error) });
  }
});

router.get('/api/categories/firm/:firm', async (c) => {
  const firm = c.req.param('firm');
  const phase = c.req.query('phase') || 'eval';
  const sort = c.req.query('sort') || 'score';
  const order = c.req.query('order') || 'desc';
  const limit = parseBoundedInt(c.req.query('limit'), DEFAULT_PAGE);
  const offset = parseBoundedInt(c.req.query('offset'), { default: 0, min: 0, max: DEFAULT_OFFSET_MAX });
  const strategy = c.req.query('strategy');
  const instrument = c.req.query('instrument');
  const hideStale = c.req.query('hide_stale') === 'true';
  const eligibleOnly = c.req.query('eligible_only') === 'true';

  if (!CATEGORY_FIRMS.has(firm)) {
    return c.json({ error: `Unknown firm: ${firm}` }, 400);
  }

  if (phase !== 'eval' && phase !== 'pa') {
    return c.json({ error: `Unknown phase: ${phase}` }, 400);
  }

  const winnerMode = phase === 'pa' ? 'pa' : 'eval';
  const strategyFilter = strategy ? sql`AND w.strategy_type_id = ${strategy}` : sql``;
  const instrumentFilter = instrument ? sql`AND w.instrument_id = ${instrument}` : sql``;
  const sortOrder = order === 'asc' ? sql`ASC` : sql`DESC`;
  const staleFilter = hideStale
    ? sql`AND fresh_data_end > NOW() - (${STALE_DATA_DAYS + 1} * INTERVAL '1 day')`
    : sql``;
  const eligibilityFilter = eligibleOnly
    ? sql`AND eligibility_status = 'Eligible' AND fresh_data_end > NOW() - (${STALE_DATA_DAYS + 1} * INTERVAL '1 day')`
    : sql``;
  // #2108: non-Apex fresh_data_end is the strategy's own freshness, so
  // eligible_only must additionally require FRESH FIRM evidence (Apex has no
  // separate firm score and keeps eligibilityFilter unchanged).
  const firmEligibilityFilter = eligibleOnly
    ? sql`AND eligibility_status = 'Eligible' AND firm_score_data_end > NOW() - (${STALE_DATA_DAYS + 1} * INTERVAL '1 day') AND fresh_data_end > NOW() - (${STALE_DATA_DAYS + 1} * INTERVAL '1 day')`
    : sql``;

  // #1489: verdict filter — orthogonal to eligibility (#1460). Whitelisted to a
  // fixed set, so the filter is a static fragment (never interpolated from input).
  const verdictParam = c.req.query('verdict') || 'exclude_rejected';
  const verdictFilter: ReturnType<typeof sql> =
    verdictParam === 'validated_only'
      ? sql`AND edge_status = 'edge_validated'`
      : verdictParam === 'all'
        ? sql``
        : sql`AND edge_status IS DISTINCT FROM 'edge_rejected' AND edge_status IS DISTINCT FROM 'edge_rejected_final'`;

  // Every lens starts from the same winner-derived category universe. A missing
  // firm score is therefore returned as Pending/Unscored instead of silently
  // removing the category. The API's pass_rate and duration always describe the
  // representative winner (never a category average paired with another row).
  if (firm === 'apex') {
    const sortExprMap: Record<string, ReturnType<typeof sql>> = {
      score: sql`ranking_score`,
      pass_rate: sql`pass_rate`,
      avg_days: sql`duration`,
      variants: sql`variant_count`,
      name: sql`strategy_type_id`,
      newest: sql`rescored_at`,
      recent: sql`recent_score`,
      forward: sql`forward_score`,
    };
    const sortExpr = Object.prototype.hasOwnProperty.call(sortExprMap, sort)
      ? sortExprMap[sort]
      : sortExprMap.score;

    // Apex order is current + causal and deliberately NOT fresh_score: that
    // display score is capped at 100. The uncapped risk-adjusted metric is
    // fresh_net_profit / abs(fresh_max_drawdown), followed by causal PF,
    // representative pass-rate/duration, discovery score, and id.
    const apexCte = sql`
      WITH universe AS (
        SELECT
          w.*,
          COALESCE(w.base_timeframe, r.base_timeframe, '1m') AS timeframe,
          w.apex_potential_score AS discovery_score,
          CASE
            WHEN w.fresh_net_profit IS NOT NULL
             AND NULLIF(ABS(w.fresh_max_drawdown), 0) IS NOT NULL
            THEN w.fresh_net_profit / NULLIF(ABS(w.fresh_max_drawdown), 0)
            ELSE NULL
          END AS uncapped_risk_adjusted,
          CASE WHEN w.fresh_net_profit < 0 OR w.fresh_profit_factor < 1.0 THEN 1 ELSE 0 END AS loser_tier
        FROM winners w
        JOIN runs r ON r.id = w.run_id AND r.optimization_mode = w.winner_mode
        WHERE w.winner_mode = ${winnerMode}
          AND w.status IN ('discovered', 'validated')
          -- Fail closed: only current, persisted floor passes may define a deployable category.
          AND w.sl_floor_status = 'pass'
          AND r.optimization_mode = ${winnerMode}
          ${strategyFilter}
          ${instrumentFilter}
      ), ranked AS (
        SELECT *,
          COUNT(*) OVER (PARTITION BY strategy_type_id, instrument_id, timeframe)::int AS category_variant_count,
          COUNT(*) FILTER (WHERE edge_status = 'edge_validated') OVER (PARTITION BY strategy_type_id, instrument_id, timeframe)::int AS validated_count,
          COUNT(*) FILTER (WHERE edge_status = 'discovered') OVER (PARTITION BY strategy_type_id, instrument_id, timeframe)::int AS discovered_count,
          COUNT(*) FILTER (WHERE edge_status IN ('edge_rejected', 'edge_rejected_final')) OVER (PARTITION BY strategy_type_id, instrument_id, timeframe)::int AS rejected_count,
          ROW_NUMBER() OVER (
          PARTITION BY strategy_type_id, instrument_id, timeframe
          ORDER BY
            (edge_status IN ('edge_rejected', 'edge_rejected_final')) ASC,
            COALESCE(fresh_data_end > NOW() - (${STALE_DATA_DAYS + 1} * INTERVAL '1 day') AND fresh_score_at IS NOT NULL, false) DESC,
            loser_tier ASC,
            uncapped_risk_adjusted DESC NULLS LAST,
            fresh_profit_factor DESC NULLS LAST,
            apex_pass_rate DESC NULLS LAST,
            apex_avg_days ASC NULLS LAST,
            discovery_score DESC NULLS LAST,
            id DESC
        ) AS representative_rank
        FROM universe
      ), normalized AS (
        SELECT
          strategy_type_id,
          instrument_id,
          timeframe,
          strategy_type_id || ':' || instrument_id || ':' || timeframe AS category_key,
          ${firm}::text AS firm,
          ${phase}::text AS phase,
          category_variant_count AS variant_count,
          category_variant_count AS compatible_count,
          id::text AS best_winner_id,
          name AS best_winner_name,
          parameters AS best_winner_params,
          edge_status,
          validated_count,
          discovered_count,
          rejected_count,
          fresh_score AS display_score,
          recent_score,
          recent_score_at,
          -- #1343 AC8: explicit evidence age so a 7-week-old recency score can
          -- never render identically to a current one (the Omega Widow-497c
          -- regression: recommended off a score stamped 2026-06-06).
          FLOOR(EXTRACT(EPOCH FROM (now() - recent_score_at)) / 86400)::int AS recent_score_age_days,
          forward_score,
          forward_score_at,
          uncapped_risk_adjusted AS ranking_score,
          discovery_score,
          'fresh_net_profit / abs(fresh_max_drawdown)'::text AS ranking_provenance,
          'fresh_score (capped display metric)'::text AS display_score_provenance,
          apex_pass_rate * 100.0 AS pass_rate,
          apex_avg_days AS duration,
          ${phase === 'pa'
            ? 'Apex evaluation days associated with the representative PA winner; PA cycles are not persisted'
            : 'Average Apex evaluation days to pass'}::text AS duration_label,
          'days'::text AS duration_unit,
          fresh_profit_factor AS profit_factor,
          fresh_max_drawdown AS max_drawdown,
          fresh_score_at AS rescored_at,
          fresh_data_end,
          CASE
            WHEN fresh_score_at IS NULL OR uncapped_risk_adjusted IS NULL THEN 'Unscored'
            WHEN loser_tier = 1 THEN 'Ineligible'
            ELSE 'Eligible'
          END AS eligibility_status,
          CASE
            WHEN fresh_score_at IS NULL THEN 'No current causal re-score is available'
            WHEN uncapped_risk_adjusted IS NULL THEN 'Current risk-adjusted evidence is incomplete'
            WHEN loser_tier = 1 THEN 'Current causal evidence is net-losing'
            ELSE 'Current causal evidence is eligible'
          END AS status_reason
        FROM ranked
        WHERE representative_rank = 1
      )
    `;

    try {
      const categories = await sql`
        ${apexCte}
        SELECT * FROM normalized
        WHERE 1=1 ${staleFilter} ${eligibilityFilter} ${verdictFilter}
        ORDER BY
          COALESCE(fresh_data_end > NOW() - (${STALE_DATA_DAYS + 1} * INTERVAL '1 day'), false) DESC,
          CASE eligibility_status WHEN 'Eligible' THEN 0 WHEN 'Unscored' THEN 1 WHEN 'Pending' THEN 1 ELSE 2 END ASC,
          ${sortExpr} ${sortOrder} NULLS LAST,
          ranking_score DESC NULLS LAST,
          pass_rate DESC NULLS LAST,
          duration ASC NULLS LAST,
          discovery_score DESC NULLS LAST,
          category_key ASC
        LIMIT ${limit} OFFSET ${offset}
      `;
      const countResult = await sql`
        ${apexCte}
        SELECT COUNT(*) AS count FROM normalized
        WHERE 1=1 ${staleFilter} ${eligibilityFilter} ${verdictFilter}
      `;
      const decoratedCategories = normalizeFirmCategoryFreshness(categories);
      const total = parseInt(countResult[0]?.count || '0');
      return c.json({
        categories: decoratedCategories,
        firm,
        phase,
        semantics: {
          ranking_score: 'Uncapped current net profit divided by absolute current max drawdown',
          display_score: 'Capped current refresh score; display only',
          recent_score: 'Last-30-day re-backtest proxy score (0-100); 0.0 can also mean fewer than 10 trades in the window. The band alone cannot arbitrate a regime -- see recent_score_age_days and the winner decision brief regime state (#1343).',
          recent_score_age_days: 'Whole days since recent_score was computed. Null means never scored. A large value means the score is stale evidence, not a current reading (#1343 AC8).',
          forward_score: 'Out-of-sample proxy score from the winner discovery date forward (0-100); 0.0 can also mean fewer than 10 trades in the window',
          pass_rate: 'Representative winner stored Apex pass rate (percentage points)',
          duration: phase === 'pa'
            ? 'Apex evaluation days associated with the representative PA winner; Apex PA cycles are not persisted'
            : 'Representative winner average Apex evaluation days to pass',
          universe: 'All active winner categories for the selected phase; status explains firm eligibility',
        },
        pagination: { limit, offset, total, page: Math.floor(offset / limit) + 1, totalPages: Math.ceil(total / limit), hasMore: offset + decoratedCategories.length < total },
      });
    } catch (error) {
      console.error('Firm categories error (apex):', error);
      return c.json({ error: 'Current Apex category evidence is unavailable', categories: [], firm, phase, pagination: { limit, offset, total: 0, page: 1, totalPages: 0, hasMore: false } }, 500);
    }
  }

  const scoreCol = phase === 'pa' ? sql`wfs.pa_net_received_cash` : sql`wfs.eval_score`;
  const passRateCol = phase === 'pa' ? sql`wfs.pa_survival_rate` : sql`wfs.eval_pass_rate`;
  const durationCol = phase === 'pa' ? sql`wfs.pa_avg_cycles` : sql`wfs.eval_avg_days`;
  const sortExprMap: Record<string, ReturnType<typeof sql>> = {
    score: sql`ranking_score`,
    pass_rate: sql`pass_rate`,
    avg_days: sql`duration`,
    variants: sql`variant_count`,
    name: sql`strategy_type_id`,
    newest: sql`rescored_at`,
    recent: sql`recent_score`,
    forward: sql`forward_score`,
  };
  const sortExpr = Object.prototype.hasOwnProperty.call(sortExprMap, sort)
    ? sortExprMap[sort]
    : sortExprMap.score;

  const firmCte = sql`
    WITH universe AS (
      SELECT
        w.id,
        w.name,
        w.parameters,
        w.strategy_type_id,
        w.instrument_id,
        w.edge_status,
        COALESCE(w.base_timeframe, r.base_timeframe, '1m') AS timeframe,
        w.apex_potential_score AS discovery_score,
        w.recent_score,
        w.recent_score_at,
        w.forward_score,
        w.forward_score_at,
        -- #2108: strategy freshness drives hide_stale (same semantics as Apex);
        -- firm-score freshness stays separate as firm_data_end.
        w.fresh_data_end,
        ${scoreCol} AS firm_score,
        ${passRateCol} AS firm_pass_rate,
        ${durationCol} AS firm_duration,
        wfs.scored_at,
        wfs.data_end_timestamp AS firm_data_end,
        wfs.contract_compatible,
        (wfs.winner_id IS NOT NULL) AS has_firm_score_row
      FROM winners w
      JOIN runs r ON r.id = w.run_id AND r.optimization_mode = w.winner_mode
      LEFT JOIN winner_firm_scores_current wfs
        ON wfs.winner_id = w.id
       AND wfs.firm = ${firm}
       AND wfs.account_size = 50000
       AND wfs.economic_optimization_mode = ${phase}
      WHERE w.status IN ('discovered', 'validated')
        AND w.winner_mode = ${winnerMode}
        -- Floor failures and unknowns cannot affect counts, representatives, or Eligible status.
        AND w.sl_floor_status = 'pass'
        AND r.optimization_mode = ${winnerMode}
        ${strategyFilter}
        ${instrumentFilter}
    ), ranked AS (
      SELECT *,
        COUNT(*) OVER (PARTITION BY strategy_type_id, instrument_id, timeframe)::int AS category_variant_count,
        COUNT(*) FILTER (WHERE edge_status = 'edge_validated') OVER (PARTITION BY strategy_type_id, instrument_id, timeframe)::int AS validated_count,
        COUNT(*) FILTER (WHERE edge_status = 'discovered') OVER (PARTITION BY strategy_type_id, instrument_id, timeframe)::int AS discovered_count,
        COUNT(*) FILTER (WHERE edge_status IN ('edge_rejected', 'edge_rejected_final')) OVER (PARTITION BY strategy_type_id, instrument_id, timeframe)::int AS rejected_count,
        COUNT(*) FILTER (WHERE contract_compatible IS TRUE) OVER (PARTITION BY strategy_type_id, instrument_id, timeframe)::int AS category_compatible_count,
        ROW_NUMBER() OVER (
        PARTITION BY strategy_type_id, instrument_id, timeframe
        ORDER BY
          (edge_status IN ('edge_rejected', 'edge_rejected_final')) ASC,
          -- #2108: strategy freshness first, then firm-score freshness.
          COALESCE(fresh_data_end > NOW() - (${STALE_DATA_DAYS + 1} * INTERVAL '1 day'), false) DESC,
          COALESCE(firm_data_end > NOW() - (${STALE_DATA_DAYS + 1} * INTERVAL '1 day'), false) DESC,
          (contract_compatible IS TRUE) DESC,
          (firm_score > 0) DESC,
          firm_score DESC NULLS LAST,
          firm_pass_rate DESC NULLS LAST,
          firm_duration ASC NULLS LAST,
          scored_at DESC NULLS LAST,
          discovery_score DESC NULLS LAST,
          id DESC
      ) AS representative_rank
      FROM universe
    ), normalized AS (
      SELECT
        strategy_type_id,
        instrument_id,
        timeframe,
        strategy_type_id || ':' || instrument_id || ':' || timeframe AS category_key,
        ${firm}::text AS firm,
        ${phase}::text AS phase,
        category_variant_count AS variant_count,
        category_compatible_count AS compatible_count,
        id::text AS best_winner_id,
        name AS best_winner_name,
        parameters AS best_winner_params,
        edge_status,
        validated_count,
        discovered_count,
        rejected_count,
        firm_score AS display_score,
        recent_score,
        recent_score_at,
        -- #1343 AC8: explicit evidence age (see the sibling query above).
        FLOOR(EXTRACT(EPOCH FROM (now() - recent_score_at)) / 86400)::int AS recent_score_age_days,
        forward_score,
        forward_score_at,
        firm_score AS ranking_score,
        discovery_score,
        'winner_firm_scores current firm score'::text AS ranking_provenance,
        'winner_firm_scores current firm score'::text AS display_score_provenance,
        firm_pass_rate * 100.0 AS pass_rate,
        firm_duration AS duration,
        ${phase === 'pa' ? 'Average PA cycles' : 'Average eval days to pass'}::text AS duration_label,
        ${phase === 'pa' ? 'cycles' : 'days'}::text AS duration_unit,
        scored_at AS rescored_at,
        -- #2108: winner freshness (hide_stale) and firm-score freshness are separate.
        fresh_data_end,
        firm_data_end AS firm_score_data_end,
        -- #2108: a stale or undated firm score can never back an Eligible badge.
        CASE
          WHEN NOT has_firm_score_row THEN 'Pending'
          WHEN contract_compatible IS FALSE THEN 'Ineligible'
          WHEN contract_compatible IS NULL THEN 'Pending'
          WHEN firm_data_end IS NULL OR firm_data_end <= NOW() - (${STALE_DATA_DAYS + 1} * INTERVAL '1 day') THEN 'Pending'
          WHEN firm_score IS NULL OR firm_score <= 0 THEN 'Unscored'
          ELSE 'Eligible'
        END AS eligibility_status,
        CASE
          WHEN NOT has_firm_score_row THEN 'Firm scoring has not evaluated this category yet'
          WHEN contract_compatible IS FALSE THEN 'Representative contract is incompatible with firm rules'
          WHEN contract_compatible IS NULL THEN 'Firm compatibility evidence is pending'
          WHEN firm_data_end IS NULL OR firm_data_end <= NOW() - (${STALE_DATA_DAYS + 1} * INTERVAL '1 day') THEN 'Firm score evidence is stale or its data cutoff is unknown'
          WHEN firm_score IS NULL OR firm_score <= 0 THEN 'No positive current firm score is available'
          ELSE 'Compatible and positively scored for this firm'
        END AS status_reason
      FROM ranked
      WHERE representative_rank = 1
    )
  `;

  try {
    const categories = await sql`
      ${firmCte}
      SELECT * FROM normalized
      WHERE 1=1 ${staleFilter} ${firmEligibilityFilter} ${verdictFilter}
      ORDER BY
        COALESCE(fresh_data_end > NOW() - (${STALE_DATA_DAYS + 1} * INTERVAL '1 day'), false) DESC,
        CASE eligibility_status WHEN 'Eligible' THEN 0 WHEN 'Unscored' THEN 1 WHEN 'Pending' THEN 1 ELSE 2 END ASC,
        ${sortExpr} ${sortOrder} NULLS LAST,
        ranking_score DESC NULLS LAST,
        pass_rate DESC NULLS LAST,
        duration ASC NULLS LAST,
        discovery_score DESC NULLS LAST,
        category_key ASC
      LIMIT ${limit} OFFSET ${offset}
    `;
    const countResult = await sql`
      ${firmCte}
      SELECT COUNT(*) AS count FROM normalized
      WHERE 1=1 ${staleFilter} ${firmEligibilityFilter} ${verdictFilter}
    `;
    const decoratedCategories = normalizeFirmCategoryFreshness(categories);
    const total = parseInt(countResult[0]?.count || '0');
    return c.json({
      categories: decoratedCategories,
      firm,
      phase,
      semantics: {
        ranking_score: 'Current firm score for the representative winner',
        display_score: 'Current firm score for the representative winner',
        recent_score: 'Last-30-day re-backtest proxy score (0-100); 0.0 can also mean fewer than 10 trades in the window. The band alone cannot arbitrate a regime -- see recent_score_age_days and the winner decision brief regime state (#1343).',
        recent_score_age_days: 'Whole days since recent_score was computed. Null means never scored. A large value means the score is stale evidence, not a current reading (#1343 AC8).',
        forward_score: 'Out-of-sample proxy score from the winner discovery date forward (0-100); 0.0 can also mean fewer than 10 trades in the window',
        pass_rate: 'Representative winner pass/survival rate (percentage points)',
        duration: phase === 'pa' ? 'Representative winner average PA cycles' : 'Representative winner average eval days to pass',
        fresh_data_end: 'Representative winner re-score data cutoff; drives stale/hide_stale (#2108)',
        firm_score_data_end: 'Firm score data cutoff; a stale or missing value keeps status Pending, never Eligible (#2108)',
        universe: 'All active winner categories for the selected phase; status explains firm eligibility',
      },
      pagination: { limit, offset, total, page: Math.floor(offset / limit) + 1, totalPages: Math.ceil(total / limit), hasMore: offset + decoratedCategories.length < total },
    });
  } catch (error) {
    console.error('Firm categories error:', error);
    return c.json({ error: `Current ${firm} category evidence is unavailable`, categories: [], firm, phase, pagination: { limit, offset, total: 0, page: 1, totalPages: 0, hasMore: false } }, 500);
  }
});

// ═══════════════════════════════════════════════════════════════════════════
// CANDIDATE LEADERBOARD (#772, wave 2/5 of #769)
// One row per (winner_id, firm) from the read-only candidate_leaderboard view
// (#771). Unlike /api/categories, this does NOT collapse a category to its one
// top-scored winner — gate-validated non-category-leaders surface and rank.
// Each entry carries a structured `gates` object; per-gate filters + gate-aware
// sort let /FindStrategy (#769-E) consume this instead of bypassing to
// winners ⋈ winner_firm_scores. Read-only, no auth (CF Access fronts it).
// ═══════════════════════════════════════════════════════════════════════════
router.get('/api/leaderboard/candidates', async (c) => {
  // limit hard-capped at 200 so a candidate-grain surface (~100k+ rows) can't be
  // dumped in one request; offset for pagination.
  const limit = parseBoundedInt(c.req.query('limit'), { default: 25, min: 1, max: CANDIDATE_PAGE_MAX });
  const offset = parseBoundedInt(c.req.query('offset'), { default: 0, min: 0, max: DEFAULT_OFFSET_MAX });

  // Identity filters
  const strategy = c.req.query('strategy');
  const instrument = c.req.query('instrument');
  const firm = c.req.query('firm');
  const modeParsed = c.req.query('mode')
    ? parseEnum(c.req.query('mode'), MODES, { name: 'mode' })
    : null;
  if (modeParsed && !modeParsed.ok) {
    return c.json({ error: modeParsed.error }, 400);
  }
  const mode = modeParsed?.ok ? modeParsed.value : undefined;
  // winner_id — target a single winner's candidate rows (one per firm at the
  // default account_size grain). Added for #774 (wave 4/5): the strategy-explorer
  // detail page needs ONE winner's gates object, and a (strategy,instrument) pair
  // can fan out to thousands of candidate rows, so client-side targeting is
  // infeasible. Additive, read-only, parameterized — mirrors firmFilter.
  const winnerId = c.req.query('winner_id');

  // account_size — the candidate_leaderboard grain is one row per
  // (winner_id, firm, account_size). Default to 50000 (the legacy firm-leaderboard
  // convention) so the default grain is one row per (winner_id, firm); pass
  // `account_size=all` to see every size, or an explicit size (e.g. 100000).
  const accountSizeRaw = c.req.query('account_size');
  const accountSize = ((): number | null => {
    if (accountSizeRaw === 'all') return null;
    if (accountSizeRaw === undefined || accountSizeRaw === '') return 50000;
    // Number() (not parseInt) so '50000x'/'50000.5' reject to the default rather
    // than silently truncating; require a positive integer.
    const n = Number(accountSizeRaw);
    return Number.isInteger(n) && n > 0 ? n : 50000;
  })();

  // Gate filters (booleans + min_tpd) — the per-gate generalization of the old
  // min/max_trades_per_day + hide_stale pattern.
  const nyValidatedOnly = c.req.query('ny_validated_only') === 'true';
  const executionVerifiedOnly = c.req.query('execution_verified_only') === 'true';
  const graduatedOnly = c.req.query('graduated_only') === 'true';
  const newsSafeOnly = c.req.query('news_safe_only') === 'true';
  const contractCompatibleOnly = c.req.query('contract_compatible_only') === 'true';
  const minTpdRaw = c.req.query('min_tpd');
  const minTpd = minTpdRaw !== undefined && minTpdRaw !== '' ? parseFloat(minTpdRaw) : null;

  // Gate-aware sort — whitelist → escaped identifier (never interpolated).
  const sortKey = c.req.query('sort') || (mode === 'eval' ? 'eval_score' : DEFAULT_CANDIDATE_SORT);
  // hasOwnProperty guard: a plain object literal inherits constructor/__proto__/
  // toString, which would otherwise resolve to truthy non-strings, bypass the
  // `|| DEFAULT` fallback, and reach sql(sortColumn) as a function.
  const sortColumn = Object.prototype.hasOwnProperty.call(CANDIDATE_SORT_COLUMNS, sortKey)
    ? CANDIDATE_SORT_COLUMNS[sortKey]
    : CANDIDATE_SORT_COLUMNS[DEFAULT_CANDIDATE_SORT];
  const sortOrder = c.req.query('order') === 'asc' ? sql`ASC` : sql`DESC`;

  // Filter fragments — all values parameterized via tagged template.
  const strategyFilter = strategy ? sql`AND strategy_type_id = ${strategy}` : sql``;
  const instrumentFilter = instrument ? sql`AND instrument_id = ${instrument}` : sql``;
  const firmFilter = firm ? sql`AND firm = ${firm}` : sql``;
  const winnerFilter = winnerId ? sql`AND winner_id = ${winnerId}` : sql``;
  const modeFilter = mode ? sql`AND winner_mode = ${mode}` : sql``;
  const accountSizeFilter = accountSize !== null ? sql`AND account_size = ${accountSize}` : sql``;
  // ny_validated_only: CURRENTLY NY/RTH-validated — discovered AND RTH AND not
  // stale-grid. The stale_session check is load-bearing: without it this filter is
  // strictly laxer than the view's gate_session (stale discovered => 'pending', not
  // 'passed') and FindStrategy's passesNyGate (requires current grid version), so a
  // stale-grid winner would surface on the deploy money path the gate is meant to block.
  const nyFilter = nyValidatedOnly
    ? sql`AND session_verdict_kind = 'discovered' AND best_session = 'RTH' AND stale_session IS FALSE`
    : sql``;
  const execFilter = executionVerifiedOnly ? sql`AND gate_execution_verified = 'passed'` : sql``;
  const gradFilter = graduatedOnly ? sql`AND gate_forward_test = 'passed'` : sql``;
  const newsFilter = newsSafeOnly ? sql`AND news_safe IS TRUE` : sql``;
  const contractFilter = contractCompatibleOnly ? sql`AND contract_compatible IS TRUE` : sql``;
  const minTpdFilter =
    minTpd !== null && Number.isFinite(minTpd)
      ? sql`AND trades_per_tradeable_day >= ${minTpd}`
      : sql``;
  // This marker exists only on the corrected #1899 candidate view. An older
  // candidate_leaderboard relation still exists on pre-cutover databases and
  // would otherwise return legacy/raw scores instead of reaching the 503.
  const correctedPublicationFilter = sql`AND economic_publication_epoch_key IS NOT NULL`;
  // #1942 is an owner-directed retirement of the legacy new-assignment,
  // edge/appeal, stop-floor, bench, session, certification, and badge gates.
  // Their persisted values remain in each diagnostic row; none is an account
  // objective predicate here. Mandatory product and executable-order rules are
  // evaluated by the canonical /api/opportunities contract.

  try {
    const rows = (await sql`
      SELECT * FROM candidate_leaderboard
      WHERE 1=1
      ${strategyFilter}
      ${instrumentFilter}
      ${firmFilter}
      ${winnerFilter}
      ${modeFilter}
      ${accountSizeFilter}
      ${nyFilter}
      ${execFilter}
      ${gradFilter}
      ${newsFilter}
      ${contractFilter}
      ${minTpdFilter}
      ${correctedPublicationFilter}
      ORDER BY ${sql(sortColumn)} ${sortOrder} NULLS LAST, winner_id ASC, firm ASC, account_size ASC
      LIMIT ${limit} OFFSET ${offset}
    `) as unknown as CandidateLeaderboardRow[];

    const countResult = await sql`
      SELECT COUNT(*) as count FROM candidate_leaderboard
      WHERE 1=1
      ${strategyFilter}
      ${instrumentFilter}
      ${firmFilter}
      ${winnerFilter}
      ${modeFilter}
      ${accountSizeFilter}
      ${nyFilter}
      ${execFilter}
      ${gradFilter}
      ${newsFilter}
      ${contractFilter}
      ${minTpdFilter}
      ${correctedPublicationFilter}
    `;
    const total = parseInt(countResult[0].count);

    const candidates = rows.map(toCandidateEntry);

    return c.json({
      candidates,
      ranking_contract: {
        status: 'diagnostic_candidate_view',
        recommendation_allowed: false,
        canonical_url: '/api/opportunities',
        reason: 'Use /api/opportunities for account identity and objective recommendations; this view exposes technically evaluable candidates and diagnostic research state.',
      },
      population: {
        inclusion: 'corrected economic identity plus core cash and sample evidence',
        technical_exclusions: 'missing or invalid corrected economics, unavailable publication epoch, future evidence, or mode-mismatched run',
        historical_gates_are_diagnostics: true,
      },
      pagination: {
        limit,
        offset,
        total,
        page: Math.floor(offset / limit) + 1,
        totalPages: Math.ceil(total / limit),
        hasMore: offset + candidates.length < total,
      },
    });
  } catch (error) {
    console.error('Candidate leaderboard error:', error);
    return c.json({
      candidates: [],
      pagination: { limit, offset, total: 0, page: 1, totalPages: 0, hasMore: false },
      error: 'Corrected candidate publication is unavailable. Apply the #1899 four-migration sequence through migrate_2026-09-14_1899_z_candidate_publication.sql',
    }, 503);
  }
});

export default router;
