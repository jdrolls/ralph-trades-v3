/** #1100 executable, self-reverting proof that one activation stage can be walked back. */
import postgres from 'postgres';
import {
  CAMPAIGN_ACTIVATION_MODES, PLANNER_MODE_ACTIVATION, activationStateMap, armedStage, assertKnownActivationMode,
  activationDisabledMessage, assertPlannerModeActivated, loadActivationStates, withCampaignControllerPaused,
  campaignHealth, loadSloSnapshot, evaluateEvidenceGate, assertActivationEvidenceComplete, type SloSnapshot,
  type ActivationState, type CampaignActivationMode,
} from './campaign_activation_controls.ts';

export const DRILL_MAX_AGE_DAYS = 90;
export const DRILL_CANARY_MAX_AGE_HOURS = 26;
const MAX_CLOCK_SKEW_MS = 5 * 60_000;
export const DRILL_INDEPENDENT_CANARY_WAIT_MS = 120_000;
export const DRILL_INDEPENDENT_CANARY_POLL_MS = 1_000;
export type DrillStepId = 'observe_only_baseline' | 'bounded_write_armed' | 'bounded_write_authority_granted' | 'canary_blast_radius_verified' | 'rolled_back_to_baseline' | 'bounded_write_authority_revoked';
export type DrillStep = { id: DrillStepId; ok: boolean; reason: string; evidence: Record<string, unknown> };
export type CapabilityProbe = { granted: boolean; error: string | null };
export type CanaryValidation = { ok: boolean; reason: string; evidence: Record<string, unknown> };
type TransitionReceipt = Record<string, unknown>;

const STEP_IDS: readonly DrillStepId[] = ['observe_only_baseline', 'bounded_write_armed', 'bounded_write_authority_granted', 'canary_blast_radius_verified', 'rolled_back_to_baseline', 'bounded_write_authority_revoked'];
const positiveInteger = (value: unknown): number | null => {
  const parsed = typeof value === 'number' ? value : typeof value === 'string' && /^\d+$/.test(value) ? Number(value) : NaN;
  return Number.isSafeInteger(parsed) && parsed > 0 ? parsed : null;
};
const stageFor = (mode: string) => CAMPAIGN_ACTIVATION_MODES.find((entry) => entry.mode === mode)?.stage;
const modeMap = (states: readonly ActivationState[]) => [...activationStateMap(states).entries()].sort(([left], [right]) => left.localeCompare(right));
export function activationStatesMatch(baseline: readonly ActivationState[], current: readonly ActivationState[]): boolean {
  try { return JSON.stringify(modeMap(baseline)) === JSON.stringify(modeMap(current)); } catch { return false; }
}
const stateEvidence = (states: readonly ActivationState[]) => {
  try { return Object.fromEntries(modeMap(states)); } catch { return { registry_incomplete: true }; }
};
const step = (id: DrillStepId, ok: boolean, reason: string, evidence: Record<string, unknown>): DrillStep => ({ id, ok, reason, evidence });

export function plannerModeFor(mode: string): string | null {
  return Object.entries(PLANNER_MODE_ACTIVATION).find(([, activationMode]) => activationMode === mode)?.[0] ?? null;
}
export const expectedRefusalMessage = activationDisabledMessage;
export function higherPlannerModeFor(mode: string): { planner_mode: string; activation_mode: CampaignActivationMode } | null {
  const drilledStage = stageFor(mode);
  if (drilledStage === undefined) return null;
  const candidate = Object.entries(PLANNER_MODE_ACTIVATION)
    .map(([planner_mode, activation_mode]) => ({ planner_mode, activation_mode, stage: stageFor(activation_mode) }))
    .filter((entry): entry is { planner_mode: string; activation_mode: CampaignActivationMode; stage: number } => entry.stage !== undefined && entry.stage > drilledStage)
    .sort((left, right) => left.stage - right.stage)[0];
  return candidate ? { planner_mode: candidate.planner_mode, activation_mode: candidate.activation_mode } : null;
}
export function probeActivationCapability(states: readonly ActivationState[], plannerMode: string): CapabilityProbe {
  try { assertPlannerModeActivated(states, plannerMode); return { granted: true, error: null }; }
  catch (caught) { return { granted: false, error: caught instanceof Error ? caught.message : String(caught) }; }
}

export function evaluateAuthorityGranted(armedStates: readonly ActivationState[], drilledMode: string, probe: CapabilityProbe): DrillStep {
  const plannerMode = plannerModeFor(drilledMode);
  const evidence = { drilled_mode: drilledMode, planner_mode: plannerMode, probe };
  if (plannerMode === null) return step('bounded_write_authority_granted', false, 'no_capability_probe_for_mode', evidence);
  if (!probe.granted) return step('bounded_write_authority_granted', false, 'authority_not_granted_while_armed', evidence);
  return step('bounded_write_authority_granted', probe.error === null, probe.error === null ? 'ok' : 'authority_probe_inconsistent', evidence);
}

export function evaluateAuthorityRevoked(restoredStates: readonly ActivationState[], drilledMode: string, probe: CapabilityProbe, expectedRefusal: string): DrillStep {
  const plannerMode = plannerModeFor(drilledMode);
  const evidence = { drilled_mode: drilledMode, planner_mode: plannerMode, expected_refusal: expectedRefusal, probe };
  if (plannerMode === null) return step('bounded_write_authority_revoked', false, 'no_capability_probe_for_mode', evidence);
  if (probe.granted) return step('bounded_write_authority_revoked', false, 'authority_still_granted_after_rollback', evidence);
  return step('bounded_write_authority_revoked', probe.error === expectedRefusal,
    probe.error === expectedRefusal ? 'ok' : 'authority_refusal_misattributed', evidence);
}

export function evaluateBaseline(states: readonly ActivationState[], drilledMode: string): DrillStep {
  const drilledStage = stageFor(drilledMode);
  try {
    const map = activationStateMap(states);
    if (!drilledStage) return step('observe_only_baseline', false, 'registry_incomplete', { drilled_mode: drilledMode });
    if (map.get(assertKnownActivationMode(drilledMode)) === true) {
      return step('observe_only_baseline', false, 'drilled_mode_already_enabled', { drilled_mode: drilledMode, drilled_stage: drilledStage, armed_stage: armedStage(map) });
    }
    const currentStage = armedStage(map);
    return step('observe_only_baseline', currentStage === drilledStage - 1,
      currentStage === drilledStage - 1 ? 'ok' : 'armed_stage_not_immediately_below_drilled_stage',
      { drilled_mode: drilledMode, drilled_stage: drilledStage, armed_stage: currentStage, states: stateEvidence(states) });
  } catch {
    return step('observe_only_baseline', false, 'registry_incomplete', { drilled_mode: drilledMode });
  }
}

export function evaluateArmed(
  baselineStates: readonly ActivationState[], armedStates: readonly ActivationState[], drilledMode: string, transition: TransitionReceipt,
): DrillStep {
  const drilledStage = stageFor(drilledMode);
  const evidence = { drilled_mode: drilledMode, drilled_stage: drilledStage ?? null, baseline_states: stateEvidence(baselineStates), armed_states: stateEvidence(armedStates), transition };
  if (transition.changed === false) return step('bounded_write_armed', false, 'transition_not_recorded', evidence);
  if (transition.changed !== true || transition.previous_enabled !== false || transition.new_enabled !== true || positiveInteger(transition.transition_id) === null) {
    return step('bounded_write_armed', false, 'transition_receipt_malformed', evidence);
  }
  try {
    const currentStage = armedStage(activationStateMap(armedStates));
    return step('bounded_write_armed', currentStage === drilledStage,
      currentStage === drilledStage ? 'ok' : 'armed_stage_did_not_advance', { ...evidence, armed_stage: currentStage });
  } catch {
    return step('bounded_write_armed', false, 'armed_stage_did_not_advance', evidence);
  }
}

export function validateActualCanaryEvidence(receipt: Record<string, unknown> | null, now = new Date()): CanaryValidation {
  if (!receipt) return { ok: false, reason: 'canary_receipt_missing', evidence: {} };
  const runAt = typeof receipt.run_at === 'string' ? new Date(receipt.run_at) : null;
  const ageHours = runAt && !Number.isNaN(runAt.getTime()) ? (now.getTime() - runAt.getTime()) / 3_600_000 : null;
  const base = { reverse_check_id: receipt.id ?? null, run_at: receipt.run_at ?? null, status: receipt.status ?? null, age_hours: ageHours };
  if (ageHours === null) return { ok: false, reason: 'canary_receipt_time_invalid', evidence: base };
  if (runAt!.getTime() - now.getTime() > MAX_CLOCK_SKEW_MS) return { ok: false, reason: 'canary_receipt_in_future', evidence: base };
  if (ageHours > DRILL_CANARY_MAX_AGE_HOURS) return { ok: false, reason: 'canary_receipt_stale', evidence: base };
  if (receipt.status !== 'healthy') return { ok: false, reason: 'canary_reverse_check_not_healthy', evidence: base };
  const checks = Array.isArray(receipt.checks) ? receipt.checks : [];
  const matching = checks.filter((candidate) => candidate && typeof candidate === 'object'
    && (candidate as Record<string, unknown>).id === 'canary_expected_commit_and_canary_first_verified');
  if (matching.length !== 1) return { ok: false, reason: 'canary_check_missing_or_duplicated', evidence: { ...base, matching_checks: matching.length } };
  const check = matching[0] as Record<string, unknown>;
  const evidence = check.evidence && typeof check.evidence === 'object' && !Array.isArray(check.evidence)
    ? check.evidence as Record<string, unknown> : null;
  const subchecks = Array.isArray(evidence?.checks) ? evidence.checks : [];
  const reasons = Array.isArray(evidence?.reasons) ? evidence.reasons : null;
  const identityComplete = ['feature_name', 'expected_commit', 'affected_path'].every((key) => typeof evidence?.[key] === 'string' && String(evidence[key]).trim());
  const subchecksPass = subchecks.length > 0 && subchecks.every((candidate) => candidate && typeof candidate === 'object'
    && (candidate as Record<string, unknown>).ok === true);
  const expectedCommit = typeof evidence?.expected_commit === 'string' ? evidence.expected_commit : '';
  const actualPass = check.ok === true && check.blocking === true && evidence?.result === 'pass' && identityComplete
    && /^[0-9a-f]{7,64}$/.test(expectedCommit) && subchecksPass && reasons?.length === 0;
  const normalized = { ...base, check_id: check.id, check_ok: check.ok, result: evidence?.result ?? null,
    feature_name: evidence?.feature_name ?? null, expected_commit: evidence?.expected_commit ?? null,
    affected_path: evidence?.affected_path ?? null, checks: subchecks, reasons };
  return actualPass
    ? { ok: true, reason: 'ok', evidence: normalized }
    : { ok: false, reason: 'canary_execution_not_proven', evidence: normalized };
}

/** Wait only for a receipt the independent producer explicitly acknowledges for
 * this server-issued session. The drill cannot invoke or manufacture that receipt. */
export async function waitForIndependentCanary<T>(
  lookup: () => Promise<T | null>, options: { timeoutMs?: number; pollMs?: number; sleep?: (ms: number) => Promise<void> } = {},
): Promise<T> {
  const timeoutMs = options.timeoutMs ?? DRILL_INDEPENDENT_CANARY_WAIT_MS;
  const pollMs = options.pollMs ?? DRILL_INDEPENDENT_CANARY_POLL_MS;
  const sleep = options.sleep ?? ((ms: number) => new Promise<void>((resolve) => setTimeout(resolve, ms)));
  const deadline = Date.now() + timeoutMs;
  while (true) {
    const receipt = await lookup();
    if (receipt !== null) return receipt;
    if (Date.now() >= deadline) throw new Error('independent drill canary acknowledgement timed out');
    await sleep(Math.min(pollMs, Math.max(1, deadline - Date.now())));
  }
}

export function evaluateCanaryBlastRadius(
  baselineStates: readonly ActivationState[], armedStates: readonly ActivationState[], drilledMode: string, newTransitionCount: number,
  higherStageProbe: CapabilityProbe, actualCanary: CanaryValidation,
): DrillStep {
  let changedModes: string[] = [];
  try {
    const baseline = new Map(modeMap(baselineStates)); const armed = new Map(modeMap(armedStates));
    changedModes = [...new Set([...baseline.keys(), ...armed.keys()])].filter((mode) => baseline.get(mode) !== armed.get(mode)).sort();
  } catch { changedModes = ['registry_incomplete']; }
  const higherPlannerMode = higherPlannerModeFor(drilledMode);
  const higherStageMode = higherPlannerMode?.activation_mode ?? null;
  const evidence = { changed_modes: changedModes, transition_delta: newTransitionCount, higher_stage_probe: higherStageProbe,
    higher_stage_mode: higherStageMode, actual_canary: actualCanary.evidence };
  if (!actualCanary.ok) return step('canary_blast_radius_verified', false, actualCanary.reason, evidence);
  if (changedModes.length !== 1) return step('canary_blast_radius_verified', false, 'unexpected_modes_changed', evidence);
  if (changedModes[0] !== drilledMode) return step('canary_blast_radius_verified', false, 'drilled_mode_unchanged', evidence);
  if (newTransitionCount !== 1) return step('canary_blast_radius_verified', false, 'unexpected_transition_count', evidence);
  if (higherPlannerMode === null) return step('canary_blast_radius_verified', false, 'no_higher_stage_capability_probe', evidence);
  if (higherStageProbe.granted) return step('canary_blast_radius_verified', false, 'canary_blast_radius_exceeded', evidence);
  const expectedRefusal = expectedRefusalMessage(higherPlannerMode.activation_mode);
  return step('canary_blast_radius_verified', higherStageProbe.error === expectedRefusal,
    higherStageProbe.error === expectedRefusal ? 'ok' : 'higher_stage_refusal_misattributed', evidence);
}

/** `rollbackRow` is the PERSISTED campaign_activation_transitions row, not the
 *  set_campaign_activation_mode receipt: the function returns
 *  (transition_id, mode, previous_enabled, new_enabled, changed) and never echoes
 *  `rolled_back_from`, so asserting the link against the receipt asserts a field
 *  that can never be present. The link is proof only where it is stored. */
export function evaluateRollback(
  baselineStates: readonly ActivationState[], restoredStates: readonly ActivationState[], rollbackRow: TransitionReceipt | null, enableTransitionId: number | null,
): DrillStep {
  const baseEvidence = { enable_transition_id: enableTransitionId, rollback_transition: rollbackRow };
  if (rollbackRow === null) return step('rolled_back_to_baseline', false, 'rollback_transition_missing', { ...baseEvidence, unrestored_modes: [] });
  if (enableTransitionId === null || positiveInteger(rollbackRow.rolled_back_from) !== enableTransitionId) return step('rolled_back_to_baseline', false, 'rollback_not_linked_to_enable', { ...baseEvidence, unrestored_modes: [] });
  if (rollbackRow.previous_enabled !== true || rollbackRow.new_enabled !== false) {
    return step('rolled_back_to_baseline', false, 'rollback_transition_malformed', { ...baseEvidence, unrestored_modes: [] });
  }
  let unrestoredModes: string[];
  try {
    const baseline = new Map(modeMap(baselineStates)); const restored = new Map(modeMap(restoredStates));
    unrestoredModes = [...new Set([...baseline.keys(), ...restored.keys()])].filter((mode) => baseline.get(mode) !== restored.get(mode)).sort();
  } catch { unrestoredModes = ['registry_incomplete']; }
  return step('rolled_back_to_baseline', unrestoredModes.length === 0,
    unrestoredModes.length === 0 ? 'ok' : 'state_not_restored', { ...baseEvidence, unrestored_modes: unrestoredModes });
}

export function drillOutcome(steps: readonly DrillStep[], reverted: boolean): { outcome: 'passed' | 'failed' | 'failed_unreverted'; failure_reason: string | null } {
  if (!reverted) {
    const failed = steps.find((entry) => !entry.ok);
    return { outcome: 'failed_unreverted', failure_reason: `unreverted:${failed ? `${failed.id}:${failed.reason}` : 'registry_not_restored'}` };
  }
  // Do not let an empty ledger pass through Array.every's vacuous truth.
  const completeLedger = steps.length === STEP_IDS.length && STEP_IDS.every((id) => steps.filter((entry) => entry.id === id).length === 1);
  if (!completeLedger) return { outcome: 'failed', failure_reason: 'incomplete_step_ledger' };
  const failed = steps.find((entry) => !entry.ok);
  return failed ? { outcome: 'failed', failure_reason: `${failed.id}:${failed.reason}` } : { outcome: 'passed', failure_reason: null };
}

/** Backfilled entries mean execution stopped before their checks ran; they do not
 * claim a production-state verdict that the drill did not observe. */
export function backfillAbortedSteps(steps: DrillStep[], error: Error | null): void {
  if (error === null) return;
  while (steps.length < STEP_IDS.length) {
    const id = STEP_IDS[steps.length];
    steps.push(step(id, false, 'drill_aborted_before_step', {
      error: error.message,
      ...(id === 'rolled_back_to_baseline' ? { unrestored_modes: [] } : {}),
    }));
  }
}

/** Page before persistence because the receipt database can be the failed dependency.
 * A failed page is also a recovery event: emit the structured receipt payload before
 * rethrowing, never claim delivery, and leave the pause-resume gate unsatisfied. */
export async function pageBeforePersistingReceipt<T>(
  outcome: ReturnType<typeof drillOutcome>, mode: string, receiptPayload: Record<string, unknown>,
  page: (outcome: ReturnType<typeof drillOutcome>, mode: string) => Promise<void>, persist: () => Promise<T>,
): Promise<T> {
  try {
    await page(outcome, mode);
  } catch (caught) {
    const error = caught instanceof Error ? caught : new Error(String(caught));
    process.stderr.write(`${JSON.stringify({ receipt_unpersisted: receiptPayload, page_error: error.message })}\n`);
    throw caught;
  }
  try {
    return await persist();
  } catch (caught) {
    const error = caught instanceof Error ? caught : new Error(String(caught));
    process.stderr.write(`${JSON.stringify({ receipt_unpersisted: receiptPayload, persistence_error: error.message })}\n`);
    throw caught;
  }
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
function gitHead(): string | null {
  const result = Bun.spawnSync(['git', 'rev-parse', 'HEAD'], { stdout: 'pipe', stderr: 'pipe' });
  return result.exitCode === 0 ? new TextDecoder().decode(result.stdout).trim() || null : null;
}
async function transitionCount(sql: postgres.Sql): Promise<number> {
  const rows = await sql<{ count: unknown }[]>`SELECT count(*)::bigint AS count FROM campaign_activation_transitions`;
  const count = rows.length === 1 ? positiveInteger(rows[0].count) ?? (Number(rows[0].count) === 0 ? 0 : null) : null;
  if (count === null) throw new Error('invalid campaign activation transition count');
  return count;
}
/** Use the same evidence contract as operator transitions. Unavailable telemetry
 * refuses an arm; it is recorded explicitly without preventing a rollback. */
export async function drillTransitionEvidence(
  states: ActivationState[], enabled: boolean,
  loadSlo: () => Promise<SloSnapshot>, loadHealth: () => Promise<Record<string, unknown> | null>,
): Promise<Record<string, unknown>> {
  let slo: SloSnapshot;
  let health: Record<string, unknown> | null;
  try { slo = await loadSlo(); }
  catch (error) {
    if (enabled) throw error;
    slo = { available: false, source: 'evidence_velocity_campaign_reverse_check_results',
      receipt_id: null, run_at: null, age_hours: null, status: null, failing_checks: [], reason: 'receipt_read_failed' };
  }
  try { health = await loadHealth(); }
  catch (error) { if (enabled) throw error; health = null; }
  const gate = evaluateEvidenceGate(enabled ? 'arm' : 'disarm', slo, null);
  if (!gate.allowed) throw new Error(`activation drill arm refused on SLO evidence: ${gate.blockers.join(',')}`);
  const evidence = { captured_at: new Date().toISOString(), states_before: states,
    campaign_health: health, slo_snapshot: gate.snapshot };
  assertActivationEvidenceComplete(evidence);
  return evidence;
}

async function setActivationMode(
  sql: postgres.Sql, mode: string, enabled: boolean, actor: string, reason: string, rollbackProcedure: string,
  evidence: Record<string, unknown>, rolledBackFrom: number | null,
): Promise<TransitionReceipt> {
  const completeEvidence = { ...evidence, ...await drillTransitionEvidence(
    await loadActivationStates(sql), enabled, () => loadSloSnapshot(sql), () => campaignHealth(sql),
  ) };
  const rows = await sql<Record<string, unknown>[]>`SELECT * FROM set_campaign_activation_mode(${mode},${enabled},${actor},${reason},${rollbackProcedure},${sql.json(completeEvidence)},${rolledBackFrom})`;
  if (rows.length !== 1 || !rows[0] || typeof rows[0] !== 'object') throw new Error('invalid activation transition receipt');
  return rows[0];
}
async function beginDrillSession(sql: postgres.Sql, actor: string, mode: CampaignActivationMode): Promise<string> {
  const rows = await sql<{ session_token: unknown }[]>`SELECT * FROM begin_campaign_activation_drill(${actor},${mode})`;
  const token = rows.length === 1 && typeof rows[0]?.session_token === 'string' ? rows[0].session_token : null;
  if (!token) throw new Error('invalid server-owned activation drill session receipt');
  await sql`SELECT set_config('campaign.activation_drill_session_token',${token},false)`;
  return token;
}
/** The persisted transition row is the only place `rolled_back_from` lives. */
async function transitionRow(sql: postgres.Sql, id: number | null): Promise<TransitionReceipt | null> {
  if (id === null) return null;
  const rows = await sql<Record<string, unknown>[]>`SELECT id,mode,previous_enabled,new_enabled,rolled_back_from,transitioned_at::text
    FROM campaign_activation_transitions WHERE id=${id}`;
  if (rows.length > 1) throw new Error('invalid activation transition lookup');
  return rows[0] ?? null;
}
async function requestedIndependentCanary(sql: postgres.Sql, sessionToken: string): Promise<Record<string, unknown> | null> {
  const rows = await sql<Record<string, unknown>[]>`SELECT id,run_at::text,status,checks
    FROM evidence_velocity_campaign_reverse_check_results
    WHERE payload->>'activation_drill_session_token'=${sessionToken}
    ORDER BY run_at DESC,id DESC LIMIT 1`;
  if (rows.length > 1 || (rows[0] !== undefined && (!rows[0] || typeof rows[0] !== 'object'))) throw new Error('invalid reverse-check receipt');
  return rows[0] ?? null;
}
async function requestIndependentCanary(sql: postgres.Sql, sessionToken: string, enableTransitionId: number): Promise<void> {
  await sql`SELECT request_campaign_activation_drill_canary(${sessionToken},${enableTransitionId},${Math.floor(DRILL_INDEPENDENT_CANARY_WAIT_MS / 1000)})`;
}
async function persistRecoveredFailure(sql: postgres.Sql, sessionToken: string, steps: DrillStep[], enableId: number | null, rollbackId: number | null, reason: string): Promise<Record<string, unknown>[]> {
  if (enableId === null || rollbackId === null) throw new Error('cannot persist recovered drill failure without linked transitions');
  return await sql<Record<string, unknown>[]>`SELECT * FROM record_campaign_activation_drill_failure(
    ${sessionToken},${sql.json(steps)},${enableId},${rollbackId},${reason})`;
}
export function assertWarningPageDelivered(exitCode: number): void {
  if (exitCode !== 0) throw new Error(`campaign activation drill warning page failed with exit ${exitCode}`);
}

/** Pages on WARNING (INFO/DIGEST map to a batch that is never drained — gotcha #104/#105),
 *  through the notify chokepoint resolved from THIS file's directory: a drill invoked from
 *  any cwd must still be able to page. */
async function pageUnreverted(outcome: ReturnType<typeof drillOutcome>, mode: string): Promise<void> {
  if (outcome.outcome === 'passed') return;
  const notifier = Bun.spawn(['bash', `${import.meta.dir}/notify.sh`, '--type', 'campaign_activation_drill', '--subject', 'Activation drill failed',
    '--severity', 'WARNING', '--source', 'campaign_activation_drill', '--message', `Activation drill for ${mode} ${outcome.outcome}: ${outcome.failure_reason}`], { stdout: 'inherit', stderr: 'inherit' });
  assertWarningPageDelivered(await notifier.exited);
}

async function latestCommittedEnable(
  sql: postgres.Sql, mode: CampaignActivationMode, actor: string, startedAt: Date,
): Promise<TransitionReceipt> {
  const rows = await sql<Record<string, unknown>[]>`SELECT id AS transition_id,mode,previous_enabled,new_enabled,changed,transitioned_at::text
    FROM campaign_activation_transitions
    WHERE mode=${mode} AND actor=${actor} AND previous_enabled=false AND new_enabled=true AND transitioned_at>=${startedAt.toISOString()}
    ORDER BY id DESC LIMIT 2`;
  if (rows.length !== 1 || positiveInteger(rows[0]?.transition_id) === null) {
    throw new Error(`unable to identify exactly one committed enable transition for ${mode}`);
  }
  return rows[0];
}

async function run(sql: postgres.Sql): Promise<number> {
  const actor = requiredOption('--actor'); const reason = requiredOption('--reason');
  const mode = assertKnownActivationMode(option('--mode') ?? 'controller_bounded_write');
  if (process.argv.includes('--dry-run')) {
    const baseline = await loadActivationStates(sql); const baselineStep = evaluateBaseline(baseline, mode);
    process.stdout.write(JSON.stringify({ mode, dry_run: true, step: baselineStep, plan: STEP_IDS }, null, 2) + '\n');
    return baselineStep.ok ? 0 : 1;
  }
  // Refuse known degraded evidence before acquiring the persistent pause. The
  // transition repeats this check under the pause to catch intervening changes.
  await drillTransitionEvidence(await loadActivationStates(sql), true,
    () => loadSloSnapshot(sql), () => campaignHealth(sql));
  let baseline: ActivationState[] | null = null;
  let receiptPersisted = false;
  let warningPageDelivered = false;
  let failureRequiresWarning = false;
  return withCampaignControllerPaused(sql, actor, `activation drill: ${reason}`, async () => {
    baseline = await loadActivationStates(sql); const baselineStep = evaluateBaseline(baseline, mode);
    if (!baselineStep.ok) {
      process.stdout.write(JSON.stringify({ step: baselineStep }, null, 2) + '\n');
      console.error(`campaign_activation_drill: ${baselineStep.reason}`);
      return 1;
    }
    const drilledStage = stageFor(mode)!; const steps: DrillStep[] = [baselineStep];
    const startedAt = new Date(); let drillSessionToken: string | null = null; let enableTransition: TransitionReceipt | null = null; let rollbackTransition: TransitionReceipt | null = null;
    let canaryEvidence: Record<string, unknown> | null = null; let finalStates: ActivationState[] | null = null; let error: Error | null = null;
    let rollbackStepCompleted = false;
    try {
      const countBefore = await transitionCount(sql);
      drillSessionToken = await beginDrillSession(sql, actor, mode);
      enableTransition = await setActivationMode(sql, mode, true, actor, `activation drill: ${reason}`,
        `DATABASE_URL="$DATABASE_URL" bun scripts/campaign_activation_controls.ts revoke --mode ${mode} --actor ${actor} --reason "recover activation drill"`,
        { drill: true, drill_session_token: drillSessionToken, captured_at: startedAt.toISOString(), git_head: gitHead(), states_before: baseline }, null);
      const armedStates = await loadActivationStates(sql); const countAfter = await transitionCount(sql);
      steps.push(evaluateArmed(baseline, armedStates, mode, enableTransition));
      const plannerMode = plannerModeFor(mode);
      steps.push(evaluateAuthorityGranted(armedStates, mode, plannerMode === null ? { granted: false, error: null } : probeActivationCapability(armedStates, plannerMode)));
      const enableId = positiveInteger(enableTransition.transition_id);
      if (drillSessionToken === null || enableId === null) throw new Error('cannot request independent canary without a persisted drill enable transition');
      await requestIndependentCanary(sql, drillSessionToken, enableId);
      console.error(`campaign_activation_drill: waiting up to ${DRILL_INDEPENDENT_CANARY_WAIT_MS / 1000}s for the independent reverse-check producer to acknowledge session ${drillSessionToken}`);
      canaryEvidence = await waitForIndependentCanary(() => requestedIndependentCanary(sql, drillSessionToken));
      const actualCanary = validateActualCanaryEvidence(canaryEvidence);
      const higherPlannerMode = higherPlannerModeFor(mode);
      steps.push(evaluateCanaryBlastRadius(baseline, armedStates, mode, countAfter - countBefore,
        higherPlannerMode === null ? { granted: false, error: null } : probeActivationCapability(armedStates, higherPlannerMode.planner_mode), actualCanary));
      rollbackTransition = await setActivationMode(sql, mode, false, actor, `activation drill rollback: ${reason}`,
        `restore activation transition ${enableId ?? 'unknown'} for ${mode}`, { drill: true, drill_session_token: drillSessionToken, captured_at: new Date().toISOString(), git_head: gitHead() }, enableId);
      finalStates = await loadActivationStates(sql);
      steps.push(evaluateRollback(baseline, finalStates, await transitionRow(sql, positiveInteger(rollbackTransition.transition_id)), enableId));
      rollbackStepCompleted = steps[steps.length - 1].ok;
      steps.push(evaluateAuthorityRevoked(finalStates, mode, plannerMode === null ? { granted: false, error: null } : probeActivationCapability(finalStates, plannerMode), expectedRefusalMessage(mode)));
    } catch (caught) {
      error = caught instanceof Error ? caught : new Error(String(caught));
    } finally {
      // Query authoritative state even when the enable call committed but its response
      // was lost. A recovered transition id lets rollback remain linked and auditable.
      if (!rollbackStepCompleted) {
        try {
          const stillArmed = activationStateMap(await loadActivationStates(sql)).get(mode) === true;
          if (stillArmed) {
            if (positiveInteger(enableTransition?.transition_id) === null) enableTransition = await latestCommittedEnable(sql, mode, actor, startedAt);
            const enableId = positiveInteger(enableTransition?.transition_id);
            rollbackTransition = await setActivationMode(sql, mode, false, actor, `activation drill finally rollback: ${reason}`,
              `restore activation transition ${enableId ?? 'unknown'} for ${mode}`, { drill: true, drill_session_token: drillSessionToken, captured_at: new Date().toISOString(), git_head: gitHead() }, enableId);
          }
        } catch (caught) { error ??= caught instanceof Error ? caught : new Error(String(caught)); }
      }
      try { finalStates = await loadActivationStates(sql); } catch (caught) { error ??= caught instanceof Error ? caught : new Error(String(caught)); }
    }
    backfillAbortedSteps(steps, error);
    let reverted = false;
    if (finalStates) {
      try { reverted = JSON.stringify(modeMap(finalStates)) === JSON.stringify(modeMap(baseline)) && activationStateMap(finalStates).get(mode) === false; } catch { reverted = false; }
    }
    const outcome = drillOutcome(steps, reverted);
    failureRequiresWarning = outcome.outcome !== 'passed';
    const receiptPayload = {
      started_at: startedAt.toISOString(), actor, git_head: gitHead(), drilled_mode: mode, drilled_stage: drilledStage,
      outcome: outcome.outcome, baseline_states: baseline, final_states: finalStates, steps,
      enable_transition_id: positiveInteger(enableTransition?.transition_id), rollback_transition_id: positiveInteger(rollbackTransition?.transition_id),
      canary_evidence: canaryEvidence, failure_reason: outcome.failure_reason,
    };
    const persistReceipt = async () => {
      if (drillSessionToken === null) throw new Error('cannot persist drill receipt without a server-owned session');
      if (outcome.outcome !== 'passed') {
        const persisted = await persistRecoveredFailure(sql, drillSessionToken, receiptPayload.steps,
          receiptPayload.enable_transition_id, receiptPayload.rollback_transition_id, outcome.failure_reason ?? 'drill_failed');
        if (persisted.length !== 1) throw new Error('invalid recovered failed drill receipt');
        return persisted;
      }
      if (receiptPayload.canary_evidence === null) throw new Error('cannot persist passed drill receipt without independent canary evidence');
      const persisted = await sql<Record<string, unknown>[]>`SELECT * FROM record_campaign_activation_drill_run(
        ${drillSessionToken},${sql.json(receiptPayload.steps)},${receiptPayload.enable_transition_id},
        ${receiptPayload.rollback_transition_id},${positiveInteger(receiptPayload.canary_evidence.id)})`;
      if (persisted.length !== 1) throw new Error('invalid activation drill receipt');
      return persisted;
    };
    // Every failed drill pages before persistence. If the failed-receipt write
    // itself is unavailable, the alert is still durable evidence and
    // `receiptPersisted` remains false, so the controller pause cannot resume.
    // A restored baseline resumes only after the receipt then persists.
    const rows = await pageBeforePersistingReceipt(outcome, mode, receiptPayload, async (pageOutcome, pageMode) => {
      await pageUnreverted(pageOutcome, pageMode);
      if (pageOutcome.outcome !== 'passed') warningPageDelivered = true;
    }, persistReceipt);
    receiptPersisted = true;
    process.stdout.write(JSON.stringify({ receipt: rows[0] }, null, 2) + '\n');
    return outcome.outcome === 'passed' ? 0 : 1;
  }, {
    // A failed receipt write is unresolved authority, even when rollback appeared to
    // succeed. Only an authoritative post-write read of the exact original map may
    // release the persisted controller pause.
    canResume: async () => receiptPersisted && (!failureRequiresWarning || warningPageDelivered) && baseline !== null
      && activationStatesMatch(baseline, await loadActivationStates(sql)),
  });
}

async function main(): Promise<void> {
  const verb = process.argv[2] ?? 'status'; const url = process.env.DATABASE_URL;
  if (!url) throw new Error('DATABASE_URL is required');
  const sql = postgres(url, { max: 1 });
  try {
    if (verb === 'status') {
      const rows = await sql<Record<string, unknown>[]>`SELECT * FROM campaign_activation_drill_runs ORDER BY finished_at DESC NULLS LAST,id DESC LIMIT 1`;
      if (rows.length > 1) throw new Error('invalid activation drill status');
      process.stdout.write(JSON.stringify(rows[0] ?? null, null, 2) + '\n');
      return;
    }
    if (verb === 'run') { process.exitCode = await run(sql); return; }
    throw new Error('verb must be run|status');
  } finally { await sql.end({ timeout: 5 }); }
}
if (import.meta.main) main().catch((error: Error) => { console.error(`campaign_activation_drill: ${error.message}`); process.exit(1); });
