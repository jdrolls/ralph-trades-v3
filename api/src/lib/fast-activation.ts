import type postgres from 'postgres';
import type { SQL } from '../db';
import { canonicalRequestDigest, classifyIdempotency, type FastActivationRequest, type IdempotencyClassification } from './fast-activation-contract';
import { verifyServerCopierRoute, type CopierCoverage } from './copier-coverage';
import { classifyDirectGates, PRODUCT_NOT_PERMISSIONED, productPermissionRefusal } from './operator-activation-policy';
import { getProfitTargetAmount, type SeatFollower } from './firm-rules';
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
  /** Post-commit diagnostics are bounded so they cannot consume the ACK budget. */
  telemetryTimeoutMs?: number;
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
  | {
    ok: true;
    dailyLossLimit: number | null;
    maxDrawdown: number | null;
    source: 'requested' | 'existing' | 'absent';
  }
  | {
    ok: false;
    code: 'apex_trail_type_required' | 'existing_risk_limit_negative' | 'existing_risk_limit_invalid' | 'requested_risk_limit_nonfinite';
    detail: string;
  };

type ExistingRiskLimit =
  | { valid: true; value: number | null }
  | { valid: false };

function resolveExistingRiskLimit(value: unknown): ExistingRiskLimit {
  if (value === null || value === undefined) return { valid: true, value: null };
  try {
    const numeric = Number(value);
    return Number.isFinite(numeric) ? { valid: true, value: numeric } : { valid: false };
  } catch {
    return { valid: false };
  }
}

function finiteOrNull(value: unknown): number | null {
  if (value === null || value === undefined) return null;
  const number = Number(value);
  return Number.isFinite(number) ? number : null;
}

/**
 * Selects only explicitly configured limits. Firm-model outputs are telemetry,
 * not activation authority: they must never resize or tighten a strategy. A
 * requested positive DLL wins unchanged; otherwise the persisted literal is
 * retained (including 0), and absence is stored as NULL. Negative persisted
 * values are rejected only when selected; a requested replacement repairs the
 * field rather than carrying its stale value forward. MDD is likewise
 * preserved/optional rather than inferred.
 */
export function resolveFastActivationRiskLimits(args: {
  followers: SeatFollower[];
  requestedDailyLossLimit?: number;
  requestedMaxDrawdown?: number;
  existingDailyLossLimit?: unknown;
  existingMaxDrawdown?: unknown;
}): RiskLimitResolution {
  const requestedDailyLossLimit = args.requestedDailyLossLimit;
  const requestedMaxDrawdown = args.requestedMaxDrawdown;
  if ((requestedDailyLossLimit !== undefined && !Number.isFinite(requestedDailyLossLimit))
    || (requestedMaxDrawdown !== undefined && !Number.isFinite(requestedMaxDrawdown))) {
    return {
      ok: false,
      code: 'requested_risk_limit_nonfinite',
      detail: 'requested daily_loss_limit or max_drawdown must be finite',
    };
  }

  const existingDailyLossLimit = resolveExistingRiskLimit(args.existingDailyLossLimit);
  const existingMaxDrawdown = resolveExistingRiskLimit(args.existingMaxDrawdown);
  // A request owns only its selected field. It may repair malformed stored
  // data there, but an unrequested malformed field must never be nullified by
  // the activation update.
  if ((requestedDailyLossLimit === undefined && !existingDailyLossLimit.valid)
    || (requestedMaxDrawdown === undefined && !existingMaxDrawdown.valid)) {
    return {
      ok: false,
      code: 'existing_risk_limit_invalid',
      detail: 'selected existing daily_loss_limit or max_drawdown must be finite numeric',
    };
  }
  const dailyLossLimit = requestedDailyLossLimit === undefined
    ? (existingDailyLossLimit.valid ? existingDailyLossLimit.value : null)
    : requestedDailyLossLimit;
  const maxDrawdown = requestedMaxDrawdown === undefined
    ? (existingMaxDrawdown.valid ? existingMaxDrawdown.value : null)
    : requestedMaxDrawdown;
  if ((dailyLossLimit !== null && dailyLossLimit < 0)
    || (maxDrawdown !== null && maxDrawdown < 0)) {
    return {
      ok: false,
      code: 'existing_risk_limit_negative',
      detail: 'existing daily_loss_limit or max_drawdown cannot be negative',
    };
  }
  // Apex trail type remains structural account metadata. It is unrelated to
  // whether a model-derived limit should veto this activation.
  if (args.followers.some((follower) => follower.firm?.trim().toLowerCase() === 'apex'
      && !['eod', 'intraday'].includes(follower.apexTrailType?.trim().toLowerCase() ?? ''))) {
    return {
      ok: false,
      code: 'apex_trail_type_required',
      detail: 'every Apex follower needs an explicit eod or intraday trail type before activation',
    };
  }
  const requested = args.requestedDailyLossLimit !== undefined || args.requestedMaxDrawdown !== undefined;
  const existing = args.existingDailyLossLimit !== undefined || args.existingMaxDrawdown !== undefined;
  return {
    ok: true,
    dailyLossLimit,
    maxDrawdown,
    source: requested ? 'requested' : existing ? 'existing' : 'absent',
  };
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

export function stopFloorProxyRisk(slTicks: unknown, floorTicks: unknown): boolean {
  const stop = finiteOrNull(slTicks);
  const floor = finiteOrNull(floorTicks);
  return stop === null || floor === null || stop < floor;
}

export const POST_COMMIT_TELEMETRY_TIMEOUT_MS = 1_500;

export type OptionalTelemetryResult<T> =
  | { status: 'success'; value: T }
  | { status: 'timeout' }
  | { status: 'unavailable' };

/**
 * Await optional post-commit telemetry only for its finite response budget.
 * Never cancel a query from the shared API pool: PostgreSQL CancelRequest is
 * asynchronous, so a backend reused after this optional query completes could
 * have an unrelated request or transaction cancelled. The database's statement
 * timeout bounds the physical query; the rejection handler remains attached
 * after this response deadline so late failures cannot become unhandled.
 */
export function awaitOptionalTelemetry<T>(
  query: PromiseLike<T>,
  timeoutMs = POST_COMMIT_TELEMETRY_TIMEOUT_MS,
): Promise<OptionalTelemetryResult<T>> {
  const deadlineMs = Number.isFinite(timeoutMs)
    ? Math.max(1, Math.min(Math.floor(timeoutMs), 2_000))
    : POST_COMMIT_TELEMETRY_TIMEOUT_MS;
  return new Promise((resolve) => {
    let settled = false;
    const finish = (result: OptionalTelemetryResult<T>) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      resolve(result);
    };
    const timer = setTimeout(() => {
      if (settled) return;
      finish({ status: 'timeout' });
    }, deadlineMs);
    Promise.resolve(query).then(
      (value) => finish({ status: 'success', value }),
      () => finish({ status: 'unavailable' }),
    );
  });
}

/**
 * The instrument stop floor is a diagnostic proxy, not activation authority.
 * This lookup intentionally runs after the activation transaction commits and
 * swallows its own failures: telemetry must not veto, roll back, or alter an
 * idempotent activation outcome.
 */
export async function warnStopFloorProxyRisk(
  q: Query,
  assignmentId: number,
  activationPath: 'fast_activation' | 'assignment_activation' | 'direct_enable',
  telemetryTimeoutMs?: number,
): Promise<void> {
  try {
    const telemetry = await awaitOptionalTelemetry(q`
      SELECT ls.sim_account_id, w.id AS winner_id, w.instrument_id,
             CASE WHEN jsonb_typeof(w.parameters->'sl_ticks') = 'number'
                  THEN (w.parameters->>'sl_ticks')::numeric ELSE NULL END AS sl_ticks,
             f.min_sl_ticks AS floor
      FROM live_strategies ls
      JOIN winners w ON w.id = ls.winner_id
      LEFT JOIN instrument_sl_floor f ON f.instrument_id = w.instrument_id
      WHERE ls.id = ${assignmentId}
    `, telemetryTimeoutMs);
    if (telemetry.status === 'timeout') {
      console.error('seat_enable_stop_floor_proxy_telemetry_timeout', {
        live_strategy_id: assignmentId,
        activation_path: activationPath,
        deadline_ms: Number.isFinite(telemetryTimeoutMs)
          ? Math.max(1, Math.min(Math.floor(telemetryTimeoutMs!), 2_000))
          : POST_COMMIT_TELEMETRY_TIMEOUT_MS,
      });
      return;
    }
    if (telemetry.status === 'unavailable') {
      console.error('seat_enable_stop_floor_proxy_telemetry_unavailable', {
        live_strategy_id: assignmentId,
        activation_path: activationPath,
      });
      return;
    }
    const row = first(telemetry.value);
    if (!row) {
      console.error('seat_enable_stop_floor_proxy_telemetry_unavailable', {
        live_strategy_id: assignmentId,
        activation_path: activationPath,
        reason: 'assignment_missing',
      });
      return;
    }
    const stop = finiteOrNull(row.sl_ticks);
    const floor = finiteOrNull(row.floor);
    if (stop === null || floor === null) {
      console.error('seat_enable_stop_floor_proxy_telemetry_unavailable', {
        live_strategy_id: assignmentId,
        activation_path: activationPath,
        winnerId: row.winner_id ?? null,
        sim_account_id: row.sim_account_id ?? null,
        instrumentId: row.instrument_id ?? null,
        sl_ticks: stop,
        instrument_floor_ticks: floor,
        reason: 'stop_or_floor_unavailable',
      });
      return;
    }
    if (!stopFloorProxyRisk(stop, floor)) return;
    console.error('🚨 seat_enable_stop_floor_proxy_broker_rejection_risk', {
      live_strategy_id: assignmentId,
      activation_path: activationPath,
      winnerId: row.winner_id ?? null,
      sim_account_id: row.sim_account_id ?? null,
      instrumentId: row.instrument_id ?? null,
      sl_ticks: stop,
      instrument_floor_ticks: floor,
      note: 'model stop floor is observational; broker rejection remains visible and activation is not widened',
    });
  } catch {
    // Keep unexpected telemetry processing failures observable without making
    // the already-committed activation result fail.
    console.error('seat_enable_stop_floor_proxy_telemetry_unavailable', {
      live_strategy_id: assignmentId,
      activation_path: activationPath,
    });
  }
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

async function currentAckCutoff(q: Query): Promise<string> {
  const clock = first(await q`SELECT clock_timestamp()::text AS cutoff`);
  if (typeof clock?.cutoff !== 'string') throw new Error('database clock unavailable');
  return clock.cutoff;
}

async function withCurrentAck(q: Query, response: FastActivationResponse, requestKey: string, dependencies: FastActivationDependencies, committedCutoff?: string | null): Promise<FastActivationResponse> {
  if (!response.assignment_id || !response.configuration_fingerprint) return response;
  try {
    // Database time preserves microsecond precision and excludes all pre-commit
    // receipts. Replays also demand a fresh observation of the current operation.
    const cutoff = committedCutoff === undefined ? await currentAckCutoff(q) : committedCutoff;
    if (!cutoff) throw new Error('database clock unavailable');
    const ack = await waitForExactAck(q, response.assignment_id, response.configuration_fingerprint, response.authorization_revision, requestKey, cutoff, dependencies);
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
      // Do not derive risk limits from these rows. They are read solely to
      // retain the independent Apex trail-type structural validation.
      const followerRows = rows(await db`SELECT lower(firm) AS firm, account_size, apex_trail_type
        FROM prop_farm_accounts
        WHERE sim_account_id=${request.sim_account_id}
          AND status IN ('eval','eval_passed','pa_pending','pa_active','funded','payout_received')
        FOR SHARE`);
      const risk = resolveFastActivationRiskLimits({
        followers: followerRows.map((follower) => ({
          firm: typeof follower.firm === 'string' ? follower.firm : null,
          accountSize: finiteOrNull(follower.account_size),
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
          live_strategy_product_permission_denials(ls.winner_id, ls.sim_account_id) AS product_denials,
          live_strategy_configuration_snapshot(ls.id) AS snapshot,
          live_strategy_configuration_fingerprint(ls.id) AS fingerprint,
          EXISTS (SELECT 1 FROM live_strategies x JOIN winners wx ON wx.id=x.winner_id WHERE x.sim_account_id=ls.sim_account_id AND x.is_enabled=TRUE AND x.id<>ls.id AND wx.instrument_id=w.instrument_id) AS slot_collision,
          EXISTS (SELECT 1 FROM live_positions p WHERE p.live_strategy_id=ls.id AND p.closed_at IS NULL) OR EXISTS (SELECT 1 FROM live_orders o WHERE o.live_strategy_id=ls.id AND o.status IN ('Sent','Pending','PartiallyFilled','Unknown','Uncertain')) AS exposure
        FROM live_strategies ls JOIN winners w ON w.id=ls.winner_id WHERE ls.id=${assignmentId} FOR UPDATE
      `);
      if (!safety || bool(safety.slot_collision)) throw new ActivationError('conflict', 'slot_collision', 'another enabled assignment owns this master/instrument slot');
      if (bool(safety.exposure)) throw new ActivationError('blocked', 'open_exposure', 'assignment has open exposure');
      const fingerprint = String(safety.fingerprint ?? '');
      if (!/^sha256:[0-9a-f]{64}$/.test(fingerprint)) throw new ActivationError('blocked', 'fingerprint_missing', 'configuration fingerprint is unavailable');
      const gates = gateCodes(safety.gate_codes).filter((gate) => !['assignment_disabled', 'role_not_live'].includes(gate));
      const eligibility = safety.eligibility && typeof safety.eligibility === 'object' ? safety.eligibility as Record<string, unknown> : {};
      // #2200: entitlement is non-waivable in both modes; name it before the
      // generic normal-eligibility / database-policy refusals.
      const productRefusal = productPermissionRefusal(safety.product_denials);
      if (productRefusal) throw new ActivationError('blocked', PRODUCT_NOT_PERMISSIONED, productRefusal);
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
  // Anchor receipt freshness immediately after commit. Optional diagnostic
  // telemetry may take longer than an executor's first valid acknowledgement.
  let committedCutoff: string | null = null;
  try { committedCutoff = await currentAckCutoff(q); } catch { /* withCurrentAck reports unavailable */ }
  if (!committed.replayed && committed.assignment_id) {
    await warnStopFloorProxyRisk(q, committed.assignment_id, 'fast_activation', dependencies.telemetryTimeoutMs);
  }
  return withCurrentAck(q, committed, request.idempotency_key, dependencies, committedCutoff);
}
