/**
 * /api/live/strategies/:id/history — slow historical payload for the strategy
 * detail page (#1703). Split from /stats so the 5s poll stays a fast
 * current-state read: this router carries the full paginated live trades, the
 * complete backtest trade payload, and the seat provenance rollup.
 *
 * Read-only router: no auth middleware (same exposure as the /stats GET this
 * was split from — authMiddleware only enforces on mutating methods, so GETs
 * were already open; see middleware/auth.ts and index.ts header).
 *
 * Fresh-preference contract: reuses selectBacktestHistory() semantics from
 * live-backtest-history.ts — fresh winner_fresh_trades is authoritative when
 * present (even if empty); the discovery runs.raw_results->'trades' blob is
 * fetched ONLY when no usable fresh row exists. The fast path (/stats) goes
 * further and never transports either blob, using jsonb_array_length counts.
 */

import { Hono, type Context } from 'hono';
import { sql } from '../db';
import { filterBacktestWindow } from '../lib/backtest-window';
import { DEFAULT_OFFSET_MAX, parseBoundedInt } from '../lib/query-params';
import {
  selectDiscoveryTrades,
  type TradeArtifactRow,
} from '../lib/run-trades';
import { selectBacktestHistory, type BacktestHistoryRow } from './live-backtest-history';

const router = new Hono();

/** gotcha #24: pre-2026-03-25 positions are known-bad pre-V4.0.6 TP/SL-bug data. */
export const LIVE_TRADES_FLOOR = '2026-03-25';
/** #656/#1014: backtest recency window — identical on the fast and history paths. */
export const BACKTEST_WINDOW_DAYS = 30;

// ---------------------------------------------------------------------------
// Pure helpers (unit-tested without a database)
// ---------------------------------------------------------------------------

// parseBoundedInt lives in ../lib/query-params (#1821) — canonical, object-signature.

/**
 * Wire mapping for a live_positions row. DECIMAL columns (avg_entry_price,
 * current_price, realized_pnl) arrive as strings — coerce with Number() before
 * serialization (gotcha #24; the dashboard re-coerces via toNum defensively).
 */
export function mapLiveTradeRow(t: Record<string, unknown>) {
  return {
    id: t.id,
    contract_symbol: t.contract_symbol,
    quantity: t.quantity,
    entry_price: Number(t.avg_entry_price),
    exit_price: Number(t.current_price),
    pnl: Number(t.realized_pnl),
    opened_at: t.opened_at,
    closed_at: t.closed_at,
  };
}

export function mapDailyBreakdownRow(d: Record<string, unknown>) {
  return {
    trade_date: d.trade_date,
    trades: Number(d.trades),
    pnl: Number(d.pnl),
    wins: Number(d.wins),
    losses: Number(d.losses),
  };
}

// #656: strategy-replacement provenance row (same shape the /stats fast path returns)
export function mapAccountHistoryRow(a: Record<string, unknown>, currentId: number) {
  return {
    live_strategy_id: a.id,
    winner_name: a.winner_name,
    strategy_type_id: a.strategy_type_id,
    instrument_id: a.instrument_id,
    is_enabled: a.is_enabled,
    is_current: a.id === currentId,
    deployed_at: a.created_at,
    first_trade_at: a.first_trade_at,
    last_trade_at: a.last_trade_at,
    trade_count: Number(a.trade_count),
    total_pnl: Number(a.realized_pnl),
  };
}

// ---------------------------------------------------------------------------
// Fresh-preferred backtest loading
// ---------------------------------------------------------------------------

type MetaFreshRow = BacktestHistoryRow & {
  fresh_trades_is_array?: boolean | null;
  fresh_trade_count?: number | string | null;
  artifact_trade_count?: number | string | null;
  has_artifact?: boolean | null;
  discovery_backtest_end?: string | Date | null;
};

/**
 * Full payload path (/history): fresh-preferred with #1825 artifact awareness.
 * Query 1 reads only fresh fields plus artifact PRESENCE/count (never a blob).
 * Only when no usable fresh array exists does query 2 fetch the discovery side,
 * where selectDiscoveryTrades() prefers the checksummed gzip artifact and falls
 * back to the legacy raw_results->'trades' JSONB (fail-loud on checksum
 * mismatch). The fallback blob is therefore never fetched or detoasted when
 * fresh exists (#1703 acceptance).
 */
export async function loadFullBacktestHistory(id: string | number) {
  const freshRows = await sql`
    SELECT wft.winner_id AS fresh_winner_id,
           wft.trades AS fresh_trades,
           wft.computed_at AS fresh_computed_at,
           wft.data_end AS fresh_backtest_end,
           rta.payload IS NOT NULL AS has_artifact,
           r.backtest_end AS discovery_backtest_end
    FROM live_strategies ls
    JOIN winners w ON w.id = ls.winner_id
    JOIN runs r ON r.id = w.run_id
    LEFT JOIN winner_fresh_trades wft ON wft.winner_id = w.id
    LEFT JOIN run_trade_artifacts rta ON rta.run_id = r.id
    WHERE ls.id = ${id}
  `;
  const freshRow = freshRows[0] as (BacktestHistoryRow & {
    has_artifact?: boolean | null;
    discovery_backtest_end?: string | Date | null;
  }) | undefined;
  // runs join is by PK (r.id = w.run_id) — gotcha #12-safe, unchanged shape.
  if (freshRow?.fresh_winner_id != null && Array.isArray(freshRow.fresh_trades)) {
    // Fresh authoritative — neither the gzip artifact nor the legacy JSONB is fetched.
    return selectBacktestHistory(freshRow);
  }
  const discoveryRows = await sql`
    SELECT -- Lazy CASE: only the winning discovery source is ever detoasted —
           -- the gzip artifact when present, else the legacy JSONB blob.
           CASE WHEN rta.payload IS NOT NULL THEN rta.payload END AS artifact_payload,
           rta.checksum_sha256,
           rta.codec,
           rta.schema_version,
           CASE WHEN rta.payload IS NULL THEN r.raw_results->'trades' END AS discovery_trades
    FROM live_strategies ls
    JOIN winners w ON w.id = ls.winner_id
    JOIN runs r ON r.id = w.run_id
    LEFT JOIN run_trade_artifacts rta ON rta.run_id = r.id
    WHERE ls.id = ${id}
  `;
  const discoveryRow = discoveryRows[0] as TradeArtifactRow | undefined;
  return selectBacktestHistory({
    ...freshRow,
    discovery_trades: selectDiscoveryTrades(discoveryRow),
    discovery_backtest_end: freshRow?.discovery_backtest_end ?? null,
  });
}

/**
 * Fast path (/stats) meta: counts only — neither the fresh blob, the gzip
 * artifact payload, nor the legacy JSONB blob is ever transported, and the
 * artifact trade_count column is read WITHOUT decompressing (#1825). The
 * in-DB `jsonb_typeof = 'array'` check mirrors selectBacktestHistory()'s
 * Array.isArray usability rule, and selectDiscoveryTrades()'s
 * artifact-over-legacy preference is mirrored by has_artifact, so fast-path
 * `source` always agrees with what /history would select.
 *
 * latest_trade_at / shown_trades are computed only by /history (they need the
 * trades payload); the fast path returns null for them.
 */
export async function loadBacktestMetaOnly(id: string | number, scaledToContracts: number | null) {
  const freshRows = await sql`
    SELECT wft.winner_id AS fresh_winner_id,
           (wft.trades IS NOT NULL AND jsonb_typeof(wft.trades) = 'array') AS fresh_trades_is_array,
           wft.computed_at AS fresh_computed_at,
           wft.data_end AS fresh_backtest_end,
           rta.payload IS NOT NULL AS has_artifact,
           rta.trade_count AS artifact_trade_count,
           -- Lazy CASE: only the selected branch's blob is ever detoasted, so a
           -- usable fresh array never touches the gzip artifact or legacy JSONB.
           CASE
             WHEN wft.winner_id IS NOT NULL AND wft.trades IS NOT NULL AND jsonb_typeof(wft.trades) = 'array'
               THEN jsonb_array_length(wft.trades)
             WHEN rta.payload IS NOT NULL
               THEN GREATEST(COALESCE(rta.trade_count, 0), 0)
             ELSE CASE WHEN jsonb_typeof(r.raw_results->'trades') = 'array'
                       THEN jsonb_array_length(r.raw_results->'trades')
                       ELSE 0 END
           END AS effective_total,
           CASE
             WHEN wft.winner_id IS NOT NULL AND wft.trades IS NOT NULL AND jsonb_typeof(wft.trades) = 'array'
               THEN wft.data_end
             ELSE r.backtest_end
           END AS effective_backtest_end
    FROM live_strategies ls
    JOIN winners w ON w.id = ls.winner_id
    JOIN runs r ON r.id = w.run_id
    LEFT JOIN winner_fresh_trades wft ON wft.winner_id = w.id
    LEFT JOIN run_trade_artifacts rta ON rta.run_id = r.id
    WHERE ls.id = ${id}
  `;
  const freshRow = freshRows[0] as MetaFreshRow & { effective_total?: number | string | null; effective_backtest_end?: string | Date | null } | undefined;
  const freshUsable = freshRow?.fresh_winner_id != null && freshRow.fresh_trades_is_array === true;
  const total = Number(freshRow?.effective_total ?? 0) || 0;
  return {
    available: total > 0,
    window_days: BACKTEST_WINDOW_DAYS,
    source: freshUsable ? ('fresh' as const) : ('discovery' as const),
    computed_at: freshUsable ? freshRow?.fresh_computed_at ?? null : null,
    backtest_end: freshUsable ? freshRow?.fresh_backtest_end ?? null : freshRow?.effective_backtest_end ?? null,
    latest_trade_at: null,
    shown_trades: null,
    total_backtest_trades: total,
    scaled_to_contracts: scaledToContracts,
  };
}

// ---------------------------------------------------------------------------
// Shared bounded queries (same SQL on the fast and history paths)
// ---------------------------------------------------------------------------

export async function fetchDailyBreakdown(id: string | number) {
  return sql`
    SELECT
      DATE(closed_at) as trade_date,
      COUNT(*)::int as trades,
      COALESCE(SUM(realized_pnl), 0) as pnl,
      COUNT(*) FILTER (WHERE realized_pnl > 0)::int as wins,
      COUNT(*) FILTER (WHERE realized_pnl <= 0)::int as losses
    FROM live_positions
    WHERE live_strategy_id = ${id} AND closed_at IS NOT NULL
      AND opened_at >= '2026-03-25'
    GROUP BY DATE(closed_at)
    ORDER BY trade_date DESC
  `;
}

// #656: every strategy that has run on this seat (sim_account_id), for
// replacement provenance. live_strategies is UNIQUE(winner_id, sim_account_id):
// a replacement is a distinct row, so the seat accumulates a strategy history —
// surfacing it makes clear the headline P&L belongs ONLY to the current
// strategy since its deployment. Per-strategy bounded via
// idx_live_positions_strategy(live_strategy_id); the lp join is floored at
// 2026-03-25 to match every other P&L query on this surface (gotcha #24) so the
// provenance totals agree with the floored headline StatCards.
export async function fetchAccountHistory(simAccountId: string | number, currentId: number) {
  const rows = await sql`
    SELECT ls.id,
           ls.is_enabled,
           ls.created_at,
           w.name AS winner_name,
           w.strategy_type_id,
           w.instrument_id,
           COUNT(lp.id) FILTER (WHERE lp.closed_at IS NOT NULL)::int AS trade_count,
           COALESCE(SUM(lp.realized_pnl) FILTER (WHERE lp.closed_at IS NOT NULL), 0) AS realized_pnl,
           MIN(lp.opened_at) FILTER (WHERE lp.closed_at IS NOT NULL) AS first_trade_at,
           MAX(lp.closed_at) FILTER (WHERE lp.closed_at IS NOT NULL) AS last_trade_at
    FROM live_strategies ls
    JOIN winners w ON w.id = ls.winner_id
    LEFT JOIN live_positions lp
      ON lp.live_strategy_id = ls.id
      AND lp.opened_at >= '2026-03-25'
    WHERE ls.sim_account_id = ${simAccountId}
    GROUP BY ls.id, w.name, w.strategy_type_id, w.instrument_id
    ORDER BY ls.created_at DESC
  `;
  return rows.map((a: Record<string, unknown>) => mapAccountHistoryRow(a, currentId));
}

// ---------------------------------------------------------------------------
// GET /api/live/strategies/:id/history
// ---------------------------------------------------------------------------

// Exported for direct testing (the hono mock used by sibling test files cannot
// route :id param paths).
export async function strategyHistoryHandler(c: Context) {
  const id = c.req.param('id');

  const strategies = await sql`
    SELECT ls.id, ls.sim_account_id, ls.contract_size
    FROM live_strategies ls
    WHERE ls.id = ${id}
  `;
  if (!strategies.length) {
    return c.json({ error: 'Strategy not found' }, 404);
  }
  const strategy = strategies[0];

  const limit = parseBoundedInt(c.req.query('limit'), { default: 200, min: 1, max: 1000 });
  const offset = parseBoundedInt(c.req.query('offset'), { default: 0, min: 0, max: DEFAULT_OFFSET_MAX });

  const countRows = await sql`
    SELECT COUNT(*)::int AS total
    FROM live_positions
    WHERE live_strategy_id = ${id} AND closed_at IS NOT NULL
      AND opened_at >= '2026-03-25'
  `;
  const total = Number(countRows[0]?.total ?? 0);

  const trades = await sql`
    SELECT id, contract_symbol, quantity, avg_entry_price, current_price,
           realized_pnl, opened_at, closed_at
    FROM live_positions
    WHERE live_strategy_id = ${id} AND closed_at IS NOT NULL
      AND opened_at >= '2026-03-25'
    ORDER BY opened_at DESC
    LIMIT ${limit} OFFSET ${offset}
  `;

  const dailyBreakdown = await fetchDailyBreakdown(id);
  const accountHistory = await fetchAccountHistory(strategy.sim_account_id, Number(id));

  // Guard contract_size: NULL/0/NaN must NOT silently become a 1x scale that
  // the meta then claims is correct (same rule as the /stats fast path).
  const rawContractSize = Number(strategy.contract_size);
  const contractSizeValid = Number.isFinite(rawContractSize) && rawContractSize > 0;
  const contractMultiplier = contractSizeValid ? rawContractSize : 1;

  const backtestHistory = await loadFullBacktestHistory(id);
  const btWindow = filterBacktestWindow(backtestHistory.trades, BACKTEST_WINDOW_DAYS, contractMultiplier);

  return c.json({
    strategy_id: Number(id),
    generated_at: new Date().toISOString(),
    trade_source: 'live_positions',
    trades_floor: LIVE_TRADES_FLOOR,
    pagination: {
      total,
      limit,
      offset,
      has_more: offset + trades.length < total,
    },
    trades: trades.map(mapLiveTradeRow),
    daily_breakdown: dailyBreakdown.map(mapDailyBreakdownRow),
    account_history: accountHistory,
    backtest_source: backtestHistory.source,
    backtest_trades: btWindow.trades,
    backtest_meta: {
      available: btWindow.total_backtest_trades > 0,
      window_days: BACKTEST_WINDOW_DAYS,
      source: backtestHistory.source,
      computed_at: backtestHistory.computed_at,
      backtest_end: backtestHistory.backtest_end,
      latest_trade_at: btWindow.latest_trade_at,
      shown_trades: btWindow.trades.length,
      total_backtest_trades: btWindow.total_backtest_trades,
      scaled_to_contracts: contractSizeValid ? rawContractSize : null,
    },
  });
}

router.get('/api/live/strategies/:id/history', strategyHistoryHandler);

export default router;
