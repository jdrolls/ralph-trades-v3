/**
 * /api/scaling/* — capital scaling planner endpoints (issue #36).
 *
 * Burn, run-rate, cashflow, scenario, optimize. Read-only by design — auth
 * middleware not attached.
 */

import { Hono } from 'hono';
import { sql } from '../db';

const router = new Hono();

// ═══════════════════════════════════════════════════════════════════════════
// SCALING PLANNER (issue #36)
// ═══════════════════════════════════════════════════════════════════════════

// Firm cost matrix — sourced from docs/prop-farming/03-FIRM-COMPARISON.md.
// `eval_cost` is the per-cycle cost (one-time OR monthly). `is_monthly` flags
// subscription firms — for those, cost-to-funded scales with avg eval days.
// Promo prices are noted in `promo_eval_cost` so the UI can show both.
type FirmCostRow = {
  firm: string;
  account_size: 50000 | 100000;
  eval_cost: number;
  promo_eval_cost?: number;
  is_monthly: boolean;
  activation_fee: number;
};

const FIRM_COST_MATRIX: FirmCostRow[] = [
  // Apex — eval is one-time-on-sale, activation Tradovate tier
  { firm: 'apex', account_size: 50000,  eval_cost: 35,  is_monthly: false, activation_fee: 160 },
  { firm: 'apex', account_size: 100000, eval_cost: 40,  is_monthly: false, activation_fee: 240 },
  // Tradeify — one-time, no activation
  { firm: 'tradeify', account_size: 50000,  eval_cost: 99,  is_monthly: false, activation_fee: 0 },
  { firm: 'tradeify', account_size: 100000, eval_cost: 199, is_monthly: false, activation_fee: 0 },
  // MFFU Core — monthly subscription, no activation
  { firm: 'mffu', account_size: 50000,  eval_cost: 77,  is_monthly: true,  activation_fee: 0 },
  // Bulenox — monthly + activation
  { firm: 'bulenox', account_size: 50000,  eval_cost: 175, is_monthly: true, activation_fee: 148 },
  { firm: 'bulenox', account_size: 100000, eval_cost: 275, is_monthly: true, activation_fee: 248 },
  // LucidFlex — one-time, no activation
  { firm: 'lucid', account_size: 50000,  eval_cost: 130, promo_eval_cost: 65,  is_monthly: false, activation_fee: 0 },
  { firm: 'lucid', account_size: 100000, eval_cost: 225, promo_eval_cost: 158, is_monthly: false, activation_fee: 0 },
  // BluSky Premium — monthly, no activation
  { firm: 'blusky', account_size: 50000,  eval_cost: 160, promo_eval_cost: 80, is_monthly: true, activation_fee: 0 },
  { firm: 'blusky', account_size: 100000, eval_cost: 260, is_monthly: true, activation_fee: 0 },
  // Goat Funded Futures — promo one-time
  { firm: 'goat', account_size: 50000,  eval_cost: 59,  is_monthly: false, activation_fee: 0 },
  { firm: 'goat', account_size: 100000, eval_cost: 119, is_monthly: false, activation_fee: 0 },
  // Trade Day EOD — monthly (SAVE30 promo)
  { firm: 'tradeday', account_size: 50000,  eval_cost: 122.50, is_monthly: true, activation_fee: 0 },
  { firm: 'tradeday', account_size: 100000, eval_cost: 175,    is_monthly: true, activation_fee: 0 },
  // Blue Guardian — one-time
  { firm: 'blueguardian', account_size: 50000,  eval_cost: 55, is_monthly: false, activation_fee: 0 },
  { firm: 'blueguardian', account_size: 100000, eval_cost: 85, is_monthly: false, activation_fee: 0 },
];

// GET /api/scaling/burn — current monthly burn from active subscription accounts.
// Only counts accounts that are still in eval/pa_pending phases (subscription active).
// Funded accounts on monthly firms keep paying? Per docs: "no monthly fees after
// funded" for tradeify/mffu/bulenox/lucid — so funded accts contribute $0 burn.
router.get('/api/scaling/burn', async (c) => {
  const accounts = await sql`
    SELECT firm, account_size, status, COUNT(*) AS cnt
    FROM prop_farm_accounts
    WHERE id NOT IN (1, 2)
      AND status IN ('eval', 'eval_passed', 'pa_pending')
    GROUP BY firm, account_size, status
    ORDER BY firm, account_size
  `;

  const breakdown: Array<{ firm: string; account_size: number; count: number; monthly_cost: number }> = [];
  let totalBurn = 0;
  for (const row of accounts as any[]) {
    const matrix = FIRM_COST_MATRIX.find(
      (m) => m.firm === row.firm && m.account_size === Number(row.account_size),
    );
    if (!matrix || !matrix.is_monthly) continue;
    const cnt = Number(row.cnt);
    const monthly = matrix.eval_cost * cnt;
    totalBurn += monthly;
    breakdown.push({
      firm: row.firm,
      account_size: Number(row.account_size),
      count: cnt,
      monthly_cost: monthly,
    });
  }

  return c.json({
    monthly_burn: Number(totalBurn.toFixed(2)),
    breakdown,
    note: 'Sums monthly subscription fees for accounts still in eval/eval_passed/pa_pending. Funded accounts no longer pay subscription on most firms.',
  });
});

// GET /api/scaling/runrate — 60-day rolling payout average, projected monthly.

router.get('/api/scaling/runrate', async (c) => {
  const result = await sql`
    SELECT
      COALESCE(SUM(amount), 0) AS total_60d,
      COUNT(*) AS payout_count,
      COUNT(DISTINCT account_id) AS distinct_accounts
    FROM prop_farm_payouts
    WHERE payout_date >= CURRENT_DATE - INTERVAL '60 days'
  `;
  const total60d = Number((result as any[])[0].total_60d);
  const monthlyRunRate = total60d / 2;

  return c.json({
    window_days: 60,
    total_60d: total60d,
    monthly_run_rate: Number(monthlyRunRate.toFixed(2)),
    payout_count: Number((result as any[])[0].payout_count),
    distinct_accounts: Number((result as any[])[0].distinct_accounts),
  });
});

// GET /api/scaling/cashflow — net = runrate - burn.

router.get('/api/scaling/cashflow', async (c) => {
  const [burnRes, rateRes] = await Promise.all([
    sql`
      SELECT firm, account_size, status, COUNT(*) AS cnt
      FROM prop_farm_accounts
      WHERE id NOT IN (1, 2)
        AND status IN ('eval', 'eval_passed', 'pa_pending')
      GROUP BY firm, account_size, status
    `,
    sql`
      SELECT COALESCE(SUM(amount), 0) AS total_60d
      FROM prop_farm_payouts
      WHERE payout_date >= CURRENT_DATE - INTERVAL '60 days'
    `,
  ]);

  let totalBurn = 0;
  for (const row of burnRes as any[]) {
    const matrix = FIRM_COST_MATRIX.find(
      (m) => m.firm === row.firm && m.account_size === Number(row.account_size),
    );
    if (matrix && matrix.is_monthly) {
      totalBurn += matrix.eval_cost * Number(row.cnt);
    }
  }

  const monthlyRunRate = Number((rateRes as any[])[0].total_60d) / 2;
  const netMonthly = monthlyRunRate - totalBurn;

  return c.json({
    monthly_burn: Number(totalBurn.toFixed(2)),
    monthly_run_rate: Number(monthlyRunRate.toFixed(2)),
    net_monthly_cashflow: Number(netMonthly.toFixed(2)),
    months_to_breakeven: monthlyRunRate > 0
      ? Number((totalBurn / monthlyRunRate).toFixed(2))
      : null,
  });
});

// GET /api/scaling/scenarios — cost-to-funded matrix per firm × account size.
// Joins firm cost matrix with avg eval days from winner_firm_scores (where data exists).

router.get('/api/scaling/scenarios', async (c) => {
  const promo = c.req.query('promo') === '1';

  // Pull avg_eval_days per (firm, size) for high-quality candidates only (eval_score>=80).
  // Drives the monthly-firm cost-to-funded math.
  const dayRows = await sql`
    SELECT firm, account_size,
           ROUND(AVG(eval_avg_days)::numeric, 1) AS avg_days,
           COUNT(*) AS scored_count
    FROM winner_firm_scores_current
    WHERE eval_score >= 80
      AND economic_optimization_mode = 'eval'
      AND error_message IS NULL
      AND eval_avg_days IS NOT NULL
      AND eval_avg_days > 0
    GROUP BY firm, account_size
  `;
  const daysIndex = new Map<string, { avg_days: number; scored_count: number }>();
  for (const r of dayRows as any[]) {
    daysIndex.set(`${r.firm}-${Number(r.account_size)}`, {
      avg_days: Number(r.avg_days),
      scored_count: Number(r.scored_count),
    });
  }

  const scenarios = FIRM_COST_MATRIX.map((row) => {
    const key = `${row.firm}-${row.account_size}`;
    const dayInfo = daysIndex.get(key);
    // Apex isn't scored against winner_firm_scores (it's the discovery target)
    // — fall back to a 14-day estimate.
    const avgDays = dayInfo?.avg_days ?? (row.firm === 'apex' ? 14 : 14);
    const evalCost = promo && row.promo_eval_cost ? row.promo_eval_cost : row.eval_cost;
    const months = row.is_monthly ? Math.max(1, Math.ceil(avgDays / 30)) : 1;
    const totalCost = row.is_monthly
      ? evalCost * months + row.activation_fee
      : evalCost + row.activation_fee;

    return {
      firm: row.firm,
      account_size: row.account_size,
      eval_cost: evalCost,
      eval_cost_list: row.eval_cost,
      promo_eval_cost: row.promo_eval_cost ?? null,
      is_monthly: row.is_monthly,
      activation_fee: row.activation_fee,
      avg_eval_days: avgDays,
      avg_days_source: dayInfo ? 'winner_firm_scores' : 'estimate',
      scored_count: dayInfo?.scored_count ?? 0,
      months_to_funded: months,
      cost_to_funded: Number(totalCost.toFixed(2)),
    };
  });

  return c.json({
    scenarios,
    promo,
    ranking_contract: {
      status: 'legacy_scenario_analytics_only',
      recommendation_allowed: false,
      canonical_url: '/api/opportunities',
      reason: 'Static cost scenarios do not implement strategy-level net-received-cash ranking.',
    },
  });
});

// GET /api/scaling/optimize?budget=N — given budget cap, recommend firm/size combo
// that minimizes time-to-funded. Greedy: sort by avg_eval_days asc, then cost-to-funded
// asc, fit within budget. Allows multiple of same firm up to firm.max_accounts.

router.get('/api/scaling/optimize', async (c) => {
  const budget = parseFloat(c.req.query('budget') ?? '500');
  if (!isFinite(budget) || budget <= 0) {
    return c.json({ error: 'budget must be a positive number' }, 400);
  }
  const promo = c.req.query('promo') === '1';

  // Same data prep as /scenarios
  const dayRows = await sql`
    SELECT firm, account_size,
           ROUND(AVG(eval_avg_days)::numeric, 1) AS avg_days
    FROM winner_firm_scores_current
    WHERE eval_score >= 80
      AND economic_optimization_mode = 'eval'
      AND error_message IS NULL
      AND eval_avg_days IS NOT NULL
      AND eval_avg_days > 0
    GROUP BY firm, account_size
  `;
  const daysIndex = new Map<string, number>();
  for (const r of dayRows as any[]) {
    daysIndex.set(`${r.firm}-${Number(r.account_size)}`, Number(r.avg_days));
  }

  const options = FIRM_COST_MATRIX.map((row) => {
    const avgDays = daysIndex.get(`${row.firm}-${row.account_size}`)
      ?? (row.firm === 'apex' ? 14 : 14);
    const evalCost = promo && row.promo_eval_cost ? row.promo_eval_cost : row.eval_cost;
    const months = row.is_monthly ? Math.max(1, Math.ceil(avgDays / 30)) : 1;
    const cost = row.is_monthly ? evalCost * months + row.activation_fee : evalCost + row.activation_fee;
    return {
      firm: row.firm,
      account_size: row.account_size,
      cost_to_funded: Number(cost.toFixed(2)),
      avg_eval_days: avgDays,
      is_monthly: row.is_monthly,
    };
  });

  // Sort by (avg_eval_days ASC, cost ASC) — fastest-to-funded wins ties broken by cheapest.
  options.sort((a, b) => {
    if (a.avg_eval_days !== b.avg_eval_days) return a.avg_eval_days - b.avg_eval_days;
    return a.cost_to_funded - b.cost_to_funded;
  });

  // Greedy selection — allow each option to be picked multiple times until budget runs out.
  // Cap each firm at 5 picks to avoid degenerate "16 Goat 50K" recommendations.
  const FIRM_PICK_CAP = 5;
  const picks: Array<{ firm: string; account_size: number; cost: number; avg_eval_days: number }> = [];
  const firmCounts = new Map<string, number>();
  let remaining = budget;

  // Multiple passes — within each pass, pick the cheapest+fastest combo that fits.
  // Continue until no option fits or all firms hit cap.
  let progress = true;
  while (progress && remaining > 0) {
    progress = false;
    for (const opt of options) {
      const firmCount = firmCounts.get(opt.firm) ?? 0;
      if (firmCount >= FIRM_PICK_CAP) continue;
      if (opt.cost_to_funded > remaining) continue;
      picks.push({
        firm: opt.firm,
        account_size: opt.account_size,
        cost: opt.cost_to_funded,
        avg_eval_days: opt.avg_eval_days,
      });
      firmCounts.set(opt.firm, firmCount + 1);
      remaining -= opt.cost_to_funded;
      progress = true;
      break;
    }
  }

  const totalCost = picks.reduce((s, p) => s + p.cost, 0);
  const avgDaysWeighted = picks.length > 0
    ? picks.reduce((s, p) => s + p.avg_eval_days, 0) / picks.length
    : 0;

  return c.json({
    budget,
    promo,
    total_allocated: Number(totalCost.toFixed(2)),
    remaining: Number(remaining.toFixed(2)),
    pick_count: picks.length,
    expected_avg_days_to_pass: Number(avgDaysWeighted.toFixed(1)),
    picks,
    ranking_contract: {
      status: 'legacy_scenario_analytics_only',
      recommendation_allowed: false,
      canonical_url: '/api/opportunities',
      reason: 'Greedy time-to-funded picks are not purchase recommendations.',
    },
    note: 'Greedy: sorted by avg_eval_days ASC then cost ASC, capped at 5 picks per firm. Apex avg_days defaults to 14 (not in winner_firm_scores).',
  });
});


export default router;
