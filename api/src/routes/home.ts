/**
 * /api/home/* — home dashboard rollup endpoints (issue #40 / #37).
 *
 * Read-only; no mutations. Auth middleware not attached.
 *
 * GET /api/home/today issues exactly TWO sequential round trips (issue #1703, down
 * from eight awaited queries — dashboard viewers poll this endpoint every 30s and the
 * pool is postgres.js max:5, so fewer round trips beats more concurrency):
 *   1. A closed-positions rollup for today + yesterday ET. The unbounded
 *      `opened_at >= '2026-03-25'` history scan is replaced by a sargable closed_at
 *      window whose bounds are computed in JS (lib/et-day-bounds), while the original
 *      ET-date FILTER grouping runs verbatim INSIDE that window.
 *   2. One current-state row (open positions, active strategies, eval accounts,
 *      alerts, session window + timestamps) fused via CTEs.
 *
 * Timezone parity note (#1703): prod runs the Postgres session in Etc/UTC and
 * live_positions.closed_at is TIMESTAMP WITHOUT TIME ZONE, so
 * ((closed_at AT TIME ZONE 'America/New_York')::date) is the stored wall clock
 * re-interpreted as New York local time — NOT a true ET date. Both the grouping and
 * the today/yesterday bounds therefore stay in SQL exactly as before; the JS window
 * is a deliberate multi-day superset (see WINDOW_START_LAG_DAYS / WINDOW_END_LEAD_DAYS).
 */

import { Hono } from 'hono';
import { sql } from '../db';
import { homeTodayWindows } from '../lib/et-day-bounds';

const router = new Hono();

router.get('/api/home/today', async (c) => {
  // Round trip 1/2 — today + yesterday closed-trade rollup and the per-account
  // yesterday breakdown, in one bounded pass. The `opened_at >= '2026-03-25'`
  // predicate is the data-hygiene floor from gotcha #24 (pre-V4.0.6 TP/SL bug data);
  // it is preserved verbatim and must never be dropped or widened.
  const windows = homeTodayWindows(new Date());
  const tradeRows = await sql`
    WITH bounds AS (
      SELECT
        ((NOW() AT TIME ZONE 'America/New_York')::date) AS today_et,
        (((NOW() AT TIME ZONE 'America/New_York')::date) - INTERVAL '1 day')::date AS yesterday_et
    ),
    closed AS (
      SELECT lp.realized_pnl,
             lp.closed_at,
             sa.name AS account_name,
             ((lp.closed_at AT TIME ZONE 'America/New_York')::date) AS closed_et
      FROM live_positions lp
      JOIN live_strategies ls ON ls.id = lp.live_strategy_id
      JOIN sim_accounts sa    ON sa.id = ls.sim_account_id
      WHERE lp.closed_at IS NOT NULL
        AND lp.opened_at >= '2026-03-25'
        AND lp.closed_at >= ${windows.windowStartUtcText}
        AND lp.closed_at < ${windows.windowEndUtcText}
    ),
    per_account AS (
      SELECT account_name,
             SUM(realized_pnl) AS pnl,
             COUNT(*)::int     AS trades
      FROM closed
      WHERE closed_et = (SELECT yesterday_et FROM bounds)
      GROUP BY account_name
    )
    SELECT
      (SELECT today_et FROM bounds)     AS today_et,
      (SELECT yesterday_et FROM bounds) AS yesterday_et,
      -- Yesterday rollups
      COALESCE(SUM(realized_pnl) FILTER (WHERE closed_et = (SELECT yesterday_et FROM bounds)), 0) AS yesterday_total_pnl,
      COUNT(*) FILTER (WHERE closed_et = (SELECT yesterday_et FROM bounds))::int AS yesterday_trade_count,
      COUNT(*) FILTER (WHERE closed_et = (SELECT yesterday_et FROM bounds) AND realized_pnl > 0)::int AS yesterday_wins,
      COUNT(*) FILTER (WHERE closed_et = (SELECT yesterday_et FROM bounds) AND realized_pnl <= 0)::int AS yesterday_losses,
      -- Today rollups (realized only — unrealized comes from open positions below)
      COALESCE(SUM(realized_pnl) FILTER (WHERE closed_et = (SELECT today_et FROM bounds)), 0) AS today_realized_pnl,
      COUNT(*) FILTER (WHERE closed_et = (SELECT today_et FROM bounds))::int AS today_trade_count,
      -- Per-account yesterday breakdown, pre-aggregated so it rides in the same row
      COALESCE(
        (SELECT jsonb_agg(
                  jsonb_build_object('account_name', pa.account_name, 'pnl', pa.pnl, 'trades', pa.trades)
                  ORDER BY pa.pnl DESC)
           FROM per_account pa),
        '[]'::jsonb
      ) AS yesterday_per_account
    FROM closed
  `;

  // Round trip 2/2 — everything that is current state rather than a trade rollup.
  // The near-blow alert keeps its own CTE with the original predicates (notably: no
  // hygiene floor — the old alert scan never had one). Session-window fallbacks
  // (09:30 / 16:00 ET) happen in SQL so a fully-disabled fleet still returns the row.
  const currentRows = await sql`
    WITH open_positions AS (
      SELECT
        COUNT(*)::int AS open_count,
        COALESCE(SUM(ABS(lp.quantity) * lp.avg_entry_price * COALESCE(i.point_value, 1)), 0) AS notional,
        COALESCE(SUM(lp.unrealized_pnl), 0) AS unrealized_pnl
      FROM live_positions lp
      JOIN live_strategies ls ON ls.id = lp.live_strategy_id
      JOIN winners w          ON w.id  = ls.winner_id
      LEFT JOIN instruments i ON i.id  = w.instrument_id
      WHERE lp.closed_at IS NULL
    ),
    active_strategies AS (
      SELECT COUNT(*)::int AS active FROM live_strategies WHERE is_enabled = TRUE
    ),
    eval_accounts AS (
      SELECT COUNT(*)::int AS eval_count
      FROM prop_farm_accounts
      WHERE id NOT IN (1, 2) AND status = 'eval'
    ),
    blown_accounts AS (
      SELECT COUNT(*)::int AS blown_24h
      FROM prop_farm_accounts
      WHERE id NOT IN (1, 2)
        AND blown_date IS NOT NULL
        AND blown_date >= NOW() - INTERVAL '24 hours'
    ),
    near_blow AS (
      SELECT COUNT(*)::int AS near_blow_24h
      FROM live_positions lp
      JOIN live_strategies ls ON ls.id = lp.live_strategy_id
      WHERE lp.closed_at IS NOT NULL
        AND lp.closed_at >= NOW() - INTERVAL '24 hours'
        AND ls.daily_loss_limit IS NOT NULL
        AND lp.realized_pnl <= -0.9 * ls.daily_loss_limit
    ),
    session_window AS (
      SELECT session_start, session_end, COUNT(*)::int AS n
      FROM live_strategies
      WHERE is_enabled = TRUE
      GROUP BY session_start, session_end
      ORDER BY n DESC
      LIMIT 1
    ),
    today_et AS (
      SELECT ((NOW() AT TIME ZONE 'America/New_York')::date) AS d
    )
    SELECT
      -- Session timestamps anchored to today's ET date, computed in-database so the
      -- Postgres TZ math matches the pre-#1703 behavior exactly.
      (((SELECT d FROM today_et) + COALESCE((SELECT session_start FROM session_window), '09:30:00'::time)) AT TIME ZONE 'America/New_York') AS start_ts,
      (((SELECT d FROM today_et) + COALESCE((SELECT session_end FROM session_window), '16:00:00'::time)) AT TIME ZONE 'America/New_York') AS end_ts,
      EXTRACT(EPOCH FROM (
        (((SELECT d FROM today_et) + COALESCE((SELECT session_end FROM session_window), '16:00:00'::time)) AT TIME ZONE 'America/New_York') - NOW()
      ))::int AS seconds_to_close,
      (
        NOW() >= (((SELECT d FROM today_et) + COALESCE((SELECT session_start FROM session_window), '09:30:00'::time)) AT TIME ZONE 'America/New_York')
        AND NOW() < (((SELECT d FROM today_et) + COALESCE((SELECT session_end FROM session_window), '16:00:00'::time)) AT TIME ZONE 'America/New_York')
      ) AS is_open,
      (SELECT open_count FROM open_positions) AS open_count,
      (SELECT notional FROM open_positions) AS notional,
      (SELECT unrealized_pnl FROM open_positions) AS unrealized_pnl,
      (SELECT active FROM active_strategies) AS active_strategies,
      (SELECT eval_count FROM eval_accounts) AS accounts_in_eval,
      (SELECT blown_24h FROM blown_accounts) AS blown_24h,
      (SELECT near_blow_24h FROM near_blow) AS near_blow_24h
  `;

  // Pre-market check status isn't persisted to a table yet — surface that explicitly
  // so the UI can render "Not run today / configure source" rather than show "OK"
  // when nothing actually verified the pipeline. When/if a pre_market_checks table
  // ships, swap this stub for the real query.
  const preMarketCheck = {
    status: 'not_persisted' as const,
    last_run_at: null as string | null,
    note: 'Pre-market check results are not persisted to the database — run scripts/pre-market-check.sh manually.',
  };

  const trade = (tradeRows[0] ?? {}) as Record<string, unknown>;
  const current = (currentRows[0] ?? {}) as Record<string, unknown>;
  const perAccountRows: Array<Record<string, unknown>> = Array.isArray(trade.yesterday_per_account)
    ? (trade.yesterday_per_account as Array<Record<string, unknown>>)
    : [];

  const todayRealized = Number(trade.today_realized_pnl ?? 0);
  const openUnrealized = Number(current.unrealized_pnl ?? 0);

  return c.json({
    generated_at: new Date().toISOString(),
    yesterday: {
      date: String(trade.yesterday_et ?? ''),
      total_pnl: Number(trade.yesterday_total_pnl ?? 0),
      trade_count: Number(trade.yesterday_trade_count ?? 0),
      wins: Number(trade.yesterday_wins ?? 0),
      losses: Number(trade.yesterday_losses ?? 0),
      per_account: perAccountRows.map((row) => ({
        account_name: row.account_name as string,
        pnl: Number(row.pnl ?? 0),
        trades: Number(row.trades ?? 0),
      })),
    },
    open: {
      count: Number(current.open_count ?? 0),
      notional: Number(current.notional ?? 0),
      unrealized_pnl: openUnrealized,
    },
    today: {
      date: String(trade.today_et ?? ''),
      // The "today's P&L" the user wants on the home subset row is realized + open uPnL.
      pnl: todayRealized + openUnrealized,
      realized_pnl: todayRealized,
      unrealized_pnl: openUnrealized,
      trade_count: Number(trade.today_trade_count ?? 0),
      active_strategies: Number(current.active_strategies ?? 0),
    },
    session: {
      start: current.start_ts ? new Date(current.start_ts as string | Date).toISOString() : null,
      end: current.end_ts ? new Date(current.end_ts as string | Date).toISOString() : null,
      seconds_to_close: Number(current.seconds_to_close ?? 0),
      is_open: Boolean(current.is_open ?? false),
      timezone: 'America/New_York',
      pre_market_check: preMarketCheck,
    },
    alerts: {
      last_24h: Number(current.blown_24h ?? 0) + Number(current.near_blow_24h ?? 0),
      blown_accounts_24h: Number(current.blown_24h ?? 0),
      near_blow_24h: Number(current.near_blow_24h ?? 0),
      source: 'derived',
      note:
        'Telegram alert log is not persisted; this counts blown PA accounts and trades that closed at >=90% of daily loss limit in the last 24h.',
    },
    tomorrow: {
      // Same set of strategies will run tomorrow (no scheduled changes UI exists).
      active_strategies: Number(current.active_strategies ?? 0),
      accounts_in_eval: Number(current.accounts_in_eval ?? 0),
    },
  });
});


export default router;
