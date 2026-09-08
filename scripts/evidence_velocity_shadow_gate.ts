/** #1099 deterministic, read-only shadow-session gate evaluator.
 *
 * This evaluator never records, applies, or arms a plan. It only turns
 * persisted observe plans into a stable activation precondition verdict.
 */
import postgres from 'postgres';
import { SEAT_CLASSIFICATIONS, type Disposition } from './evidence_velocity_allocator.ts';

export const REQUIRED_CLEAN_SESSIONS = 3;

export type PersistedPlan = {
  id: number;
  plan_hash: string;
  mode: 'observe' | 'bounded_write' | 'campaign';
  input_as_of: string;
  applied_at: string | null;
  body: unknown;
};

/** NY calendar dates (YYYY-MM-DD) on which a completed RTH session exists. */
export type RthSessionDates = ReadonlySet<string>;

export type PlanEvaluation = {
  plan_id: number;
  plan_hash: string;
  mode: string;
  input_as_of: string;
  session_date: string | null;
  clean: boolean;
  violations: string[];
};

export type ShadowGateVerdict = {
  schema_version: 'evidence-velocity-shadow-gate/v1';
  evaluated_at_input: string;
  required_sessions: number;
  clean_sessions: string[];
  unclean_sessions: string[];
  plans: PlanEvaluation[];
  gate_met: boolean;
  blockers: string[];
};

type RecordValue = Record<string, unknown>;
type PlanBody = RecordValue & {
  actions: unknown[];
  target_allocations: unknown[];
  summary: RecordValue;
  freshness: RecordValue;
  max_changes: number;
};

const DISPOSITIONS: readonly Disposition[] = ['keep', 'repair', 'replace_candidate', 'release_certified', 'blocked'];
const NY_PARTS = new Intl.DateTimeFormat('en-US', {
  timeZone: 'America/New_York', year: 'numeric', month: '2-digit', day: '2-digit',
  hour: '2-digit', minute: '2-digit', hourCycle: 'h23',
});

function isRecord(value: unknown): value is RecordValue {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}
function stable(values: Iterable<string>): string[] { return [...new Set(values)].sort((a, b) => a.localeCompare(b)); }
function valueSlug(value: unknown): string { return typeof value === 'string' ? value : String(value); }
function nyParts(inputAsOf: string): { date: string; hour: number; minute: number } | null {
  const instant = new Date(inputAsOf);
  if (Number.isNaN(instant.getTime())) return null;
  const parts = Object.fromEntries(NY_PARTS.formatToParts(instant)
    .filter((part) => part.type !== 'literal').map((part) => [part.type, part.value]));
  const year = Number(parts.year); const month = Number(parts.month); const day = Number(parts.day);
  const hour = Number(parts.hour); const minute = Number(parts.minute);
  if (![year, month, day, hour, minute].every(Number.isInteger)) return null;
  return { date: `${String(year).padStart(4, '0')}-${String(month).padStart(2, '0')}-${String(day).padStart(2, '0')}`,
    hour, minute };
}
function priorCalendarDate(date: string, days: number): string {
  const value = new Date(`${date}T00:00:00.000Z`);
  value.setUTCDate(value.getUTCDate() - days);
  return value.toISOString().slice(0, 10);
}

/**
 * Resolves inputs to their completed NY RTH session rather than their run day.
 * Comparing NY date/clock fields avoids local-machine timezone dependence:
 * earlier calendar dates are necessarily post-close, while the current date
 * needs only the 16:15 ET settle-margin comparison.
 */
export function resolveSessionDate(inputAsOf: string, rthSessionDates: RthSessionDates): string | null {
  const local = nyParts(inputAsOf);
  if (!local) return null;
  for (let offset = 0; offset < 10; offset++) {
    const date = priorCalendarDate(local.date, offset);
    if (!rthSessionDates.has(date)) continue;
    if (offset > 0 || local.hour > 16 || (local.hour === 16 && local.minute >= 15)) return date;
  }
  return null;
}

function validBody(body: unknown): body is PlanBody {
  return isRecord(body) && Array.isArray(body.actions) && Array.isArray(body.target_allocations) &&
    isRecord(body.summary) && isRecord(body.freshness) && typeof body.max_changes === 'number';
}

/** Evaluates immutable proposal invariants without trusting JSONB shape. */
export function evaluatePlan(plan: PersistedPlan, rthSessionDates: RthSessionDates): PlanEvaluation {
  const violations: string[] = [];
  if (plan.mode !== 'observe') violations.push('mode_not_observe');
  if (plan.applied_at !== null) violations.push('plan_applied');
  const bodyRecord = isRecord(plan.body) ? plan.body : null;
  if (bodyRecord?.schema_version !== 'evidence-velocity-plan/v2') violations.push('schema_version_unexpected');
  if (!validBody(plan.body)) {
    violations.push('body_malformed');
    const sorted = stable(violations);
    return { plan_id: plan.id, plan_hash: plan.plan_hash, mode: plan.mode, input_as_of: plan.input_as_of,
      session_date: resolveSessionDate(plan.input_as_of, rthSessionDates), clean: false, violations: sorted };
  }

  const body = plan.body;
  if (body.freshness.fresh !== true) {
    violations.push('freshness_degraded');
    if (Array.isArray(body.freshness.blockers)) {
      for (const blocker of stable(body.freshness.blockers.filter((value): value is string => typeof value === 'string')))
        violations.push(`freshness_degraded:${blocker}`);
    }
  }

  const actionKeys = new Set<string>(); const seatIds = new Set<string>();
  const allocatedWinners = new Set<string>(); const allocatedAccounts = new Set<string>();
  const actualSummary = Object.fromEntries(DISPOSITIONS.map((disposition) => [disposition, 0])) as Record<Disposition, number>;
  let changes = 0;
  for (const rawAction of body.actions) {
    const action = isRecord(rawAction) ? rawAction : {};
    const disposition = action.disposition;
    if (!DISPOSITIONS.includes(disposition as Disposition)) violations.push(`unknown_disposition:${valueSlug(disposition)}`);
    else {
      actualSummary[disposition as Disposition]++;
      if (disposition === 'release_certified' || disposition === 'replace_candidate') changes++;
    }
    if (!SEAT_CLASSIFICATIONS.includes(action.classification as typeof SEAT_CLASSIFICATIONS[number]))
      violations.push(`unknown_classification:${valueSlug(action.classification)}`);
    const key = valueSlug(action.key);
    if (actionKeys.has(key)) violations.push(`duplicate_action_key:${key}`); else actionKeys.add(key);
    const seatId = valueSlug(action.live_strategy_id);
    if (seatIds.has(seatId)) violations.push(`duplicate_seat_action:${seatId}`); else seatIds.add(seatId);
    if (disposition === 'replace_candidate' && action.candidate_winner_id !== undefined &&
        action.winner_id !== undefined && action.candidate_winner_id === action.winner_id) {
      violations.push('replacement_reuses_seat_winner');
    }
  }
  if (changes > body.max_changes) violations.push('change_cap_exceeded');
  for (const disposition of DISPOSITIONS) if (body.summary[disposition] !== actualSummary[disposition]) {
    violations.push('summary_mismatch'); break;
  }

  for (const rawAllocation of body.target_allocations) {
    if (!isRecord(rawAllocation) || !Array.isArray(rawAllocation.lanes)) { violations.push('lane_inconsistent'); continue; }
    for (const rawLane of rawAllocation.lanes) {
      if (!isRecord(rawLane)) { violations.push('lane_inconsistent'); continue; }
      const winner = rawLane.winner_id; const account = rawLane.sim_account_id; const blocker = rawLane.blocker;
      if ((winner !== null && (account === null || blocker !== null)) || (blocker !== null && winner !== null)) {
        violations.push('lane_inconsistent');
      }
      if (winner !== null) {
        const winnerId = valueSlug(winner);
        if (allocatedWinners.has(winnerId)) violations.push(`duplicate_allocated_winner:${winnerId}`); else allocatedWinners.add(winnerId);
      }
      if (account !== null) {
        const accountId = valueSlug(account);
        if (allocatedAccounts.has(accountId)) violations.push(`duplicate_allocated_account:${accountId}`); else allocatedAccounts.add(accountId);
      }
    }
  }
  if (body.target_allocations.some((rawAllocation) => isRecord(rawAllocation) && Array.isArray(rawAllocation.blockers) &&
      rawAllocation.blockers.filter((value): value is string => typeof value === 'string').includes('lane_ledger_divergence'))) {
    violations.push('lane_ledger_divergence');
  }

  const sorted = stable(violations);
  return { plan_id: plan.id, plan_hash: plan.plan_hash, mode: plan.mode, input_as_of: plan.input_as_of,
    session_date: resolveSessionDate(plan.input_as_of, rthSessionDates), clean: sorted.length === 0, violations: sorted };
}

/** Groups clean plans by completed RTH date, preventing weekend reruns from inflating the gate. */
export function evaluateShadowGate(plans: readonly PersistedPlan[], rthSessionDates: RthSessionDates, asOf: string): ShadowGateVerdict {
  const evaluations = plans.slice().sort((a, b) => a.id - b.id).map((plan) => {
    const evaluation = evaluatePlan(plan, rthSessionDates);
    if (evaluation.session_date !== null) return evaluation;
    const violations = stable([...evaluation.violations, 'session_unresolved']);
    return { ...evaluation, clean: false, violations };
  });
  const bySession = new Map<string, PlanEvaluation[]>();
  for (const evaluation of evaluations) if (evaluation.session_date !== null) {
    bySession.set(evaluation.session_date, [...(bySession.get(evaluation.session_date) ?? []), evaluation]);
  }
  const cleanSessions: string[] = []; const uncleanSessions: string[] = []; const blockers: string[] = [];
  for (const [date, sessionPlans] of bySession) {
    if (sessionPlans.some((plan) => plan.clean)) cleanSessions.push(date);
    else {
      uncleanSessions.push(date);
      for (const violation of stable(sessionPlans.flatMap((plan) => plan.violations))) blockers.push(`unclean_session:${date}:${violation}`);
    }
  }
  const clean_sessions = stable(cleanSessions); const unclean_sessions = stable(uncleanSessions);
  const gate_met = clean_sessions.length >= REQUIRED_CLEAN_SESSIONS;
  if (!gate_met) blockers.push(`insufficient_clean_sessions:${clean_sessions.length}/${REQUIRED_CLEAN_SESSIONS}`);
  return { schema_version: 'evidence-velocity-shadow-gate/v1', evaluated_at_input: asOf,
    required_sessions: REQUIRED_CLEAN_SESSIONS, clean_sessions, unclean_sessions, plans: evaluations,
    gate_met, blockers: gate_met ? [] : stable(blockers) };
}

type PersistedPlanRow = { id: unknown; plan_hash: unknown; mode: unknown; input_as_of: unknown; applied_at: unknown; body: unknown };
/**
 * `evidence_velocity_plans.id` is `bigint`, and postgres.js returns int8 as a
 * string to avoid precision loss. Coerce here rather than at the type boundary:
 * a naive `Number.isInteger(row.id)` guard rejects every real row.
 */
function planId(value: unknown): number | null {
  if (typeof value === 'number') return Number.isInteger(value) ? value : null;
  if (typeof value === 'bigint') return Number(value) <= Number.MAX_SAFE_INTEGER ? Number(value) : null;
  if (typeof value !== 'string' || !/^\d+$/.test(value)) return null;
  const parsed = Number(value);
  return Number.isSafeInteger(parsed) ? parsed : null;
}
function persistedPlan(row: PersistedPlanRow): PersistedPlan {
  const id = planId(row.id);
  if (id === null || typeof row.plan_hash !== 'string' ||
      !['observe', 'bounded_write', 'campaign'].includes(row.mode as string) || typeof row.input_as_of !== 'string' ||
      (row.applied_at !== null && typeof row.applied_at !== 'string')) throw new Error('invalid evidence_velocity_plans row');
  return { id, plan_hash: row.plan_hash, mode: row.mode as PersistedPlan['mode'],
    input_as_of: row.input_as_of, applied_at: row.applied_at as string | null, body: row.body };
}

/** Loads only immutable plan records in the caller-supplied deterministic window. */
export async function loadPersistedPlans(sql: postgres.Sql, asOf: string, sinceDays: number): Promise<PersistedPlan[]> {
  const rows = await sql<PersistedPlanRow[]>`SELECT id,plan_hash,mode,input_as_of::text,applied_at::text,body
    FROM evidence_velocity_daily_plans
    WHERE input_as_of >= ${asOf}::timestamptz - (${sinceDays} || ' days')::interval
      AND input_as_of < ${asOf}::timestamptz
    ORDER BY id`;
  return rows.map(persistedPlan);
}

/** Uses RTH live bars as an existence witness; it does not infer a session from a calendar. */
export async function loadRthSessionDates(sql: postgres.Sql, asOf: string, sinceDays: number): Promise<RthSessionDates> {
  const rows = await sql<{ d: unknown }[]>`SELECT DISTINCT (bar_start_utc AT TIME ZONE 'America/New_York')::date::text AS d
    FROM live_bars
    WHERE bar_start_utc >= ${asOf}::timestamptz - (${sinceDays} || ' days')::interval
      AND bar_start_utc < ${asOf}::timestamptz
      AND (bar_start_utc AT TIME ZONE 'America/New_York')::time >= '09:30'
      AND (bar_start_utc AT TIME ZONE 'America/New_York')::time < '16:00'`;
  const dates = rows.map((row) => row.d);
  if (dates.some((date) => typeof date !== 'string' || !/^\d{4}-\d{2}-\d{2}$/.test(date))) throw new Error('invalid live_bars RTH session row');
  return new Set(dates as string[]);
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
function parseSinceDays(value: string | undefined): number {
  const sinceDays = Number(value ?? '30');
  if (!Number.isInteger(sinceDays) || sinceDays < 0) throw new Error('--since-days must be a non-negative integer');
  return sinceDays;
}
async function main(): Promise<void> {
  const asOf = option('--as-of') ?? new Date().toISOString();
  if (Number.isNaN(Date.parse(asOf))) throw new Error('--as-of must be a valid ISO timestamp');
  const sinceDays = parseSinceDays(option('--since-days'));
  const url = process.env.DATABASE_URL; if (!url) throw new Error('DATABASE_URL is required');
  const sql = postgres(url, { max: 1 });
  try {
    const [plans, rthSessionDates] = await Promise.all([
      loadPersistedPlans(sql, asOf, sinceDays), loadRthSessionDates(sql, asOf, sinceDays),
    ]);
    const verdict = evaluateShadowGate(plans, rthSessionDates, asOf);
    process.stdout.write(JSON.stringify(verdict, null, 2) + '\n');
    if (process.argv.includes('--assert') && !verdict.gate_met) process.exitCode = 1;
  } finally { await sql.end({ timeout: 5 }); }
}
if (import.meta.main) main().catch((error: Error) => { console.error(`evidence_velocity_shadow_gate: ${error.message}`); process.exit(1); });
