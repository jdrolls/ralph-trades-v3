/**
 * /api/prop-farm/* — prop firm account roster, payouts, decisions, candidates.
 *
 * Has mutations (POST/PUT). Bearer-auth attached.
 */

import { Hono } from 'hono';
import { sql } from '../db';
import { authMiddleware } from '../middleware/auth';
import { computeDrawdownRemaining, FIRM_TRAILING_DRAWDOWN, getProfitTargetAmount } from '../lib/firm-rules';
import { decoratePayoutSnapshots } from '../lib/payout-snapshot-freshness';
import { assertFollowerProductPermitted, ProductNotPermittedError, touchesFollowerRouting } from '../lib/follower-product-guard';
import { DEFAULT_OFFSET_MAX, DEFAULT_PAGE, MODES, parseBoundedInt, parseEnum } from '../lib/query-params';

const router = new Hono();
router.use('*', authMiddleware);

// Issue #1381: live_strategies is the source of truth for what a seat is running.
// prop_farm_accounts attribution is retained only as historical fallback for seats
// with no enabled strategy (for example, blown or closed accounts).
router.get('/api/prop-farm/accounts', async (c) => {
  const status = c.req.query('status');
  const firm = c.req.query('firm');

  let query;
  if (status && firm) {
    query = sql`
      -- Derived attribution is aliased to DISTINCT derived_* names and applied to the
      -- row in JS below. Emitting a second winner_id/strategy_type/instrument
      -- alongside pfa.* would make correctness depend on the driver's duplicate-column
      -- mapping order — behavior a mocked-sql unit test cannot pin.
      SELECT pfa.*, w.name AS winner_name, sa.name AS sim_account_name,
             ls.winner_id AS derived_winner_id,
             ls.strategy_type_id AS derived_strategy_type,
             ls.instrument_id AS derived_instrument,
             ls.winner_name AS derived_winner_name,
             (ls.id IS NOT NULL) AS strategy_attribution_derived
      FROM prop_farm_accounts pfa
      LEFT JOIN winners w ON w.id = pfa.winner_id
      LEFT JOIN LATERAL (
        SELECT ls.id, ls.winner_id, w2.strategy_type_id, w2.instrument_id, w2.name AS winner_name
        FROM live_strategies ls
        LEFT JOIN winners w2 ON w2.id = ls.winner_id
        WHERE ls.sim_account_id = pfa.sim_account_id AND ls.is_enabled = TRUE
          -- Seats are reused across account generations (sim 32 has carried pfa
          -- 16/32/39/41). Without this guard a dead account inherits whatever the
          -- seat runs TODAY, erasing what it was actually running when it died.
          AND pfa.status NOT IN ('blown', 'closed')
        ORDER BY ls.id
        LIMIT 1
      ) ls ON TRUE
      LEFT JOIN sim_accounts sa ON sa.id = pfa.sim_account_id
      WHERE pfa.id NOT IN (1, 2) AND pfa.status = ${status} AND pfa.firm = ${firm}
      ORDER BY pfa.created_at DESC
    `;
  } else if (status) {
    query = sql`
      -- Derived attribution is aliased to DISTINCT derived_* names and applied to the
      -- row in JS below. Emitting a second winner_id/strategy_type/instrument
      -- alongside pfa.* would make correctness depend on the driver's duplicate-column
      -- mapping order — behavior a mocked-sql unit test cannot pin.
      SELECT pfa.*, w.name AS winner_name, sa.name AS sim_account_name,
             ls.winner_id AS derived_winner_id,
             ls.strategy_type_id AS derived_strategy_type,
             ls.instrument_id AS derived_instrument,
             ls.winner_name AS derived_winner_name,
             (ls.id IS NOT NULL) AS strategy_attribution_derived
      FROM prop_farm_accounts pfa
      LEFT JOIN winners w ON w.id = pfa.winner_id
      LEFT JOIN LATERAL (
        SELECT ls.id, ls.winner_id, w2.strategy_type_id, w2.instrument_id, w2.name AS winner_name
        FROM live_strategies ls
        LEFT JOIN winners w2 ON w2.id = ls.winner_id
        WHERE ls.sim_account_id = pfa.sim_account_id AND ls.is_enabled = TRUE
          -- Seats are reused across account generations (sim 32 has carried pfa
          -- 16/32/39/41). Without this guard a dead account inherits whatever the
          -- seat runs TODAY, erasing what it was actually running when it died.
          AND pfa.status NOT IN ('blown', 'closed')
        ORDER BY ls.id
        LIMIT 1
      ) ls ON TRUE
      LEFT JOIN sim_accounts sa ON sa.id = pfa.sim_account_id
      WHERE pfa.id NOT IN (1, 2) AND pfa.status = ${status}
      ORDER BY pfa.created_at DESC
    `;
  } else if (firm) {
    query = sql`
      -- Derived attribution is aliased to DISTINCT derived_* names and applied to the
      -- row in JS below. Emitting a second winner_id/strategy_type/instrument
      -- alongside pfa.* would make correctness depend on the driver's duplicate-column
      -- mapping order — behavior a mocked-sql unit test cannot pin.
      SELECT pfa.*, w.name AS winner_name, sa.name AS sim_account_name,
             ls.winner_id AS derived_winner_id,
             ls.strategy_type_id AS derived_strategy_type,
             ls.instrument_id AS derived_instrument,
             ls.winner_name AS derived_winner_name,
             (ls.id IS NOT NULL) AS strategy_attribution_derived
      FROM prop_farm_accounts pfa
      LEFT JOIN winners w ON w.id = pfa.winner_id
      LEFT JOIN LATERAL (
        SELECT ls.id, ls.winner_id, w2.strategy_type_id, w2.instrument_id, w2.name AS winner_name
        FROM live_strategies ls
        LEFT JOIN winners w2 ON w2.id = ls.winner_id
        WHERE ls.sim_account_id = pfa.sim_account_id AND ls.is_enabled = TRUE
          -- Seats are reused across account generations (sim 32 has carried pfa
          -- 16/32/39/41). Without this guard a dead account inherits whatever the
          -- seat runs TODAY, erasing what it was actually running when it died.
          AND pfa.status NOT IN ('blown', 'closed')
        ORDER BY ls.id
        LIMIT 1
      ) ls ON TRUE
      LEFT JOIN sim_accounts sa ON sa.id = pfa.sim_account_id
      WHERE pfa.id NOT IN (1, 2) AND pfa.firm = ${firm}
      ORDER BY pfa.created_at DESC
    `;
  } else {
    query = sql`
      -- Derived attribution is aliased to DISTINCT derived_* names and applied to the
      -- row in JS below. Emitting a second winner_id/strategy_type/instrument
      -- alongside pfa.* would make correctness depend on the driver's duplicate-column
      -- mapping order — behavior a mocked-sql unit test cannot pin.
      SELECT pfa.*, w.name AS winner_name, sa.name AS sim_account_name,
             ls.winner_id AS derived_winner_id,
             ls.strategy_type_id AS derived_strategy_type,
             ls.instrument_id AS derived_instrument,
             ls.winner_name AS derived_winner_name,
             (ls.id IS NOT NULL) AS strategy_attribution_derived
      FROM prop_farm_accounts pfa
      LEFT JOIN winners w ON w.id = pfa.winner_id
      LEFT JOIN LATERAL (
        SELECT ls.id, ls.winner_id, w2.strategy_type_id, w2.instrument_id, w2.name AS winner_name
        FROM live_strategies ls
        LEFT JOIN winners w2 ON w2.id = ls.winner_id
        WHERE ls.sim_account_id = pfa.sim_account_id AND ls.is_enabled = TRUE
          -- Seats are reused across account generations (sim 32 has carried pfa
          -- 16/32/39/41). Without this guard a dead account inherits whatever the
          -- seat runs TODAY, erasing what it was actually running when it died.
          AND pfa.status NOT IN ('blown', 'closed')
        ORDER BY ls.id
        LIMIT 1
      ) ls ON TRUE
      LEFT JOIN sim_accounts sa ON sa.id = pfa.sim_account_id
      WHERE pfa.id NOT IN (1, 2)
      ORDER BY pfa.created_at DESC
    `;
  }

  const accounts = await query;
  const mapped = accounts.map((a: any) => {
    const {
      derived_winner_id, derived_strategy_type, derived_instrument, derived_winner_name,
      ...rest
    } = a;
    // #1381: the enabled live_strategies row wins. The stored prop_farm_accounts
    // columns survive only when the seat has no enabled strategy — on a blown or
    // closed account they are the historical record of what it was running when it
    // died, and overwriting them with NULL would erase that.
    const derived = a.strategy_attribution_derived === true;
    return {
      ...rest,
      winner_id: derived ? derived_winner_id : rest.winner_id,
      strategy_type: derived ? derived_strategy_type : rest.strategy_type,
      instrument: derived ? derived_instrument : rest.instrument,
      winner_name: derived ? derived_winner_name : rest.winner_name,
      drawdown_remaining: computeDrawdownRemaining(a.firm, a.account_size, a.current_balance),
    };
  });
  return c.json(mapped);
});

// POST /api/prop-farm/accounts - Create new prop farm account
//
// Issue #356: `profit_target_amount` is looked up from firm-rules.ts on insert
// so `eval_threshold_monitor` (engine/src/jobs/eval_threshold_monitor.py) does
// NOT alert on every new account. Caller can override by passing
// `profit_target_amount` in the body; unknown (firm, size) tuples fall back to
// NULL with the existing alert behavior.
router.post('/api/prop-farm/accounts', async (c) => {
  const body = await c.req.json();
  const {
    firm, account_name, account_size, drawdown_type, winner_id,
    sim_account_id, strategy_type, instrument, status = 'eval',
    eval_cost, activation_cost, eval_start_date, current_balance, notes,
    profit_target_amount: overrideProfitTarget,
  } = body;

  if (!firm || !account_size) {
    return c.json({ error: 'firm and account_size are required' }, 400);
  }

  // Canonical profit-target lookup. Caller override wins if explicitly passed.
  const profitTargetAmount =
    overrideProfitTarget !== undefined && overrideProfitTarget !== null
      ? overrideProfitTarget
      : getProfitTargetAmount(firm, Number(account_size));

  // Issue #576: never create an account with NULL current_balance — an
  // unmeasurable account makes the #550b risk gate (engine/src/live/risk.py)
  // soft-block EVERY entry on its live seats until a balance loads (seat 278
  // sat out its entire first session, 2026-06-11). A new account starts at
  // account_size by definition. `||` (not `??`): an explicit 0 is never a
  // valid balance for these accounts (it would sit $50k under the sanity
  // floor), so falsy values seed too. high_water_mark is seeded as well so
  // the executor can measure the seat even if the DB BEFORE INSERT trigger
  // (scripts/migrate_2026-06-11_seed_pfa_balance_on_insert.sql) is not yet
  // applied (executor needs BOTH non-NULL); the trigger remains the backstop
  // for all other insert paths and fills balance_updated_at.
  const seededBalance = current_balance || account_size;

  try {
    // #2200: write + entitlement check are one transaction; a denial or a
    // check error rolls the insert back (fail closed).
    const result = await sql.begin(async (tx) => {
      const q = tx as unknown as typeof sql;
      const inserted = await q`
      INSERT INTO prop_farm_accounts (
        firm, account_name, account_size, drawdown_type, winner_id,
        sim_account_id, strategy_type, instrument, status,
        eval_cost, activation_cost, eval_start_date, current_balance, notes,
        profit_target_amount, high_water_mark
      ) VALUES (
        ${firm}, ${account_name || null}, ${account_size}, ${drawdown_type || null}, ${winner_id || null},
        ${sim_account_id || null}, ${strategy_type || null}, ${instrument || null}, ${status},
        ${eval_cost || null}, ${activation_cost || null}, ${eval_start_date || null}, ${seededBalance}, ${notes || null},
        ${profitTargetAmount}, GREATEST(${seededBalance}::numeric, ${account_size}::numeric)
      )
      RETURNING *
    `;
      if (inserted[0]?.id != null) await assertFollowerProductPermitted(q, Number(inserted[0].id));
      return inserted;
    });
    return c.json(result[0]);
  } catch (error) {
    if (error instanceof ProductNotPermittedError) {
      return c.json({ error: error.message, code: error.code }, 422);
    }
    // #1986 normalized identity is intentionally user-visible, rather than a
    // generic 500 from the legacy create surface.
    if (typeof error === 'object' && error && (error as { code?: unknown }).code === '23505') {
      return c.json({ error: 'A prop-farm account with this firm and account name already exists', code: 'prop_farm_account_identity_conflict' }, 409);
    }
    throw error;
  }
});

// PUT /api/prop-farm/accounts/:id - Update prop farm account
router.put('/api/prop-farm/accounts/:id', async (c) => {
  const id = parseInt(c.req.param('id'));
  const body = await c.req.json();

  const allowedFields = [
    'firm', 'account_name', 'account_size', 'drawdown_type', 'winner_id',
    'sim_account_id', 'strategy_type', 'instrument', 'status',
    'eval_cost', 'activation_cost', 'eval_start_date', 'eval_pass_date',
    'pa_activation_date', 'first_payout_date', 'blown_date',
    'current_balance', 'total_payouts', 'notes',
    // issue #356: allow PUT to patch profit_target_amount via API (was
    // previously SQL-only — operator had to PGPASSWORD=ralph psql ... UPDATE).
    'profit_target_amount'
  ];

  const updates: Record<string, unknown> = {};
  for (const field of allowedFields) {
    if (field in body) {
      updates[field] = body[field];
    }
  }

  if (Object.keys(updates).length === 0) {
    return c.json({ error: 'No fields to update' }, 400);
  }

  // #2200: a change that can attach, re-point, or revive a follower is checked
  // against enabled live seats on the post-write values, in the same
  // transaction (denial or check error rolls back). Benign fields skip it.
  const routingChange = touchesFollowerRouting(Object.keys(updates));
  let result;
  try {
    result = await sql.begin(async (tx) => {
      const q = tx as unknown as typeof sql;
      const updated = await q`
        UPDATE prop_farm_accounts
        SET ${q(updates as Record<string, string | number | boolean | null>, ...Object.keys(updates))},
            updated_at = NOW()
        WHERE id = ${id}
        RETURNING *
      `;
      if (routingChange && updated.length > 0) await assertFollowerProductPermitted(q, Number(updated[0].id));
      return updated;
    });
  } catch (error) {
    if (error instanceof ProductNotPermittedError) {
      return c.json({ error: error.message, code: error.code }, 422);
    }
    throw error;
  }

  if (result.length === 0) {
    return c.json({ error: 'Account not found' }, 404);
  }

  return c.json(result[0]);
});

// PATCH /api/prop-farm/accounts/:id/balance — update account balance.
//
// Two modes (issue #201):
//   1. `{ "from_snapshot": true }` — read the latest nt_account_snapshots
//      row by account_name (NT broker truth) and write it. Stale snapshot
//      (>30 min RTH / 2h off-hours) → 409 with reason; no inflation.
//   2. `{ "current_balance": <num> }` — manual override (typed into the
//      dashboard prompt). Useful when NT is offline or the operator has
//      a known-good number.
//
// Both modes stamp balance_updated_at. Apex intraday eval uses NT net_liquidation
// history for high_water_mark while current_balance continues to store cash.
// Mirrors scripts/update_prop_farm_balances.py — gotcha #79: keep these
// two write paths in sync.
//
// Auth covered by router-level authMiddleware.
const RTH_FRESHNESS_SECONDS = 30 * 60;          // 30 min
const OFFHOURS_FRESHNESS_SECONDS = 2 * 60 * 60; // 2h

function freshnessWindowSeconds(now: Date): number {
  // Mon..Fri 13:30..21:00 UTC (US futures regular trading hours, rough).
  const day = now.getUTCDay();
  if (day === 0 || day === 6) return OFFHOURS_FRESHNESS_SECONDS;
  const minutes = now.getUTCHours() * 60 + now.getUTCMinutes();
  if (minutes < 13 * 60 + 30 || minutes > 21 * 60) return OFFHOURS_FRESHNESS_SECONDS;
  return RTH_FRESHNESS_SECONDS;
}

router.patch('/api/prop-farm/accounts/:id/balance', async (c) => {
  const id = parseInt(c.req.param('id'));
  const body = await c.req.json();
  const fromSnapshot: boolean = body.from_snapshot === true;
  const explicitBalance = body.current_balance;

  if (!fromSnapshot && (explicitBalance === undefined || explicitBalance === null)) {
    return c.json({ error: 'current_balance is required (or set from_snapshot=true)' }, 400);
  }

  let newBalance: number | string;
  let snapshotMeta: { observed_at: string; age_seconds: number } | null = null;
  let accountName: string | null = null;
  let accountCreatedAt: string | Date | null = null;
  let accountSize: number | string | null = null;
  let isApexIntraday = false;
  let snapshotNetLiquidation: number | string | null = null;
  let storedHighWaterMark: number | string | null = null;

  if (fromSnapshot) {
    // Look up account_name first; nt_account_snapshots is keyed on account_name
    // (PA accounts without sim masters still get snapshots — gotcha #79 mirror).
    const acctRows = await sql`
      SELECT account_name, firm, status, apex_trail_type, account_size, created_at, high_water_mark FROM prop_farm_accounts WHERE id = ${id}
    `;
    if (acctRows.length === 0) {
      return c.json({ error: 'Account not found' }, 404);
    }
    accountName = acctRows[0].account_name;
    accountCreatedAt = acctRows[0].created_at;
    accountSize = acctRows[0].account_size;
    storedHighWaterMark = acctRows[0].high_water_mark;
    isApexIntraday = String(acctRows[0].firm ?? '').trim().toLowerCase() === 'apex'
      && String(acctRows[0].status ?? '').trim().toLowerCase() === 'eval'
      && String(acctRows[0].apex_trail_type ?? '').trim().toLowerCase() === 'intraday';
    if (!accountName) {
      return c.json({ error: 'Account has no account_name; cannot match snapshot' }, 409);
    }

    const snapRows = await sql`
      SELECT cash_value, net_liquidation, observed_at
        FROM nt_latest_account_snapshots
       WHERE account_name = ${accountName}
    `;
    if (snapRows.length === 0) {
      return c.json({ error: `No NT snapshot for account_name=${accountName}` }, 409);
    }
    const snap = snapRows[0];
    const observedAt = new Date(snap.observed_at);
    const now = new Date();
    const ageSeconds = Math.max(0, Math.floor((now.getTime() - observedAt.getTime()) / 1000));
    const window = freshnessWindowSeconds(now);
    if (ageSeconds > window) {
      return c.json(
        {
          error: 'NT snapshot is stale',
          observed_at: observedAt.toISOString(),
          age_seconds: ageSeconds,
          freshness_window_seconds: window,
        },
        409,
      );
    }
    newBalance = snap.cash_value;
    snapshotNetLiquidation = snap.net_liquidation ?? null;
    if (isApexIntraday && (snap.cash_value === null || snap.cash_value === undefined)) {
      return c.json({ error: 'Latest NT cash_value is unavailable; Apex intraday balance was not changed' }, 409);
    }
    if (isApexIntraday && (snap.net_liquidation === null || snap.net_liquidation === undefined)) {
      return c.json({ error: 'Latest NT net_liquidation is unavailable; Apex intraday high-water mark was not changed' }, 409);
    }
    snapshotMeta = { observed_at: observedAt.toISOString(), age_seconds: ageSeconds };
  } else {
    newBalance = explicitBalance;
  }

  if (!fromSnapshot) {
    const accountRows = await sql`
      SELECT account_name, firm, status, apex_trail_type, account_size, created_at, high_water_mark FROM prop_farm_accounts WHERE id = ${id}
    `;
    if (accountRows.length === 0) return c.json({ error: 'Account not found' }, 404);
    accountName = accountRows[0].account_name;
    accountCreatedAt = accountRows[0].created_at;
    accountSize = accountRows[0].account_size;
    storedHighWaterMark = accountRows[0].high_water_mark;
    isApexIntraday = String(accountRows[0].firm ?? '').trim().toLowerCase() === 'apex'
      && String(accountRows[0].status ?? '').trim().toLowerCase() === 'eval'
      && String(accountRows[0].apex_trail_type ?? '').trim().toLowerCase() === 'intraday';
  }

  let highWaterMark = newBalance;
  if (isApexIntraday) {
    const currentBalanceNumber = Number(newBalance);
    if (!Number.isFinite(currentBalanceNumber)) {
      return c.json({ error: 'Apex intraday balance must be finite to update its high-water mark' }, 400);
    }
    const peakRows = await sql`
      SELECT MAX(net_liquidation) AS historical_net_liquidation_peak
        FROM nt_account_snapshots_all
       WHERE account_name = ${accountName}
         AND observed_at >= ${accountCreatedAt}
    `;
    const historicalPeak = peakRows[0]?.historical_net_liquidation_peak;
    if (historicalPeak === null || historicalPeak === undefined || !Number.isFinite(Number(historicalPeak))) {
      return c.json({ error: 'Historical NT net_liquidation peak is unavailable; Apex intraday high-water mark was not changed' }, 409);
    }
    const equityNumber = snapshotNetLiquidation === null
      ? Number(historicalPeak)
      : Number(snapshotNetLiquidation);
    const accountSizeNumber = Number(accountSize);
    const storedHighWaterMarkNumber = storedHighWaterMark === null || storedHighWaterMark === undefined || Number(storedHighWaterMark) === 0
      ? accountSizeNumber : Number(storedHighWaterMark);
    const profitTarget = getProfitTargetAmount('apex', accountSizeNumber);
    const trail = FIRM_TRAILING_DRAWDOWN.apex?.[accountSizeNumber];
    if (!Number.isFinite(equityNumber) || !Number.isFinite(storedHighWaterMarkNumber)
      || !Number.isFinite(accountSizeNumber) || accountSizeNumber <= 0
      || profitTarget === null || !Number.isFinite(trail)) {
      return c.json({ error: 'Apex intraday equity/HWM evidence is unavailable or non-finite; high-water mark was not changed' }, 409);
    }
    const lowerBound = accountSizeNumber - Math.min(10000, 4 * trail);
    const upperBound = accountSizeNumber + 2 * profitTarget;
    if ([currentBalanceNumber, Number(historicalPeak), equityNumber, storedHighWaterMarkNumber]
      .some((value) => value < lowerBound || value > upperBound)) {
      return c.json({ error: 'Apex intraday balance/equity peak is outside account sanity bounds; high-water mark was not changed' }, 409);
    }
    // A manual cash correction is not broker equity evidence. Only NT's
    // observed net-liquidation peak may ratchet an intraday trailing floor.
    highWaterMark = Math.max(Number(historicalPeak), storedHighWaterMarkNumber, equityNumber);
  }

  const result = await sql`
    UPDATE prop_farm_accounts
    SET current_balance = ${newBalance},
        balance_updated_at = NOW(),
        high_water_mark = GREATEST(COALESCE(high_water_mark, 0), ${highWaterMark}),
        updated_at = NOW()
    WHERE id = ${id}
    RETURNING *
  `;

  if (result.length === 0) {
    return c.json({ error: 'Account not found' }, 404);
  }

  const a = result[0];
  return c.json({
    ...a,
    drawdown_remaining: computeDrawdownRemaining(a.firm, a.account_size, a.current_balance),
    ...(snapshotMeta ? { snapshot: snapshotMeta } : {}),
  });
});

// GET /api/prop-farm/summary - Portfolio summary
// Excludes ids 1,2 (PA-APEX-257369-08/09): evals passed pre-Ralph, PA failures
// were pre-fix system bugs — not representative of Ralph prop-farming performance.
router.get('/api/prop-farm/summary', async (c) => {
  const summary = await sql`
    SELECT
      COALESCE(SUM(COALESCE(eval_cost, 0) + COALESCE(activation_cost, 0)), 0) as total_invested,
      COALESCE(SUM(total_payouts), 0) as total_payouts,
      COUNT(*) as total_accounts,
      COUNT(*) FILTER (WHERE status NOT IN ('blown', 'closed')) as active_accounts,
      COUNT(*) FILTER (WHERE status = 'eval') as eval_accounts,
      COUNT(*) FILTER (WHERE status IN ('pa_active', 'pa_pending')) as pa_accounts,
      COUNT(*) FILTER (WHERE status = 'funded') as funded_accounts,
      COUNT(*) FILTER (WHERE status = 'blown') as blown_accounts
    FROM prop_farm_accounts
    WHERE id NOT IN (1, 2)
  `;

  const firmBreakdown = await sql`
    SELECT
      firm,
      COALESCE(SUM(COALESCE(eval_cost, 0) + COALESCE(activation_cost, 0)), 0) as invested,
      COALESCE(SUM(total_payouts), 0) as payouts,
      COUNT(*) as total_accounts,
      COUNT(*) FILTER (WHERE status NOT IN ('blown', 'closed')) as active_accounts
    FROM prop_farm_accounts
    WHERE id NOT IN (1, 2)
    GROUP BY firm
    ORDER BY firm
  `;

  const row = summary[0];
  const totalInvested = Number(row.total_invested);
  const totalPayouts = Number(row.total_payouts);
  const netPnl = totalPayouts - totalInvested;
  const roi = totalInvested > 0 ? (netPnl / totalInvested) * 100 : 0;

  return c.json({
    total_invested: totalInvested,
    total_payouts: totalPayouts,
    net_pnl: netPnl,
    roi_pct: roi,
    total_accounts: Number(row.total_accounts),
    active_accounts: Number(row.active_accounts),
    eval_accounts: Number(row.eval_accounts),
    pa_accounts: Number(row.pa_accounts),
    funded_accounts: Number(row.funded_accounts),
    blown_accounts: Number(row.blown_accounts),
    firm_breakdown: firmBreakdown.map((f: any) => ({
      firm: f.firm,
      invested: Number(f.invested),
      payouts: Number(f.payouts),
      net_pnl: Number(f.payouts) - Number(f.invested),
      total_accounts: Number(f.total_accounts),
      active_accounts: Number(f.active_accounts),
    })),
  });
});

// GET /api/prop-farm/payouts - List all payouts
router.get('/api/prop-farm/payouts', async (c) => {
  const payouts = await sql`
    SELECT p.*, pfa.account_name, pfa.firm
    FROM prop_farm_payouts p
    JOIN prop_farm_accounts pfa ON pfa.id = p.account_id
    ORDER BY p.payout_date DESC
  `;
  return c.json(payouts);
});

// POST /api/prop-farm/payouts - Record new payout
router.post('/api/prop-farm/payouts', async (c) => {
  const body = await c.req.json();
  const { account_id, amount, payout_date, processing_days, notes } = body;

  if (!account_id || !amount || !payout_date) {
    return c.json({ error: 'account_id, amount, and payout_date are required' }, 400);
  }

  const payout = await sql`
    INSERT INTO prop_farm_payouts (account_id, amount, payout_date, processing_days, notes)
    VALUES (${account_id}, ${amount}, ${payout_date}, ${processing_days || null}, ${notes || null})
    RETURNING *
  `;

  await sql`
    UPDATE prop_farm_accounts
    SET total_payouts = COALESCE(total_payouts, 0) + ${amount},
        updated_at = NOW()
    WHERE id = ${account_id}
  `;

  return c.json(payout[0]);
});

// GET /api/prop-farm/decisions - List weekly decisions
router.get('/api/prop-farm/decisions', async (c) => {
  const decisions = await sql`
    SELECT * FROM prop_farm_decisions
    ORDER BY decision_date DESC
    LIMIT 50
  `;
  return c.json(decisions);
});

// POST /api/prop-farm/decisions - Log new decision
router.post('/api/prop-farm/decisions', async (c) => {
  const body = await c.req.json();
  const { decision_date, accounts_purchased, total_spent, strategies_selected, rationale, portfolio_status } = body;

  if (!decision_date) {
    return c.json({ error: 'decision_date is required' }, 400);
  }

  const result = await sql`
    INSERT INTO prop_farm_decisions (
      decision_date, accounts_purchased, total_spent,
      strategies_selected, rationale, portfolio_status
    ) VALUES (
      ${decision_date}, ${accounts_purchased || 0}, ${total_spent || 0},
      ${JSON.stringify(strategies_selected) || null}, ${rationale || null},
      ${JSON.stringify(portfolio_status) || null}
    )
    RETURNING *
  `;
  return c.json(result[0]);
});

// GET /api/prop-farm/candidates - Candidates sorted by firm-specific scores
router.get('/api/prop-farm/candidates', async (c) => {
  const firm = c.req.query('firm');
  const phaseParsed = parseEnum(c.req.query('phase'), MODES, { default: 'eval', name: 'phase' });
  if (!phaseParsed.ok) {
    return c.json({ error: phaseParsed.error }, 400);
  }
  const phase = phaseParsed.value;
  const limit = parseBoundedInt(c.req.query('limit'), { default: 50, min: 1, max: DEFAULT_PAGE.max });
  const offset = parseBoundedInt(c.req.query('offset'), { default: 0, min: 0, max: DEFAULT_OFFSET_MAX });

  if (firm && firm !== 'apex') {
    // Firm-specific scoring: LEFT JOIN winner_firm_scores so unscored
    // winners stay visible with firm_score_status='pending' instead of
    // silently disappearing.
    const scoreCol = phase === 'pa' ? sql`wfs.pa_net_received_cash` : sql`wfs.eval_score`;
    const candidates = await sql`
      WITH latest_data AS (
        SELECT MAX(data_end_timestamp) AS latest
        FROM winner_firm_scores_current
        WHERE firm = ${firm}
          AND error_message IS NULL
          AND economic_optimization_mode = ${phase}
      )
      SELECT w.id, w.name, w.strategy_type_id, w.instrument_id,
             w.apex_potential_score, w.apex_pass_rate,
             r.base_timeframe, r.contract_size, r.max_drawdown,
             ${firm} as firm,
             wfs.eval_score as firm_eval_score, wfs.eval_pass_rate as firm_eval_pass_rate,
             wfs.eval_avg_days as firm_eval_avg_days, wfs.pa_net_received_cash as firm_pa_score,
             wfs.pa_survival_rate as firm_pa_survival_rate, wfs.pa_avg_cycles as firm_pa_avg_cycles,
             wfs.contract_compatible as firm_compatible, wfs.scored_at as firm_scored_at,
             wfs.data_end_timestamp as firm_data_end, wfs.error_message as firm_error,
             CASE
               WHEN wfs.id IS NULL                        THEN 'pending'
               WHEN wfs.error_message IS NOT NULL         THEN 'error'
               WHEN wfs.contract_compatible = false       THEN 'incompatible'
               WHEN (SELECT latest FROM latest_data) IS NOT NULL
                    AND wfs.data_end_timestamp IS NOT NULL
                    AND wfs.data_end_timestamp < (SELECT latest FROM latest_data) - interval '1 day'
                                                          THEN 'stale'
               ELSE 'scored'
             END as firm_score_status
      FROM winners w
      JOIN runs r ON r.id = w.run_id AND r.optimization_mode = w.winner_mode
      LEFT JOIN winner_firm_scores_current wfs
        ON wfs.winner_id = w.id
       AND wfs.firm = ${firm}
       AND wfs.account_size = 50000
       AND wfs.economic_optimization_mode = ${phase}
      WHERE w.status IN ('discovered', 'validated')
        AND w.winner_mode = ${phase}
        AND r.optimization_mode = ${phase}
      ORDER BY ${scoreCol} DESC NULLS LAST, w.apex_potential_score DESC NULLS LAST
      LIMIT ${limit} OFFSET ${offset}
    `;
    return c.json({
      candidates,
      ranking_contract: {
        status: 'legacy_analytics_only',
        recommendation_allowed: false,
        canonical_url: '/api/opportunities',
        reason: 'Firm scores do not implement corrected net-received-cash opportunity ranking.',
      },
      pagination: { total: candidates.length, limit, offset, hasMore: false },
    });
  }

  // Default Apex scoring (backwards compatible)
  const candidates = await sql`
    SELECT w.id, w.name, w.strategy_type_id, w.instrument_id,
           w.apex_pass_rate, w.apex_potential_score, w.apex_phase,
           w.fresh_score, w.fresh_score_at, w.forward_score, w.recent_score,
           r.base_timeframe, r.contract_size,
           r.net_profit, r.max_drawdown, r.win_rate, r.profit_factor
    FROM winners w
    JOIN runs r ON r.id = w.run_id AND r.optimization_mode = w.winner_mode
    WHERE w.status IN ('discovered', 'validated')
      AND w.apex_pass_rate >= 0.70
      AND w.fresh_score_at >= NOW() - INTERVAL '14 days'
    ORDER BY w.apex_potential_score DESC
    LIMIT ${limit} OFFSET ${offset}
  `;
  return c.json({
    candidates,
    ranking_contract: {
      status: 'legacy_analytics_only',
      recommendation_allowed: false,
      canonical_url: '/api/opportunities',
      reason: 'Apex potential scores are historical analytics, not purchase recommendations.',
    },
    pagination: { total: candidates.length, limit, offset, hasMore: false },
  });
});

type PayoutEligibilitySnapshotRow = {
  snapshot_date: Date | string | null;
  verdict: string | null;
  [key: string]: unknown;
};

// Read-only: Python owns all payout rule calculations; this exposes the newest persisted
// result for each account. The MAX(snapshot_date) join is unbounded by design, so every
// row is decorated with snapshot_age_days, stale, and effective_verdict; stale rows retain
// their binding-constraint context but neutralize effective_verdict to 'unknown' (#1424).
// authMiddleware permits GET routes.
router.get('/api/prop-farm/payout-eligibility', async (c) => {
  const snapshots = await sql<PayoutEligibilitySnapshotRow[]>`
    SELECT pes.*, pfa.account_name, pfa.firm, pfa.status
      FROM payout_eligibility_snapshots pes
      JOIN prop_farm_accounts pfa ON pfa.id = pes.account_id
      JOIN (
        SELECT account_id, MAX(snapshot_date) AS snapshot_date
          FROM payout_eligibility_snapshots
         GROUP BY account_id
      ) latest
        ON latest.account_id = pes.account_id
       AND latest.snapshot_date = pes.snapshot_date
     ORDER BY pfa.firm, pfa.account_name NULLS LAST, pes.account_id
  `;
  return c.json(decoratePayoutSnapshots(snapshots));
});

export default router;
