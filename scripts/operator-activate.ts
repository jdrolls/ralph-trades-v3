#!/usr/bin/env bun
/**
 * Direct, assignment-scoped operator activation (#1963).
 *
 * This file deliberately keeps argument parsing, gate classification, and the
 * result contract independent from Postgres. The Copier route is verified
 * before the money-path transaction, executor acknowledgement is bounded
 * after commit, and both outcomes are recorded in append-only history.
 * Research state is never rewritten by this command.
 */

import { spawn } from 'node:child_process';
import { canonicalJson, classifyDirectGates, sha256Fingerprint } from '../api/src/lib/operator-activation-policy.ts';
import { parseFastActivation } from '../api/src/lib/fast-activation-contract.ts';
import {
  activatePropFarm,
  awaitOptionalTelemetry,
  POST_COMMIT_TELEMETRY_TIMEOUT_MS,
  resolveFastActivationRiskLimits,
} from '../api/src/lib/fast-activation.ts';
import type { FastActivationRequest } from '../api/src/lib/fast-activation-contract.ts';
import type { CopierCoverage } from '../api/src/lib/copier-coverage.ts';
import type { SQL } from '../api/src/db.ts';

// Preserve the CLI's public helper contract while sharing the non-CLI policy
// core used by the attended HTTP operation.
export { canonicalJson, classifyDirectGates, sha256Fingerprint } from '../api/src/lib/operator-activation-policy.ts';
import { existsSync } from 'node:fs';
import { hostname, userInfo } from 'node:os';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';

export type ActivationVerdict =
  | 'activated'
  | 'activated_with_warnings'
  | 'blocked_operational'
  | 'input_error'
  | 'timeout';

export type OperatorOptions = {
  strategy: string;
  master: string;
  follower: string;
  firm: string;
  authorize: true;
  replace: boolean;
  reason: string;
  actor: string;
  timeoutSeconds: number;
  copierXmlFile?: string | null;
};

export type ParseResult = { ok: true; value: OperatorOptions } | { ok: false; error: string };

export type ActivationResult = {
  verdict: ActivationVerdict;
  enabled: boolean | null;
  contractSize?: number;
  assignmentId: number | null;
  simAccountId: number | null;
  propFarmAccountId: number | null;
  authorizationRevision: number | null;
  route: { master: string; instrument: string; follower: string };
  runtimeAcknowledged: boolean;
  warnings: string[];
  operationalState: string[];
  nextAction: string;
};

const DEFAULT_TIMEOUT_SECONDS = 45;
const MAX_TIMEOUT_SECONDS = 59;
const DEFAULT_REASON = 'Direct operator activation';
const DEFAULT_ACTOR = `${userInfo().username}@${hostname()}`;

function clean(value: string): string { return value.trim(); }

export function parseOperatorArgs(argv: readonly string[]): ParseResult {
  const values = new Map<string, string | boolean>();
  const flags = new Set(['authorize', 'replace']);
  const known = new Set([
    'strategy', 'master', 'follower', 'firm', 'authorize', 'replace', 'reason', 'actor',
    'timeout-seconds', 'copier-xml-file',
  ]);
  for (let i = 0; i < argv.length; i += 1) {
    const token = argv[i];
    if (!token.startsWith('--')) return { ok: false, error: `unexpected argument: ${token}` };
    const eq = token.indexOf('=');
    const name = (eq >= 0 ? token.slice(2, eq) : token.slice(2)).trim();
    if (!known.has(name)) return { ok: false, error: `unknown option: --${name}` };
    if (values.has(name)) return { ok: false, error: `duplicate option: --${name}` };
    if (flags.has(name)) {
      if (eq >= 0) return { ok: false, error: `--${name} does not take a value` };
      values.set(name, true);
      continue;
    }
    const value = eq >= 0 ? token.slice(eq + 1) : argv[++i];
    if (value === undefined || value.startsWith('--')) return { ok: false, error: `missing value for --${name}` };
    values.set(name, value);
  }
  const required = ['strategy', 'master', 'follower', 'firm'];
  for (const key of required) {
    const value = values.get(key);
    if (typeof value !== 'string' || !clean(value)) return { ok: false, error: `--${key} is required` };
  }
  if (values.get('authorize') !== true) return { ok: false, error: '--authorize is required' };
  const timeoutRaw = values.get('timeout-seconds');
  const timeout = timeoutRaw === undefined ? DEFAULT_TIMEOUT_SECONDS : Number(timeoutRaw);
  if (!Number.isInteger(timeout) || timeout < 1 || timeout > MAX_TIMEOUT_SECONDS) {
    return { ok: false, error: `--timeout-seconds must be an integer from 1 to ${MAX_TIMEOUT_SECONDS}` };
  }
  const actor = clean(String(values.get('actor') ?? process.env.RALPH_OPERATOR_ACTOR ?? DEFAULT_ACTOR));
  if (!actor || actor.length > 200) return { ok: false, error: '--actor must be non-empty and at most 200 characters' };
  const reason = clean(String(values.get('reason') ?? DEFAULT_REASON));
  if (!reason || reason.length > 2000) return { ok: false, error: '--reason must be non-empty and at most 2000 characters' };
  return {
    ok: true,
    value: {
      strategy: clean(String(values.get('strategy'))),
      master: clean(String(values.get('master'))),
      follower: clean(String(values.get('follower'))),
      firm: clean(String(values.get('firm'))).toLowerCase(),
      authorize: true,
      replace: values.get('replace') === true,
      reason,
      actor,
      timeoutSeconds: timeout,
      copierXmlFile: values.get('copier-xml-file') === undefined ? null : clean(String(values.get('copier-xml-file'))),
    },
  };
}

export function inputErrorResult(message: string): ActivationResult {
  return {
    verdict: 'input_error', enabled: false, assignmentId: null, simAccountId: null, propFarmAccountId: null,
    authorizationRevision: null, route: { master: '', instrument: '', follower: '' },
    runtimeAcknowledged: false, warnings: [], operationalState: [message], nextAction: message,
  };
}

export function resolveUnique<T>(rows: readonly T[], label: string):
  | { ok: true; row: T }
  | { ok: false; error: string } {
  if (rows.length === 1) return { ok: true, row: rows[0] };
  if (rows.length === 0) return { ok: false, error: `${label} was not found` };
  return { ok: false, error: `${label} is ambiguous: ${rows.length} exact case-insensitive matches` };
}

export type { DirectGateTaxonomyRow } from '../api/src/lib/operator-activation-policy.ts';

export function evidenceStatusWarnings(edgeStatus: unknown, executionStatus: unknown): string[] {
  const warnings: string[] = [];
  if (typeof edgeStatus === 'string' && edgeStatus.trim() && edgeStatus !== 'edge_validated') {
    const warning = `research_edge_status:${edgeStatus}`;
    if (!warnings.includes(warning)) warnings.push(warning);
  }
  if (typeof executionStatus === 'string' && executionStatus.trim()
      && !['execution_verified', 'grandfathered'].includes(executionStatus)) {
    const warning = `execution_evidence_status:${executionStatus}`;
    if (!warnings.includes(warning)) warnings.push(warning);
  }
  return [...new Set(warnings)].sort();
}


function resultBase(options: OperatorOptions): ActivationResult {
  return {
    verdict: 'blocked_operational', enabled: false, assignmentId: null, simAccountId: null, propFarmAccountId: null,
    authorizationRevision: null,
    route: { master: options.master, instrument: '', follower: options.follower },
    runtimeAcknowledged: false, warnings: [], operationalState: [], nextAction: '',
  };
}

type Row = Record<string, any>;
type DbClient = { unsafe: (query: string, values?: readonly unknown[]) => Promise<Row[]>; end?: () => Promise<void> };
type TxClient = DbClient & { begin?: unknown };

function quoteIdentifier(identifier: string): string {
  if (!/^[a-z_][a-z0-9_]*$/i.test(identifier)) throw new Error(`unsafe identifier: ${identifier}`);
  return `"${identifier}"`;
}

async function columns(db: DbClient, table: string): Promise<Set<string>> {
  const rows = await db.unsafe(
    `SELECT column_name FROM information_schema.columns WHERE table_schema='public' AND table_name=$1`,
    [table],
  );
  return new Set(rows.map((row) => String(row.column_name)));
}

async function queryOne(db: DbClient, query: string, values: readonly unknown[] = []): Promise<Row | null> {
  const rows = await db.unsafe(query, values);
  return rows[0] ?? null;
}

async function tableExists(db: DbClient, table: string): Promise<boolean> {
  return Boolean(await queryOne(db,
    `SELECT 1 AS present FROM information_schema.tables WHERE table_schema='public' AND table_name=$1`, [table]));
}

function safeNumber(value: unknown): number | null {
  if (value === null || value === undefined || value === '') return null;
  const number = Number(value);
  return Number.isFinite(number) ? number : null;
}

export function assertLegacyAssignmentRiskLimits(row: Row): void {
  const limits = resolveFastActivationRiskLimits({
    followers: [],
    existingDailyLossLimit: row.daily_loss_limit,
    existingMaxDrawdown: row.max_drawdown,
  });
  if (!limits.ok) {
    throw Object.assign(new Error(limits.detail), { code: 'blocked_operational', riskCode: limits.code });
  }
}

export async function observeLegacyStopFloorProxy(
  db: DbClient, instrument: string, stopTicks: unknown,
  timeoutMs = POST_COMMIT_TELEMETRY_TIMEOUT_MS,
): Promise<string | null> {
  const stop = safeNumber(stopTicks);
  if (stop === null) return 'stop_floor_proxy:sl_ticks_unavailable;broker_rejection_risk';
  try {
    const telemetry = await awaitOptionalTelemetry(
      db.unsafe('SELECT min_sl_ticks FROM instrument_sl_floor WHERE instrument_id=$1', [instrument]),
      timeoutMs,
    );
    if (telemetry.status === 'timeout') return 'stop_floor_proxy:floor_lookup_timeout;broker_rejection_risk';
    if (telemetry.status === 'unavailable') return 'stop_floor_proxy:floor_lookup_failed;broker_rejection_risk';
    const floor = safeNumber(telemetry.value[0]?.min_sl_ticks);
    if (floor === null) return 'stop_floor_proxy:floor_unavailable;broker_rejection_risk';
    return stop < floor ? 'stop_floor_proxy:below_instrument_floor;broker_rejection_risk' : null;
  } catch {
    return 'stop_floor_proxy:floor_lookup_failed;broker_rejection_risk';
  }
}

function parseJsonLine(output: string): Row | null {
  const lines = output.trim().split(/\r?\n/).reverse();
  for (const line of lines) {
    try {
      const parsed = JSON.parse(line);
      if (parsed && typeof parsed === 'object') return parsed;
    } catch { /* output is deliberately not surfaced; try the next line */ }
  }
  return null;
}

function safeCopierFailure(parsed: Row | null, code: number | null): string {
  const raw = typeof parsed?.fatal === 'string'
    ? parsed.fatal
    : `copier coverage blocked (exit ${code ?? 1})`;
  return raw.replace(/:\/\/[^@\s]+@/g, '://***@').slice(0, 500);
}

export async function runCopierCoverage(options: {
  master: string; instrument: string; follower: string; firm: string; timeoutMs?: number;
  xmlFile?: string | null;
  spawnImpl?: typeof spawn;
}): Promise<{ ok: boolean; route?: Row; detail: string }> {
  const repoRoot = dirname(dirname(fileURLToPath(import.meta.url)));
  const enginePython = join(repoRoot, 'engine', '.venv', 'bin', 'python3');
  const python = existsSync(enginePython) ? enginePython : 'python3';
  const commandArgs = [join(repoRoot, 'scripts', 'copier_coverage_reconcile.py'),
    '--check-seat', options.master, '--check-instrument', options.instrument,
    '--check-follower', options.follower, '--check-firm', options.firm, '--json',
    ...(options.xmlFile ? ['--xml-file', options.xmlFile] : [])];
  const child = (options.spawnImpl ?? spawn)(python, commandArgs,
  {
    cwd: repoRoot,
    stdio: ['ignore', 'pipe', 'ignore'],
    env: {
      ...process.env,
      DATABASE_URL: process.env.DATABASE_URL ?? 'postgres://ralph:ralph@127.0.0.1:5432/ralph',
    },
  });
  const timeoutMs = options.timeoutMs ?? 20_000;
  return await new Promise((resolve) => {
    let stdout = '';
    let settled = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const finish = (value: { ok: boolean; route?: Row; detail: string }) => {
      if (settled) return;
      settled = true;
      if (timer) clearTimeout(timer);
      resolve(value);
    };
    child.stdout?.on('data', (chunk: Buffer) => { stdout += chunk.toString(); });
    child.on('error', () => finish({ ok: false, detail: 'copier coverage command could not be started' }));
    child.on('close', (code) => {
      const parsed = parseJsonLine(stdout);
      const route = parsed?.route;
      const exact = parsed?.verdict === 'mirrorable' && route?.requested_master === options.master
        && String(route?.follower ?? '').toLowerCase() === options.follower.toLowerCase()
        && route?.follower_on === true
        && typeof route?.resolved_contract === 'string'
        && route.resolved_contract.trim().length > 0;
      finish(exact
        ? { ok: true, route, detail: 'exact copier route verified' }
        : { ok: false, detail: code === null ? 'copier coverage timed out' : safeCopierFailure(parsed, code) });
    });
    timer = setTimeout(() => { child.kill('SIGTERM'); finish({ ok: false, detail: 'copier coverage timed out' }); }, timeoutMs);
  });
}

async function insertRow(db: DbClient, table: string, values: Record<string, unknown>): Promise<Row> {
  const names = Object.keys(values);
  const placeholders = names.map((_, index) => `$${index + 1}`);
  const result = await db.unsafe(
    `INSERT INTO ${quoteIdentifier(table)} (${names.map(quoteIdentifier).join(',')}) VALUES (${placeholders.join(',')}) RETURNING *`,
    names.map((name) => values[name]),
  );
  if (!result[0]) throw new Error(`insert into ${table} returned no row`);
  return result[0];
}

function asArray(value: unknown): string[] { return Array.isArray(value) ? value.map(String) : []; }

function positiveNumber(value: unknown): number | null {
  const number = Number(value);
  return Number.isFinite(number) && number > 0 ? number : null;
}

/**
 * Thin attended-CLI adapter over the same #1986 domain transaction as the
 * dashboard. `--replace` retains the established legacy replacement workflow:
 * it has distinct, explicit incumbent-disable semantics that the one-switch
 * HTTP contract intentionally does not expose.
 */
export async function activateOperator(options: OperatorOptions, db: DbClient): Promise<ActivationResult> {
  if (options.replace) return activateOperatorLegacy(options, db);
  const result = resultBase(options);
  try {
    if (!options.authorize) return inputErrorResult('--authorize is required');
    const masterResolution = resolveUnique(await db.unsafe(`SELECT id, name, broker_account_name FROM sim_accounts
      WHERE lower(name)=lower($1) OR lower(coalesce(broker_account_name,''))=lower($1) ORDER BY id`, [options.master]), 'master');
    if (!masterResolution.ok) return inputErrorResult(masterResolution.error);
    const master = masterResolution.row;
    const simAccountId = Number(master.id);
    if (!Number.isSafeInteger(simAccountId) || simAccountId <= 0) return inputErrorResult('resolved master has an invalid identity');
    const byUuid = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(options.strategy);
    const winnerRows = byUuid
      ? await db.unsafe(`SELECT w.id, w.instrument_id, w.edge_status,
          ls.id AS assignment_id, ls.is_enabled, ls.updated_at::text AS assignment_updated_at, ls.contract_size AS assignment_contract_size, ls.max_positions, ls.daily_loss_limit, ls.max_drawdown, ls.execution_status
          FROM winners w
          LEFT JOIN live_strategies ls ON ls.winner_id=w.id AND ls.sim_account_id=$2
          WHERE w.id=$1`, [options.strategy, simAccountId])
      : await db.unsafe(`SELECT w.id, w.instrument_id, w.edge_status,
          ls.id AS assignment_id, ls.is_enabled, ls.updated_at::text AS assignment_updated_at, ls.contract_size AS assignment_contract_size, ls.max_positions, ls.daily_loss_limit, ls.max_drawdown, ls.execution_status
          FROM winners w
          LEFT JOIN live_strategies ls ON ls.winner_id=w.id AND ls.sim_account_id=$2
          WHERE lower(w.name)=lower($1) ORDER BY w.id`, [options.strategy, simAccountId]);
    const winnerResolution = resolveUnique(winnerRows, 'strategy');
    if (!winnerResolution.ok) return inputErrorResult(winnerResolution.error);
    const followerResolution = resolveUnique(await db.unsafe(`SELECT id, account_name, firm FROM prop_farm_accounts
      WHERE lower(coalesce(account_name,''))=lower($1) AND lower(firm)=lower($2) ORDER BY id`, [options.follower, options.firm]), 'follower account');
    if (!followerResolution.ok) return inputErrorResult(followerResolution.error);
    const winner = winnerResolution.row;
    const follower = followerResolution.row;
    // Match the legacy executor's one-contract default. Research sizing is not
    // an attended instruction to increase live exposure. Preserve configured sizes.
    const contractSize = positiveNumber(winner.assignment_contract_size) ?? 1;
    const propFarmAccountId = Number(follower.id);
    if (!Number.isSafeInteger(propFarmAccountId) || propFarmAccountId <= 0) {
      return inputErrorResult('resolved follower has an invalid identity');
    }
    let request: FastActivationRequest = {
      idempotency_key: `operator-activate:${sha256Fingerprint({ generation: winner.assignment_updated_at ?? 'new', actor: options.actor, reason: options.reason, winner: winner.id, master: simAccountId, follower: propFarmAccountId, firm: options.firm, contractSize, maxPositions: positiveNumber(winner.max_positions) ?? 1, dailyLossLimit: positiveNumber(winner.daily_loss_limit), maxDrawdown: positiveNumber(winner.max_drawdown) })}`,
      winner_id: String(winner.id),
      sim_account_id: simAccountId,
      account: { kind: 'existing', prop_farm_account_id: propFarmAccountId },
      config: {
        contract_size: contractSize,
        max_positions: Math.max(1, Math.min(10, Math.trunc(positiveNumber(winner.max_positions) ?? 1))),
        ...(positiveNumber(winner.daily_loss_limit) !== null ? { daily_loss_limit: positiveNumber(winner.daily_loss_limit)! } : {}),
        ...(positiveNumber(winner.max_drawdown) !== null ? { max_drawdown: positiveNumber(winner.max_drawdown)! } : {}),
      },
      mode: 'operator_direct', reason: options.reason, direct_confirmation: true,
    };
    if (winner.is_enabled === true) {
      const events = await db.unsafe(`SELECT actor, payload FROM live_strategy_operator_events
        WHERE live_strategy_id=$1 AND action IN ('activate_normal','activate_direct') ORDER BY id DESC LIMIT 1`, [winner.assignment_id]);
      const event = events[0];
      const payload = event?.payload as Record<string, unknown> | undefined;
      const prior = parseFastActivation(payload?.request);
      if (event?.actor !== options.actor || !prior.ok || prior.value.winner_id !== String(winner.id)
        || prior.value.sim_account_id !== simAccountId || prior.value.account.kind !== 'existing'
        || prior.value.account.prop_farm_account_id !== propFarmAccountId
        || prior.value.mode !== 'operator_direct' || prior.value.reason !== options.reason) {
        return inputErrorResult('assignment already enabled by a different operation; inspect its receipt or explicitly disable it before a new activation');
      }
      request = prior.value;
    }
    let resolvedContract = String(winner.instrument_id ?? '');
    const response = await activatePropFarm(request, options.actor, db as unknown as SQL, {
      acknowledgementTimeoutMs: options.timeoutSeconds * 1_000,
      preflight: async (route): Promise<CopierCoverage> => {
        const coverage = await runCopierCoverage({ ...route, xmlFile: options.copierXmlFile, timeoutMs: Math.min(15_000, options.timeoutSeconds * 1_000) });
        if (!coverage.ok || !coverage.route) return { ok: false, detail: coverage.detail };
        resolvedContract = String(coverage.route.resolved_contract ?? resolvedContract);
        return { ok: true, route: coverage.route };
      },
    });
    result.contractSize = request.config.contract_size;
    result.assignmentId = response.assignment_id;
    result.simAccountId = simAccountId;
    result.propFarmAccountId = response.prop_farm_account_id ?? propFarmAccountId;
    result.authorizationRevision = response.authorization_revision || null;
    result.route = { master: String(master.broker_account_name ?? master.name ?? options.master), instrument: resolvedContract, follower: String(follower.account_name ?? options.follower) };
    result.warnings.push(...evidenceStatusWarnings(winner.edge_status, winner.execution_status));
    result.enabled = response.enabled;
    if (response.outcome === 'loaded') return finalizePostCommitResult(result, { acknowledged: true, timeout: false, state: 'loaded' });
    if (response.outcome === 'waiting_for_executor' || response.outcome === 'ack_timeout') return finalizePostCommitResult(result, { acknowledged: false, timeout: true, state: response.runtime_state });
    result.verdict = response.outcome === 'invalid' ? 'input_error' : 'blocked_operational';
    result.operationalState.push(response.detail ?? response.outcome);
    result.nextAction = 'resolve the named activation control and retry';
    return result;
  } catch (error) {
    result.verdict = 'blocked_operational';
    result.operationalState.push(`database_unavailable:${String(error instanceof Error ? error.message : error)}`);
    result.nextAction = 'inspect database connectivity and the operator authorization migration, then retry';
    return result;
  }
}

/** Legacy `--replace` workflow; see activateOperator() for the shared-core path. */
async function activateOperatorLegacy(options: OperatorOptions, db: DbClient): Promise<ActivationResult> {
  const result = resultBase(options);
  const operationDeadline = Date.now() + options.timeoutSeconds * 1000;
  let fingerprint = '';
  let authorizationId: number | null = null;
  let requestKey = '';
  let auditRequestKey = '';
  let copierDetail: unknown = '';
  let replay = false;
  let floorProbe: { instrument: string; stopTicks: unknown } | null = null;
  try {
    if (!options.authorize) return inputErrorResult('--authorize is required');
    if (!options.strategy || !options.master || !options.follower || !options.firm) {
      return inputErrorResult('strategy, master, follower, and firm are required');
    }
    // postgres.js exposes begin(callback); use an explicitly typed structural call so
    // pure tests can provide a tiny fake client without importing postgres.
    const begin = (db as any).begin;
    if (typeof begin !== 'function') return inputErrorResult('database transaction support is unavailable');

    // Resolve and verify the external Copier route before taking database
    // locks. NinjaTrader is a separate failure domain; an unreachable host
    // must not hold money-path rows or disable an incumbent assignment.
    const previewWinners = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(options.strategy)
      ? await db.unsafe(`SELECT id, instrument_id FROM winners WHERE id=$1`, [options.strategy])
      : await db.unsafe(`SELECT id, instrument_id FROM winners WHERE lower(name)=lower($1) ORDER BY id`, [options.strategy]);
    const previewWinnerResult = resolveUnique(previewWinners, 'strategy');
    if (!previewWinnerResult.ok) return inputErrorResult(previewWinnerResult.error);
    const previewMasters = await db.unsafe(`SELECT id, name, broker_account_name, is_active FROM sim_accounts
      WHERE lower(name)=lower($1) OR lower(coalesce(broker_account_name,''))=lower($1) ORDER BY id`, [options.master]);
    const previewMasterResult = resolveUnique(previewMasters, 'master');
    if (!previewMasterResult.ok) return inputErrorResult(previewMasterResult.error);
    const previewFollowers = await db.unsafe(`SELECT id, account_name, status, sim_account_id FROM prop_farm_accounts
      WHERE lower(coalesce(account_name,''))=lower($1) AND lower(firm)=lower($2) ORDER BY id`, [options.follower, options.firm]);
    const previewFollowerResult = resolveUnique(previewFollowers, 'follower account');
    if (!previewFollowerResult.ok) return inputErrorResult(previewFollowerResult.error);
    const previewWinner = previewWinnerResult.row;
    const previewMaster = previewMasterResult.row;
    const previewFollower = previewFollowerResult.row;
    const previewMasterId = Number(previewMaster.id);
    const previewFollowerId = Number(previewFollower.id);
    const previewInstrument = String(previewWinner.instrument_id ?? '').trim();
    result.simAccountId = previewMasterId;
    result.propFarmAccountId = previewFollowerId;
    result.route.master = String(previewMaster.broker_account_name || previewMaster.name || options.master);
    result.route.follower = String(previewFollower.account_name || options.follower);
    result.route.instrument = previewInstrument;
    if (!previewInstrument) return inputErrorResult('winner instrument_id is missing');
    if (previewMaster.is_active !== true) {
      throw Object.assign(new Error('master account is inactive'), { code: 'blocked_operational' });
    }
    if (previewFollower.status === 'blown' || previewFollower.status === 'closed') {
      throw Object.assign(new Error(`follower account lifecycle is ${previewFollower.status}`), { code: 'blocked_operational' });
    }
    if (previewFollower.sim_account_id != null && Number(previewFollower.sim_account_id) !== previewMasterId) {
      throw Object.assign(new Error('follower is already linked to a different master'), { code: 'blocked_operational' });
    }
    const coverage = await runCopierCoverage({
      master: result.route.master,
      instrument: previewInstrument,
      follower: result.route.follower,
      firm: options.firm,
      xmlFile: options.copierXmlFile,
      timeoutMs: Math.max(1_000, Math.min(15_000, operationDeadline - Date.now())),
    });
    if (!coverage.ok || !coverage.route?.resolved_contract) {
      result.verdict = 'blocked_operational';
      result.operationalState.push(`copier_topology:${coverage.detail}`);
      result.nextAction = 'repair the exact Copier master/instrument/follower route and retry';
      const existing = await queryOne(db,
        `SELECT id FROM live_strategies WHERE winner_id=$1 AND sim_account_id=$2`,
        [String(previewWinner.id), previewMasterId]);
      if (existing) {
        result.assignmentId = Number(existing.id);
        const blockedKey = `operator-activate:${sha256Fingerprint({
          strategy: String(previewWinner.id), master: previewMasterId,
          follower: previewFollowerId, firm: options.firm,
          instrument: previewInstrument, verdict: 'copier_blocked',
        })}`;
        await appendAudit(db, result, options, null, blockedKey, '', coverage.detail,
          { acknowledged: false, timeout: false, state: 'preflight_blocked' });
      }
      return result;
    }
    const verifiedRoute = coverage.route;
    result.route.master = String(verifiedRoute.observed_master || result.route.master);
    result.route.instrument = String(verifiedRoute.resolved_contract);

    await begin.call(db, async (tx: TxClient) => {
      const winnerById = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(options.strategy)
        ? await tx.unsafe(`SELECT * FROM winners WHERE id=$1 FOR SHARE`, [options.strategy])
        : await tx.unsafe(`SELECT * FROM winners WHERE lower(name)=lower($1) ORDER BY id FOR SHARE`, [options.strategy]);
      const winnerResolution = resolveUnique(winnerById, 'strategy');
      if (!winnerResolution.ok) throw Object.assign(new Error(winnerResolution.error), { code: 'input_error' });
      const winner = winnerResolution.row;
      const winnerColumns = await columns(tx, 'winners');
      const masters = await tx.unsafe(`SELECT * FROM sim_accounts
        WHERE lower(name)=lower($1) OR lower(coalesce(broker_account_name,''))=lower($1)
        ORDER BY id FOR UPDATE`, [options.master]);
      const masterResolution = resolveUnique(masters, 'master');
      if (!masterResolution.ok) throw Object.assign(new Error(masterResolution.error), { code: 'input_error' });
      const master = masterResolution.row;
      const followerRows = await tx.unsafe(`SELECT * FROM prop_farm_accounts
        WHERE lower(coalesce(account_name,''))=lower($1) AND lower(firm)=lower($2)
        ORDER BY id FOR UPDATE`, [options.follower, options.firm]);
      const followerResolution = resolveUnique(followerRows, 'follower account');
      if (!followerResolution.ok) throw Object.assign(new Error(followerResolution.error), { code: 'input_error' });
      const follower = followerResolution.row;
      const masterId = Number(master.id);
      const followerId = Number(follower.id);
      const winnerId = String(winner.id);
      result.simAccountId = masterId;
      result.propFarmAccountId = followerId;
      result.route.master = String(verifiedRoute.observed_master || master.broker_account_name || master.name || options.master);
      result.route.follower = String(follower.account_name || options.follower);
      if (winnerId !== String(previewWinner.id)
          || masterId !== previewMasterId
          || followerId !== previewFollowerId
          || String(winner.instrument_id ?? '').trim() !== previewInstrument) {
        throw Object.assign(new Error('resolved strategy/master/follower identity changed during Copier preflight; retry'), { code: 'input_error' });
      }
      if (master.is_active !== true) throw Object.assign(new Error('master account is inactive'), { code: 'blocked_operational' });
      if (follower.status === 'blown' || follower.status === 'closed') {
        throw Object.assign(new Error(`follower account lifecycle is ${follower.status}`), { code: 'blocked_operational' });
      }
      if (follower.sim_account_id != null && Number(follower.sim_account_id) !== masterId) {
        throw Object.assign(new Error('follower is already linked to a different master'), { code: 'blocked_operational' });
      }
      const expectedStrategyType = winner.strategy_type_id == null ? null : String(winner.strategy_type_id);
      const expectedInstrument = winner.instrument_id == null ? null : String(winner.instrument_id);
      const pfaFieldConflicts: string[] = [];
      for (const [field, expected] of [['winner_id', winnerId], ['strategy_type', expectedStrategyType], ['instrument', expectedInstrument]] as const) {
        const existing = follower[field];
        if (existing != null && expected != null && String(existing) !== expected) {
          pfaFieldConflicts.push(field);
        }
      }
      if (pfaFieldConflicts.length > 0 && !options.replace) {
        throw Object.assign(
          new Error(`follower metadata conflicts in ${pfaFieldConflicts.join(', ')}; re-run with --replace after reviewing the current seat`),
          { code: 'blocked_operational' },
        );
      }
      await tx.unsafe(`SELECT pg_advisory_xact_lock(1963, $1)`, [masterId]);

      const lsColumns = await columns(tx, 'live_strategies');
      let assignment = await queryOne(tx, `SELECT ls.*, w.instrument_id, w.edge_status, w.assignment_eligible,
        live_strategy_gate_codes(ls.id) AS gate_codes
        FROM live_strategies ls JOIN winners w ON w.id=ls.winner_id
        WHERE ls.winner_id=$1 AND ls.sim_account_id=$2 FOR UPDATE`, [winnerId, masterId]);
      if (!assignment) {
        const values: Record<string, unknown> = { winner_id: winnerId, sim_account_id: masterId, is_enabled: false };
        if (lsColumns.has('role')) values.role = 'live';
        assignment = await insertRow(tx, 'live_strategies', values);
        assignment = await queryOne(tx, `SELECT ls.*, w.instrument_id, w.edge_status, w.assignment_eligible,
          live_strategy_gate_codes(ls.id) AS gate_codes FROM live_strategies ls JOIN winners w ON w.id=ls.winner_id
          WHERE ls.id=$1 FOR UPDATE`, [assignment.id]);
      }
      if (!assignment) throw new Error('assignment could not be loaded after creation');
      assertLegacyAssignmentRiskLimits(assignment);
      result.assignmentId = Number(assignment.id);
      const wasEnabled = assignment.is_enabled === true;
      const instrument = String(assignment.instrument_id || winner.instrument_id || '').trim();
      if (!instrument) throw Object.assign(new Error('winner instrument_id is missing'), { code: 'input_error' });
      result.route.instrument = instrument;

      const conflicts = await tx.unsafe(`SELECT ls.id FROM live_strategies ls JOIN winners cw ON cw.id=ls.winner_id
        WHERE ls.sim_account_id=$1 AND ls.is_enabled=TRUE AND ls.id<>$2 AND cw.instrument_id=$3 FOR UPDATE`, [masterId, result.assignmentId, instrument]);
      if (conflicts.length && !options.replace) {
        throw Object.assign(new Error(`execution slot conflict with assignment ${conflicts[0].id}; re-run with --replace`), { code: 'blocked_operational' });
      }
      if (conflicts.length && options.replace) {
        const openExposure = await queryOne(tx, `SELECT EXISTS (SELECT 1 FROM live_positions
          WHERE live_strategy_id = ANY($1::int[]) AND closed_at IS NULL)
          OR EXISTS (SELECT 1 FROM live_orders WHERE live_strategy_id = ANY($1::int[])
            AND status IN ('Sent','Pending','PartiallyFilled','Unknown','Uncertain')) AS exposed`,
        [conflicts.map((row) => Number(row.id))]);
        if (openExposure?.exposed === true) throw Object.assign(new Error('replacement refused while the existing slot has open exposure or pending orders'), { code: 'blocked_operational' });
        await tx.unsafe(lsColumns.has('updated_at')
          ? `UPDATE live_strategies SET is_enabled=FALSE, updated_at=NOW() WHERE id = ANY($1::int[])`
          : `UPDATE live_strategies SET is_enabled=FALSE WHERE id = ANY($1::int[])`,
        [conflicts.map((row) => Number(row.id))]);
        if (winnerColumns.has('live_enabled')) for (const conflict of conflicts) {
          await tx.unsafe(`UPDATE winners SET live_enabled=EXISTS
              (SELECT 1 FROM live_strategies WHERE winner_id=(SELECT winner_id FROM live_strategies WHERE id=$1) AND is_enabled=TRUE)
              WHERE id=(SELECT winner_id FROM live_strategies WHERE id=$1)`, [Number(conflict.id)]);
        }
      }

      // Reconcile only the exact locked follower row, and only after the
      // replacement exposure checks above. If its prior strategy still has an
      // enabled assignment on this master, fail instead of cross-wiring the
      // follower to two active configurations.
      if (pfaFieldConflicts.length > 0 && follower.winner_id != null) {
        const oldActive = await queryOne(tx, `SELECT id FROM live_strategies
          WHERE sim_account_id=$1 AND winner_id=$2 AND is_enabled=TRUE LIMIT 1`,
        [masterId, follower.winner_id]);
        if (oldActive) {
          throw Object.assign(
            new Error(`follower remains bound to active assignment ${oldActive.id}; disable or replace that seat first`),
            { code: 'blocked_operational' },
          );
        }
      }
      const pfaColumns = await columns(tx, 'prop_farm_accounts');
      const pfaUpdates: string[] = [];
      const pfaValues: unknown[] = [];
      if (follower.sim_account_id == null) {
        pfaValues.push(masterId);
        pfaUpdates.push(`sim_account_id=$${pfaValues.length}`);
      }
      for (const [field, expected] of [['winner_id', winnerId], ['strategy_type', expectedStrategyType], ['instrument', expectedInstrument]] as const) {
        if (expected != null && pfaColumns.has(field) && String(follower[field] ?? '') !== expected) {
          pfaValues.push(expected);
          pfaUpdates.push(`${quoteIdentifier(field)}=$${pfaValues.length}`);
        }
      }
      if (pfaUpdates.length) {
        if (pfaColumns.has('updated_at')) pfaUpdates.push('updated_at=NOW()');
        pfaValues.push(followerId);
        await tx.unsafe(`UPDATE prop_farm_accounts SET ${pfaUpdates.join(',')} WHERE id=$${pfaValues.length}`, pfaValues);
      }
      if (lsColumns.has('role') && assignment.role !== 'live') {
        await tx.unsafe(lsColumns.has('updated_at')
          ? `UPDATE live_strategies SET role='live', updated_at=NOW() WHERE id=$1`
          : `UPDATE live_strategies SET role='live' WHERE id=$1`, [result.assignmentId]);
      }
      const refreshed = await queryOne(tx, `SELECT ls.*, w.instrument_id, w.edge_status, w.assignment_eligible,
        w.edge_gate_version, live_strategy_gate_codes(ls.id) AS gate_codes,
        live_strategy_configuration_snapshot(ls.id) AS configuration_snapshot,
        live_strategy_configuration_fingerprint(ls.id) AS configuration_fingerprint
        FROM live_strategies ls JOIN winners w ON w.id=ls.winner_id WHERE ls.id=$1 FOR UPDATE`, [result.assignmentId]);
      if (!refreshed) throw new Error('assignment disappeared during activation');
      fingerprint = String(refreshed.configuration_fingerprint || '');
      if (!/^sha256:[0-9a-f]{64}$/.test(fingerprint)) throw Object.assign(new Error('canonical configuration fingerprint is unavailable'), { code: 'blocked_operational' });
      // role_not_live and assignment_disabled are transitional facts of this
      // command, not evidence or operational failures after this transaction.
      const currentGates = asArray(refreshed.gate_codes).filter((gate) => !['role_not_live', 'assignment_disabled'].includes(gate));
      result.warnings.push(...evidenceStatusWarnings(refreshed.edge_status, refreshed.execution_status));
      const realSeat = ['eval', 'eval_passed', 'pa_pending', 'pa_active', 'funded', 'payout_received'].includes(String(follower.status));
      if (realSeat && (refreshed.daily_loss_limit == null || Number(refreshed.daily_loss_limit) <= 0)) {
        result.warnings.push('configured_daily_loss_limit_absent:no_internal_daily_limit_enforcement');
      }
      if (realSeat && (refreshed.max_drawdown == null || Number(refreshed.max_drawdown) <= 0)) {
        result.warnings.push('max_drawdown_absent:not_an_activation_blocker');
      }
      const params = typeof winner.parameters === 'object' && winner.parameters ? winner.parameters : {};
      floorProbe = { instrument, stopTicks: params.sl_ticks ?? params.stop_loss_ticks };
      const contract = String(verifiedRoute.resolved_contract);
      result.route.instrument = contract;

      const authTableColumns = await columns(tx, 'live_strategy_execution_authorizations');
      const eventsTableColumns = await columns(tx, 'live_strategy_operator_events');
      if (!authTableColumns.has('authorization_tier') && !authTableColumns.has('authorization_mode')) {
        throw Object.assign(new Error('operator_direct authorization tier is not installed; apply the #1963 migration'), { code: 'blocked_operational' });
      }
      const taxonomyTable = (await tableExists(tx, 'live_strategy_gate_taxonomy'))
        ? 'live_strategy_gate_taxonomy'
        : (await tableExists(tx, 'eligibility_gate_taxonomy') ? 'eligibility_gate_taxonomy' : null);
      if (!taxonomyTable) throw Object.assign(new Error('SQL-owned eligibility gate taxonomy is unavailable'), { code: 'blocked_operational' });
      const taxonomyRows = await tx.unsafe(`SELECT gate_code, gate_class, ordinary_override_allowed, operator_direct_allowed
        FROM ${quoteIdentifier(taxonomyTable)} WHERE gate_code = ANY($1::text[])`, [currentGates]);
      const gateInfo = classifyDirectGates(currentGates, taxonomyRows.map((row) => ({
        gate_code: String(row.gate_code),
        gate_class: String(row.gate_class),
        operator_direct_allowed: row.operator_direct_allowed === true,
      })));
      if (gateInfo.operationalState.length > 0) {
        throw Object.assign(
          new Error(`unclassified or operational eligibility gate: ${gateInfo.operationalState.join(', ')}`),
          { code: 'blocked_operational' },
        );
      }
      result.warnings.push(...gateInfo.warnings.filter((warning) => !result.warnings.includes(warning)));
      const requestPayload = {
        strategy: winnerId, master: masterId, follower: followerId, firm: options.firm,
        instrument, contract, fingerprint,
      };
      requestKey = `operator-activate:${sha256Fingerprint(requestPayload)}`;
      auditRequestKey = requestKey;
      const authorizationTierColumn = authTableColumns.has('authorization_tier') ? 'authorization_tier' : 'authorization_mode';
      const prior = await queryOne(tx, `SELECT id, authorization_revision, live_strategy_id,
        configuration_fingerprint FROM live_strategy_execution_authorizations
        WHERE idempotency_key=$1 AND revoked_at IS NULL
          AND ${quoteIdentifier(authorizationTierColumn)}='operator_direct'`, [requestKey]);
      if (prior && String(prior.configuration_fingerprint) === fingerprint) {
        authorizationId = Number(prior.id);
        result.authorizationRevision = Number(prior.authorization_revision);
        replay = true;
        if (!wasEnabled) {
          auditRequestKey = `${requestKey}:reactivate:${sha256Fingerprint({
            assignmentId: result.assignmentId,
            disabledUpdatedAt: assignment.updated_at ?? 'disabled',
          })}`;
        }
      } else {
        if (prior) throw Object.assign(new Error('request key is already bound to another configuration'), { code: 'input_error' });
        await tx.unsafe(`UPDATE live_strategy_execution_authorizations SET revoked_at=NOW(), revoked_by=$1,
          revoked_reason='superseded by operator_direct activation' WHERE live_strategy_id=$2 AND revoked_at IS NULL`, [options.actor, result.assignmentId]);
        const authorizationValues: Record<string, unknown> = {
          live_strategy_id: result.assignmentId, authorization_revision: 1, idempotency_key: requestKey,
          winner_id: winnerId, sim_account_id: masterId, allowed_gate_codes: gateInfo.authorizableGates,
          edge_status_snapshot: refreshed.edge_status ?? null, execution_status_snapshot: refreshed.execution_status ?? null,
          edge_gate_version: refreshed.edge_gate_version ?? null, evidence_snapshot: { gates: asArray(refreshed.gate_codes) },
          configuration_snapshot: refreshed.configuration_snapshot, configuration_fingerprint: fingerprint,
          actor: options.actor, reason: options.reason,
        };
        const revision = await queryOne(tx, `SELECT COALESCE(MAX(authorization_revision),0)+1 AS revision
          FROM live_strategy_execution_authorizations WHERE live_strategy_id=$1`, [result.assignmentId]);
        authorizationValues.authorization_revision = Number(revision?.revision || 1);
        authorizationValues[authorizationTierColumn] = 'operator_direct';
        if (authTableColumns.has('expires_at')) authorizationValues.expires_at = null;
        const auth = await insertRow(tx, 'live_strategy_execution_authorizations', authorizationValues);
        authorizationId = Number(auth.id);
        result.authorizationRevision = Number(auth.authorization_revision);
      }
      // The assignment is enabled only after the exact authorization exists.
      const update = lsColumns.has('updated_at') ? `UPDATE live_strategies SET is_enabled=TRUE, updated_at=NOW() WHERE id=$1` : `UPDATE live_strategies SET is_enabled=TRUE WHERE id=$1`;
      await tx.unsafe(update, [result.assignmentId]);
      if (winnerColumns.has('live_enabled')) {
        await tx.unsafe(`UPDATE winners SET live_enabled=TRUE WHERE id=$1`, [winnerId]);
      }
      const payload = { tier: 'operator_direct', request: requestPayload, fingerprint, warnings: result.warnings, operationalState: result.operationalState };
      const eventValues: Record<string, unknown> = {
        live_strategy_id: result.assignmentId, authorization_id: authorizationId, action: 'activate_direct',
        actor: options.actor, reason: options.reason, request_key: requestKey, payload,
      };
      if (eventsTableColumns.has('request_key')) eventValues.request_key = auditRequestKey;
      else delete eventValues.request_key;
      if (!replay || !wasEnabled) await insertRow(tx, 'live_strategy_operator_events', eventValues);
      return { contract };
    });
    result.enabled = true;
    // Take the runtime-ack cutoff immediately after commit. The optional
    // telemetry read below may take its full bounded budget; an ack arriving
    // during that interval must still be visible to the waiter.
    const ackCutoff = await queryOne(db, `SELECT clock_timestamp() AS observed_after`);
    if (floorProbe) {
      const warning = await observeLegacyStopFloorProxy(
        db, floorProbe.instrument, floorProbe.stopTicks,
      );
      if (warning) result.warnings.push(warning);
    }
    // The exact route was verified before the assignment was enabled.
    copierDetail = { status: 'verified', route: verifiedRoute };
    const runtime = await waitForRuntimeAck(
      db, result.assignmentId!, fingerprint, result.authorizationRevision!,
      String(ackCutoff?.observed_after ?? new Date().toISOString()),
      Math.max(1_000, operationDeadline - Date.now()),
    );
    finalizePostCommitResult(result, runtime);
    try {
      await appendAudit(db, result, options, authorizationId, auditRequestKey || requestKey, fingerprint, copierDetail, runtime);
    } catch (auditError: any) {
      result.warnings.push(`audit_append_failed:${String(auditError?.message || 'unknown error')}`);
      result.warnings = [...new Set(result.warnings)].sort();
      if (result.verdict === 'activated') result.verdict = 'activated_with_warnings';
      result.nextAction = 'assignment is enabled; repair the operator audit append before any further activation';
    }
    return result;
  } catch (error: any) {
    if (error?.code === 'input_error') return { ...result, verdict: 'input_error', operationalState: [String(error.message)] };
    if (error?.code === 'blocked_operational' || String(error?.code) === '23505' || String(error?.code) === 'P0001') {
      result.verdict = 'blocked_operational';
      result.operationalState.push(String(error.message || 'database operation blocked'));
      result.nextAction = 'resolve the operational dependency and retry';
      return result;
    }
    result.verdict = 'blocked_operational';
    result.operationalState.push(`database_unavailable:${String(error?.message || 'unknown database error')}`);
    result.nextAction = 'inspect database/operator authorization migration and retry';
    return result;
  }
}

export function finalizePostCommitResult(
  result: ActivationResult,
  runtime: { acknowledged: boolean; timeout: boolean; state: string },
): ActivationResult {
  result.runtimeAcknowledged = runtime.acknowledged;
  if (!runtime.acknowledged) {
    result.operationalState.push(runtime.timeout ? 'runtime_ack_timeout' : `runtime_ack:${runtime.state}`);
  }
  result.warnings = [...new Set(result.warnings)].sort();
  result.operationalState = [...new Set(result.operationalState)].sort();
  if (runtime.timeout) result.verdict = 'timeout';
  else if (!runtime.acknowledged) result.verdict = 'blocked_operational';
  else if (result.warnings.length || result.operationalState.length) result.verdict = 'activated_with_warnings';
  else result.verdict = 'activated';
  result.nextAction = result.verdict === 'activated'
    ? 'none'
    : result.verdict === 'activated_with_warnings'
      ? 'assignment is enabled and acknowledged; inspect warnings and operationalState before expecting a new entry'
      : 'inspect operationalState and resolve the named deployment dependency';
  return result;
}

export function auditOutcomeKey(requestKey: string, action: string): string {
  return `${requestKey}:result:${action}`;
}

async function waitForRuntimeAck(db: DbClient, assignmentId: number, fingerprint: string, revision: number, observedAfter: string, timeoutMs: number): Promise<{ acknowledged: boolean; timeout: boolean; state: string; elapsedMs: number; observedAfter: string }> {
  const startedAt = Date.now();
  if (!(await tableExists(db, 'live_strategy_runtime_acknowledgements'))) {
    return { acknowledged: false, timeout: false, state: 'ack_table_missing', elapsedMs: Date.now() - startedAt, observedAfter };
  }
  const deadline = Date.now() + timeoutMs;
  let state = 'not_loaded';
  while (Date.now() < deadline) {
    const row = await queryOne(db, `SELECT state FROM live_strategy_runtime_acknowledgements
      WHERE live_strategy_id=$1 AND configuration_fingerprint=$2 AND authorization_revision=$3
        AND observed_at >= $4::timestamptz
      ORDER BY observed_at DESC, id DESC LIMIT 1`, [assignmentId, fingerprint, revision, observedAfter]);
    state = String(row?.state ?? 'not_loaded');
    if (state === 'loaded') return { acknowledged: true, timeout: false, state, elapsedMs: Date.now() - startedAt, observedAfter };
    if (state === 'entry_blocked') return { acknowledged: false, timeout: false, state, elapsedMs: Date.now() - startedAt, observedAfter };
    await new Promise((resolve) => setTimeout(resolve, Math.min(250, Math.max(1, deadline - Date.now()))));
  }
  return { acknowledged: false, timeout: true, state, elapsedMs: Date.now() - startedAt, observedAfter };
}

async function appendAudit(db: DbClient, result: ActivationResult, options: OperatorOptions, authorizationId: number | null, requestKey: string, fingerprint: string, copier: unknown, runtime: { acknowledged: boolean; timeout: boolean; state: string; elapsedMs?: number; observedAfter?: string }): Promise<void> {
  if (!(await tableExists(db, 'live_strategy_operator_events'))) throw new Error('operator audit table is unavailable');
  const eventColumns = await columns(db, 'live_strategy_operator_events');
  const auditAction = runtime.acknowledged
    ? 'activate_direct_acknowledged'
    : runtime.timeout ? 'activate_direct_timeout' : 'activate_direct_blocked';
  const values: Record<string, unknown> = {
    live_strategy_id: result.assignmentId, authorization_id: authorizationId, action: auditAction,
    actor: options.actor, reason: options.reason, payload: {
      tier: 'operator_direct', request_key: requestKey, fingerprint,
      warnings: result.warnings, operationalState: result.operationalState,
      route: result.route, copier, runtime,
    },
  };
  if (eventColumns.has('request_key')) values.request_key = auditOutcomeKey(requestKey, auditAction);
  if (eventColumns.has('request_key')) {
    const prior = await queryOne(db, `SELECT id FROM live_strategy_operator_events WHERE request_key=$1`, [values.request_key]);
    if (prior) return;
  }
  await insertRow(db, 'live_strategy_operator_events', values);
}

async function main(): Promise<number> {
  const parsed = parseOperatorArgs(process.argv.slice(2));
  if (!parsed.ok) { process.stdout.write(`${JSON.stringify(inputErrorResult(parsed.error))}\n`); return 2; }
  let db: DbClient | null = null;
  try {
    // Reuse the API's canonical connection helper. This keeps the money-path
    // CLI on the same DATABASE_URL/fallback and dependency resolution as the
    // deployed API (where scripts/node_modules is intentionally absent).
    const module = await import('../api/src/db.ts');
    db = module.sql as unknown as DbClient;
    const result = await activateOperator(parsed.value, db);
    process.stdout.write(`${JSON.stringify(result)}\n`);
    return result.verdict === 'activated' || result.verdict === 'activated_with_warnings' ? 0 : 1;
  } catch (error: any) {
    const unavailable: ActivationResult = {
      ...inputErrorResult('database/operator CLI unavailable'),
      verdict: 'blocked_operational',
      operationalState: [`database_unavailable:${String(error?.message || 'database unavailable')}`],
      nextAction: 'inspect database connectivity and the operator authorization migration, then retry',
    };
    process.stdout.write(`${JSON.stringify(unavailable)}\n`);
    return 1;
  } finally { await db?.end?.(); }
}

if (import.meta.main) void main().then((code) => process.exit(code));
