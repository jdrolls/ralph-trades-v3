/** #1240 deterministic, append-only campaign activation-control registry. */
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

export function assertActivationEnabled(states: readonly ActivationState[], mode: string): void {
  const knownMode = assertKnownActivationMode(mode);
  if (!activationStateMap(states).get(knownMode)) {
    throw new Error(`activation mode ${knownMode} is disabled; enable it via scripts/campaign_activation_controls.ts enable`);
  }
}

export function assertPlannerModeActivated(states: readonly ActivationState[], plannerMode: string): void {
  if (!Object.prototype.hasOwnProperty.call(PLANNER_MODE_ACTIVATION, plannerMode)) throw new Error(`unknown planner mode ${plannerMode}`);
  assertActivationEnabled(states, PLANNER_MODE_ACTIVATION[plannerMode as keyof typeof PLANNER_MODE_ACTIVATION]);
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
async function evidenceSnapshot(sql: postgres.Sql, states: ActivationState[]): Promise<Record<string, unknown>> {
  return { captured_at: new Date().toISOString(), git_head: gitHead(), states_before: states, campaign_health: await campaignHealth(sql) };
}

type TransitionResult = { transition_id: string | number | null; mode: string; previous_enabled: boolean; new_enabled: boolean; changed: boolean };
async function mutate(
  sql: postgres.Sql, mode: string, enabled: boolean, actor: string, reason: string, rollbackProcedure: string,
  rolledBackFrom: number | null = null,
): Promise<TransitionResult> {
  const states = await loadActivationStates(sql);
  const evaluation = evaluateActivationTransition(states, mode, enabled);
  if (!evaluation.allowed) throw new Error(`activation transition refused: ${evaluation.blockers.join(',')}`);
  const evidence = await evidenceSnapshot(sql, states);
  const rows = await sql<TransitionResult[]>`SELECT * FROM set_campaign_activation_mode(${evaluation.mode},${enabled},${actor},${reason},${rollbackProcedure},${sql.json(evidence)},${rolledBackFrom})`;
  if (rows.length !== 1 || typeof rows[0].mode !== 'string' || typeof rows[0].previous_enabled !== 'boolean' ||
      typeof rows[0].new_enabled !== 'boolean' || typeof rows[0].changed !== 'boolean') throw new Error('invalid activation transition receipt');
  return rows[0];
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
    if (verb === 'enable' || verb === 'disable') {
      const receipt = await mutate(sql, requiredOption('--mode'), verb === 'enable', requiredOption('--actor'), requiredOption('--reason'), requiredOption('--rollback-procedure'));
      process.stdout.write(JSON.stringify({ receipt }, null, 2) + '\n');
      return;
    }
    if (verb === 'rollback') {
      const rawTransition = requiredOption('--transition');
      if (!/^\d+$/.test(rawTransition) || !Number.isSafeInteger(Number(rawTransition)) || Number(rawTransition) < 1) throw new Error('--transition must be a positive integer');
      const transitionId = Number(rawTransition);
      const prior = await sql<{ mode: unknown; previous_enabled: unknown }[]>`SELECT mode,previous_enabled FROM campaign_activation_transitions WHERE id=${transitionId}`;
      if (prior.length !== 1 || typeof prior[0].mode !== 'string' || typeof prior[0].previous_enabled !== 'boolean') throw new Error(`unknown activation transition ${transitionId}`);
      const receipt = await mutate(sql, assertKnownActivationMode(prior[0].mode), prior[0].previous_enabled,
        requiredOption('--actor'), requiredOption('--reason'), `restore transition ${transitionId} by applying its previous_enabled state`, transitionId);
      process.stdout.write(JSON.stringify({ rolled_back_transition: transitionId, receipt }, null, 2) + '\n');
      return;
    }
    throw new Error('verb must be status|enable|disable|rollback|history');
  } finally { await sql.end({ timeout: 5 }); }
}
if (import.meta.main) main().catch((error: Error) => { console.error(`campaign_activation_controls: ${error.message}`); process.exit(1); });
