/** #1240 deterministic, append-only campaign activation-control registry. */
import { randomUUID } from 'node:crypto';
import postgres from 'postgres';

export const CAMPAIGN_ACTIVATION_MODES = [
  { mode: 'catalog_report_only', stage: 1, requires: null, write_scope: 'read_only', description: 'catalog/read-model + report surfaces only; no controller run' },
  { mode: 'controller_observe_only', stage: 2, requires: 'catalog_report_only', write_scope: 'read_only', description: 'allocator may plan and record; no writes' },
  { mode: 'controller_bounded_write', stage: 3, requires: 'controller_observe_only', write_scope: 'bounded_write', description: 'allocator may dispatch certified releases only' },
  { mode: 'controller_full_campaign', stage: 4, requires: 'controller_bounded_write', write_scope: 'campaign_write', description: 'allocator may dispatch releases, replacements, repair-ledger records' },
  { mode: 'remediation_judge_observe_only', stage: 5, requires: 'controller_full_campaign', write_scope: 'read_only', description: 'remediation judge may classify; no artifacts' },
  { mode: 'auto_file', stage: 6, requires: 'remediation_judge_observe_only', write_scope: 'repo_write', description: 'remediation may auto-file deduplicated issues' },
  { mode: 'auto_patch_draft_pr', stage: 7, requires: 'auto_file', write_scope: 'repo_write', description: 'remediation may synthesize patches and open DRAFT PRs' },
  { mode: 'auto_merge_classifier_infra', stage: 8, requires: 'auto_patch_draft_pr', write_scope: 'repo_write', description: 'auto-merge allowed for classifier/infra risk class' },
  { mode: 'auto_merge_sim_canary_executor', stage: 9, requires: 'auto_merge_classifier_infra', write_scope: 'deploy_write', description: 'auto-merge + sim-canary deploy allowed for executor risk class' },
  { mode: 'full_automatic_rollout', stage: 10, requires: 'auto_merge_sim_canary_executor', write_scope: 'deploy_write', description: 'full automatic rollout' },
] as const;

export type CampaignActivationMode = typeof CAMPAIGN_ACTIVATION_MODES[number]['mode'];
export type ActivationState = {
  mode: CampaignActivationMode;
  enabled: boolean;
  updated_at: string | null;
  updated_by: string | null;
  rollback_procedure: string | null;
};
export const PLANNER_MODE_ACTIVATION: Record<'observe' | 'bounded_write' | 'campaign', CampaignActivationMode> = {
  observe: 'controller_observe_only', bounded_write: 'controller_bounded_write', campaign: 'controller_full_campaign',
};

const MODES = new Set<string>(CAMPAIGN_ACTIVATION_MODES.map((entry) => entry.mode));

export function assertKnownActivationMode(mode: string): CampaignActivationMode {
  if (!MODES.has(mode)) throw new Error(`unknown activation mode ${mode}`);
  return mode as CampaignActivationMode;
}

/** A registry is healthy only when all canonical modes are represented exactly once. */
export function activationStateMap(rows: readonly ActivationState[]): Map<CampaignActivationMode, boolean> {
  const states = new Map<CampaignActivationMode, boolean>();
  for (const row of rows) {
    const mode = assertKnownActivationMode(row.mode);
    if (states.has(mode)) throw new Error(`duplicate activation mode ${mode}`);
    if (typeof row.enabled !== 'boolean') throw new Error(`invalid activation state for ${mode}`);
    states.set(mode, row.enabled);
  }
  for (const { mode } of CAMPAIGN_ACTIVATION_MODES) if (!states.has(mode)) throw new Error(`missing activation mode ${mode}`);
  return states;
}

export function evaluateActivationTransition(
  states: readonly ActivationState[], mode: string, enabled: boolean,
): { mode: CampaignActivationMode; allowed: boolean; changed: boolean; blockers: string[] } {
  const knownMode = assertKnownActivationMode(mode);
  const stateMap = activationStateMap(states);
  const current = stateMap.get(knownMode)!;
  if (current === enabled) return { mode: knownMode, allowed: true, changed: false, blockers: [] };
  const target = CAMPAIGN_ACTIVATION_MODES.find((entry) => entry.mode === knownMode)!;
  const blockers = enabled
    ? CAMPAIGN_ACTIVATION_MODES.filter((entry) => entry.stage < target.stage && !stateMap.get(entry.mode))
      .map((entry) => `prerequisite_stage_disabled:${entry.mode}`)
    : CAMPAIGN_ACTIVATION_MODES.filter((entry) => entry.stage > target.stage && stateMap.get(entry.mode))
      .map((entry) => `dependent_stage_enabled:${entry.mode}`);
  return { mode: knownMode, allowed: blockers.length === 0, changed: true, blockers };
}

/** The armed stage is the highest CONTIGUOUS enabled prefix. Reporting the highest
 *  enabled stage instead would let a row armed above a disabled prerequisite — only
 *  reachable by bypassing set_campaign_activation_mode — advertise authority the
 *  chain does not actually support. Mirrors the API projection's armed_stage. */
export function armedStage(states: ReadonlyMap<CampaignActivationMode, boolean>): number {
  let armed = 0;
  for (const entry of CAMPAIGN_ACTIVATION_MODES) { if (states.get(entry.mode) !== true) break; armed = entry.stage; }
  return armed;
}

export const activationDisabledMessage = (mode: CampaignActivationMode): string =>
  `activation mode ${mode} is disabled; enable it via scripts/campaign_activation_controls.ts enable`;

export function assertActivationEnabled(states: readonly ActivationState[], mode: string): void {
  const knownMode = assertKnownActivationMode(mode);
  if (!activationStateMap(states).get(knownMode)) {
    throw new Error(activationDisabledMessage(knownMode));
  }
}

export function assertPlannerModeActivated(states: readonly ActivationState[], plannerMode: string): void {
  if (!Object.prototype.hasOwnProperty.call(PLANNER_MODE_ACTIVATION, plannerMode)) throw new Error(`unknown planner mode ${plannerMode}`);
  assertActivationEnabled(states, PLANNER_MODE_ACTIVATION[plannerMode as keyof typeof PLANNER_MODE_ACTIVATION]);
}

/* ────────────────────────────────────────────────────────────────────────────
 * #1100 AC-7 — "Every transition records actor, timestamp, evidence/SLO
 * snapshot, previous state, and rollback procedure."
 *
 * actor / timestamp / previous state / rollback procedure are columns, so the
 * schema enforces them. The evidence/SLO snapshot is a jsonb payload whose only
 * constraint is `jsonb_typeof(evidence) = 'object'` — `'{}'` satisfies it. The
 * live ledger shows what that permits: of the ten transitions on prod, ten carry
 * no SLO evidence of any kind and five carry no `states_before` either. The one
 * thing this clause requires of every transition was enforced nowhere.
 * ──────────────────────────────────────────────────────────────────────────── */

export const ACTIVATION_EVIDENCE_REQUIRED_KEYS = ['captured_at', 'states_before', 'campaign_health', 'slo_snapshot'] as const;

/** Transitions recorded before the contract existed are grandfathered — but named,
 *  never silently skipped. Reverse checks report the excluded count explicitly so a
 *  legacy backlog can never read as coverage. */
export const ACTIVATION_EVIDENCE_CONTRACT_SINCE = '2026-08-10T00:00:00Z';

/** Same 26h window every sibling freshness gate in this surface uses. */
export const MAX_SLO_SNAPSHOT_AGE_HOURS = 26;
/** Clock-skew tolerance. A receipt stamped in the future is a broken producer, not
 *  fresh evidence — the #1100 08-04 `receipt_run_at_in_future` lesson, applied here. */
const SLO_SNAPSHOT_FUTURE_TOLERANCE_MS = 5 * 60 * 1000;

export type SloSnapshot = {
  available: boolean;
  source: 'evidence_velocity_campaign_reverse_check_results';
  receipt_id: number | null;
  run_at: string | null;
  age_hours: number | null;
  status: string | null;
  failing_checks: string[];
  reason: string;
  acknowledged?: { actor: string; reason: string; blockers: string[] };
};

export type ReverseCheckReceiptRow = { id: unknown; run_at: unknown; status: unknown; checks: unknown };

function unavailableSnapshot(reason: string, partial: Partial<SloSnapshot> = {}): SloSnapshot {
  return {
    available: false, source: 'evidence_velocity_campaign_reverse_check_results',
    receipt_id: null, run_at: null, age_hours: null, status: null, failing_checks: [], reason, ...partial,
  };
}

/** The campaign's SLO verdicts are produced by ONE thing — the independent reverse-check
 *  producer. This reads that receipt rather than re-deriving verdicts, so the ledger cannot
 *  become the second source of truth this issue's non-goals forbid. */
export function buildSloSnapshot(row: ReverseCheckReceiptRow | null, now: Date): SloSnapshot {
  // An unreadable clock makes every age comparison NaN — and NaN fails BOTH the
  // future and the stale test, so a receipt of any age would read fresh.
  if (Number.isNaN(now.getTime())) return unavailableSnapshot('evaluation_clock_unreadable');
  if (!row) return unavailableSnapshot('no_reverse_check_receipt');
  // Guard the identifier the same way the persisted contract does, so the gate and the
  // validator cannot disagree about what counts as a real receipt. 0, negatives,
  // fractions, NaN and Infinity identify no row.
  const rawId = typeof row.id === 'number' ? row.id : typeof row.id === 'string' && /^\d+$/.test(row.id) ? Number(row.id) : null;
  const receiptId = rawId !== null && Number.isInteger(rawId) && rawId >= 1 ? rawId : null;
  const runAt = typeof row.run_at === 'string' ? row.run_at : null;
  const parsed = runAt === null ? Number.NaN : Date.parse(runAt);
  if (receiptId === null || runAt === null || Number.isNaN(parsed)) {
    return unavailableSnapshot('reverse_check_receipt_unreadable', { receipt_id: receiptId, run_at: runAt });
  }
  const ageMs = now.getTime() - parsed;
  const ageHours = Math.round((ageMs / 3_600_000) * 100) / 100;
  const base = { receipt_id: receiptId, run_at: runAt, age_hours: ageHours };
  if (ageMs < -SLO_SNAPSHOT_FUTURE_TOLERANCE_MS) return unavailableSnapshot('reverse_check_receipt_run_at_in_future', base);
  if (ageMs > MAX_SLO_SNAPSHOT_AGE_HOURS * 3_600_000) return unavailableSnapshot('reverse_check_receipt_stale', base);
  if (!Array.isArray(row.checks)) return unavailableSnapshot('reverse_check_receipt_checks_unreadable', base);
  // A receipt that graded nothing proves nothing. Without this, `checks: []` walks the
  // loop below, reports zero failing checks and — with `status: 'healthy'` — permits an
  // arm on vacuous evidence. That is the empty-input-set shape this surface keeps hitting.
  if (row.checks.length === 0) return unavailableSnapshot('reverse_check_receipt_graded_no_checks', base);
  let blockingChecks = 0;
  const status = typeof row.status === 'string' ? row.status : null;
  const failing: string[] = [];
  for (const check of row.checks) {
    if (typeof check !== 'object' || check === null) return unavailableSnapshot('reverse_check_receipt_checks_unreadable', base);
    const entry = check as { id?: unknown; ok?: unknown; blocking?: unknown };
    // A check whose `blocking` is absent or non-boolean is NOT advisory — it is
    // unreadable. Treating it as advisory is the fail-open shape this surface keeps
    // finding: `{id:'critical_gate', ok:false}` would then produce a green snapshot
    // with zero failing checks and permit an arm.
    if (typeof entry.id !== 'string' || !entry.id || typeof entry.ok !== 'boolean' || typeof entry.blocking !== 'boolean') {
      return unavailableSnapshot('reverse_check_receipt_checks_unreadable', base);
    }
    if (entry.blocking) blockingChecks += 1;
    if (entry.blocking && !entry.ok) failing.push(entry.id);
  }
  // "No failing blocking check" is only evidence if a blocking check was graded at all.
  // A receipt carrying nothing but advisory checks is vacuous with respect to the
  // property the arm gate reads — the empty-input-set shape one level in.
  if (blockingChecks === 0) return unavailableSnapshot('reverse_check_receipt_graded_no_blocking_checks', base);
  return {
    available: true, source: 'evidence_velocity_campaign_reverse_check_results',
    ...base, status, failing_checks: failing, reason: 'ok',
  };
}

export async function loadSloSnapshot(sql: postgres.Sql, now: Date = new Date()): Promise<SloSnapshot> {
  const rows = await sql<ReverseCheckReceiptRow[]>`
    SELECT id,run_at::text,status,checks FROM evidence_velocity_campaign_reverse_check_results
    ORDER BY run_at DESC,id DESC LIMIT 1`;
  return buildSloSnapshot(rows[0] ?? null, now);
}

/** Reasons this snapshot does not clear the bar for GRANTING authority. */
export function sloSnapshotBlockers(snapshot: SloSnapshot): string[] {
  if (!snapshot.available) return [`slo_snapshot_unavailable:${snapshot.reason}`];
  const blockers = snapshot.failing_checks.map((id) => `slo_check_failing:${id}`);
  if (snapshot.status !== 'healthy') blockers.push(`slo_receipt_status:${snapshot.status ?? 'unknown'}`);
  return blockers;
}

export type TransitionDirection = 'arm' | 'disarm' | 'no_change';

export function transitionDirection(changed: boolean, enabled: boolean): TransitionDirection {
  if (!changed) return 'no_change';
  return enabled ? 'arm' : 'disarm';
}

/** A guard on a control plane must never be able to block the direction that REDUCES
 *  authority. Gating a disarm on evidence freshness would mean a dead SLO producer
 *  pins production in its elevated state — the guard turning a degraded campaign into
 *  an un-rollbackable one, which is strictly worse than the state it audits. So only
 *  `arm` is gated; `disarm` and no-ops always proceed and record the snapshot as-is. */
export function evaluateEvidenceGate(
  direction: TransitionDirection, snapshot: SloSnapshot, acknowledgement: { actor: string; reason: string } | null,
): { allowed: boolean; blockers: string[]; snapshot: SloSnapshot } {
  if (direction !== 'arm') return { allowed: true, blockers: [], snapshot };
  const blockers = sloSnapshotBlockers(snapshot);
  if (blockers.length === 0) return { allowed: true, blockers: [], snapshot };
  // An override whose actor is blank records WHAT was overridden but not WHO — which is
  // the half of the audit property that matters. An unattributable override is not one.
  if (!acknowledgement || !acknowledgement.reason.trim() || !acknowledgement.actor.trim()) {
    return { allowed: false, blockers, snapshot };
  }
  return {
    allowed: true, blockers: [],
    snapshot: { ...snapshot, acknowledged: { actor: acknowledgement.actor, reason: acknowledgement.reason, blockers } },
  };
}

/** Contract validator, exported so EVERY caller that writes a transition — this CLI, the
 *  activation drill, anything later — validates against one definition, and so the
 *  independent reverse check can detect a caller that did not. */
export function activationEvidenceGaps(evidence: unknown): string[] {
  if (typeof evidence !== 'object' || evidence === null || Array.isArray(evidence)) return ['evidence_not_object'];
  const payload = evidence as Record<string, unknown>;
  const gaps = ACTIVATION_EVIDENCE_REQUIRED_KEYS.filter((key) => !(key in payload)).map((key) => `missing:${key}`);
  // Presence is not the claim. A key holding `false`, `null`, or ten empty objects would
  // satisfy a presence check while recording nothing — so each required key is validated
  // against the property it is supposed to carry.
  if ('captured_at' in payload
      && (typeof payload.captured_at !== 'string' || Number.isNaN(Date.parse(payload.captured_at)))) {
    gaps.push('captured_at_not_timestamp');
  }
  if ('campaign_health' in payload && payload.campaign_health !== null
      && (typeof payload.campaign_health !== 'object' || Array.isArray(payload.campaign_health))) {
    gaps.push('campaign_health_not_object_or_null');
  }
  if ('states_before' in payload && !Array.isArray(payload.states_before)) gaps.push('states_before_not_array');
  else if (Array.isArray(payload.states_before)) {
    // Every canonical mode represented EXACTLY once. A duplicate or an extra junk entry
    // alongside a full set would otherwise pass a distinct-count check while the payload
    // no longer describes one unambiguous prior state.
    const seen = new Set<string>();
    let wellFormed = payload.states_before.length === CAMPAIGN_ACTIVATION_MODES.length;
    for (const state of payload.states_before) {
      if (typeof state !== 'object' || state === null || Array.isArray(state)) { wellFormed = false; continue; }
      const entry = state as { mode?: unknown; enabled?: unknown };
      if (typeof entry.mode !== 'string' || !MODES.has(entry.mode) || typeof entry.enabled !== 'boolean') { wellFormed = false; continue; }
      if (seen.has(entry.mode)) wellFormed = false;
      seen.add(entry.mode);
    }
    if (!wellFormed || seen.size !== CAMPAIGN_ACTIVATION_MODES.length) gaps.push('states_before_incomplete');
  }
  if ('slo_snapshot' in payload) {
    const snapshot = payload.slo_snapshot;
    if (typeof snapshot !== 'object' || snapshot === null || Array.isArray(snapshot)) gaps.push('slo_snapshot_not_object');
    else {
      const entry = snapshot as Record<string, unknown>;
      if (typeof entry.available !== 'boolean') gaps.push('slo_snapshot_missing_available');
      if (typeof entry.reason !== 'string' || !entry.reason) gaps.push('slo_snapshot_missing_reason');
      // A green snapshot must name the receipt it came from. Without this, a bypass
      // caller persists `{available:true, reason:'ok'}` — a claim of SLO health with no
      // provenance — and both this validator and the reverse check accept it.
      if (entry.available === true) {
        if (entry.source !== 'evidence_velocity_campaign_reverse_check_results') gaps.push('slo_snapshot_source_unrecognised');
        if (typeof entry.receipt_id !== 'number' || !Number.isInteger(entry.receipt_id) || entry.receipt_id < 1) {
          gaps.push('slo_snapshot_missing_receipt_id');
        }
        if (typeof entry.run_at !== 'string' || Number.isNaN(Date.parse(entry.run_at))) gaps.push('slo_snapshot_missing_run_at');
        if (!Array.isArray(entry.failing_checks)) gaps.push('slo_snapshot_missing_failing_checks');
      }
    }
  }
  return gaps;
}

export function assertActivationEvidenceComplete(evidence: unknown): void {
  const gaps = activationEvidenceGaps(evidence);
  if (gaps.length) throw new Error(`activation evidence incomplete: ${gaps.join(',')}`);
}

type LoadedActivationRow = { mode: unknown; enabled: unknown; updated_at: unknown; updated_by: unknown; rollback_procedure: unknown };
function activationState(row: LoadedActivationRow): ActivationState {
  const mode = typeof row.mode === 'string' ? assertKnownActivationMode(row.mode) : (() => { throw new Error('invalid activation mode row'); })();
  if (typeof row.enabled !== 'boolean' || (row.updated_at !== null && typeof row.updated_at !== 'string') ||
      (row.updated_by !== null && typeof row.updated_by !== 'string') ||
      (row.rollback_procedure !== null && typeof row.rollback_procedure !== 'string')) throw new Error(`invalid activation state row for ${mode}`);
  return { mode, enabled: row.enabled, updated_at: row.updated_at, updated_by: row.updated_by, rollback_procedure: row.rollback_procedure };
}

export async function loadActivationStates(sql: postgres.Sql): Promise<ActivationState[]> {
  const states = (await sql<LoadedActivationRow[]>`SELECT mode,enabled,updated_at::text,updated_by,rollback_procedure FROM campaign_activation_modes ORDER BY stage`).map(activationState);
  activationStateMap(states);
  return states;
}

function option(name: string): string | undefined {
  const inline = process.argv.find((argument) => argument.startsWith(`${name}=`));
  if (inline) return inline.slice(name.length + 1);
  const index = process.argv.indexOf(name);
  if (index < 0) return undefined;
  const value = process.argv[index + 1];
  if (!value || value.startsWith('--')) throw new Error(`${name} requires a value`);
  return value;
}
function requiredOption(name: string): string {
  const value = option(name);
  if (!value || !value.trim()) throw new Error(`${name} is required and must be non-empty`);
  return value;
}
function parseLimit(): number {
  const raw = option('--limit');
  if (raw === undefined) return 100;
  const limit = Number(raw);
  if (!Number.isInteger(limit) || limit < 1 || limit > 1000) throw new Error('--limit must be an integer from 1 to 1000');
  return limit;
}
function gitHead(): string | null {
  const result = Bun.spawnSync(['git', 'rev-parse', 'HEAD'], { stdout: 'pipe', stderr: 'pipe' });
  return result.exitCode === 0 ? new TextDecoder().decode(result.stdout).trim() || null : null;
}
async function campaignHealth(sql: postgres.Sql): Promise<Record<string, unknown> | null> {
  const rows = await sql<{ id: unknown; plan_hash: unknown; mode: unknown; input_as_of: unknown; applied_at: unknown }[]>`SELECT id,plan_hash,mode,input_as_of::text,applied_at::text FROM evidence_velocity_plans ORDER BY id DESC LIMIT 1`;
  if (!rows.length) return null;
  const row = rows[0];
  if ((typeof row.id !== 'string' && typeof row.id !== 'number') || typeof row.plan_hash !== 'string' || typeof row.mode !== 'string' ||
      typeof row.input_as_of !== 'string' || (row.applied_at !== null && typeof row.applied_at !== 'string')) throw new Error('invalid latest evidence_velocity_plans row');
  return { id: row.id, plan_hash: row.plan_hash, mode: row.mode, input_as_of: row.input_as_of, applied_at: row.applied_at };
}
async function evidenceSnapshot(
  sql: postgres.Sql, states: ActivationState[], slo: SloSnapshot, disarming = false,
): Promise<Record<string, unknown>> {
  let health: Record<string, unknown> | null;
  try { health = await campaignHealth(sql); }
  catch (error) { if (!disarming) throw error; health = null; }
  return {
    captured_at: new Date().toISOString(), git_head: gitHead(), states_before: states,
    campaign_health: health, slo_snapshot: slo,
  };
}

type TransitionResult = { transition_id: string | number | null; mode: string; previous_enabled: boolean; new_enabled: boolean; changed: boolean };
type ActivationPause = { pause_token: string };
export type CampaignControllerRunLease = {
  leaseToken: string;
  bindPlan: (planId: number) => Promise<void>;
  release: () => Promise<void>;
};

/** Serializes activation/revocation against controller writes. The database pause
 * remains authoritative; this helper only binds its opaque token to this session. */
export async function withCampaignControllerPaused<T>(
  sql: postgres.Sql, actor: string, reason: string, operation: () => Promise<T>,
  options: { recoverAbandoned?: boolean; canResume?: () => Promise<boolean> } = {},
): Promise<T> {
  let pauses: ActivationPause[];
  try {
    pauses = await sql<ActivationPause[]>`SELECT * FROM pause_campaign_activation_controller(${actor},${reason})`;
  } catch (error) {
    if (!options.recoverAbandoned) throw error;
    pauses = await sql<ActivationPause[]>`SELECT * FROM recover_abandoned_campaign_activation_pause(${actor},${reason})`;
  }
  if (pauses.length !== 1 || typeof pauses[0]?.pause_token !== 'string' || !pauses[0].pause_token) {
    throw new Error('invalid campaign controller pause receipt');
  }
  const token = pauses[0].pause_token;
  try {
    await sql`SELECT set_config('campaign.activation_pause_token',${token},false)`;
    return await operation();
  } finally {
    // A drill may have committed an enable but lost its rollback or receipt. In that
    // state resuming turns an incomplete proof into a live controller race. Clear the
    // session-local token either way, but resume only after its authoritative verifier
    // proves the exact baseline has returned.
    let mayResume = false;
    try { mayResume = options.canResume === undefined || await options.canResume(); }
    finally {
      await sql`SELECT set_config('campaign.activation_pause_token','',false)`;
      if (mayResume) await sql`SELECT resume_campaign_activation_controller(${token},${actor})`;
    }
  }
}

/** Bind one allocator apply run to the activation state it is allowed to mutate.
 * The database owns exclusion against a simultaneous activation drill; this helper
 * carries the opaque lease through the single Postgres.js session and always releases it. */
export async function acquireCampaignControllerRun(
  sql: postgres.Sql, plannerMode: string, runId: string,
): Promise<CampaignControllerRunLease> {
  if (plannerMode !== 'bounded_write' && plannerMode !== 'campaign') throw new Error(`controller run requires write mode; got ${plannerMode}`);
  if (!runId.trim()) throw new Error('controller run id must be non-empty');
  const leaseToken = randomUUID();
  await sql`SELECT acquire_campaign_activation_controller_run(${plannerMode},${runId},${leaseToken})`;
  await sql`SELECT set_config('campaign.controller_lease_token',${leaseToken},false)`;
  let released = false;
  return {
    leaseToken,
    bindPlan: async (planId: number) => {
      if (released) throw new Error('controller activation lease already released');
      if (!Number.isSafeInteger(planId) || planId <= 0) throw new Error('controller activation lease requires a positive plan id');
      await sql`SELECT bind_campaign_activation_controller_run(${leaseToken},${planId})`;
    },
    release: async () => {
      if (released) return;
      released = true;
      try { await sql`SELECT set_config('campaign.controller_lease_token','',false)`; }
      finally { await sql`SELECT release_campaign_activation_controller_run(${leaseToken})`; }
    },
  };
}

export async function mutateActivationMode(
  sql: postgres.Sql, mode: string, enabled: boolean, actor: string, reason: string, rollbackProcedure: string,
  rolledBackFrom: number | null = null, acknowledgeSlo: string | null = null,
  additionalEvidence: Record<string, unknown> = {},
): Promise<TransitionResult> {
  const states = await loadActivationStates(sql);
  const evaluation = evaluateActivationTransition(states, mode, enabled);
  if (!evaluation.allowed) throw new Error(`activation transition refused: ${evaluation.blockers.join(',')}`);
  const direction = transitionDirection(evaluation.changed, enabled);
  let snapshot: SloSnapshot;
  try { snapshot = await loadSloSnapshot(sql); }
  catch (error) {
    if (direction !== 'disarm') throw error;
    snapshot = unavailableSnapshot('reverse_check_receipt_read_failed');
  }
  const gate = evaluateEvidenceGate(
    direction, snapshot, acknowledgeSlo ? { actor, reason: acknowledgeSlo } : null,
  );
  if (!gate.allowed) {
    throw new Error(
      `activation arm refused on SLO evidence: ${gate.blockers.join(',')}` +
      ' — re-run with --acknowledge-slo "<why arming anyway is correct>" to record the override',
    );
  }
  // Caller metadata (such as the server-issued drill nonce) cannot override
  // the freshly read state or independent SLO provenance.
  const evidence = { ...additionalEvidence, ...await evidenceSnapshot(sql, states, gate.snapshot, direction === 'disarm') };
  assertActivationEvidenceComplete(evidence);
  const rows = await sql<TransitionResult[]>`SELECT * FROM set_campaign_activation_mode(${evaluation.mode},${enabled},${actor},${reason},${rollbackProcedure},${sql.json(evidence)},${rolledBackFrom})`;
  if (rows.length !== 1 || typeof rows[0].mode !== 'string' || typeof rows[0].previous_enabled !== 'boolean' ||
      typeof rows[0].new_enabled !== 'boolean' || typeof rows[0].changed !== 'boolean') throw new Error('invalid activation transition receipt');
  return rows[0];
}

async function latestUnrevertedEnableTransition(sql: postgres.Sql, mode: string): Promise<number | null> {
  const rows = await sql<{ id: unknown }[]>`
    SELECT enable_transition.id
    FROM campaign_activation_transitions enable_transition
    WHERE enable_transition.mode=${mode}
      AND enable_transition.previous_enabled=false
      AND enable_transition.new_enabled=true
      AND NOT EXISTS (
        SELECT 1 FROM campaign_activation_transitions rollback_transition
        WHERE rollback_transition.rolled_back_from=enable_transition.id
      )
    ORDER BY enable_transition.id DESC
    LIMIT 1
  `;
  if (!rows.length) return null;
  const id = Number(rows[0]?.id);
  if (!Number.isSafeInteger(id) || id <= 0) throw new Error('invalid unreverted activation transition');
  return id;
}

async function main(): Promise<void> {
  const verb = process.argv[2] ?? 'status';
  const url = process.env.DATABASE_URL;
  if (!url) throw new Error('DATABASE_URL is required');
  const sql = postgres(url, { max: 1 });
  try {
    if (verb === 'status') {
      const states = await loadActivationStates(sql);
      const map = activationStateMap(states);
      const current_stage = armedStage(map);
      process.stdout.write(JSON.stringify({ modes: CAMPAIGN_ACTIVATION_MODES, states, current_stage }, null, 2) + '\n');
      return;
    }
    if (verb === 'history') {
      const rawMode = option('--mode'); const mode = rawMode === undefined ? undefined : assertKnownActivationMode(rawMode);
      const limit = parseLimit();
      const rows = mode === undefined
        ? await sql`SELECT id,mode,previous_enabled,new_enabled,actor,reason,rollback_procedure,evidence,transitioned_at::text,rolled_back_from FROM campaign_activation_transitions ORDER BY id DESC LIMIT ${limit}`
        : await sql`SELECT id,mode,previous_enabled,new_enabled,actor,reason,rollback_procedure,evidence,transitioned_at::text,rolled_back_from FROM campaign_activation_transitions WHERE mode=${mode} ORDER BY id DESC LIMIT ${limit}`;
      process.stdout.write(JSON.stringify({ mode: mode ?? null, limit, transitions: rows }, null, 2) + '\n');
      return;
    }
    if (verb === 'slo') {
      process.stdout.write(JSON.stringify({ slo_snapshot: await loadSloSnapshot(sql) }, null, 2) + '\n');
      return;
    }
    if (verb === 'enable' || verb === 'disable' || verb === 'revoke') {
      const actor = requiredOption('--actor'); const reason = requiredOption('--reason');
      const mode = requiredOption('--mode');
      const enabled = verb === 'enable';
      // Every activation and emergency revocation first persists a controller pause.
      // `revoke` deliberately does not require an old transition receipt: it is the
      // recovery path after an enable call commits but its response is lost.
      const receipt = await withCampaignControllerPaused(sql, actor, reason, async () => {
        const rolledBackFrom = verb === 'revoke' ? await latestUnrevertedEnableTransition(sql, mode) : null;
        return mutateActivationMode(sql, mode, enabled, actor, reason,
          verb === 'revoke' ? `emergency revoke ${mode}; inspect campaign activation transition history` : requiredOption('--rollback-procedure'),
          rolledBackFrom, verb === 'revoke' ? null : option('--acknowledge-slo') ?? null);
      }, { recoverAbandoned: verb === 'revoke' });
      process.stdout.write(JSON.stringify({ receipt, recovery: verb === 'revoke' }, null, 2) + '\n');
      return;
    }
    if (verb === 'rollback') {
      const rawTransition = requiredOption('--transition');
      if (!/^\d+$/.test(rawTransition) || !Number.isSafeInteger(Number(rawTransition)) || Number(rawTransition) < 1) throw new Error('--transition must be a positive integer');
      const transitionId = Number(rawTransition);
      const prior = await sql<{ mode: unknown; previous_enabled: unknown }[]>`SELECT mode,previous_enabled FROM campaign_activation_transitions WHERE id=${transitionId}`;
      if (prior.length !== 1 || typeof prior[0].mode !== 'string' || typeof prior[0].previous_enabled !== 'boolean') throw new Error(`unknown activation transition ${transitionId}`);
      const actor = requiredOption('--actor'); const reason = requiredOption('--reason');
      const receipt = await withCampaignControllerPaused(sql, actor, reason, () => mutateActivationMode(sql, assertKnownActivationMode(prior[0].mode), prior[0].previous_enabled,
        actor, reason, `restore transition ${transitionId} by applying its previous_enabled state`, transitionId,
        option('--acknowledge-slo') ?? null));
      process.stdout.write(JSON.stringify({ rolled_back_transition: transitionId, receipt }, null, 2) + '\n');
      return;
    }
    throw new Error('verb must be status|slo|enable|disable|revoke|rollback|history');
  } finally { await sql.end({ timeout: 5 }); }
}
if (import.meta.main) main().catch((error: Error) => { console.error(`campaign_activation_controls: ${error.message}`); process.exit(1); });
