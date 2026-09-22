/**
 * /api/live/* — live trading control surface (strategies, positions, accounts).
 *
 * Has mutations (enable/disable/PATCH/flatten/POST accounts). Bearer-auth attached.
 */

import { Hono, type Context } from 'hono';
import { sql } from '../db';
import { authMiddleware } from '../middleware/auth';
import { getTrustedOperator } from '../middleware/auth';
import {
  classifyGateCodes,
  parseAssignmentMutation,
  parseDisableMutation,
} from '../lib/live-assignment';
import {
  computeDrawdownRemaining,
  computeDrawdownConsumedPct,
  deriveConservativeSeatLimits,
} from '../lib/firm-rules';
import {
  assertRealSeatLimits,
  isWinnerUuid,
  parseEnableBody,
  parsePatchBody,
  pgCheckViolationMessage,
  resolveLandingLimit,
  validateContractSize,
  type ParseErr,
} from '../lib/live-strategy-config';
import { parseBoundedInt } from '../lib/query-params';
import { parseFastActivation } from '../lib/fast-activation-contract';
import { activatePropFarm } from '../lib/fast-activation';
import {
  fetchAccountHistory,
  fetchDailyBreakdown,
  loadBacktestMetaOnly,
  mapDailyBreakdownRow,
  mapLiveTradeRow,
} from './live-strategy-history';

const router = new Hono();
router.use('*', authMiddleware);

function configError(c: Context, result: ParseErr) {
  return c.json({ error: result.error, code: result.code }, result.status);
}

async function readJsonBody(c: Context): Promise<{ ok: true; value: unknown } | ParseErr> {
  try {
    return { ok: true, value: await c.req.json() };
  } catch {
    return { ok: false, status: 422, error: 'Invalid JSON body', code: 'invalid_type' };
  }
}

function toNumOrNull(value: unknown): number | null {
  if (value == null) return null;
  const n = Number(value);
  return Number.isFinite(n) ? n : null;
}

function parsePositiveId(raw: string, name: string): number | ParseErr {
  const id = Number(raw);
  if (!Number.isSafeInteger(id) || id <= 0) {
    return { ok: false, status: 422, error: `${name} must be a positive integer`, code: 'invalid_id' };
  }
  return id;
}

function assignmentError(c: Context, status: 401 | 409 | 422 | 503, error: string, code: string) {
  return c.json({ error, code }, status);
}

function actorRequired(c: Context) {
  const actor = getTrustedOperator(c);
  return actor ?? null;
}

/**
 * Gate authority is deliberately read from the SQL-owned taxonomy projection.
 * Keeping this lookup next to the policy consumers prevents API/dashboard
 * literals from becoming a second waiver authority.
 */
async function loadGateTaxonomy(q: typeof sql, gateCodes: string[]) {
  const uniqueCodes = [...new Set(gateCodes)];
  if (uniqueCodes.length === 0) return [] as Array<{
    gate_code: string;
    gate_class: string | null;
    ordinary_override_allowed: boolean | null;
    operator_direct_allowed?: boolean | null;
    description?: string | null;
  }>;
  return await q`
    SELECT gate_code, gate_class, ordinary_override_allowed,
           operator_direct_allowed, description
    FROM live_strategy_gate_taxonomy
    WHERE gate_code = ANY(${q.array(uniqueCodes)})
  ` as Array<{
    gate_code: string;
    gate_class: string | null;
    ordinary_override_allowed: boolean | null;
    operator_direct_allowed?: boolean | null;
    description?: string | null;
  }>;
}

type SeatFirmLimitsRow = {
  firm: string | null;
  account_size: number | null;
  apex_trail_type: string | null;
};

router.get('/api/live/status', async (c) => {
  const strategies = await sql`
    SELECT ls.*, w.strategy_type_id, w.instrument_id, w.name as winner_name,
           w.parameters, sa.name as account_name,
           i.tick_value, i.tick_size
    FROM live_strategies ls
    JOIN winners w ON w.id = ls.winner_id
    JOIN sim_accounts sa ON sa.id = ls.sim_account_id
    LEFT JOIN instruments i ON i.id = w.instrument_id
    WHERE ls.is_enabled = TRUE
  `;

  // Open-position lookup — used to compute per-strategy position_context.
  // closed_at IS NULL is the authoritative "still open" filter (live_positions).
  const openPositions = await sql`
    SELECT lp.live_strategy_id, lp.unrealized_pnl, lp.current_price, lp.avg_entry_price, lp.quantity
    FROM live_positions lp
    WHERE lp.closed_at IS NULL
  `;
  const positionMap = new Map<number, any>(
    openPositions.map((p: any) => [p.live_strategy_id, p])
  );

  // Account-health lookup — issue #240 Part A.
  // SimCT-* sim accounts are masters that copy-trade to a real prop firm PA
  // account. prop_farm_accounts.sim_account_id is the link; nt_account_snapshots
  // is keyed by the prop firm account_name (broker-truth balance pushed by the
  // RalphFillsExporter NT addon every ~60s, see PR #209).
  //
  // Strategy → SimAccount → PropFarmAccount → latest snapshot.
  // Strategies on non-SimCT sims (forward testing) get account_health=null.
  const simAccountIds = Array.from(
    new Set(strategies.map((s: any) => s.sim_account_id).filter((v: any) => v != null)),
  );
  type AccountHealth = {
    sim_account_id: number;
    prop_farm_account_id: number;
    prop_account_name: string;
    firm: string;
    account_size: number;
    current_balance: number;
    drawdown_remaining: number | null;
    dd_consumed_pct: number | null;
    snapshot_observed_at: string;
    snapshot_age_seconds: number;
  };
  const healthMap = new Map<number, AccountHealth>();
  if (simAccountIds.length > 0) {
    // Pull every prop_farm_account bound to one of these sim accounts, plus its
    // current-account snapshot from nt_latest_account_snapshots (#1705).
    const rows = await sql`
      SELECT pfa.id            AS prop_farm_account_id,
             pfa.sim_account_id,
             pfa.account_name  AS prop_account_name,
             pfa.firm,
             pfa.account_size,
             snap.cash_value   AS current_balance,
             snap.observed_at  AS snapshot_observed_at
      FROM prop_farm_accounts pfa
      JOIN nt_latest_account_snapshots snap
        ON snap.account_name = pfa.account_name
      WHERE pfa.sim_account_id = ANY(${simAccountIds as number[]})
        AND pfa.status NOT IN ('blown', 'closed', 'inactive')
    `;
    const now = Date.now();
    for (const r of rows as any[]) {
      const observedAt = new Date(r.snapshot_observed_at);
      const ageSeconds = Math.max(0, Math.floor((now - observedAt.getTime()) / 1000));
      const accountSize = Number(r.account_size);
      const currentBalance = Number(r.current_balance);
      // Prefer the first (most recently created) prop_farm_account row per sim
      // account — keeps blown/older rows out even though the WHERE clause
      // already excludes blown. Map.set overwrite on duplicate is fine because
      // status filter narrows to active rows.
      if (!healthMap.has(r.sim_account_id)) {
        healthMap.set(r.sim_account_id, {
          sim_account_id: r.sim_account_id,
          prop_farm_account_id: r.prop_farm_account_id,
          prop_account_name: r.prop_account_name,
          firm: r.firm,
          account_size: accountSize,
          current_balance: currentBalance,
          drawdown_remaining: computeDrawdownRemaining(r.firm, accountSize, currentBalance),
          dd_consumed_pct: computeDrawdownConsumedPct(r.firm, accountSize, currentBalance),
          snapshot_observed_at: observedAt.toISOString(),
          snapshot_age_seconds: ageSeconds,
        });
      }
    }
  }

  const totalPnl = strategies.reduce((sum: number, s: any) => sum + (Number(s.total_pnl) || 0), 0);
  const dailyPnl = strategies.reduce((sum: number, s: any) => sum + (Number(s.daily_pnl) || 0), 0);
  const openPositionsCount = strategies.filter((s: any) => s.current_position !== 0).length;

  return c.json({
    active_strategies: strategies.length,
    open_positions: openPositionsCount,
    daily_pnl: dailyPnl,
    total_pnl: totalPnl,
    strategies: strategies.map((s: any) => {
      const pos = positionMap.get(s.id);
      let position_context = null;
      if (pos && s.current_position !== 0) {
        const tp_ticks = Number(s.parameters?.tp_ticks ?? 0);
        const sl_ticks = Number(s.parameters?.sl_ticks ?? 0);
        const tick_value = Number(s.tick_value ?? 0);
        const entry = Number(pos.avg_entry_price);
        const current = Number(pos.current_price ?? entry);
        const quantity = Number(pos.quantity);
        const direction: 'Long' | 'Short' = quantity > 0 ? 'Long' : 'Short';
        const tp_dollars = tp_ticks * tick_value;
        const sl_dollars = sl_ticks * tick_value;
        // pct_to_tp: dollar-progress ratio of unrealized P&L vs TP target.
        // Issue #238: was previously a per-contract price-progress ratio that
        // ignored quantity, so a 2-contract position with $38 unreal P&L and a
        // $50 TP rendered as 38% instead of the correct 76%.
        // Positive = moving toward TP, negative = moving toward SL.
        // Clamped to [-100, 100] so a stop blowout doesn't render as -847%.
        const unrealized_pnl = Number(pos.unrealized_pnl ?? 0);
        let pct_to_tp = 0;
        if (tp_dollars > 0) {
          pct_to_tp = (unrealized_pnl / tp_dollars) * 100;
          pct_to_tp = Math.max(-100, Math.min(100, pct_to_tp));
        }
        position_context = {
          unrealized_pnl,
          avg_entry_price: entry,
          current_price: current,
          tp_dollars,
          sl_dollars,
          pct_to_tp: Math.round(pct_to_tp * 10) / 10,
          direction,
        };
      }
      return {
        id: s.id,
        winner_name: s.winner_name,
        strategy_type: s.strategy_type_id,
        instrument: s.instrument_id,
        account: s.account_name,
        current_position: s.current_position,
        daily_pnl: Number(s.daily_pnl) || 0,
        total_pnl: Number(s.total_pnl) || 0,
        is_enabled: s.is_enabled,
        position_context,
        account_health: healthMap.get(s.sim_account_id) ?? null,
      };
    }),
  });
});

// GET /api/live/account-snapshot?sim_account_id=<id>
//
// Issue #240 Part A — single-account refresh endpoint. Returns the latest
// nt_account_snapshot for the prop firm PA account bound to the given sim
// account_id, plus the firm-rule drawdown math. Used by the dashboard when an
// operator wants to refresh a single row without re-polling /api/live/status.
//
// Returns 404 when the sim_account is not bound to a non-blown prop farm
// account, or when no snapshot has been pushed for that account_name yet.
// Caller renders "—" in that case — Part A scope is display only, no
// fabricated fallback to prop_farm_accounts.current_balance (the stale aggregate
// the whole issue is escaping from).
router.get('/api/live/account-snapshot', async (c) => {
  const simAccountIdRaw = c.req.query('sim_account_id');
  if (!simAccountIdRaw) {
    return c.json({ error: 'sim_account_id query param is required' }, 400);
  }
  const simAccountId = parseInt(simAccountIdRaw, 10);
  if (!Number.isFinite(simAccountId)) {
    return c.json({ error: 'sim_account_id must be an integer' }, 400);
  }

  const rows = await sql`
    SELECT pfa.id            AS prop_farm_account_id,
           pfa.sim_account_id,
           pfa.account_name  AS prop_account_name,
           pfa.firm,
           pfa.account_size,
           snap.cash_value   AS current_balance,
           snap.observed_at  AS snapshot_observed_at
    FROM prop_farm_accounts pfa
    JOIN nt_latest_account_snapshots snap
      ON snap.account_name = pfa.account_name
    WHERE pfa.sim_account_id = ${simAccountId}
      AND pfa.status NOT IN ('blown', 'closed', 'inactive')
    ORDER BY pfa.created_at DESC
    LIMIT 1
  `;

  if (rows.length === 0) {
    return c.json(
      {
        error: 'no active prop farm account with snapshot for this sim_account_id',
        sim_account_id: simAccountId,
      },
      404,
    );
  }

  const r = rows[0] as any;
  const accountSize = Number(r.account_size);
  const currentBalance = Number(r.current_balance);
  const observedAt = new Date(r.snapshot_observed_at);
  const ageSeconds = Math.max(0, Math.floor((Date.now() - observedAt.getTime()) / 1000));

  return c.json({
    sim_account_id: simAccountId,
    prop_farm_account_id: r.prop_farm_account_id,
    prop_account_name: r.prop_account_name,
    firm: r.firm,
    account_size: accountSize,
    current_balance: currentBalance,
    drawdown_remaining: computeDrawdownRemaining(r.firm, accountSize, currentBalance),
    dd_consumed_pct: computeDrawdownConsumedPct(r.firm, accountSize, currentBalance),
    snapshot_observed_at: observedAt.toISOString(),
    snapshot_age_seconds: ageSeconds,
  });
});

// GET /api/live/strategies - List all live-enabled strategies
// V4.1.9: Includes fresh_score / forward_score / recent_score for degradation tracking
router.get('/api/live/strategies', async (c) => {
  const strategies = await sql`
    SELECT ls.*, w.strategy_type_id, w.instrument_id, w.name as winner_name,
           w.parameters, w.sharpe_ratio, w.apex_potential_score, w.edge_status,
           w.fresh_score, w.fresh_score_at, w.forward_score, w.recent_score,
           w.fresh_net_profit, w.fresh_total_trades, w.fresh_win_rate,
           w.fresh_profit_factor, w.fresh_max_drawdown,
           sa.name as account_name, sa.tradovate_account_id,
           live_strategy_config_fingerprint(ls.id) AS assignment_fingerprint,
           authz.id AS authorization_id,
           authz.allowed_gate_codes AS authorization_gate_codes,
           runtime.observed_at AS runtime_loaded_at,
           runtime.configuration_fingerprint AS runtime_loaded_fingerprint,
           (runtime.state = 'loaded'
            AND runtime.observed_at > NOW() - INTERVAL '150 seconds'
            AND runtime.configuration_fingerprint = live_strategy_configuration_fingerprint(ls.id)
            AND runtime.authorization_revision = COALESCE(authz.authorization_revision, 0)) AS runtime_acknowledged
    FROM live_strategies ls
    JOIN winners w ON w.id = ls.winner_id
    JOIN sim_accounts sa ON sa.id = ls.sim_account_id
    LEFT JOIN LATERAL (
      SELECT a.id, a.allowed_gate_codes, a.authorization_revision
      FROM live_strategy_execution_authorizations a
      WHERE a.live_strategy_id = ls.id AND a.revoked_at IS NULL
        AND (a.expires_at IS NULL OR a.expires_at > NOW())
      ORDER BY a.created_at DESC LIMIT 1
    ) authz ON TRUE
    LEFT JOIN LATERAL (
      SELECT r.observed_at, r.configuration_fingerprint, r.state, r.authorization_revision
      FROM live_strategy_runtime_acknowledgements r
      WHERE r.live_strategy_id = ls.id
      ORDER BY r.observed_at DESC, r.id DESC LIMIT 1
    ) runtime ON TRUE
    ORDER BY ls.is_enabled DESC, ls.created_at DESC
  `;
  return c.json(strategies);
});

/*
 * Assignment-scoped controls (#1943).
 *
 * These handlers deliberately call the database policy functions supplied by
 * the assignment migration.  The API does not copy the winner verdict into an
 * authorization status: evidence remains evidence, while an override is an
 * attributable authorization bound to this exact assignment fingerprint.
 */
async function assignmentPreview(c: Context) {
  const parsedId = parsePositiveId(c.req.param('id') ?? '', 'id');
  if (typeof parsedId !== 'number') return configError(c, parsedId);
  try {
    const rows = await sql`
      SELECT ls.id, ls.winner_id, ls.sim_account_id, ls.is_enabled, ls.role,
             ls.execution_status, ls.updated_at, w.name AS winner_name,
             w.edge_status, sa.name AS account_name,
             live_strategy_gate_codes(ls.id) AS gate_codes,
             live_strategy_config_fingerprint(ls.id) AS fingerprint,
             live_strategy_configuration_snapshot(ls.id) AS configuration,
             live_strategy_activation_eligibility_for_values(ls.id, jsonb_build_object('is_enabled', TRUE)) AS activation_eligibility,
             authz.id AS authorization_id, authz.allowed_gate_codes,
             authz.configuration_fingerprint AS authorization_fingerprint,
             authz.expires_at AS authorization_expires_at,
             authz.revoked_at AS authorization_revoked_at,
             runtime.observed_at AS runtime_loaded_at,
             runtime.configuration_fingerprint AS runtime_loaded_fingerprint,
             (runtime.state = 'loaded' AND runtime.observed_at > NOW() - INTERVAL '150 seconds'
              AND runtime.configuration_fingerprint = live_strategy_config_fingerprint(ls.id)
              AND runtime.authorization_revision = COALESCE(authz.authorization_revision, 0)) AS runtime_acknowledged
      FROM live_strategies ls
      JOIN winners w ON w.id = ls.winner_id
      JOIN sim_accounts sa ON sa.id = ls.sim_account_id
      LEFT JOIN LATERAL (
        SELECT * FROM live_strategy_execution_authorizations a
        WHERE a.live_strategy_id = ls.id AND a.revoked_at IS NULL
          AND (a.expires_at IS NULL OR a.expires_at > NOW())
        ORDER BY a.created_at DESC LIMIT 1
      ) authz ON TRUE
      LEFT JOIN LATERAL (
        SELECT r.observed_at, r.configuration_fingerprint, r.state, r.authorization_revision
        FROM live_strategy_runtime_acknowledgements r WHERE r.live_strategy_id = ls.id
        ORDER BY r.observed_at DESC, r.id DESC LIMIT 1
      ) runtime ON TRUE
      WHERE ls.id = ${parsedId}
    `;
    if (rows.length === 0) return c.json({ error: 'assignment not found', code: 'not_found' }, 404);
    const row: any = rows[0];
    const activation = row.activation_eligibility ?? {};
    const gates = Array.isArray(activation.gate_codes) ? activation.gate_codes : [];
    const taxonomyRows = await loadGateTaxonomy(sql, gates);
    const classified = classifyGateCodes(gates, taxonomyRows);
    return c.json({
      ...row,
      // An unclassified gate is a blocker. It is never silently promoted to
      // the operator-waivable set when a migration is partial or stale.
      waivable_gate_codes: classified.waivable,
      operational_blockers: [...classified.operational, ...classified.unclassified],
      unclassified_gate_codes: classified.unclassified,
      gate_taxonomy: taxonomyRows,
      normally_eligible: Boolean(activation.normal_eligible),
      active_authorization: row.authorization_id ? {
        id: row.authorization_id,
        allowed_gate_codes: row.allowed_gate_codes ?? [],
        config_fingerprint: row.authorization_fingerprint,
        expires_at: row.authorization_expires_at,
      } : null,
      runtime: {
        loaded_at: row.runtime_loaded_at ?? null,
        loaded_fingerprint: row.runtime_loaded_fingerprint ?? null,
        acknowledged: Boolean(row.runtime_acknowledged),
      },
    });
  } catch (err) {
    // A partially rolled out API must fail closed and visibly when the policy
    // functions/tables are missing; it must never present a false "eligible".
    console.error('assignment_preview_failed', err);
    return assignmentError(c, 503, 'assignment policy is unavailable', 'policy_unavailable');
  }
}

router.get('/api/live/assignments/:id/preview', assignmentPreview);
router.get('/api/live/assignments/:id/activation-preview', assignmentPreview);

// #1986: this endpoint deliberately invokes the in-process domain operation.
// It never shells out to scripts/operator-activate.ts; Copier preflight is a
// server-owned adapter and request fields cannot select its process inputs.
router.post('/api/live/prop-farm-activations', async (c) => {
  const actor = actorRequired(c);
  if (!actor) return assignmentError(c, 401, 'verified Cloudflare Access identity required', 'operator_identity_required');
  const rawBody = await readJsonBody(c);
  if (!rawBody.ok) return configError(c, rawBody);
  const parsed = parseFastActivation(rawBody.value);
  if (!parsed.ok) return assignmentError(c, 422, parsed.error, parsed.code);
  const result = await activatePropFarm(parsed.value, actor.subject, sql);
  const status = result.outcome === 'invalid' ? 422
    : result.outcome === 'conflict' ? 409
      : result.outcome === 'blocked' ? 422 : 200;
  return c.json(result, status);
});

router.post('/api/live/assignments', async (c) => {
  const actor = actorRequired(c);
  if (!actor) return assignmentError(c, 401, 'verified Cloudflare Access identity required', 'operator_identity_required');
  const rawBody = await readJsonBody(c);
  if (!rawBody.ok) return configError(c, rawBody);
  const body = rawBody.value as Record<string, unknown>;
  const winnerId = typeof body.winner_id === 'string' ? body.winner_id : '';
  if (!isWinnerUuid(winnerId)) {
    return assignmentError(c, 422, 'winner_id must be a uuid', 'invalid_winner_id');
  }
  const config = parseEnableBody(body);
  if (!config.ok) return configError(c, config);
  try {
    const rows = await sql.begin(async (tx) => {
      const q = tx as unknown as typeof sql;
      const winner = await q`SELECT instrument_id FROM winners WHERE id = ${winnerId} FOR SHARE`;
      if (winner.length === 0) throw Object.assign(new Error('winner not found'), { code: 'not_found' });
      const account = await q`SELECT id FROM sim_accounts WHERE id = ${config.value.sim_account_id} AND is_active = TRUE FOR SHARE`;
      if (account.length === 0) throw Object.assign(new Error('account not found or inactive'), { code: 'account_unavailable' });
      const conflict = await q`
        SELECT id FROM live_strategies
        WHERE winner_id = ${winnerId} AND sim_account_id = ${config.value.sim_account_id}
        FOR UPDATE
      `;
      if (conflict.length > 0) {
        throw Object.assign(new Error('assignment already exists'), { code: 'assignment_exists' });
      }
      const created = await q`
        INSERT INTO live_strategies
          (winner_id, sim_account_id, is_enabled, contract_size, max_positions,
           daily_loss_limit, max_drawdown)
        VALUES (${winnerId}, ${config.value.sim_account_id}, FALSE,
                ${config.value.contract_size}, ${config.value.max_positions},
                ${config.value.daily_loss_limit}, ${config.value.max_drawdown})
        RETURNING *
      `;
      await q`
        INSERT INTO live_strategy_operator_events
          (live_strategy_id, action, actor, reason, payload)
        VALUES (${created[0].id}, 'create_disabled', ${actor.subject},
                'Saved disabled assignment', ${q.json({ winner_id: winnerId, sim_account_id: config.value.sim_account_id })})
      `;
      return created;
    });
    return c.json(rows[0], 201);
  } catch (err: any) {
    if (err?.code === 'not_found') return c.json({ error: err.message, code: err.code }, 404);
    if (err?.code === 'account_unavailable') return c.json({ error: err.message, code: err.code }, 409);
    if (err?.code === 'assignment_exists') return c.json({ error: err.message, code: err.code }, 409);
    if (String(err?.code) === '23505') return assignmentError(c, 409, 'assignment already exists', 'assignment_exists');
    const message = pgCheckViolationMessage(err);
    if (message) return c.json({ error: message, code: 'check_violation' }, 422);
    console.error('assignment_create_failed', err);
    return assignmentError(c, 503, 'assignment policy is unavailable', 'policy_unavailable');
  }
});

async function activateAssignment(c: Context) {
  const parsedId = parsePositiveId(c.req.param('id') ?? '', 'id');
  if (typeof parsedId !== 'number') return configError(c, parsedId);
  const rawBody = await readJsonBody(c);
  if (!rawBody.ok) return configError(c, rawBody);
  const parsed = parseAssignmentMutation(rawBody.value);
  if (!parsed.ok) return configError(c, parsed);
  const mutation = parsed.value;
  const actor = actorRequired(c);
  if (!actor) {
    return assignmentError(c, 401, 'verified Cloudflare Access identity required', 'operator_identity_required');
  }
  try {
    const result = await sql.begin(async (tx) => {
      const q = tx as unknown as typeof sql;
      const priorEvent = await q`
        SELECT live_strategy_id, action, actor, reason, payload
        FROM live_strategy_operator_events
        WHERE request_key = ${mutation.idempotency_key}
        FOR UPDATE
      `;
      if (priorEvent.length > 0) {
        const expectedAction = mutation.mode === 'override' ? 'activate_override' : 'activate_normal';
        const priorPayload = priorEvent[0].payload ?? {};
        const same = Number(priorEvent[0].live_strategy_id) === parsedId
          && priorEvent[0].action === expectedAction
          && priorEvent[0].actor === actor.subject
          && priorEvent[0].reason === (mutation.reason ?? 'Normal eligibility activation')
          && JSON.stringify([...(priorPayload.gate_codes ?? [])].sort()) === JSON.stringify([...mutation.gate_codes].sort());
        if (!same) throw Object.assign(new Error('idempotency key was already used with another request'), { code: 'idempotency_conflict' });
        const replayRows = await q`SELECT * FROM live_strategies WHERE id = ${parsedId}`;
        return { replay: true, response: { ...replayRows[0], mode: mutation.mode } };
      }
      const prior = await q`
        SELECT id, live_strategy_id, idempotency_key, configuration_fingerprint,
               actor, reason, allowed_gate_codes
        FROM live_strategy_execution_authorizations
        WHERE idempotency_key = ${mutation.idempotency_key}
        FOR UPDATE
      `;
      if (prior.length > 0) {
        const same = prior[0].live_strategy_id === parsedId
          && prior[0].actor === actor?.subject
          && prior[0].reason === mutation.reason
          && JSON.stringify([...(prior[0].allowed_gate_codes ?? [])].sort()) === JSON.stringify([...mutation.gate_codes].sort());
        if (!same) throw Object.assign(new Error('idempotency key was already used with another request'), { code: 'idempotency_conflict' });
        return { replay: true, response: { id: parsedId, authorization_id: prior[0].id, mode: 'override' } };
      }

      const accountScope = await q`SELECT sim_account_id FROM live_strategies WHERE id = ${parsedId}`;
      if (accountScope.length === 0) throw Object.assign(new Error('assignment not found'), { code: 'not_found' });
      // Serialize activation decisions for one account before locking any
      // assignment row. This lock order avoids cross-assignment deadlocks and
      // prevents two disabled rows from both observing no enabled conflict.
      await q`SELECT pg_advisory_xact_lock(1944, ${accountScope[0].sim_account_id})`;

      const rows = await q`
        SELECT ls.*, w.edge_status,
               live_strategy_gate_codes(ls.id) AS gate_codes,
               live_strategy_config_fingerprint(ls.id) AS fingerprint,
               live_strategy_configuration_snapshot(ls.id) AS configuration_snapshot,
               live_strategy_activation_eligibility_for_values(ls.id, jsonb_build_object('is_enabled', TRUE)) AS activation_eligibility
        FROM live_strategies ls
        JOIN winners w ON w.id = ls.winner_id
        WHERE ls.id = ${parsedId}
        FOR UPDATE
      `;
      if (rows.length === 0) throw Object.assign(new Error('assignment not found'), { code: 'not_found' });
      const row: any = rows[0];
      if (Number(row.sim_account_id) !== Number(accountScope[0].sim_account_id)) {
        throw Object.assign(new Error('assignment account changed during activation'), { code: 'stale_state' });
      }
      if (['exec_failed', 'quarantined'].includes(String(row.execution_status))) {
        throw Object.assign(new Error(`execution status ${row.execution_status} cannot be waived`), { code: 'terminal_execution_blocked' });
      }
      const safety = await q`
        SELECT w.instrument_id,
               CASE WHEN jsonb_typeof(w.parameters->'sl_ticks') = 'number'
                    THEN (w.parameters->>'sl_ticks')::numeric ELSE NULL END AS sl_ticks,
               f.min_sl_ticks,
               ls.daily_loss_limit, ls.max_drawdown,
               EXISTS (SELECT 1 FROM prop_farm_accounts pfa
                       WHERE pfa.sim_account_id = ls.sim_account_id
                         AND pfa.status IN ('eval','eval_passed','pa_pending','pa_active','funded','payout_received')) AS has_real_account
        FROM live_strategies ls JOIN winners w ON w.id = ls.winner_id
        LEFT JOIN instrument_sl_floor f ON f.instrument_id = w.instrument_id
        WHERE ls.id = ${parsedId}
      `;
      const safetyRow: any = safety[0];
      if (!safetyRow || safetyRow.min_sl_ticks == null || safetyRow.sl_ticks == null
          || Number(safetyRow.sl_ticks) < Number(safetyRow.min_sl_ticks)) {
        throw Object.assign(new Error('stop-loss floor is missing or below the instrument safety floor'), { code: 'stop_floor_blocked' });
      }
      const sameInstrument = await q`
        SELECT ls.id FROM live_strategies ls JOIN winners w ON w.id = ls.winner_id
        WHERE ls.sim_account_id = ${row.sim_account_id} AND ls.is_enabled = TRUE
          AND w.instrument_id = ${safetyRow.instrument_id} AND ls.id <> ${parsedId}
        FOR UPDATE
      `;
      if (sameInstrument.length > 0) throw Object.assign(new Error('another enabled assignment already trades this instrument on the account'), { code: 'instrument_conflict' });
      if (safetyRow.has_real_account && (safetyRow.daily_loss_limit == null || Number(safetyRow.daily_loss_limit) <= 0
          || safetyRow.max_drawdown == null || Number(safetyRow.max_drawdown) <= 0)) {
        throw Object.assign(new Error('real account assignments require positive daily_loss_limit and max_drawdown'), { code: 'risk_limits_blocked' });
      }
      if (mutation.expected_updated_at && new Date(row.updated_at).getTime() !== Date.parse(mutation.expected_updated_at)) {
        throw Object.assign(new Error('assignment changed since preview'), { code: 'stale_state' });
      }
      if (mutation.preview_fingerprint && mutation.preview_fingerprint !== row.fingerprint) {
        throw Object.assign(new Error('assignment configuration changed since preview'), { code: 'stale_state' });
      }
      const currentGates = Array.isArray(row.gate_codes) ? row.gate_codes : [];
      const activation = row.activation_eligibility ?? {};
      const prospectiveGates = Array.isArray(activation.gate_codes) ? activation.gate_codes : currentGates;
      const taxonomyRows = await loadGateTaxonomy(q, prospectiveGates);
      const classified = classifyGateCodes(prospectiveGates, taxonomyRows);
      if (classified.unclassified.length > 0) {
        throw Object.assign(
          new Error(`unclassified gate blocks activation: ${classified.unclassified.join(', ')}`),
          { code: 'unclassified_gate' },
        );
      }
      const waivableGates = classified.waivable;
      if (mutation.mode === 'normal' && !activation.normal_eligible) {
        throw Object.assign(new Error('assignment is not eligible for normal activation'), { code: 'eligibility_blocked' });
      }
      if (mutation.mode === 'override') {
        const omitted = waivableGates.filter((gate: string) => !mutation.gate_codes.includes(gate));
        if (omitted.length > 0) {
          throw Object.assign(new Error(`override must explicitly authorize current gates: ${omitted.join(', ')}`), { code: 'gate_confirmation_required' });
        }
        const extra = mutation.gate_codes.filter((gate: string) => !waivableGates.includes(gate));
        if (extra.length > 0) {
          throw Object.assign(new Error(`override contains gates that are not currently failing: ${extra.join(', ')}`), { code: 'gate_confirmation_mismatch' });
        }
      }

      let authorizationId: string | null = null;
      if (mutation.mode === 'override') {
        // A later explicit approval supersedes the prior grant for this exact
        // assignment. Keep the old row for audit, but ensure the executor sees
        // at most one active authorization.
        await q`
          UPDATE live_strategy_execution_authorizations
          SET revoked_at = NOW(), revoked_by = ${actor!.subject},
              revoked_reason = 'superseded by a newer activation'
          WHERE live_strategy_id = ${parsedId} AND revoked_at IS NULL
        `;
        const grants = await q`
          INSERT INTO live_strategy_execution_authorizations
            (live_strategy_id, authorization_revision, idempotency_key, winner_id,
             sim_account_id, allowed_gate_codes, edge_status_snapshot,
             execution_status_snapshot, evidence_snapshot, configuration_snapshot,
             configuration_fingerprint, actor, reason, expires_at)
          VALUES (${parsedId},
                  COALESCE((SELECT max(authorization_revision) + 1
                            FROM live_strategy_execution_authorizations
                            WHERE live_strategy_id = ${parsedId}), 1),
                  ${mutation.idempotency_key}, ${row.winner_id}, ${row.sim_account_id},
                  ${q.array(mutation.gate_codes)}, ${row.edge_status}, ${row.execution_status},
                  ${q.json({ gate_codes: waivableGates })}, ${q.json(row.configuration_snapshot)},
                  ${row.fingerprint}, ${actor!.subject}, ${mutation.reason}, ${mutation.expires_at})
          RETURNING id
        `;
        authorizationId = grants[0].id;
      }
      const updated = await q`
        UPDATE live_strategies SET is_enabled = TRUE, updated_at = NOW()
        WHERE id = ${parsedId}
        RETURNING *
      `;
      await q`
        UPDATE winners SET live_enabled = TRUE
        WHERE id = ${updated[0].winner_id}
      `;
      const response = { ...updated[0], authorization_id: authorizationId, mode: mutation.mode };
      await q`
        INSERT INTO live_strategy_operator_events
          (live_strategy_id, authorization_id, action, actor, reason, request_key, payload)
        VALUES (${parsedId}, ${authorizationId},
                ${mutation.mode === 'override' ? 'activate_override' : 'activate_normal'},
                ${actor.subject}, ${mutation.reason ?? 'Normal eligibility activation'},
                ${mutation.idempotency_key}, ${q.json({
                  mode: mutation.mode,
                  gate_codes: mutation.gate_codes,
                  configuration_fingerprint: row.fingerprint,
                })})
      `;
      return { replay: false, response };
    });
    return c.json(result.response, result.replay ? 200 : 200);
  } catch (err: any) {
    if (err?.code === 'not_found') return c.json({ error: err.message, code: err.code }, 404);
    if (err?.code === 'stale_state' || err?.code === 'idempotency_conflict') return assignmentError(c, 409, err.message, err.code);
    if (err?.code === 'instrument_conflict') return assignmentError(c, 409, err.message, err.code);
    if (String(err?.code) === '23505') return assignmentError(c, 409, 'idempotency key was already used', 'idempotency_conflict');
    if (err?.code === 'eligibility_blocked' || err?.code === 'gate_confirmation_required' || err?.code === 'gate_confirmation_mismatch' || err?.code === 'unsupported_gate' || err?.code === 'unclassified_gate'
        || err?.code === 'terminal_execution_blocked' || err?.code === 'stop_floor_blocked'
        || err?.code === 'risk_limits_blocked') return assignmentError(c, 422, err.message, err.code);
    const message = pgCheckViolationMessage(err);
    if (message) return c.json({ error: message, code: 'check_violation' }, 422);
    console.error('assignment_activate_failed', err);
    return assignmentError(c, 503, 'assignment policy is unavailable', 'policy_unavailable');
  }
}

router.post('/api/live/assignments/:id/activate', activateAssignment);
router.post('/api/live/strategies/:id/activate', activateAssignment);

router.post('/api/live/assignments/:id/disable', async (c) => {
  const actor = actorRequired(c);
  if (!actor) return assignmentError(c, 401, 'verified Cloudflare Access identity required', 'operator_identity_required');
  const parsedId = parsePositiveId(c.req.param('id') ?? '', 'id');
  if (typeof parsedId !== 'number') return configError(c, parsedId);
  const rawBody = await readJsonBody(c);
  if (!rawBody.ok) return configError(c, rawBody);
  const parsed = parseDisableMutation(rawBody.value);
  if (!parsed.ok) return configError(c, parsed);
  try {
    const result = await sql.begin(async (tx) => {
      const q = tx as unknown as typeof sql;
      const rows = await q`SELECT winner_id, updated_at,
          EXISTS (SELECT 1 FROM live_positions p WHERE p.live_strategy_id = live_strategies.id AND p.closed_at IS NULL) AS has_open_position,
          EXISTS (SELECT 1 FROM live_orders o WHERE o.live_strategy_id = live_strategies.id
                  AND o.status IN ('Sent','Pending','PartiallyFilled','Unknown','Uncertain')) AS has_pending_order
        FROM live_strategies WHERE id = ${parsedId} FOR UPDATE`;
      if (rows.length === 0) throw Object.assign(new Error('assignment not found'), { code: 'not_found' });
      if (rows[0].has_open_position || rows[0].has_pending_order) {
        throw Object.assign(new Error('cannot disable while open exposure or an in-flight entry order exists'), { code: 'open_exposure' });
      }
      if (parsed.value.expected_updated_at && new Date(rows[0].updated_at).getTime() !== Date.parse(parsed.value.expected_updated_at)) {
        throw Object.assign(new Error('assignment changed since preview'), { code: 'stale_state' });
      }
      const updated = await q`UPDATE live_strategies SET is_enabled = FALSE, updated_at = NOW() WHERE id = ${parsedId} RETURNING *`;
      await q`UPDATE winners SET live_enabled = EXISTS (SELECT 1 FROM live_strategies WHERE winner_id = ${updated[0].winner_id} AND is_enabled = TRUE) WHERE id = ${updated[0].winner_id}`;
      await q`INSERT INTO live_strategy_operator_events
        (live_strategy_id, action, actor, reason, payload)
        VALUES (${parsedId}, 'disable', ${actor.subject},
                ${parsed.value.reason ?? 'Disabled from Strategy Management'},
                ${q.json({ expected_updated_at: parsed.value.expected_updated_at })})`;
      return updated[0];
    });
    return c.json(result);
  } catch (err: any) {
    if (err?.code === 'not_found') return c.json({ error: err.message, code: err.code }, 404);
    if (err?.code === 'stale_state') return assignmentError(c, 409, err.message, err.code);
    if (err?.code === 'open_exposure') return assignmentError(c, 409, err.message, err.code);
    const message = pgCheckViolationMessage(err);
    if (message) return c.json({ error: message, code: 'check_violation' }, 409);
    throw err;
  }
});

async function revokeAssignmentAuthorization(c: Context) {
  const parsedId = parsePositiveId(c.req.param('id') ?? '', 'id');
  if (typeof parsedId !== 'number') return configError(c, parsedId);
  const actor = actorRequired(c);
  if (!actor) return assignmentError(c, 401, 'verified Cloudflare Access identity required', 'operator_identity_required');
  const rawBody = await readJsonBody(c);
  if (!rawBody.ok) return configError(c, rawBody);
  const body = rawBody.value as any;
  if (typeof body.reason !== 'string' || body.reason.trim().length === 0) return assignmentError(c, 422, 'reason is required', 'invalid_reason');
  const expectedUpdatedAt = typeof body.expected_updated_at === 'string' ? body.expected_updated_at : '';
  if (!expectedUpdatedAt || Number.isNaN(Date.parse(expectedUpdatedAt))) {
    return assignmentError(c, 422, 'expected_updated_at must be an ISO timestamp', 'invalid_expected_updated_at');
  }
  const idempotencyKey = typeof body.idempotency_key === 'string' && body.idempotency_key.length > 0 ? body.idempotency_key : '';
  if (!idempotencyKey) return assignmentError(c, 422, 'idempotency_key is required', 'missing_idempotency_key');
  try {
    const response = await sql.begin(async (tx) => {
      const q = tx as unknown as typeof sql;
      const prior = await q`
        SELECT live_strategy_id, authorization_id, action, actor, reason
        FROM live_strategy_operator_events
        WHERE request_key = ${idempotencyKey} FOR UPDATE
      `;
      if (prior.length > 0) {
        const same = Number(prior[0].live_strategy_id) === parsedId
          && prior[0].action === 'revoke'
          && prior[0].authorization_id != null
          && prior[0].actor === actor.subject && prior[0].reason === body.reason;
        if (!same) throw Object.assign(new Error('idempotency key was already used with another request'), { code: 'idempotency_conflict' });
        const replay = await q`SELECT * FROM live_strategy_execution_authorizations WHERE id = ${prior[0].authorization_id}`;
        return replay[0];
      }
      const assignment = await q`SELECT updated_at FROM live_strategies WHERE id = ${parsedId} FOR UPDATE`;
      if (assignment.length === 0) throw Object.assign(new Error('assignment not found'), { code: 'not_found' });
      if (new Date(assignment[0].updated_at).getTime() !== Date.parse(expectedUpdatedAt)) {
        throw Object.assign(new Error('assignment changed since history was loaded'), { code: 'stale_state' });
      }
      const row = await q`
        SELECT a.id, a.live_strategy_id FROM live_strategy_execution_authorizations a
        WHERE a.live_strategy_id = ${parsedId} AND a.revoked_at IS NULL
        ORDER BY a.created_at DESC LIMIT 1 FOR UPDATE
      `;
      if (row.length === 0) throw Object.assign(new Error('active authorization not found'), { code: 'not_found' });
      const revoked = await q`
        UPDATE live_strategy_execution_authorizations
        SET revoked_at = NOW(), revoked_by = ${actor.subject}, revoked_reason = ${body.reason}
        WHERE id = ${row[0].id} RETURNING *
      `;
      await q`INSERT INTO live_strategy_operator_events
        (live_strategy_id, authorization_id, action, actor, reason, request_key, payload)
        VALUES (${parsedId}, ${row[0].id}, 'revoke', ${actor.subject}, ${body.reason},
                ${idempotencyKey}, ${q.json({ authorization_id: row[0].id })})`;
      return revoked[0];
    });
    return c.json(response);
  } catch (err: any) {
    if (err?.code === 'not_found') return c.json({ error: err.message, code: err.code }, 404);
    if (err?.code === 'stale_state') return assignmentError(c, 409, err.message, err.code);
    if (err?.code === 'idempotency_conflict') return assignmentError(c, 409, err.message, err.code);
    if (String(err?.code) === '23505') return assignmentError(c, 409, 'idempotency key was already used', 'idempotency_conflict');
    throw err;
  }
}

router.post('/api/live/assignments/:id/revoke', revokeAssignmentAuthorization);
router.post('/api/live/assignments/:id/authorization/revoke', revokeAssignmentAuthorization);

async function assignmentAuthorizationHistory(c: Context) {
  const parsedId = parsePositiveId(c.req.param('id') ?? '', 'id');
  if (typeof parsedId !== 'number') return configError(c, parsedId);
  const [authorizations, events] = await Promise.all([
    sql`SELECT id, live_strategy_id, authorization_revision AS revision,
               actor, reason, allowed_gate_codes AS gate_codes,
               configuration_fingerprint AS config_fingerprint,
               created_at, expires_at, revoked_at, revoked_by, revoked_reason
        FROM live_strategy_execution_authorizations
        WHERE live_strategy_id = ${parsedId} ORDER BY authorization_revision ASC`,
    sql`SELECT id, authorization_id, action AS event_type, actor, reason,
               payload, created_at
        FROM live_strategy_operator_events
        WHERE live_strategy_id = ${parsedId} ORDER BY created_at ASC, id ASC`,
  ]);
  return c.json({ authorizations, events });
}

router.get('/api/live/assignments/:id/history', assignmentAuthorizationHistory);
router.get('/api/live/assignments/:id/authorization-history', assignmentAuthorizationHistory);

router.get('/api/live/assignments/:id/runtime', async (c) => {
  const parsedId = parsePositiveId(c.req.param('id') ?? '', 'id');
  if (typeof parsedId !== 'number') return configError(c, parsedId);
  const rows = await sql`
    SELECT ls.id, ls.is_enabled, ls.updated_at,
           live_strategy_config_fingerprint(ls.id) AS fingerprint,
           live_strategy_entry_eligible(ls.id) AS entry_eligible,
           runtime.observed_at AS runtime_loaded_at,
           runtime.configuration_fingerprint AS runtime_loaded_fingerprint,
           (runtime.state = 'loaded' AND runtime.observed_at > NOW() - INTERVAL '150 seconds'
            AND runtime.configuration_fingerprint = live_strategy_config_fingerprint(ls.id)
            AND runtime.authorization_revision = COALESCE(authz.authorization_revision, 0)) AS runtime_acknowledged,
           EXISTS (SELECT 1 FROM live_strategies loaded WHERE loaded.id = ls.id AND loaded.is_enabled = TRUE) AS persisted_enabled
    FROM live_strategies ls
    LEFT JOIN LATERAL (SELECT a.authorization_revision FROM live_strategy_execution_authorizations a
      WHERE a.live_strategy_id = ls.id AND a.revoked_at IS NULL AND (a.expires_at IS NULL OR a.expires_at > NOW())
      ORDER BY a.authorization_revision DESC LIMIT 1) authz ON TRUE
    LEFT JOIN LATERAL (SELECT r.observed_at, r.configuration_fingerprint, r.state, r.authorization_revision
      FROM live_strategy_runtime_acknowledgements r WHERE r.live_strategy_id = ls.id
      ORDER BY r.observed_at DESC, r.id DESC LIMIT 1) runtime ON TRUE
    WHERE ls.id = ${parsedId}
  `;
  if (rows.length === 0) return c.json({ error: 'assignment not found', code: 'not_found' }, 404);
  return c.json(rows[0]);
});

// Strategy-id aliases keep the API discoverable to clients that already use
// the legacy resource name.  The assignment routes above remain canonical.
router.get('/api/live/strategies/:id/activation-preview', assignmentPreview);
router.post('/api/live/strategies/:id/authorization/revoke', revokeAssignmentAuthorization);
router.post('/api/live/strategies/:id/revoke', revokeAssignmentAuthorization);
router.get('/api/live/strategies/:id/authorization-history', assignmentAuthorizationHistory);
// /strategies/:id/history belongs to the paginated trade-history router.
// Registering an authorization alias here shadows it in the mounted API.
router.get('/api/live/strategies/:id/runtime', async (c) => {
  const parsedId = parsePositiveId(c.req.param('id') ?? '', 'id');
  if (typeof parsedId !== 'number') return configError(c, parsedId);
  const rows = await sql`
    SELECT ls.id, ls.is_enabled, ls.updated_at,
           live_strategy_config_fingerprint(ls.id) AS fingerprint,
           live_strategy_entry_eligible(ls.id) AS entry_eligible,
           runtime.observed_at AS runtime_loaded_at,
           runtime.configuration_fingerprint AS runtime_loaded_fingerprint,
           (runtime.state = 'loaded' AND runtime.observed_at > NOW() - INTERVAL '150 seconds'
            AND runtime.configuration_fingerprint = live_strategy_config_fingerprint(ls.id)
            AND runtime.authorization_revision = COALESCE(authz.authorization_revision, 0)) AS runtime_acknowledged,
           EXISTS (SELECT 1 FROM live_strategies loaded WHERE loaded.id = ls.id AND loaded.is_enabled = TRUE) AS persisted_enabled
    FROM live_strategies ls
    LEFT JOIN LATERAL (SELECT a.authorization_revision FROM live_strategy_execution_authorizations a
      WHERE a.live_strategy_id = ls.id AND a.revoked_at IS NULL AND (a.expires_at IS NULL OR a.expires_at > NOW())
      ORDER BY a.authorization_revision DESC LIMIT 1) authz ON TRUE
    LEFT JOIN LATERAL (SELECT r.observed_at, r.configuration_fingerprint, r.state, r.authorization_revision
      FROM live_strategy_runtime_acknowledgements r WHERE r.live_strategy_id = ls.id
      ORDER BY r.observed_at DESC, r.id DESC LIMIT 1) runtime ON TRUE
    WHERE ls.id = ${parsedId}
  `;
  if (rows.length === 0) return c.json({ error: 'assignment not found', code: 'not_found' }, 404);
  return c.json(rows[0]);
});

// GET /api/live/strategies/:winnerId/score-history - Score trajectory over time
// V4.1.9: Returns history of fresh/forward/recent scores for trajectory analysis
router.get('/api/live/winners/:winnerId/score-history', async (c) => {
  const winnerId = c.req.param('winnerId');
  const history = await sql`
    SELECT computed_at, fresh_score, forward_score, recent_score,
           net_profit, total_trades, win_rate, profit_factor, max_drawdown,
           data_start, data_end, data_days, trigger_type
    FROM winner_score_history
    WHERE winner_id = ${winnerId}
    ORDER BY computed_at ASC
    LIMIT 100
  `;
  return c.json(history);
});

// V4.0.4: Instruments that have tradeable mini equivalents (10:1 ratio)
router.post('/api/live/strategies/:winnerId/enable', async (c) => {
  const winnerId = c.req.param('winnerId');
  const rawBody = await readJsonBody(c);
  if (!rawBody.ok) return configError(c, rawBody);

  const parsed = parseEnableBody(rawBody.value);
  if (!parsed.ok) return configError(c, parsed);

  if (!isWinnerUuid(winnerId)) {
    return c.json({ error: 'winnerId must be a uuid', code: 'invalid_winner_id' }, 400);
  }

  const {
    sim_account_id,
    contract_size,
    max_positions,
    hasDailyLossLimit: bodyHasDailyLossLimit,
    hasMaxDrawdown: bodyHasMaxDrawdown,
  } = parsed.value;

  // Check for instrument conflict
  const winner = await sql`SELECT instrument_id FROM winners WHERE id = ${winnerId}`;
  if (!winner.length) {
    return c.json({ error: 'Winner not found' }, 404);
  }

  const instrumentId = winner[0].instrument_id as string;

  // Issue #653 — per-instrument minimum stop-loss floor (fail-closed). This route
  // enables a winner onto a (sim/live) seat directly, bypassing refresh_bench. A
  // sub-floor stop on a fast instrument gets rejected by the broker as
  // stop-through-market, leaving a naked position (#574), so block it here too.
  // Fail-CLOSED: missing floor (instrument absent / pess NULL), a non-number sl_ticks,
  // or sl_ticks < floor all refuse the enable. The CASE guards the numeric cast.
  const floorRows = await sql<{ sl_ticks: number | null; floor: number | null }[]>`
    SELECT (CASE WHEN jsonb_typeof(w.parameters->'sl_ticks') = 'number'
                 THEN (w.parameters->>'sl_ticks')::numeric ELSE NULL END) AS sl_ticks,
           f.min_sl_ticks AS floor
    FROM winners w
    LEFT JOIN instrument_sl_floor f ON f.instrument_id = w.instrument_id
    WHERE w.id = ${winnerId}
  `;
  const slTicks = floorRows[0]?.sl_ticks == null ? null : Number(floorRows[0].sl_ticks);
  const slFloor = floorRows[0]?.floor == null ? null : Number(floorRows[0].floor);
  if (slFloor === null || slTicks === null || slTicks < slFloor) {
    const reason = slFloor === null ? 'unknown floor' : slTicks === null ? 'unknown sl_ticks' : 'below floor';
    return c.json({
      error: `Refused (#653): ${instrumentId} stop-loss ${slTicks ?? 'NULL'} ticks is sub-floor (${reason}; instrument floor ${slFloor ?? 'UNKNOWN'} ticks). A sub-floor stop risks broker stop-through-market rejection -> naked position. Re-parametrize the stop to >= the floor.`,
    }, 422);
  }

  const sized = validateContractSize(instrumentId, contract_size);
  if (!sized.ok) return configError(c, sized);

  const conflict = await sql`
    SELECT ls.id, w.name as winner_name
    FROM live_strategies ls
    JOIN winners w ON w.id = ls.winner_id
    WHERE ls.sim_account_id = ${sim_account_id}
      AND ls.is_enabled = TRUE
      AND w.instrument_id = ${instrumentId}
  `;

  if (conflict.length > 0) {
    return c.json({
      error: `Conflict: ${conflict[0].winner_name} is already trading ${instrumentId} on this account`,
      code: 'instrument_conflict',
    }, 409);
  }

  let resolvedDailyLossLimit = bodyHasDailyLossLimit ? parsed.value.daily_loss_limit : null;
  let resolvedMaxDrawdown = bodyHasMaxDrawdown ? parsed.value.max_drawdown : null;

  // Always load non-terminal followers: omit-path derives conservative limits
  // (#565/#839); the same row set is the #1226 real-seat discriminant.
  const followerRows = await sql<SeatFirmLimitsRow[]>`
    SELECT lower(firm) AS firm, account_size, apex_trail_type
    FROM prop_farm_accounts
    WHERE sim_account_id = ${sim_account_id}
      AND status IN ('eval','eval_passed','pa_pending','pa_active','funded','payout_received')
    ORDER BY (status NOT IN ('eval','blown','closed')) DESC,
             (status = 'eval') DESC,
             id DESC
  `;
  const isRealSeat = followerRows.length > 0;

  if (!bodyHasDailyLossLimit || !bodyHasMaxDrawdown) {
    // #839 (H6) — per-follower risk enforcement. A sim master can fan out
    // (CrossTrade → NT Copier) to MULTIPLE funded followers; the pre-#839 path
    // derived limits from a SINGLE funded-first row (LIMIT 1), so a second,
    // tighter follower was invisible to the breaker. We now read EVERY
    // non-terminal follower on this master (the SAME status set the runtime
    // real-balance breaker uses in executor.py's real_bal LATERAL — funded/eval
    // tiers, excluding terminal blown/closed) and derive the MOST CONSERVATIVE
    // (tightest) limit across all of them. This can only ever TIGHTEN the seat
    // vs. the old single-row choice (fail-closed); a single-follower master is
    // byte-identical to the prior behavior. Firm is lowercased to match the
    // engine convention (#565 review / Forge C2 + M11).
    const followers = followerRows.map((r) => ({
      firm: r.firm,
      accountSize: r.account_size,
      apexTrailType: r.apex_trail_type,
    }));
    const derivedLimits = deriveConservativeSeatLimits(followers);

    if (!bodyHasDailyLossLimit) {
      resolvedDailyLossLimit = derivedLimits.dailyLossLimit;
    }
    if (!bodyHasMaxDrawdown) {
      resolvedMaxDrawdown = derivedLimits.maxDrawdown;
    }

    // #565/#839 review (silent-failure H2): never let a derivation dead-end pass
    // silently. Alarm-grade greppable tokens — PostMarketCheck / Gate 9b are
    // the standing backstops, this is the at-enable signal.
    if (followers.length === 0) {
      console.error('🚨 seat_enable_no_prop_farm_account', {
        winnerId, sim_account_id,
        note: 'no non-terminal PFA row for this sim — limits land NULL (paper seat semantics)',
      });
    } else {
      // #839 (H6): alarm if the CHOSEN (conservative) maxDD is null OR if ANY
      // funded follower on this master derived a NULL maxDD — that follower's
      // real-account breaker would be DISARMED even though another follower may
      // have armed the seat. The tightest limit is stored; the disarmed
      // follower still needs an operator to set its limit.
      if (!bodyHasMaxDrawdown && derivedLimits.maxDrawdown === null) {
        console.error('🚨 seat_enabled_without_max_drawdown', {
          winnerId, sim_account_id,
          followers: derivedLimits.perFollower,
          note: 'conservative derivation produced NULL maxDD across all followers — breaker disarmed',
        });
      } else if (derivedLimits.anyMaxDrawdownNull) {
        console.error('🚨 seat_follower_without_max_drawdown', {
          winnerId, sim_account_id,
          chosenMaxDrawdown: derivedLimits.maxDrawdown,
          followers: derivedLimits.perFollower,
          note: 'a funded follower on this master derived NULL maxDD — its real-account breaker is DISARMED; set a max_drawdown for that follower',
        });
      }
    }
  }

  // ON CONFLICT preserves omitted limits from the existing row (#565 M3).
  // Assert the values that will actually land, not the unused derivation.
  const existingLimits = await sql<{
    daily_loss_limit: number | string | null;
    max_drawdown: number | string | null;
    contract_size: number | string | null;
    max_positions: number | string | null;
    open_position_count: number | string;
  }[]>`
    SELECT daily_loss_limit, max_drawdown, contract_size, max_positions,
           (SELECT COUNT(*) FROM live_positions lp
            WHERE lp.live_strategy_id = live_strategies.id AND lp.closed_at IS NULL) AS open_position_count
    FROM live_strategies
    WHERE winner_id = ${winnerId} AND sim_account_id = ${sim_account_id}
  `;
  const hasExistingRow = existingLimits.length > 0;
  if (hasExistingRow) {
    const openCount = Number(existingLimits[0].open_position_count) || 0;
    if (openCount > 0) {
      const existingSize = toNumOrNull(existingLimits[0].contract_size);
      const existingMaxPos = existingLimits[0].max_positions == null
        ? null
        : Number(existingLimits[0].max_positions);
      const sizeChanging = existingSize !== contract_size;
      const posChanging = existingMaxPos !== max_positions;
      if (sizeChanging || posChanging) {
        return c.json({
          error: 'Cannot change contract_size or max_positions while a position is open',
          code: 'open_position',
        }, 409);
      }
    }
  }
  const landingDll = resolveLandingLimit({
    bodyHasField: bodyHasDailyLossLimit,
    bodyValue: parsed.value.daily_loss_limit,
    hasExistingRow,
    existingValue: hasExistingRow ? toNumOrNull(existingLimits[0].daily_loss_limit) : null,
    derivedValue: resolvedDailyLossLimit,
  });
  const landingMdd = resolveLandingLimit({
    bodyHasField: bodyHasMaxDrawdown,
    bodyValue: parsed.value.max_drawdown,
    hasExistingRow,
    existingValue: hasExistingRow ? toNumOrNull(existingLimits[0].max_drawdown) : null,
    derivedValue: resolvedMaxDrawdown,
  });

  const seatLimits = assertRealSeatLimits({
    isRealSeat,
    isEnabled: true,
    dailyLossLimit: landingDll,
    maxDrawdown: landingMdd,
  });
  if (!seatLimits.ok) return configError(c, seatLimits);

  // Create or update live_strategy.
  // #565 review (silent-failure M3): on RE-enable with limits omitted, PRESERVE
  // the existing row's operator-tuned values (e.g. a room-based tightened DLL)
  // instead of overwriting with firm-generic derivation. Explicit body values
  // still always win.
  try {
    const result = await sql.begin(async (tx) => {
      const q = tx as unknown as typeof sql;
      const rows = await q`
        INSERT INTO live_strategies (winner_id, sim_account_id, is_enabled, contract_size, max_positions, daily_loss_limit, max_drawdown)
        VALUES (${winnerId}, ${sim_account_id}, FALSE, ${contract_size}, ${max_positions}, ${resolvedDailyLossLimit}, ${resolvedMaxDrawdown})
        ON CONFLICT (winner_id, sim_account_id) DO UPDATE SET
          is_enabled = FALSE, contract_size = ${contract_size}, max_positions = ${max_positions},
          daily_loss_limit = CASE WHEN ${bodyHasDailyLossLimit} THEN ${resolvedDailyLossLimit}::numeric ELSE live_strategies.daily_loss_limit END,
          max_drawdown = CASE WHEN ${bodyHasMaxDrawdown} THEN ${resolvedMaxDrawdown}::numeric ELSE live_strategies.max_drawdown END,
          updated_at = NOW()
        RETURNING *
      `;
      const eligible = await q`
        SELECT COALESCE((live_strategy_activation_eligibility_for_values(
                 id, jsonb_build_object('is_enabled', TRUE)
               )->>'normal_eligible')::boolean, FALSE) AS entry_eligible
        FROM live_strategies WHERE winner_id = ${winnerId} AND sim_account_id = ${sim_account_id}
        FOR UPDATE
      `;
      if (!eligible[0]?.entry_eligible) {
        throw Object.assign(new Error('assignment is not eligible for normal activation'), { code: 'eligibility_blocked' });
      }
      await q`UPDATE live_strategies SET is_enabled = TRUE, updated_at = NOW()
               WHERE winner_id = ${winnerId} AND sim_account_id = ${sim_account_id}`;
      await q`UPDATE winners SET live_enabled = EXISTS (
        SELECT 1 FROM live_strategies WHERE winner_id = ${winnerId} AND is_enabled = TRUE
      ) WHERE id = ${winnerId}`;
      return rows;
    });
    return c.json(result[0]);
  } catch (err) {
    const message = pgCheckViolationMessage(err);
    if (message) {
      return c.json({ error: message, code: 'check_violation' }, 422);
    }
    if ((err as any)?.code === 'eligibility_blocked') {
      return c.json({ error: (err as any).message, code: 'eligibility_blocked' }, 422);
    }
    throw err;
  }
});

// POST /api/live/strategies/:id/disable - Disable a live strategy
router.post('/api/live/strategies/:id/disable', async (c) => {
  const id = c.req.param('id');
  const rawBody = await readJsonBody(c);
  if (!rawBody.ok) return configError(c, rawBody);
  const parsedBody = parseDisableMutation(rawBody.value);
  if (!parsedBody.ok) return configError(c, parsedBody);
  // Keep the legacy endpoint, but make its winner aggregate assignment-scoped
  // and atomic so disabling account B cannot hide still-live account A.
  try {
  const result = await sql.begin(async (tx) => {
    const q = tx as unknown as typeof sql;
    const ls = await q`SELECT winner_id, updated_at,
        EXISTS (SELECT 1 FROM live_positions p WHERE p.live_strategy_id = live_strategies.id AND p.closed_at IS NULL) AS has_open_position,
        EXISTS (SELECT 1 FROM live_orders o WHERE o.live_strategy_id = live_strategies.id
                AND o.status IN ('Sent','Pending','PartiallyFilled','Unknown','Uncertain')) AS has_pending_order
      FROM live_strategies WHERE id = ${id} FOR UPDATE`;
    if (ls.length === 0) return null;
    if (ls[0].has_open_position || ls[0].has_pending_order) {
      throw Object.assign(new Error('cannot disable while open exposure or an in-flight entry order exists'), { code: 'open_exposure' });
    }
    if (parsedBody.value.expected_updated_at && new Date(ls[0].updated_at).getTime() !== Date.parse(parsedBody.value.expected_updated_at)) {
      throw Object.assign(new Error('assignment changed since preview'), { code: 'stale_state' });
    }
    await q`UPDATE live_strategies SET is_enabled = FALSE, updated_at = NOW() WHERE id = ${id}`;
    await q`UPDATE winners SET live_enabled = EXISTS (
      SELECT 1 FROM live_strategies WHERE winner_id = ${ls[0].winner_id} AND is_enabled = TRUE
    ) WHERE id = ${ls[0].winner_id}`;
    return ls[0];
  });
  return c.json({ ok: true, found: result !== null });
  } catch (err: any) {
    if (err?.code === 'stale_state' || err?.code === 'open_exposure') return assignmentError(c, 409, err.message, err.code);
    const message = pgCheckViolationMessage(err);
    if (message) return assignmentError(c, 409, message, 'check_violation');
    throw err;
  }
});

// GET /api/live/diversification-check - Diversification analysis at deploy time
// Issue #41: warn before enabling a winner that's similar to one already live
//
// Two Apex blowouts (Golden Eagle 2026-04-16, Alpha Monk 2026-04-23) were both
// donchian-CL. Memory feedback_no_winner_concentration_across_pa.md exists but the
// dashboard doesn't enforce it — this endpoint surfaces the diversification picture
// to the modal so the human can see it before clicking "Enable Trading".
router.get('/api/live/diversification-check', async (c) => {
  const winnerId = c.req.query('winner_id');
  const accountIdRaw = c.req.query('account_id');
  if (!winnerId || !accountIdRaw) {
    return c.json({ error: 'winner_id and account_id are required' }, 400);
  }
  const accountId = parseInt(accountIdRaw, 10);
  if (!Number.isFinite(accountId)) {
    return c.json({ error: 'account_id must be an integer' }, 400);
  }
  // winner_id is a uuid — postgres throws on malformed input before we can return 404.
  if (!/^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$/.test(winnerId)) {
    return c.json({ error: 'winner_id must be a uuid' }, 400);
  }

  const winnerRows = await sql`
    SELECT id, name, strategy_type_id, instrument_id
    FROM winners WHERE id = ${winnerId}
  `;
  if (winnerRows.length === 0) {
    return c.json({ error: 'Winner not found' }, 404);
  }
  const winner = winnerRows[0];

  const accountRows = await sql`SELECT id, name FROM sim_accounts WHERE id = ${accountId}`;
  const account = accountRows[0] ?? null;

  // Pull every currently-enabled live strategy with its winner + account info.
  // Set is small (active strategies usually <30) — no need for SQL-side filtering.
  // Includes the same winner if it's already live elsewhere — that's the case
  // the test plan exercises ("a winner that's already on an account").
  const enabled = await sql`
    SELECT ls.id AS live_strategy_id,
           ls.sim_account_id,
           ls.winner_id,
           w.name           AS winner_name,
           w.strategy_type_id,
           w.instrument_id,
           sa.name          AS account_name
    FROM live_strategies ls
    JOIN winners w     ON w.id  = ls.winner_id
    JOIN sim_accounts sa ON sa.id = ls.sim_account_id
    WHERE ls.is_enabled = TRUE
  `;

  type Match = {
    live_strategy_id: number;
    sim_account_id: number;
    winner_id: string;
    winner_name: string;
    strategy_type: string;
    instrument: string;
    account_name: string;
    match_type: 'exact' | 'instrument' | 'strategy_type';
  };

  const matches: Match[] = [];
  for (const row of enabled) {
    const sameType = row.strategy_type_id === winner.strategy_type_id;
    const sameInstr = row.instrument_id === winner.instrument_id;
    if (!sameType && !sameInstr) continue;
    matches.push({
      live_strategy_id: row.live_strategy_id,
      sim_account_id: row.sim_account_id,
      winner_id: row.winner_id,
      winner_name: row.winner_name,
      strategy_type: row.strategy_type_id,
      instrument: row.instrument_id,
      account_name: row.account_name,
      match_type: sameType && sameInstr ? 'exact' : sameInstr ? 'instrument' : 'strategy_type',
    });
  }

  let level: 'exact' | 'high' | 'medium' | 'none' = 'none';
  if (matches.some((m) => m.match_type === 'exact')) level = 'exact';
  else if (matches.some((m) => m.match_type === 'instrument')) level = 'high';
  else if (matches.some((m) => m.match_type === 'strategy_type')) level = 'medium';

  // Account exposure — current state of the chosen account.
  const onAccount = enabled.filter((r: any) => r.sim_account_id === accountId);
  const account_exposure = account
    ? {
        account_id: account.id,
        account_name: account.name,
        enabled_count: onAccount.length,
        instruments: Array.from(new Set(onAccount.map((r: any) => r.instrument_id))),
        strategy_types: Array.from(new Set(onAccount.map((r: any) => r.strategy_type_id))),
      }
    : null;

  // Warnings — referencing past blowouts when the danger pattern is present.
  // KNOWN_BLOWOUTS captures incidents recorded in project memory; expand as new
  // ones happen so the dashboard always speaks from history, not abstraction.
  const KNOWN_BLOWOUTS: Array<{
    strategy_type: string;
    instrument: string;
    description: string;
  }> = [
    {
      strategy_type: 'donchian',
      instrument: 'CL.v.0',
      description:
        'donchian-CL caused 2 Apex blowouts (Golden Eagle 2026-04-16, Alpha Monk 2026-04-23) — same signal source on multiple PA accounts is correlated risk, not diversification',
    },
  ];

  type Warning = { severity: 'critical' | 'warning' | 'info'; message: string; reference?: string };
  const warnings: Warning[] = [];

  const exactOnAccount = matches.find(
    (m) => m.match_type === 'exact' && m.sim_account_id === accountId,
  );
  if (exactOnAccount) {
    warnings.push({
      severity: 'critical',
      message: `Already enabled: ${exactOnAccount.winner_name} on ${exactOnAccount.account_name} is the same strategy type and instrument. Enable will be blocked by /enable's per-account instrument conflict check.`,
    });
  }

  const exactElsewhere = matches.filter(
    (m) => m.match_type === 'exact' && m.sim_account_id !== accountId,
  );
  if (exactElsewhere.length > 0) {
    const names = exactElsewhere
      .map((m) => `${m.winner_name} on ${m.account_name}`)
      .join(', ');
    warnings.push({
      severity: 'critical',
      message: `Same strategy type + instrument already live elsewhere: ${names}. Identical signal source means correlated blowout risk across accounts.`,
      reference: 'feedback_no_winner_concentration_across_pa.md',
    });
  }

  for (const blowout of KNOWN_BLOWOUTS) {
    if (
      winner.strategy_type_id === blowout.strategy_type &&
      winner.instrument_id === blowout.instrument
    ) {
      warnings.push({
        severity: 'critical',
        message: blowout.description,
        reference: 'project_alpha_monk_apex_53.md',
      });
    }
  }

  if (warnings.length === 0 && level === 'high') {
    const m = matches.find((x) => x.match_type === 'instrument')!;
    warnings.push({
      severity: 'warning',
      message: `Same instrument already live: ${m.winner_name} (${m.strategy_type}) on ${m.account_name}. Consider whether two strategies on ${m.instrument} compounds correlated drawdown.`,
    });
  }
  if (warnings.length === 0 && level === 'medium') {
    const m = matches.find((x) => x.match_type === 'strategy_type')!;
    warnings.push({
      severity: 'info',
      message: `Same strategy type already live: ${m.winner_name} (${m.instrument}) on ${m.account_name}.`,
    });
  }

  if (account_exposure && account_exposure.enabled_count >= 3) {
    warnings.push({
      severity: 'warning',
      message: `${account_exposure.account_name} already runs ${account_exposure.enabled_count} enabled strategies (${account_exposure.instruments.join(', ')}). Adding another concentrates account exposure.`,
    });
  }

  return c.json({
    winner: {
      id: winner.id,
      name: winner.name,
      strategy_type: winner.strategy_type_id,
      instrument: winner.instrument_id,
    },
    similarity: { level, matches },
    account_exposure,
    warnings,
  });
});

// PATCH /api/live/strategies/:id - Update strategy config
router.patch('/api/live/strategies/:id', async (c) => {
  const id = parseInt(c.req.param('id'), 10);
  if (!Number.isFinite(id)) {
    return c.json({ error: 'Invalid strategy id' }, 400);
  }

  const rawBody = await readJsonBody(c);
  if (!rawBody.ok) return configError(c, rawBody);

  const parsed = parsePatchBody(rawBody.value);
  if (!parsed.ok) return configError(c, parsed);

  const rows = await sql<{
    id: number;
    is_enabled: boolean;
    contract_size: number | string | null;
    max_positions: number | string | null;
    daily_loss_limit: number | string | null;
    max_drawdown: number | string | null;
    updated_at: Date | string | null;
    instrument_id: string;
    is_real_seat: boolean;
    open_position_count: number | string;
  }[]>`
    SELECT ls.*,
           w.instrument_id,
           EXISTS (
             SELECT 1 FROM prop_farm_accounts pfa
             WHERE pfa.sim_account_id = ls.sim_account_id
               AND pfa.status IN ('eval','eval_passed','pa_pending','pa_active','funded','payout_received')
           ) AS is_real_seat,
           (SELECT COUNT(*) FROM live_positions lp
            WHERE lp.live_strategy_id = ls.id AND lp.closed_at IS NULL) AS open_position_count
    FROM live_strategies ls
    JOIN winners w ON w.id = ls.winner_id
    WHERE ls.id = ${id}
  `;
  if (rows.length === 0) {
    return c.json({ error: 'Strategy not found' }, 404);
  }
  const row = rows[0];

  const openCount = Number(row.open_position_count) || 0;
  if (openCount > 0 && (parsed.value.hasContractSize || parsed.value.hasMaxPositions)) {
    return c.json({
      error: 'Cannot change contract_size or max_positions while a position is open',
      code: 'open_position',
    }, 409);
  }

  if (parsed.value.hasContractSize) {
    const sized = validateContractSize(row.instrument_id, parsed.value.contract_size as number);
    if (!sized.ok) return configError(c, sized);
  }

  const resolvedDailyLossLimit = parsed.value.hasDailyLossLimit
    ? parsed.value.daily_loss_limit ?? null
    : toNumOrNull(row.daily_loss_limit);
  const resolvedMaxDrawdown = parsed.value.hasMaxDrawdown
    ? parsed.value.max_drawdown ?? null
    : toNumOrNull(row.max_drawdown);

  const seatLimits = assertRealSeatLimits({
    isRealSeat: Boolean(row.is_real_seat),
    isEnabled: Boolean(row.is_enabled),
    dailyLossLimit: resolvedDailyLossLimit,
    maxDrawdown: resolvedMaxDrawdown,
  });
  if (!seatLimits.ok) return configError(c, seatLimits);

  const updates: Record<string, unknown> = {};
  if (parsed.value.hasContractSize) updates.contract_size = parsed.value.contract_size;
  if (parsed.value.hasMaxPositions) updates.max_positions = parsed.value.max_positions;
  if (parsed.value.hasDailyLossLimit) updates.daily_loss_limit = parsed.value.daily_loss_limit;
  if (parsed.value.hasMaxDrawdown) updates.max_drawdown = parsed.value.max_drawdown;

  try {
    const expected = parsed.value.expected_updated_at;
    const result = expected !== undefined
      ? await sql`
          UPDATE live_strategies
          SET ${sql(updates)}, updated_at = NOW()
          WHERE id = ${id}
            AND date_trunc('milliseconds', updated_at)
                IS NOT DISTINCT FROM date_trunc('milliseconds', ${expected}::timestamp)
          RETURNING *
        `
      : await sql`
          UPDATE live_strategies
          SET ${sql(updates)}, updated_at = NOW()
          WHERE id = ${id}
          RETURNING *
        `;
    if (result.length === 0) {
      if (expected !== undefined) {
        return c.json({ error: 'Strategy was modified; reload and retry', code: 'stale_update' }, 409);
      }
      return c.json({ error: 'Strategy not found' }, 404);
    }
    return c.json({ ok: true, ...result[0] });
  } catch (err) {
    const message = pgCheckViolationMessage(err);
    if (message) {
      return c.json({ error: message, code: 'check_violation' }, 422);
    }
    throw err;
  }
});

// GET /api/live/positions - Current open positions
router.get('/api/live/positions', async (c) => {
  const positions = await sql`
    SELECT lp.*, ls.id as strategy_id, w.name as winner_name, w.strategy_type_id,
           i.tick_size, i.family as instrument_family
    FROM live_positions lp
    JOIN live_strategies ls ON ls.id = lp.live_strategy_id
    JOIN winners w ON w.id = ls.winner_id
    LEFT JOIN instruments i ON i.id = w.instrument_id
    WHERE lp.closed_at IS NULL
    ORDER BY lp.opened_at DESC
  `;
  return c.json(positions);
});

// POST /api/live/positions/:id/flatten - DISABLED (issue #17)
// The previous implementation only updated the DB row (closed_at, quantity=0)
// without sending a flatten order to CrossTrade or NinjaTrader. The DB would
// show the position closed while the broker position remained open, leading
// to phantom flattens, P&L drift, and risk-limit miscalculation.
// Re-enable only after wiring this to the live executor's flatten path
// (engine/src/crosstrade/trading.py) with fill verification.
router.post('/api/live/positions/:id/flatten', async (c) => {
  return c.json(
    {
      error: 'disabled',
      message:
        'Flatten the broker position manually in NinjaTrader. The dashboard button was removed because it only closed the DB row, leaving the broker position open.',
    },
    410,
  );
});

// GET /api/live/orders - Order history
router.get('/api/live/orders', async (c) => {
  const limit = parseBoundedInt(c.req.query('limit'), { default: 50, min: 1, max: 100 });
  const strategyIdRaw = c.req.query('strategy_id');
  const strategyId = strategyIdRaw !== undefined ? parseInt(strategyIdRaw, 10) : NaN;
  const hasStrategyFilter = Number.isFinite(strategyId);

  const orders = await sql`
    SELECT lo.*, w.name as winner_name, w.strategy_type_id,
           w.parameters->>'tp_ticks' as tp_ticks,
           w.parameters->>'sl_ticks' as sl_ticks,
           i.tick_size, i.family as instrument_family,
           (SELECT lp.realized_pnl FROM live_positions lp
            WHERE lp.live_strategy_id = lo.live_strategy_id
            AND lp.opened_at BETWEEN lo.created_at - interval '10 seconds' AND lo.created_at + interval '120 seconds'
            AND lp.closed_at IS NOT NULL
            ORDER BY lp.opened_at LIMIT 1) as trade_pnl,
           (SELECT lp.current_price FROM live_positions lp
            WHERE lp.live_strategy_id = lo.live_strategy_id
            AND lp.opened_at BETWEEN lo.created_at - interval '10 seconds' AND lo.created_at + interval '120 seconds'
            AND lp.closed_at IS NOT NULL
            ORDER BY lp.opened_at LIMIT 1) as exit_price
    FROM live_orders lo
    JOIN live_strategies ls ON ls.id = lo.live_strategy_id
    JOIN winners w ON w.id = ls.winner_id
    LEFT JOIN instruments i ON i.id = w.instrument_id
    ${hasStrategyFilter ? sql`WHERE lo.live_strategy_id = ${strategyId}` : sql``}
    ORDER BY lo.created_at DESC LIMIT ${limit}
  `;
  return c.json(orders);
});

// GET /api/live/strategies/:id/stats - Strategy detail with performance stats
// Exported for direct testing (the hono mock used by sibling test files cannot
// route :id param paths).
export const liveStrategyStatsHandler = async (c: Context) => {
  const id = c.req.param('id');

  // Fetch strategy with winner + account info
  const strategies = await sql`
    SELECT ls.*, w.strategy_type_id, w.instrument_id, w.name as winner_name,
           w.parameters, w.sharpe_ratio, w.apex_potential_score,
           sa.name as account_name, sa.tradovate_account_id
    FROM live_strategies ls
    JOIN winners w ON w.id = ls.winner_id
    JOIN sim_accounts sa ON sa.id = ls.sim_account_id
    WHERE ls.id = ${id}
  `;

  if (!strategies.length) {
    return c.json({ error: 'Strategy not found' }, 404);
  }

  const strategy = strategies[0];

  // Compute stats from closed positions
  const statsResult = await sql`
    SELECT
      COUNT(*)::int as total_trades,
      COUNT(*) FILTER (WHERE realized_pnl > 0)::int as wins,
      COUNT(*) FILTER (WHERE realized_pnl <= 0)::int as losses,
      COALESCE(SUM(realized_pnl), 0) as total_pnl,
      COALESCE(AVG(realized_pnl) FILTER (WHERE realized_pnl > 0), 0) as avg_win,
      COALESCE(AVG(realized_pnl) FILTER (WHERE realized_pnl <= 0), 0) as avg_loss,
      COALESCE(SUM(realized_pnl) FILTER (WHERE realized_pnl > 0), 0) as gross_wins,
      COALESCE(ABS(SUM(realized_pnl) FILTER (WHERE realized_pnl <= 0)), 0) as gross_losses,
      COALESCE(MAX(realized_pnl), 0) as best_trade,
      COALESCE(MIN(realized_pnl), 0) as worst_trade
    FROM live_positions
    WHERE live_strategy_id = ${id} AND closed_at IS NOT NULL
      AND opened_at >= '2026-03-25'
  `;

  const raw = statsResult[0];
  const totalTrades = Number(raw.total_trades);
  const wins = Number(raw.wins);
  const losses = Number(raw.losses);
  const winRate = totalTrades > 0 ? wins / totalTrades : 0;
  const avgWin = Number(raw.avg_win);
  const avgLoss = Number(raw.avg_loss);
  const grossWins = Number(raw.gross_wins);
  const grossLosses = Number(raw.gross_losses);
  const profitFactor = grossLosses > 0 ? grossWins / grossLosses : grossWins > 0 ? Infinity : 0;
  const expectancy = totalTrades > 0 ? (winRate * avgWin) + ((1 - winRate) * avgLoss) : 0;

  // Daily breakdown (per-strategy bounded rollup — cheap, stays on the fast path)
  const dailyBreakdown = await fetchDailyBreakdown(id);

  // Trade history from closed positions (authoritative source for P&L).
  // #1703: windowed to recent trades so the 5s poll never ships the full table —
  // the complete paginated history lives on GET /api/live/strategies/:id/history.
  const tradesLimit = parseBoundedInt(c.req.query('trades_limit'), { default: 100, min: 1, max: 500 });
  const trades = await sql`
    SELECT id, contract_symbol, quantity, avg_entry_price, current_price,
           realized_pnl, opened_at, closed_at
    FROM live_positions
    WHERE live_strategy_id = ${id} AND closed_at IS NOT NULL
      AND opened_at >= '2026-03-25'
    ORDER BY opened_at DESC
    LIMIT ${tradesLimit}
  `;

  // --- #1014 + #1703: backtest provenance meta WITHOUT the trades blobs.
  // The old query unconditionally selected BOTH wft.trades (fresh jsonb) AND
  // r.raw_results->'trades' (discovery jsonb), double-detoasting every 5s poll.
  // The fast path now transports counts only (jsonb_array_length) and prefers
  // fresh; the full payload is served by the /history endpoint.
  // Guard contract_size: NULL/0/NaN must NOT silently become a 1x scale that the meta then claims
  // is correct. scaled_to_contracts=null tells the UI to label the table "per 1 contract" instead.
  const rawContractSize = Number(strategy.contract_size);
  const contractSizeValid = Number.isFinite(rawContractSize) && rawContractSize > 0;
  const backtestMeta = await loadBacktestMetaOnly(id, contractSizeValid ? rawContractSize : null);

  // #656: seat provenance rollup. Per-strategy bounded via
  // idx_live_positions_strategy(live_strategy_id) (small number of strategies per
  // seat, indexed position counts) — measured cheap, kept on the fast path (#1703).
  // Artifact-aware (decoder + full payload) loading lives on GET .../history;
  // this fast path transports counts only (#1703).
  const accountHistory = await fetchAccountHistory(strategy.sim_account_id, Number(id));

  return c.json({
    strategy,
    stats: {
      total_trades: totalTrades,
      wins,
      losses,
      win_rate: winRate,
      wl_ratio: `${wins}:${losses}`,
      total_pnl: Number(strategy.total_pnl) || 0,
      daily_pnl: Number(strategy.daily_pnl) || 0,
      avg_win: avgWin,
      avg_loss: avgLoss,
      profit_factor: profitFactor,
      best_trade: Number(raw.best_trade),
      worst_trade: Number(raw.worst_trade),
      expectancy,
    },
    daily_breakdown: dailyBreakdown.map(mapDailyBreakdownRow),
    trades: trades.map(mapLiveTradeRow),
    // #1703: full backtest_trades intentionally omitted from the fast poll —
    // fetch GET /api/live/strategies/:id/history (field stays optional per #656).
    backtest_meta: backtestMeta,
    account_history: accountHistory,
  });
};

router.get('/api/live/strategies/:id/stats', liveStrategyStatsHandler);

// GET /api/live/accounts - List sim accounts
router.get('/api/live/accounts', async (c) => {
  const accounts = await sql`
    SELECT sa.*,
           (SELECT COUNT(*) FROM live_strategies ls WHERE ls.sim_account_id = sa.id AND ls.is_enabled = TRUE) as active_strategies,
           (SELECT COALESCE(SUM(ls.total_pnl), 0) FROM live_strategies ls WHERE ls.sim_account_id = sa.id) as total_pnl
    FROM sim_accounts sa
    ORDER BY sa.created_at DESC
  `;
  return c.json(accounts);
});

// POST /api/live/accounts - Add a sim account
router.post('/api/live/accounts', async (c) => {
  const body = await c.req.json();
  const { name, tradovate_account_id, environment = 'demo' } = body;

  if (!name || !tradovate_account_id) {
    return c.json({ error: 'name and tradovate_account_id are required' }, 400);
  }

  const result = await sql`
    INSERT INTO sim_accounts (name, tradovate_account_id, environment)
    VALUES (${name}, ${tradovate_account_id}, ${environment})
    RETURNING *
  `;
  return c.json(result[0]);
});

// GET /api/live/pnl - P&L summary
router.get('/api/live/pnl', async (c) => {
  const strategies = await sql`
    SELECT ls.id, w.name as winner_name, w.strategy_type_id, w.instrument_id,
           sa.name as account_name,
           ls.daily_pnl, ls.total_pnl, ls.current_position
    FROM live_strategies ls
    JOIN winners w ON w.id = ls.winner_id
    JOIN sim_accounts sa ON sa.id = ls.sim_account_id
    WHERE ls.is_enabled = TRUE
    ORDER BY ls.total_pnl DESC
  `;

  const totalPnl = strategies.reduce((sum: number, s: any) => sum + (Number(s.total_pnl) || 0), 0);
  const dailyPnl = strategies.reduce((sum: number, s: any) => sum + (Number(s.daily_pnl) || 0), 0);

  return c.json({
    total_pnl: totalPnl,
    daily_pnl: dailyPnl,
    strategies,
  });
});

router.get('/api/live/winners-available', async (c) => {
  const winners = await sql`
    SELECT w.id, w.name, w.strategy_type_id, w.instrument_id, w.parameters,
           w.sharpe_ratio, w.apex_potential_score, w.profit_factor,
           w.metric_version,
           w.apex_phase, w.apex_pass_rate, w.live_enabled,
           r.optimization_score, r.base_timeframe, r.contract_size, r.max_drawdown,
           CASE WHEN ls.id IS NOT NULL THEN TRUE ELSE FALSE END as is_live
    FROM winners w
    JOIN runs r ON r.id = w.run_id
    LEFT JOIN live_strategies ls ON ls.winner_id = w.id AND ls.is_enabled = TRUE
    WHERE w.status IN ('discovered', 'validated')
    ORDER BY r.optimization_score DESC
  `;
  return c.json(winners);
});

export default router;
