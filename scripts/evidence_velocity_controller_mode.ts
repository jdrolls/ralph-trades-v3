/** #1242 activation-gated controller-mode resolver for the scheduled evening chain.
 *
 * Before this existed, the scheduled wrapper was hardcoded to `--mode observe`,
 * so the #1240 ten-stage activation registry had no consumer on the controller
 * leg: an operator could complete the #1099 three-session shadow rollout, arm
 * `controller_bounded_write` with a full receipt, and the daily run would still
 * plan-and-record forever. Campaign progress was reachable only by remembering
 * to type a separate manual CLI invocation.
 *
 * This resolver is the missing bridge, and nothing more. It is READ-ONLY: it
 * never records, applies, or arms anything. It turns the armed contiguous stage
 * into the planner mode that stage already authorises, and refuses to promote
 * past `observe` unless every precondition is affirmatively true.
 *
 * Two deliberate design choices are worth naming, because the obvious
 * alternatives are wrong:
 *
 *  1. The **activation registry is the only authority** on write scope. This
 *     resolver derives its verdict from `armedStage()` — the contiguous armed
 *     prefix — rather than re-deriving authority from campaign health, so it
 *     cannot become the second source of truth #1100's non-goals forbid.
 *
 *  2. The shadow gate is evaluated **at the arming receipt's instant**, not at
 *     "now". The gate counts clean *observe* plans; once the controller starts
 *     writing it stops producing them, so a nightly re-evaluation would decay
 *     below three sessions and flap the controller back to observe — which
 *     resumes observe plans, re-meets the gate, and flips again. Anchoring at
 *     `campaign_activation_modes.updated_at` asks the only question that is
 *     stable: *was the three-session rollout actually complete when a human
 *     armed write authority?* That fact never changes while the stage is armed.
 */
import postgres from 'postgres';
import {
  activationStateMap, armedStage, loadActivationStates, type ActivationState,
} from './campaign_activation_controls.ts';
import {
  evaluateShadowGate, loadPersistedPlans, loadRthSessionDates, REQUIRED_CLEAN_SESSIONS,
  type ShadowGateVerdict,
} from './evidence_velocity_shadow_gate.ts';

export type ControllerMode = 'observe' | 'bounded_write' | 'campaign';

/** Stage 3 grants certified releases only; keep the nightly bite small. */
export const BOUNDED_WRITE_MAX_APPLY = 3;
/** Stage 4's ceiling is the database's own at-most-10-seat-changes-per-UTC-day breaker. */
export const CAMPAIGN_MAX_APPLY = 10;
/** Stage at which the registry first grants the controller any write scope. */
export const BOUNDED_WRITE_STAGE = 3;
export const FULL_CAMPAIGN_STAGE = 4;
/** Same 30-day window the shadow-gate CLI defaults to. */
export const SHADOW_GATE_SINCE_DAYS = 30;
/** How many individual shadow-gate blockers the decision quotes before truncating. */
export const SHADOW_GATE_BLOCKER_DETAIL = 5;

export type ControllerModeInput = {
  armed_stage: number;
  /** The bench refresh rolled back its own writes, so enabled seat state is untrustworthy. */
  bench_refresh_degraded: boolean;
  /** `campaign_activation_modes.updated_at` for `controller_bounded_write`. */
  activation_receipt_at: string | null;
  /** Shadow-gate verdict evaluated AT `activation_receipt_at` (null when unevaluated). */
  shadow_gate: ShadowGateVerdict | null;
};

export type ControllerDecision = {
  schema_version: 'evidence-velocity-controller-mode/v1';
  mode: ControllerMode;
  apply: boolean;
  max_apply: number;
  armed_stage: number;
  shadow_gate_met: boolean;
  degraded: boolean;
  reasons: string[];
};

function observeDecision(
  armed_stage: number, reasons: string[], shadow_gate_met = false, degraded = false,
): ControllerDecision {
  return {
    schema_version: 'evidence-velocity-controller-mode/v1',
    mode: 'observe', apply: false, max_apply: 0, armed_stage, shadow_gate_met, degraded,
    reasons: [...reasons].sort((a, b) => a.localeCompare(b)),
  };
}

/**
 * Ordered, total partition over the armed stage. Every path that is not an
 * affirmative "armed, undegraded, and the rollout was complete when armed"
 * returns observe with a named reason — a missing input is never absence of a
 * blocker.
 */
export function resolveControllerMode(input: ControllerModeInput): ControllerDecision {
  const stage = input.armed_stage;
  if (!Number.isInteger(stage) || stage < 0) return observeDecision(0, ['armed_stage_unreadable'], false, true);
  // Stage 2 (`controller_observe_only`) is the allocator's own precondition for
  // observe. Below it the allocator itself throws; report the fact rather than
  // silently skipping the run, so the loud failure keeps its cause attached.
  if (stage < BOUNDED_WRITE_STAGE) {
    return observeDecision(stage, [stage < 2 ? `observe_stage_not_armed:${stage}` : 'observe_only_stage_armed']);
  }
  const blockers: string[] = [];
  if (input.bench_refresh_degraded) blockers.push('bench_refresh_degraded');
  if (!input.activation_receipt_at) blockers.push('activation_receipt_timestamp_missing');
  if (!input.shadow_gate) blockers.push('shadow_gate_unavailable');
  else if (!input.shadow_gate.gate_met) {
    blockers.push(`shadow_gate_unmet_at_arming:${input.shadow_gate.clean_sessions.length}/${REQUIRED_CLEAN_SESSIONS}`);
    // A real unmet gate carries one blocker per unclean session per violation —
    // production currently emits 27 — which would bury the decisive reason in a
    // single log line. Cap the detail, and NAME what was dropped: a silent
    // truncation would read as "that was all of them".
    const detail = input.shadow_gate.blockers;
    for (const blocker of detail.slice(0, SHADOW_GATE_BLOCKER_DETAIL)) blockers.push(`shadow_gate:${blocker}`);
    if (detail.length > SHADOW_GATE_BLOCKER_DETAIL) {
      blockers.push(`shadow_gate_blockers_truncated:${detail.length - SHADOW_GATE_BLOCKER_DETAIL}`);
    }
  }
  if (blockers.length) return observeDecision(stage, blockers, false);

  const campaign = stage >= FULL_CAMPAIGN_STAGE;
  return {
    schema_version: 'evidence-velocity-controller-mode/v1',
    mode: campaign ? 'campaign' : 'bounded_write',
    apply: true,
    max_apply: campaign ? CAMPAIGN_MAX_APPLY : BOUNDED_WRITE_MAX_APPLY,
    armed_stage: stage,
    shadow_gate_met: true,
    degraded: false,
    reasons: [`armed_stage:${stage}`, `shadow_gate_met_at_arming:${input.shadow_gate!.clean_sessions.length}`],
  };
}

/** Serialises a decision as a strict, shell-parseable allowlist. Never `eval`-ed by the caller. */
export function decisionEnv(decision: ControllerDecision): string {
  return [
    `EVIDENCE_VELOCITY_MODE=${decision.mode}`,
    `EVIDENCE_VELOCITY_APPLY=${decision.apply ? 1 : 0}`,
    `EVIDENCE_VELOCITY_MAX_APPLY=${decision.max_apply}`,
    `EVIDENCE_VELOCITY_ARMED_STAGE=${decision.armed_stage}`,
    `EVIDENCE_VELOCITY_DEGRADED=${decision.degraded ? 1 : 0}`,
    // Reasons are joined with commas and stripped of anything that is not
    // reason-shaped, so a database-sourced blocker string can never inject a
    // second assignment into the wrapper's line-oriented parser.
    `EVIDENCE_VELOCITY_REASONS=${decision.reasons.map((reason) => reason.replace(/[^A-Za-z0-9_:/.-]/g, '_')).join(',')}`,
  ].join('\n') + '\n';
}

export function activationReceiptAt(states: readonly ActivationState[], mode: string): string | null {
  const state = states.find((entry) => entry.mode === mode);
  return state?.enabled ? state.updated_at : null;
}

/** Loads the arming-instant shadow-gate verdict; null when there is nothing to anchor to. */
export async function loadArmingShadowGate(
  sql: postgres.Sql, receiptAt: string | null,
): Promise<ShadowGateVerdict | null> {
  if (!receiptAt || Number.isNaN(Date.parse(receiptAt))) return null;
  const [plans, rthSessionDates] = await Promise.all([
    loadPersistedPlans(sql, receiptAt, SHADOW_GATE_SINCE_DAYS),
    loadRthSessionDates(sql, receiptAt, SHADOW_GATE_SINCE_DAYS),
  ]);
  return evaluateShadowGate(plans, rthSessionDates, receiptAt);
}

export async function resolveFromDatabase(
  sql: postgres.Sql, benchRefreshDegraded: boolean,
): Promise<ControllerDecision> {
  const states = await loadActivationStates(sql);
  const stage = armedStage(activationStateMap(states));
  const receiptAt = activationReceiptAt(states, 'controller_bounded_write');
  // Only pay for the shadow-gate read when a write stage is actually armed.
  const shadowGate = stage >= BOUNDED_WRITE_STAGE ? await loadArmingShadowGate(sql, receiptAt) : null;
  return resolveControllerMode({
    armed_stage: stage, bench_refresh_degraded: benchRefreshDegraded,
    activation_receipt_at: receiptAt, shadow_gate: shadowGate,
  });
}

async function main(): Promise<void> {
  const benchRefreshDegraded = process.argv.includes('--bench-refresh-degraded');
  const url = process.env.DATABASE_URL;
  let decision: ControllerDecision;
  let sql: postgres.Sql | null = null;
  try {
    if (!url) throw new Error('DATABASE_URL is required');
    sql = postgres(url, { max: 1 });
    decision = await resolveFromDatabase(sql, benchRefreshDegraded);
  } catch (error) {
    // Fail closed to the current production posture rather than blocking it: an
    // unreadable registry must never promote to a write mode, and must never
    // stop the observe-only evidence record the rest of the chain depends on.
    // `degraded` is the wrapper's cue to alert.
    decision = observeDecision(0, [`resolver_degraded:${(error as Error).message}`], false, true);
  } finally {
    if (sql) await sql.end({ timeout: 5 });
  }
  process.stderr.write(JSON.stringify(decision) + '\n');
  process.stdout.write(decisionEnv(decision));
}

if (import.meta.main) {
  main().catch((error: Error) => {
    console.error(`evidence_velocity_controller_mode: ${error.message}`);
    process.exit(1);
  });
}
