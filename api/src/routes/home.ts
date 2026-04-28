/**
 * /api/home/* — home dashboard rollup endpoints (issue #40 / #37).
 *
 * Read-only; no mutations. Auth middleware not attached.
 */

import { Hono } from 'hono';
import { sql } from '../db';

const router = new Hono();

router.get('/api/home/today', async (c) => {
  // Single round-trip to Postgres for everything that is keyed off "today" / "yesterday"
  // in the trading-session timezone. Using FILTER clauses keeps it to one pass over
  // live_positions rather than the N sub-queries that bit /api/stats under engine load.
  const tradeRows = await sql`
    WITH bounds AS (
      SELECT
        ((NOW() AT TIME ZONE 'America/New_York')::date) AS today_et,
        ((NOW() AT TIME ZONE 'America/New_York')::date - INTERVAL '1 day')::date AS yesterday_et
    ),
    closed AS (
      SELECT lp.realized_pnl,
             lp.closed_at,
             ls.sim_account_id,
             sa.name AS account_name,
             ((lp.closed_at AT TIME ZONE 'America/New_York')::date) AS closed_et
      FROM live_positions lp
      JOIN live_strategies ls ON ls.id = lp.live_strategy_id
      JOIN sim_accounts sa    ON sa.id = ls.sim_account_id
      WHERE lp.closed_at IS NOT NULL
        AND lp.opened_at >= '2026-03-25'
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
      COUNT(*) FILTER (WHERE closed_et = (SELECT today_et FROM bounds))::int AS today_trade_count
    FROM closed
  `;

  const yesterdayPerAccount = await sql`
    WITH bounds AS (
      SELECT ((NOW() AT TIME ZONE 'America/New_York')::date - INTERVAL '1 day')::date AS yesterday_et
    )
    SELECT sa.name AS account_name,
           COALESCE(SUM(lp.realized_pnl), 0) AS pnl,
           COUNT(*)::int                    AS trades
    FROM live_positions lp
    JOIN live_strategies ls ON ls.id = lp.live_strategy_id
    JOIN sim_accounts sa    ON sa.id = ls.sim_account_id
    WHERE lp.closed_at IS NOT NULL
      AND lp.opened_at >= '2026-03-25'
      AND ((lp.closed_at AT TIME ZONE 'America/New_York')::date) = (SELECT yesterday_et FROM bounds)
    GROUP BY sa.name
    ORDER BY pnl DESC
  `;

  // Open positions — count, notional, unrealized P&L. instruments.point_value is the
  // dollar-per-point multiplier (e.g. ES = $50, MES = $5), NULL fallback to 1 just so a
  // missing row doesn't NaN the whole sum (instrument list is hand-curated, missing rows
  // are surfaced as "$? notional" not as a 500).
  const openRows = await sql`
    SELECT
      COUNT(*)::int AS open_count,
      COALESCE(SUM(ABS(lp.quantity) * lp.avg_entry_price * COALESCE(i.point_value, 1)), 0) AS notional,
      COALESCE(SUM(lp.unrealized_pnl), 0) AS unrealized_pnl
    FROM live_positions lp
    JOIN live_strategies ls ON ls.id = lp.live_strategy_id
    JOIN winners w          ON w.id  = ls.winner_id
    LEFT JOIN instruments i ON i.id  = w.instrument_id
    WHERE lp.closed_at IS NULL
  `;

  const activeStrategiesRows = await sql`
    SELECT COUNT(*)::int AS active FROM live_strategies WHERE is_enabled = TRUE
  `;

  // Accounts in eval — excluding the pre-Ralph PA accounts (1,2). This is the
  // "what needs babysitting tomorrow" count.
  const evalAccountsRows = await sql`
    SELECT COUNT(*)::int AS eval_count
    FROM prop_farm_accounts
    WHERE id NOT IN (1, 2) AND status = 'eval'
  `;

  // Alerts (last 24h) — sourced from observable persistent state since Telegram alerts
  // aren't in the DB. Two definite signals:
  //   - prop_farm_accounts blown in the last 24h
  //   - closed positions with realized_pnl <= -0.9 * daily_loss_limit (near-blow events)
  const alertRows = await sql`
    SELECT
      (SELECT COUNT(*)::int
         FROM prop_farm_accounts
         WHERE id NOT IN (1, 2)
           AND blown_date IS NOT NULL
           AND blown_date >= NOW() - INTERVAL '24 hours') AS blown_24h,
      (SELECT COUNT(*)::int
         FROM live_positions lp
         JOIN live_strategies ls ON ls.id = lp.live_strategy_id
         WHERE lp.closed_at IS NOT NULL
           AND lp.closed_at >= NOW() - INTERVAL '24 hours'
           AND ls.daily_loss_limit IS NOT NULL
           AND lp.realized_pnl <= -0.9 * ls.daily_loss_limit) AS near_blow_24h
  `;

  // Session window: pick the most common (start_time, end_time) across enabled
  // strategies, falling back to standard ET RTH (09:30 → 16:00). Returned as
  // absolute ISO timestamps anchored to today's ET date.
  const sessionRows = await sql`
    SELECT session_start, session_end, COUNT(*)::int AS n
    FROM live_strategies
    WHERE is_enabled = TRUE
    GROUP BY session_start, session_end
    ORDER BY n DESC
    LIMIT 1
  `;

  const todayEt: string = String(tradeRows[0]?.today_et ?? '');
  const startTime: string = sessionRows[0]?.session_start ?? '09:30:00';
  const endTime: string = sessionRows[0]?.session_end ?? '16:00:00';

  // Build absolute timestamps. Postgres handles the TZ math — we ask for the moment
  // that "<today_et> <hh:mm:ss>" represents in America/New_York and get a UTC timestamp back.
  const sessionTsRows = await sql`
    SELECT
      ((${todayEt}::date + ${startTime}::time) AT TIME ZONE 'America/New_York') AS start_ts,
      ((${todayEt}::date + ${endTime}::time)   AT TIME ZONE 'America/New_York') AS end_ts,
      EXTRACT(EPOCH FROM (
        ((${todayEt}::date + ${endTime}::time) AT TIME ZONE 'America/New_York') - NOW()
      ))::int AS seconds_to_close,
      (
        NOW() >= ((${todayEt}::date + ${startTime}::time) AT TIME ZONE 'America/New_York')
        AND NOW() < ((${todayEt}::date + ${endTime}::time) AT TIME ZONE 'America/New_York')
      ) AS is_open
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

  const trade = tradeRows[0] ?? {};
  const open = openRows[0] ?? {};
  const session = sessionTsRows[0] ?? {};
  const alerts = alertRows[0] ?? {};

  const todayRealized = Number(trade.today_realized_pnl ?? 0);
  const openUnrealized = Number(open.unrealized_pnl ?? 0);

  return c.json({
    generated_at: new Date().toISOString(),
    yesterday: {
      date: String(trade.yesterday_et ?? ''),
      total_pnl: Number(trade.yesterday_total_pnl ?? 0),
      trade_count: Number(trade.yesterday_trade_count ?? 0),
      wins: Number(trade.yesterday_wins ?? 0),
      losses: Number(trade.yesterday_losses ?? 0),
      per_account: yesterdayPerAccount.map((row: any) => ({
        account_name: row.account_name,
        pnl: Number(row.pnl ?? 0),
        trades: Number(row.trades ?? 0),
      })),
    },
    open: {
      count: Number(open.open_count ?? 0),
      notional: Number(open.notional ?? 0),
      unrealized_pnl: openUnrealized,
    },
    today: {
      date: String(trade.today_et ?? ''),
      // The "today's P&L" the user wants on the home subset row is realized + open uPnL.
      pnl: todayRealized + openUnrealized,
      realized_pnl: todayRealized,
      unrealized_pnl: openUnrealized,
      trade_count: Number(trade.today_trade_count ?? 0),
      active_strategies: Number(activeStrategiesRows[0]?.active ?? 0),
    },
    session: {
      start: session.start_ts ? new Date(session.start_ts as string | Date).toISOString() : null,
      end: session.end_ts ? new Date(session.end_ts as string | Date).toISOString() : null,
      seconds_to_close: Number(session.seconds_to_close ?? 0),
      is_open: Boolean(session.is_open ?? false),
      timezone: 'America/New_York',
      pre_market_check: preMarketCheck,
    },
    alerts: {
      last_24h: Number(alerts.blown_24h ?? 0) + Number(alerts.near_blow_24h ?? 0),
      blown_accounts_24h: Number(alerts.blown_24h ?? 0),
      near_blow_24h: Number(alerts.near_blow_24h ?? 0),
      source: 'derived',
      note:
        'Telegram alert log is not persisted; this counts blown PA accounts and trades that closed at >=90% of daily loss limit in the last 24h.',
    },
    tomorrow: {
      // Same set of strategies will run tomorrow (no scheduled changes UI exists).
      active_strategies: Number(activeStrategiesRows[0]?.active ?? 0),
      accounts_in_eval: Number(evalAccountsRows[0]?.eval_count ?? 0),
    },
  });
});


export default router;
