/**
 * /api/leaderboard/* and /api/categories/* — read-only ranking views.
 *
 * No mutations, no auth middleware.
 */

import { Hono } from 'hono';
import { sql } from '../db';
import {
  assessFreshness,
  type FreshnessAssessment,
} from '../lib/leaderboard-freshness';
import {
  toCandidateEntry,
  CANDIDATE_SORT_COLUMNS,
  DEFAULT_CANDIDATE_SORT,
  type CandidateLeaderboardRow,
} from '../lib/candidate-leaderboard';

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
const FUNDED_RANKING_MODE =
  (process.env.RALPH_FUNDED_RANKING ?? 'firm_table') === 'legacy'
    ? 'legacy'
    : 'firm_table';

// Issue #866 — Apex-native category best-winner honest ranking (read-side sibling
// of #862's funded-picker honest floor).
//
// The apex branch of /api/categories/firm reads directly from `winners` (Apex is
// the native discovery target; winner_firm_scores has zero apex rows by design).
// Historically it surfaced best_winner_id/best_winner_name via ARRAY_AGG ordered
// by `apex_potential_score DESC` — the stored, look-ahead INFLATED discovery
// score — so the "best winner" surfaced per category could be a net-losing
// look-ahead loser (causal fresh_profit_factor < 1.0).
//
// This flag ranks the per-category best winner by the honest causal `fresh_score`
// (fresh_pf < 1.0 ⟺ net_profit < 0 ⟹ fresh_score = 0, so net-losers sink last),
// with `apex_potential_score` as the tiebreak and NULLS LAST — mirroring #862.
// Category ORDERING and membership stay on MAX(apex_potential_score): Apex is the
// native discovery target, so which categories appear (and in what order) is
// intentionally unchanged; only the representative winner picked WITHIN a category
// becomes honest.
//   fresh (default) → best-winner ranked by fresh_score DESC, apex tiebreak
//   legacy          → prior apex_potential_score-only ranking (byte-identical rollback)
const APEX_CATEGORY_RANKING =
  (process.env.RALPH_APEX_CATEGORY_RANKING ?? 'fresh') === 'legacy'
    ? 'legacy'
    : 'fresh';

router.get('/api/leaderboard', async (c) => {
  const limit = parseInt(c.req.query('limit') || '25');
  const offset = parseInt(c.req.query('offset') || '0');
  const strategy = c.req.query('strategy');
  const instrument = c.req.query('instrument');
  const phase = c.req.query('phase'); // 1, 2, 3, or 'all'
  const status = c.req.query('status'); // refinement_status filter (pending, refining, refined)
  const winnerMode = c.req.query('mode'); // V5.1: 'eval' or 'pa'
  const includeLegacy = c.req.query('include_legacy') === 'true';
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

  // V6: hide_stale=true filters to fresh_score_at >= Databento cutoff. Defaults OFF here;
  // the dashboard sets it ON by default. Stale = NULL fresh_score_at OR older than cutoff.
  const hideStale = c.req.query('hide_stale') === 'true';
  const FRESH_CUTOFF = '2026-04-26 15:11:00';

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
    'fresh_score_at': 'fresh_score_at'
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
          ${profitColumn} as period_profit,
          ${avgDaysExpr} as avg_days_to_pass
        FROM winners w
        JOIN runs r ON r.id = w.run_id
        WHERE r.apex_potential_score IS NOT NULL
          AND w.status NOT IN ('disqualified', 'invalid_contract_size'${includeLegacy ? '' : ", 'archived'"})
        ${hideStale ? `AND w.fresh_score_at >= '${FRESH_CUTOFF}'::timestamp` : ''}
        ${strategy ? `AND w.strategy_type_id = '${strategy.replace(/'/g, "''")}'` : ''}
        ${instrument ? `AND w.instrument_id = '${instrument.replace(/'/g, "''")}'` : ''}
        ${status ? `AND w.refinement_status = '${status.replace(/'/g, "''")}'` : ''}
        ${phase && phase !== 'all' ? `AND w.apex_phase >= ${parseInt(phase)}` : ''}
        ${winnerMode ? `AND w.winner_mode = '${winnerMode.replace(/'/g, "''")}'` : ''}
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
        JOIN runs r ON r.id = w.run_id
        WHERE r.apex_potential_score IS NOT NULL
          AND w.status NOT IN ('disqualified', 'invalid_contract_size'${includeLegacy ? '' : ", 'archived'"})
        ${hideStale ? `AND w.fresh_score_at >= '${FRESH_CUTOFF}'::timestamp` : ''}
        ${strategy ? `AND w.strategy_type_id = '${strategy.replace(/'/g, "''")}'` : ''}
        ${instrument ? `AND w.instrument_id = '${instrument.replace(/'/g, "''")}'` : ''}
        ${status ? `AND w.refinement_status = '${status.replace(/'/g, "''")}'` : ''}
        ${phase && phase !== 'all' ? `AND w.apex_phase >= ${parseInt(phase)}` : ''}
        ${winnerMode ? `AND w.winner_mode = '${winnerMode.replace(/'/g, "''")}'` : ''}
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

router.get('/api/leaderboard/phase2', async (c) => {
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

router.get('/api/leaderboard/phase3', async (c) => {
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

router.get('/api/leaderboard/overall', async (c) => {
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
// CATEGORY LEADERBOARD (V3.6)
// Groups strategies by (strategy_type, instrument, timeframe)
// ═══════════════════════════════════════════════════════════════════════════

// Get all categories with aggregated data
router.get('/api/categories', async (c) => {
  const limit = parseInt(c.req.query('limit') || '25');
  const offset = parseInt(c.req.query('offset') || '0');
  const strategy = c.req.query('strategy');
  const instrument = c.req.query('instrument');
  const minVariants = c.req.query('min_variants') ? parseInt(c.req.query('min_variants')!) : null;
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
  const limit = parseInt(c.req.query('limit') || '50');
  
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
      JOIN runs r ON r.id = w.run_id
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
  const limit = parseInt(c.req.query('limit') || '25');
  const offset = parseInt(c.req.query('offset') || '0');

  if (firm === 'apex') {
    const winnerMode = phase === 'pa' ? 'pa' : 'eval';
    const apexScoreCol = sql`w.apex_potential_score`;
    const apexPassRateCol = sql`w.apex_pass_rate`;
    const apexDaysCol = sql`w.apex_avg_days`;

    const apexSortExprMap: Record<string, ReturnType<typeof sql>> = {
      'score': sql`MAX(${apexScoreCol})`,
      'pass_rate': sql`AVG(${apexPassRateCol})`,
      'variants': sql`COUNT(*)`,
    };
    const apexSortExpr = apexSortExprMap[sort] || apexSortExprMap['score'];
    const apexSortOrder = order === 'asc' ? sql`ASC` : sql`DESC`;

    // Issue #866 — how the representative "best winner" is picked WITHIN each
    // category.
    //  fresh (default): honest 3-tier rank that mirrors #862's floor —
    //    (1) demote known net-losers (causal fresh_profit_factor < 1.0) to a LAST
    //        tier via a CASE, so a net-loser only surfaces when the whole category
    //        is net-losers (the display analog of #862 EXCLUDING them);
    //    (2) within a tier, rank by honest fresh_score DESC NULLS LAST — so
    //        positive-scored > unscored(NULL) > known-losers;
    //    (3) apex_potential_score DESC as tiebreak.
    //  legacy: prior apex-only order (rollback).
    // Both fragments end in `w.id DESC` so every ARRAY_AGG below (name/id/fresh_*)
    // resolves an exact tie to the SAME physical row — deterministic coherence.
    // best_score stays MAX(apex) (a category-level aggregate, see below), so this
    // ordering never affects the category's displayed score, only which winner is
    // surfaced. In legacy mode the winner pick reduces to apex_potential_score DESC
    // (the pre-#866 order) plus the deterministic id tiebreak.
    const bestWinnerOrder =
      APEX_CATEGORY_RANKING === 'fresh'
        ? sql`(CASE WHEN w.fresh_profit_factor < 1.0 THEN 1 ELSE 0 END) ASC, w.fresh_score DESC NULLS LAST, ${apexScoreCol} DESC NULLS LAST, w.id DESC`
        : sql`${apexScoreCol} DESC NULLS LAST, w.id DESC`;

    try {
      const categories = await sql`
        SELECT
          w.strategy_type_id,
          w.instrument_id,
          r.base_timeframe as timeframe,
          COUNT(*) as variant_count,
          -- best_score is the CATEGORY-level peak apex score (a MAX aggregate,
          -- always > 0 per the HAVING). Unchanged from pre-#866 and independent of
          -- which winner is surfaced, so it can never render NULL/nonpositive; the
          -- surfaced winner's own honest quality is exposed via best_winner_fresh_*.
          MAX(${apexScoreCol}) as best_score,
          AVG(${apexScoreCol}) as avg_score,
          AVG(${apexPassRateCol}) as avg_pass_rate,
          MAX(${apexPassRateCol}) as best_pass_rate,
          AVG(${apexDaysCol}) as avg_days,
          (ARRAY_AGG(w.name ORDER BY ${bestWinnerOrder}))[1] as best_winner_name,
          (ARRAY_AGG(w.id ORDER BY ${bestWinnerOrder}))[1]::text as best_winner_id,
          -- honest causal metrics of the SURFACED best winner (null when unscored)
          (ARRAY_AGG(w.fresh_score ORDER BY ${bestWinnerOrder}))[1] as best_winner_fresh_score,
          (ARRAY_AGG(w.fresh_profit_factor ORDER BY ${bestWinnerOrder}))[1] as best_winner_fresh_pf,
          MAX(w.fresh_score_at) as last_scored,
          MAX(w.fresh_data_end) as fresh_data_end,
          COUNT(*) as compatible_count
        FROM winners w
        JOIN runs r ON r.id = w.run_id
        WHERE w.winner_mode = ${winnerMode}
          AND w.status IN ('discovered', 'validated')
        GROUP BY w.strategy_type_id, w.instrument_id, r.base_timeframe
        HAVING MAX(${apexScoreCol}) > 0
        ORDER BY ${apexSortExpr} ${apexSortOrder} NULLS LAST
        LIMIT ${limit} OFFSET ${offset}
      `;

      const countResult = await sql`
        SELECT COUNT(*) as count FROM (
          SELECT w.strategy_type_id, w.instrument_id, r.base_timeframe
          FROM winners w
          JOIN runs r ON r.id = w.run_id
          WHERE w.winner_mode = ${winnerMode}
            AND w.status IN ('discovered', 'validated')
          GROUP BY w.strategy_type_id, w.instrument_id, r.base_timeframe
          HAVING MAX(${apexScoreCol}) > 0
        ) sub
      `;

      const total = parseInt(countResult[0].count);
      const decoratedCategories = decorateFirmCategoryFreshness(categories);

      return c.json({
        categories: decoratedCategories,
        firm,
        phase,
        pagination: { limit, offset, total, page: Math.floor(offset / limit) + 1, totalPages: Math.ceil(total / limit), hasMore: offset + decoratedCategories.length < total }
      });
    } catch (error) {
      console.error('Firm categories error (apex):', error);
      return c.json({ categories: [], firm, phase, pagination: { limit, offset, total: 0, page: 1, totalPages: 0, hasMore: false } });
    }
  }

  const scoreCol = phase === 'pa' ? sql`wfs.pa_score` : sql`wfs.eval_score`;
  const passRateCol = phase === 'pa' ? sql`wfs.pa_survival_rate` : sql`wfs.eval_pass_rate`;
  const daysCol = sql`wfs.eval_avg_days`;

  // Epic #405 Phase 0 — funded seats rank pa-mode winners only (see FUNDED_RANKING_MODE).
  // Activates ONLY for the funded (PA) phase under the default firm_table mode; the
  // eval phase and the legacy rollback mode are unchanged (empty fragment).
  const winnerModeFilter =
    phase === 'pa' && FUNDED_RANKING_MODE === 'firm_table'
      ? sql`AND w.winner_mode = 'pa'`
      : sql``;

  const sortExprMap: Record<string, ReturnType<typeof sql>> = {
    'score': sql`MAX(${scoreCol})`,
    'pass_rate': sql`AVG(${passRateCol})`,
    'variants': sql`COUNT(*)`,
  };
  const sortExpr = sortExprMap[sort] || sortExprMap['score'];
  const sortOrder = order === 'asc' ? sql`ASC` : sql`DESC`;

  try {
    const categories = await sql`
      SELECT
        w.strategy_type_id,
        w.instrument_id,
        r.base_timeframe as timeframe,
        COUNT(*) as variant_count,
        MAX(${scoreCol}) as best_score,
        AVG(${scoreCol}) as avg_score,
        AVG(${passRateCol}) as avg_pass_rate,
        MAX(${passRateCol}) as best_pass_rate,
        AVG(${daysCol}) as avg_days,
        (ARRAY_AGG(w.name ORDER BY ${scoreCol} DESC NULLS LAST))[1] as best_winner_name,
        (ARRAY_AGG(w.id ORDER BY ${scoreCol} DESC NULLS LAST))[1]::text as best_winner_id,
        MAX(wfs.scored_at) as last_scored,
        MAX(w.fresh_data_end) as fresh_data_end,
        MAX(wfs.data_end_timestamp) as firm_score_data_end,
        COUNT(*) FILTER (WHERE wfs.contract_compatible = true) as compatible_count
      FROM winner_firm_scores wfs
      JOIN winners w ON w.id = wfs.winner_id
      JOIN runs r ON r.id = w.run_id
      WHERE wfs.firm = ${firm}
        AND wfs.account_size = 50000
        AND w.status IN ('discovered', 'validated')
        ${winnerModeFilter}
      GROUP BY w.strategy_type_id, w.instrument_id, r.base_timeframe
      HAVING MAX(${scoreCol}) > 0
      ORDER BY ${sortExpr} ${sortOrder} NULLS LAST
      LIMIT ${limit} OFFSET ${offset}
    `;

    const countResult = await sql`
      SELECT COUNT(*) as count FROM (
        SELECT w.strategy_type_id, w.instrument_id, r.base_timeframe
        FROM winner_firm_scores wfs
        JOIN winners w ON w.id = wfs.winner_id
        JOIN runs r ON r.id = w.run_id
        WHERE wfs.firm = ${firm}
          AND wfs.account_size = 50000
          AND w.status IN ('discovered', 'validated')
          ${winnerModeFilter}
        GROUP BY w.strategy_type_id, w.instrument_id, r.base_timeframe
        HAVING MAX(${scoreCol}) > 0
      ) sub
    `;

    const total = parseInt(countResult[0].count);
    const decoratedCategories = decorateFirmCategoryFreshness(categories);

    return c.json({
      categories: decoratedCategories,
      firm,
      phase,
      pagination: { limit, offset, total, page: Math.floor(offset / limit) + 1, totalPages: Math.ceil(total / limit), hasMore: offset + decoratedCategories.length < total }
    });
  } catch (error) {
    console.error('Firm categories error:', error);
    return c.json({ categories: [], firm, phase, pagination: { limit, offset, total: 0, page: 1, totalPages: 0, hasMore: false } });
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
  const limit = Math.min(Math.max(parseInt(c.req.query('limit') || '25'), 1), 200);
  const offsetRaw = parseInt(c.req.query('offset') || '0');
  const offset = Number.isFinite(offsetRaw) && offsetRaw > 0 ? offsetRaw : 0;

  // Identity filters
  const strategy = c.req.query('strategy');
  const instrument = c.req.query('instrument');
  const firm = c.req.query('firm');
  const mode = c.req.query('mode'); // winner_mode: 'eval' | 'pa'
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
      ORDER BY ${sql(sortColumn)} ${sortOrder} NULLS LAST, winner_id ASC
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
    `;
    const total = parseInt(countResult[0].count);

    const candidates = rows.map(toCandidateEntry);

    return c.json({
      candidates,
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
      error: 'candidate_leaderboard view may not exist yet. Run migrate_2026-06-23_candidate_leaderboard.sql',
    });
  }
});

export default router;
