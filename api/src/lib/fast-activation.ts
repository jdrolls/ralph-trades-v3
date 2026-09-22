import type postgres from 'postgres';
import type { SQL } from '../db';
import { canonicalRequestDigest, classifyIdempotency, type FastActivationRequest, type IdempotencyClassification } from './fast-activation-contract';
import { verifyServerCopierRoute, type CopierCoverage } from './copier-coverage';
import { classifyDirectGates } from './operator-activation-policy';
import { deriveConservativeSeatLimits, getProfitTargetAmount, type SeatFollower } from './firm-rules';
import { validateContractSize } from './live-strategy-config';

export type ActivationOutcome = 'loaded' | 'waiting_for_executor' | 'ack_timeout' | 'blocked' | 'conflict' | 'invalid';
export type FastActivationResponse = {
  outcome: ActivationOutcome;
  committed: boolean;
  /** null means current enablement could not be verified; never assume the seat is off. */
  enabled: boolean | null;
  replayed: boolean;
  assignment_id: number | null;
  prop_farm_account_id: number | null;
  authorization_revision: number;
  configuration_fingerprint: string | null;
  runtime_state: string;
  detail?: string;
};

type Row = Record<string, unknown>;
type Query = SQL;
export type FastActivationDependencies = {
  preflight?: (route: { master: string; instrument: string; follower: string; firm: string }) => Promise<CopierCoverage>;
  /** HTTP uses the 8s default; the attended CLI may opt into its historic 45s wait. */
  acknowledgementTimeoutMs?: number;
  now?: () => Date;
  sleep?: (milliseconds: number) => Promise<void>;
};

class ActivationError extends Error {
  constructor(readonly outcome: Exclude<ActivationOutcome, 'loaded' | 'waiting_for_executor' | 'ack_timeout'>, readonly code: string, message: string) { super(message); }
}

function rows(value: unknown): Row[] { return Array.isArray(value) ? value as Row[] : []; }
function first(value: unknown): Row | null { return rows(value)[0] ?? null; }
function bool(value: unknown): boolean { return value === true; }
function positive(value: unknown): number | null { const n = Number(value); return Number.isSafeInteger(n) && n > 0 ? n : null; }
function gateCodes(value: unknown): string[] { return Array.isArray(value) ? value.filter((item): item is string => typeof item === 'string') : []; }
function statusEligible(status: unknown): boolean { return ['eval', 'eval_passed', 'pa_pending', 'pa_active', 'funded', 'payout_received'].includes(String(status)); }
function positiveFinite(value: unknown): number | null {
  const number = Number(value);
  return Number.isFinite(number) && number > 0 ? number : null;
}
function textOrNull(value: unknown): string | null {
  return typeof value === 'string' ? value : null;
}
function jsonValue(value: unknown): postgres.JSONValue {
  if (value === null || typeof value === 'string' || typeof value === 'number' || typeof value === 'boolean') return value;
  if (Array.isArray(value)) return value.map(jsonValue);
  if (value && typeof value === 'object') {
    return Object.fromEntries(Object.entries(value as Record<string, unknown>).map(([key, item]) => [key, jsonValue(item)]));
  }
  return null;
}
function eventIdentity(row: Row | null): { actor: string; payload?: unknown } | null {
  return row ? { actor: textOrNull(row.actor) ?? '', payload: row.payload } : null;
}

export type RiskLimitResolution =
  | { ok: true; dailyLossLimit: number; maxDrawdown: number; source: 'derived' | 'internal_breaker' | 'mixed' }
  | { ok: false; code: 'apex_trail_type_required' | 'daily_loss_limit_internal_breaker_required' | 'max_drawdown_internal_breaker_required'; detail: string };

/**
 * Resolves a target master's final breakers from every nonterminal follower.
 * A modeled limit is a ceiling, never a suggestion: callers and already
 * persisted internal breakers can only tighten it. Missing firm modeling is
 * never replaced by a made-up value and needs an explicit positive breaker.
 */
export function resolveFastActivationRiskLimits(args: {
  followers: SeatFollower[];
  requestedDailyLossLimit?: number;
  requestedMaxDrawdown?: number;
  existingDailyLossLimit?: unknown;
  existingMaxDrawdown?: unknown;
}): RiskLimitResolution {
  if (args.followers.some((f) => f.firm?.trim().toLowerCase() === 'apex' && !['eod', 'intraday'].includes(f.apexTrailType ?? ''))) {
    return { ok: false, code: 'apex_trail_type_required', detail: 'every Apex follower needs an explicit eod or intraday trail type before activation' };
  }
  const derived = deriveConservativeSeatLimits(args.followers);
  const minPositive = (...values: Array<number | null | undefined>): number | null => {
    const positives = values.filter((value): value is number => typeof value === 'number' && Number.isFinite(value) && value > 0);
    return positives.length ? Math.min(...positives) : null;
  };
  const existingDaily = positiveFinite(args.existingDailyLossLimit);
  const existingMax = positiveFinite(args.existingMaxDrawdown);
  const internalDaily = minPositive(args.requestedDailyLossLimit, existingDaily);
  // A null derivation means the firm's Python model does not define a daily
  // breaker. Another follower's modeled number cannot silently stand in for it.
  if (derived.perFollower.some((follower) => follower.dailyLossLimit === null) && internalDaily === null) {
    return {
      ok: false,
      code: 'daily_loss_limit_internal_breaker_required',
      detail: 'at least one follower has no modeled daily loss limit; supply or retain a positive internal daily_loss_limit',
    };
  }
  const dailyLossLimit = minPositive(derived.dailyLossLimit, internalDaily);
  if (dailyLossLimit === null) {
    return {
      ok: false,
      code: 'daily_loss_limit_internal_breaker_required',
      detail: 'no positive daily_loss_limit is available for this real seat',
    };
  }
  const internalMax = minPositive(args.requestedMaxDrawdown, existingMax);
  if (derived.anyMaxDrawdownNull && internalMax === null) {
    return {
      ok: false,
      code: 'max_drawdown_internal_breaker_required',
      detail: 'at least one follower has no modeled max drawdown; supply or retain a positive internal max_drawdown',
    };
  }
  const maxDrawdown = minPositive(derived.maxDrawdown, internalMax);
  if (maxDrawdown === null) {
    return {
      ok: false,
      code: 'max_drawdown_internal_breaker_required',
      detail: 'no positive max_drawdown is available for this real seat',
    };
  }
  const usedDerived = derived.dailyLossLimit !== null || derived.maxDrawdown !== null;
  const usedInternal = args.requestedDailyLossLimit !== undefined || args.requestedMaxDrawdown !== undefined
    || existingDaily !== null || existingMax !== null;
  return { ok: true, dailyLossLimit, maxDrawdown, source: usedDerived && usedInternal ? 'mixed' : usedDerived ? 'derived' : 'internal_breaker' };
}

export function directForbiddenGates(gates: string[], taxonomy: Row[]): string[] {
  return classifyDirectGates(gates, taxonomy.map((row) => ({
    gate_code: String(row.gate_code), gate_class: String(row.gate_class ?? ''), operator_direct_allowed: row.operator_direct_allowed === true,
  }))).operationalState.map((gate) => gate.replace(/^unclassified_gate:/, ''));
}

export function classifyAck(row: { state?: unknown } | null, timedOut: boolean): Pick<FastActivationResponse, 'outcome' | 'runtime_state'> {
  const state = String(row?.state ?? 'not_loaded');
  if (state === 'loaded') return { outcome: 'loaded', runtime_state: state };
  if (state === 'entry_blocked') return { outcome: 'blocked', runtime_state: state };
  return { outcome: timedOut ? 'ack_timeout' : 'waiting_for_executor', runtime_state: state };
}

async function waitForExactAck(q: Query, assignmentId: number, fingerprint: string, revision: number, requestKey: string, cutoff: string, dependencies: FastActivationDependencies): Promise<Pick<FastActivationResponse, 'outcome' | 'runtime_state' | 'enabled'>> {
  const now = dependencies.now ?? (() => new Date());
  const deadline = now().getTime() + Math.max(1, Math.min(dependencies.acknowledgementTimeoutMs ?? 8_000, 59_000));
  const sleep = dependencies.sleep ?? ((ms: number) => new Promise<void>((resolve) => setTimeout(resolve, ms)));
  let latest: Row | null = null;
  let enabled: boolean | null = null;
  while (now().getTime() < deadline) {
    const current = first(await q`
      SELECT ls.is_enabled, live_strategy_configuration_fingerprint(ls.id) AS fingerprint,
        live_strategy_entry_eligibility(ls.id) AS eligibility,
        (SELECT request_key FROM live_strategy_operator_events WHERE live_strategy_id=ls.id
          AND action IN ('activate_normal', 'activate_direct') ORDER BY id DESC LIMIT 1) AS request_key,
        ack.state, ack.configuration_fingerprint AS ack_fingerprint, ack.authorization_revision AS ack_revision,
        (ack.observed_at >= ${cutoff}::timestamptz
          AND ack.observed_at >= clock_timestamp() - interval '150 seconds'
          AND ack.observed_at <= clock_timestamp()) AS fresh
      FROM live_strategies ls
      LEFT JOIN LATERAL (SELECT * FROM live_strategy_runtime_acknowledgements WHERE live_strategy_id=ls.id
        ORDER BY observed_at DESC, id DESC LIMIT 1) ack ON TRUE
      WHERE ls.id=${assignmentId}
    `);
    enabled = current?.is_enabled === true;
    const eligibility = current?.eligibility as Record<string, unknown> | undefined;
    if (!enabled) return { outcome: 'blocked', runtime_state: 'disabled', enabled };
    if (current?.fingerprint !== fingerprint || Number(eligibility?.authorization_revision ?? 0) !== revision || current?.request_key !== requestKey) {
      return { outcome: 'blocked', runtime_state: 'superseded', enabled };
    }
    if (eligibility?.eligible !== true) return { outcome: 'blocked', runtime_state: 'entry_blocked', enabled };
    latest = current?.fresh === true && current.ack_fingerprint === fingerprint && Number(current.ack_revision) === revision ? current : null;
    const classified = classifyAck(latest, false);
    if (classified.outcome === 'loaded' || classified.outcome === 'blocked') return { ...classified, enabled };
    await sleep(250);
  }
  return { ...classifyAck(latest, true), enabled };
}

async function preflight(q: Query, request: FastActivationRequest, dependencies: FastActivationDependencies): Promise<{ winner: Row; master: Row; pfa: Row | null; route: { master: string; instrument: string; follower: string; firm: string } }> {
  const winner = first(await q`SELECT id, instrument_id, strategy_type_id FROM winners WHERE id=${request.winner_id}`);
  if (!winner || !String(winner.instrument_id ?? '').trim()) throw new ActivationError('invalid', 'winner_not_found', 'winner is unavailable or has no instrument');
  const master = first(await q`SELECT * FROM sim_accounts WHERE id=${request.sim_account_id}`);
  if (!master || !bool(master.is_active)) throw new ActivationError('blocked', 'master_unavailable', 'copy-master is unavailable or inactive');
  let pfa: Row | null = null;
  let follower: string;
  let firm: string;
  if (request.account.kind === 'existing') {
    pfa = first(await q`SELECT id, firm, account_name, status, sim_account_id FROM prop_farm_accounts WHERE id=${request.account.prop_farm_account_id}`);
    if (!pfa) throw new ActivationError('invalid', 'prop_farm_account_not_found', 'prop-farm account was not found');
    follower = String(pfa.account_name ?? '').trim();
    firm = String(pfa.firm ?? '').trim().toLowerCase();
    if (!follower || !firm || !statusEligible(pfa.status)) throw new ActivationError('blocked', 'prop_farm_account_ineligible', 'prop-farm account has a blank identity or terminal lifecycle');
  } else {
    follower = request.account.account_name;
    firm = request.account.firm.toLowerCase();
  }
  const route = { master: String(master.broker_account_name ?? master.name ?? '').trim(), instrument: String(winner.instrument_id), follower, firm };
  if (!route.master) throw new ActivationError('blocked', 'master_route_missing', 'copy-master has no Copier identity');
  const coverage = await (dependencies.preflight ?? verifyServerCopierRoute)(route);
  if (!coverage.ok) throw new ActivationError('blocked', 'copier_topology_blocked', coverage.detail);
  return { winner, master, pfa, route };
}

function responseFromEvent(event: Row, replayed: boolean): FastActivationResponse {
  const payload = event.payload && typeof event.payload === 'object' ? event.payload as Record<string, unknown> : {};
  return {
    outcome: 'waiting_for_executor', committed: true, enabled: null, replayed,
    assignment_id: positive(event.live_strategy_id), prop_farm_account_id: positive(payload.prop_farm_account_id),
    authorization_revision: Number(payload.authorization_revision ?? 0),
    configuration_fingerprint: typeof payload.configuration_fingerprint === 'string' ? payload.configuration_fingerprint : null,
    runtime_state: 'not_loaded',
  };
}

async function withCurrentAck(q: Query, response: FastActivationResponse, requestKey: string, dependencies: FastActivationDependencies): Promise<FastActivationResponse> {
  if (!response.assignment_id || !response.configuration_fingerprint) return response;
  try {
    // Database time preserves microsecond precision and excludes all pre-commit
    // receipts. Replays also demand a fresh observation of the current operation.
    const clock = first(await q`SELECT clock_timestamp()::text AS cutoff`);
    if (typeof clock?.cutoff !== 'string') throw new Error('database clock unavailable');
    const ack = await waitForExactAck(q, response.assignment_id, response.configuration_fingerprint, response.authorization_revision, requestKey, clock.cutoff, dependencies);
    return { ...response, ...ack };
  } catch {
    // A failed receipt lookup must never erase the durable commit fact.
    return { ...response, enabled: null, outcome: 'blocked', runtime_state: 'unavailable', detail: 'activation committed; current executor state is unavailable' };
  }
}

/**
 * The one-shot money-path transaction. SQL constraints/triggers remain final
 * authority; the explicit errors here only give operators actionable outcomes.
 */
export async function activatePropFarm(request: FastActivationRequest, actor: string, q: Query, dependencies: FastActivationDependencies = {}): Promise<FastActivationResponse> {
  const digest = canonicalRequestDigest(request);
  // A committed semantic replay has no external work to re-authorize. Read the
  // durable ledger before Copier preflight so a temporary Copier outage cannot
  // turn a completed request into a false failure. The transaction repeats this
  // check under its advisory lock to close the concurrent-commit race.
  try {
    const prior = first(await q`SELECT live_strategy_id, actor, payload FROM live_strategy_operator_events WHERE request_key=${request.idempotency_key}`);
    const replay = classifyIdempotency(eventIdentity(prior), actor, digest);
    if (replay === 'conflict') {
      return { outcome: 'conflict', committed: false, enabled: false, replayed: false, assignment_id: null, prop_farm_account_id: null, authorization_revision: 0, configuration_fingerprint: null, runtime_state: 'not_loaded', detail: 'idempotency_conflict: idempotency_key belongs to another actor or request' };
    }
    if (replay === 'replay') return withCurrentAck(q, responseFromEvent(prior!, true), request.idempotency_key, dependencies);
  } catch {
    return { outcome: 'blocked', committed: false, enabled: false, replayed: false, assignment_id: null, prop_farm_account_id: null, authorization_revision: 0, configuration_fingerprint: null, runtime_state: 'not_loaded', detail: 'idempotency_lookup_unavailable' };
  }
  let preview: Awaited<ReturnType<typeof preflight>>;
  try {
    // External work intentionally precedes all database locks for a new operation.
    preview = await preflight(q, request, dependencies);
  } catch (error) {
    if (error instanceof ActivationError) return { outcome: error.outcome, committed: false, enabled: false, replayed: false, assignment_id: null, prop_farm_account_id: null, authorization_revision: 0, configuration_fingerprint: null, runtime_state: 'not_loaded', detail: `${error.code}: ${error.message}` };
    return { outcome: 'blocked', committed: false, enabled: false, replayed: false, assignment_id: null, prop_farm_account_id: null, authorization_revision: 0, configuration_fingerprint: null, runtime_state: 'not_loaded', detail: 'preflight_unavailable' };
  }
  let committed: FastActivationResponse;
  try {
    committed = await q.begin(async (tx) => {
      const db = tx as unknown as Query;
      // Lock ordering: durable request key, shared master lock, normalized account identity.
      await db`SELECT pg_advisory_xact_lock(1986, hashtext(${request.idempotency_key}))`;
      const prior = first(await db`SELECT live_strategy_id, actor, payload FROM live_strategy_operator_events WHERE request_key=${request.idempotency_key} FOR UPDATE`);
      const idempotency: IdempotencyClassification = classifyIdempotency(eventIdentity(prior), actor, digest);
      if (idempotency === 'conflict') throw new ActivationError('conflict', 'idempotency_conflict', 'idempotency_key belongs to another actor or request');
      if (idempotency === 'replay') return responseFromEvent(prior!, true);

      await db`SELECT pg_advisory_xact_lock(1944, ${request.sim_account_id})`;
      const master = first(await db`SELECT * FROM sim_accounts WHERE id=${request.sim_account_id} FOR UPDATE`);
      const winner = first(await db`SELECT * FROM winners WHERE id=${request.winner_id} FOR SHARE`);
      if (!master || !bool(master.is_active) || !winner || String(winner.instrument_id) !== preview.route.instrument || Number(master.id) !== Number(preview.master.id)
        || String(master.broker_account_name ?? master.name ?? '').trim() !== preview.route.master
        || ['role', 'environment', 'tradovate_account_id'].some((key) => master[key] !== preview.master[key])) {
        throw new ActivationError('conflict', 'preflight_stale', 'winner or master changed during Copier preflight');
      }

      const accountName = request.account.kind === 'new' ? request.account.account_name : String(preview.pfa!.account_name);
      const firm = request.account.kind === 'new' ? request.account.firm.toLowerCase() : String(preview.pfa!.firm).toLowerCase();
      const normalizedIdentityLockKey = JSON.stringify([firm, accountName.trim().toLowerCase()]);
      await db`SELECT pg_advisory_xact_lock(1986, hashtext(${normalizedIdentityLockKey}))`;
      let pfa: Row | null;
      if (request.account.kind === 'existing') {
        pfa = first(await db`SELECT * FROM prop_farm_accounts WHERE id=${request.account.prop_farm_account_id} FOR UPDATE`);
        if (!pfa || !statusEligible(pfa.status) || !String(pfa.account_name ?? '').trim()) throw new ActivationError('blocked', 'prop_farm_account_ineligible', 'prop-farm account is terminal or changed during preflight');
        if (String(pfa.account_name).trim() !== preview.route.follower || String(pfa.firm).trim().toLowerCase() !== preview.route.firm) {
          throw new ActivationError('conflict', 'preflight_stale', 'prop-farm Copier identity changed during preflight');
        }
      } else {
        const exact = first(await db`SELECT * FROM prop_farm_accounts WHERE lower(trim(firm))=lower(trim(${firm})) AND lower(trim(account_name))=lower(trim(${accountName})) FOR UPDATE`);
        if (exact) {
          // A new purchase request must never silently bind to a possibly
          // different account generation that happens to share its firm/name.
          throw new ActivationError('conflict', 'prop_farm_account_identity_conflict', 'a prop-farm account with this normalized firm and account name already exists; select it explicitly instead');
        } else {
          const account = request.account;
          const profitTargetAmount = getProfitTargetAmount(firm, account.account_size);
          pfa = first(await db`
            INSERT INTO prop_farm_accounts (firm, account_name, account_size, drawdown_type, apex_trail_type, status, eval_cost, activation_cost, eval_start_date, eval_pass_date, pa_activation_date, first_payout_date, notes, current_balance, high_water_mark, profit_target_amount)
            VALUES (${firm}, ${accountName}, ${account.account_size}, ${account.drawdown_type}, ${firm === 'apex' ? (account.drawdown_type.toLowerCase() === 'eod' ? 'eod' : 'intraday') : null}, ${account.status}, ${account.eval_cost ?? null}, ${account.activation_cost ?? null}, ${account.eval_start_date ?? null}, ${account.eval_pass_date ?? null}, ${account.pa_activation_date ?? null}, ${account.first_payout_date ?? null}, ${account.notes ?? null}, ${account.account_size}, ${account.account_size}, ${profitTargetAmount}) RETURNING *
          `);
        }
      }
      if (!pfa) throw new ActivationError('blocked', 'prop_farm_account_create_failed', 'prop-farm account could not be created');
      if (pfa.sim_account_id != null && Number(pfa.sim_account_id) !== request.sim_account_id) throw new ActivationError('conflict', 'pfa_master_conflict', 'prop-farm account is linked to another master');
      const winnerInstrument = textOrNull(winner.instrument_id);
      const winnerStrategyType = textOrNull(winner.strategy_type_id);
      if (!winnerInstrument) throw new ActivationError('conflict', 'preflight_stale', 'winner instrument changed during Copier preflight');
      const sized = validateContractSize(winnerInstrument, request.config.contract_size);
      if (!sized.ok) throw new ActivationError('invalid', sized.code, sized.error);
      const cachedAttributionWouldChange = Number(pfa.sim_account_id) !== request.sim_account_id
        || pfa.winner_id !== request.winner_id || pfa.strategy_type !== winnerStrategyType || pfa.instrument !== winnerInstrument;
      if (cachedAttributionWouldChange) {
        const incumbent = first(await db`SELECT id FROM live_strategies
          WHERE sim_account_id=${request.sim_account_id} AND is_enabled=TRUE AND winner_id<>${request.winner_id}
          FOR UPDATE`);
        if (incumbent) throw new ActivationError('blocked', 'pfa_cached_attribution_conflict', `prop-farm account remains attributed to enabled assignment ${incumbent.id}; disable it before replacing cached attribution`);
      }
      // PFA linkage is always derived from the locked winner/master, never input fields.
      const pfaId = positive(pfa.id);
      if (pfaId === null) throw new ActivationError('blocked', 'prop_farm_account_invalid', 'locked prop-farm account has an invalid identity');
      pfa = first(await db`UPDATE prop_farm_accounts SET sim_account_id=${request.sim_account_id}, winner_id=${request.winner_id}, strategy_type=${winnerStrategyType}, instrument=${winnerInstrument}, updated_at=NOW() WHERE id=${pfaId} RETURNING *`);
      if (!pfa) throw new ActivationError('blocked', 'pfa_update_failed', 'prop-farm account linkage update failed');

      let assignment = first(await db`SELECT * FROM live_strategies WHERE winner_id=${request.winner_id} AND sim_account_id=${request.sim_account_id} FOR UPDATE`);
      if (assignment?.is_enabled === true) throw new ActivationError('conflict', 'assignment_enabled_conflict', 'matching assignment is already enabled; it was not replaced');
      const followerRows = rows(await db`SELECT lower(firm) AS firm, account_size, apex_trail_type
        FROM prop_farm_accounts
        WHERE sim_account_id=${request.sim_account_id}
          AND status IN ('eval','eval_passed','pa_pending','pa_active','funded','payout_received')
        FOR SHARE`);
      const risk = resolveFastActivationRiskLimits({
        followers: followerRows.map((follower) => ({
          firm: typeof follower.firm === 'string' ? follower.firm : null,
          accountSize: positiveFinite(follower.account_size),
          apexTrailType: typeof follower.apex_trail_type === 'string' ? follower.apex_trail_type : null,
        })),
        requestedDailyLossLimit: request.config.daily_loss_limit,
        requestedMaxDrawdown: request.config.max_drawdown,
        existingDailyLossLimit: assignment?.daily_loss_limit,
        existingMaxDrawdown: assignment?.max_drawdown,
      });
      if (!risk.ok) throw new ActivationError('blocked', risk.code, risk.detail);
      if (!assignment) assignment = first(await db`
        INSERT INTO live_strategies (winner_id, sim_account_id, is_enabled, role, contract_size, max_positions, daily_loss_limit, max_drawdown)
        VALUES (${request.winner_id}, ${request.sim_account_id}, FALSE, 'live', ${sized.value}, ${request.config.max_positions}, ${risk.dailyLossLimit}, ${risk.maxDrawdown}) RETURNING *
      `);
      else {
        const existingAssignmentId = positive(assignment.id);
        if (existingAssignmentId === null) throw new ActivationError('blocked', 'assignment_invalid', 'existing assignment has an invalid identity');
        assignment = first(await db`UPDATE live_strategies SET role='live', contract_size=${sized.value}, max_positions=${request.config.max_positions}, daily_loss_limit=${risk.dailyLossLimit}, max_drawdown=${risk.maxDrawdown}, updated_at=NOW() WHERE id=${existingAssignmentId} RETURNING *`);
      }
      if (!assignment) throw new ActivationError('blocked', 'assignment_create_failed', 'disabled assignment could not be created');
      const assignmentId = positive(assignment.id);
      if (assignmentId === null) throw new ActivationError('blocked', 'assignment_invalid', 'assignment has an invalid identity');
      const safety = first(await db`
        SELECT w.instrument_id, live_strategy_gate_codes(ls.id) AS gate_codes,
          live_strategy_activation_eligibility_for_values(ls.id, jsonb_build_object('is_enabled', TRUE)) AS eligibility,
          live_strategy_configuration_snapshot(ls.id) AS snapshot,
          live_strategy_configuration_fingerprint(ls.id) AS fingerprint,
          EXISTS (SELECT 1 FROM live_strategies x JOIN winners wx ON wx.id=x.winner_id WHERE x.sim_account_id=ls.sim_account_id AND x.is_enabled=TRUE AND x.id<>ls.id AND wx.instrument_id=w.instrument_id) AS slot_collision,
          EXISTS (SELECT 1 FROM live_positions p WHERE p.live_strategy_id=ls.id AND p.closed_at IS NULL) OR EXISTS (SELECT 1 FROM live_orders o WHERE o.live_strategy_id=ls.id AND o.status IN ('Sent','Pending','PartiallyFilled','Unknown','Uncertain')) AS exposure,
          (SELECT min_sl_ticks FROM instrument_sl_floor WHERE instrument_id=w.instrument_id) AS min_sl_ticks,
          CASE WHEN jsonb_typeof(w.parameters->'sl_ticks')='number' THEN (w.parameters->>'sl_ticks')::numeric ELSE NULL END AS sl_ticks
        FROM live_strategies ls JOIN winners w ON w.id=ls.winner_id WHERE ls.id=${assignmentId} FOR UPDATE
      `);
      if (!safety || bool(safety.slot_collision)) throw new ActivationError('conflict', 'slot_collision', 'another enabled assignment owns this master/instrument slot');
      if (bool(safety.exposure)) throw new ActivationError('blocked', 'open_exposure', 'assignment has open exposure');
      if (statusEligible(pfa.status) && (positiveFinite(assignment.daily_loss_limit) === null || positiveFinite(assignment.max_drawdown) === null)) {
        throw new ActivationError('blocked', 'risk_limits_blocked', 'real prop-farm seats require positive persisted daily_loss_limit and max_drawdown');
      }
      if (safety.min_sl_ticks == null || safety.sl_ticks == null || Number(safety.sl_ticks) < Number(safety.min_sl_ticks)) throw new ActivationError('blocked', 'stop_floor_blocked', 'stop-loss floor is missing or below the instrument floor');
      const fingerprint = String(safety.fingerprint ?? '');
      if (!/^sha256:[0-9a-f]{64}$/.test(fingerprint)) throw new ActivationError('blocked', 'fingerprint_missing', 'configuration fingerprint is unavailable');
      const gates = gateCodes(safety.gate_codes).filter((gate) => !['assignment_disabled', 'role_not_live'].includes(gate));
      const eligibility = safety.eligibility && typeof safety.eligibility === 'object' ? safety.eligibility as Record<string, unknown> : {};
      let revision = 0;
      let authorizationId: number | null = null;
      // Normal activation must also retire an earlier direct grant so revision 0
      // describes the actual entry policy. All changes roll back on any rejection.
      await db`UPDATE live_strategy_execution_authorizations
        SET revoked_at=NOW(), revoked_by=${actor}, revoked_reason='superseded by fast activation'
        WHERE live_strategy_id=${assignmentId} AND revoked_at IS NULL`;
      if (request.mode === 'normal') {
        if (eligibility.normal_eligible !== true || gates.length > 0) throw new ActivationError('blocked', 'normal_eligibility_blocked', 'normal activation requires strict normal eligibility');
      } else {
        const taxonomy = rows(await db`SELECT gate_code, gate_class, operator_direct_allowed FROM live_strategy_gate_taxonomy WHERE gate_code = ANY(${db.array(gates)})`);
        const forbidden = directForbiddenGates(gates, taxonomy);
        if (forbidden.length) throw new ActivationError('blocked', 'direct_gate_blocked', `operator_direct cannot waive: ${forbidden.join(', ')}`);
        const auth = first(await db`
          INSERT INTO live_strategy_execution_authorizations (live_strategy_id, authorization_revision, idempotency_key, winner_id, sim_account_id, allowed_gate_codes, edge_status_snapshot, execution_status_snapshot, evidence_snapshot, configuration_snapshot, configuration_fingerprint, authorization_tier, actor, reason, expires_at)
          VALUES (${assignmentId}, COALESCE((SELECT max(authorization_revision)+1 FROM live_strategy_execution_authorizations WHERE live_strategy_id=${assignmentId}), 1), ${`${request.idempotency_key}:authorization`}, ${request.winner_id}, ${request.sim_account_id}, ${db.array(gates)}, ${textOrNull(winner.edge_status)}, ${textOrNull(assignment.execution_status)}, ${db.json({ gate_codes: gates })}, ${db.json(jsonValue(safety.snapshot))}, ${fingerprint}, 'operator_direct', ${actor}, ${request.reason!}, NULL) RETURNING id, authorization_revision
        `);
        if (!auth) throw new ActivationError('blocked', 'authorization_create_failed', 'direct authorization could not be created');
        authorizationId = Number(auth.id); revision = Number(auth.authorization_revision);
      }
      const enabled = first(await db`UPDATE live_strategies SET is_enabled=TRUE, updated_at=NOW() WHERE id=${assignmentId} RETURNING id`);
      if (!enabled) throw new ActivationError('blocked', 'enable_failed', 'assignment could not be enabled');
      await db`UPDATE winners SET live_enabled=TRUE WHERE id=${request.winner_id}`;
      await db`INSERT INTO live_strategy_operator_events (live_strategy_id, authorization_id, action, actor, reason, request_key, payload) VALUES (${assignmentId}, ${authorizationId}, ${request.mode === 'normal' ? 'activate_normal' : 'activate_direct'}, ${actor}, ${request.reason ?? 'Fast normal activation'}, ${request.idempotency_key}, ${db.json({ request: jsonValue(request), request_digest: digest, prop_farm_account_id: Number(pfa.id), authorization_revision: revision, configuration_fingerprint: fingerprint, mode: request.mode, route: preview.route })})`;
      return { outcome: 'waiting_for_executor', committed: true, enabled: true, replayed: false, assignment_id: assignmentId, prop_farm_account_id: Number(pfa.id), authorization_revision: revision, configuration_fingerprint: fingerprint, runtime_state: 'not_loaded' };
    });
  } catch (error) {
    if (error instanceof ActivationError) return { outcome: error.outcome, committed: false, enabled: false, replayed: false, assignment_id: null, prop_farm_account_id: null, authorization_revision: 0, configuration_fingerprint: null, runtime_state: 'not_loaded', detail: `${error.code}: ${error.message}` };
    const code = typeof error === 'object' && error && 'code' in error ? String((error as { code?: unknown }).code) : '';
    return { outcome: code === '23505' ? 'conflict' : 'blocked', committed: false, enabled: false, replayed: false, assignment_id: null, prop_farm_account_id: null, authorization_revision: 0, configuration_fingerprint: null, runtime_state: 'not_loaded', detail: code === '23505' ? 'unique_conflict' : 'database_policy_blocked' };
  }
  return withCurrentAck(q, committed, request.idempotency_key, dependencies);
}
