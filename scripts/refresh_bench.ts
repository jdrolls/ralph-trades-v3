/**
 * refresh_bench.ts — F2 of the Forward-Test Bench pipeline
 *
 * Source spec : docs/forward-testing/PRD.md §7.3 (CLI), §8 (score formulas), §9 (state machine)
 * Source ISA  : ~/.claude/PAI/MEMORY/WORK/20260514-forward-testing-pipeline-design/ISA.md
 * Schema      : engine/migrations/v5.2.0_forward_test_bench.sql
 * DB client   : postgres (porsager) — project convention (see api/src/db.ts)
 * Status      : COMPLETE — all 7 F2 scaffold tasks filled + 7 schema phantoms reconciled (issue #259, R1+R3 of HANDOFF-2026-05-15C).
 *
 * Run: bun ~/live/ralph-trades-v3/scripts/refresh_bench.ts <command> [options]
 * Lock: /tmp/refresh_bench.lock (PID-liveness reclaim)
 * Dependencies (next session): bun add postgres @types/bun
 */

// `postgres` (porsager) — project DB client — imported lazily inside makeClient() so
// --help works before `bun add postgres @types/bun`. No `pg`. No npm. No npx.
import type postgresType from 'postgres';
import { existsSync, mkdirSync, readFileSync, unlinkSync, writeFileSync, appendFileSync } from 'node:fs';
import { homedir } from 'node:os';
import { dirname } from 'node:path';
import {
  DEFAULT_AUTO_BUMP_CONFIG,
  planAutoBump,
  type SeatOccupant,
  type WaitingCandidate,
} from './auto_bump.ts';
import {
  loadRegimeCapacityCached,
  regimeCapacityVerdict,
  type RegimeCapacity,
  type RegimeVerdict,
} from './regime_capacity.ts';

/**
 * Issue #1431/#1441 — a firm-coverage gap is an operational coverage alarm, not a pipeline failure:
 * every bench step still ran correctly. It gets its own exit code so the nightly
 * wrapper can page loudly WITHOUT skipping the downstream catalog/allocator steps the
 * way a generic exit-5 abort does. Systemic errors (exit 5) still outrank it.
 */
export const COVERAGE_GAP_EXIT_CODE = 7;

/**
 * Issue #375 — a mass-disable / real-account-link guard refusal is intentional:
 * no write executed. It gets its own exit code so the nightly wrapper pages loudly
 * WITHOUT skipping downstream read-only catalog/allocator steps as a generic exit-5
 * abort would. Systemic errors (exit 5) still outrank it.
 */
export const GUARD_REFUSAL_EXIT_CODE = 8;

// ============================================================================
// TYPES — explicit, no implicit any
// ============================================================================

type Command =
  | 'update'
  | 'graduate'
  | 'retire'
  | 'enroll'
  | 'rotate'
  | 'reconcile'
  | 'promote'
  | 'enroll-verification-cohort'
  | 'full'
  | 'status';

type Phase = 'pa' | 'eval';

type BenchStatus = 'testing' | 'graduated' | 'retired' | 'failed' | 're_evaluate';

type RetireReason =
  | 'decay'
  | 'timeout'
  | 'rule_violation'
  | 'quarantine'
  | 'upstream_demoted'
  | 'rotated_out'
  | 'cross_firm_collapse'
  | 'edge_rejected_post_verify'
  // #1216 — a fully-graduated bench row whose winner already holds a healthy role='live'
  // seat is a completed forward-test; retiring it clears the permanent bench_without_live
  // ledger divergence. Mirrors the #1112 owner-repair reason for a graduated→live row.
  | 'allocator_release_certified'
  // #1223 — retire-to-target drain: seats retired because the firm's bench occupancy
  // exceeds forward_test_config.target_bench_size (or the firm is disabled → target 0).
  // Literal already present in bench_retire_reason_chk since #1212/PR #1215.
  | 'over_capacity_reconcile';

interface CliOptions {
  command: Command | null;
  firm: string | null;
  dryRun: boolean;
  json: boolean;
  confirm: boolean;
  allowRollTest: boolean;
  force: boolean;
  reEnrollWinnerId: string | null;
  maxBenchPerFirm: number | null;
  emitTelegram: boolean;
  firstRun: boolean;
  help: boolean;
  // Issue #374 — diversified picker controls
  targetBenchSize: number | null;
  diversificationStrict: boolean;
  // Issue #558 — archetype coverage picker controls
  coverageDisabled: boolean;
  coverageQuorum: number;
  // Issue #630 — vintage-gated, session-aware enrollment (first consumer of
  // winners.best_session). MASTER toggle: when false the picker behaves exactly as
  // before (no session columns gate enrollment) — AC4 "default reversible". When true,
  // only winners fully re-scored at the CURRENT session_grid_version are eligible for
  // NEW enrollment, and ASIA-best winners may be excluded (see excludeAsia).
  sessionAware: boolean;
  // Issue #630 / #629 — when sessionAware, skip best_session='ASIA' winners for new
  // enrollment. Default OFF: #629 (ASIA cross-midnight keying) has merged and the grid
  // scorer's ASIA best_session was always sound (et_in_window on a single backtest
  // frame; #629 fixed only execution_verify's BT/live pairing). The flag + its test
  // remain so the conservative exclusion is one toggle away.
  excludeAsia: boolean;
  // Issue #375 — explicit gate for any wholesale live_strategies disable.
  wipeBench: boolean;
  // Issue #488 / PRD §9.6 — auto-bump evictions are opt-in; free-seat fills remain allowed.
  autoBumpEvict: boolean;
  // Issue #653 — retained CLI compatibility only. instrument_sl_floor is a broker-rejection
  // risk signal, not an activation veto for an otherwise authorized strategy; all paths log
  // the measured risk and proceed through their normal readiness gates.
  allowSubFloor: boolean;
  // Verification cohort pinning — deliberately clustered seats that picker/auto-bump must ignore.
  verificationCohortWinners: string[];
  verificationCohortAccountPattern: string | null;
  verificationCohortContractSize: number | null;
  verificationCohortDll: number | null;
  verificationCohortMaxdd: number | null;
}

// Issue #375 — defensive blast-radius cap. Any single refresh_bench run may
// disable at most this many `live_strategies` rows UNLESS `--wipe-bench` is
// explicitly passed. Exceeding it without the flag aborts BEFORE executing the
// UPDATE — refresh_bench must never be the source of a silent mass-disable like
// the 2026-05-25 13:34 UTC event (48 rows in one tx, ~24h zero coverage; #375).
// The >10-row Telegram CANARY ALERT is a SEPARATE, downstream control delivered
// by issue #383's timer (scripts/canary_live_strategies_mass_change.sh) — this
// constant is the SOURCE-SIDE refusal, not the detector.
export const MASS_DISABLE_THRESHOLD = 10;

// Issue #374 — diversification floors (also used by tests).
// Caps are expressed as a fraction of the per-firm bench target. The picker
// converts the fraction to an integer cap via Math.ceil(cap * targetBenchSize),
// with a floor of 1 to guarantee at least one slot is always available even on
// very small benches.
export const DIVERSITY_INSTRUMENT_CAP_FRACTION = 0.20;   // any single instrument ≤ 20% of bench
export const DIVERSITY_STRATEGY_TYPE_CAP_FRACTION = 0.25; // any single strategy_type ≤ 25% of bench
export const DIVERSITY_MIN_UNIQUE_INSTRUMENTS = 5;        // strict-mode floor (acceptance criterion)
export const DIVERSITY_MIN_UNIQUE_STRATEGY_TYPES = 4;     // strict-mode floor (acceptance criterion)
export const DIVERSITY_CANDIDATE_POOL_SIZE = 100;         // top-N candidates fetched before filtering
export const DEFAULT_TARGET_N = 30;                       // #488 / PRD §13 floor 20-30 for execution verification
export const DEFAULT_COVERAGE_QUORUM = 3;                 // #558 Phase 2 — distinct winners per archetype
export const EXACT_TARGET_LANE_CAP = 4;                   // #1214 — hard cap per current-snapshot exact target
// Issue #988 — bounded depth stack.  Keep the fraction explicit and below 40% so
// near-verified archetypes gain additive evidence without turning the bench into a
// single-archetype pool.
export const DEPTH_STACK_RESERVED_FRACTION = 0.35;
export const NEAR_VERIFIED_MIN_POOLED_MATCHED = 100;
const COVERAGE_MIN_DISCOVERY_VOLUME = 10;
// #1450 — archetype certification requires two observed regimes. A one-off minority
// bucket is not usable capacity: 5% excludes the 1–3% YM/MYM tail while retaining
// instruments that can realistically produce evidence in both buckets.
// Keep ARCHETYPE_MIN_MATCHED, ARCHETYPE_MIN_REGIMES, and ARCHETYPE_MIN_DISTINCT_SEATS
// in sync with scripts/archetype_verify.py: pooled-matched, pooled-regimes,
// distinct-seats, every-contributor-t0==0, and verified-seats are all five gates.
export const ARCHETYPE_MIN_MATCHED = 20;
export const ARCHETYPE_MIN_REGIMES = 2;
export const ARCHETYPE_MIN_DISTINCT_SEATS = 3;
export const REGIME_CAPACITY_MIN_MINORITY_SHARE = 0.05;

// #664 — SESSION_GRID time windows for bench enrollment. Maps winners.best_session
// to [session_start, session_end] strings written into live_strategies. GLOBEX maps to
// null (24/5, no window filter). Must stay in sync with engine/src/live/session.py SESSION_GRID.
export const SESSION_GRID_TIMES: Readonly<Record<string, readonly [string, string] | null>> = {
  RTH:     ['09:30:00', '16:00:00'],
  NY_EXT:  ['07:00:00', '17:00:00'],
  LONDON:  ['03:00:00', '11:30:00'],
  OVERLAP: ['08:00:00', '11:30:00'],
  ASIA:    ['19:00:00', '04:00:00'],
  GLOBEX:  null,
} as const;

// ============================================================================
// ISSUE #630 — VINTAGE-GATED, SESSION-AWARE ENROLLMENT
//
// First behavioral consumer of winners.best_session. The session-grid research
// (#595/#598/#610/#612/#625/#629) populated, FDR-gated, and version-stamped a
// per-winner discovered trading session. This gate is where the picker finally
// ACTS on it — restricting NEW bench enrollment to winners that were fully
// re-scored at the CURRENT session_grid_version (so a mixed-vintage / partially
// re-scored fleet can never silently drive a pick). It changes BENCH (forward-test)
// enrollment only — NOT live-money trading (the executor still gates live entries
// to RTH; that is the cutover, #600). The whole behavior is OFF by default
// (--session-aware) so the change is reversible (AC4).
//
// RANKING NOTE: there is no comparable cross-window "windowed score" magnitude on
// winners (the scorer's own docstring: a v5-style score is not comparable across
// windows — only best_session + a one-sided OOS p-value are stored). So the picker
// continues to RANK on the existing comparable score (apex_potential_score); the
// session grid drives ELIGIBILITY (current-vintage + best_session known, ASIA
// handling), not a new sort magnitude. Within the eligible set every compared score
// is the same kind, so no cross-vintage / cross-window score comparison occurs.
// ============================================================================

export interface SessionGate {
  // MAX(session_grid_version) across all session-scored winners, computed ONCE per
  // run. The single source of "current vintage". null = NO winner is session-scored
  // yet (empty/never-run grid) → the gate fails CLOSED (every winner ineligible).
  currentVintage: number | null;
  // When true, ASIA-best winners are ineligible for new enrollment (#629 toggle).
  excludeAsia: boolean;
}

// The session-grid columns the vintage gate reads off a winner. All optional so a
// Candidate / DB row that predates the columns (or never scored them) is handled as
// "unscored" (fail-closed) rather than throwing.
export interface SessionVintageFields {
  best_session?: string | null;
  session_scored_at?: string | Date | null;
  session_grid_version?: number | null;
}

// The closed set of vintage-gate skip reasons. Named so it can be (a) the predicate's
// return type and (b) a member of DiversityRejection['reason'] — adding a new
// 'session_*' return without updating this union becomes a COMPILE error, not a silent
// cast bypass (type-design review). Keep in sync with DiversityRejection['reason'].
export type SessionIneligibleReason =
  | 'session_no_fleet_vintage'
  | 'session_unscored'
  | 'session_stale_vintage'
  | 'session_asia_excluded';

/**
 * #630 vintage gate — the SINGLE predicate that decides session eligibility for NEW
 * enrollment. Returns `null` when the winner is eligible, else a stable skip-reason.
 *
 * It is a strict PER-WINNER predicate: it compares the winner against the scalar
 * `currentVintage` only — it NEVER compares two winners — so no code path can compare
 * scores/vintages ACROSS winners to produce a pick (AC3). It is the source of truth
 * shared by the pure picker pre-filter AND the authoritative tryEnrollOne DB re-check;
 * the SQL pool filter mirrors it for pool completeness.
 *
 * Fail-CLOSED in every ambiguous case (AC4): a winner with no fleet vintage at all,
 * an unscored winner (any of the three columns NULL/absent), a stale-vintage winner,
 * or (when excludeAsia) an ASIA winner is INELIGIBLE. A fdr_rejected winner carries
 * best_session='GLOBEX' (the #625 BH-FDR reset), so it is treated as a normal GLOBEX
 * winner — eligible if current-vintage — which is correct (the 24/5 baseline stood).
 */
export function sessionEnrollIneligibleReason(
  w: SessionVintageFields,
  gate: SessionGate,
): SessionIneligibleReason | null {
  if (gate.currentVintage === null) return 'session_no_fleet_vintage';
  if (
    w.session_grid_version == null ||
    w.session_scored_at == null ||
    w.best_session == null
  ) {
    return 'session_unscored';
  }
  if (w.session_grid_version !== gate.currentVintage) return 'session_stale_vintage';
  if (gate.excludeAsia && w.best_session === 'ASIA') return 'session_asia_excluded';
  return null;
}

/**
 * #630 — pure seam for the AUTHORITATIVE tryEnrollOne DB re-check, extracted so the
 * bypass-proof wiring (missing-winner handling, fail-closed null vintage, sessionAware
 * no-op) is unit-testable without a database. When `sessionAware` is false the gate is a
 * no-op → eligible (pre-#630 behavior). `row` is the FRESH DB read of the winner's
 * session columns + the run's current vintage (`currentVintage` resolved per-call from a
 * fresh MAX, NOT carried on the candidate); `undefined` means the winner row was not
 * found on the fresh read → fail closed ('session_winner_missing').
 */
export function tryEnrollSessionReason(
  opts: { sessionAware: boolean; excludeAsia: boolean },
  row: (SessionVintageFields & { currentVintage: number | null }) | undefined,
): SessionIneligibleReason | 'session_winner_missing' | null {
  if (!opts.sessionAware) return null;
  if (!row) return 'session_winner_missing';
  return sessionEnrollIneligibleReason(row, { currentVintage: row.currentVintage, excludeAsia: opts.excludeAsia });
}

interface ConfigRow {
  firm: string;
  target_bench_size: number;
  target_pa_slots: number;
  target_eval_slots: number;
  enabled: boolean;
  notes: string | null;
}

interface BenchRow {
  id: number;
  winner_id: string;
  firm: string;
  sim_account_id: number;
  status: BenchStatus;
  forward_score_pa: number | null;
  forward_score_eval: number | null;
  graduated_pa_at: Date | null;
  graduated_eval_at: Date | null;
  backtest_expectancy_per_trade: number;
  backtest_pa_score_at_enrollment: number | null;
  backtest_eval_score_at_enrollment: number | null;
  backtest_training_end_date: Date;
  expected_weekly_trades: number | null;
  sim_trade_count: number;
  sim_session_count: number;
  sim_eligible_session_count: number;
  last_fill_at: Date | null;
  quarantine_events: number;
  dll_breaches: number;
  enrolled_at: Date;
  retired_at: Date | null;
  upstream_demoted_at: Date | null;
  retire_reason: RetireReason | null;
}

export interface Candidate {
  winner_id: string;
  firm: string;
  phase: Phase;
  // Snapshot fields required by NOT NULL columns on forward_test_bench.
  // Cato hardening #3: all five must be supplied at INSERT time.
  backtest_expectancy_per_trade: number;
  backtest_pa_score_at_enrollment: number | null;
  backtest_eval_score_at_enrollment: number | null;
  backtest_training_end_date: string; // ISO date
  expected_weekly_trades: number | null;
  instrument_id: string;
  // Issue #374 — needed for strategy-type diversity cap. Read from
  // winners.strategy_type_id in fetchTopCandidates.
  strategy_type_id: string;
  // Derived bookkeeping
  score: number;
  // Issue #630 — session-grid vintage fields (first consumer of best_session). OPTIONAL
  // so existing Candidate constructors/tests that predate the session gate keep compiling;
  // the vintage predicate treats absent/undefined as null (= unscored, fail-closed when
  // sessionAware). NULL/absent best_session = winner not yet session-grid-scored.
  best_session?: string | null;
  session_scored_at?: string | null;
  session_grid_version?: number | null;
  // Issue #988 — execution archetype key used only by the bounded depth-stack
  // planner. Optional so existing narrow test fixtures remain valid.
  archetype_key?: string;
}

export interface ArchetypeTarget {
  akey: string;
  instrumentId: string;
  discoveryVolume: number;
  currentDistinctBenchWinners: number;
  // #1450 — three-state live_bars verdict; unknown capacity is deliberately seatable.
  regimeVerdict: RegimeVerdict;
  // Number of archetype_verify.py certification gates still failing.
  gatesRemaining: number;
  // Tie-break equal gate counts by independent contributors still needed.
  verifiedSeatsRemaining?: number;
}

export interface CoverageCandidate extends Candidate {
  akey: string;
}

export interface CoveragePick {
  winner_id: string;
  akey: string;
}

export interface CoverageDemand {
  akey: string;
  discoveryVolume: number;
  have: number;
  need: number;
  validatedSupply: number;
  shortfall: number;
  reason: 'no_validated_supply' | 'capacity_starved' | 'regime_capped';
}

export interface CoveragePlan {
  picks: CoveragePick[];
  demand: CoverageDemand[];
  /** Targets whose instrument capacity is still below the measurement floor. */
  capacityUnmeasured: string[];
}

interface CoverageSummarySection {
  quorum: number;
  targets_considered: number;
  picks_attempted: number;
  picks_enrolled: number;
  demand: CoverageDemand[];
  /** Bootstrap visibility; intentionally separate from the unmet-demand contract. */
  capacity_unmeasured: string[];
}

export interface NearVerifiedArchetype {
  akey: string;
  pooled_matched: number;
  pooled_t0: number;
  run_at?: string | null;
}

export interface ReservedSliceComposition {
  akey: string;
  pooled_matched: number;
  pooled_t0: number;
  planned_winner_ids: string[];
}

export interface ReservedSliceSummary {
  firm: string;
  fraction: number;
  target: number;
  // Dry-runs are plans, not enrollment attempts. Keep the counters separate so
  // operator output cannot silently turn a planned row into a claimed live fill.
  planned: number;
  attempted: number;
  fills: number;
  spillover: number;
  enrollment_state: 'planned_only' | 'attempted';
  composition: ReservedSliceComposition[];
}

export type ModelFloorRiskReason =
  | 'sl_floor_unknown'
  | 'sl_ticks_unknown'
  | 'sub_sl_floor'
  // #2022 — the optional instrument_sl_floor telemetry query itself failed. This is
  // distinct from a successful lookup whose value is unknown, and is never a veto.
  | 'sl_floor_lookup_failed';

/**
 * Non-blocking broker stop-through-market rejection-risk evidence captured from
 * the fresh `instrument_sl_floor` read. Optional to preserve existing enrollment
 * JSON consumers; present only on an enrolled result whose model-floor check was
 * risky. `null` is an explicit unknown, never an omitted measured value.
 */
export interface ModelFloorRiskDiagnostic {
  reason: ModelFloorRiskReason;
  sl_ticks: number | null;
  floor: number | null;
}

export interface EnrollmentResult {
  firm: string;
  phase: Phase;
  winner_id: string;
  sim_account_id: number;
  bench_row_id: number;
  status: 'enrolled' | 'skipped' | 'deferred';
  reason?: string;
  /** Present for enrolled authorized strategies with a non-blocking model-floor risk. */
  model_floor_risk?: ModelFloorRiskDiagnostic;
}

interface RotationResult {
  firm: string;
  retired_bench_row_id: number;
  enrolled_winner_id: string;
  enrolled_bench_row_id: number;
}

export interface BenchLiveStrategyPair {
  winner_id: string;
  sim_account_id: number;
}

interface UpdateDelta {
  bench_row_id: number;
  forward_score_pa: number | null;
  forward_score_eval: number | null;
  sim_trade_count: number;
  sim_session_count: number;
  sim_eligible_session_count: number;
}

interface RetireDelta {
  bench_row_id: number;
  reason: RetireReason;
  was_graduated: boolean;
}

interface GraduationDelta {
  bench_row_id: number;
  phase: Phase;
}

interface PromotionDelta {
  live_strategy_id: number;
  winner_id: string;
  promoted: boolean;
  reason: string;
  /** Non-blocking model-floor telemetry risk; null fields are JSON-safe unknowns. */
  model_floor_risk?: ModelFloorRiskDiagnostic;
}

interface RefreshSummary {
  startedAt: string;
  finishedAt: string;
  command: Command;
  dryRun: boolean;
  updates: UpdateDelta[];
  retirements: RetireDelta[];
  enrollments: EnrollmentResult[];
  rotations: RotationResult[];
  graduations: GraduationDelta[];
  promotions: PromotionDelta[];
  coverage?: CoverageSummarySection;
  reservedSlices: ReservedSliceSummary[];
  /**
   * SYSTEMIC failures only — drive a non-zero (FAILED) exit code. Examples: the
   * whole pipeline aborted, a mass-disable blast-radius guard tripped, or a
   * real-account-link guard fired. A non-empty `errors[]` MUST fail the cron.
   */
  errors: string[];
  /**
   * Issue #375 — intentional mass-disable blast-radius / real-account-link refusals
   * where no write executed. They remain loud and non-zero, but are not systemic so
   * downstream read-only catalog and allocator steps may still run.
   */
  guardRefusals: string[];
  /**
   * Issue #1431/#1441 — firms holding non-terminal prop_farm_accounts rows with no
   * forward-test bench coverage. Drives COVERAGE_GAP_EXIT_CODE, never exit 5:
   * the pipeline itself succeeded, the fleet coverage did not.
   */
  coverageGaps: string[];
  /**
   * NON-FATAL, per-row / per-firm skips — one bad bench row or firm logged and
   * skipped so the rest of the refresh still runs. A non-empty `rowErrors[]`
   * MUST NOT fail the cron (issue: 2026-05-31 exit 5 where one overflowing row
   * aborted the entire run). Surfaced to stderr + Telegram digest for visibility.
   */
  rowErrors: string[];
  /** #1464 — durable streak for the fail-open regime-capacity load. */
  regimeCapacityFailure?: RegimeCapacityFailureState;
  bypassCount: number;
}

const AGGRESSIVE_SLIPPAGE_STRATEGY_TYPES = new Set<string>(['grid_scalp', 'bb_fade', 'micro_scalp', 'vwap_bands', 'rsi_bounce']);

function entryMechanicClass(strategyTypeId: string | null): string {
  const t = (strategyTypeId ?? '').trim().toLowerCase();
  if (AGGRESSIVE_SLIPPAGE_STRATEGY_TYPES.has(t)) return 'limit_scalp';
  if (t === 'donchian' || t === 'orb') return 'stop_breakout';
  if (t === 'bb_squeeze' || t === 'condor') return 'limit_revert';
  return `type:${t || 'unknown'}`;
}

export function deriveArchetypeKey(
  instrumentId: string | null,
  contractSize: number | null,
  strategyTypeId: string | null,
  slTicks: number | null,
): string {
  const root = (instrumentId ?? '').split('.')[0].toUpperCase() || 'UNKNOWN';
  const scale = contractSize === null || Number.isNaN(contractSize) ? 'standard' : (contractSize < 1.0 ? 'micro' : 'standard');
  const mechanic = entryMechanicClass(strategyTypeId);
  let band = 'unknown';
  if (slTicks !== null && !Number.isNaN(slTicks)) {
    if (slTicks <= 16) band = 'tight';
    else if (slTicks <= 40) band = 'mid';
    else band = 'wide';
  }
  return `${root}|${scale}|${mechanic}|${band}`;
}

function verifiedArchetypeMetric(value: unknown, field: string, akey: string): number {
  if (typeof value !== 'number' || !Number.isFinite(value) || value < 0) {
    throw new Error(`coverage target ${akey} has invalid archetype_verdicts.${field}`);
  }
  return value;
}

/**
 * Coverage pool guard pre-filter (PURE). Mirrors the two deterministic enroll
 * guards so the headroom-bounded planner never spends a slot on a certain reject:
 *  - look-ahead (assertNoLookAheadLeakage semantics): blocked when
 *    backtest_end >= now − 14d  (note >=, matching the guard's boundary op)
 *  - contract roll (assertNoContractRoll semantics): blocked when a known
 *    next roll date <= now + 14d; NULL roll date passes through; allowRollTest
 *    overrides exactly like the CLI flag does for tryEnrollOne.
 * tryEnrollOne remains the authoritative enforcement — this only shapes the pool.
 */
export function coverageCandidateIsPlannable(
  backtestEnd: Date | null,
  nextRollDate: Date | null,
  allowRollTest: boolean,
  nowMs: number,
): boolean {
  const DAY = 24 * 60 * 60 * 1000;
  if (backtestEnd !== null && backtestEnd.getTime() >= nowMs - 14 * DAY) return false;
  if (!allowRollTest && nextRollDate !== null && nextRollDate.getTime() <= nowMs + 14 * DAY) return false;
  return true;
}

export interface CoverageVerdictRow {
  status: string | null;
  verified_seats: number | null;
  pooled_regimes: number | null;
  pooled_matched: number | null;
  distinct_seats: number | null;
  every_contributor_t0_zero: boolean | null;
}

/**
 * #1450 — translate verifier evidence into the allocator's compact target. The
 * verifier's five certification gates are all counted here; already-certified
 * archetypes are intentionally absent because coverage enrollment needs no more proof.
 */
export function coverageTargetFromVerdict(input: {
  akey: string;
  instrumentId: string;
  discoveryVolume: number;
  currentDistinctBenchWinners: number;
  capacity: RegimeCapacity | undefined;
  verdict: CoverageVerdictRow | undefined;
}): ArchetypeTarget | null {
  const { akey, verdict } = input;
  if (verdict !== undefined && typeof verdict.status !== 'string') {
    throw new Error(`coverage target ${akey} has invalid archetype_verdicts.status`);
  }
  if (verdict?.status === 'archetype_verified') return null;

  const verifiedSeats = verifiedArchetypeMetric(verdict?.verified_seats ?? 0, 'verified_seats', akey);
  const pooledRegimes = verifiedArchetypeMetric(verdict?.pooled_regimes ?? 0, 'pooled_regimes', akey);
  const pooledMatched = verifiedArchetypeMetric(verdict?.pooled_matched ?? 0, 'pooled_matched', akey);
  const distinctSeats = verifiedArchetypeMetric(verdict?.distinct_seats ?? 0, 'distinct_seats', akey);
  const everyContributorT0Zero = verdict === undefined
    ? false
    : verdict.every_contributor_t0_zero;
  if (typeof everyContributorT0Zero !== 'boolean') {
    throw new Error(`coverage target ${akey} has invalid archetype_verdicts.every_contributor_t0_zero`);
  }

  const instrumentRegimeVerdict = regimeCapacityVerdict(
    input.capacity,
    ARCHETYPE_MIN_REGIMES,
    REGIME_CAPACITY_MIN_MINORITY_SHARE,
  );

  return {
    akey,
    instrumentId: input.instrumentId,
    discoveryVolume: input.discoveryVolume,
    currentDistinctBenchWinners: input.currentDistinctBenchWinners,
    // Archetype observation promotes but never demotes instrument prediction: ES
    // stop_breakout/tight already pooled three regimes despite ES's 4.23% minority tail.
    regimeVerdict: pooledRegimes >= ARCHETYPE_MIN_REGIMES ? 'reachable' : instrumentRegimeVerdict,
    verifiedSeatsRemaining: Math.max(0, ARCHETYPE_MIN_DISTINCT_SEATS - verifiedSeats),
    gatesRemaining:
      Number(pooledMatched < ARCHETYPE_MIN_MATCHED) +
      Number(pooledRegimes < ARCHETYPE_MIN_REGIMES) +
      Number(distinctSeats < ARCHETYPE_MIN_DISTINCT_SEATS) +
      Number(!everyContributorT0Zero) +
      Number(verifiedSeats < ARCHETYPE_MIN_DISTINCT_SEATS),
  };
}

/** Keep actionable edge-validation backlog ahead of regime-only telemetry in the digest. */
export function orderCoverageDemandForDigest(demand: readonly CoverageDemand[]): CoverageDemand[] {
  const priority = (reason: CoverageDemand['reason']): number =>
    reason === 'no_validated_supply' || reason === 'capacity_starved' ? 0 : 1;
  // Preserve the planner's gates-remaining/discovery-volume order within each
  // priority group; an alphabetical akey tiebreak would erase that ranking.
  return demand
    .map((entry, index) => ({ entry, index }))
    .sort((left, right) => priority(left.entry.reason) - priority(right.entry.reason) || left.index - right.index)
    .map(({ entry }) => entry);
}

/**
 * #1450 — capacity is an enrollment optimization, never a prerequisite. A failed
 * live_bars read degrades every instrument to unmeasured and leaves the pass seatable.
 */
export async function loadCoverageRegimeCapacity(
  load: () => Promise<Map<string, RegimeCapacity>>,
  reportFailure: (error: unknown) => void,
): Promise<Map<string, RegimeCapacity>> {
  try {
    return await load();
  } catch (error) {
    reportFailure(error);
    return new Map<string, RegimeCapacity>();
  }
}

/** #1464 — three consecutive failed loads means the regime gate has been fail-open for ~3 days. */
export const REGIME_CAPACITY_FAILURE_ESCALATION_THRESHOLD = 3;

export interface RegimeCapacityFailureState {
  consecutiveFailures: number;
  firstFailureAt: string | null;
  lastFailureAt: string | null;
  lastError: string | null;
}

function regimeCapacityFailureErrorMessage(error: unknown): string {
  const message = error instanceof Error ? error.message : String(error);
  return message.slice(0, 300);
}

export function nextRegimeCapacityFailureState(
  prior: RegimeCapacityFailureState | null,
  outcome: { failed: boolean; at: string; error?: unknown },
): RegimeCapacityFailureState {
  if (!outcome.failed) {
    return { consecutiveFailures: 0, firstFailureAt: null, lastFailureAt: null, lastError: null };
  }
  const priorFailures = typeof prior?.consecutiveFailures === 'number' &&
    Number.isFinite(prior.consecutiveFailures) && prior.consecutiveFailures >= 0
    ? prior.consecutiveFailures
    : 0;
  return {
    consecutiveFailures: priorFailures + 1,
    firstFailureAt: priorFailures > 0 && typeof prior?.firstFailureAt === 'string' ? prior.firstFailureAt : outcome.at,
    lastFailureAt: outcome.at,
    lastError: regimeCapacityFailureErrorMessage(outcome.error),
  };
}

export function regimeCapacityFailureDigestLine(
  state: RegimeCapacityFailureState | null | undefined,
  threshold = REGIME_CAPACITY_FAILURE_ESCALATION_THRESHOLD,
): string | null {
  if (state === null || state === undefined || state.consecutiveFailures <= 0) return null;
  const line = `Regime-capacity load FAILED ${state.consecutiveFailures} consecutive run(s) since ${state.firstFailureAt ?? 'unknown'} — ` +
    `regime gate is fail-open (all instruments unmeasured/seatable): ${state.lastError ?? 'unknown error'}`;
  return state.consecutiveFailures >= threshold ? `ESCALATED: ${line}` : line;
}

export function regimeCapacityFailureStatePath(): string {
  return process.env.REGIME_CAPACITY_FAILURE_STATE_PATH ??
    `${process.env.XDG_CACHE_HOME ?? `${homedir()}/.cache`}/ralph/regime_capacity_failures.json`;
}

function isRegimeCapacityFailureState(value: unknown): value is RegimeCapacityFailureState {
  if (typeof value !== 'object' || value === null) return false;
  const state = value as Record<string, unknown>;
  return typeof state.consecutiveFailures === 'number' && Number.isFinite(state.consecutiveFailures) && state.consecutiveFailures >= 0 &&
    (typeof state.firstFailureAt === 'string' || state.firstFailureAt === null) &&
    (typeof state.lastFailureAt === 'string' || state.lastFailureAt === null) &&
    (typeof state.lastError === 'string' || state.lastError === null);
}

export function readRegimeCapacityFailureState(
  path: string,
  onWarning: (message: string) => void,
): RegimeCapacityFailureState | null {
  if (path === '') return null;
  try {
    const parsed: unknown = JSON.parse(readFileSync(path, 'utf8'));
    if (!isRegimeCapacityFailureState(parsed)) {
      onWarning(`regime-capacity failure state at ${path} has invalid shape`);
      return null;
    }
    return parsed;
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code === 'ENOENT') return null;
    onWarning(`could not read regime-capacity failure state at ${path}: ${regimeCapacityFailureErrorMessage(error)}`);
    return null;
  }
}

export function writeRegimeCapacityFailureState(
  path: string,
  state: RegimeCapacityFailureState,
  onWarning: (message: string) => void,
): void {
  if (path === '') return;
  try {
    mkdirSync(dirname(path), { recursive: true });
    writeFileSync(path, JSON.stringify(state) + '\n');
  } catch (error) {
    onWarning(`could not write regime-capacity failure state at ${path}: ${regimeCapacityFailureErrorMessage(error)}`);
  }
}

export function planCoverageEnrollment(input: {
  targets: ArchetypeTarget[];
  validatedCandidates: CoverageCandidate[];
  verificationSeatCapacity: number;
  quorum: number;
}): CoveragePlan {
  // #1450 — candidate supply is only a tiebreaker. Prioritize the archetypes
  // nearest all five immutable verifier gates so the next seat can certify one.
  const targets = [...input.targets].sort((a, b) => {
    if (a.gatesRemaining !== b.gatesRemaining) return a.gatesRemaining - b.gatesRemaining;
    const contributorGap = (a.verifiedSeatsRemaining ?? input.quorum)
      - (b.verifiedSeatsRemaining ?? input.quorum);
    if (contributorGap !== 0) return contributorGap;
    if (b.discoveryVolume !== a.discoveryVolume) return b.discoveryVolume - a.discoveryVolume;
    return a.akey.localeCompare(b.akey);
  });
  const candidatesByArchetype = new Map<string, CoverageCandidate[]>();
  const distinctSupplyByArchetype = new Map<string, Set<string>>();
  for (const candidate of input.validatedCandidates) {
    const group = candidatesByArchetype.get(candidate.akey) ?? [];
    group.push(candidate);
    candidatesByArchetype.set(candidate.akey, group);
    const supply = distinctSupplyByArchetype.get(candidate.akey) ?? new Set<string>();
    supply.add(candidate.winner_id);
    distinctSupplyByArchetype.set(candidate.akey, supply);
  }
  for (const group of candidatesByArchetype.values()) {
    group.sort((a, b) => {
      // This is a scheduling preference, never a verification pass or a ban on
      // slow research. Ten expected trades in 90 days is only an upper bound on
      // matched evidence; realized matching remains the verifier's authority.
      const aCanAccrue = coverageCandidateCanAccrue(a.expected_weekly_trades);
      const bCanAccrue = coverageCandidateCanAccrue(b.expected_weekly_trades);
      if (aCanAccrue !== bCanAccrue) return Number(bCanAccrue) - Number(aCanAccrue);
      if (b.score !== a.score) return b.score - a.score;
      return a.winner_id.localeCompare(b.winner_id);
    });
  }

  let remainingSeatCapacity = input.verificationSeatCapacity;
  const pickedWinnerIds = new Set<string>();
  const picks: CoveragePick[] = [];
  const demand: CoverageDemand[] = [];
  const capacityUnmeasured: string[] = [];

  for (const target of targets) {
    if (target.regimeVerdict === 'unmeasured') capacityUnmeasured.push(target.akey);
    if (target.currentDistinctBenchWinners >= input.quorum) continue;
    const need = input.quorum - target.currentDistinctBenchWinners;
    const candidates = candidatesByArchetype.get(target.akey) ?? [];
    const validatedSupply = distinctSupplyByArchetype.get(target.akey)?.size ?? 0;

    // #1450 — pooled_regimes is max-per-seat, not a union; parallel seats cannot
    // overcome an instrument whose observed sessions lack usable regime diversity.
    // Keep the unmet target in demand rather than silently dropping telemetry.
    if (target.regimeVerdict === 'capped') {
      demand.push({
        akey: target.akey,
        discoveryVolume: target.discoveryVolume,
        have: target.currentDistinctBenchWinners,
        need,
        validatedSupply,
        shortfall: need,
        reason: 'regime_capped',
      });
      continue;
    }
    let seated = 0;
    let blockedByCapacity = false;

    for (const candidate of candidates) {
      if (seated >= need) break;
      if (pickedWinnerIds.has(candidate.winner_id)) continue;
      if (remainingSeatCapacity <= 0) {
        blockedByCapacity = true;
        break;
      }
      picks.push({ winner_id: candidate.winner_id, akey: target.akey });
      pickedWinnerIds.add(candidate.winner_id);
      remainingSeatCapacity -= 1;
      seated += 1;
    }

    if (seated < need) {
      demand.push({
        akey: target.akey,
        discoveryVolume: target.discoveryVolume,
        have: target.currentDistinctBenchWinners,
        need,
        validatedSupply,
        shortfall: need - seated,
        reason: blockedByCapacity ? 'capacity_starved' : 'no_validated_supply',
      });
    }
  }

  return { picks, demand, capacityUnmeasured };
}

export function coverageCandidateCanAccrue(expectedWeeklyTrades: number | null): boolean {
  return expectedWeeklyTrades !== null && Number.isFinite(expectedWeeklyTrades)
    && expectedWeeklyTrades * VERIFICATION_EVIDENCE_DAYS / 7 >= ROTATE_ACCRUE_TARGET_MATCHED;
}

export interface DigestPayload {
  graduations: GraduationDelta[];
  retirements: RetireDelta[];
  enrollments: EnrollmentResult[];
  rotations: RotationResult[];
  promotions: PromotionDelta[];
  bypassCount: number;
  windowStart: string;
  rowErrors: string[];
  // Issue #558 Phase 2 (SFH F1): the coverage section MUST reach the operator
  // surface — the demand list is the edge_validate backlog-drain priority queue.
  coverage?: CoverageSummarySection;
  reservedSlices: ReservedSliceSummary[];
  regimeCapacityFailure?: RegimeCapacityFailureState | null;
}

// Allowlist of columns the UPDATE path may touch. Snapshot columns are explicitly
// EXCLUDED (ISA ISC-39 — once enrolled, backtest_* fields are immutable).
const UPDATE_ALLOWED_COLUMNS = [
  'forward_score_pa',
  'forward_score_eval',
  'sim_trade_count',
  'sim_session_count',
  'sim_eligible_session_count',
  'last_fill_at',
  'quarantine_events',
  'dll_breaches',
] as const;

// ============================================================================
// CUSTOM ERROR TYPES — distinguishable in catch blocks
// ============================================================================

export class RealAccountLinkError extends Error {
  constructor(public readonly simAccountId: number, public readonly benchRowId?: number) {
    super(`Bench master sim_account_id=${simAccountId} is linked to a real prop firm account; refusing to mutate.`);
    this.name = 'RealAccountLinkError';
  }
}

export type BenchAccountEligibilityAnomaly = {
  winner_id: string;
  sim_account_id: number;
  sim_account_role: string | null;
  sim_account_active: boolean | null;
  has_real_prop_link: boolean;
};

/** A planned bench disable lost account eligibility before the guarded writer ran. */
export class BenchAccountEligibilityError extends Error {
  constructor(public readonly anomalies: BenchAccountEligibilityAnomaly[]) {
    super(
      `bench disable refused: ${anomalies.map((row) =>
        `winner=${row.winner_id} seat=${row.sim_account_id} role=${row.sim_account_role ?? '(missing)'} ` +
        `active=${row.sim_account_active === true} real_link=${row.has_real_prop_link}`).join('; ')}`,
    );
    this.name = 'BenchAccountEligibilityError';
  }
}

class LookAheadLeakageError extends Error {
  constructor(public readonly winnerId: string, public readonly backtestEnd: string) {
    super(`Winner ${winnerId} backtest_end ${backtestEnd} falls inside last-14-day training window; refusing to enroll.`);
    this.name = 'LookAheadLeakageError';
  }
}

class ContractRollError extends Error {
  constructor(public readonly instrumentId: string, public readonly rollDate: string) {
    super(`Instrument ${instrumentId} rolls within 14 days (${rollDate}); enrollment blocked. Override with --allow-roll-test.`);
    this.name = 'ContractRollError';
  }
}

class LockAcquisitionError extends Error {
  constructor(public readonly heldByPid: number) {
    super(`Lock /tmp/refresh_bench.lock held by live PID ${heldByPid}; another refresh in progress.`);
    this.name = 'LockAcquisitionError';
  }
}

/**
 * Issue #375 — thrown when a disable path would touch more than
 * MASS_DISABLE_THRESHOLD `live_strategies` rows in a single run without the
 * operator passing `--wipe-bench`. The UPDATE is NOT executed when this throws.
 */
export class MassDisableGuardError extends Error {
  constructor(public readonly requestedCount: number, public readonly threshold: number) {
    super(
      `refresh_bench: refusing to disable ${requestedCount} live_strategies rows in one run ` +
      `(threshold ${threshold}). This exceeds the safe blast radius. If this is intentional, ` +
      `re-run with --wipe-bench. (See issue #375 — the 2026-05-25 mass-disable this guard prevents.)`
    );
    this.name = 'MassDisableGuardError';
  }
}

// ============================================================================
// USAGE / CLI PARSER
// ============================================================================

const USAGE = `bun ~/live/ralph-trades-v3/scripts/refresh_bench.ts <command> [options]

Commands:
  update            Update sim_trade_count, forward_scores, hit-rate for testing/graduated rows
  graduate          Run graduation predicates; testing -> graduated where qualified
  retire            Run retirement predicates; testing/graduated -> retired/failed where qualified
                    Includes the #1223 over-capacity drain to forward_test_config.target_bench_size (max ${MASS_DISABLE_THRESHOLD}/run without --wipe-bench).
  enroll            Fill empty bench seats by enrolling top-N firm/phase winners
  enroll-verification-cohort
                    Enroll explicit pinned verification winners on distinct bench seats
  rotate            For full benches: if better candidate available, replace worst
  reconcile         One-time two-ledger cleanup: collapse duplicate active ftb rows,
                    then disable orphaned enabled bench live_strategies pairs.
                    First production cleanup may exceed ${MASS_DISABLE_THRESHOLD} disables;
                    run --dry-run first, then apply with --wipe-bench if the plan says so.
  promote           Promote execution-verified + edge-validated bench rows; auto-fill free verification seats
  full              All of the above in sequence (update -> retire -> enroll -> rotate -> graduate -> promote)
  status            Print per-firm bench inventory; exits 7 when held non-terminal prop-firm accounts
                    lack forward-test bench coverage (issue #1431/#1441). enroll/full also exit 7
                    for this coverage gap; exit 8 signals a no-write safety-guard refusal;
                    exit 5 remains reserved for systemic pipeline errors.

Options:
  --firm <firm>                Limit to one firm (default: all enabled firms in forward_test_config)
  --dry-run                    Print SQL it would execute, write nothing
  --json                       JSON output for programmatic consumption
  --confirm                    Required for first-run initial bench seeding
  --first-run                  Initial bench seeding mode (pairs with --confirm)
  --allow-roll-test            Permit enrollment of a winner with contract roll in next 14d (ISC-46 override)
  --allow-sub-floor            Deprecated compatibility flag. instrument_sl_floor is always logged as a
                               stop-through-market rejection-risk diagnostic; it does not veto an otherwise
                               authorized enrollment or promotion.
  --force                      Permit per-firm bench size > 4 (ISC-37 override; logs loudly)
  --re-enroll <winner_id>      Re-enroll a previously-retired winner manually (ISC-50)
  --max-bench-per-firm <N>     Override config (rare; logs warning)
  --target-bench-size <N>      Issue #374 — per-firm bench target override (alias for --max-bench-per-firm,
                               kept for spec-compliance; either flag works)
  --diversification-strict     Issue #374 — abort enrollment if diversity floors (>=5 instruments,
                               >=4 strategy types, no winner duplicated) cannot be satisfied. Default
                               is best-effort: enroll the most diverse subset that passes per-instrument
                               20% / per-strategy-type 25% caps; never duplicate a winner.
  --no-coverage                Issue #558 — skip the archetype coverage-floor primary enrollment pass
  --coverage-quorum <N>        Issue #558 — distinct edge_validated winners required per archetype
                               before legacy diversified fill runs (default: ${DEFAULT_COVERAGE_QUORUM})
  --session-aware              Issue #630 — vintage-gate NEW enrollment on winners.best_session:
                               only winners fully re-scored at the CURRENT session_grid_version are
                               eligible (stale/unscored excluded; fails closed if the fleet is
                               unscored). OFF by default (today's behavior; reversible).
  --exclude-asia               Issue #630/#629 — with --session-aware, skip best_session='ASIA'
                               winners for new enrollment. OFF by default (#629 ASIA keying merged).
  --emit-telegram              Emit Telegram alerts and digest (cron path uses this; manual path does not)
  --wipe-bench                 Issue #375 — REQUIRED to disable more than ${MASS_DISABLE_THRESHOLD} live_strategies
                               rows in one run. Without it, any disable path may only disable rows it is
                               actively replacing, scoped by role='bench' AND specific sim_account_id values
                               (never a blanket disable), capped at ${MASS_DISABLE_THRESHOLD} rows. With it, the
                               operator has explicitly accepted a full-bench-wipe blast radius. DANGEROUS —
                               the 2026-05-25 13:34 UTC mass-disable (48 rows, ~24h zero coverage) is exactly
                               what this flag exists to make impossible by accident.
  --auto-bump-evict            Issue #488 / PRD §9.6 — permit auto-bump to rotate out out-of-tenure,
                               non-protected testing rows. Without it, auto-bump only fills already-free
                               seats and logs would-evict rows.
  --winners <uuid,...>         Verification cohort winner ids (required for enroll-verification-cohort)
  --account-pattern <prefix>   Verification cohort bench account name prefix (example: SimRalph-)
  --contract-size <N>          Verification cohort contract_size (default: 1)
  --dll <N>                    Verification cohort daily_loss_limit (default: NULL)
  --maxdd <N>                  Verification cohort max_drawdown (default: NULL)
  --help                       Print this usage and exit

NOTE: --bypass-bench does NOT exist on this tool. Bypass lives on the deploy path (FindStrategy).

ISSUE #374 PICKER NOTES:
  The enrollment picker walks the top-${DIVERSITY_CANDIDATE_POOL_SIZE} winners globally by score and applies these
  invariants before INSERT:
    * No winner is ever duplicated across bench seats within a firm (hard rule).
    * Single-instrument cap = ceil(${DIVERSITY_INSTRUMENT_CAP_FRACTION} * target_bench_size), floor 1.
    * Single-strategy-type cap = ceil(${DIVERSITY_STRATEGY_TYPE_CAP_FRACTION} * target_bench_size), floor 1.
  Use --dry-run to preview the proposed bench delta (planned ENROLLs + cap-rejected candidates) before
  committing. Use --diversification-strict to fail the run if floors cannot be met (CI / cron alerting).
`;

function parseCli(argv: string[]): CliOptions {
  const opts: CliOptions = {
    command: null,
    firm: null,
    dryRun: false,
    json: false,
    confirm: false,
    allowRollTest: false,
    force: false,
    reEnrollWinnerId: null,
    maxBenchPerFirm: null,
    emitTelegram: false,
    firstRun: false,
    help: false,
    targetBenchSize: null,
    diversificationStrict: false,
    coverageDisabled: false,
    coverageQuorum: DEFAULT_COVERAGE_QUORUM,
    sessionAware: false,
    excludeAsia: false,
    wipeBench: false,
    autoBumpEvict: false,
    allowSubFloor: false,
    verificationCohortWinners: [],
    verificationCohortAccountPattern: null,
    verificationCohortContractSize: null,
    verificationCohortDll: null,
    verificationCohortMaxdd: null,
  };

  const validCommands: Command[] = ['update', 'graduate', 'retire', 'enroll', 'rotate', 'reconcile', 'promote', 'enroll-verification-cohort', 'full', 'status'];

  if (argv.length === 0) {
    return opts;
  }

  let i = 0;
  // First non-flag arg is the command.
  while (i < argv.length) {
    const a = argv[i];
    if (a === '--help' || a === '-h') {
      opts.help = true;
      i += 1;
      continue;
    }
    if (!a.startsWith('--')) {
      if (opts.command === null) {
        if ((validCommands as readonly string[]).includes(a)) {
          opts.command = a as Command;
          i += 1;
          continue;
        }
        // Unknown positional
        process.stderr.write(`Error: unknown command '${a}'\n\n${USAGE}`);
        process.exit(2);
      }
      // Extra positional after command is also an error
      process.stderr.write(`Error: unexpected positional argument '${a}'\n\n${USAGE}`);
      process.exit(2);
    }

    switch (a) {
      case '--firm':
        opts.firm = requireValue(argv, ++i, a);
        i += 1;
        break;
      case '--dry-run':
        opts.dryRun = true;
        i += 1;
        break;
      case '--json':
        opts.json = true;
        i += 1;
        break;
      case '--confirm':
        opts.confirm = true;
        i += 1;
        break;
      case '--first-run':
        opts.firstRun = true;
        i += 1;
        break;
      case '--allow-roll-test':
        opts.allowRollTest = true;
        i += 1;
        break;
      case '--allow-sub-floor':
        opts.allowSubFloor = true;
        i += 1;
        break;
      case '--force':
        opts.force = true;
        i += 1;
        break;
      case '--re-enroll':
        opts.reEnrollWinnerId = requireValue(argv, ++i, a);
        i += 1;
        break;
      case '--max-bench-per-firm': {
        const v = requireValue(argv, ++i, a);
        const n = Number.parseInt(v, 10);
        if (!Number.isFinite(n) || n < 1) {
          process.stderr.write(`Error: --max-bench-per-firm requires a positive integer (got '${v}')\n`);
          process.exit(2);
        }
        opts.maxBenchPerFirm = n;
        i += 1;
        break;
      }
      case '--target-bench-size': {
        // Issue #374 — alias for --max-bench-per-firm. Spec-compliant flag name; we
        // route to the same field so downstream call-sites only check one source.
        const v = requireValue(argv, ++i, a);
        const n = Number.parseInt(v, 10);
        if (!Number.isFinite(n) || n < 1) {
          process.stderr.write(`Error: --target-bench-size requires a positive integer (got '${v}')\n`);
          process.exit(2);
        }
        opts.targetBenchSize = n;
        // Mirror into maxBenchPerFirm so the existing override + warning path is shared.
        opts.maxBenchPerFirm = n;
        i += 1;
        break;
      }
      case '--diversification-strict':
        opts.diversificationStrict = true;
        i += 1;
        break;
      case '--session-aware':
        // Issue #630 — engage the vintage gate (first consumer of best_session).
        opts.sessionAware = true;
        i += 1;
        break;
      case '--exclude-asia':
        // Issue #630/#629 — skip ASIA-best winners for new enrollment (only meaningful
        // with --session-aware). Default behavior is to INCLUDE ASIA (#629 merged).
        opts.excludeAsia = true;
        i += 1;
        break;
      case '--no-coverage':
        opts.coverageDisabled = true;
        i += 1;
        break;
      case '--coverage-quorum': {
        const v = requireValue(argv, ++i, a);
        const n = Number.parseInt(v, 10);
        if (!Number.isFinite(n) || n < 1) {
          process.stderr.write(`Error: --coverage-quorum requires a positive integer (got '${v}')\n`);
          process.exit(2);
        }
        opts.coverageQuorum = n;
        i += 1;
        break;
      }
      case '--wipe-bench':
        // Issue #375 — explicit, intentional opt-in for a wholesale bench
        // live_strategies disable. WITHOUT this flag, any disable path may only
        // touch rows it is actively replacing (role='bench' AND specific
        // sim_account_id values) and may disable at most MASS_DISABLE_THRESHOLD
        // rows per run. WITH this flag, the operator has explicitly accepted the
        // blast radius of a full bench wipe.
        opts.wipeBench = true;
        i += 1;
        break;
      case '--auto-bump-evict':
        opts.autoBumpEvict = true;
        i += 1;
        break;
      case '--winners': {
        const v = requireValue(argv, ++i, a);
        opts.verificationCohortWinners = v.split(',').map((part) => part.trim()).filter((part) => part.length > 0);
        i += 1;
        break;
      }
      case '--account-pattern':
        opts.verificationCohortAccountPattern = requireValue(argv, ++i, a);
        i += 1;
        break;
      case '--contract-size': {
        const v = requireValue(argv, ++i, a);
        const n = Number.parseFloat(v);
        if (!Number.isFinite(n) || n <= 0) {
          process.stderr.write(`Error: --contract-size requires a positive number (got '${v}')\n`);
          process.exit(2);
        }
        opts.verificationCohortContractSize = n;
        i += 1;
        break;
      }
      case '--dll': {
        const v = requireValue(argv, ++i, a);
        const n = Number.parseInt(v, 10);
        if (!Number.isFinite(n) || n < 0) {
          process.stderr.write(`Error: --dll requires a non-negative integer (got '${v}')\n`);
          process.exit(2);
        }
        opts.verificationCohortDll = n;
        i += 1;
        break;
      }
      case '--maxdd': {
        const v = requireValue(argv, ++i, a);
        const n = Number.parseInt(v, 10);
        if (!Number.isFinite(n) || n < 0) {
          process.stderr.write(`Error: --maxdd requires a non-negative integer (got '${v}')\n`);
          process.exit(2);
        }
        opts.verificationCohortMaxdd = n;
        i += 1;
        break;
      }
      case '--emit-telegram':
        opts.emitTelegram = true;
        i += 1;
        break;
      default:
        process.stderr.write(`Error: unknown flag '${a}'\n\n${USAGE}`);
        process.exit(2);
    }
  }

  return opts;
}

function requireValue(argv: string[], i: number, flag: string): string {
  if (i >= argv.length || argv[i].startsWith('--')) {
    process.stderr.write(`Error: ${flag} requires a value\n\n${USAGE}`);
    process.exit(2);
  }
  return argv[i];
}

// ============================================================================
// SINGLE-INSTANCE LOCK (PID-liveness reclaim)
// ============================================================================

const LOCK_PATH = '/tmp/refresh_bench.lock';

function acquireLock(): void {
  if (existsSync(LOCK_PATH)) {
    const raw = readFileSync(LOCK_PATH, 'utf8').trim();
    const heldPid = Number.parseInt(raw, 10);
    if (Number.isFinite(heldPid) && heldPid > 0) {
      if (isProcessAlive(heldPid)) {
        throw new LockAcquisitionError(heldPid);
      }
      // Stale lock — reclaim.
      process.stderr.write(`refresh_bench: reclaiming stale lock from dead PID ${heldPid}\n`);
      try { unlinkSync(LOCK_PATH); } catch { /* race-safe */ }
    } else {
      // Garbage file — overwrite.
      try { unlinkSync(LOCK_PATH); } catch { /* race-safe */ }
    }
  }
  writeFileSync(LOCK_PATH, String(process.pid), { mode: 0o644, flag: 'wx' });
}

function releaseLock(): void {
  try {
    if (!existsSync(LOCK_PATH)) return;
    const raw = readFileSync(LOCK_PATH, 'utf8').trim();
    if (Number.parseInt(raw, 10) === process.pid) {
      unlinkSync(LOCK_PATH);
    }
  } catch {
    /* best-effort */
  }
}

function isProcessAlive(pid: number): boolean {
  // kill -0 — POSIX liveness probe. No actual signal delivered.
  try {
    process.kill(pid, 0);
    return true;
  } catch (e) {
    const err = e as NodeJS.ErrnoException;
    // EPERM means it exists but we can't signal it (still alive).
    if (err.code === 'EPERM') return true;
    return false;
  }
}

function installSignalHandlers(onExit: () => void): void {
  const handle = (sig: NodeJS.Signals): void => {
    onExit();
    // Re-raise so default exit code reflects the signal.
    process.kill(process.pid, sig);
  };
  process.on('SIGINT', () => handle('SIGINT'));
  process.on('SIGTERM', () => handle('SIGTERM'));
  process.on('uncaughtException', (err) => {
    process.stderr.write(`refresh_bench: uncaught exception: ${err.message}\n${err.stack ?? ''}\n`);
    onExit();
    process.exit(1);
  });
}

// ============================================================================
// SCORE FORMULAS — PRD §8.3 / §8.4
// IMPORTANT: read fills from nt_executions + live_positions ONLY.
// NEVER read live_strategies.total_pnl / live_strategies.last_signal_time.
// See: ~/.claude/projects/-Users-jdrolls-live-ralph-trades-v3/memory/feedback_verify_columns_against_fills.md
// ============================================================================

interface ForwardScoreInput {
  simExpectancyPerTrade: number | null;
  backtestExpectancyPerTrade: number;
  quarantineEvents: number;
  dllBreaches: number;
  simSessionCount: number;
}

interface ForwardScoreOutput {
  expectancyRatio: number | null;
  survivalFactor: number;
  forwardScore: number | null;
}

/**
 * computeForwardScore — PRD §8.3.
 *
 * expectancy_ratio = sim_expectancy_per_trade / backtest_expectancy_per_trade
 * survival_factor  = 1 - (quarantine_events + dll_breaches) / max(sim_session_count, 1)
 * forward_score    = expectancy_ratio * survival_factor
 *
 * Clamping (PRD §8.4):
 *   - survival_factor clamps to [0, 1]
 *   - forward_score does NOT clamp at 1.5 (overshoots are real signal)
 *
 * Preconditions:
 *   - backtestExpectancyPerTrade > 0 (snapshot taken at enrollment; if <= 0, enrollment should
 *     have been rejected upstream). If we encounter <= 0 here mid-test, return null score
 *     and let the caller emit an ALERT (PRD §8.4 last paragraph).
 */
function computeForwardScore(input: ForwardScoreInput): ForwardScoreOutput {
  const { simExpectancyPerTrade, backtestExpectancyPerTrade, quarantineEvents, dllBreaches, simSessionCount } = input;

  if (backtestExpectancyPerTrade <= 0) {
    return { expectancyRatio: null, survivalFactor: clampSurvivalFactor(1), forwardScore: null };
  }

  const expectancyRatio = simExpectancyPerTrade === null
    ? null
    : simExpectancyPerTrade / backtestExpectancyPerTrade;

  const denom = Math.max(simSessionCount, 1);
  const rawSurvival = 1 - (quarantineEvents + dllBreaches) / denom;
  const survivalFactor = clampSurvivalFactor(rawSurvival);

  if (expectancyRatio === null) {
    return { expectancyRatio: null, survivalFactor, forwardScore: null };
  }

  const forwardScore = clampForwardScore(expectancyRatio * survivalFactor);
  return { expectancyRatio, survivalFactor, forwardScore };
}

/** PRD §8.4 — survival_factor clamps to [0, 1]. */
function clampSurvivalFactor(v: number): number {
  if (!Number.isFinite(v)) return 0;
  if (v < 0) return 0;
  if (v > 1) return 1;
  return v;
}

/**
 * The `forward_score_pa` / `forward_score_eval` columns are `NUMERIC(6,3)` on dora,
 * so the largest value either column can physically store is ±999.999. A forward
 * score that exceeds this range throws `numeric field overflow` on the UPDATE,
 * which (pre-fix) aborted the entire bench-refresh cron from a single bad row
 * (2026-05-31 exit 5, bench_row id=95). The score is `expectancy_ratio *
 * survival_factor`, and `expectancy_ratio = sim_expectancy / backtest_expectancy`;
 * a tiny `backtest_expectancy_per_trade` denominator (row 95 = 0.7377) against a
 * large sim P&L can inflate the ratio past 1000.
 */
const FORWARD_SCORE_DB_BOUND = 999.999; // matches NUMERIC(6,3) on forward_test_bench

/**
 * PRD §8.4 — forward_score is identity in spirit (overshoots above 1.5 are real
 * signal, so we do NOT clamp at 1.5). But we MUST clamp to the column's physical
 * NUMERIC(6,3) range so the UPDATE never overflows. Inf/NaN coalesce to 0.
 */
function clampForwardScore(v: number): number {
  if (!Number.isFinite(v)) return 0;
  if (v > FORWARD_SCORE_DB_BOUND) return FORWARD_SCORE_DB_BOUND;
  if (v < -FORWARD_SCORE_DB_BOUND) return -FORWARD_SCORE_DB_BOUND;
  return v;
}

// ============================================================================
// DB CLIENT
// ============================================================================

type Sql = ReturnType<typeof postgresType>;

async function makeClient(): Promise<Sql> {
  // Lazy import — keeps --help / no-arg invocation working before `bun add postgres`.
  const { default: postgres } = await import('postgres');

  // Connection-string resolution (2026-05-16 hardening, F3 cron crash):
  //
  // systemd's EnvironmentFile= directive does NOT expand $VAR references in .env
  // values, while `bash source` does. dora's .env had a DATABASE_URL containing a
  // literal `$RALPH_DB_PASS` that was meant for bash-source expansion. Under cron
  // → systemd → wrapper → bun, the unexpanded `$` reached the WHATWG URL parser
  // and threw "cannot be parsed as a URL", crashing the entrypoint with exit 1.
  //
  // Resolution order (most-specific to least):
  //   1. Discrete POSTGRES_HOST/PORT/DB/USER/PASSWORD vars when all present — these
  //      are set unambiguously on dora and never have shell metachars.
  //   2. DATABASE_URL when valid (URL parses AND does not contain unexpanded `$X`).
  //   3. Hardcoded local-dev fallback.
  const host = process.env.POSTGRES_HOST;
  const port = process.env.POSTGRES_PORT;
  const db = process.env.POSTGRES_DB;
  const user = process.env.POSTGRES_USER;
  const password = process.env.POSTGRES_PASSWORD;
  const haveDiscrete = !!(host && port && db && user && password);

  let cs: string;
  if (haveDiscrete) {
    cs = `postgres://${encodeURIComponent(user!)}:${encodeURIComponent(password!)}@${host}:${port}/${db}`;
  } else {
    const dbUrl = process.env.DATABASE_URL;
    if (dbUrl && !/(?<!\\)\$[A-Za-z_]/.test(dbUrl)) {
      try { new URL(dbUrl); cs = dbUrl; }
      catch { cs = 'postgres://ralph:ralph@127.0.0.1:5432/ralph'; }
    } else {
      if (dbUrl) process.stderr.write('refresh_bench: ignoring DATABASE_URL (contains unexpanded $VAR or unparseable); using discrete vars or fallback.\n');
      cs = 'postgres://ralph:ralph@127.0.0.1:5432/ralph';
    }
  }

  return postgres(cs, { max: 5, idle_timeout: 10, connect_timeout: 10 });
}

/**
 * pushRowError — record a NON-FATAL per-row / per-firm skip into `summary.rowErrors`,
 * UNLESS the underlying error is a safety-guard trip (mass-disable blast-radius or
 * real-account link). Those remain NON-transient and NON-silent (loud stderr +
 * non-zero exit), but stop being classified as SYSTEMIC: that distinction decides
 * whether downstream read-only catalog and allocator steps run.
 *
 * Issue 2026-05-31: one bench row that overflowed its NUMERIC(6,3) column threw
 * `numeric field overflow`, landed in `summary.errors`, and the `errors.length > 0
 * → exit 5` rule aborted the entire daily refresh. This split makes row-level noise
 * non-fatal while keeping the #375 / real-account guards loud.
 */
export function pushRowError(summary: RefreshSummary, context: string, e: unknown): void {
  const err = e as Error;
  if (err instanceof MassDisableGuardError || err instanceof RealAccountLinkError ||
      err instanceof BenchAccountEligibilityError) {
    // Safety-guard refusal — no write executed; drives exit 8 / Telegram without
    // suppressing downstream read-only work.
    summary.guardRefusals.push(`${context}: ${err.message}`);
    return;
  }
  // Per-row / per-firm transient failure — log + skip, do NOT fail the cron.
  summary.rowErrors.push(`${context}: ${err.message}`);
}

// ============================================================================
// SAFETY GUARDS — REAL, not stubbed. Predicate SQL bodies may be scaffolded but the
// call-site contracts and Telegram-alert side-effects ARE implemented here.
// ============================================================================

/**
 * assertDisableCountWithinThreshold — Issue #375 SOURCE-SIDE blast-radius guard.
 *
 * PURE + DB-agnostic so it can be unit-tested without a postgres fixture. Call
 * this with the EXACT count of `live_strategies` rows a disable path is about to
 * flip to is_enabled=false, BEFORE executing the UPDATE. Throws
 * MassDisableGuardError (and the caller must NOT run the UPDATE) when:
 *
 *   count > MASS_DISABLE_THRESHOLD  AND  opts.wipeBench === false
 *
 * Rationale: on 2026-05-25 13:34 UTC, 48 live_strategies rows were disabled in a
 * single UPDATE with no scoping and no operator intent, killing ~24h of trading
 * coverage (#375). refresh_bench is NOT the proven source (it has no
 * wholesale-disable path today — every live_strategies write is INSERT ... ON
 * CONFLICT ... SET is_enabled=true), but this guard makes it STRUCTURALLY
 * impossible for the script to ever become that source. Disabling >10 rows now
 * requires the explicit, documented `--wipe-bench` opt-in.
 *
 * This is the refusal control. The DETECTION control (Telegram canary on any
 * >10-row is_enabled flip from ANY writer, including manual psql) is delivered
 * separately by issue #383's timer and is intentionally NOT reimplemented here.
 */
export function assertDisableCountWithinThreshold(
  count: number,
  opts: Pick<CliOptions, 'wipeBench'>,
  threshold: number = MASS_DISABLE_THRESHOLD,
): void {
  if (count > threshold && !opts.wipeBench) {
    throw new MassDisableGuardError(count, threshold);
  }
}

/**
 * disableBenchLiveStrategies / disableBenchLiveStrategyPairs — Issue #375 —
 * the ONLY sanctioned paths for disabling bench `live_strategies` rows inside
 * refresh_bench.
 *
 * There is intentionally NO raw `UPDATE live_strategies SET is_enabled = false`
 * anywhere else in this file. If a future feature (e.g. a rotate/retire step
 * that should also stand down the companion bench live_strategy) needs to
 * disable rows, it MUST route through one of these functions so it inherits
 * BOTH guards:
 *
 *   1. SCOPING: only ever `role = 'bench'` plus either `sim_account_id IN (...)`
 *      or exact `(winner_id, sim_account_id)` pairs — never a blanket disable.
 *      Empty scopes are no-ops.
 *   2. BLAST-RADIUS: counts the rows that WOULD be disabled and calls
 *      assertDisableCountWithinThreshold first; aborts (no UPDATE) when the
 *      count exceeds MASS_DISABLE_THRESHOLD without `--wipe-bench`.
 *
 * Honors gotcha #83: refuses to disable any bench row that has an OPEN
 * live_position (would orphan the position) — those rows are excluded from the
 * disable set and reported back to the caller.
 *
 * Returns the count actually disabled. Respects --dry-run (counts + logs, writes
 * nothing).
 */
async function disableBenchLiveStrategies(
  sql: Sql,
  simAccountIds: number[],
  opts: CliOptions,
): Promise<{ disabled: number; skippedOpenPosition: number[] }> {
  // Empty scope → no-op (defends against an accidental "disable everything"
  // collapsing to an unscoped UPDATE).
  if (simAccountIds.length === 0) {
    return { disabled: 0, skippedOpenPosition: [] };
  }

  // Candidate set: enabled bench rows on the named seats, EXCLUDING any with an
  // open position (gotcha #83). We compute the exact set first so the count we
  // guard on equals the count we would mutate.
  const candidates = await sql<{ id: number; sim_account_id: number }[]>`
    SELECT ls.id, ls.sim_account_id
    FROM live_strategies ls
    WHERE ls.role = 'bench'
      AND ls.is_enabled = true
      AND ls.verification_pin = false
      AND ls.sim_account_id IN ${sql(simAccountIds)}
      AND NOT EXISTS (
            SELECT 1 FROM live_positions lp
             WHERE lp.live_strategy_id = ls.id
               AND lp.closed_at IS NULL
          )
  `;

  // Report seats we are deliberately leaving enabled because of an open position.
  const requested = new Set(simAccountIds);
  const safeSeats = new Set(candidates.map((c) => c.sim_account_id));
  const withOpenPosition = await sql<{ sim_account_id: number }[]>`
    SELECT DISTINCT ls.sim_account_id
    FROM live_strategies ls
    JOIN live_positions lp ON lp.live_strategy_id = ls.id
    WHERE ls.role = 'bench'
      AND ls.is_enabled = true
      AND ls.verification_pin = false
      AND ls.sim_account_id IN ${sql(simAccountIds)}
      AND lp.closed_at IS NULL
  `;
  const skippedOpenPosition = withOpenPosition
    .map((r) => r.sim_account_id)
    .filter((id) => requested.has(id) && !safeSeats.has(id));

  const ids = candidates.map((c) => c.id);

  // SOURCE-SIDE blast-radius guard — throws BEFORE any UPDATE runs.
  assertDisableCountWithinThreshold(ids.length, opts);

  if (ids.length === 0) {
    return { disabled: 0, skippedOpenPosition };
  }

  if (opts.dryRun) {
    emitDrySql(opts, 'DISABLE bench live_strategies (scoped role=bench + sim_account_id IN)', {
      live_strategy_ids: ids,
      sim_account_ids: simAccountIds,
      skipped_open_position: skippedOpenPosition,
      wipe_bench: opts.wipeBench,
    });
    return { disabled: ids.length, skippedOpenPosition };
  }

  await sql`
    UPDATE live_strategies
       SET is_enabled = false,
           updated_at = now()
     WHERE id IN ${sql(ids)}
       AND role = 'bench'
       AND verification_pin = false
  `;
  return { disabled: ids.length, skippedOpenPosition };
}

export interface BenchPairDisableSkip {
  winner_id: string;
  sim_account_id: number;
  reason: 'open_position' | 'not_eligible';
}

export interface BenchPairDisableResult {
  disabled: number;
  disabledPairs: BenchLiveStrategyPair[];
  skipped: BenchPairDisableSkip[];
}

/**
 * classifyPairOutcomes — PURE pair-keyed parity classifier for the pair-scoped
 * disable. Every requested pair lands in exactly ONE bucket:
 *   - disabledPairs: an eligible enabled/non-pinned bench row exists, no open position
 *   - skipped(open_position): row exists but holds an open live_position (gotcha #83)
 *   - skipped(not_eligible): pinned, already disabled, wrong role, or no matching row
 * Invariant: uniqueRequested.length === disabledPairs.length + skipped.length.
 * Seat-keyed reporting is NOT sufficient here: two pairs can share one seat (the
 * exact #558 divergence shape), and a seat-set diff silently drops one of them.
 */
export function classifyPairOutcomes(
  requested: BenchLiveStrategyPair[],
  eligibleKeys: Set<string>,
  openPositionKeys: Set<string>,
): { disabledPairs: BenchLiveStrategyPair[]; skipped: BenchPairDisableSkip[] } {
  const disabledPairs: BenchLiveStrategyPair[] = [];
  const skipped: BenchPairDisableSkip[] = [];
  const seen = new Set<string>();
  for (const p of requested) {
    const key = `${p.winner_id}:${p.sim_account_id}`;
    if (seen.has(key)) continue;
    seen.add(key);
    if (eligibleKeys.has(key)) {
      disabledPairs.push({ winner_id: p.winner_id, sim_account_id: p.sim_account_id });
    } else {
      skipped.push({
        winner_id: p.winner_id,
        sim_account_id: p.sim_account_id,
        reason: openPositionKeys.has(key) ? 'open_position' : 'not_eligible',
      });
    }
  }
  return { disabledPairs, skipped };
}

export async function disableBenchLiveStrategyPairs(
  sql: Sql,
  pairs: BenchLiveStrategyPair[],
  opts: CliOptions,
): Promise<BenchPairDisableResult> {
  if (pairs.length === 0) {
    return { disabled: 0, disabledPairs: [], skipped: [] };
  }

  const winnerIds = pairs.map((p) => p.winner_id);
  const simAccountIds = pairs.map((p) => p.sim_account_id);

  // This read sizes the blast-radius guard and powers dry-run output. It is NOT the
  // write authority: the UPDATE below repeats every predicate after locking account rows.
  const candidates = await sql<{ id: number; winner_id: string; sim_account_id: number }[]>`
    WITH pair_scope AS (
      SELECT *
      FROM unnest(${winnerIds}::uuid[], ${simAccountIds}::int[]) AS p(winner_id, sim_account_id)
    )
    SELECT ls.id, ls.winner_id, ls.sim_account_id
    FROM live_strategies ls
    JOIN pair_scope p
      ON p.winner_id = ls.winner_id
     AND p.sim_account_id = ls.sim_account_id
    JOIN sim_accounts sa
      ON sa.id = ls.sim_account_id
     AND sa.role = 'bench'
     AND sa.is_active = true
    WHERE ls.role = 'bench'
      AND ls.is_enabled = true
      AND ls.verification_pin = false
      AND NOT EXISTS (
            SELECT 1 FROM prop_farm_accounts pfa
             WHERE pfa.sim_account_id = ls.sim_account_id
               AND pfa.status IN ('pa_active','funded')
          )
      AND NOT EXISTS (
            SELECT 1 FROM live_positions lp
             WHERE lp.live_strategy_id = ls.id
               AND lp.closed_at IS NULL
          )
  `;

  const openPositions = async (): Promise<Array<{ winner_id: string; sim_account_id: number }>> => sql<{
    winner_id: string; sim_account_id: number;
  }[]>`
    WITH pair_scope AS (
      SELECT *
      FROM unnest(${winnerIds}::uuid[], ${simAccountIds}::int[]) AS p(winner_id, sim_account_id)
    )
    SELECT DISTINCT ls.winner_id, ls.sim_account_id
    FROM live_strategies ls
    JOIN pair_scope p
      ON p.winner_id = ls.winner_id
     AND p.sim_account_id = ls.sim_account_id
    JOIN live_positions lp ON lp.live_strategy_id = ls.id
    WHERE ls.role = 'bench'
      AND ls.is_enabled = true
      AND ls.verification_pin = false
      AND lp.closed_at IS NULL
  `;

  const ids = candidates.map((c) => c.id);
  assertDisableCountWithinThreshold(ids.length, opts);

  if (opts.dryRun) {
    const withOpenPosition = await openPositions();
    const eligibleKeys = new Set(candidates.map((c) => `${c.winner_id}:${c.sim_account_id}`));
    const openPositionKeys = new Set(withOpenPosition.map((r) => `${r.winner_id}:${r.sim_account_id}`));
    const { disabledPairs, skipped } = classifyPairOutcomes(pairs, eligibleKeys, openPositionKeys);
    emitDrySql(opts, 'DISABLE bench live_strategies (scoped role=bench + winner/seat pairs)', {
      pairs,
      live_strategy_ids: ids,
      skipped,
      wipe_bench: opts.wipeBench,
    });
    return { disabled: ids.length, disabledPairs, skipped };
  }

  // All callers execute this helper inside the same transaction as their paired bench
  // mutation. Lock both account owners: the sim-account lock serializes role/activity
  // changes and (through the FK) new prop-account inserts; the prop-account lock prevents
  // an existing eval row from becoming pa_active/funded between the check and UPDATE.
  const lockedAccountIds = [...new Set(simAccountIds)].sort((a, b) => a - b);
  await sql`
    SELECT sa.id
      FROM sim_accounts sa
     WHERE sa.id IN ${sql(lockedAccountIds)}
     ORDER BY sa.id
     FOR UPDATE
  `;
  await sql`
    SELECT pfa.id
      FROM prop_farm_accounts pfa
     WHERE pfa.sim_account_id IN ${sql(lockedAccountIds)}
     ORDER BY pfa.id
     FOR UPDATE
  `;

  const accountAnomalies = await sql<BenchAccountEligibilityAnomaly[]>`
    WITH pair_scope AS (
      SELECT *
      FROM unnest(${winnerIds}::uuid[], ${simAccountIds}::int[]) AS p(winner_id, sim_account_id)
    )
    SELECT DISTINCT ls.winner_id,
           ls.sim_account_id,
           sa.role AS sim_account_role,
           sa.is_active AS sim_account_active,
           EXISTS (
             SELECT 1 FROM prop_farm_accounts pfa
              WHERE pfa.sim_account_id = ls.sim_account_id
                AND pfa.status IN ('pa_active','funded')
           ) AS has_real_prop_link
      FROM live_strategies ls
      JOIN pair_scope p
        ON p.winner_id = ls.winner_id
       AND p.sim_account_id = ls.sim_account_id
      LEFT JOIN sim_accounts sa ON sa.id = ls.sim_account_id
     WHERE ls.role = 'bench'
       AND ls.is_enabled = true
       AND ls.verification_pin = false
       AND (sa.role IS DISTINCT FROM 'bench'
         OR sa.is_active IS DISTINCT FROM true
         OR EXISTS (
              SELECT 1 FROM prop_farm_accounts pfa
               WHERE pfa.sim_account_id = ls.sim_account_id
                 AND pfa.status IN ('pa_active','funded')
            ))
  `;
  if (accountAnomalies.length > 0) throw new BenchAccountEligibilityError(accountAnomalies);

  const updated = ids.length === 0 ? [] : await sql<{ winner_id: string; sim_account_id: number }[]>`
    UPDATE live_strategies ls
       SET is_enabled = false,
           updated_at = now()
     WHERE ls.id IN ${sql(ids)}
       AND ls.role = 'bench'
       AND ls.is_enabled = true
       AND ls.verification_pin = false
       AND EXISTS (
             SELECT 1 FROM sim_accounts sa
              WHERE sa.id = ls.sim_account_id
                AND sa.role = 'bench'
                AND sa.is_active = true
           )
       AND NOT EXISTS (
             SELECT 1 FROM prop_farm_accounts pfa
              WHERE pfa.sim_account_id = ls.sim_account_id
                AND pfa.status IN ('pa_active','funded')
           )
       AND NOT EXISTS (
             SELECT 1 FROM live_positions lp
              WHERE lp.live_strategy_id = ls.id
                AND lp.closed_at IS NULL
           )
     RETURNING ls.winner_id, ls.sim_account_id
  `;

  // Classify from UPDATE RETURNING, never from the stale planning read. A row that
  // becomes pinned/disabled/open between reads is reported as skipped, not falsely
  // claimed as disabled.
  const withOpenPosition = await openPositions();
  const updatedKeys = new Set(updated.map((row) => `${row.winner_id}:${row.sim_account_id}`));
  const openPositionKeys = new Set(withOpenPosition.map((row) => `${row.winner_id}:${row.sim_account_id}`));
  const { disabledPairs, skipped } = classifyPairOutcomes(pairs, updatedKeys, openPositionKeys);
  return { disabled: updated.length, disabledPairs, skipped };
}

/**
 * assertNotLiveOnRealAccount — Cato hardening #5.
 * The trigger `block_real_account_on_bench_master` is currently FAIL-OPEN in prod
 * (v5.2.0b not yet applied). We MUST NOT rely on it. Do our own pre-check.
 */
async function assertNotLiveOnRealAccount(sql: Sql, simAccountId: number, benchRowId?: number): Promise<void> {
  const rows = await sql<{ exists: boolean }[]>`
    SELECT EXISTS (
      SELECT 1 FROM prop_farm_accounts
      WHERE sim_account_id = ${simAccountId}
        AND status IN ('pa_active','funded')
    ) AS exists
  `;
  const hit = rows[0]?.exists === true;
  if (hit) {
    const err = new RealAccountLinkError(simAccountId, benchRowId);
    await emitTelegramAlert(
      `<b>refresh_bench ABORT</b>\nsim_account_id=${simAccountId} bench_row=${benchRowId ?? 'n/a'}\nLinked to live pa_active/funded prop firm account. Bench mutation refused.`
    );
    throw err;
  }
}

/**
 * assertFlatMaster — defer (don't throw) when an open BENCH position exists on the master.
 * The caller skips this row and continues to the next. Narrowed to `ls.role = 'bench'`
 * post-v5.2.0c so a hypothetical non-bench live_strategy on the same sim_account doesn't
 * block bench operations (sim_accounts.role='bench' should be exclusive by construction;
 * the narrow filter is belt-and-suspenders).
 */
async function assertFlatMaster(sql: Sql, simAccountId: number): Promise<{ deferred: boolean; reason?: string }> {
  // Schema-reality (2026-05-15, issue #259): live_positions has `contract_symbol`, not `instrument_id`.
  // Open-position check is `closed_at IS NULL` (a row is open until closed_at-stamped).
  const rows = await sql<{ live_strategy_id: number; contract_symbol: string }[]>`
    SELECT lp.live_strategy_id, lp.contract_symbol
    FROM live_positions lp
    JOIN live_strategies ls ON lp.live_strategy_id = ls.id
    WHERE ls.sim_account_id = ${simAccountId}
      AND ls.role = 'bench'
      AND lp.closed_at IS NULL
    LIMIT 1
  `;
  if (rows.length > 0) {
    return { deferred: true, reason: `open_position live_strategy_id=${rows[0].live_strategy_id} contract=${rows[0].contract_symbol}` };
  }
  return { deferred: false };
}

/**
 * Look-ahead leakage check — reject enrollment if backtest_end falls inside the
 * last 14 days (training data overlaps the forward window).
 */
async function assertNoLookAheadLeakage(sql: Sql, winnerId: string): Promise<void> {
  const rows = await sql<{ backtest_end: Date }[]>`
    SELECT r.backtest_end
    FROM runs r
    JOIN winners w ON w.run_id = r.id
                 AND r.optimization_mode = w.winner_mode
    WHERE w.id = ${winnerId}
    LIMIT 1
  `;
  if (rows.length === 0) {
    throw new Error(`winner_id=${winnerId} has no runs row; cannot validate look-ahead.`);
  }
  const backtestEnd = rows[0].backtest_end;
  const cutoff = new Date(Date.now() - 14 * 24 * 60 * 60 * 1000);
  if (backtestEnd >= cutoff) {
    throw new LookAheadLeakageError(winnerId, backtestEnd.toISOString().slice(0, 10));
  }
}

/**
 * contractRollWithin14Days — queries `instrument_roll_calendar` (v5.2.0f) for the
 * next upcoming roll date for this instrument. Throws `ContractRollError` if any
 * roll is within 14 calendar days.
 *
 * Population: `instrument_roll_calendar` is hardcoded for ~24 months in migration
 * v5.2.0g. Automated CME-calendar refresh remains future work (issue #264 follow-up).
 *
 * Empty result set (no roll data for this instrument) → pass-through. New instrument
 * additions should land with a paired roll-calendar entry; if they don't, the guard
 * silently does nothing rather than failing-closed, which matches the conservative
 * "only block when we have positive evidence of an imminent roll" semantics.
 */
async function assertNoContractRoll(sql: Sql, instrumentId: string, allowOverride: boolean): Promise<void> {
  if (allowOverride) return;
  const rows = await sql<{ roll_date: Date }[]>`
    SELECT roll_date
    FROM instrument_roll_calendar
    WHERE instrument_id = ${instrumentId}
      AND roll_date >= CURRENT_DATE
    ORDER BY roll_date ASC
    LIMIT 1
  `;
  const next = rows[0]?.roll_date ?? null;
  if (next === null) return; // no roll-calendar data for this instrument (pass-through)
  const cutoff = new Date(Date.now() + 14 * 24 * 60 * 60 * 1000);
  if (next <= cutoff) {
    throw new ContractRollError(instrumentId, next.toISOString().slice(0, 10));
  }
}

// ============================================================================
// TELEGRAM EMIT — silent unless the CLI explicitly opted in with --emit-telegram.
// This is deliberately independent of credential presence: developer/test shells may
// inherit production Telegram credentials. Loud stderr if the opted-in path has only
// one credential (per Cato hardening #7). 10s timeout via AbortController.
// ============================================================================

let telegramEmissionEnabled = false;

export function configureTelegramEmission(enabled: boolean): void {
  telegramEmissionEnabled = enabled;
}

export async function postTelegram(
  html: string,
  severity: 'INFO' | 'WARNING' | 'CRITICAL' = 'INFO',
): Promise<void> {
  if (!telegramEmissionEnabled) {
    return;
  }
  const token = process.env.TELEGRAM_BOT_TOKEN;
  const chatId = process.env.TELEGRAM_CHAT_ID;
  if (!token && !chatId) {
    // Both absent — silent no-op (standard non-cron path).
    return;
  }
  if (!token || !chatId) {
    process.stderr.write(`refresh_bench: Telegram env half-configured (token=${!!token} chat=${!!chatId}); skipping emit.\n`);
    return;
  }

  try {
    const notifier = Bun.spawn([
      `${import.meta.dir}/notify.sh`,
      '--type', 'refresh_bench',
      '--subject', '-',
      '--severity', severity,
      '--source', 'scripts/refresh_bench.ts',
      '--message-stdin',
      '--parse-mode', 'HTML',
      '--disable-preview',
      '--timeout', '10',
    ], {
      env: process.env,
      // Bun.spawn rejects a string stdin and throws synchronously — feed bytes
      // (same bug class as check_copy_trade_silent.ts, issue #1761).
      stdin: new TextEncoder().encode(html),
      stdout: 'ignore',
      stderr: 'inherit',
    });
    const exitCode = await notifier.exited;
    if (exitCode !== 0) {
      process.stderr.write(`refresh_bench: Telegram POST failed: notify.sh exited ${exitCode}\n`);
    }
  } catch (e) {
    const err = e as Error;
    process.stderr.write(`refresh_bench: Telegram POST failed: ${err.message}\n`);
  }
}

async function emitTelegramAlert(html: string): Promise<void> {
  // ALERT path still ships INFO (pre-existing, out of scope for #1431).
  await postTelegram(`<b>[refresh_bench ALERT]</b>\n${html}`);
}

async function emitTelegramWarning(html: string): Promise<void> {
  // WARNING classifies this configuration alarm in the alert audit row and is what a
  // future --enforce-policy path will key on; notify.sh currently delivers immediately.
  await postTelegram(`<b>[refresh_bench WARNING]</b>\n${html}`, 'WARNING');
}

export function buildDigestLines(payload: DigestPayload): string[] | null {
  // PRD §7.3 step 7: silent on zero activity AND zero row-skips. We DO surface a
  // digest when there are non-fatal row skips (e.g. an overflowing/transient row)
  // even with no graduations/etc. — silence on skipped rows would hide a real
  // problem (the 2026-05-31 overflow would have gone unseen post-fix otherwise).
  const activity =
    payload.graduations.length + payload.retirements.length +
    payload.enrollments.length + payload.rotations.length +
    payload.promotions.length + (payload.coverage?.picks_attempted ?? 0) +
    (payload.coverage?.capacity_unmeasured.length ?? 0);
  if (activity === 0 && payload.rowErrors.length === 0 && (payload.regimeCapacityFailure?.consecutiveFailures ?? 0) <= 0) {
    return null;
  }
  const lines: string[] = [];
  lines.push('<b>Forward-Test Bench Digest</b>');
  lines.push(`Window: ${payload.windowStart}`);
  lines.push(`Graduations: ${payload.graduations.length}`);
  lines.push(`Retirements: ${payload.retirements.length}`);
  // SFH F4: skipped results carry useful reasons but are NOT enrollments — count
  // them separately so an all-skip night cannot render as success.
  const enrolledN = payload.enrollments.filter((e) => e.status === 'enrolled').length;
  const enrollSkipsN = payload.enrollments.length - enrolledN;
  lines.push(`Enrollments: ${enrolledN}${enrollSkipsN > 0 ? ` (skips: ${enrollSkipsN})` : ''}`);
  lines.push(`Rotations: ${payload.rotations.length}`);
  lines.push(`Promotions: ${payload.promotions.length}`);
  lines.push(`Bypasses (last 7d): ${payload.bypassCount}`);
  // SFH F1: coverage block — attempted-vs-enrolled divergence + top demand.
  if (payload.coverage) {
    const c = payload.coverage;
    const regimeCapped = c.demand.filter((d) => d.reason === 'regime_capped').length;
    lines.push(`Coverage (quorum ${c.quorum}): attempted=${c.picks_attempted} enrolled=${c.picks_enrolled}, demand=${c.demand.length} archetypes${regimeCapped > 0 ? ` (regime-capped: ${regimeCapped})` : ''}`);
    if (c.capacity_unmeasured.length > 0) {
      lines.push(`Capacity unmeasured: ${c.capacity_unmeasured.length} archetypes (${c.capacity_unmeasured.slice(0, 3).join(', ')}${c.capacity_unmeasured.length > 3 ? ', …' : ''})`);
    }
    const digestDemand = orderCoverageDemandForDigest(c.demand);
    for (const d of digestDemand.slice(0, 3)) {
      lines.push(`  • ${d.akey}: need ${d.shortfall} more (${d.reason}, vol=${d.discoveryVolume})`);
    }
    if (digestDemand.length > 3) {
      lines.push(`  • …and ${digestDemand.length - 3} more coverage items`);
    }
  }
  for (const reserved of payload.reservedSlices) {
    lines.push(
      `Depth stack ${reserved.firm}: target=${reserved.target} planned=${reserved.planned} ` +
      `attempted=${reserved.attempted} fills=${reserved.fills} spillover=${reserved.spillover} ` +
      `(${reserved.enrollment_state})`,
    );
  }
  const capacityFailureLine = regimeCapacityFailureDigestLine(payload.regimeCapacityFailure);
  if (capacityFailureLine !== null) lines.push(capacityFailureLine);
  if (payload.rowErrors.length > 0) {
    lines.push(`Row skips (non-fatal): ${payload.rowErrors.length}`);
    for (const re of payload.rowErrors.slice(0, 5)) {
      lines.push(`  • ${re}`);
    }
    if (payload.rowErrors.length > 5) {
      lines.push(`  • …and ${payload.rowErrors.length - 5} more`);
    }
  }
  return lines;
}

async function emitTelegramDigest(payload: DigestPayload): Promise<void> {
  const lines = buildDigestLines(payload);
  if (lines !== null) await postTelegram(lines.join('\n'));
}

// ============================================================================
// LEARNING JSONL APPEND — PRD §7.3 step 6
// ============================================================================

function appendLearning(summary: RefreshSummary): void {
  const home = process.env.HOME ?? '/Users/jdrolls';
  const path = `${home}/.pai/MEMORY/LEARNING/forward_test/forward_test_learnings.jsonl`;
  try {
    mkdirSync(dirname(path), { recursive: true });
    const record = {
      ts: summary.finishedAt,
      command: summary.command,
      dry_run: summary.dryRun,
      counts: {
        updates: summary.updates.length,
        retirements: summary.retirements.length,
        enrollments: summary.enrollments.length,
        rotations: summary.rotations.length,
        graduations: summary.graduations.length,
        promotions: summary.promotions.length,
        errors: summary.errors.length,
        // #375/#1099: a guard refusal no longer lands in errors[], so the durable
        // learning surface must carry it explicitly — otherwise a night the blast-radius
        // guard refused reads as `errors: 0` and looks clean in the JSONL history.
        guardRefusals: summary.guardRefusals.length,
        rowErrors: summary.rowErrors.length,
        bypass: summary.bypassCount,
      },
      retirements: summary.retirements,
      graduations: summary.graduations,
      promotions: summary.promotions,
      enrollments: summary.enrollments,
      rotations: summary.rotations,
      errors: summary.errors,
      guardRefusals: summary.guardRefusals,
      rowErrors: summary.rowErrors,
      // Issue #558 Phase 2 (SFH re-review blocker): the coverage section — incl. the
      // demand queue — gets a DURABLE surface even on digest-silent nights.
      coverage: summary.coverage ?? null,
      reserved_slices: summary.reservedSlices,
      regime_capacity_failure: summary.regimeCapacityFailure ?? null,
    };
    appendFileSync(path, JSON.stringify(record) + '\n');
  } catch (e) {
    process.stderr.write(`refresh_bench: learning JSONL append failed: ${(e as Error).message}\n`);
  }
}

// ============================================================================
// CONFIG / BENCH READS
// ============================================================================

async function loadConfig(sql: Sql, firmFilter: string | null): Promise<ConfigRow[]> {
  if (firmFilter) {
    return await sql<ConfigRow[]>`
      SELECT firm, target_bench_size, target_pa_slots, target_eval_slots, enabled, notes
      FROM forward_test_config
      WHERE firm = ${firmFilter}
    `;
  }
  return await sql<ConfigRow[]>`
    SELECT firm, target_bench_size, target_pa_slots, target_eval_slots, enabled, notes
    FROM forward_test_config
    WHERE enabled = true
    ORDER BY firm
  `;
}

async function loadActiveBenchRows(sql: Sql, firmFilter: string | null): Promise<BenchRow[]> {
  if (firmFilter) {
    return await sql<BenchRow[]>`
      SELECT * FROM forward_test_bench
      WHERE status IN ('testing','graduated')
        AND firm = ${firmFilter}
      ORDER BY firm, enrolled_at
    `;
  }
  return await sql<BenchRow[]>`
    SELECT * FROM forward_test_bench
    WHERE status IN ('testing','graduated')
    ORDER BY firm, enrolled_at
  `;
}

/**
 * Issue #1431 — a prop-firm account is "held" (we own capacity at that firm right now)
 * unless it has reached a terminal state. Expressed as the TERMINAL set, and the SQL
 * uses `NOT IN (terminal)` rather than an allowlist of held statuses: prop_farm_accounts
 * carries an 8-value closed-set CHECK, and a status literal added later must default to
 * HELD (loud) rather than silently vanishing from the guard.
 */
export const TERMINAL_ACCOUNT_STATUSES = ['blown', 'closed'] as const;

/**
 * Issue #1441 — a firm whose bench has NEVER been seeded legitimately sits at zero active
 * bench rows for a short while after its config is enabled, so it gets a grace window keyed
 * off how long we have actually held capacity there. A DECAYED firm (it had bench rows and
 * they all retired) gets NO grace: nothing will refill it unattended, because enrollFirm's
 * first-run guard returns unless --first-run --confirm is passed and the nightly wrapper
 * never passes it.
 */
export const NEVER_SEEDED_GRACE_HOURS = 48;

export interface FirmCoverageRow {
  firm: string;
  configured: boolean;
  enabled: boolean;
  target_bench_size: number;
  held_accounts: number;
  active_bench_rows: number;
  /** Every forward_test_bench row for the firm, ANY status — proof the firm was ever seeded. */
  ever_bench_rows: number;
  /** Age in hours of the OLDEST non-terminal prop_farm_accounts row; null when no held rows
   *  (or the row carries no created_at). Computed IN SQL against `now() AT TIME ZONE 'UTC'`
   *  because created_at is a naive-UTC `timestamp without time zone` and postgres.js would
   *  otherwise parse it into a Date using the CLIENT's local timezone. */
  held_account_age_hours: number | null;
}

export type FirmCoverageVerdict =
  | 'ok'
  | 'uncovered_held'
  | 'bench_decayed'
  | 'never_seeded'
  | 'idle';

export function classifyFirmCoverage(row: FirmCoverageRow): FirmCoverageVerdict {
  if (row.held_accounts <= 0) return 'idle';
  if (!row.configured || !row.enabled || row.target_bench_size <= 0) return 'uncovered_held';
  if (row.active_bench_rows > 0) return 'ok';
  return row.ever_bench_rows > 0 ? 'bench_decayed' : 'never_seeded';
}

export function formatUncoveredHeldReason(row: FirmCoverageRow): string {
  if (!row.configured) return 'no forward_test_config row';
  if (!row.enabled) return 'forward_test_config.enabled = false';
  return 'target_bench_size = 0';
}

export function uncoveredHeldFirms(rows: readonly FirmCoverageRow[]): FirmCoverageRow[] {
  return rows
    .filter((row) => classifyFirmCoverage(row) === 'uncovered_held')
    .sort((a, b) => a.firm.localeCompare(b.firm));
}

/**
 * A never-seeded firm is an offender only once we have held capacity there longer than the
 * grace window. A NULL age cannot be aged, so it counts as OLD (loud) — same "unknown defaults
 * to loud" rule #1431 used for the held-status set.
 */
export function isNeverSeededOffender(
  row: FirmCoverageRow,
  graceHours: number = NEVER_SEEDED_GRACE_HOURS,
): boolean {
  return row.held_account_age_hours === null || row.held_account_age_hours >= graceHours;
}

/** Every firm whose coverage gap must page: uncovered_held, bench_decayed, and grace-expired
 *  never_seeded. Sorted by firm. */
export function benchCoverageOffenders(
  rows: readonly FirmCoverageRow[],
  graceHours: number = NEVER_SEEDED_GRACE_HOURS,
): FirmCoverageRow[] {
  return rows
    .filter((row) => {
      const verdict = classifyFirmCoverage(row);
      return verdict === 'uncovered_held'
        || verdict === 'bench_decayed'
        || (verdict === 'never_seeded' && isNeverSeededOffender(row, graceHours));
    })
    .sort((a, b) => a.firm.localeCompare(b.firm));
}

/** One loud line per offender, keyed off its verdict. Throws on a non-offending verdict —
 *  it is a programming error to format a clean firm as a gap. */
export function formatCoverageGapMessage(
  row: FirmCoverageRow,
  graceHours: number = NEVER_SEEDED_GRACE_HOURS,
): string {
  const verdict = classifyFirmCoverage(row);
  if (verdict === 'uncovered_held') {
    return `🚨 UNCOVERED HELD FIRM — ${row.firm}: ${row.held_accounts} non-terminal prop_farm_accounts row(s) but ${formatUncoveredHeldReason(row)}; forward-test bench coverage is ZERO for this firm (enroll is a silent no-op). Fix: set forward_test_config.enabled = TRUE with non-zero target_bench_size/target_pa_slots/target_eval_slots for '${row.firm}'.`;
  }
  if (verdict === 'bench_decayed') {
    return `🚨 BENCH DECAYED TO ZERO — ${row.firm}: ${row.held_accounts} non-terminal prop_farm_accounts row(s) and forward_test_config enabled (target_bench_size=${row.target_bench_size}), but ZERO active forward_test_bench rows (${row.ever_bench_rows} retired/failed row(s) on record). The nightly path will NOT refill it: enrollFirm's first-run guard returns unless --first-run --confirm is passed. Fix: bun scripts/refresh_bench.ts enroll --firm ${row.firm} --first-run --confirm.`;
  }
  if (verdict === 'never_seeded' && isNeverSeededOffender(row, graceHours)) {
    const age = row.held_account_age_hours === null ? 'an unknown duration' : `${Math.floor(row.held_account_age_hours)}h`;
    return `🚨 FIRM NEVER SEEDED — ${row.firm}: held capacity for ${age} with ZERO forward_test_bench rows EVER (grace ${graceHours}h elapsed). Fix: bun scripts/refresh_bench.ts enroll --firm ${row.firm} --first-run --confirm.`;
  }
  throw new Error(`Cannot format coverage gap for non-offending firm ${row.firm} (${verdict})`);
}

/**
 * Issue #1431 — read the complete firm coverage fleet. A full join retains firms
 * that have purchased/held capacity but no forward_test_config row, which is the
 * most dangerous configuration gap.
 */
export async function loadFirmCoverage(sql: Sql, firmFilter: string | null): Promise<FirmCoverageRow[]> {
  return sql<FirmCoverageRow[]>`
    WITH held AS (
      SELECT pfa.firm,
             COUNT(*)::int AS held_accounts,
             -- created_at is naive UTC; compare against a naive-UTC now() so the answer does
             -- not depend on the server's or the client's timezone (#1441).
             EXTRACT(EPOCH FROM ((now() AT TIME ZONE 'UTC') - MIN(pfa.created_at)))::float8 / 3600.0
               AS held_account_age_hours
      FROM prop_farm_accounts pfa
      -- postgres.js serializes a PLAIN JS array into a real text[] parameter. sql.array()
      -- here binds the literal string "blown,closed" instead, and postgres rejects it at
      -- RUNTIME with "malformed array literal" (issue #1431 — DB-free unit tests are blind
      -- to it; the integration harness is what caught it).
      WHERE COALESCE(pfa.status, '') <> ALL(${[...TERMINAL_ACCOUNT_STATUSES]}::text[])
      GROUP BY pfa.firm
    ),
    bench AS (
      SELECT firm,
             (COUNT(*) FILTER (WHERE status IN ('testing','graduated')))::int AS active_bench_rows,
             COUNT(*)::int AS ever_bench_rows
      FROM forward_test_bench
      GROUP BY firm
    )
    SELECT COALESCE(cfg.firm, held.firm) AS firm,
           (cfg.firm IS NOT NULL) AS configured,
           COALESCE(cfg.enabled, false) AS enabled,
           COALESCE(cfg.target_bench_size, 0)::int AS target_bench_size,
           COALESCE(held.held_accounts, 0)::int AS held_accounts,
           COALESCE(bench.active_bench_rows, 0)::int AS active_bench_rows,
           COALESCE(bench.ever_bench_rows, 0)::int AS ever_bench_rows,
           held.held_account_age_hours AS held_account_age_hours
    FROM forward_test_config cfg
    FULL OUTER JOIN held ON held.firm = cfg.firm
    LEFT JOIN bench ON bench.firm = COALESCE(cfg.firm, held.firm)
    WHERE ${firmFilter === null ? sql`true` : sql`COALESCE(cfg.firm, held.firm) = ${firmFilter}`}
    ORDER BY 1
  `;
}

/**
 * Issue #1431/#1441 — refuse to be silent when a firm holds live prop-firm capacity but has
 * no forward-test bench coverage. Returns the offending rows (empty = clean),
 * writes one loud stderr line per offender, and (when there is at least one) emits a
 * WARNING-severity Telegram alert.
 */
export async function assertHeldFirmsHaveBenchCoverage(
  sql: Sql,
  opts: CliOptions,
  summary: RefreshSummary | null,
  rows?: readonly FirmCoverageRow[],
): Promise<FirmCoverageRow[]> {
  const offenders = benchCoverageOffenders(rows ?? await loadFirmCoverage(sql, opts.firm));
  const messages = offenders.map((row) => {
    // Stored WITHOUT the `refresh_bench: ` prefix — the summary consumers re-prefix it as
    // `refresh_bench: coverage-gap: …`, and carrying the prefix here double-stamped the line.
    const message = formatCoverageGapMessage(row);
    process.stderr.write(`refresh_bench: ${message}\n`);
    return message;
  });
  if (summary !== null) summary.coverageGaps.push(...messages);
  if (offenders.length > 0) {
    const html = offenders
      .map((row) => {
        const verdict = classifyFirmCoverage(row);
        const reason = verdict === 'uncovered_held'
          ? formatUncoveredHeldReason(row)
          : verdict === 'bench_decayed'
            ? `bench decayed to zero (${row.ever_bench_rows} retired row(s))`
            : 'never seeded';
        return `• <b>${row.firm}</b> [${verdict}]: ${row.held_accounts} held account(s); ${reason}`;
      })
      .join('\n');
    try {
      await emitTelegramWarning(html);
    } catch (error) {
      process.stderr.write(`refresh_bench: coverage Telegram warning failed: ${(error as Error).message}\n`);
    }
  }
  return offenders;
}

async function countBypassesLast7Days(sql: Sql): Promise<number> {
  const rows = await sql<{ n: number }[]>`
    SELECT COUNT(*)::int AS n FROM bench_bypass_log
    WHERE bypassed_at >= now() - INTERVAL '7 days'
  `;
  return rows[0]?.n ?? 0;
}

// ============================================================================
// STEP 1: UPDATE — recompute sim observations + forward scores
// ============================================================================

async function runUpdate(sql: Sql, opts: CliOptions, summary: RefreshSummary): Promise<void> {
  const rows = await loadActiveBenchRows(sql, opts.firm);
  for (const row of rows) {
    try {
      // Defer if master not flat. We can still read fills, but we want a quiescent
      // read for score stability — and the LEARN step expects deltas, not jitter.
      const flat = await assertFlatMaster(sql, row.sim_account_id);
      if (flat.deferred) {
        // Benign skip (master not flat) — non-fatal, must not fail the cron.
        summary.rowErrors.push(`update deferred bench_row=${row.id}: ${flat.reason}`);
        continue;
      }

      const obs = await observeSim(sql, row);
      const score = computeForwardScore({
        simExpectancyPerTrade: obs.sim_expectancy_per_trade,
        backtestExpectancyPerTrade: row.backtest_expectancy_per_trade,
        quarantineEvents: row.quarantine_events,
        dllBreaches: row.dll_breaches,
        simSessionCount: obs.sim_session_count,
      });

      if (score.forwardScore === null && row.backtest_expectancy_per_trade > 0 && obs.sim_trade_count > 0) {
        // Shouldn't be reachable; computeForwardScore returns null only when bt <= 0 or sim is null.
        await emitTelegramAlert(`computeForwardScore returned null with positive sim trade count. bench_row=${row.id}`);
      }

      const delta: UpdateDelta = {
        bench_row_id: row.id,
        forward_score_pa: score.forwardScore,
        forward_score_eval: score.forwardScore,
        sim_trade_count: obs.sim_trade_count,
        sim_session_count: obs.sim_session_count,
        sim_eligible_session_count: obs.sim_eligible_session_count,
      };
      summary.updates.push(delta);

      if (opts.dryRun) {
        emitDrySql(opts, 'UPDATE forward_test_bench (allowlist columns only)', {
          bench_row_id: row.id,
          patch: delta,
          allowedColumns: UPDATE_ALLOWED_COLUMNS,
        });
        continue;
      }

      // Snapshot immutability — UPDATE only the allowlist columns. NEVER touch
      // backtest_expectancy_per_trade, backtest_*_at_enrollment, backtest_training_end_date,
      // expected_weekly_trades, enrolled_at, winner_id, firm, sim_account_id.
      await sql`
        UPDATE forward_test_bench
        SET
          forward_score_pa = ${delta.forward_score_pa},
          forward_score_eval = ${delta.forward_score_eval},
          sim_trade_count = ${delta.sim_trade_count},
          sim_session_count = ${delta.sim_session_count},
          sim_eligible_session_count = ${delta.sim_eligible_session_count},
          last_fill_at = ${obs.last_fill_at}
        WHERE id = ${row.id}
      `;
    } catch (e) {
      // One bad row must NOT abort the whole refresh (e.g. a residual overflow or
      // transient DB error). Log + skip; guard trips still route to fatal `errors`.
      pushRowError(summary, `update bench_row=${row.id}`, e);
    }
  }
}

interface SimObservation {
  sim_trade_count: number;
  sim_total_pnl: number;
  sim_expectancy_per_trade: number | null;
  sim_session_count: number;
  sim_eligible_session_count: number;
  last_fill_at: Date | null;
}

/**
 * observeSim — compute trade count / total P&L / expectancy / session eligibility for one
 * bench row.
 *
 *  - Trades are CLOSED `live_positions` rows (`closed_at IS NOT NULL`). `realized_pnl` is
 *    already computed by `ralph-live`'s exit-handling logic — single source of truth.
 *  - Session-eligibility is queried from the `session_events` table (issue #262 ships the
 *    per-market-open writer in `engine/src/live/executor.py::_write_session_events`). If
 *    the table is empty for this bench's enrollment window (older row enrolled before
 *    the writer landed, OR the engine has not yet crossed a day-boundary since v5.2.1
 *    deployed), the fallback path uses the legacy `nt_executions` distinct-dates
 *    approximation so the gate still resolves to a defined value.
 *
 * Architecture (post issue #262):
 *
 *   PRIMARY  : COUNT(*) FROM session_events JOIN live_strategies role='bench'
 *              filtered by (sim_account_id, session_date >= enrolled_at).
 *              True eligibility — engine writes one row per enabled bench
 *              strategy at every market-open day-boundary, signal or no signal.
 *
 *   FALLBACK : COUNT(DISTINCT DATE(nt_executions.nt_time)) — the legacy
 *              approximation. Fires only when session_events count is 0. Marked
 *              for removal once the writer has produced data covering every
 *              active bench row's enrollment window (tracked via
 *              `using_session_events_fallback` log line below).
 *
 * Cato hardening preserved:
 *   #1 — `nt_executions.account` is TEXT and joins to `sim_accounts.tradovate_account_id`,
 *        NOT directly to `sim_accounts.id`.
 *   #2 — `nt_executions.nt_time` is TIMESTAMPTZ (was previously mis-cited as
 *        `received_at`/`execution_time` — both phantom or wrong-column).
 *
 * Anti-phantom: this function used to reference `nt_executions.realized_pnl`,
 * `nt_executions.execution_time`, and the `signal_events` table — none exist in dora
 * schema. Issue #259 documents the 4 phantoms; this rewrite closes Phantom 2 + Phantom 6.
 *
 * Anti-phantom (issue #262): `session_events.session_date` and
 * `session_events.live_strategy_id` were verified via a schema-conformance probe
 * before this rewrite landed. See `engine/migrations/v5.2.1_session_events.sql`.
 */
async function observeSim(sql: Sql, row: BenchRow): Promise<SimObservation> {
  const rows = await sql<{
    sim_trade_count: number;
    sim_total_pnl: string | number | null;
    sim_expectancy_per_trade: string | number | null;
    sim_session_count: number;
    sim_eligible_session_count_primary: number;
    sim_eligible_session_count_fallback: number;
    last_fill_at: Date | null;
  }[]>`
    WITH bench_fills AS (
      SELECT lp.realized_pnl,
             lp.closed_at,
             DATE(lp.closed_at) AS trade_date
      FROM live_positions lp
      JOIN live_strategies ls ON lp.live_strategy_id = ls.id
      WHERE ls.sim_account_id = ${row.sim_account_id}
        AND ls.role = 'bench'
        AND lp.closed_at IS NOT NULL
        AND lp.closed_at >= ${row.enrolled_at}
    ),
    -- PRIMARY: rows the engine wrote at each market-open day-boundary.
    -- Counts distinct session_date for THIS bench seat's live_strategy
    -- (filtered via sim_account_id + role='bench'). True eligibility
    -- regardless of whether a signal/fill occurred.
    primary_session_dates AS (
      SELECT DISTINCT se.session_date
      FROM session_events se
      JOIN live_strategies ls ON se.live_strategy_id = ls.id
      WHERE ls.sim_account_id = ${row.sim_account_id}
        AND ls.role = 'bench'
        AND se.session_date >= DATE(${row.enrolled_at})
    ),
    -- FALLBACK: nt_executions distinct-dates approximation. Used ONLY when
    -- primary returns 0 rows (writer hadn't fired during this enrollment
    -- window). Lives here as a single SQL pass so we never have to round-trip.
    fallback_session_dates AS (
      SELECT DISTINCT DATE(e.nt_time) AS session_date
      FROM nt_executions e
      JOIN sim_accounts sa ON sa.tradovate_account_id = e.account
      WHERE sa.id = ${row.sim_account_id}
        AND e.nt_time >= ${row.enrolled_at}
    )
    SELECT
      COUNT(*)::int                                                  AS sim_trade_count,
      COALESCE(SUM(realized_pnl), 0)::numeric                        AS sim_total_pnl,
      CASE WHEN COUNT(*) = 0 THEN NULL
           ELSE SUM(realized_pnl) / COUNT(*) END::numeric            AS sim_expectancy_per_trade,
      COUNT(DISTINCT trade_date)::int                                AS sim_session_count,
      (SELECT COUNT(*) FROM primary_session_dates)::int              AS sim_eligible_session_count_primary,
      (SELECT COUNT(*) FROM fallback_session_dates)::int             AS sim_eligible_session_count_fallback,
      MAX(closed_at)                                                 AS last_fill_at
    FROM bench_fills
  `;
  const r = rows[0] ?? {
    sim_trade_count: 0,
    sim_total_pnl: 0,
    sim_expectancy_per_trade: null,
    sim_session_count: 0,
    sim_eligible_session_count_primary: 0,
    sim_eligible_session_count_fallback: 0,
    last_fill_at: null,
  };

  // Primary path wins when session_events has any row for this bench's window.
  // Fallback only fires when primary is exactly zero — protects bench rows
  // enrolled before v5.2.1 deployed.
  const usedPrimary = r.sim_eligible_session_count_primary > 0;
  const sim_eligible_session_count = usedPrimary
    ? r.sim_eligible_session_count_primary
    : r.sim_eligible_session_count_fallback;

  if (!usedPrimary && r.sim_eligible_session_count_fallback > 0) {
    // Loud-but-not-fatal: a bench row is still on the legacy approximation.
    // Will quiet down once the writer has produced rows covering the row's
    // enrollment window.
    console.warn(
      `[observeSim] using_session_events_fallback bench_row=${row.id} sim_account_id=${row.sim_account_id} fallback_sessions=${r.sim_eligible_session_count_fallback}`,
    );
  }

  return {
    sim_trade_count: r.sim_trade_count,
    sim_total_pnl: Number(r.sim_total_pnl ?? 0),
    sim_expectancy_per_trade: r.sim_expectancy_per_trade === null ? null : Number(r.sim_expectancy_per_trade),
    sim_session_count: r.sim_session_count,
    sim_eligible_session_count,
    last_fill_at: r.last_fill_at,
  };
}

// ============================================================================
// STEP 2: RETIRE — predicates from PRD §9
// Cato hardening #4: every retire transition sets status AND retire_reason in
// the SAME UPDATE statement. The CHECK constraint bench_terminal_has_reason
// rejects two-statement transitions.
// ============================================================================

async function runRetire(sql: Sql, opts: CliOptions, summary: RefreshSummary): Promise<void> {
  // #1216 — retire graduated-and-gone-live rows FIRST, before the decay/timeout predicates.
  // A row promoted to role='live' in a prior cycle's STEP 6 loses benchSeatVerified (which keys
  // on a role='bench' seat), so `NOT benchSeatVerified` in predicateRetireDecay/Timeout would
  // otherwise let those predicates retire it under 'decay'/'timeout' before this producer runs.
  // Running first stamps the correct 'allocator_release_certified' reason. (Within a cycle RETIRE
  // precedes PROMOTE, so a row promoted THIS cycle is caught at the start of the NEXT cycle's
  // RETIRE — never preempted, since no retire predicate runs after STEP 6.)
  await retireGraduatedPromoted(sql, opts, summary);
  await retirePredicate(sql, opts, summary, 'edge_rejected_post_verify', predicateRetireEdgeRejectedPostVerify);
  await retirePredicate(sql, opts, summary, 'decay',          predicateRetireDecay);
  await retirePredicate(sql, opts, summary, 'timeout',        predicateRetireTimeout);
  await retirePredicate(sql, opts, summary, 'quarantine',     predicateFailQuarantine);
  await retirePredicate(sql, opts, summary, 'rule_violation', predicateFailDllBreach);
  // #1223 — retire-to-target drain runs LAST so natural attrition (decay/timeout/
  // quarantine/DLL) this cycle counts toward the target before capacity is enforced.
  await retireOverCapacity(sql, opts, summary);
}

type RetirePredicateRow = {
  bench_row_id: number;
  sim_account_id: number;
  winner_id: string;
  was_graduated: boolean;
};

type RetirePredicateFn = (sql: Sql, opts: CliOptions) => Promise<RetirePredicateRow[]>;

async function retirePredicate(
  sql: Sql,
  opts: CliOptions,
  summary: RefreshSummary,
  reason: RetireReason,
  fn: RetirePredicateFn
): Promise<void> {
  try {
    if (opts.dryRun) {
      emitDrySql(opts, `RETIRE predicate=${reason}`, { firm: opts.firm });
      return;
    }
    // Atomicity (silent-failure F2): the ftb retire UPDATE and the companion
    // live_strategies stand-down commit or roll back TOGETHER. Without the txn, a
    // threshold/SQL error AFTER the retire committed leaves non-replayable retired
    // ftb rows whose ls seats stay enabled (zombies trading) — the exact #558 class.
    const { rows, disabled } = await sql.begin(async (tx) => {
      const retiredRows = await fn(tx as unknown as Sql, opts);
      const disableResult = retiredRows.length > 0
        ? await disableBenchLiveStrategyPairs(tx as unknown as Sql, retiredRows.map((r) => ({
            winner_id: r.winner_id,
            sim_account_id: r.sim_account_id,
          })), opts)
        : { disabled: 0, disabledPairs: [], skipped: [] } satisfies BenchPairDisableResult;
      return { rows: retiredRows, disabled: disableResult };
    });
    for (const r of rows as RetirePredicateRow[]) {
      summary.retirements.push({ bench_row_id: r.bench_row_id, reason, was_graduated: r.was_graduated });
    }
    for (const skip of disabled.skipped) {
      summary.rowErrors.push(`retire(${reason}) disable skipped winner=${skip.winner_id} seat=${skip.sim_account_id}: ${skip.reason}`);
    }
  } catch (e) {
    pushRowError(summary, `retire(${reason})`, e);
  }
}

// Shared race-protection clause for every retire/graduate UPDATE — never mutate
// a row whose bench master has an open bench position. Inline this snippet verbatim
// in each predicate's WHERE clause (postgres.js tagged-template doesn't compose cleanly):
//
//   AND NOT EXISTS (
//     SELECT 1 FROM live_positions lp
//     JOIN live_strategies ls ON lp.live_strategy_id = ls.id
//     WHERE ls.sim_account_id = forward_test_bench.sim_account_id
//       AND ls.role = 'bench'
//       AND lp.closed_at IS NULL
//   )
//
// Schema-reality (2026-05-15, issue #259 R1 close-out):
//  - open-position check is `closed_at IS NULL`, NOT the phantom `is_flat = false`.
//  - `ls.role = 'bench'` narrows the filter to bench strategies post-v5.2.0c. Bench
//    operations on a sim_account are protected against concurrent bench fills;
//    cross-role contamination (which shouldn't exist by construction) is caught by
//    the separate `assertNotLiveOnRealAccount` check at enroll-time.
// Code IS canonical; PRD §9 reconciled in this commit too.

// #798 — shared correlated predicate fragment: "the bench seat's CURRENT winner has a LIVE
// execution_verify verdict of execution_verified". Graduation uses `AND ${benchSeatVerified(sql)}`;
// every pre-graduate eviction guard uses `AND NOT ${benchSeatVerified(sql)}`.
//
// MUST be scoped by winner_id AND is_enabled, NOT just sim_account_id (Engineer CRITICAL + Forge HIGH
// on PR #799, prod-confirmed): live_strategies is UNIQUE on (winner_id, sim_account_id) and bench seats
// are REUSED — disable keeps execution_status, and execution_verify writes the verdict per ls.id and
// never clears it. A prior winner A's disabled-but-still-execution_verified row on a reused sim_account_id
// would otherwise (a) let a freshly-enrolled winner B GRADUATE on A's stale cross-winner verdict with no
// fidelity verdict of its own, and (b) falsely PROTECT B from every eviction guard. Scoping to the seat's
// CURRENT enabled winner reads only THIS winner's live verdict. Correlates to the outer `forward_test_bench`
// (every call site is an UPDATE/SELECT on forward_test_bench, unaliased).
function benchSeatVerified(sql: Sql) {
  return sql`EXISTS (
        SELECT 1 FROM live_strategies ls
         WHERE ls.sim_account_id = forward_test_bench.sim_account_id
           AND ls.role = 'bench'
           AND ls.winner_id = forward_test_bench.winner_id
           AND ls.is_enabled = true
           AND ls.execution_status = 'execution_verified'
      )`;
}

// #987 — "the bench seat's CURRENT winner is actively ACCRUING matched-trade evidence toward the
// execution_verify floor and is on pace to reach it soon." Used ONLY by the rotation eviction paths as
// `AND NOT (${benchSeatAccruing(sql)} ...)`. Same winner_id+is_enabled scoping as benchSeatVerified (#799
// lesson: seats are reused; read only THIS enabled winner's row). GUARDS baked in: execution_status must be
// actively-accruing ('pending'/'verifying') — this positively EXCLUDES exec_failed, quarantined,
// execution_verified, grandfathered, test; t0_count=0 excludes quarantine signal. On-pace = current accrual
// rate (matched/days_since_enrolled) extrapolated over HORIZON_DAYS reaches TARGET_MATCHED. enrolled_at is the
// outer forward_test_bench column (present; used elsewhere in ORDER BY). GREATEST(1, days) avoids div-by-zero.
export function benchSeatAccruing(sql: Sql) {
  return sql`EXISTS (
        SELECT 1 FROM live_strategies ls
         WHERE ls.sim_account_id = forward_test_bench.sim_account_id
           AND ls.role = 'bench'
           AND ls.winner_id = forward_test_bench.winner_id
           AND ls.is_enabled = true
           AND ls.execution_status IN ('pending','verifying')
           AND COALESCE(ls.t0_count, 0) = 0
           AND COALESCE(ls.matched_trades, 0) >= ${ROTATE_ACCRUE_MIN_MATCHED}
           AND (COALESCE(ls.matched_trades, 0)::numeric
                 * (1 + ${ROTATE_ACCRUE_HORIZON_DAYS}::numeric
                        / GREATEST(1, (CURRENT_DATE - forward_test_bench.enrolled_at::date)))
               >= ${ROTATE_ACCRUE_TARGET_MATCHED}
             OR (
               -- Preserve a slower, viable final contributor without a manual pin.
               -- Never extend protection to failed fidelity or rejected/degraded edge.
               COALESCE(ls.matched_trades, 0)::numeric * ${VERIFICATION_EVIDENCE_DAYS}::numeric
                 / GREATEST(1, (CURRENT_DATE - forward_test_bench.enrolled_at::date))
                   >= ${ROTATE_ACCRUE_TARGET_MATCHED}
               AND EXISTS (
                 SELECT 1 FROM winners w
                 JOIN archetype_verdicts av ON av.archetype_key = ls.archetype_key
                 JOIN archetype_catalog_targets target ON target.archetype_key = av.archetype_key
                   AND target.key_schema_version = av.key_schema_version
                   AND target.execution_fingerprint = av.execution_fingerprint
                   AND target.fingerprint_schema_version = av.fingerprint_schema_version
                   AND target.strategy_type_id = w.strategy_type_id
                   AND target.instrument_id = w.instrument_id
                 JOIN archetype_catalog_snapshots snapshot ON snapshot.id = target.snapshot_id
                   AND snapshot.is_current = true
                  WHERE w.id = ls.winner_id AND w.edge_status = 'edge_validated'
                    AND w.assignment_eligible = true
                    AND av.status <> 'archetype_verified'
                    AND av.verified_seats >= ${ARCHETYPE_MIN_DISTINCT_SEATS - 1}
                    AND av.pooled_matched >= ${ARCHETYPE_MIN_MATCHED}
                    AND av.pooled_regimes >= ${ARCHETYPE_MIN_REGIMES}
                    AND av.every_contributor_t0_zero = true
               )
             ))
      )`;
}

export async function predicateRetireEdgeRejectedPostVerify(sql: Sql, opts: CliOptions): Promise<RetirePredicateRow[]> {
  // Issue #870/#1430 — winner edge status is the authority for this cleanup. Every active,
  // unpinned row whose CURRENT winner is rejected is otherwise eligible regardless of execution
  // verification: disabled/missing paired bench strategies need no mutation and drain immediately.
  // Enabled, non-pinned paired strategies are drained in deterministic batches capped at
  // MASS_DISABLE_THRESHOLD, so retirePredicate's paired-disable flow remains below its independent
  // blast-radius guard. An enabled verification-pinned pair is deliberately not selected: it must
  // never leave an active enabled strategy after its bench row retires. Leave execution evidence
  // latched; it has no authority over this winner-edge cleanup.
  //
  // #1473 — the rejected vocabulary is now TWO literals: 'edge_rejected' (appealable once) and
  // 'edge_rejected_final' (terminal, appeal spent and upheld at the stricter bar). Matching only
  // the first would have silently exempted the MOST definitively rejected winners from the very
  // cleanup #870 exists for — a zombie seat created by a fix, not by decay. Both belong here.
  return sql<RetirePredicateRow[]>`
    WITH eligible AS (
      SELECT b.id AS bench_row_id,
             EXISTS (
               SELECT 1 FROM live_strategies ls
                WHERE ls.winner_id = b.winner_id
                  AND ls.sim_account_id = b.sim_account_id
                  AND ls.role = 'bench'
                  AND ls.is_enabled = true
             ) AS has_enabled_pair,
             EXISTS (
               SELECT 1 FROM live_strategies ls
                WHERE ls.winner_id = b.winner_id
                  AND ls.sim_account_id = b.sim_account_id
                  AND ls.role = 'bench'
                  AND ls.is_enabled = true
                  AND ls.verification_pin = false
             ) AS has_disableable_pair
        FROM forward_test_bench b
        JOIN winners w ON w.id = b.winner_id
       WHERE b.status IN ('testing', 'graduated')
         AND b.verification_pin = false
         AND w.edge_status IN ('edge_rejected', 'edge_rejected_final')
         AND NOT EXISTS (
               SELECT 1 FROM live_positions lp
                 JOIN live_strategies ls ON lp.live_strategy_id = ls.id
                WHERE ls.sim_account_id = b.sim_account_id
                  AND ls.role = 'bench'
                  AND lp.closed_at IS NULL
             )
         ${opts.firm ? sql`AND b.firm = ${opts.firm}` : sql``}
    ), selected AS (
      -- Disabled/missing exact pairs are already safe: retire every eligible dark row.
      SELECT bench_row_id
        FROM eligible
       WHERE has_enabled_pair = false
      UNION ALL
      -- Enabled pairs require an is_enabled mutation, so bound this independent drain.
      (
        SELECT bench_row_id
          FROM eligible
         WHERE has_enabled_pair = true
           AND has_disableable_pair = true
         ORDER BY bench_row_id ASC
         LIMIT ${MASS_DISABLE_THRESHOLD}
      )
    )
    UPDATE forward_test_bench
       SET status = 'retired',
           retired_at = now(),
           retire_reason = 'edge_rejected_post_verify'
     WHERE id IN (SELECT bench_row_id FROM selected)
     RETURNING id AS bench_row_id,
               sim_account_id,
               winner_id,
               (graduated_pa_at IS NOT NULL OR graduated_eval_at IS NOT NULL) AS was_graduated
  `;
}

export async function predicateRetireDecay(sql: Sql, opts: CliOptions): Promise<RetirePredicateRow[]> {
  // PRD §9 RETIRE_DECAY. testing/graduated row whose forward score has collapsed below 0.40
  // on either phase, with enough trades and enough time to be a real signal (not noise).
  // Race-protection clause inlined verbatim per L916-925; opts.firm filter parameterized per L1314.
  return sql<RetirePredicateRow[]>`
    UPDATE forward_test_bench
       SET status = 'retired',
           retired_at = now(),
           retire_reason = 'decay'
     WHERE status IN ('testing', 'graduated')
       -- Verification-pinned rows are operator-managed and inert to daily retire predicates.
       AND verification_pin = false
       AND (forward_score_pa IS NOT NULL OR forward_score_eval IS NOT NULL)
       AND (forward_score_pa < 0.40 OR forward_score_eval < 0.40)
       AND sim_trade_count >= 15
       AND (CURRENT_DATE - enrolled_at::date) >= 7
       -- #798 AC#4: forward_score is PERFORMANCE — the backtest owns it, and graduation is now keyed
       -- to execution fidelity, not forward_score. RETIRE_DECAY runs BEFORE GRADUATE in the cycle
       -- order (UPDATE→RETIRE→ENROLL→ROTATE→GRADUATE), so an execution_verified seat with a low/negative
       -- forward_score (observed live: 2 of 4 verified seats) would be decay-evicted before it graduates.
       -- Exclude execution_verified seats from performance-decay eviction; quarantine/DLL fail-paths are
       -- fidelity/rule failures and are intentionally NOT guarded (a quarantined seat must still fail).
       AND NOT ${benchSeatVerified(sql)}
       AND NOT EXISTS (
             SELECT 1 FROM live_positions lp
               JOIN live_strategies ls ON lp.live_strategy_id = ls.id
              WHERE ls.sim_account_id = forward_test_bench.sim_account_id
                AND ls.role = 'bench'
                AND lp.closed_at IS NULL
           )
       ${opts.firm ? sql`AND firm = ${opts.firm}` : sql``}
     RETURNING id AS bench_row_id,
               sim_account_id,
               winner_id,
               (graduated_pa_at IS NOT NULL OR graduated_eval_at IS NOT NULL) AS was_graduated
  `;
}

async function predicateRetireTimeout(sql: Sql, opts: CliOptions): Promise<RetirePredicateRow[]> {
  // PRD §9 RETIRE_TIMEOUT — verbatim. Testing rows that have aged past 60 days without graduating.
  // Note: PRD §9 has NO sim_trade_count condition here (the inline scaffold comment was wrong);
  // testing-only by spec, so was_graduated is structurally always false.
  return sql<RetirePredicateRow[]>`
    UPDATE forward_test_bench
       SET status = 'retired',
           retired_at = now(),
           retire_reason = 'timeout'
     WHERE status = 'testing'
       -- Verification-pinned rows are operator-managed and inert to daily retire predicates.
       AND verification_pin = false
       AND (CURRENT_DATE - enrolled_at::date) > 60
       -- #798 AC#4: the #798 guards remove decay/rotate eviction pressure from execution_verified seats,
       -- so a verified seat that crosses 60d (e.g. transiently failing the kept session-coverage clause)
       -- could be timeout-retired before it graduates — re-creating the exact aged-backlog hazard #798
       -- targets (RETIRE runs before GRADUATE). Exclude execution_verified seats from timeout too.
       AND NOT ${benchSeatVerified(sql)}
       AND NOT EXISTS (
             SELECT 1 FROM live_positions lp
               JOIN live_strategies ls ON lp.live_strategy_id = ls.id
              WHERE ls.sim_account_id = forward_test_bench.sim_account_id
                AND ls.role = 'bench'
                AND lp.closed_at IS NULL
           )
       ${opts.firm ? sql`AND firm = ${opts.firm}` : sql``}
     RETURNING id AS bench_row_id,
               sim_account_id,
               winner_id,
               false AS was_graduated
  `;
}

export async function predicateFailQuarantine(sql: Sql, opts: CliOptions): Promise<RetirePredicateRow[]> {
  // PRD §9 FAIL_QUARANTINE — verbatim. A bench quarantine is terminal whether it
  // was recorded on the FTB row or on the matching disabled bench strategy. The
  // latter is the execution-verifier path: it quarantines and disables the seat,
  // but historically left its fully graduated FTB record active forever.
  return sql<RetirePredicateRow[]>`
    UPDATE forward_test_bench
       SET status = 'failed',
           retired_at = now(),
           retire_reason = 'quarantine'
     WHERE status IN ('testing', 'graduated')
       -- Verification-pinned rows are operator-managed and inert to daily retire predicates.
       AND verification_pin = false
       AND (
             quarantine_events > 0
             OR EXISTS (
               SELECT 1
                 FROM live_strategies ls
                WHERE ls.winner_id = forward_test_bench.winner_id
                  AND ls.sim_account_id = forward_test_bench.sim_account_id
                  AND ls.role = 'bench'
                  AND ls.is_enabled = false
                  AND ls.execution_status = 'quarantined'
             )
           )
       AND NOT EXISTS (
             SELECT 1 FROM live_positions lp
               JOIN live_strategies ls ON lp.live_strategy_id = ls.id
              WHERE ls.sim_account_id = forward_test_bench.sim_account_id
                AND ls.role = 'bench'
                AND lp.closed_at IS NULL
           )
       ${opts.firm ? sql`AND firm = ${opts.firm}` : sql``}
     RETURNING id AS bench_row_id,
               sim_account_id,
               winner_id,
               (graduated_pa_at IS NOT NULL OR graduated_eval_at IS NOT NULL) AS was_graduated
  `;
}

async function predicateFailDllBreach(sql: Sql, opts: CliOptions): Promise<RetirePredicateRow[]> {
  // PRD §9 FAIL_DLL_BREACH — verbatim. Any non-zero daily-loss-limit breach is a rule violation.
  return sql<RetirePredicateRow[]>`
    UPDATE forward_test_bench
       SET status = 'failed',
           retired_at = now(),
           retire_reason = 'rule_violation'
     WHERE status IN ('testing', 'graduated')
       -- Verification-pinned rows are operator-managed and inert to daily retire predicates.
       AND verification_pin = false
       AND dll_breaches > 0
       AND NOT EXISTS (
             SELECT 1 FROM live_positions lp
               JOIN live_strategies ls ON lp.live_strategy_id = ls.id
              WHERE ls.sim_account_id = forward_test_bench.sim_account_id
                AND ls.role = 'bench'
                AND lp.closed_at IS NULL
           )
       ${opts.firm ? sql`AND firm = ${opts.firm}` : sql``}
     RETURNING id AS bench_row_id,
               sim_account_id,
               winner_id,
               (graduated_pa_at IS NOT NULL OR graduated_eval_at IS NOT NULL) AS was_graduated
  `;
}

// ============================================================================
// STEP 2b: RETIRE-TO-TARGET DRAIN — issue #1223
// Enrollment tops up when active occupancy < target_bench_size but nothing ever
// drained when occupancy > target, so lowering the target stopped growth without
// shrinking the bench. This drain retires status='testing' rows lowest-evidence-first
// down to the effective per-firm target (enabled ? target_bench_size : 0), capped
// per run at MASS_DISABLE_THRESHOLD unless --wipe-bench. Occupancy counts
// testing+graduated — the same semantics enrollment uses — but only 'testing' rows
// are retired; graduated rows are owned by allocator-release reconciliation.
// ============================================================================

export interface DrainConfigRow { firm: string; target_bench_size: number; enabled: boolean; }
export interface DrainOccupancyRow { firm: string; active_total: number; }
export interface DrainCandidate {
  bench_row_id: number;
  firm: string;
  winner_id: string;
  sim_account_id: number;
  verification_pin: boolean;
  execution_verified: boolean;
  matched_trades: number;
  open_position: boolean;
  enrolled_at: Date | string;
}
export interface DrainFirmSummary {
  firm: string; target: number; active_total: number; excess: number;
  planned: number; deferred: number; shortfall: number;
}
export interface OverCapacityDrainPlan {
  retire: DrainCandidate[];
  perFirm: DrainFirmSummary[];
  notes: string[];
}

export function planOverCapacityDrain(
  cfg: DrainConfigRow[],
  occupancy: DrainOccupancyRow[],
  candidates: DrainCandidate[],
  opts: { wipeBench: boolean },
  threshold: number = MASS_DISABLE_THRESHOLD,
): OverCapacityDrainPlan {
  const configs = new Map(cfg.map((row) => [row.firm, row]));
  const occupancyByFirm = new Map(occupancy.map((row) => [row.firm, row.active_total]));
  const firms = new Set([...occupancyByFirm.keys(), ...candidates.map((row) => row.firm)]);
  const notes: string[] = [];
  const perFirm = new Map<string, DrainFirmSummary>();
  const selected: DrainCandidate[] = [];

  const enrolledAt = (value: Date | string): number => new Date(value).getTime();
  const rank = (a: DrainCandidate, b: DrainCandidate): number =>
    Number(a.execution_verified) - Number(b.execution_verified)
    || a.matched_trades - b.matched_trades
    || enrolledAt(b.enrolled_at) - enrolledAt(a.enrolled_at)
    || a.bench_row_id - b.bench_row_id;

  for (const firm of [...firms].sort()) {
    const config = configs.get(firm);
    if (!config) {
      notes.push(`over_capacity: firm ${firm} has bench rows but no forward_test_config row; skipped`);
      continue;
    }
    const target = config.enabled ? config.target_bench_size : 0;
    const active_total = occupancyByFirm.get(firm) ?? 0;
    const excess = Math.max(0, active_total - target);
    const eligible = candidates
      .filter((row) => row.firm === firm && !row.verification_pin && !row.open_position
        && (!config.enabled || !row.execution_verified))
      .sort(rank);
    const chosen = eligible.slice(0, excess);
    const shortfall = excess - chosen.length;
    if (shortfall > 0) {
      notes.push(`over_capacity: firm ${firm} short ${shortfall} retirable seats (pinned/verified/open-position/graduated-occupancy protected)`);
    }
    selected.push(...chosen);
    perFirm.set(firm, { firm, target, active_total, excess, planned: 0, deferred: 0, shortfall });
  }

  const globallyRanked = selected.sort((a, b) =>
    Number(a.execution_verified) - Number(b.execution_verified)
    || a.matched_trades - b.matched_trades
    || a.bench_row_id - b.bench_row_id);
  const retire = globallyRanked.slice(0, opts.wipeBench ? Infinity : threshold);
  const plannedIds = new Set(retire.map((row) => row.bench_row_id));
  for (const row of selected) {
    const summary = perFirm.get(row.firm)!;
    if (plannedIds.has(row.bench_row_id)) summary.planned += 1;
    else summary.deferred += 1;
  }

  return { retire, perFirm: [...perFirm.values()].sort((a, b) => a.firm.localeCompare(b.firm)), notes };
}

async function retireOverCapacity(sql: Sql, opts: CliOptions, summary: RefreshSummary): Promise<void> {
  try {
    const firmFilter = opts.firm ? sql`WHERE firm = ${opts.firm}` : sql``;
    const benchFirmFilter = opts.firm ? sql`AND b.firm = ${opts.firm}` : sql``;
    const cfg = await sql<DrainConfigRow[]>`
      SELECT firm, target_bench_size, enabled FROM forward_test_config ${firmFilter}
    `;
    const occupancy = await sql<DrainOccupancyRow[]>`
      SELECT firm, COUNT(*)::int AS active_total FROM forward_test_bench
       WHERE status IN ('testing','graduated') ${opts.firm ? sql`AND firm = ${opts.firm}` : sql``}
       GROUP BY firm
    `;
    const candidates = await sql<DrainCandidate[]>`
      SELECT b.id AS bench_row_id, b.firm, b.winner_id, b.sim_account_id,
             b.verification_pin, b.enrolled_at,
             COALESCE(ls.execution_status = 'execution_verified', false) AS execution_verified,
             COALESCE(ls.matched_trades, 0)::int AS matched_trades,
             EXISTS (
               SELECT 1 FROM live_positions lp
                 JOIN live_strategies ls2 ON lp.live_strategy_id = ls2.id
                WHERE ls2.sim_account_id = b.sim_account_id
                  AND ls2.role = 'bench'
                  AND lp.closed_at IS NULL
             ) AS open_position
        FROM forward_test_bench b
        LEFT JOIN live_strategies ls
          ON ls.sim_account_id = b.sim_account_id
         AND ls.winner_id = b.winner_id
         AND ls.role = 'bench'
       WHERE b.status = 'testing' ${benchFirmFilter}
    `;
    const plan = planOverCapacityDrain(cfg, occupancy, candidates, { wipeBench: opts.wipeBench });
    for (const note of plan.notes) process.stderr.write(`refresh_bench: ${note}\n`);
    if (opts.dryRun) {
      emitDrySql(opts, 'RETIRE predicate=over_capacity_reconcile (plan)', {
        per_firm: plan.perFirm,
        seats: plan.retire.map((r) => ({ firm: r.firm, bench_row_id: r.bench_row_id, winner_id: r.winner_id, sim_account_id: r.sim_account_id, matched_trades: r.matched_trades, execution_verified: r.execution_verified })),
        wipe_bench: opts.wipeBench,
      });
      return;
    }
    if (plan.retire.length === 0) return;

    // Atomicity (silent-failure F2): retire and companion bench stand-down commit together.
    const ids = plan.retire.map((r) => r.bench_row_id);
    const { rows, disabled } = await sql.begin(async (tx) => {
      const retiredRows = await (tx as unknown as Sql)<RetirePredicateRow[]>`
        UPDATE forward_test_bench
           SET status = 'retired', retired_at = now(), retire_reason = 'over_capacity_reconcile'
         WHERE id IN ${(tx as unknown as Sql)(ids)}
           AND status = 'testing'
           -- Verification-pinned rows are operator-managed and inert to daily retire predicates.
           AND verification_pin = false
           AND NOT EXISTS (
                 SELECT 1 FROM live_positions lp
                   JOIN live_strategies ls ON lp.live_strategy_id = ls.id
                  WHERE ls.sim_account_id = forward_test_bench.sim_account_id
                    AND ls.role = 'bench'
                    AND lp.closed_at IS NULL
           )
         RETURNING id AS bench_row_id, sim_account_id, winner_id,
                   (graduated_pa_at IS NOT NULL OR graduated_eval_at IS NOT NULL) AS was_graduated
      `;
      const disableResult = retiredRows.length > 0
        ? await disableBenchLiveStrategyPairs(tx as unknown as Sql, retiredRows.map((r) => ({ winner_id: r.winner_id, sim_account_id: r.sim_account_id })), opts)
        : { disabled: 0, disabledPairs: [], skipped: [] } satisfies BenchPairDisableResult;
      return { rows: retiredRows, disabled: disableResult };
    });
    for (const r of rows) summary.retirements.push({ bench_row_id: r.bench_row_id, reason: 'over_capacity_reconcile', was_graduated: r.was_graduated });
    for (const skip of disabled.skipped) summary.rowErrors.push(`retire(over_capacity_reconcile) disable skipped winner=${skip.winner_id} seat=${skip.sim_account_id}: ${skip.reason}`);
  } catch (e) {
    pushRowError(summary, 'retire(over_capacity_reconcile)', e);
  }
}

// ============================================================================
// STEP 3: ENROLL — fill empty (firm, phase) slots
// ============================================================================

async function runEnroll(sql: Sql, opts: CliOptions, summary: RefreshSummary): Promise<void> {
  // Issue #1431/#1441 — loud-fail before enrolling: a firm holding non-terminal
  // prop_farm_accounts rows with no coverage would otherwise enroll nothing, silently.
  const coverageRows = await loadFirmCoverage(sql, opts.firm);
  await assertHeldFirmsHaveBenchCoverage(sql, opts, summary, coverageRows);
  const coverageByFirm = new Map(coverageRows.map((row) => [row.firm, row]));
  const cfgs = await loadConfig(sql, opts.firm);
  // Issue #406 — cross-firm dedup accumulator. Seed ONCE from every firm's active
  // bench rows so a winner already enrolled anywhere is not re-cloned for another
  // firm, then thread the SAME Set through each per-firm enrollment. The picker
  // mutates it in place as it accepts candidates, carrying state across iterations.
  // When --firm scopes the run to a single firm we still seed from ALL firms so a
  // single-firm refresh won't re-enroll a winner already live on another firm's bench.
  const crossFirmEnrolledWinnerIds = await loadCrossFirmEnrolledWinnerIds(sql);
  // Issue #630 — resolve the session vintage gate ONCE per run (single source of
  // "current vintage"). null when --session-aware is off → all session checks no-op.
  const sessionGate = await resolveSessionGate(sql, opts);
  // Issue #558 Phase 2 — COVERAGE pass runs FIRST: seat edge_validated winners into
  // below-quorum archetypes (discovery-volume order) so the bench validates execution
  // paths the #524 inheritance flywheel can reuse. The legacy diversified per-firm
  // pass then fills remaining headroom. Coverage shares the same cross-firm ledger.
  if (!opts.coverageDisabled) {
    try {
      await runCoverageEnrollment(sql, opts, summary, crossFirmEnrolledWinnerIds, sessionGate);
    } catch (e) {
      // Visible but non-fatal: a broken coverage pass must not kill the legacy fill,
      // and pushRowError keeps safety-guard trips (mass-disable / real-account) FATAL.
      pushRowError(summary, 'coverage PASS-LEVEL failure (entire coverage pass aborted)', e);
    }
  }
  // #988: shadow data is advisory for the reservation only. A missing table or
  // failed read returns an empty map, which deterministically spills every
  // reserved seat back into the established diversified flow.
  const nearVerifiedArchetypes = await loadNearVerifiedArchetypes(sql, summary);
  for (const cfg of cfgs) {
    if (!cfg.enabled || cfg.target_bench_size <= 0) {
      if (opts.firm !== null) {
        // Issue #1431 — an operator-directed `enroll --firm X` against a disabled or
        // zero-target firm previously returned exit 0 having done nothing at all.
        const why = !cfg.enabled ? 'forward_test_config.enabled = false' : 'target_bench_size = 0';
        const msg = `enroll --firm ${cfg.firm} enrolled NOTHING: ${why}. Enable the firm and set a non-zero target_bench_size before enrolling.`;
        process.stderr.write(`refresh_bench: 🚨 ${msg}\n`);
        summary.coverageGaps.push(msg);
      }
      continue;
    }
    await enrollFirm(sql, opts, summary, cfg, crossFirmEnrolledWinnerIds, sessionGate, nearVerifiedArchetypes, coverageByFirm.get(cfg.firm) ?? null);
  }
}

// Issue #630 — warn (don't fail) when the CURRENT vintage covers less than this share
// of session-scored winners. A SESSION_GRID_VERSION bump + incremental re-score makes
// MAX(session_grid_version) jump the moment the FIRST new-version winner lands, which
// (correctly, per AC3) excludes the complete prior-version fleet — but that starvation
// must be VISIBLE, not silent (Forge HIGH-2). The operator should enable --session-aware
// only AFTER a full re-score completes; this warning tells them when it has not.
export const SESSION_VINTAGE_COVERAGE_WARN_PCT = 80;

/**
 * Issue #630 — pure null-coercion seam for resolveSessionGate, extracted so the
 * fail-closed (empty MAX → null vintage) mapping is unit-testable without a DB.
 */
export function sessionGateFromMaxRow(
  row: { max: number | null } | undefined,
  excludeAsia: boolean,
): SessionGate {
  const max = row?.max;
  return { currentVintage: max === null || max === undefined ? null : Number(max), excludeAsia };
}

/**
 * Issue #630 — compute the session vintage gate for a run. Returns null when
 * --session-aware is off (every downstream session check then no-ops → pre-#630
 * behavior). When on, currentVintage = MAX(session_grid_version) across all
 * session-scored winners; if NO winner is scored yet it is null, and the gate fails
 * CLOSED (sessionEnrollIneligibleReason → 'session_no_fleet_vintage' for every winner)
 * so a never-run / wiped grid cannot silently enroll on stale data. Emits a coverage
 * line (and a LOUD warning on low coverage) so a partial re-score never starves the
 * bench SILENTLY (Forge HIGH-2).
 */
async function resolveSessionGate(sql: Sql, opts: CliOptions): Promise<SessionGate | null> {
  if (!opts.sessionAware) return null;
  const rows = await sql<{ max: number | null; scored: number | null; at_max: number | null }[]>`
    WITH m AS (
      SELECT MAX(session_grid_version) AS v FROM winners WHERE session_grid_version IS NOT NULL
    )
    SELECT m.v                                                                       AS max,
           (SELECT COUNT(*) FROM winners WHERE session_grid_version IS NOT NULL)     AS scored,
           (SELECT COUNT(*) FROM winners w, m WHERE w.session_grid_version = m.v)    AS at_max
      FROM m
  `;
  const gate = sessionGateFromMaxRow(rows[0], opts.excludeAsia);
  const scored = Number(rows[0]?.scored ?? 0);
  const atMax = Number(rows[0]?.at_max ?? 0);
  if (gate.currentVintage === null) {
    process.stderr.write(
      `refresh_bench #630: --session-aware ON but NO winner is session-grid-scored — vintage gate FAILS CLOSED (no winner eligible for NEW enrollment). Run the session-grid scorer first.\n`,
    );
  } else {
    const pct = scored > 0 ? Math.round((atMax / scored) * 100) : 0;
    const base = `refresh_bench #630: --session-aware ON — current vintage v${gate.currentVintage} covers ${atMax}/${scored} session-scored winners (${pct}%)${opts.excludeAsia ? ', ASIA excluded' : ''}.`;
    if (pct < SESSION_VINTAGE_COVERAGE_WARN_PCT) {
      process.stderr.write(
        `⚠️  ${base} LOW current-vintage coverage — a re-score to v${gate.currentVintage} is likely in progress; the bench will be heavily restricted until it drains. Enable --session-aware only AFTER a full re-score completes.\n`,
      );
    } else {
      process.stderr.write(`${base}\n`);
    }
  }
  return gate;
}

/**
 * Issue #558 Phase 2 — archetype coverage enrollment (the PRIMARY picker objective).
 *
 * Loads (1) per-archetype discovery volume over all guard-shaped winners on active
 * instruments, (2) the current bench's distinct-winner count per archetype, and
 * (3) the edge_validated, not-yet-benched candidate pool — derives archetype keys
 * IN TS via deriveArchetypeKey (single source of mapping truth, mirrored from
 * scripts/archetype_verify.py), plans seats via the pure planCoverageEnrollment,
 * and enrolls each pick through tryEnrollOne so EVERY enroll guard (lookahead,
 * contract roll, instrument active, blown-recently, real-account, cross-firm dupe,
 * zombie seat, free seat) applies unchanged. Unmet demand — below-quorum archetypes
 * with no validated supply or no globally-free verification seat — is recorded in summary.coverage and
 * is the edge_validate backlog-drain priority queue (#544/#501).
 */
async function runCoverageEnrollment(
  sql: Sql,
  opts: CliOptions,
  summary: RefreshSummary,
  crossFirmEnrolledWinnerIds: Set<string>,
  sessionGate: SessionGate | null = null,
): Promise<void> {
  // (1) Discovery volume per archetype — raw fields out, akey derived in TS.
  const volumeRows = await sql<{
    instrument_id: string;
    strategy_type_id: string;
    contract_size: number | null;
    sl_ticks: number | null;
    n: number;
  }[]>`
    SELECT w.instrument_id,
           w.strategy_type_id,
           w.contract_size,
           CASE WHEN jsonb_typeof(w.parameters->'sl_ticks') = 'number'
                THEN (w.parameters->>'sl_ticks')::float
                ELSE NULL END                       AS sl_ticks,
           COUNT(*)::int AS n
      FROM winners w
      JOIN instruments i ON i.id = w.instrument_id
     WHERE w.net_profit > 0
       AND w.trials_at_discovery > 0
       AND w.apex_potential_score IS NOT NULL
       AND i.active = true
     GROUP BY w.instrument_id, w.strategy_type_id, w.contract_size,
              CASE WHEN jsonb_typeof(w.parameters->'sl_ticks') = 'number'
                   THEN (w.parameters->>'sl_ticks')::float
                   ELSE NULL END
  `;
  const volumeByArchetype = new Map<string, { discoveryVolume: number; instrumentId: string }>();
  for (const row of volumeRows) {
    const akey = deriveArchetypeKey(row.instrument_id, row.contract_size, row.strategy_type_id, row.sl_ticks);
    const existing = volumeByArchetype.get(akey);
    volumeByArchetype.set(akey, {
      discoveryVolume: (existing?.discoveryVolume ?? 0) + Number(row.n),
      instrumentId: existing?.instrumentId ?? row.instrument_id,
    });
  }

  // #1450 — capacity and the matching verifier verdict are loaded before planning.
  // The target-key join retains absent verdicts, which intentionally count as all five
  // certification gates remaining. A live_bars outage is explicitly fail-open: coverage
  // seats restore the executor subscription required to measure the missing capacity.
  let capacityLoadError: unknown = null;
  const [regimeCapacity, verdictRows] = await Promise.all([
    loadCoverageRegimeCapacity(
      // #1463 — reuse immutable completed-session classifications during coverage.
      () => loadRegimeCapacityCached(sql, {
        instrumentIds: [...new Set([...volumeByArchetype.values()].map((volume) => volume.instrumentId))],
        onCacheWarning: (warning) => pushRowError(summary, `coverage regime-capacity cache warning: ${warning}`, new Error(warning)),
      }),
      (error) => {
        capacityLoadError = error;
        pushRowError(summary, 'coverage regime-capacity load failed; treating all targets as unmeasured/fail-open', error);
      },
    ),
    sql<Array<{ archetype_key: string; verdict_archetype_key: string | null } & CoverageVerdictRow>>`
      SELECT target.archetype_key,
             av.archetype_key AS verdict_archetype_key,
             av.status,
             av.verified_seats,
             av.pooled_regimes,
             av.pooled_matched,
             av.distinct_seats,
             av.every_contributor_t0_zero
        FROM unnest(${[...volumeByArchetype.keys()]}::text[]) AS target(archetype_key)
        LEFT JOIN archetype_verdicts av ON av.archetype_key = target.archetype_key
    `,
  ]);
  const failureStatePath = regimeCapacityFailureStatePath();
  const priorFailureState = readRegimeCapacityFailureState(
    failureStatePath,
    (message) => pushRowError(summary, 'regime-capacity failure-state read', new Error(message)),
  );
  const nextFailureState = nextRegimeCapacityFailureState(priorFailureState, {
    failed: capacityLoadError !== null,
    at: new Date().toISOString(),
    error: capacityLoadError,
  });
  if (!opts.dryRun) {
    writeRegimeCapacityFailureState(
      failureStatePath,
      nextFailureState,
      (message) => pushRowError(summary, 'regime-capacity failure-state write', new Error(message)),
    );
  }
  summary.regimeCapacityFailure = nextFailureState;
  if (nextFailureState.consecutiveFailures >= REGIME_CAPACITY_FAILURE_ESCALATION_THRESHOLD && !opts.dryRun) {
    const html = `Regime-capacity load has failed <b>${nextFailureState.consecutiveFailures}</b> consecutive run(s) since ` +
      `${nextFailureState.firstFailureAt ?? 'unknown'}; last error: ${nextFailureState.lastError ?? 'unknown error'}. ` +
      'Regime gate fail-open — every instrument reads unmeasured and stays seatable.';
    await emitTelegramWarning(html).catch(() => { /* best effort */ });
  }
  const verdictByArchetype = new Map<string, CoverageVerdictRow>();
  for (const row of verdictRows) {
    if (row.verdict_archetype_key !== null) {
      verdictByArchetype.set(row.archetype_key, row);
    }
  }

  // (2) Current bench distinct-winner count per archetype (enabled execution rows).
  const benchRows = await sql<{
    winner_id: string;
    instrument_id: string;
    strategy_type_id: string;
    contract_size: number | null;
    sl_ticks: number | null;
  }[]>`
    SELECT DISTINCT ls.winner_id,
           w.instrument_id,
           w.strategy_type_id,
           w.contract_size,
           CASE WHEN jsonb_typeof(w.parameters->'sl_ticks') = 'number'
                THEN (w.parameters->>'sl_ticks')::float
                ELSE NULL END                       AS sl_ticks
      FROM live_strategies ls
      JOIN winners w ON w.id = ls.winner_id
     WHERE ls.role = 'bench'
       AND ls.is_enabled = true
  `;
  const benchWinnersByArchetype = new Map<string, Set<string>>();
  for (const row of benchRows) {
    const akey = deriveArchetypeKey(row.instrument_id, row.contract_size, row.strategy_type_id, row.sl_ticks);
    const set = benchWinnersByArchetype.get(akey) ?? new Set<string>();
    set.add(row.winner_id);
    benchWinnersByArchetype.set(akey, set);
  }

  const targets: ArchetypeTarget[] = [];
  for (const [akey, volume] of volumeByArchetype.entries()) {
    if (volume.discoveryVolume < COVERAGE_MIN_DISCOVERY_VOLUME) continue;
    try {
      const target = coverageTargetFromVerdict({
        akey,
        instrumentId: volume.instrumentId,
        discoveryVolume: volume.discoveryVolume,
        currentDistinctBenchWinners: benchWinnersByArchetype.get(akey)?.size ?? 0,
        capacity: regimeCapacity.get(volume.instrumentId),
        verdict: verdictByArchetype.get(akey),
      });
      if (target !== null) targets.push(target);
    } catch (error) {
      // One malformed verdict row must not abort otherwise valid coverage enrollment.
      pushRowError(summary, `coverage target akey=${akey}`, error);
    }
  }

  // (3) Validated candidate pool — edge_status gate (FT-pipeline, PR #556 doctrine:
  // NEVER the legacy winners.status), not already on the bench in EITHER ledger.
  const candidateRows = await sql<{
    winner_id: string;
    instrument_id: string;
    strategy_type_id: string;
    contract_size: number | null;
    sl_ticks: number | null;
    backtest_expectancy_per_trade: string | number | null;
    backtest_pa_score_at_enrollment: string | number | null;
    backtest_eval_score_at_enrollment: string | number | null;
    backtest_training_end_date: Date | null;
    expected_weekly_trades: string | number | null;
    score: string | number | null;
    next_roll_date: Date | null;
    best_session: string | null;
    session_scored_at: Date | null;
    session_grid_version: number | null;
  }[]>`
    SELECT
      w.id                                                        AS winner_id,
      w.instrument_id                                             AS instrument_id,
      w.strategy_type_id                                          AS strategy_type_id,
      w.contract_size                                             AS contract_size,
      CASE WHEN jsonb_typeof(w.parameters->'sl_ticks') = 'number'
           THEN (w.parameters->>'sl_ticks')::float
           ELSE NULL END                                          AS sl_ticks,
      CASE WHEN w.trials_at_discovery > 0
           THEN w.net_profit::numeric / w.trials_at_discovery
           ELSE NULL END                                          AS backtest_expectancy_per_trade,
      w.apex_potential_score                                      AS backtest_pa_score_at_enrollment,
      w.apex_potential_score                                      AS backtest_eval_score_at_enrollment,
      r.backtest_end                                              AS backtest_training_end_date,
      COALESCE(w.trades_per_tradeable_day, 0) * 7                 AS expected_weekly_trades,
      w.apex_potential_score                                      AS score,
      roll.roll_date                                              AS next_roll_date,
      w.best_session                                              AS best_session,
      w.session_scored_at                                         AS session_scored_at,
      w.session_grid_version                                      AS session_grid_version
    FROM winners w
    JOIN runs r ON r.id = w.run_id
                AND r.optimization_mode = w.winner_mode
    JOIN instruments i ON i.id = w.instrument_id
    LEFT JOIN LATERAL (
      SELECT rc.roll_date
        FROM instrument_roll_calendar rc
       WHERE rc.instrument_id = w.instrument_id
         AND rc.roll_date >= CURRENT_DATE
       ORDER BY rc.roll_date ASC
       LIMIT 1
    ) roll ON true
   WHERE w.edge_status = 'edge_validated'
     AND w.assignment_eligible IS NOT FALSE
     AND w.net_profit > 0
     AND w.trials_at_discovery > 0
     AND w.apex_potential_score IS NOT NULL
     AND r.backtest_end IS NOT NULL
     AND i.active = true
     -- Issue #630 vintage gate (pool shaping; mirrors sessionEnrollIneligibleReason).
     -- null gate: bound literal makes this a boolean no-op (TRUE OR x ≡ TRUE) → identical pre-#630 pool.
     AND (${sessionGate === null}
          OR (w.session_scored_at IS NOT NULL
              AND w.best_session IS NOT NULL
              AND w.session_grid_version = ${sessionGate?.currentVintage ?? null}
              AND (${!(sessionGate?.excludeAsia ?? false)} OR w.best_session <> 'ASIA')))
     AND NOT EXISTS (
           SELECT 1 FROM forward_test_bench b
            WHERE b.winner_id = w.id
              AND b.status IN ('testing','graduated')
         )
     AND NOT EXISTS (
           SELECT 1 FROM live_strategies ls
            WHERE ls.winner_id = w.id
              AND ls.is_enabled = true
         )
  `;
  // Guard pre-filter (planner starvation fix, 2026-06-10): the planner is headroom-
  // bounded, so a pick that tryEnrollOne will certainly reject (contract roll within
  // 14d, look-ahead window) burns a slot a guard-passing lower-volume candidate
  // needed — during roll week the whole plan can starve to 0 enrollments. Apply the
  // two cheap, deterministic guards to the POOL before planning. tryEnrollOne still
  // re-runs both authoritatively (defense in depth); semantics mirror
  // assertNoContractRoll / assertNoLookAheadLeakage exactly (boundary ops included).
  const plannableRows = candidateRows.filter((r) =>
    coverageCandidateIsPlannable(
      r.backtest_training_end_date,
      r.next_roll_date,
      opts.allowRollTest,
      Date.now(),
    ));
  const validatedCandidates: CoverageCandidate[] = plannableRows
    .filter((r) => !crossFirmEnrolledWinnerIds.has(r.winner_id))
    // Issue #630 — pure vintage pre-filter (defense in depth: the SQL already gated
    // the pool, but mirroring the predicate here keeps the coverage path symmetric
    // with the legacy picker and immune to a future SQL-filter refactor). tryEnrollOne
    // re-checks authoritatively regardless.
    .filter((r) => !sessionGate || sessionEnrollIneligibleReason(
      { best_session: r.best_session, session_scored_at: r.session_scored_at, session_grid_version: r.session_grid_version },
      sessionGate,
    ) === null)
    .map((r) => ({
      winner_id: r.winner_id,
      firm: '',
      phase: 'pa' as Phase,
      backtest_expectancy_per_trade: r.backtest_expectancy_per_trade === null ? 0 : Number(r.backtest_expectancy_per_trade),
      backtest_pa_score_at_enrollment: r.backtest_pa_score_at_enrollment === null ? null : Number(r.backtest_pa_score_at_enrollment),
      backtest_eval_score_at_enrollment: r.backtest_eval_score_at_enrollment === null ? null : Number(r.backtest_eval_score_at_enrollment),
      backtest_training_end_date: r.backtest_training_end_date === null ? '' : r.backtest_training_end_date.toISOString().slice(0, 10),
      expected_weekly_trades: r.expected_weekly_trades === null ? null : Number(r.expected_weekly_trades),
      instrument_id: r.instrument_id,
      strategy_type_id: r.strategy_type_id,
      score: r.score === null ? 0 : Number(r.score),
      best_session: r.best_session,
      session_scored_at: r.session_scored_at === null ? null : r.session_scored_at.toISOString(),
      session_grid_version: r.session_grid_version,
      akey: deriveArchetypeKey(r.instrument_id, r.contract_size, r.strategy_type_id, r.sl_ticks),
    }));

  // (4) Coverage seats are globally physical, not per-firm quota. The same
  // verification-seat predicate is used for the capacity plan and every selected
  // seat. Attribution firms remain required by the FK, but never own capacity.
  const [verificationSeats, attributionFirms] = await Promise.all([
    loadEligibleVerificationSeats(sql, null),
    loadCoverageAttributionFirms(sql, opts.firm),
  ]);
  const verificationSeatCapacity = attributionFirms.length > 0 ? verificationSeats.length : 0;

  // (5) Pure globally-ranked plan.
  const plan = planCoverageEnrollment({
    targets,
    validatedCandidates,
    verificationSeatCapacity,
    quorum: opts.coverageQuorum,
  });

  // SFH F2: assign the coverage section BEFORE any enrollment attempt and mutate it
  // in place — a mid-loop throw can no longer drop the telemetry after partial work.
  const coverageSection: CoverageSummarySection = {
    quorum: opts.coverageQuorum,
    targets_considered: targets.length,
    picks_attempted: plan.picks.length,
    picks_enrolled: 0,
    demand: plan.demand,
    capacity_unmeasured: plan.capacityUnmeasured,
  };
  summary.coverage = coverageSection;

  if (opts.dryRun) {
    emitDrySql(opts, 'COVERAGE enrollment plan (#558 Phase 2)', {
      quorum: opts.coverageQuorum,
      targets_considered: targets.length,
      validated_pool: validatedCandidates.length,
      verification_seat_capacity: verificationSeatCapacity,
      // SFH F5: the dry-run plan has NOT been filtered by tryEnrollOne's guard chain
      // (lookahead/roll/blown/real-account/free-seat), so it can overstate the live
      // seat count — exactly the attempted-vs-enrolled gap the live run reports.
      guards_not_applied: true,
      picks: plan.picks,
      demand: plan.demand,
      capacity_unmeasured: plan.capacityUnmeasured,
    });
    // SFH F5: claim dry-run picks in the shared ledger so the legacy pass's dry-run
    // cannot render the same winner seated twice in one combined preview.
    for (const pick of plan.picks) crossFirmEnrolledWinnerIds.add(pick.winner_id);
    return;
  }

  // (6) Enroll picks through the fully-guarded path; share the cross-firm ledger.
  // Firm is an FK-safe attribution label selected after planning, never a quota owner.
  // SFH F2: per-pick isolation — one throwing pick is recorded and the rest proceed.
  const candidateById = new Map(validatedCandidates.map((c) => [c.winner_id, c]));
  const attributionLoads = new Map(attributionFirms.map((row) => [row.firm, row.activeBenchRows]));
  for (const [index, pick] of plan.picks.entries()) {
    const candidate = candidateById.get(pick.winner_id);
    if (!candidate) {
      // SFH F7: unreachable by construction, but never let a pick vanish recordless.
      pushRowError(summary, `coverage pick winner_id=${pick.winner_id}`, new Error('pick missing from candidate pool'));
      continue;
    }
    try {
      const firm = pickLeastLoadedAttributionFirm(attributionLoads);
      if (firm === null) {
        pushRowError(summary, `coverage enroll winner_id=${pick.winner_id}`, new Error('no enabled forward_test_config attribution firm'));
        continue;
      }
      const seat = verificationSeats[index]?.id;
      const result = await tryEnrollOne(
        sql,
        opts,
        { ...candidate, firm },
        firm,
        'pa',
        { seat, enrollmentScope: 'coverage' },
      );
      summary.enrollments.push(result);
      if (result.status === 'enrolled') {
        coverageSection.picks_enrolled += 1;
        crossFirmEnrolledWinnerIds.add(pick.winner_id);
        attributionLoads.set(firm, (attributionLoads.get(firm) ?? 0) + 1);
      }
    } catch (e) {
      // pushRowError keeps MassDisableGuardError/RealAccountLinkError FATAL.
      pushRowError(summary, `coverage enroll winner_id=${pick.winner_id}`, e);
    }
  }
  // (7) coverageSection (already on summary) is the operator-facing artifact: the
  // demand list IS the edge_validate backlog-drain priority queue.
}

/**
 * Issue #406 — build the cross-firm enrolled-winner set from ALL firms' active
 * bench rows (NOT scoped to any single firm). This is the global uniqueness ledger
 * the per-firm picker was previously blind to.
 */
async function loadCrossFirmEnrolledWinnerIds(sql: Sql): Promise<Set<string>> {
  const rows = await sql<{ winner_id: string }[]>`
    SELECT DISTINCT winner_id
      FROM forward_test_bench
     WHERE status IN ('testing','graduated')
  `;
  const set = new Set<string>();
  for (const r of rows) set.add(r.winner_id);
  return set;
}

/**
 * #988 — latest (not historical) shadow verdict per archetype. DISTINCT ON is
 * ordered by run_at DESC so repeated producer rows never let an old clean verdict
 * qualify a newly-failing archetype. id only resolves equal-timestamp duplicates.
 *
 * This is deliberately fail-open-to-normal: shadow is optional advisory evidence,
 * never a reason for the existing coverage/diversified path to stop filling seats.
 */
async function loadNearVerifiedArchetypes(sql: Sql, summary?: RefreshSummary): Promise<Map<string, NearVerifiedArchetype>> {
  try {
    const rows = await sql<{
      archetype_key: string;
      pooled_matched: number | null;
      pooled_t0: number | null;
      run_at: Date | null;
    }[]>`
      SELECT DISTINCT ON (archetype_key)
             archetype_key,
             pooled_matched,
             pooled_t0,
             run_at
        FROM archetype_shadow_verdicts
       ORDER BY archetype_key, run_at DESC, id DESC
    `;
    const result = new Map<string, NearVerifiedArchetype>();
    for (const row of rows) {
      // Fail-CLOSED on uncertainty (mirrors slFloorVerdict / the picker's money-path
      // posture): a NULL/NaN pooled_matched or pooled_t0 is "unknown", NOT "verified" —
      // never let a missing count coerce to 0 and thereby pass the pooled_t0===0 gate.
      const pooledMatched = row.pooled_matched === null ? NaN : Number(row.pooled_matched);
      const pooledT0 = row.pooled_t0 === null ? NaN : Number(row.pooled_t0);
      if (!Number.isFinite(pooledMatched) || !Number.isFinite(pooledT0)) continue;
      if (pooledMatched < NEAR_VERIFIED_MIN_POOLED_MATCHED || pooledT0 !== 0) continue;
      result.set(row.archetype_key, {
        akey: row.archetype_key,
        pooled_matched: pooledMatched,
        pooled_t0: pooledT0,
        run_at: row.run_at?.toISOString() ?? null,
      });
    }
    return result;
  } catch (error) {
    // Fail-open on VALUE (spill reserved seats to the normal pool so enrollment never
    // stalls) but NOT on VISIBILITY: record the degraded read in summary.rowErrors so
    // it reaches the Telegram digest / learning JSONL. Without this a broken shadow
    // read and a legitimately-empty near-verified set look identical (planned=0), and
    // #988 could be silently dead for weeks — the repo's own silent-cron trap (gotcha #81).
    process.stderr.write(
      `refresh_bench #988: shadow snapshot unavailable; reserved slice spills to normal pool: ${(error as Error).message}\n`,
    );
    if (summary) pushRowError(summary, '#988 near-verified shadow read failed (reserved slice spilled to normal pool)', error);
    return new Map();
  }
}

/**
 * F5b strategic refactor (2026-05-15, ISC-52..ISC-65, supersedes PR #266 tactical guard):
 *
 * PRD §8.5 invariant — "a single bench seat scores BOTH eval and PA phases." A bench row's
 * `phase` tag is bookkeeping for which slot counter it consumes against
 * `forward_test_config.target_eval_slots` / `target_pa_slots`; it does NOT mean the seat
 * only observes one phase.
 *
 * The pre-refactor design ran TWO sequential `fetchTopCandidates(...)` passes (eval, then
 * pa) over the SAME globally-ranked candidate list. Because `fetchTopCandidates` is
 * firm-agnostic + phase-agnostic today (per Phantom-4 hot-fix comment block at the function
 * site), the second pass always returned the same top-20 winners as the first. The
 * `already_enrolled_for_firm` guard in `tryEnrollOne` (PR #266) prevented duplicate INSERTs
 * but the pattern was structurally confused: it conflated "phase the seat tests" with
 * "phase predicate that filters the candidate pool".
 *
 * Single-pass replacement: fetch candidates ONCE, walk them in score order, and assign each
 * candidate to whichever phase has an open slot via `assignPhaseForCandidate`. Eval slots
 * fill first per existing convention (matches the pre-refactor inner loop order). The
 * `already_enrolled_for_firm` guard is PRESERVED in `tryEnrollOne` as defense-in-depth —
 * the partial unique idx_bench_unique_active still gates duplicate inserts and would still
 * raise even if this refactor regresses.
 */
function assignPhaseForCandidate(remainingEval: number, remainingPa: number): Phase | null {
  if (remainingEval > 0) return 'eval';
  if (remainingPa > 0) return 'pa';
  return null;
}

async function enrollFirm(
  sql: Sql,
  opts: CliOptions,
  summary: RefreshSummary,
  cfg: ConfigRow,
  crossFirmEnrolledWinnerIds?: Set<string>,
  sessionGate?: SessionGate | null,
  nearVerifiedArchetypes: ReadonlyMap<string, NearVerifiedArchetype> = new Map(),
  coverageRow: FirmCoverageRow | null = null,
): Promise<void> {
  const targetTotal = opts.maxBenchPerFirm ?? cfg.target_bench_size;
  if (opts.maxBenchPerFirm && opts.maxBenchPerFirm > cfg.target_bench_size && !opts.force) {
    process.stderr.write(`refresh_bench: WARNING --max-bench-per-firm ${opts.maxBenchPerFirm} exceeds config ${cfg.target_bench_size} for ${cfg.firm}; pass --force to permit.\n`);
    return;
  }

  // Per-phase slot accounting per PRD §8.5.
  const slots = await sql<{ phase: Phase; n: number }[]>`
    SELECT
      CASE WHEN graduated_pa_at IS NOT NULL THEN 'pa'::text
           WHEN graduated_eval_at IS NOT NULL THEN 'eval'::text
           ELSE 'eval'::text END AS phase,
      COUNT(*)::int AS n
    FROM forward_test_bench
    WHERE firm = ${cfg.firm}
      AND status IN ('testing','graduated')
      AND enrollment_scope <> 'coverage'
      AND verification_pin = false
    GROUP BY 1
  `;
  const paCount = slots.find((s: { phase: Phase; n: number }) => s.phase === 'pa')?.n ?? 0;
  const evalCount = slots.find((s: { phase: Phase; n: number }) => s.phase === 'eval')?.n ?? 0;
  const paOpen = Math.max(0, cfg.target_pa_slots - paCount);
  const evalOpen = Math.max(0, cfg.target_eval_slots - evalCount);
  const totalActive = paCount + evalCount;
  const overallOpen = Math.max(0, targetTotal - totalActive);

  if (overallOpen === 0) {
    return;
  }

  // First-run guard.
  if (totalActive === 0 && !opts.confirm) {
    const held = coverageRow?.held_accounts ?? 0;
    if (held > 0) {
      // #1441 — this return is WHY a decayed firm never refills unattended, so it no longer
      // returns silently: it names itself and the exact remediation in the journal.
      //
      // It deliberately does NOT push onto summary.coverageGaps. assertHeldFirmsHaveBenchCoverage
      // is the SINGLE writer of the paging channel, because this guard's condition is a strictly
      // WIDER set than "this firm has no forward-test coverage", and pushing from here paged for
      // firms the classifier had deliberately cleared:
      //   - a never_seeded firm INSIDE its 48h grace window (`status` reported exit 0 while the
      //     nightly `full` path paged at hour 1 of 48 — the exact false alarm the grace exists to
      //     prevent, and the reason #1431 deferred this fix);
      //   - a firm whose active bench is entirely coverage-scope/verification-pinned rows, which
      //     `totalActive` excludes but `active_bench_rows` counts: it HAS coverage (verdict `ok`),
      //     so paging it would have made the nightly page disagree with the `status` command its
      //     own alert text tells the operator to run.
      // Every firm that genuinely has zero coverage is already paged by the classifier, and that
      // page carries this same remediation command.
      process.stderr.write(`refresh_bench: 🚨 enroll SKIPPED for ${cfg.firm}: ${held} non-terminal prop_farm_accounts row(s) held but zero enrollable bench rows — the first-run guard returns unless --first-run --confirm is passed, so the nightly path will NOT refill this firm. Run: bun scripts/refresh_bench.ts enroll --firm ${cfg.firm} --first-run --confirm.\n`);
    } else {
      process.stderr.write(`refresh_bench: firm=${cfg.firm} has zero active bench rows; pass --first-run --confirm to seed.\n`);
    }
    return;
  }

  // Single-pass enrollment (F5b refactor, replaces two-loop design).
  // Phase passed to fetchTopCandidates is firm-agnostic + phase-agnostic per the
  // Phantom-4 hot-fix comment block at the function site; we pass 'eval' as the
  // canonical default here purely for the (currently void) parameter.
  const candidates = await fetchTopCandidates(sql, cfg.firm, 'eval', sessionGate ?? null);

  // Issue #374 — diversified picker. Pull the firm's current bench composition,
  // then walk score-ranked candidates filtering by per-instrument + per-strategy-type
  // caps and the "no winner duplicated" hard rule. Without this filter the picker
  // would repeatedly enroll the same top winner across every open seat (2026-05-26
  // 6 × Cosmic Hawk-51bb PL ORB regression).
  const diversitySnap = await loadCurrentBenchDiversity(sql, cfg.firm);
  // Issue #406 — pass the cross-firm accumulator so a winner already enrolled (or
  // already picked for an earlier firm in this run) is rejected as
  // cross_firm_duplicate_winner instead of cloned. The picker mutates the set in place.
  const depthPlan = planDepthStackEnrollment({
    candidates,
    snap: diversitySnap,
    slotsToFill: overallOpen,
    targetBenchSize: targetTotal,
    nearVerified: nearVerifiedArchetypes,
    crossFirmEnrolledWinnerIds,
    sessionGate: sessionGate ?? null,
  });
  const plannedPicks = [...depthPlan.reservedPicks, ...depthPlan.normalPicks];
  // Issue #406 parity: register EVERY planned pick in the shared cross-firm ledger
  // immediately, exactly as the old in-picker `crossFirm.add(...)` did on each accept.
  // planDepthStackEnrollment intentionally mutates only a LOCAL copy of the ledger (so
  // planning stays pure), so without this the ledger would never see this firm's picks
  // and a later firm in the same run could clone the same winner onto its bench — the
  // correlated-blowout regression #406 fixed. Register here (before dry-run/enroll
  // branch) so both the dry-run preview and the real enroll path share dedup state.
  for (const pick of plannedPicks) crossFirmEnrolledWinnerIds?.add(pick.winner_id);
  const reservedSummary: ReservedSliceSummary = {
    firm: cfg.firm,
    fraction: DEPTH_STACK_RESERVED_FRACTION,
    target: depthPlan.reservedTarget,
    planned: depthPlan.reservedPicks.length,
    attempted: 0,
    fills: 0,
    spillover: depthPlan.spillover,
    enrollment_state: opts.dryRun ? 'planned_only' : 'attempted',
    composition: Array.from(new Map(depthPlan.reservedPicks.map((pick) => [pick.archetype_key, pick])).entries())
      .map(([akey]) => {
        const verdict = akey === undefined ? undefined : nearVerifiedArchetypes.get(akey);
        return {
          akey: akey ?? 'unknown',
          pooled_matched: verdict?.pooled_matched ?? 0,
          pooled_t0: verdict?.pooled_t0 ?? 0,
          planned_winner_ids: depthPlan.reservedPicks
            .filter((pick) => pick.archetype_key === akey)
            .map((pick) => pick.winner_id),
        };
      }),
  };
  summary.reservedSlices.push(reservedSummary);

  // Dry-run preview: emit the planned bench delta so the operator can verify.
  if (opts.dryRun) {
    emitDrySql(opts, 'DIVERSIFY plan', {
      firm: cfg.firm,
      target_bench_size: targetTotal,
      currently_active: totalActive,
      slots_to_fill: overallOpen,
      instrument_cap: Math.max(1, Math.ceil(DIVERSITY_INSTRUMENT_CAP_FRACTION * targetTotal)),
      strategy_type_cap: Math.max(1, Math.ceil(DIVERSITY_STRATEGY_TYPE_CAP_FRACTION * targetTotal)),
      candidate_pool_size: candidates.length,
      reserved_slice: {
        fraction: DEPTH_STACK_RESERVED_FRACTION,
        target: depthPlan.reservedTarget,
        planned: depthPlan.reservedPicks.length,
        attempted: 0,
        fills: 0,
        spillover: depthPlan.spillover,
        enrollment_state: 'planned_only',
        composition: reservedSummary.composition,
      },
      keeping: diversitySnap.benchRows.map((r) => ({
        winner_id: r.winner_id,
        instrument_id: r.instrument_id,
        strategy_type_id: r.strategy_type_id,
      })),
      planned_enroll: plannedPicks.map((c) => ({
        winner_id: c.winner_id,
        instrument_id: c.instrument_id,
        strategy_type_id: c.strategy_type_id,
        score: c.score,
        selection: depthPlan.reservedPicks.includes(c) ? 'reserved_near_verified' : 'normal',
      })),
      // The normal picker remains the diversity authority for the non-reserved
      // remainder; the reserved picker additionally applies its own slice caps.
      projected_unique_winners: new Set([...diversitySnap.enrolledWinnerIds, ...plannedPicks.map((p) => p.winner_id)]).size,
      projected_unique_instruments: new Set([...diversitySnap.instrumentCount.keys(), ...plannedPicks.map((p) => p.instrument_id)]).size,
      projected_unique_strategy_types: new Set([...diversitySnap.strategyTypeCount.keys(), ...plannedPicks.map((p) => p.strategy_type_id)]).size,
    });
    // Cross-firm ledger already registered above (issue #406 parity) — shared by both branches.
    return;
  }

  // Strict mode: refuse to commit unless we hit the diversity floors.
  // Acceptance criterion (issue #374): >=5 unique instruments, >=4 unique strategy
  // types, no winner duplicated. We check the *projected* (post-enroll) composition.
  if (opts.diversificationStrict) {
    if (
      new Set([...diversitySnap.instrumentCount.keys(), ...plannedPicks.map((p) => p.instrument_id)]).size < DIVERSITY_MIN_UNIQUE_INSTRUMENTS ||
      new Set([...diversitySnap.strategyTypeCount.keys(), ...plannedPicks.map((p) => p.strategy_type_id)]).size < DIVERSITY_MIN_UNIQUE_STRATEGY_TYPES
    ) {
      const msg =
        `refresh_bench: --diversification-strict FAILED for firm=${cfg.firm} — ` +
        `projected unique instruments=${new Set([...diversitySnap.instrumentCount.keys(), ...plannedPicks.map((p) => p.instrument_id)]).size} ` +
        `(floor=${DIVERSITY_MIN_UNIQUE_INSTRUMENTS}), ` +
        `unique strategy types=${new Set([...diversitySnap.strategyTypeCount.keys(), ...plannedPicks.map((p) => p.strategy_type_id)]).size} ` +
        `(floor=${DIVERSITY_MIN_UNIQUE_STRATEGY_TYPES}). ` +
        `Refusing to enroll. Pool=${candidates.length}, picked=${plannedPicks.length}.\n`;
      process.stderr.write(msg);
      summary.errors.push(`diversification_strict_failed:firm=${cfg.firm}`);
      return;
    }
  }

  let remainingEval = evalOpen;
  let remainingPa = paOpen;
  let totalFilled = 0;
  for (const cand of plannedPicks) {
    if (totalFilled >= overallOpen) break;
    const phase = assignPhaseForCandidate(remainingEval, remainingPa);
    if (phase === null) break; // both slot counters exhausted
    const res = await tryEnrollOne(sql, opts, cand, cfg.firm, phase);
    summary.enrollments.push(res);
    if (depthPlan.reservedPicks.includes(cand)) {
      reservedSummary.attempted += 1;
      if (res.status === 'enrolled') reservedSummary.fills += 1;
    }
    if (res.status === 'enrolled') {
      if (phase === 'eval') remainingEval -= 1;
      else remainingPa -= 1;
      totalFilled += 1;
    }
  }
}

/**
 * Issue #653 — per-instrument stop-loss floor risk read.
 *
 * Does a FRESH DB read of the winner's sl_ticks and its instrument's floor from the
 * `instrument_sl_floor` view (computed from instruments.slippage_pessimistic_ticks) — it
 * does NOT trust any candidate-carried field. The verdict is deliberately conservative:
 * an unknown floor, unknown sl_ticks, or sub-floor stop is observable broker
 * stop-through-market rejection risk. It is a diagnostic, not an enrollment or promotion
 * veto: configured stops/quantity/session and every other readiness gate remain authoritative.
 */
/**
 * Pure sl-floor risk decision seam (exported for unit testing). `ok:true` means no measured
 * model-floor risk; `ok:false` identifies the risk that callers must log explicitly during
 * candidate evaluation, before continuing through unrelated readiness gates.
 */
type SlFloorVerdict =
  | { ok: true }
  | { ok: false; reason: ModelFloorRiskReason };

export function slFloorVerdict(
  slTicks: number | null,
  floor: number | null,
): SlFloorVerdict {
  if (floor === null || !Number.isFinite(floor)) return { ok: false, reason: 'sl_floor_unknown' };
  if (slTicks === null || !Number.isFinite(slTicks)) return { ok: false, reason: 'sl_ticks_unknown' };
  if (slTicks < floor) return { ok: false, reason: 'sub_sl_floor' };
  return { ok: true };
}

type SlFloorCheck = SlFloorVerdict & {
  slTicks: number | null;
  floor: number | null;
};

/** Translate a fresh floor read into JSON-safe enrolled-result evidence. */
function modelFloorRiskDiagnostic(check: SlFloorCheck): ModelFloorRiskDiagnostic | undefined {
  if (check.ok) return undefined;
  return { reason: check.reason, sl_ticks: check.slTicks, floor: check.floor };
}

function finiteNumberOrNull(value: number | null | undefined): number | null {
  if (value === null || value === undefined) return null;
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : null;
}

/**
 * #1214 — per-exact-target lane cap verdict.
 *
 * `currentLanes` is the MAXIMUM enabled-bench-lane count across every current-snapshot exact
 * catalog target the candidate maps to, or `null` when the candidate maps to NO catalog target.
 * A candidate outside the catalog is out of scope for the allocator's four-lane invariant and
 * enrolls normally — that is correct scoping, not a fail-open.
 */
export function laneCapVerdict(currentLanes: number | null):
  { ok: true } | { ok: false; reason: 'exact_target_lane_cap' } {
  if (currentLanes === null) return { ok: true };
  if (!Number.isFinite(currentLanes)) return { ok: false, reason: 'exact_target_lane_cap' };
  return currentLanes >= EXACT_TARGET_LANE_CAP ? { ok: false, reason: 'exact_target_lane_cap' } : { ok: true };
}

async function checkExactTargetLaneCap(
  sql: Sql,
  winnerOrCandidate: string | Pick<Candidate, 'archetype_key' | 'strategy_type_id' | 'instrument_id'>,
): Promise<{ ok: true } | { ok: false; reason: 'exact_target_lane_cap' }> {
  let cand: Pick<Candidate, 'archetype_key' | 'strategy_type_id' | 'instrument_id'>;
  if (typeof winnerOrCandidate === 'string') {
    const winners = await sql<{
      instrument_id: string;
      strategy_type_id: string;
      contract_size: number | null;
      sl_ticks: number | null;
    }[]>`
      SELECT w.instrument_id,
             w.strategy_type_id,
             w.contract_size,
             CASE WHEN jsonb_typeof(w.parameters->'sl_ticks') = 'number'
                  THEN (w.parameters->>'sl_ticks')::float
                  ELSE NULL END AS sl_ticks
      FROM winners w
      WHERE w.id = ${winnerOrCandidate}
    `;
    const winner = winners[0];
    if (!winner) return { ok: true };
    cand = {
      archetype_key: deriveArchetypeKey(
        winner.instrument_id,
        winner.contract_size == null ? null : Number(winner.contract_size),
        winner.strategy_type_id,
        winner.sl_ticks == null ? null : Number(winner.sl_ticks),
      ),
      strategy_type_id: winner.strategy_type_id,
      instrument_id: winner.instrument_id,
    };
  } else {
    cand = winnerOrCandidate;
  }
  if (cand.archetype_key == null || cand.archetype_key.trim() === '') return { ok: true };
  const rows = await sql<{ current_lanes: number | null }[]>`
    SELECT COALESCE(max(
      COALESCE((SELECT count(*) FROM live_strategies cls JOIN winners cw ON cw.id=cls.winner_id
        JOIN archetype_verdicts cav ON cav.archetype_key=cls.archetype_key AND cav.key_schema_version=t.key_schema_version
          AND cav.execution_fingerprint=t.execution_fingerprint AND cav.fingerprint_schema_version=t.fingerprint_schema_version
        WHERE cls.role='bench' AND cls.is_enabled=true AND cls.archetype_key=t.archetype_key
          AND cw.strategy_type_id=t.strategy_type_id AND cw.instrument_id=t.instrument_id),0)::int
    ), NULL)::int AS current_lanes
    FROM archetype_catalog_targets t
    WHERE t.snapshot_id IN (SELECT id FROM archetype_catalog_snapshots WHERE is_current=true)
      AND t.archetype_key = ${cand.archetype_key}
      AND t.strategy_type_id = ${cand.strategy_type_id}
      AND t.instrument_id = ${cand.instrument_id}
  `;
  const currentLanes = rows[0]?.current_lanes == null ? null : Number(rows[0].current_lanes);
  return laneCapVerdict(currentLanes);
}

async function checkSlFloor(
  sql: Sql,
  winnerId: string,
): Promise<SlFloorCheck> {
  // This optional telemetry lookup is deliberately the ONLY operation caught here.
  // All four callers invoke it with the ordinary client before their own transactional
  // writes (tryEnrollOne starts its transaction later), so a failed SELECT cannot leave
  // a caller-owned transaction aborted. Do not pass a transaction-bound tag here: in
  // PostgreSQL its failed statement would abort that transaction even when caught.
  let rows: Array<{ sl_ticks: number | null; floor: number | null }>;
  try {
    rows = await sql<{ sl_ticks: number | null; floor: number | null }[]>`
      SELECT (CASE WHEN jsonb_typeof(w.parameters->'sl_ticks') = 'number'
                   THEN (w.parameters->>'sl_ticks')::numeric
                   ELSE NULL END)        AS sl_ticks,
             f.min_sl_ticks              AS floor
        FROM winners w
        LEFT JOIN instrument_sl_floor f ON f.instrument_id = w.instrument_id
       WHERE w.id = ${winnerId}
    `;
  } catch {
    // Bounded, credential-safe visibility: error text can contain connection/query
    // details, so retain neither it nor the candidate id. Callers add their normal
    // candidate/promotion context and continue through unrelated readiness gates.
    console.warn('[#2022] WARNING model-floor lookup failed; treating model-floor telemetry as unknown and nonblocking.');
    return { ok: false, reason: 'sl_floor_lookup_failed', slTicks: null, floor: null };
  }
  const row = rows[0];
  // External numeric values are normalized before they enter a JSON summary: NaN
  // and non-finite values become the explicit unknown `null` diagnostic.
  const slTicks = finiteNumberOrNull(row?.sl_ticks);
  const floor = finiteNumberOrNull(row?.floor);
  const verdict = slFloorVerdict(slTicks, floor);
  return { ...verdict, slTicks, floor };
}

/**
 * Issue #1324 — per-firm instrument ban check (fail-closed).
 *
 * The sibling of `isInstrumentActive()`: that one enforces the GLOBAL ban
 * (`instruments.active=false`), this one enforces the PER-FIRM ban that
 * `instruments.active` structurally cannot express — an instrument that is
 * globally active and legal on other firms, but that THIS firm will not trade.
 * Tradeify carries no US treasuries; a ZN seat there had every order rejected
 * with a max-qty-0 rule while `instruments.active` said ZN was perfectly fine.
 *
 * Truth lives in `firm_instrument_policy`, materialized from the Python matrix
 * (firm_instrument_matrix.per_firm_disallowed_cells()) by
 * migrate_2026-07-29_firm_instrument_policy.sql, and read through the shared
 * `firm_instrument_block_reason()` SQL function so TS and Python cannot drift.
 *
 * Checks BOTH the caller-declared firm AND every firm the seat's sim_account
 * actually maps to. The declared firm is a label; the account binding is the
 * fact, and a mismatched label must not smuggle a banned pair onto a real
 * account. Blocks if EITHER bans the instrument.
 *
 * Feature-detected: a DB without the migration applied yields no reason (the
 * gate is inert rather than crashing enrollment) — the migration's own
 * structural verify is what proves it installed.
 */
async function firmInstrumentBlockReason(
  sql: Sql,
  firm: string | null,
  instrumentId: string,
  seat: number | null,
): Promise<string | null> {
  const installed = await sql<{ present: boolean }[]>`
    SELECT EXISTS(
      SELECT 1 FROM pg_proc WHERE proname = 'firm_instrument_block_reason'
    ) AS present
  `;
  if (installed[0]?.present !== true) return null;

  const rows = await sql<{ reason: string | null }[]>`
    SELECT firm_instrument_block_reason(f.firm, ${instrumentId}) AS reason
      FROM (
        SELECT ${firm}::text AS firm
        UNION
        SELECT pf.firm FROM prop_farm_accounts pf WHERE pf.sim_account_id = ${seat}::int
      ) f
     WHERE firm_instrument_block_reason(f.firm, ${instrumentId}) IS NOT NULL
     ORDER BY 1
     LIMIT 1
  `;
  return rows[0]?.reason ?? null;
}

type EnrollmentScope = 'diversified' | 'coverage';

interface BenchEnrollmentOptions {
  enrollmentScope?: EnrollmentScope;
  verificationPin?: boolean;
  contractSize?: number;
  dailyLossLimit?: number | null;
  maxDrawdown?: number | null;
}

/**
 * The single row-scoped two-ledger write for every new bench enrollment. Callers
 * must have applied their winner guards and selected a currently free bench seat;
 * this helper re-checks the real-account binding and refuses to alter role=live.
 */
async function enrollCandidateIntoVerifiedFreeSeat(
  sql: Sql,
  cand: Candidate,
  firm: string,
  seat: number,
  options: BenchEnrollmentOptions = {},
): Promise<number> {
  const enrollmentScope = options.enrollmentScope ?? 'diversified';
  const verificationPin = options.verificationPin ?? false;
  const contractSize = options.contractSize ?? 1;
  const dailyLossLimit = options.dailyLossLimit ?? null;
  const maxDrawdown = options.maxDrawdown ?? null;
  await assertNotLiveOnRealAccount(sql, seat);
  // #1324 — refuse a (firm, instrument) pair the firm will not trade. Sits at the
  // single enrollment chokepoint so every caller inherits it, ahead of the two-ledger
  // write: a banned pair must never reach forward_test_bench or live_strategies.
  {
    const banned = await firmInstrumentBlockReason(sql, firm, cand.instrument_id, seat);
    if (banned !== null) {
      throw new Error(
        `refusing enrollment of winner=${cand.winner_id} onto seat=${seat}: ${banned}`,
      );
    }
  }
  // #1325 — refuse a winner that hard degradation barred from NEW accounts. The
  // candidate queries already filter on this; re-checking at the chokepoint is
  // deliberate defense-in-depth, because a winner can be marked ineligible by the
  // nightly winner_reeval BETWEEN candidate selection and this write.
  {
    const ineligible = await sql<{ reason: string | null }[]>`
      SELECT assignment_ineligible_reason AS reason
        FROM winners
       WHERE id = ${cand.winner_id}
         AND assignment_eligible = FALSE
    `;
    if (ineligible.length > 0) {
      throw new Error(
        `refusing enrollment of winner=${cand.winner_id} onto seat=${seat}: ` +
        `winner is assignment-ineligible (#1325) — ${ineligible[0].reason ?? 'no reason recorded'}`,
      );
    }
  }
  const occupied = await sql<{ exists: boolean }[]>`
    SELECT EXISTS (
      SELECT 1 FROM forward_test_bench
       WHERE sim_account_id = ${seat}
         AND status IN ('testing', 'graduated')
    ) OR EXISTS (
      -- #1778 — role-agnostic: an enabled role='live' occupant (in-place STEP 6
      -- promotion) also occupies this seat. Re-check must agree with the picker.
      SELECT 1 FROM live_strategies
       WHERE sim_account_id = ${seat}
         AND is_enabled = true
    ) AS exists
  `;
  if (occupied[0]?.exists === true) {
    throw new Error(`bench seat=${seat} is no longer free`);
  }

  let benchRowId = -1;
  await sql.begin(async (tx) => {
    const liveConflict = await tx<{ id: number }[]>`
      SELECT id FROM live_strategies
      WHERE winner_id = ${cand.winner_id}
        AND sim_account_id = ${seat}
        AND role = 'live'
      FOR UPDATE
    `;
    if (liveConflict.length > 0) {
      throw new Error(`refusing to alter role=live live_strategy id=${liveConflict[0].id}`);
    }

    const rows = await tx<{ id: number }[]>`
      INSERT INTO forward_test_bench (
        winner_id, firm, sim_account_id, status,
        backtest_expectancy_per_trade, backtest_pa_score_at_enrollment,
        backtest_eval_score_at_enrollment, backtest_training_end_date,
        expected_weekly_trades, firms, enrolled_at, verification_pin, enrollment_scope
      ) VALUES (
        ${cand.winner_id}, ${firm}, ${seat}, 'testing',
        ${cand.backtest_expectancy_per_trade}, ${cand.backtest_pa_score_at_enrollment},
        ${cand.backtest_eval_score_at_enrollment}, ${cand.backtest_training_end_date},
        ${cand.expected_weekly_trades}, ${[firm]}, now(), ${verificationPin}, ${enrollmentScope}
      )
      RETURNING id
    `;
    benchRowId = rows[0].id;

    const sessionTimes = cand.best_session != null ? SESSION_GRID_TIMES[cand.best_session] ?? null : null;
    if (cand.best_session != null && !(cand.best_session in SESSION_GRID_TIMES)) {
      process.stderr.write(`refresh_bench: WARN #664 unknown best_session=${cand.best_session} for winner=${cand.winner_id} — session_start/session_end will be NULL (RTH fallback in execution_verify)\n`);
    }
    const sessionStart = sessionTimes ? sessionTimes[0] : null;
    const sessionEnd = sessionTimes ? sessionTimes[1] : null;
    const liveRows = await tx<{ id: number }[]>`
      INSERT INTO live_strategies (
        winner_id, sim_account_id, is_enabled, role, execution_status,
        max_positions, trading_days, entry_timing_mode, contract_size,
        daily_loss_limit, max_drawdown, verification_pin,
        session_start, session_end, created_at, updated_at
      ) VALUES (
        ${cand.winner_id}, ${seat}, true, 'bench', 'pending',
        1, 'Mon,Tue,Wed,Thu,Fri', 'signal_close', ${contractSize},
        ${dailyLossLimit}, ${maxDrawdown}, ${verificationPin},
        ${sessionStart}::time, ${sessionEnd}::time, now(), now()
      )
      ON CONFLICT (winner_id, sim_account_id) DO UPDATE
        SET is_enabled = EXCLUDED.is_enabled,
            role = EXCLUDED.role,
            execution_status = EXCLUDED.execution_status,
            max_positions = EXCLUDED.max_positions,
            trading_days = EXCLUDED.trading_days,
            entry_timing_mode = EXCLUDED.entry_timing_mode,
            contract_size = EXCLUDED.contract_size,
            daily_loss_limit = EXCLUDED.daily_loss_limit,
            max_drawdown = EXCLUDED.max_drawdown,
            verification_pin = EXCLUDED.verification_pin,
            session_start = EXCLUDED.session_start,
            session_end = EXCLUDED.session_end,
            updated_at = now()
      WHERE live_strategies.role <> 'live'
      RETURNING id
    `;
    if (liveRows.length === 0) {
      throw new Error(`refusing to alter role=live live_strategy for winner=${cand.winner_id} seat=${seat}`);
    }
  });
  return benchRowId;
}

export async function tryEnrollOne(
  sql: Sql,
  opts: CliOptions,
  cand: Candidate,
  firm: string,
  phase: Phase,
  enrollmentOptions: Pick<BenchEnrollmentOptions, 'enrollmentScope'> & { seat?: number } = {},
): Promise<EnrollmentResult> {
  // Guard chain — fail fast on any block.
  // Snapshot validity (Cato hardening #3: enrollment INSERT requires 5 NOT NULL).
  if (!(cand.backtest_expectancy_per_trade > 0)) {
    return { firm, phase, winner_id: cand.winner_id, sim_account_id: -1, bench_row_id: -1, status: 'skipped', reason: 'bt_expectancy_non_positive' };
  }
  if (!cand.backtest_training_end_date) {
    return { firm, phase, winner_id: cand.winner_id, sim_account_id: -1, bench_row_id: -1, status: 'skipped', reason: 'missing_training_end_date' };
  }

  // Issue #653 — fresh model-floor read. This is intentionally diagnostic rather
  // than a veto: an otherwise authorized configured strategy must continue to the
  // normal enrollment gates, while the broker stop-through-market rejection risk is
  // explicit for operators and downstream summaries.
  let modelFloorRisk: ModelFloorRiskDiagnostic | undefined;
  {
    const fl = await checkSlFloor(sql, cand.winner_id);
    modelFloorRisk = modelFloorRiskDiagnostic(fl);
    if (modelFloorRisk !== undefined) {
      console.warn(
        `⚠️  [#653] WARNING model-floor risk (candidate evaluation before remaining enrollment gates): winner=${cand.winner_id} on ${cand.instrument_id} ` +
        `has ${modelFloorRisk.reason} (sl_ticks=${modelFloorRisk.sl_ticks ?? 'NULL'} floor=${modelFloorRisk.floor ?? 'UNKNOWN'}). ` +
        `Broker stop-through-market rejection risk remains observable and nonblocking; this candidate may still be skipped by configured stop/quantity/session or other readiness gates.`,
      );
    }
  }

  // Issue #630 — AUTHORITATIVE vintage gate. tryEnrollOne is the choke point every
  // AUTOMATED NEW-enrollment path routes through (legacy diversified picker, archetype
  // coverage, rotate, auto-bump), so re-checking HERE — against a FRESH DB read of the
  // winner's session columns and a FRESH MAX(session_grid_version), NOT the candidate's
  // carried fields — makes the vintage guard impossible to bypass from those callers.
  // (The MANUAL operator overrides `--re-enroll` (reEnrollOne) and
  // `enroll-verification-cohort` deliberately do NOT route through here: each re-enrolls
  // a SPECIFIC operator-named winner — a retired-but-vetted seat / a deliberately-pinned
  // verification cohort the picker must IGNORE — which is outside the automated
  // NEW-enrollment scope this gate governs. They are intentional, not bypasses.)
  // Only engages with --session-aware.
  if (opts.sessionAware) {
    const sv = await sql<{ best_session: string | null; session_scored_at: Date | null; session_grid_version: number | null; cur: number | null }[]>`
      SELECT w.best_session                                              AS best_session,
             w.session_scored_at                                         AS session_scored_at,
             w.session_grid_version                                      AS session_grid_version,
             (SELECT MAX(session_grid_version) FROM winners WHERE session_grid_version IS NOT NULL) AS cur
        FROM winners w
       WHERE w.id = ${cand.winner_id}
    `;
    const row = sv[0];
    const reason = tryEnrollSessionReason(
      { sessionAware: opts.sessionAware, excludeAsia: opts.excludeAsia },
      row
        ? {
            best_session: row.best_session,
            session_scored_at: row.session_scored_at,
            session_grid_version: row.session_grid_version,
            currentVintage: row.cur === null ? null : Number(row.cur),
          }
        : undefined,
    );
    if (reason) {
      return { firm, phase, winner_id: cand.winner_id, sim_account_id: -1, bench_row_id: -1, status: 'skipped', reason };
    }
  }

  // Already-enrolled-for-firm check. Partial unique idx_bench_unique_active covers
  // (winner_id, firm) WHERE status IN ('testing','graduated') — per PRD §8.5 a single
  // bench seat tests BOTH eval and PA phases. The enrollment loop runs phase-eval and
  // phase-pa sequentially; the second pass would otherwise hit the unique constraint
  // when fetchTopCandidates returns the same top winners for both phases (which is
  // correct now that scoring is firm-agnostic, pending F5 firm-specific scoring).
  const already = await sql<{ exists: boolean }[]>`
    SELECT EXISTS (
      SELECT 1 FROM forward_test_bench
      WHERE winner_id = ${cand.winner_id}
        AND firm = ${firm}
        AND status IN ('testing','graduated')
    ) AS exists
  `;
  if (already[0]?.exists === true) {
    return { firm, phase, winner_id: cand.winner_id, sim_account_id: -1, bench_row_id: -1, status: 'skipped', reason: 'already_enrolled_for_firm' };
  }

  const crossFirmDuplicate = await sql<{ exists: boolean }[]>`
    SELECT EXISTS (
      SELECT 1 FROM forward_test_bench
      WHERE winner_id = ${cand.winner_id}
        AND status IN ('testing','graduated')
    ) AS exists
  `;
  if (crossFirmDuplicate[0]?.exists === true) {
    return { firm, phase, winner_id: cand.winner_id, sim_account_id: -1, bench_row_id: -1, status: 'skipped', reason: 'cross_firm_duplicate_winner' };
  }

  const zombieEnabledSeat = await sql<{ exists: boolean }[]>`
    SELECT EXISTS (
      SELECT 1 FROM live_strategies
      WHERE winner_id = ${cand.winner_id}
        AND role = 'bench'
        AND is_enabled = true
    ) AS exists
  `;
  if (zombieEnabledSeat[0]?.exists === true) {
    return { firm, phase, winner_id: cand.winner_id, sim_account_id: -1, bench_row_id: -1, status: 'skipped', reason: 'zombie_enabled_seat' };
  }

  const laneCap = await checkExactTargetLaneCap(sql, cand.winner_id);
  if (!laneCap.ok) {
    return { firm, phase, winner_id: cand.winner_id, sim_account_id: -1, bench_row_id: -1, status: 'skipped', reason: laneCap.reason };
  }

  try {
    await assertNoLookAheadLeakage(sql, cand.winner_id);
    await assertNoContractRoll(sql, cand.instrument_id, opts.allowRollTest);
  } catch (e) {
    return { firm, phase, winner_id: cand.winner_id, sim_account_id: -1, bench_row_id: -1, status: 'skipped', reason: (e as Error).message };
  }

  // Predicate guards (instrument active, not blown recently, not live on real account, free seat).
  if (!(await isInstrumentActive(sql, cand.instrument_id))) {
    return { firm, phase, winner_id: cand.winner_id, sim_account_id: -1, bench_row_id: -1, status: 'skipped', reason: 'instrument_inactive' };
  }
  if (await blownRecently(sql, cand.winner_id, 30)) {
    return { firm, phase, winner_id: cand.winner_id, sim_account_id: -1, bench_row_id: -1, status: 'skipped', reason: 'blown_within_30d' };
  }
  if (await isLiveOnRealAccount(sql, cand.winner_id)) {
    return { firm, phase, winner_id: cand.winner_id, sim_account_id: -1, bench_row_id: -1, status: 'skipped', reason: 'live_on_real_account' };
  }
  const seat = enrollmentOptions.seat ?? await findFreeBenchSeat(sql);
  if (seat === null) {
    return { firm, phase, winner_id: cand.winner_id, sim_account_id: -1, bench_row_id: -1, status: 'skipped', reason: 'no_free_bench_seat' };
  }
  // Keep dry-runs subject to the same real-account safety proof as live writes.
  await assertNotLiveOnRealAccount(sql, seat);

  if (opts.dryRun) {
    emitDrySql(opts, 'ENROLL bench row + enable bench live_strategy', { firm, phase, winner_id: cand.winner_id, sim_account_id: seat });
    return {
      firm, phase, winner_id: cand.winner_id, sim_account_id: seat, bench_row_id: -1,
      status: 'enrolled', reason: 'dry-run',
      ...(modelFloorRisk === undefined ? {} : { model_floor_risk: modelFloorRisk }),
    };
  }

  const benchRowId = await enrollCandidateIntoVerifiedFreeSeat(sql, cand, firm, seat, enrollmentOptions);

  return {
    firm, phase, winner_id: cand.winner_id, sim_account_id: seat, bench_row_id: benchRowId,
    status: 'enrolled',
    ...(modelFloorRisk === undefined ? {} : { model_floor_risk: modelFloorRisk }),
  };
}

interface VerificationSeat {
  id: number;
  name: string;
}

async function runEnrollVerificationCohort(sql: Sql, opts: CliOptions, summary: RefreshSummary): Promise<number> {
  const winnerIds = opts.verificationCohortWinners;
  if (winnerIds.length === 0) {
    process.stderr.write('refresh_bench: enroll-verification-cohort requires --winners <uuid,uuid,...>\n');
    return 2;
  }

  // Snapshot enrollments length so the end-of-run tally counts only THIS command's rows.
  const enrollBaseline = summary.enrollments.length;

  const contractSize = opts.verificationCohortContractSize ?? 1;
  const dll: number | null = opts.verificationCohortDll ?? null;
  const maxdd: number | null = opts.verificationCohortMaxdd ?? null;
  const accountPattern = opts.verificationCohortAccountPattern;
  const firm = await resolveVerificationCohortFirm(sql, opts);
  if (firm === null) {
    process.stderr.write('refresh_bench: enroll-verification-cohort refused — no enabled forward_test_config firm found; pass --firm\n');
    return 2;
  }

  let seats: VerificationSeat[];
  try {
    seats = await loadEligibleVerificationSeats(sql, accountPattern);
  } catch (e) {
    summary.errors.push(`enroll-verification-cohort seat lookup failed: ${(e as Error).message}`);
    return 5;
  }
  let nextSeatIndex = 0;

  for (const winnerId of winnerIds) {
    try {
      const alreadyPinned = await isAlreadyPinnedEnrolled(sql, winnerId);
      if (alreadyPinned) {
        const res: EnrollmentResult = { firm, phase: 'eval', winner_id: winnerId, sim_account_id: -1, bench_row_id: -1, status: 'skipped', reason: 'already_pinned_enrolled' };
        summary.enrollments.push(res);
        process.stdout.write(`verification-cohort skip winner=${winnerId} reason=already_pinned_enrolled\n`);
        continue;
      }

      const alreadyActive = await sql<{ exists: boolean }[]>`
        SELECT EXISTS (
          SELECT 1 FROM forward_test_bench
          WHERE winner_id = ${winnerId}
            AND status IN ('testing','graduated')
        ) AS exists
      `;
      if (alreadyActive[0]?.exists === true) {
        const res: EnrollmentResult = { firm, phase: 'eval', winner_id: winnerId, sim_account_id: -1, bench_row_id: -1, status: 'skipped', reason: 'already_active_unpinned' };
        summary.enrollments.push(res);
        process.stdout.write(`verification-cohort skip winner=${winnerId} reason=already_active_unpinned\n`);
        continue;
      }

      if (await isLiveOnRealAccount(sql, winnerId)) {
        const res: EnrollmentResult = { firm, phase: 'eval', winner_id: winnerId, sim_account_id: -1, bench_row_id: -1, status: 'skipped', reason: 'live_on_real_account' };
        summary.enrollments.push(res);
        process.stdout.write(`verification-cohort skip winner=${winnerId} reason=live_on_real_account\n`);
        continue;
      }

      const cand = await fetchWinnerSnapshot(sql, winnerId, firm, 'eval');
      if (cand === null) {
        const res: EnrollmentResult = { firm, phase: 'eval', winner_id: winnerId, sim_account_id: -1, bench_row_id: -1, status: 'skipped', reason: 'winner_snapshot_not_found' };
        summary.enrollments.push(res);
        process.stdout.write(`verification-cohort skip winner=${winnerId} reason=winner_snapshot_not_found\n`);
        continue;
      }
      if (!(cand.backtest_expectancy_per_trade > 0)) {
        const res: EnrollmentResult = { firm, phase: 'eval', winner_id: winnerId, sim_account_id: -1, bench_row_id: -1, status: 'skipped', reason: 'bt_expectancy_non_positive' };
        summary.enrollments.push(res);
        process.stdout.write(`verification-cohort skip winner=${winnerId} reason=bt_expectancy_non_positive\n`);
        continue;
      }
      if (!cand.backtest_training_end_date) {
        const res: EnrollmentResult = { firm, phase: 'eval', winner_id: winnerId, sim_account_id: -1, bench_row_id: -1, status: 'skipped', reason: 'missing_training_end_date' };
        summary.enrollments.push(res);
        process.stdout.write(`verification-cohort skip winner=${winnerId} reason=missing_training_end_date\n`);
        continue;
      }

      try {
        await assertNoLookAheadLeakage(sql, winnerId);
        await assertNoContractRoll(sql, cand.instrument_id, opts.allowRollTest);
      } catch (e) {
        const reason = (e as Error).message;
        const res: EnrollmentResult = { firm, phase: 'eval', winner_id: winnerId, sim_account_id: -1, bench_row_id: -1, status: 'skipped', reason };
        summary.enrollments.push(res);
        process.stdout.write(`verification-cohort skip winner=${winnerId} reason=${reason}\n`);
        continue;
      }
      if (!(await isInstrumentActive(sql, cand.instrument_id))) {
        const res: EnrollmentResult = { firm, phase: 'eval', winner_id: winnerId, sim_account_id: -1, bench_row_id: -1, status: 'skipped', reason: 'instrument_inactive' };
        summary.enrollments.push(res);
        process.stdout.write(`verification-cohort skip winner=${winnerId} reason=instrument_inactive\n`);
        continue;
      }
      if (await blownRecently(sql, winnerId, 30)) {
        const res: EnrollmentResult = { firm, phase: 'eval', winner_id: winnerId, sim_account_id: -1, bench_row_id: -1, status: 'skipped', reason: 'blown_within_30d' };
        summary.enrollments.push(res);
        process.stdout.write(`verification-cohort skip winner=${winnerId} reason=blown_within_30d\n`);
        continue;
      }
      // Issue #653 — fresh floor evidence is a broker-rejection-risk diagnostic,
      // not a refusal to activate this explicitly authorized cohort strategy.
      const modelFloorRisk = modelFloorRiskDiagnostic(await checkSlFloor(sql, winnerId));
      if (modelFloorRisk !== undefined) {
        console.warn(
          `⚠️  [#653] WARNING model-floor risk (verification-cohort candidate evaluation before remaining enrollment gates): winner=${winnerId} ` +
          `has ${modelFloorRisk.reason} (sl_ticks=${modelFloorRisk.sl_ticks ?? 'NULL'} floor=${modelFloorRisk.floor ?? 'UNKNOWN'}). ` +
          `Broker stop-through-market rejection risk remains observable and nonblocking; this candidate may still be skipped by later readiness gates.`,
        );
      }

      const laneCap = await checkExactTargetLaneCap(sql, winnerId);
      if (!laneCap.ok) {
        const res: EnrollmentResult = { firm, phase: 'eval', winner_id: winnerId, sim_account_id: -1, bench_row_id: -1, status: 'skipped', reason: laneCap.reason };
        summary.enrollments.push(res);
        process.stdout.write(`verification-cohort skip winner=${winnerId} reason=${laneCap.reason}\n`);
        continue;
      }

      const seat = seats[nextSeatIndex] ?? null;
      if (seat === null) {
        const res: EnrollmentResult = { firm, phase: 'eval', winner_id: winnerId, sim_account_id: -1, bench_row_id: -1, status: 'skipped', reason: 'no_free_bench_seat' };
        summary.enrollments.push(res);
        process.stdout.write(`verification-cohort skip winner=${winnerId} reason=no_free_bench_seat\n`);
        continue;
      }
      nextSeatIndex += 1;

      await assertNotLiveOnRealAccount(sql, seat.id);
      const flat = await assertFlatMaster(sql, seat.id);
      if (flat.deferred) {
        const reason = `open_position ${flat.reason ?? 'unknown'}`;
        const res: EnrollmentResult = { firm, phase: 'eval', winner_id: winnerId, sim_account_id: seat.id, bench_row_id: -1, status: 'deferred', reason };
        summary.enrollments.push(res);
        process.stdout.write(`verification-cohort defer winner=${winnerId} seat=${seat.id} reason=${reason}\n`);
        continue;
      }

      if (opts.dryRun) {
        emitDrySql(opts, 'ENROLL verification cohort', {
          firm,
          winner_id: winnerId,
          sim_account_id: seat.id,
          account_name: seat.name,
          contract_size: contractSize,
          daily_loss_limit: dll,
          max_drawdown: maxdd,
          verification_pin: true,
        });
        const res: EnrollmentResult = {
          firm, phase: 'eval', winner_id: winnerId, sim_account_id: seat.id, bench_row_id: -1,
          status: 'enrolled', reason: 'dry-run',
          ...(modelFloorRisk === undefined ? {} : { model_floor_risk: modelFloorRisk }),
        };
        summary.enrollments.push(res);
        process.stdout.write(`verification-cohort dry-run winner=${winnerId} firm=${firm} seat=${seat.id}\n`);
        continue;
      }

      const benchRowId = await enrollCandidateIntoVerifiedFreeSeat(sql, cand, firm, seat.id, {
        verificationPin: true,
        contractSize,
        dailyLossLimit: dll,
        maxDrawdown: maxdd,
      });

      const res: EnrollmentResult = {
        firm, phase: 'eval', winner_id: winnerId, sim_account_id: seat.id, bench_row_id: benchRowId,
        status: 'enrolled',
        ...(modelFloorRisk === undefined ? {} : { model_floor_risk: modelFloorRisk }),
      };
      summary.enrollments.push(res);
      process.stdout.write(`verification-cohort enrolled winner=${winnerId} firm=${firm} bench_row=${benchRowId} seat=${seat.id}\n`);
    } catch (e) {
      pushRowError(summary, `enroll-verification-cohort winner_id=${winnerId}`, e);
      process.stderr.write(`refresh_bench: enroll-verification-cohort winner=${winnerId} skipped: ${(e as Error).message}\n`);
    }
  }

  // F1/F2 (silent-failure-hunter, PR #555): an enroll run where 0-of-N winners actually seat
  // must NOT report success — the archetype verifier would then silently never reach its
  // >=3-distinct-seat quorum. Emit a loud aggregate tally and return non-zero on ANY shortfall
  // (a winner neither newly-enrolled nor already-pinned). `already_pinned_enrolled` is the only
  // legitimate no-op; dry-run rows carry status 'enrolled', so dry-runs still exit 0.
  const cohortRows = summary.enrollments.slice(enrollBaseline);
  const enrolledCount = cohortRows.filter((r) => r.status === 'enrolled').length;
  const alreadyPinned = cohortRows.filter((r) => r.status === 'skipped' && r.reason === 'already_pinned_enrolled').length;
  const deferredCount = cohortRows.filter((r) => r.status === 'deferred').length;
  const skippedCount = cohortRows.filter((r) => r.status === 'skipped' && r.reason !== 'already_pinned_enrolled').length;
  const noSeatCount = cohortRows.filter((r) => r.reason === 'no_free_bench_seat').length;
  const requested = winnerIds.length;
  const accountedFor = enrolledCount + alreadyPinned;
  process.stdout.write(
    `verification-cohort SUMMARY requested=${requested} enrolled=${enrolledCount} ` +
    `already_pinned=${alreadyPinned} skipped=${skippedCount} deferred=${deferredCount} no_seat=${noSeatCount}\n`,
  );

  if (summary.errors.length > 0) return 5;
  if (accountedFor < requested) {
    process.stderr.write(
      `refresh_bench: enroll-verification-cohort INCOMPLETE — ${requested - accountedFor} of ${requested} ` +
      `winner(s) not seated (enrolled=${enrolledCount} already_pinned=${alreadyPinned}); see skip/defer reasons above\n`,
    );
    return 6;
  }
  return 0;
}

async function resolveVerificationCohortFirm(sql: Sql, opts: CliOptions): Promise<string | null> {
  if (opts.firm !== null) return opts.firm;
  const rows = await sql<{ firm: string }[]>`
    SELECT firm FROM forward_test_config
    WHERE enabled = true
    ORDER BY firm
    LIMIT 1
  `;
  return rows[0]?.firm ?? null;
}

export async function loadEligibleVerificationSeats(sql: Sql, accountPattern: string | null): Promise<VerificationSeat[]> {
  const rows = await sql<{ id: number; name: string }[]>`
    SELECT sa.id, sa.name FROM sim_accounts sa
    WHERE sa.role = 'bench' AND sa.is_active = true
      ${accountPattern === null ? sql`` : sql`AND sa.name LIKE ${accountPattern + '%'}`}
      AND NOT EXISTS (
        SELECT 1 FROM forward_test_bench b
        WHERE b.sim_account_id = sa.id AND b.status IN ('testing','graduated')
      )
      -- Match the write-time occupancy check, including in-place promotions.
      -- NOT EXISTS also avoids a NULL ledger account poisoning every free seat.
      AND NOT EXISTS (
        SELECT 1 FROM live_strategies ls
        WHERE ls.sim_account_id = sa.id AND ls.is_enabled = true
      )
    ORDER BY sa.id
  `;
  return rows.map((row): VerificationSeat => ({ id: row.id, name: row.name }));
}

interface CoverageAttributionFirm {
  firm: string;
  activeBenchRows: number;
}

/**
 * Coverage enrollment needs a real config-backed firm for the FK, but attribution
 * is deliberately decoupled from capacity. Least-loaded labeling only keeps reports
 * even; it must never reject or reorder a globally ranked coverage pick.
 */
async function loadCoverageAttributionFirms(sql: Sql, firmFilter: string | null): Promise<CoverageAttributionFirm[]> {
  return sql<CoverageAttributionFirm[]>`
    SELECT cfg.firm, COUNT(b.id)::int AS "activeBenchRows"
      FROM forward_test_config cfg
      LEFT JOIN forward_test_bench b
        ON b.firm = cfg.firm
       AND b.status IN ('testing', 'graduated')
     WHERE cfg.enabled = true
       ${firmFilter === null ? sql`` : sql`AND cfg.firm = ${firmFilter}`}
     GROUP BY cfg.firm
     ORDER BY cfg.firm
  `;
}

export function pickLeastLoadedAttributionFirm(loads: ReadonlyMap<string, number>): string | null {
  let chosen: string | null = null;
  let chosenLoad = Number.POSITIVE_INFINITY;
  for (const [firm, load] of loads) {
    if (load < chosenLoad || (load === chosenLoad && (chosen === null || firm < chosen))) {
      chosen = firm;
      chosenLoad = load;
    }
  }
  return chosen;
}

async function isAlreadyPinnedEnrolled(sql: Sql, winnerId: string): Promise<boolean> {
  const rows = await sql<{ exists: boolean }[]>`
    SELECT EXISTS (
      SELECT 1 FROM forward_test_bench
      WHERE winner_id = ${winnerId}
        AND status IN ('testing','graduated')
        AND verification_pin = true
    ) AS exists
  `;
  return rows[0]?.exists === true;
}

async function fetchWinnerSnapshot(sql: Sql, winnerId: string, firm: string, phase: Phase): Promise<Candidate | null> {
  const rows = await sql<{
    winner_id: string;
    instrument_id: string;
    strategy_type_id: string;
    backtest_expectancy_per_trade: string | number | null;
    backtest_pa_score_at_enrollment: string | number | null;
    backtest_eval_score_at_enrollment: string | number | null;
    backtest_training_end_date: Date | null;
    expected_weekly_trades: string | number | null;
    score: string | number | null;
    best_session: string | null;
  }[]>`
    SELECT
      w.id                                                        AS winner_id,
      w.instrument_id                                             AS instrument_id,
      w.strategy_type_id                                          AS strategy_type_id,
      CASE WHEN w.trials_at_discovery > 0
           THEN w.net_profit::numeric / w.trials_at_discovery
           ELSE NULL END                                          AS backtest_expectancy_per_trade,
      w.apex_potential_score                                      AS backtest_pa_score_at_enrollment,
      w.apex_potential_score                                      AS backtest_eval_score_at_enrollment,
      r.backtest_end                                              AS backtest_training_end_date,
      COALESCE(w.trades_per_tradeable_day, 0) * 7                 AS expected_weekly_trades,
      w.apex_potential_score                                      AS score,
      w.best_session                                              AS best_session
    FROM winners w
    JOIN runs r ON r.id = w.run_id
                AND r.optimization_mode = w.winner_mode
    WHERE w.id = ${winnerId}
      -- Verification cohort gates on the FT-pipeline edge gate (edge_status = edge_validated),
      -- NOT the legacy discovery status field. edge_validated is exactly what a cohort winner is
      -- forward-tested for (execution fidelity on an already-edge-proven strategy); the legacy
      -- status filter wrongly excluded discovered-but-edge_validated winners (the regular picker
      -- benches discovered-status winners too, so this command was stricter than the picker).
      AND w.edge_status = 'edge_validated'
      AND w.assignment_eligible IS NOT FALSE
      AND w.net_profit > 0
      AND w.trials_at_discovery > 0
      AND w.apex_potential_score IS NOT NULL
      AND r.backtest_end IS NOT NULL
    LIMIT 1
  `;
  const r = rows[0] ?? null;
  if (r === null) return null;
  return {
    winner_id: r.winner_id,
    firm,
    phase,
    backtest_expectancy_per_trade: r.backtest_expectancy_per_trade === null ? 0 : Number(r.backtest_expectancy_per_trade),
    backtest_pa_score_at_enrollment: r.backtest_pa_score_at_enrollment === null ? null : Number(r.backtest_pa_score_at_enrollment),
    backtest_eval_score_at_enrollment: r.backtest_eval_score_at_enrollment === null ? null : Number(r.backtest_eval_score_at_enrollment),
    backtest_training_end_date: r.backtest_training_end_date === null ? '' : r.backtest_training_end_date.toISOString().slice(0, 10),
    expected_weekly_trades: r.expected_weekly_trades === null ? null : Number(r.expected_weekly_trades),
    instrument_id: r.instrument_id,
    strategy_type_id: r.strategy_type_id,
    score: r.score === null ? 0 : Number(r.score),
    best_session: r.best_session,
  };
}

async function fetchTopCandidates(sql: Sql, firm: string, phase: Phase, gate: SessionGate | null = null): Promise<Candidate[]> {
  // SCHEMA-REALITY (2026-05-15, issue #259 Phantom-4 close-out + 2026-05-15 hot-fix):
  //
  // 1. Dropped HTTP path to https://ralph.rhds.dev/api/categories/firm/{firm}?phase=... entirely.
  //    The public route is behind Cloudflare Access self-hosted and refresh_bench runs ON dora
  //    anyway — same Postgres, single source of truth, zero auth surface.
  //
  // 2. The PRD §10 ISC-7 originally specified phase1_score/phase2_score columns for ranking. On
  //    dora prod those columns are 0%-populated (72/72 NULL). Real ranking signal is
  //    `apex_potential_score` (100% populated, firm-agnostic apex-style PA viability score —
  //    matches what PROJECTS.md "100 winners scored across 3 firms / apex_pot=100" references).
  //    Same column used for PA and EVAL ranking; firm-specific scoring (Bulenox/Tradeify/MFFU
  //    bench-aware scoring) is the F5 follow-up — not gating seed.
  //
  // 3. `validated_at` and `phase1_score`/`phase2_score` are also unpopulated. The snapshot columns
  //    use `runs.backtest_end` (via JOIN) and `apex_potential_score` as the carry-forward score.
  void firm; void phase; // firm + phase filter is an F5 follow-up; pool size widened for issue #374 diversity picker.
  const rows = await sql<{
    winner_id: string;
    instrument_id: string;
    strategy_type_id: string;
    contract_size: number | null;
    sl_ticks: number | null;
    backtest_expectancy_per_trade: string | number | null;
    backtest_pa_score_at_enrollment: string | number | null;
    backtest_eval_score_at_enrollment: string | number | null;
    backtest_training_end_date: Date | null;
    expected_weekly_trades: string | number | null;
    score: string | number | null;
    best_session: string | null;
    session_scored_at: Date | null;
    session_grid_version: number | null;
  }[]>`
    SELECT
      w.id                                                        AS winner_id,
      w.instrument_id                                             AS instrument_id,
      w.strategy_type_id                                          AS strategy_type_id,
      w.contract_size                                             AS contract_size,
      CASE WHEN jsonb_typeof(w.parameters->'sl_ticks') = 'number'
           THEN (w.parameters->>'sl_ticks')::float
           ELSE NULL END                                          AS sl_ticks,
      CASE WHEN w.trials_at_discovery > 0
           THEN w.net_profit::numeric / w.trials_at_discovery
           ELSE NULL END                                          AS backtest_expectancy_per_trade,
      w.apex_potential_score                                      AS backtest_pa_score_at_enrollment,
      w.apex_potential_score                                      AS backtest_eval_score_at_enrollment,
      r.backtest_end                                              AS backtest_training_end_date,
      COALESCE(w.trades_per_tradeable_day, 0) * 7                 AS expected_weekly_trades,
      w.apex_potential_score                                      AS score,
      w.best_session                                              AS best_session,
      w.session_scored_at                                         AS session_scored_at,
      w.session_grid_version                                      AS session_grid_version
    FROM winners w
    JOIN runs r ON r.id = w.run_id
                AND r.optimization_mode = w.winner_mode
    WHERE w.status IN ('validated','deployed')
      AND w.net_profit > 0
      AND w.trials_at_discovery > 0
      AND w.apex_potential_score IS NOT NULL
      AND r.backtest_end IS NOT NULL
      -- Issue #630 vintage gate (pool shaping; mirrors sessionEnrollIneligibleReason).
      -- When gate is null the bound literal makes this a boolean no-op (TRUE OR x ≡ TRUE),
      -- so non-session-aware runs draw the identical pool as before. When gate is set,
      -- only winners scored at the CURRENT vintage survive into the top-N pool (so the
      -- LIMIT is not starved by stale/unscored winners ranked above eligible ones).
      AND (${gate === null}
           OR (w.session_scored_at IS NOT NULL
               AND w.best_session IS NOT NULL
               AND w.session_grid_version = ${gate?.currentVintage ?? null}
               AND (${!(gate?.excludeAsia ?? false)} OR w.best_session <> 'ASIA')))
    ORDER BY w.apex_potential_score DESC NULLS LAST, w.id ASC
    LIMIT ${DIVERSITY_CANDIDATE_POOL_SIZE}
  `;
  return rows.map((r): Candidate => ({
    winner_id: r.winner_id,
    firm,
    phase,
    backtest_expectancy_per_trade: r.backtest_expectancy_per_trade === null ? 0 : Number(r.backtest_expectancy_per_trade),
    backtest_pa_score_at_enrollment: r.backtest_pa_score_at_enrollment === null ? null : Number(r.backtest_pa_score_at_enrollment),
    backtest_eval_score_at_enrollment: r.backtest_eval_score_at_enrollment === null ? null : Number(r.backtest_eval_score_at_enrollment),
    backtest_training_end_date: r.backtest_training_end_date === null ? '' : r.backtest_training_end_date.toISOString().slice(0, 10),
    expected_weekly_trades: r.expected_weekly_trades === null ? null : Number(r.expected_weekly_trades),
    instrument_id: r.instrument_id,
    strategy_type_id: r.strategy_type_id,
    score: r.score === null ? 0 : Number(r.score),
    best_session: r.best_session,
    session_scored_at: r.session_scored_at === null ? null : r.session_scored_at.toISOString(),
    session_grid_version: r.session_grid_version,
    archetype_key: deriveArchetypeKey(r.instrument_id, r.contract_size, r.strategy_type_id, r.sl_ticks),
  }));
}

// ============================================================================
// ISSUE #374 — DIVERSIFIED PICKER
//
// Walks score-ranked candidates and enforces:
//   * One winner per firm-bench (no duplicates across seats).
//   * Per-instrument count <= ceil(0.20 * target), floor 1.
//   * Per-strategy-type count <= ceil(0.25 * target), floor 1.
// Counts are seeded with the firm's *current* active bench composition so a
// partial fill respects what's already enrolled.
//
// Pre-existing winners (and the diversity counts they contribute) come from
// the caller (loadCurrentBenchDiversity). The picker returns up to `slotsToFill`
// candidates ordered by score, plus a structured rejection log for dry-run
// reporting + strict-mode failure diagnostics.
// ============================================================================

export interface DiversitySnapshot {
  // Winners (winner_id) currently in firm's testing/graduated bench.
  enrolledWinnerIds: Set<string>;
  // Counts per instrument / strategy_type across firm's active bench.
  instrumentCount: Map<string, number>;
  strategyTypeCount: Map<string, number>;
  // Active bench rows (used for instrument + strategy_type breakdown reporting).
  benchRows: Array<{ winner_id: string; instrument_id: string; strategy_type_id: string }>;
}

interface DiversityRejection {
  winner_id: string;
  instrument_id: string;
  strategy_type_id: string;
  score: number;
  // 'duplicate_winner'            → already enrolled on THIS firm's bench (per-firm dedup, issue #374).
  // 'cross_firm_duplicate_winner' → already enrolled on ANOTHER firm's bench, or already picked for an
  //                                 earlier firm in this same refresh run (cross-firm dedup, issue #406).
  // SessionIneligibleReason members → issue #630 vintage gate (only when a sessionGate is
  // passed). Listed explicitly here AND named as SessionIneligibleReason; keep in sync.
  reason:
    | 'duplicate_winner'
    | 'cross_firm_duplicate_winner'
    | 'instrument_cap'
    | 'strategy_type_cap'
    | SessionIneligibleReason;
}

export interface DiversityPickResult {
  picked: Candidate[];
  rejected: DiversityRejection[];
  instrumentCap: number;
  strategyTypeCap: number;
  targetBenchSize: number;
  // Final composition after applying the picks ON TOP of the existing bench.
  projectedUniqueWinners: number;
  projectedUniqueInstruments: number;
  projectedUniqueStrategyTypes: number;
}

async function loadCurrentBenchDiversity(sql: Sql, firm: string): Promise<DiversitySnapshot> {
  const rows = await sql<{ winner_id: string; instrument_id: string | null; strategy_type_id: string | null; verification_pin: boolean }[]>`
    SELECT b.winner_id,
           w.instrument_id     AS instrument_id,
           w.strategy_type_id  AS strategy_type_id,
           b.verification_pin  AS verification_pin
      FROM forward_test_bench b
      JOIN winners w ON w.id = b.winner_id
     WHERE b.firm = ${firm}
       AND b.status IN ('testing','graduated')
  `;
  const snap: DiversitySnapshot = {
    enrolledWinnerIds: new Set<string>(),
    instrumentCount: new Map<string, number>(),
    strategyTypeCount: new Map<string, number>(),
    benchRows: [],
  };
  for (const r of rows) {
    snap.enrolledWinnerIds.add(r.winner_id);
    // Verification-pinned rows still seed winner dedup, but they do not consume
    // instrument/strategy diversity cap budget for the daily picker.
    if (r.verification_pin === true) continue;
    const inst = r.instrument_id ?? '__unknown__';
    const st = r.strategy_type_id ?? '__unknown__';
    snap.instrumentCount.set(inst, (snap.instrumentCount.get(inst) ?? 0) + 1);
    snap.strategyTypeCount.set(st, (snap.strategyTypeCount.get(st) ?? 0) + 1);
    snap.benchRows.push({ winner_id: r.winner_id, instrument_id: inst, strategy_type_id: st });
  }
  return snap;
}

/**
 * Issue #406 — cross-firm dedup.
 *
 * `crossFirmEnrolledWinnerIds` is an OPTIONAL set of winner_ids already enrolled
 * on (or already picked for) ANY firm's bench during this refresh run. When the
 * picker is driven from the per-firm `for (const cfg of cfgs)` loop, the caller
 * seeds this set once (from ALL firms' active bench rows) and threads the SAME
 * Set into every per-firm `pickDiversifiedCandidates` call. The picker mutates it
 * in place as it accepts candidates, so a global top-scorer that qualified for an
 * earlier firm is rejected as `cross_firm_duplicate_winner` for every later firm —
 * producing a bench of UNIQUE winners across firms instead of N byte-identical
 * clones (root cause: the per-firm `enrolledWinnerIds` snapshot had zero cross-firm
 * awareness, so the global #1 winner was independently enrolled by all 6 firms).
 *
 * When the parameter is omitted the picker behaves exactly as the issue-#374
 * per-firm picker did (back-compat for the pure unit-test call sites).
 */
export function pickDiversifiedCandidates(
  candidates: Candidate[],
  snap: DiversitySnapshot,
  slotsToFill: number,
  targetBenchSize: number,
  crossFirmEnrolledWinnerIds?: Set<string>,
  // Issue #630 — when present, a winner that is not current-vintage (or ASIA when
  // excluded) is rejected BEFORE the diversity caps so a stale/unscored winner can
  // never consume a seat. Absent → no session gate (default, pre-#630 behavior).
  sessionGate?: SessionGate | null,
): DiversityPickResult {
  const instrumentCap = Math.max(1, Math.ceil(DIVERSITY_INSTRUMENT_CAP_FRACTION * targetBenchSize));
  const strategyTypeCap = Math.max(1, Math.ceil(DIVERSITY_STRATEGY_TYPE_CAP_FRACTION * targetBenchSize));

  // Mutable working copies seeded with existing bench counts.
  const enrolledIds = new Set(snap.enrolledWinnerIds);
  const instCount = new Map(snap.instrumentCount);
  const stCount = new Map(snap.strategyTypeCount);
  // Cross-firm accumulator: caller-owned and mutated in place so picks persist
  // across per-firm iterations. Absent → cross-firm dedup is a no-op.
  const crossFirm = crossFirmEnrolledWinnerIds ?? null;

  const picked: Candidate[] = [];
  const rejected: DiversityRejection[] = [];

  for (const c of candidates) {
    if (picked.length >= slotsToFill) break;
    // Issue #630 vintage gate (FIRST check — a stale/unscored/ASIA winner is never a
    // valid pick regardless of diversity headroom). Per-winner predicate, so this never
    // compares two candidates' vintages (AC3). Mirrors the SQL pool filter + the
    // tryEnrollOne authoritative re-check; sessionEnrollIneligibleReason is the one
    // shared source of truth for all three.
    if (sessionGate) {
      const ineligible = sessionEnrollIneligibleReason(c, sessionGate);
      if (ineligible) {
        rejected.push({
          winner_id: c.winner_id,
          instrument_id: c.instrument_id,
          strategy_type_id: c.strategy_type_id,
          score: c.score,
          reason: ineligible, // SessionIneligibleReason ⊆ DiversityRejection['reason'] — no cast needed.
        });
        continue;
      }
    }
    if (enrolledIds.has(c.winner_id)) {
      rejected.push({
        winner_id: c.winner_id,
        instrument_id: c.instrument_id,
        strategy_type_id: c.strategy_type_id,
        score: c.score,
        reason: 'duplicate_winner',
      });
      continue;
    }
    if (crossFirm !== null && crossFirm.has(c.winner_id)) {
      rejected.push({
        winner_id: c.winner_id,
        instrument_id: c.instrument_id,
        strategy_type_id: c.strategy_type_id,
        score: c.score,
        reason: 'cross_firm_duplicate_winner',
      });
      continue;
    }
    if ((instCount.get(c.instrument_id) ?? 0) >= instrumentCap) {
      rejected.push({
        winner_id: c.winner_id,
        instrument_id: c.instrument_id,
        strategy_type_id: c.strategy_type_id,
        score: c.score,
        reason: 'instrument_cap',
      });
      continue;
    }
    if ((stCount.get(c.strategy_type_id) ?? 0) >= strategyTypeCap) {
      rejected.push({
        winner_id: c.winner_id,
        instrument_id: c.instrument_id,
        strategy_type_id: c.strategy_type_id,
        score: c.score,
        reason: 'strategy_type_cap',
      });
      continue;
    }
    // Accept.
    picked.push(c);
    enrolledIds.add(c.winner_id);
    // Register cross-firm so subsequent firms in this run cannot re-pick this winner.
    if (crossFirm !== null) crossFirm.add(c.winner_id);
    instCount.set(c.instrument_id, (instCount.get(c.instrument_id) ?? 0) + 1);
    stCount.set(c.strategy_type_id, (stCount.get(c.strategy_type_id) ?? 0) + 1);
  }

  return {
    picked,
    rejected,
    instrumentCap,
    strategyTypeCap,
    targetBenchSize,
    projectedUniqueWinners: enrolledIds.size,
    projectedUniqueInstruments: instCount.size,
    projectedUniqueStrategyTypes: stCount.size,
  };
}

export interface DepthStackPlan {
  reservedTarget: number;
  reservedPicks: Candidate[];
  normalPicks: Candidate[];
  // Reserved capacity that had no near-verified, cap-compliant candidate. It is
  // handed straight to the normal picker rather than left as an empty seat.
  spillover: number;
}

function sortedCandidates(candidates: Candidate[]): Candidate[] {
  return [...candidates].sort((a, b) => {
    if (b.score !== a.score) return b.score - a.score;
    return a.winner_id.localeCompare(b.winner_id);
  });
}

function snapshotWithPicks(snap: DiversitySnapshot, picks: Candidate[]): DiversitySnapshot {
  const next: DiversitySnapshot = {
    enrolledWinnerIds: new Set(snap.enrolledWinnerIds),
    instrumentCount: new Map(snap.instrumentCount),
    strategyTypeCount: new Map(snap.strategyTypeCount),
    benchRows: [...snap.benchRows],
  };
  for (const pick of picks) {
    next.enrolledWinnerIds.add(pick.winner_id);
    next.instrumentCount.set(pick.instrument_id, (next.instrumentCount.get(pick.instrument_id) ?? 0) + 1);
    next.strategyTypeCount.set(pick.strategy_type_id, (next.strategyTypeCount.get(pick.strategy_type_id) ?? 0) + 1);
    next.benchRows.push({
      winner_id: pick.winner_id,
      instrument_id: pick.instrument_id,
      strategy_type_id: pick.strategy_type_id,
    });
  }
  return next;
}

/**
 * Issue #988 — pure bounded depth-stack planner.
 *
 * It reserves floor(35% of currently-open seats) for archetypes whose latest
 * shadow snapshot is near verified, applies BOTH the normal full-bench caps and
 * the smaller reserved-slice caps, then sends every unused reserved seat to the
 * unchanged diversified picker. Inputs are never mutated; callers decide when a
 * resulting plan is entered in the shared cross-firm ledger.
 */
export function planDepthStackEnrollment(input: {
  candidates: Candidate[];
  snap: DiversitySnapshot;
  slotsToFill: number;
  targetBenchSize: number;
  nearVerified: ReadonlyMap<string, NearVerifiedArchetype>;
  crossFirmEnrolledWinnerIds?: ReadonlySet<string>;
  sessionGate?: SessionGate | null;
}): DepthStackPlan {
  const slotsToFill = Math.max(0, input.slotsToFill);
  const reservedTarget = Math.min(
    slotsToFill,
    Math.floor(slotsToFill * DEPTH_STACK_RESERVED_FRACTION),
  );
  const ranked = sortedCandidates(input.candidates);
  const fullInstrumentCap = Math.max(1, Math.ceil(DIVERSITY_INSTRUMENT_CAP_FRACTION * input.targetBenchSize));
  const fullStrategyTypeCap = Math.max(1, Math.ceil(DIVERSITY_STRATEGY_TYPE_CAP_FRACTION * input.targetBenchSize));
  const reservedInstrumentCap = Math.max(1, Math.ceil(DIVERSITY_INSTRUMENT_CAP_FRACTION * reservedTarget));
  const reservedStrategyTypeCap = Math.max(1, Math.ceil(DIVERSITY_STRATEGY_TYPE_CAP_FRACTION * reservedTarget));

  const usedWinnerIds = new Set(input.snap.enrolledWinnerIds);
  for (const winnerId of input.crossFirmEnrolledWinnerIds ?? []) usedWinnerIds.add(winnerId);
  const fullInstrumentCounts = new Map(input.snap.instrumentCount);
  const fullStrategyTypeCounts = new Map(input.snap.strategyTypeCount);
  const reservedInstrumentCounts = new Map<string, number>();
  const reservedStrategyTypeCounts = new Map<string, number>();
  const reservedPicks: Candidate[] = [];

  for (const candidate of ranked) {
    if (reservedPicks.length >= reservedTarget) break;
    if (!candidate.archetype_key || !input.nearVerified.has(candidate.archetype_key)) continue;
    if (input.sessionGate && sessionEnrollIneligibleReason(candidate, input.sessionGate)) continue;
    if (usedWinnerIds.has(candidate.winner_id)) continue;
    if ((fullInstrumentCounts.get(candidate.instrument_id) ?? 0) >= fullInstrumentCap) continue;
    if ((fullStrategyTypeCounts.get(candidate.strategy_type_id) ?? 0) >= fullStrategyTypeCap) continue;
    if ((reservedInstrumentCounts.get(candidate.instrument_id) ?? 0) >= reservedInstrumentCap) continue;
    if ((reservedStrategyTypeCounts.get(candidate.strategy_type_id) ?? 0) >= reservedStrategyTypeCap) continue;

    reservedPicks.push(candidate);
    usedWinnerIds.add(candidate.winner_id);
    fullInstrumentCounts.set(candidate.instrument_id, (fullInstrumentCounts.get(candidate.instrument_id) ?? 0) + 1);
    fullStrategyTypeCounts.set(candidate.strategy_type_id, (fullStrategyTypeCounts.get(candidate.strategy_type_id) ?? 0) + 1);
    reservedInstrumentCounts.set(candidate.instrument_id, (reservedInstrumentCounts.get(candidate.instrument_id) ?? 0) + 1);
    reservedStrategyTypeCounts.set(candidate.strategy_type_id, (reservedStrategyTypeCounts.get(candidate.strategy_type_id) ?? 0) + 1);
  }

  const normalPicks = pickDiversifiedCandidates(
    ranked,
    snapshotWithPicks(input.snap, reservedPicks),
    slotsToFill - reservedPicks.length,
    input.targetBenchSize,
    usedWinnerIds,
    input.sessionGate ?? null,
  ).picked;

  return {
    reservedTarget,
    reservedPicks,
    normalPicks,
    spillover: reservedTarget - reservedPicks.length,
  };
}

/**
 * reEnrollOne — ISC-50, PRD §9 RE_ENROLL.
 *
 * Operator-driven re-enrollment of a previously retired winner. Uses the original
 * snapshot fields from the most recent retired forward_test_bench row (firm,
 * backtest_expectancy_per_trade, etc.) so the re-enrollment carries the same
 * provenance. Re-runs all enroll-time guards EXCEPT snapshot-freshness — we
 * explicitly want to keep the original snapshot.
 *
 * Issue #630 NOTE: this is a MANUAL operator override of one explicitly-named,
 * already-vetted retired winner — it does NOT route through tryEnrollOne and is
 * INTENTIONALLY NOT subject to the --session-aware vintage gate (which governs the
 * AUTOMATED picker's NEW-enrollment decisions, not a deliberate operator re-enroll of a
 * specific winner). Same posture as `enroll-verification-cohort`. Do not "fix" this by
 * adding the gate — it would block a legitimate operator action.
 *
 * Returns process exit code: 0 success, 3 refused (non-retired row exists or guards failed),
 * 5 internal error.
 */
async function reEnrollOne(sql: Sql, winnerId: string, dryRun: boolean, allowRollTest: boolean): Promise<number> {
  // Step 1: refuse if a non-retired row exists for this winner_id.
  const live = await sql<{ id: number; status: string }[]>`
    SELECT id, status FROM forward_test_bench
    WHERE winner_id = ${winnerId}
      AND status IN ('testing','graduated')
    LIMIT 1
  `;
  if (live.length > 0) {
    process.stderr.write(`refresh_bench: --re-enroll refused — winner ${winnerId} already active (bench_row=${live[0].id}, status=${live[0].status})\n`);
    return 3;
  }

  // Step 2: load most recent retired row.
  const retired = await sql<{
    firm: string;
    backtest_expectancy_per_trade: number;
    backtest_pa_score_at_enrollment: number | null;
    backtest_eval_score_at_enrollment: number | null;
    backtest_training_end_date: Date;
    expected_weekly_trades: number | null;
  }[]>`
    SELECT firm,
           backtest_expectancy_per_trade,
           backtest_pa_score_at_enrollment,
           backtest_eval_score_at_enrollment,
           backtest_training_end_date,
           expected_weekly_trades
    FROM forward_test_bench
    WHERE winner_id = ${winnerId}
      AND status IN ('retired','failed')
    ORDER BY retired_at DESC NULLS LAST
    LIMIT 1
  `;
  if (retired.length === 0) {
    process.stderr.write(`refresh_bench: --re-enroll refused — no retired row found for winner ${winnerId}\n`);
    return 3;
  }
  const r = retired[0];

  // Look up the winner's instrument_id (needed for guards).
  const wRow = await sql<{ instrument_id: string }[]>`
    SELECT instrument_id FROM winners WHERE id = ${winnerId} LIMIT 1
  `;
  if (wRow.length === 0) {
    process.stderr.write(`refresh_bench: --re-enroll refused — winner_id ${winnerId} not found in winners\n`);
    return 3;
  }
  const instrumentId = wRow[0].instrument_id;

  // Issue #653 — fresh floor evidence remains visible but cannot veto an
  // explicitly authorized re-enrollment; all non-model readiness guards below remain.
  {
    const fl = await checkSlFloor(sql, winnerId);
    if (!fl.ok) {
      console.warn(
        `⚠️  [#653] WARNING model-floor risk (re-enrollment candidate evaluation before remaining enrollment gates): winner=${winnerId} ` +
        `has ${fl.reason} (sl_ticks=${fl.slTicks ?? 'NULL'} floor=${fl.floor ?? 'UNKNOWN'}). ` +
        `Broker stop-through-market rejection risk remains observable and nonblocking; this candidate may still be refused by later readiness gates.`,
      );
    }
  }

  // Issue #1214 — per-exact-target four-lane cap (fail-closed). Same posture as the
  // #653 floor above: --re-enroll INSERTs a bench seat + enables a role='bench'
  // live_strategies row WITHOUT routing through tryEnrollOne, so an operator re-enroll
  // onto an already-full exact target would silently recreate the over-capacity state
  // that #1212 had to reconcile by hand. Retire a seat on that target first.
  {
    const laneCap = await checkExactTargetLaneCap(sql, winnerId);
    if (!laneCap.ok) {
      process.stderr.write(`refresh_bench: --re-enroll refused — winner ${winnerId} ${laneCap.reason}: its exact catalog target already holds ${EXACT_TARGET_LANE_CAP} enabled bench lanes; retire a seat on that target first\n`);
      return 3;
    }
  }

  // Step 3: re-run guards.
  try {
    await assertNoLookAheadLeakage(sql, winnerId);
    await assertNoContractRoll(sql, instrumentId, allowRollTest);
  } catch (e) {
    process.stderr.write(`refresh_bench: --re-enroll guard failed: ${(e as Error).message}\n`);
    return 3;
  }
  if (!(await isInstrumentActive(sql, instrumentId))) {
    process.stderr.write(`refresh_bench: --re-enroll refused — instrument ${instrumentId} inactive\n`);
    return 3;
  }
  if (await blownRecently(sql, winnerId, 30)) {
    process.stderr.write(`refresh_bench: --re-enroll refused — winner ${winnerId} on blown-account in last 30d\n`);
    return 3;
  }
  if (await isLiveOnRealAccount(sql, winnerId)) {
    process.stderr.write(`refresh_bench: --re-enroll refused — winner ${winnerId} already live on a real account\n`);
    return 3;
  }

  // Issue #1325 — a winner barred from NEW assignment by hard degradation must not be
  // re-enrolled onto a fresh seat. --re-enroll is exactly a new assignment, and it
  // bypasses the candidate queries that carry this filter.
  {
    const ineligible = await sql<{ reason: string | null }[]>`
      SELECT assignment_ineligible_reason AS reason
        FROM winners WHERE id = ${winnerId} AND assignment_eligible = FALSE
    `;
    if (ineligible.length > 0) {
      process.stderr.write(
        `refresh_bench: --re-enroll refused — winner ${winnerId} is assignment-ineligible (#1325): ` +
        `${ineligible[0].reason ?? 'no reason recorded'}. Restore with ` +
        `restore_winner_assignment_eligibility() if this is deliberate.\n`,
      );
      return 3;
    }
  }

  // Step 4: find seat.
  const seat = await findFreeBenchSeat(sql);
  if (seat === null) {
    process.stderr.write(`refresh_bench: --re-enroll refused — no free bench seat available\n`);
    return 3;
  }
  await assertNotLiveOnRealAccount(sql, seat);

  // Issue #1324 — per-firm instrument ban (fail-closed). Same posture as the #653
  // floor and #1214 lane cap above: --re-enroll INSERTs a bench seat WITHOUT routing
  // through enrollCandidateIntoVerifiedFreeSeat, so the chokepoint gate does not
  // cover it. Checked here, AFTER seat selection, so the seat's real account binding
  // is included — not just the firm recorded on the retired row.
  {
    const banned = await firmInstrumentBlockReason(sql, r.firm, instrumentId, seat);
    if (banned !== null) {
      process.stderr.write(`refresh_bench: --re-enroll refused — winner ${winnerId} on seat ${seat}: ${banned}\n`);
      return 3;
    }
  }

  if (dryRun) {
    // 're_enroll' is not in the Command union; use 'enroll' for the dry-run emitter scaffolding.
    emitDrySql({ command: 'enroll', firm: null, dryRun: true, json: false, confirm: false, allowRollTest, force: false, reEnrollWinnerId: winnerId, maxBenchPerFirm: null, emitTelegram: false, firstRun: false, help: false, targetBenchSize: null, diversificationStrict: false, coverageDisabled: false, coverageQuorum: DEFAULT_COVERAGE_QUORUM, sessionAware: false, excludeAsia: false, wipeBench: false, autoBumpEvict: false, verificationCohortWinners: [], verificationCohortAccountPattern: null, verificationCohortContractSize: null, verificationCohortDll: null, verificationCohortMaxdd: null }, 'RE_ENROLL bench row + bench live_strategy', { firm: r.firm, winner_id: winnerId, sim_account_id: seat });
    return 0;
  }

  // Step 5: transactional INSERT (carry-forward snapshot).
  let benchRowId = -1;
  try {
    await sql.begin(async (tx) => {
      const inserted = await tx<{ id: number }[]>`
        INSERT INTO forward_test_bench (
          winner_id,
          firm,
          sim_account_id,
          status,
          backtest_expectancy_per_trade,
          backtest_pa_score_at_enrollment,
          backtest_eval_score_at_enrollment,
          backtest_training_end_date,
          expected_weekly_trades,
          enrolled_at
        ) VALUES (
          ${winnerId},
          ${r.firm},
          ${seat},
          'testing',
          ${r.backtest_expectancy_per_trade},
          ${r.backtest_pa_score_at_enrollment},
          ${r.backtest_eval_score_at_enrollment},
          ${r.backtest_training_end_date},
          ${r.expected_weekly_trades},
          now()
        )
        RETURNING id
      `;
      benchRowId = inserted[0].id;

      await tx`
        INSERT INTO live_strategies (
          winner_id,
          sim_account_id,
          is_enabled,
          role,
          created_at,
          updated_at
        ) VALUES (
          ${winnerId},
          ${seat},
          true,
          'bench',
          now(),
          now()
        )
        ON CONFLICT (winner_id, sim_account_id) DO UPDATE
          SET is_enabled = EXCLUDED.is_enabled,
              role = EXCLUDED.role,
              updated_at = now()
      `;
    });
  } catch (e) {
    process.stderr.write(`refresh_bench: --re-enroll transactional INSERT failed: ${(e as Error).message}\n`);
    return 5;
  }

  // Step 6: Telegram alert (best-effort).
  await emitTelegramAlert(`Re-enrolled winner ${winnerId} on firm ${r.firm} (bench_row=${benchRowId}, seat=${seat}).`).catch(() => { /* best effort */ });

  process.stdout.write(`re-enrolled winner=${winnerId} firm=${r.firm} bench_row=${benchRowId} seat=${seat}\n`);
  return 0;
}

async function isInstrumentActive(sql: Sql, instrumentId: string): Promise<boolean> {
  const rows = await sql<{ active: boolean }[]>`
    SELECT active FROM instruments WHERE id = ${instrumentId} LIMIT 1
  `;
  return rows[0]?.active === true;
}

async function blownRecently(sql: Sql, winnerId: string, days: number): Promise<boolean> {
  // Gotcha #87: "trades can only be executed by administrators" on Rithmic == BLOWN ACCOUNT.
  // We honor that by trusting prop_farm_accounts.status='blown' + blown_date as the truth;
  // we do NOT chase Rithmic permission-error variants here.
  //
  // Path: prop_farm_accounts.sim_account_id -> live_strategies.sim_account_id -> winner_id.
  // Any live_strategy that EVER ran this winner on a blown account in the last N days flags.
  const rows = await sql<{ exists: boolean }[]>`
    SELECT EXISTS (
      SELECT 1
      FROM prop_farm_accounts pfa
      JOIN live_strategies ls ON ls.sim_account_id = pfa.sim_account_id
      WHERE ls.winner_id = ${winnerId}
        AND pfa.status = 'blown'
        AND pfa.blown_date >= NOW() - (${days}::text || ' days')::interval
    ) AS exists
  `;
  return rows[0]?.exists === true;
}

async function isLiveOnRealAccount(sql: Sql, winnerId: string): Promise<boolean> {
  const rows = await sql<{ exists: boolean }[]>`
    SELECT EXISTS (
      SELECT 1
      FROM live_strategies ls
      JOIN prop_farm_accounts pfa ON pfa.sim_account_id = ls.sim_account_id
      WHERE ls.winner_id = ${winnerId}
        AND pfa.status IN ('pa_active','funded')
    ) AS exists
  `;
  return rows[0]?.exists === true;
}

async function findFreeBenchSeat(sql: Sql): Promise<number | null> {
  // #1778 — seat occupancy is ROLE-AGNOSTIC. The old filter (role = 'bench') made a
  // seat whose enabled occupant had been promoted in place to role='live' invisible:
  // STEP 6 promotion keeps the winner's seat, so the next enrollment double-booked a
  // live trading slot (sids 1105/1204 sharing SimRalph-24 on SI). Any enabled row —
  // live, bench, or test — owns the seat. The DB-level backstop for every writer is
  // the execution-slot collision trigger (#1778 migration).
  const rows = await sql<{ id: number }[]>`
    SELECT id FROM sim_accounts
    WHERE role = 'bench'
      AND id NOT IN (
        SELECT sim_account_id FROM forward_test_bench
        WHERE status IN ('testing','graduated')
          AND sim_account_id IS NOT NULL
      )
      AND id NOT IN (
        SELECT sim_account_id FROM live_strategies
        WHERE is_enabled = true
          AND sim_account_id IS NOT NULL
      )
    ORDER BY id
    LIMIT 1
  `;
  return rows[0]?.id ?? null;
}

// #987 — read-only reconciliation for slow verifying seats whose 90-day matched-trade window
// has fully rolled. This function intentionally issues only SELECT and records operator-facing notes.
async function reportMatchStalenessImpact(sql: Sql, opts: CliOptions, summary: RefreshSummary): Promise<void> {
  const rows = await sql<{ firm: string; n: number }[]>`
    SELECT forward_test_bench.firm, COUNT(*)::int AS n
      FROM forward_test_bench
      JOIN live_strategies ls
        ON ls.sim_account_id = forward_test_bench.sim_account_id
       AND ls.role = 'bench'
       AND ls.winner_id = forward_test_bench.winner_id
       AND ls.is_enabled = true
     WHERE forward_test_bench.status IN ('testing','graduated')
       AND ls.execution_status = 'verifying'
       AND COALESCE(ls.t0_count, 0) = 0
       AND COALESCE(ls.matched_trades, 0) < ${ROTATE_ACCRUE_TARGET_MATCHED}
       AND (CURRENT_DATE - forward_test_bench.enrolled_at::date) > 90
       ${opts.firm ? sql`AND forward_test_bench.firm = ${opts.firm}` : sql``}
     GROUP BY forward_test_bench.firm
     ORDER BY forward_test_bench.firm
  `;
  const total = rows.reduce((count, row) => count + row.n, 0);
  for (const row of rows) {
    summary.rowErrors.push(`#987 match staleness firm=${row.firm}: ${row.n} slow verifying seat(s) are beyond the 90d matched-trade window`);
  }
  summary.rowErrors.push(total > 0
    ? `#987 match staleness: ${total} slow verifying seat(s) appear to be resetting under the 90d window — consider widening the window`
    : '#987 match staleness: no slow verifying seats appear to be resetting under the 90d window');
}

// ============================================================================
// STEP 4: ROTATE — replace worst-scoring testing row when better candidate exists
// ============================================================================

export async function runRotate(sql: Sql, opts: CliOptions, summary: RefreshSummary): Promise<void> {
  const cfgs = await loadConfig(sql, opts.firm);
  const crossFirmEnrolledWinnerIds = await loadCrossFirmEnrolledWinnerIds(sql);
  // Issue #630 — gate the rotation candidate pool too, so under --session-aware a stale
  // top pick can't pass the spread check and cause rotate to retire an incumbent and then
  // fail tryEnrollOne's re-check (bench shrinks). null when --session-aware is off.
  const sessionGate = await resolveSessionGate(sql, opts);
  for (const cfg of cfgs) {
    if (!cfg.enabled) continue;
    try {
      await rotateFirm(sql, opts, summary, cfg, crossFirmEnrolledWinnerIds, sessionGate);
    } catch (e) {
      pushRowError(summary, `rotate(${cfg.firm})`, e);
    }
  }
  await reportMatchStalenessImpact(sql, opts, summary);
}

// PRD §9 ROTATE_THRESHOLD — candidate's backtest-projected score must beat the worst
// bench row's forward score by at least this delta before rotation fires. Prevents
// noisy rotation when scores are functionally tied.
const ROTATE_THRESHOLD = 0.15;

// #987 — accruing-seat rotation immunity. A bench seat that is actively accruing matched
// trades toward the execution_verify floor (DEFAULT_MIN_MATCHED=10 in execution_verify.py)
// must not be rotated out mid-accrual, or its work-in-progress fidelity evidence is destroyed.
const ROTATE_ACCRUE_MIN_MATCHED = 5; // #987 halfway-to-verdict accruing floor.
const ROTATE_ACCRUE_TARGET_MATCHED = 10; // mirrors execution_verify.py DEFAULT_MIN_MATCHED verdict floor.
const ROTATE_ACCRUE_HORIZON_DAYS = 21; // #987 on-pace projection horizon.
const VERIFICATION_EVIDENCE_DAYS = 90; // execution_verify.py DEFAULT_MATCH_STALENESS_DAYS.
const ROTATE_IMMUNE_SHARE_CAP = 0.60; // #987 freeze guard: at most 60% of a firm's testing bench is immune.

export function filterRotateCandidates(
  cands: Candidate[],
  crossFirmEnrolledWinnerIds: Set<string>,
  selfWinnerId: string,
): Candidate[] {
  return cands.filter((c) => !crossFirmEnrolledWinnerIds.has(c.winner_id) && c.winner_id !== selfWinnerId);
}

async function rotateFirm(
  sql: Sql,
  opts: CliOptions,
  summary: RefreshSummary,
  cfg: ConfigRow,
  crossFirmEnrolledWinnerIds: Set<string>,
  sessionGate: SessionGate | null = null,
): Promise<void> {
  // Only rotate when the firm bench is at capacity (no room to enroll).
  const active = await sql<{ n: number }[]>`
    SELECT COUNT(*)::int AS n
    FROM forward_test_bench
    WHERE firm = ${cfg.firm}
      AND status IN ('testing','graduated')
  `;
  const total = active[0]?.n ?? 0;
  if (total < cfg.target_bench_size) return;

  // #987 pressure valve: at most ROTATE_IMMUNE_SHARE_CAP of a firm's testing bench may be
  // accruing-immune, else immunity could freeze the whole bench and starve rotation. Compute the
  // accruing-immune testing seats oldest-first; the oldest overflow above the cap lose immunity.
  // The cap denominator is the TESTING-only count (the rotatable pool), NOT `total` above (which
  // includes graduated seats for the capacity gate): graduated seats are not rotation candidates,
  // so counting them would inflate the cap and let 100% of the *testing* bench stay immune for a
  // cycle — the exact freeze this valve exists to prevent (money-path review #1005, low-1).
  const testing = await sql<{ n: number }[]>`
    SELECT COUNT(*)::int AS n
    FROM forward_test_bench
    WHERE firm = ${cfg.firm}
      AND status = 'testing'
  `;
  const testingTotal = testing[0]?.n ?? 0;
  const immuneAccruing = await sql<{ id: number }[]>`
    SELECT id
      FROM forward_test_bench
     WHERE firm = ${cfg.firm}
       AND status = 'testing'
       AND verification_pin = false
       AND NOT ${benchSeatVerified(sql)}
       AND ${benchSeatAccruing(sql)}
     ORDER BY enrolled_at ASC
  `;
  const immuneCap = Math.floor(ROTATE_IMMUNE_SHARE_CAP * testingTotal);
  const pressureValveIds = immuneAccruing.length > immuneCap
    ? immuneAccruing.slice(0, immuneAccruing.length - immuneCap).map((r) => r.id)
    : [];
  if (pressureValveIds.length > 0) {
    summary.rowErrors.push(`rotate(${cfg.firm}): accruing-immune share ${immuneAccruing.length}/${testingTotal} testing seat(s) exceeds cap ${immuneCap} — releasing ${pressureValveIds.length} oldest immune seat(s) as pressure valve`);
  }

  // #987 — emit the same pressure-valve truth table in both rotation predicates. The explicit
  // empty branch is plain NOT accruing; with ids, only valve rows lose immunity.
  const accruingRotationGuard = (query: Sql) => pressureValveIds.length === 0
    ? query`AND NOT ${benchSeatAccruing(query)}`
    : query`AND NOT (${benchSeatAccruing(query)} AND forward_test_bench.id <> ALL(${pressureValveIds}::int8[]))`;

  // Find the worst testing row.
  // #798 AC#4 — ROTATE runs BEFORE GRADUATE in the same cycle (L5009 order). With the volume floor
  // gone, graduation is keyed to the bench seat's execution_verified verdict, and forward_score_pa
  // (the rotation sort key) is no longer a graduation criterion — so a fidelity-verified, graduation-
  // eligible seat could sort as "worst" and be rotated out THIS cycle before GRADUATE runs. Exclude
  // execution_verified seats from the rotation candidate pool so rotation never evicts a seat whose
  // fidelity verdict is proven and about to graduate.
  const worst = await sql<{ id: number; sim_account_id: number; forward_score_pa: number | null; winner_id: string }[]>`
    SELECT id, sim_account_id, forward_score_pa, winner_id
    FROM forward_test_bench
    WHERE firm = ${cfg.firm}
      AND status = 'testing'
      AND verification_pin = false
      AND NOT ${benchSeatVerified(sql)}
      ${accruingRotationGuard(sql)}
    ORDER BY forward_score_pa ASC NULLS LAST
    LIMIT 1
  `;
  if (worst.length === 0) return;
  const w = worst[0];

  // Pull top PA candidate. Filter before the spread comparison so a rotation
  // never retires a row and then discovers the replacement is already benched.
  const cands = await fetchTopCandidates(sql, cfg.firm, 'pa', sessionGate);
  const filtered = filterRotateCandidates(cands, crossFirmEnrolledWinnerIds, w.winner_id);
  const top = filtered[0];
  if (!top) {
    // F6: starvation must be VISIBLE — an all-filtered candidate pool reads
    // identically to "no rotation warranted" otherwise, and grows likelier as the
    // bench approaches #558 coverage targets (every top-N winner already seated).
    if (cands.length > 0) {
      summary.rowErrors.push(`rotate(${cfg.firm}): all ${cands.length} candidates filtered (cross-firm dedup/self) — rotation starved`);
    }
    return;
  }

  // Comparison: candidate's projected score (phase1_score / scaled to bench-comparable range)
  // versus worst's forward_score_pa. The dashboard's phase1_score and forward_score_pa are
  // both projection-driven score columns; use them directly. Spread must exceed threshold.
  const worstScore = w.forward_score_pa ?? -Infinity;
  const spread = top.score - worstScore;
  if (spread <= ROTATE_THRESHOLD) return;

  if (opts.dryRun) {
    emitDrySql(opts, 'ROTATE retire worst + enroll top', {
      firm: cfg.firm,
      retire_bench_row_id: w.id,
      retire_winner_id: w.winner_id,
      enroll_winner_id: top.winner_id,
      spread,
      threshold: ROTATE_THRESHOLD,
    });
    return;
  }

  // Same-statement retire with race-protection (open bench position blocks).
  // Atomicity (silent-failure F2 sibling): retire + companion stand-down commit or
  // roll back together; the replacement enroll keeps its own transaction below.
  const { retired, disabled } = await sql.begin(async (tx) => {
    const retiredRows = await tx<{ id: number }[]>`
      UPDATE forward_test_bench
         SET status = 'retired',
             retired_at = now(),
             retire_reason = 'rotated_out'
       WHERE id = ${w.id}
         AND status = 'testing'
         AND verification_pin = false
         -- #798 AC#4 (belt-and-suspenders): never rotate out an execution_verified seat,
         -- even if it was selected before becoming verified mid-run. Mirrors the worst-row exclusion.
         AND NOT ${benchSeatVerified(tx as unknown as Sql)}
         -- #987: re-check accruing immunity atomically; the fixed valve set preserves this run's cap decision.
         ${accruingRotationGuard(tx as unknown as Sql)}
         AND NOT EXISTS (
               SELECT 1 FROM live_positions lp
                 JOIN live_strategies ls ON lp.live_strategy_id = ls.id
                WHERE ls.sim_account_id = forward_test_bench.sim_account_id
                  AND ls.role = 'bench'
                  AND lp.closed_at IS NULL
             )
       RETURNING id
    `;
    const disableResult = retiredRows.length > 0
      ? await disableBenchLiveStrategyPairs(tx as unknown as Sql, [{
          winner_id: w.winner_id,
          sim_account_id: w.sim_account_id,
        }], opts)
      : { disabled: 0, disabledPairs: [], skipped: [] } satisfies BenchPairDisableResult;
    return { retired: retiredRows, disabled: disableResult };
  });
  if (retired.length === 0) {
    // F6 sibling: report the defer like reconcile/auto_bump do instead of a bare return.
    summary.rowErrors.push(`rotate(${cfg.firm}) retire deferred bench_row=${w.id}: race-protection blocked retire`);
    return;
  }

  summary.retirements.push({ bench_row_id: w.id, reason: 'rotated_out', was_graduated: false });
  for (const skip of disabled.skipped) {
    summary.rowErrors.push(`rotate(${cfg.firm}) disable skipped winner=${skip.winner_id} seat=${skip.sim_account_id}: ${skip.reason}`);
  }

  // Enroll the top candidate via the same path that enroll() uses.
  const enroll = await tryEnrollOne(sql, opts, top, cfg.firm, 'pa');
  summary.enrollments.push(enroll);
  if (enroll.status === 'enrolled' && enroll.bench_row_id > 0) {
    crossFirmEnrolledWinnerIds.add(top.winner_id);
    summary.rotations.push({
      firm: cfg.firm,
      retired_bench_row_id: w.id,
      enrolled_winner_id: top.winner_id,
      enrolled_bench_row_id: enroll.bench_row_id,
    });
  }
}

// ============================================================================
// STEP 5: GRADUATE — predicates from PRD §9
// ============================================================================

async function runGraduate(sql: Sql, opts: CliOptions, summary: RefreshSummary): Promise<void> {
  await graduatePhase(sql, opts, summary, 'eval', predicateGraduateEval);
  await graduatePhase(sql, opts, summary, 'pa', predicateGraduatePa);
  // #1216 note: retiring a graduated-and-gone-live bench row is intentionally NOT done here.
  // The role='live' promotion happens in STEP 6 (after this), so at end-of-GRADUATE the seat is
  // still role='bench' and no row would match. Reconciliation instead runs FIRST in STEP 2 RETIRE
  // (see retireGraduatedPromoted in runRetire) so a prior-cycle promotion is retired with the
  // correct reason before decay/timeout can preempt it. Cleanup is therefore a RETIRE-phase
  // concern (the `retire` and `full` commands), not the standalone `graduate` command.
}

async function retireGraduatedPromoted(sql: Sql, opts: CliOptions, summary: RefreshSummary): Promise<void> {
  try {
    if (opts.dryRun) {
      emitDrySql(opts, 'RETIRE predicate=allocator_release_certified', { firm: opts.firm });
      return;
    }
    const rows = await predicateRetireGraduatedPromoted(sql, opts);
    for (const r of rows) {
      summary.retirements.push({ bench_row_id: r.bench_row_id, reason: 'allocator_release_certified', was_graduated: true });
    }
  } catch (e) {
    pushRowError(summary, 'retire(allocator_release_certified)', e);
  }
}

type GraduatePredicateFn = (sql: Sql, opts: CliOptions) => Promise<{ bench_row_id: number }[]>;

async function graduatePhase(
  sql: Sql,
  opts: CliOptions,
  summary: RefreshSummary,
  phase: Phase,
  fn: GraduatePredicateFn
): Promise<void> {
  try {
    if (opts.dryRun) {
      emitDrySql(opts, `GRADUATE phase=${phase}`, { firm: opts.firm });
      return;
    }
    const rows = await fn(sql, opts);
    for (const r of rows) {
      summary.graduations.push({ bench_row_id: r.bench_row_id, phase });
    }
  } catch (e) {
    pushRowError(summary, `graduate(${phase})`, e);
  }
}

export async function predicateGraduateEval(sql: Sql, opts: CliOptions): Promise<{ bench_row_id: number }[]> {
  // #798 — forward test is PURE EXECUTION FIDELITY, not performance/volume re-validation.
  // The backtest owns expectancy/DD/win-rate; the only thing live/sim can add that the backtest
  // cannot is proof that the live execution path reproduces the backtest's fills. Therefore the
  // two performance clauses are DELETED:
  //   - `forward_score_eval >= 0.70`                              (perf re-score the backtest owns)
  //   - `sim_trade_count >= GREATEST(20, CEIL(6*expected_weekly_trades))`  (volume floor — the wall:
  //     0/212 rows ever cleared it; sim accumulates ~5× below backtest ewt and rotation evicts first)
  // Graduation is now keyed to PROVEN execution fidelity: the bench seat's execution_verify.py
  // verdict (`live_strategies.execution_status = 'execution_verified'`), which is per-instrument+
  // strategy, scenario-covering (min_matched paired round-trips: entry/SL/TP/multi-lot exit, t0==0
  // divergence + realized-P&L band), and already NOT calendar-gated. Same seat join the race-guard
  // below uses (ls.sim_account_id = bench seat, role='bench'). Design decision (#798 AC#1):
  // gate_forward_test is REDEFINED (kept as a distinct LATCHED graduation milestone), not collapsed
  // into the rolling gate_execution_verified. The only genuinely-fidelity legacy clauses are kept:
  // session coverage (did it trade its eligible session) and quarantine_events = 0.
  // Status widened to IN ('testing','graduated') to mirror GRADUATE_PA per §8.5 independent-phase rule —
  // a PA-first graduation must not permanently block eval-graduation (Engineer audit 2026-05-15).
  return sql<{ bench_row_id: number }[]>`
    UPDATE forward_test_bench
       SET status = 'graduated',
           graduated_eval_at = COALESCE(graduated_eval_at, now())
     WHERE status IN ('testing', 'graduated')
       AND graduated_eval_at IS NULL
       -- #798: graduate on proven execution fidelity, NOT performance/volume.
       AND ${benchSeatVerified(sql)}
       AND sim_eligible_session_count > 0
       AND (sim_eligible_session_count::numeric / GREATEST(sim_session_count, 1)) >= 0.70
       AND quarantine_events = 0
       AND NOT EXISTS (
             SELECT 1 FROM live_positions lp
               JOIN live_strategies ls ON lp.live_strategy_id = ls.id
              WHERE ls.sim_account_id = forward_test_bench.sim_account_id
                AND ls.role = 'bench'
                AND lp.closed_at IS NULL
           )
       ${opts.firm ? sql`AND firm = ${opts.firm}` : sql``}
     RETURNING id AS bench_row_id
  `;
}

export async function predicateGraduatePa(sql: Sql, opts: CliOptions): Promise<{ bench_row_id: number }[]> {
  // #798 — see predicateGraduateEval for the full rationale. PA graduation is keyed to the SAME
  // proven-execution-fidelity verdict (the verdict is per-seat, not per-phase). The two performance
  // clauses (`forward_score_pa >= 0.70`, `sim_trade_count >= 6*expected_weekly_trades`) are DELETED;
  // graduation now requires the bench seat's `execution_status = 'execution_verified'`, plus the
  // genuinely-fidelity session-coverage and quarantine clauses. Per §8.5 "single seat scores both
  // phases", a row already 'graduated' (eval) may also need PA graduation; `graduated_pa_at IS NULL`
  // ensures idempotency. Status widened to include 'graduated' to honor §8.5 independent-phase graduation.
  return sql<{ bench_row_id: number }[]>`
    UPDATE forward_test_bench
       SET status = 'graduated',
           graduated_pa_at = COALESCE(graduated_pa_at, now())
     WHERE status IN ('testing', 'graduated')
       AND graduated_pa_at IS NULL
       -- #798: graduate on proven execution fidelity, NOT performance/volume.
       AND ${benchSeatVerified(sql)}
       AND sim_eligible_session_count > 0
       AND (sim_eligible_session_count::numeric / GREATEST(sim_session_count, 1)) >= 0.70
       AND quarantine_events = 0
       AND NOT EXISTS (
             SELECT 1 FROM live_positions lp
               JOIN live_strategies ls ON lp.live_strategy_id = ls.id
              WHERE ls.sim_account_id = forward_test_bench.sim_account_id
                AND ls.role = 'bench'
                AND lp.closed_at IS NULL
           )
       ${opts.firm ? sql`AND firm = ${opts.firm}` : sql``}
     RETURNING id AS bench_row_id
  `;
}

export async function predicateRetireGraduatedPromoted(sql: Sql, opts: CliOptions): Promise<{ bench_row_id: number }[]> {
  // #1216 — stale terminal-row leak. Graduation (predicateGraduateEval/Pa above) latches
  // status='graduated' but never retires the bench row. Once the winner is fully graduated
  // AND already holds a healthy role='live', is_enabled seat on the same account, the
  // forward-test is complete — yet audit_evidence_velocity_allocator().bench_without_live
  // only matches a role='bench' seat, so the graduated-and-gone-live row is flagged as
  // divergence forever. Retire it (terminal, reason='allocator_release_certified' — the
  // #1112 precedent for a graduated→live-promoted bench row).
  //
  // This mutates ONLY forward_test_bench. The role='live' seat is healthy and MUST NOT be
  // touched, so this predicate is deliberately NOT routed through retirePredicate /
  // disableBenchLiveStrategyPairs (STEP 2), which stands down the companion role='bench'
  // seat — there is no bench seat here, and disabling the live seat would strand a proven
  // live strategy. The shared open-bench-position race clause is likewise omitted: it keys
  // on role='bench' and can never match these rows.
  return sql<{ bench_row_id: number }[]>`
    UPDATE forward_test_bench
       SET status = 'retired',
           retired_at = now(),
           retire_reason = 'allocator_release_certified'
     WHERE status = 'graduated'
       AND retire_reason IS NULL
       AND retired_at IS NULL
       -- Require BOTH graduation phases complete. status='graduated' alone is not proof:
       -- predicateGraduateEval sets status='graduated' stamping only graduated_eval_at, and
       -- predicateGraduatePa independently stamps only graduated_pa_at — so a one-phase row is
       -- still 'graduated'. Retiring it here would terminate the forward-test before its other
       -- phase completes. Only a fully (eval+pa) graduated, gone-live row is a completed test.
       AND graduated_eval_at IS NOT NULL
       AND graduated_pa_at IS NOT NULL
       AND EXISTS (
             SELECT 1 FROM live_strategies ls
              WHERE ls.winner_id = forward_test_bench.winner_id
                AND ls.sim_account_id = forward_test_bench.sim_account_id
                AND ls.role = 'live'
                AND ls.is_enabled = true
                -- Only retire when the live seat is genuinely proven. A role='live' seat that is
                -- still 'verifying'/'exec_failed'/quarantined is NOT a completed promotion, so the
                -- bench row stays visible rather than being silently retired. Mirrors the #1216
                -- reconciliation migration's per-row manifest (role='live' AND execution_verified).
                AND ls.execution_status = 'execution_verified'
           )
       ${opts.firm ? sql`AND firm = ${opts.firm}` : sql``}
     RETURNING id AS bench_row_id
  `;
}

// ============================================================================
// STEP 6: PROMOTE + AUTO-BUMP — #488 / PRD §8.3, §9.6, §11
// ============================================================================

interface PromotionCandidateRow {
  id: number;
  winner_id: string;
  instrument_id: string;
  strategy_type_id: string;
  best_session: string | null;
}

// #599 (EPIC #595 P2 — non-RTH deployment safety gates). A winner whose
// session-grid `best_session` is non-RTH must NOT be deployed WITH that session
// until per-session slippage + per-firm legality + tight-stop + gap gates pass
// (Gates C/D/E — follow-up PRs; the slippage-record producer does not exist yet).
// Until then such a candidate is HELD RTH-ONLY: promotion still proceeds as a
// standard RTH seat (the live executor only trades RTH; the winner's 24/5
// `edge_validated` status covers the RTH subset), but its non-RTH session is
// withheld and the decision is logged. The hard runtime block lives in the
// `live-trading-check.sh` canary, which fail-closed-blocks any live seat that
// actually carries a non-RTH session window. GLOBEX (24/5, full overnight) is
// non-RTH; NULL / "RTH" are the safe RTH baseline.
export function isNonRthBestSession(bestSession: string | null | undefined): boolean {
  if (bestSession == null) return false;
  const s = bestSession.trim().toUpperCase();
  return s !== '' && s !== 'RTH';
}

// Gate C (#635). Stable key for a passing per-(winner, session) slippage record.
export function slippageRecordKey(winnerId: string, session: string | null | undefined): string {
  return `${winnerId}|${(session ?? '').trim().toUpperCase()}`;
}

// Pure held-decision predicate (DB-path integration tested). A non-RTH candidate is
// HELD RTH-only UNLESS a passing slippage record exists for its (winner, session) — the
// Gate C slippage leg. `slippageCleared` clearing the hold does NOT by itself authorize a
// funded non-RTH deploy: legality (Gate A), session-edge-validation, and the P3 cutover
// (#600) still govern, and the live executor trades RTH until that cutover writes the
// session columns. The hard runtime enforcer is the live-trading-check.sh Gate 13 canary.
export function resolveHeldRthOnly(
  bestSession: string | null | undefined,
  winnerId: string,
  passingSlippage: ReadonlySet<string>,
): { heldRthOnly: boolean; slippageCleared: boolean } {
  if (!isNonRthBestSession(bestSession)) {
    return { heldRthOnly: false, slippageCleared: false };
  }
  const slippageCleared = passingSlippage.has(slippageRecordKey(winnerId, bestSession));
  return { heldRthOnly: !slippageCleared, slippageCleared };
}

// Load the set of (winner_id, session_name) that have a PASSING Gate-C slippage record.
// The table may not exist on an un-migrated DB — fail-SAFE to an empty set (every non-RTH
// candidate stays held, the correct fail-closed posture) rather than throwing.
export async function loadPassingSlippageRecords(sql: Sql): Promise<Set<string>> {
  try {
    const rows = await sql<{ winner_id: string | null; session_name: string }[]>`
      SELECT DISTINCT winner_id, session_name
      FROM session_slippage_records
      WHERE passing = TRUE AND winner_id IS NOT NULL
    `;
    return new Set(rows.filter((r) => r.winner_id).map((r) => slippageRecordKey(r.winner_id as string, r.session_name)));
  } catch (e) {
    console.warn(
      `[promote] session_slippage_records unreadable (${(e as Error).message}) — ` +
        `treating all non-RTH candidates as held_rth_only (fail-closed).`,
    );
    return new Set();
  }
}

interface AutoBumpOccupantRow {
  bench_row_id: number;
  winner_id: string;
  sim_account_id: number;
  enrolled_at: Date;
  matched_trades: number | string | null;
  expected_weekly_trades: number | string | null;
  forward_score: number | string | null;
  verification_pin: boolean;
}

interface AutoBumpWaitingRow {
  winner_id: string;
  instrument_id: string;
  strategy_type_id: string;
  expected_weekly_trades: number | string | null;
  forward_score: number | string | null;
}

async function runPromote(sql: Sql, opts: CliOptions, summary: RefreshSummary): Promise<void> {
  try {
    await promoteVerifiedBenchRows(sql, opts, summary);
  } catch (e) {
    // #488 (silent-failure-hunter F2): per-row promote failures are already caught
    // inside promoteVerifiedBenchRows and routed to rowErrors. A throw that ESCAPES
    // to here is SYSTEMIC (config load / eligibility query failed / promote_live_strategy
    // missing / schema drift) on the money-path promotion step — fail the cron LOUD
    // (summary.errors → non-zero exit + FAILED Telegram), never swallow as a row skip.
    summary.errors.push(`promote step (systemic): ${(e as Error).message}`);
  }

  try {
    await runAutoBump(sql, opts, summary);
  } catch (e) {
    // Auto-bump operates on BENCH (sim) seats only — a systemic hiccup here is surfaced
    // (Telegram digest + learning) but must NOT fail the whole nightly cron the way a
    // money-path promote failure does.
    pushRowError(summary, 'auto_bump step', e);
  }
}

export async function promoteVerifiedBenchRows(sql: Sql, opts: CliOptions, summary: RefreshSummary): Promise<void> {
  // Gate C (#635): pre-load passing per-(winner, session) slippage records so the
  // held_rth_only decision reads a real certification source instead of categorically
  // holding every non-RTH candidate.
  const passingSlippage = await loadPassingSlippageRecords(sql);

  // #488 / PRD §8.3: firm is carried by forward_test_bench, not by live_strategies/winners,
  // so the promotion eligibility read remains global.
  //
  // #724: diversity caps (strategy-type 25% / single-instrument 20% of the RESULTING live
  // cohort, reusing DIVERSITY_*_CAP_FRACTION) + the #698 payout-unsafe hard-exclude are now
  // enforced ATOMICALLY inside the guarded promote_live_strategy() write (via
  // promotion_cap_block_reason). That makes the cap a property of the chokepoint EVERY caller
  // goes through — not a pre-filter only this phase honored. The old TS pre-filter used the
  // bench-target as its denominator, which never bound at the small live book (it let the
  // ~73% orb+donchian concentration through); it is removed in favor of the single SQL source.
  const eligible = await sql<PromotionCandidateRow[]>`
    SELECT ls.id, ls.winner_id, w.instrument_id, w.strategy_type_id, w.best_session
    FROM live_strategies ls
    JOIN winners w ON w.id = ls.winner_id
    WHERE ls.execution_status = 'execution_verified'
      AND w.edge_status = 'edge_validated'
      AND w.assignment_eligible IS NOT FALSE
      AND ls.role = 'bench'
      AND ls.is_enabled = TRUE
    ORDER BY ls.id
  `;

  if (opts.dryRun) {
    emitDrySql(opts, 'PROMOTE eligible bench rows via promote_live_strategy', {
      eligible_count: eligible.length,
    });
  }

  for (const row of eligible) {
    try {
      // Issue #653 — fresh model-floor read. A sub-floor or unknown floor is an
      // observable broker stop-through-market rejection risk, NOT a refusal to
      // activate an otherwise authorized strategy. Keep the measured values in both
      // the warning and PromotionDelta reason, then proceed through the normal guarded
      // promotion path (all non-model readiness gates remain intact).
      const modelFloorRisk = modelFloorRiskDiagnostic(await checkSlFloor(sql, row.winner_id));
      const floorRiskNote = modelFloorRisk === undefined
        ? ''
        : `; WARNING model_floor_risk=${modelFloorRisk.reason}(sl_ticks=${modelFloorRisk.sl_ticks ?? 'NULL'} floor=${modelFloorRisk.floor ?? 'UNKNOWN'})`;
      if (modelFloorRisk !== undefined) {
        console.warn(
          `[promote] WARNING model-floor risk (candidate evaluation before dry-run/guarded promotion decision) ` +
            `live_strategy_id=${row.id} winner_id=${row.winner_id} on ${row.instrument_id}: ` +
            `${modelFloorRisk.reason} (sl_ticks=${modelFloorRisk.sl_ticks ?? 'NULL'} floor=${modelFloorRisk.floor ?? 'UNKNOWN'}). ` +
            `Broker stop-through-market rejection risk remains observable and nonblocking; dry-run or promote_live_strategy may still decline this candidate.`,
        );
      }
      // #599/#635 deploy-gate verdict: non-RTH best_session is HELD RTH-ONLY unless a
      // passing Gate-C slippage record clears the slippage leg. The seat still promotes
      // (RTH); the non-RTH session stays withheld until the P3 cutover (#600), which
      // also applies legality + edge gates. Logged so the held decision is operator-visible.
      const { heldRthOnly, slippageCleared } = resolveHeldRthOnly(
        row.best_session,
        row.winner_id,
        passingSlippage,
      );
      const heldNote = heldRthOnly
        ? `; held_rth_only(best_session=${row.best_session})`
        : slippageCleared
          ? `; slippage_cleared(best_session=${row.best_session})`
          : '';
      if (heldRthOnly) {
        console.warn(
          `[promote] held_rth_only live_strategy_id=${row.id} winner_id=${row.winner_id} ` +
            `best_session=${row.best_session} — non-RTH session withheld: no passing Gate-C ` +
            `slippage record (#635); seat deploys RTH-only.`,
        );
      } else if (slippageCleared) {
        console.warn(
          `[promote] slippage_cleared live_strategy_id=${row.id} winner_id=${row.winner_id} ` +
            `best_session=${row.best_session} — Gate-C slippage leg PASSED; non-RTH deploy still ` +
            `gated by legality/edge + P3 cutover (#600). Seat deploys RTH-only until then.`,
        );
      }
      if (opts.dryRun) {
        // #724: preview the exact diversity-cap / hard-exclude decision the guarded fn will
        // make at write time (same single source of cap truth, read-only).
        const [{ reason: capReason }] = await sql<{ reason: string | null }[]>`
          SELECT promotion_cap_block_reason(${row.id}::int) AS reason
        `;
        emitDrySql(opts, 'PROMOTE promote_live_strategy', {
          live_strategy_id: row.id,
          winner_id: row.winner_id,
          p_max_rows: 1,
          actor: 'refresh_bench:promote',
          best_session: row.best_session,
          held_rth_only: heldRthOnly,
          cap_block: capReason,
        });
        summary.promotions.push({
          live_strategy_id: row.id,
          winner_id: row.winner_id,
          promoted: false,
          reason: capReason
            ? `dry-run: would skip — ${capReason}${floorRiskNote}${heldNote}`
            : `dry-run${floorRiskNote}${heldNote}`,
          ...(modelFloorRisk === undefined ? {} : { model_floor_risk: modelFloorRisk }),
        });
        continue;
      }

      // Real path: promote_live_strategy() re-reads the live cohort and enforces the caps +
      // hard-exclude under its advisory lock, so no TS-side cohort bookkeeping is needed — a
      // cap/exclude block surfaces as promoted=false with a 'skipped: <reason>' reason.
      const res = await sql<{ id: number; promoted: boolean; reason: string }[]>`
        SELECT * FROM promote_live_strategy(ARRAY[${row.id}]::int[], ${row.winner_id}::uuid, 1, 'refresh_bench:promote')
      `;
      for (const promotedRow of res) {
        summary.promotions.push({
          live_strategy_id: promotedRow.id,
          winner_id: row.winner_id,
          promoted: promotedRow.promoted,
          reason: `${promotedRow.reason}${floorRiskNote}${heldNote}`,
          ...(modelFloorRisk === undefined ? {} : { model_floor_risk: modelFloorRisk }),
        });
      }
    } catch (e) {
      pushRowError(summary, `promote live_strategy_id=${row.id}`, e);
    }
  }
}

async function runAutoBump(sql: Sql, opts: CliOptions, summary: RefreshSummary): Promise<void> {
  // Issue #630 — gate the auto-bump candidate pool too, so under --session-aware stale/
  // unscored winners don't consume diversity-cap accounting before tryEnrollOne rejects
  // them (which would starve eligible winners). null when --session-aware is off.
  const sessionGate = await resolveSessionGate(sql, opts);
  const occupants = await loadAutoBumpOccupants(sql, opts);
  const waiting = await loadAutoBumpWaiting(sql);
  const freeSeatRows = await sql<{ n: number }[]>`
    SELECT COUNT(*)::int AS n FROM sim_accounts
    WHERE role='bench' AND id NOT IN (
      SELECT sim_account_id FROM forward_test_bench WHERE status IN ('testing','graduated')
    )
  `;
  const totalSeatRows = await sql<{ n: number }[]>`
    SELECT COUNT(*)::int AS n FROM sim_accounts WHERE role='bench'
  `;
  const freeSeats = freeSeatRows[0]?.n ?? 0;
  const totalSeats = totalSeatRows[0]?.n ?? 0;
  const plan = planAutoBump(
    occupants,
    waiting,
    freeSeats,
    new Date(),
    { ...DEFAULT_AUTO_BUMP_CONFIG, totalSeats },
  );

  if (opts.dryRun) {
    emitDrySql(opts, 'AUTO_BUMP plan', {
      reason: plan.reason,
      free_seats: freeSeats,
      total_seats: totalSeats,
      enroll: plan.enroll.map((c) => c.winnerId),
      evict: plan.evict,
      protected_slow: plan.protectedSlow,
      eviction_opt_in: opts.autoBumpEvict,
    });
    return;
  }

  // PR #515 (Forge HIGH): enroll against the FULL priority-ordered waiting list with the
  // free-seat count as the budget, NOT plan.enroll's pre-truncated free-seat slice — so a
  // cap-rejected high-priority winner is backfilled by a lower-priority diverse one and the
  // free seats actually fill (the pre-slice left them empty). enrollAutoBumpCandidates caps
  // the count at the budget, so it never overfills.
  const freeEnrollCount = Math.min(Math.max(0, freeSeats), waiting.length);
  await enrollAutoBumpCandidates(sql, opts, summary, waiting, freeEnrollCount, sessionGate);

  if (plan.evict.length > 0 && !opts.autoBumpEvict) {
    for (const benchRowId of plan.evict) {
      summary.rowErrors.push(`auto_bump would-evict bench_row=${benchRowId} (eviction opt-in via --auto-bump-evict)`);
    }
    return;
  }

  if (plan.evict.length > 0) {
    const retiredBefore = summary.retirements.length;
    await applyAutoBumpEvictions(sql, opts, summary, occupants, plan.evict);
    // Re-walk the full waiting list to fill the seats eviction actually freed. The fresh
    // per-firm snapshots inside enrollAutoBumpCandidates reflect the call-1 enrollments and
    // the now-retired rows, so cap room opened by eviction is honored and already-enrolled
    // winners are skipped by tryEnrollOne's guard (status!='enrolled' → no budget spent).
    const freed = summary.retirements.length - retiredBefore;
    await enrollAutoBumpCandidates(sql, opts, summary, waiting, freed, sessionGate);
  }
}

async function loadAutoBumpOccupants(sql: Sql, opts: CliOptions): Promise<SeatOccupant[]> {
  const rows = await sql<AutoBumpOccupantRow[]>`
    SELECT b.id AS bench_row_id,
           b.winner_id,
           b.sim_account_id,
           b.enrolled_at,
           COALESCE(ls.matched_trades, 0) AS matched_trades,
           -- #488 / PRD §9.6: use winners.trades_per_tradeable_day * 7 as the same expected-rate proxy
           -- used by candidate enrollment snapshots, so bump priority is progress-rate rather than recency.
           COALESCE(w.trades_per_tradeable_day, 0) * 7 AS expected_weekly_trades,
           w.forward_score AS forward_score,
           b.verification_pin AS verification_pin
      FROM forward_test_bench b
      JOIN winners w ON w.id = b.winner_id
      LEFT JOIN live_strategies ls
        ON ls.winner_id = b.winner_id
       AND ls.sim_account_id = b.sim_account_id
       AND ls.role = 'bench'
     WHERE b.status = 'testing'
       ${opts.firm ? sql`AND b.firm = ${opts.firm}` : sql``}
     ORDER BY b.id
  `;
  return rows.map((row): SeatOccupant => ({
    benchRowId: row.bench_row_id,
    winnerId: row.winner_id,
    simAccountId: row.sim_account_id,
    enrolledAt: row.enrolled_at,
    matchedTrades: Number(row.matched_trades ?? 0),
    targetN: DEFAULT_TARGET_N,
    expectedWeeklyTrades: Number(row.expected_weekly_trades ?? 0),
    forwardScore: row.forward_score === null ? null : Number(row.forward_score),
    verificationPin: row.verification_pin === true,
  }));
}

async function loadAutoBumpWaiting(sql: Sql): Promise<WaitingCandidate[]> {
  const rows = await sql<AutoBumpWaitingRow[]>`
    SELECT w.id AS winner_id,
           w.instrument_id,
           w.strategy_type_id,
           COALESCE(w.trades_per_tradeable_day, 0) * 7 AS expected_weekly_trades,
           w.forward_score AS forward_score
      FROM winners w
     WHERE w.edge_status = 'edge_validated'
       AND w.assignment_eligible IS NOT FALSE
       AND NOT EXISTS (
             SELECT 1 FROM forward_test_bench b
              WHERE b.winner_id = w.id
                AND b.status IN ('testing','graduated')
           )
     ORDER BY COALESCE(w.trades_per_tradeable_day, 0) DESC, w.forward_score DESC NULLS LAST, w.id
  `;
  return rows.map((row): WaitingCandidate => ({
    winnerId: row.winner_id,
    instrumentId: row.instrument_id,
    strategyTypeId: row.strategy_type_id,
    expectedWeeklyTrades: Number(row.expected_weekly_trades ?? 0),
    forwardScore: row.forward_score === null ? null : Number(row.forward_score),
  }));
}

// Per-firm running diversity state for the auto-bump enroll walk (issue #498). Seeded
// from a firm's current bench composition, mutated in place as candidates are accepted.
interface AutoBumpFirmDiversityState {
  enrolled: Set<string>;
  instCount: Map<string, number>;
  stCount: Map<string, number>;
  instrumentCap: number;
  strategyTypeCap: number;
}

export async function enrollAutoBumpCandidates(
  sql: Sql,
  opts: CliOptions,
  summary: RefreshSummary,
  waiting: WaitingCandidate[],
  maxEnroll: number,
  sessionGate: SessionGate | null = null,
): Promise<void> {
  if (waiting.length === 0 || maxEnroll <= 0) return;
  const candidatePool = await loadAutoBumpCandidatePool(sql, opts, sessionGate);

  // Issue #498 — auto-bump enroll must honor the SAME per-firm diversity caps that
  // enrollFirm enforces via pickDiversifiedCandidates, or the flywheel can re-collapse a
  // firm's bench onto one instrument / strategy-type (the issue-#374 regression).
  //
  // PR #515 (Forge HIGH): we walk the FULL priority-ordered `waiting` list — NOT a
  // pre-sliced free-seat prefix — and enroll up to `maxEnroll` (the available-seat
  // budget). Walking the full list means a cap-rejected high-priority winner is backfilled
  // by a lower-priority diverse one, so free seats don't stay empty; capping the count at
  // maxEnroll means we never overfill. Per-firm diversity state is tracked as we go;
  // global priority is preserved because `waiting` is already priority-ordered and we walk
  // it exactly once (not grouped per firm, which would bias toward firm-insertion order).
  const targetByFirm = new Map<string, number>();
  for (const cfg of await loadConfig(sql, opts.firm)) {
    targetByFirm.set(cfg.firm, opts.maxBenchPerFirm ?? cfg.target_bench_size);
  }

  const firmState = new Map<string, AutoBumpFirmDiversityState>();
  const stateFor = async (firm: string): Promise<AutoBumpFirmDiversityState> => {
    const existing = firmState.get(firm);
    if (existing) return existing;
    const snap = await loadCurrentBenchDiversity(sql, firm);
    // Fall back to the live snapshot size if a config row is missing so a config gap never
    // drives the cap toward 0; the floor-1 below also guarantees a non-zero cap.
    const target = targetByFirm.get(firm) ?? Math.max(1, snap.benchRows.length);
    const state: AutoBumpFirmDiversityState = {
      enrolled: new Set(snap.enrolledWinnerIds),
      instCount: new Map(snap.instrumentCount),
      stCount: new Map(snap.strategyTypeCount),
      instrumentCap: Math.max(1, Math.ceil(DIVERSITY_INSTRUMENT_CAP_FRACTION * target)),
      strategyTypeCap: Math.max(1, Math.ceil(DIVERSITY_STRATEGY_TYPE_CAP_FRACTION * target)),
    };
    firmState.set(firm, state);
    return state;
  };

  let enrolledCount = 0;
  for (const selected of waiting) {
    if (enrolledCount >= maxEnroll) break;
    const cand = candidatePool.get(selected.winnerId);
    if (!cand) {
      summary.rowErrors.push(`auto_bump enroll skip ${selected.winnerId}: not in candidate pool`);
      continue;
    }
    const state = await stateFor(cand.firm);
    if (state.enrolled.has(cand.winner_id)) {
      summary.rowErrors.push(`auto_bump enroll skip ${cand.winner_id}: diversity_duplicate_winner (firm=${cand.firm})`);
      continue;
    }
    if ((state.instCount.get(cand.instrument_id) ?? 0) >= state.instrumentCap) {
      summary.rowErrors.push(`auto_bump enroll skip ${cand.winner_id}: diversity_instrument_cap (firm=${cand.firm})`);
      continue;
    }
    if ((state.stCount.get(cand.strategy_type_id) ?? 0) >= state.strategyTypeCap) {
      summary.rowErrors.push(`auto_bump enroll skip ${cand.winner_id}: diversity_strategy_type_cap (firm=${cand.firm})`);
      continue;
    }
    try {
      const res = await tryEnrollOne(sql, opts, cand, cand.firm, 'eval');
      summary.enrollments.push(res);
      if (res.status === 'enrolled') {
        enrolledCount += 1;
        state.enrolled.add(cand.winner_id);
        state.instCount.set(cand.instrument_id, (state.instCount.get(cand.instrument_id) ?? 0) + 1);
        state.stCount.set(cand.strategy_type_id, (state.stCount.get(cand.strategy_type_id) ?? 0) + 1);
      }
    } catch (e) {
      pushRowError(summary, `auto_bump enroll winner_id=${cand.winner_id}`, e);
    }
  }
}

async function loadAutoBumpCandidatePool(sql: Sql, opts: CliOptions, sessionGate: SessionGate | null = null): Promise<Map<string, Candidate>> {
  const cfgs = await loadConfig(sql, opts.firm);
  const pool = new Map<string, Candidate>();
  for (const cfg of cfgs) {
    if (!cfg.enabled) continue;
    const cands = await fetchTopCandidates(sql, cfg.firm, 'eval', sessionGate);
    for (const cand of cands) {
      if (!pool.has(cand.winner_id)) pool.set(cand.winner_id, cand);
    }
  }
  return pool;
}

export async function applyAutoBumpEvictions(
  sql: Sql,
  opts: CliOptions,
  summary: RefreshSummary,
  occupants: SeatOccupant[],
  benchRowIds: number[],
): Promise<void> {
  const occupantsByBenchRow = new Map(occupants.map((occupant) => [occupant.benchRowId, occupant]));
  // Collect sim_account_ids of rows we successfully retire, then disable them in ONE
  // guarded call (code-reviewer F1): a per-row disable with a single-element array can
  // never trip MASS_DISABLE_THRESHOLD, so the >threshold blast-radius guard would be a
  // no-op. Batching makes the guard apply to the whole eviction set.
  const retiredSimAccountIds: number[] = [];
  for (const benchRowId of benchRowIds) {
    try {
      const occupant = occupantsByBenchRow.get(benchRowId);
      if (!occupant) {
        summary.rowErrors.push(`auto_bump evict skip bench_row=${benchRowId}: occupant not found`);
        continue;
      }
      const retired = await sql<{ id: number }[]>`
        UPDATE forward_test_bench
           SET status = 'retired',
               retired_at = now(),
               retire_reason = 'rotated_out'
         WHERE id = ${benchRowId}
           AND status = 'testing'
           AND verification_pin = false
           -- #798 AC#4: the auto-bump eviction path must also never retire an execution_verified
           -- seat — a graduation-eligible seat selected for eviction here defers (rowcount 0 below).
           AND NOT ${benchSeatVerified(sql)}
           -- #987: auto-bump must also never evict an actively-accruing seat (defers, rowcount 0 below).
           AND NOT ${benchSeatAccruing(sql)}
           AND NOT EXISTS (
                 SELECT 1 FROM live_positions lp
                   JOIN live_strategies ls ON lp.live_strategy_id = ls.id
                  WHERE ls.sim_account_id = forward_test_bench.sim_account_id
                    AND ls.role = 'bench'
                    AND lp.closed_at IS NULL
               )
         RETURNING id
      `;
      if (retired.length === 0) {
        summary.rowErrors.push(`auto_bump evict deferred bench_row=${benchRowId}: protected (accruing-immune or open bench position)`);
        continue;
      }
      summary.retirements.push({ bench_row_id: benchRowId, reason: 'rotated_out', was_graduated: false });
      retiredSimAccountIds.push(occupant.simAccountId);
    } catch (e) {
      pushRowError(summary, `auto_bump evict bench_row=${benchRowId}`, e);
    }
  }

  // Single guarded, blast-radius-capped disable for the whole batch (gotcha #83
  // open-position guard + MASS_DISABLE_THRESHOLD both enforced inside).
  if (retiredSimAccountIds.length > 0) {
    try {
      const disabled = await disableBenchLiveStrategies(sql, retiredSimAccountIds, opts);
      for (const simAccountId of disabled.skippedOpenPosition) {
        summary.rowErrors.push(`auto_bump disable skipped sim_account_id=${simAccountId}: open bench position`);
      }
    } catch (e) {
      // A MassDisableGuardError here is a loud no-write refusal (exit 8).
      pushRowError(summary, 'auto_bump batch disable', e);
    }
  }
}

function incrementCount(map: Map<string, number>, key: string): void {
  map.set(key, (map.get(key) ?? 0) + 1);
}

// ============================================================================
// RECONCILE — one-time two-ledger cleanup for issue #558 Phase 1
// ============================================================================

export interface ReconcileFtbRow {
  id: number;
  winner_id: string;
  firm: string;
  firms: string[] | null;
  sim_account_id: number;
  sim_trade_count: number | null;
  verification_pin: boolean;
  status: BenchStatus;
}

export interface ReconcileLsRow {
  winner_id: string;
  sim_account_id: number;
  role: string;
  is_enabled: boolean;
  verification_pin: boolean;
  /**
   * #1555 — `sim_accounts.role` for this row's seat. A `live_strategies.role='bench'`
   * row can sit on an account that is NOT a bench account; production carries one on a
   * `copy_master` that is the sole enabled signal source for a live Tradeify eval.
   * Disabling it would silently cut that copy stream, so it is never a disable candidate.
   */
  sim_account_role: string | null;
  /** `sim_accounts.is_active`; null when the account row is missing. */
  sim_account_active: boolean | null;
  /** True when a pa_active/funded prop account currently owns this sim account. */
  has_real_prop_link: boolean;
}

export interface ReconcileCollapseRetire {
  bench_row_id: number;
  winner_id: string;
  sim_account_id: number;
  firm: string;
  survivor_bench_row_id: number;
}

export interface ReconcileSurvivorFirmsUpdate {
  bench_row_id: number;
  winner_id: string;
  firms: string[];
}

export interface ReconcilePlan {
  collapseRetires: ReconcileCollapseRetire[];
  survivorFirmsUpdates: ReconcileSurvivorFirmsUpdate[];
  lsDisablePairs: BenchLiveStrategyPair[];
  /**
   * #1555 — enabled `role='bench'` rows withheld from `lsDisablePairs` because their sim
   * account is not a bench account. Reported, never disabled and never silently dropped:
   * the row is a real anomaly someone must resolve deliberately, but this command is not
   * allowed to guess that cutting a copy-master's only signal source is safe.
   */
  nonBenchAccountAnomalies: BenchAccountEligibilityAnomaly[];
}

function activePairKey(winnerId: string, simAccountId: number): string {
  return `${winnerId}:${simAccountId}`;
}

function sortedDistinct(values: string[]): string[] {
  return Array.from(new Set(values.filter((v) => v.length > 0))).sort((a, b) => a.localeCompare(b));
}

function survivorSort(a: ReconcileFtbRow, b: ReconcileFtbRow): number {
  if (a.verification_pin !== b.verification_pin) return a.verification_pin ? -1 : 1;
  const tradeDiff = (b.sim_trade_count ?? 0) - (a.sim_trade_count ?? 0);
  if (tradeDiff !== 0) return tradeDiff;
  return a.id - b.id;
}

export function planReconcile(ftbRows: ReconcileFtbRow[], lsRows: ReconcileLsRow[]): ReconcilePlan {
  const collapseRetires: ReconcileCollapseRetire[] = [];
  const survivorFirmsUpdates: ReconcileSurvivorFirmsUpdate[] = [];
  const activeAfterCollapse = new Set<string>();

  const byWinner = new Map<string, ReconcileFtbRow[]>();
  for (const row of ftbRows) {
    if (row.status !== 'testing' && row.status !== 'graduated') continue;
    const rows = byWinner.get(row.winner_id) ?? [];
    rows.push(row);
    byWinner.set(row.winner_id, rows);
  }

  for (const group of byWinner.values()) {
    if (group.length === 1) {
      const only = group[0];
      activeAfterCollapse.add(activePairKey(only.winner_id, only.sim_account_id));
      continue;
    }

    const ordered = [...group].sort(survivorSort);
    const survivor = ordered[0];
    activeAfterCollapse.add(activePairKey(survivor.winner_id, survivor.sim_account_id));

    const unionFirms = sortedDistinct(group.flatMap((row) => [row.firm, ...(row.firms ?? [])]));
    const survivorCurrentFirms = sortedDistinct([survivor.firm, ...(survivor.firms ?? [])]);
    if (!survivor.verification_pin && unionFirms.join('|') !== survivorCurrentFirms.join('|')) {
      survivorFirmsUpdates.push({
        bench_row_id: survivor.id,
        winner_id: survivor.winner_id,
        firms: unionFirms,
      });
    }

    for (const row of ordered.slice(1)) {
      if (row.verification_pin) {
        activeAfterCollapse.add(activePairKey(row.winner_id, row.sim_account_id));
        continue;
      }
      collapseRetires.push({
        bench_row_id: row.id,
        winner_id: row.winner_id,
        sim_account_id: row.sim_account_id,
        firm: row.firm,
        survivor_bench_row_id: survivor.id,
      });
    }
  }

  const seenDisablePairs = new Set<string>();
  const seenAnomalyPairs = new Set<string>();
  const lsDisablePairs: BenchLiveStrategyPair[] = [];
  const nonBenchAccountAnomalies: BenchAccountEligibilityAnomaly[] = [];
  for (const row of lsRows) {
    if (row.role !== 'bench' || row.is_enabled !== true) continue;
    const key = activePairKey(row.winner_id, row.sim_account_id);
    // #1555: the non-bench check runs FIRST — ahead of the verification-pin skip and the
    // active-enrollment check — because each of those is a reason not to DISABLE the row,
    // and none of them is a reason not to MENTION it. A withheld row that appears in
    // neither list is the silent skip this command forbids everywhere else. Fail closed
    // on an unknown/absent role: only positively-confirmed bench seats are disabled.
    if (row.sim_account_role !== 'bench' || row.sim_account_active !== true || row.has_real_prop_link !== false) {
      if (!seenAnomalyPairs.has(key)) {
        seenAnomalyPairs.add(key);
        nonBenchAccountAnomalies.push({ winner_id: row.winner_id, sim_account_id: row.sim_account_id,
          sim_account_role: row.sim_account_role ?? null, sim_account_active: row.sim_account_active ?? null,
          has_real_prop_link: row.has_real_prop_link === true });
      }
      continue;
    }
    // Below here the row is on a confirmed bench account, and the ordering is exactly
    // the pre-#1555 ordering so bench-seat behaviour is unchanged.
    if (row.verification_pin === true) continue;
    if (activeAfterCollapse.has(key) || seenDisablePairs.has(key)) continue;
    seenDisablePairs.add(key);
    lsDisablePairs.push({ winner_id: row.winner_id, sim_account_id: row.sim_account_id });
  }

  return { collapseRetires, survivorFirmsUpdates, lsDisablePairs, nonBenchAccountAnomalies };
}

/**
 * #1555/#1556 — surface every enabled `role='bench'` row on an account the planner
 * cannot own. These are withheld from the disable plan, but are SYSTEMIC ledger/money
 * anomalies: reconcile must exit non-zero rather than burying them in non-fatal rowErrors.
 */
export function reportNonBenchAccountAnomalies(plan: ReconcilePlan, summary: RefreshSummary): void {
  for (const anomaly of plan.nonBenchAccountAnomalies) {
    summary.errors.push(
      `reconcile: NOT disabling winner=${anomaly.winner_id} seat=${anomaly.sim_account_id} — ` +
      `account role='${anomaly.sim_account_role ?? '(missing)'}' active=${anomaly.sim_account_active === true} ` +
      `real_link=${anomaly.has_real_prop_link}. A non-bench, inactive, or pa_active/funded-linked account ` +
      `may be a live copy source; resolve the ownership anomaly deliberately (issues #1555/#1556).`
    );
  }
}

async function runReconcile(sql: Sql, opts: CliOptions, summary: RefreshSummary): Promise<void> {
  try {
    const ftbRows = await sql<ReconcileFtbRow[]>`
      SELECT id,
             winner_id,
             firm,
             firms,
             sim_account_id,
             sim_trade_count,
             verification_pin,
             status
        FROM forward_test_bench
       WHERE status IN ('testing','graduated')
       ORDER BY winner_id, id
    `;
    const lsRows = await sql<ReconcileLsRow[]>`
      SELECT ls.winner_id,
             ls.sim_account_id,
             ls.role,
             ls.is_enabled,
             ls.verification_pin,
             -- #1555/#1556: LEFT JOIN so a missing account yields NULL and fails closed;
             -- account activity and real-money ownership are part of the same eligibility
             -- predicate used by the allocator and the guarded disable writer.
             sa.role AS sim_account_role,
             sa.is_active AS sim_account_active,
             EXISTS (
               SELECT 1 FROM prop_farm_accounts pfa
                WHERE pfa.sim_account_id = ls.sim_account_id
                  AND pfa.status IN ('pa_active','funded')
             ) AS has_real_prop_link
        FROM live_strategies ls
        LEFT JOIN sim_accounts sa ON sa.id = ls.sim_account_id
       WHERE ls.role = 'bench'
         AND ls.is_enabled = true
       ORDER BY ls.winner_id, ls.sim_account_id
    `;
    const plan = planReconcile(ftbRows, lsRows);
    const thresholdWarning =
      plan.lsDisablePairs.length > MASS_DISABLE_THRESHOLD && !opts.wipeBench
        ? `apply requires --wipe-bench because ${plan.lsDisablePairs.length} live_strategies disables exceed threshold ${MASS_DISABLE_THRESHOLD}`
        : null;

    if (opts.dryRun) {
      emitDrySql(opts, 'RECONCILE two-ledger plan', {
        counts: {
          collapse_retires: plan.collapseRetires.length,
          survivor_firms_updates: plan.survivorFirmsUpdates.length,
          ls_disable_pairs: plan.lsDisablePairs.length,
          non_bench_account_anomalies: plan.nonBenchAccountAnomalies.length,
        },
        threshold_warning: thresholdWarning,
        collapse_retires: plan.collapseRetires,
        survivor_firms_updates: plan.survivorFirmsUpdates,
        ls_disable_pairs: plan.lsDisablePairs,
        non_bench_account_anomalies: plan.nonBenchAccountAnomalies,
      });
      reportNonBenchAccountAnomalies(plan, summary);
      return;
    }
    reportNonBenchAccountAnomalies(plan, summary);
    if (plan.nonBenchAccountAnomalies.length > 0) return;

    assertDisableCountWithinThreshold(plan.lsDisablePairs.length, opts);

    // Atomicity (silent-failure F1): the ENTIRE apply — survivor firms[] updates,
    // collapse retires, and pair disables — commits or rolls back as ONE transaction.
    // A mid-plan failure can never leave the ledgers half-reconciled; the operator
    // re-runs after fixing the cause and the plan recomputes cleanly (idempotent).
    const applied = await sql.begin(async (tx) => {
      const firmsUpdated: number[] = [];
      const firmsSkipped: number[] = [];
      for (const update of plan.survivorFirmsUpdates) {
        // F9: rowcount-checked like the collapse retire — a row pinned/retired
        // between plan and apply must be REPORTED, not silently skipped.
        const updated = await tx<{ id: number }[]>`
          UPDATE forward_test_bench
             SET firms = ${update.firms}
           WHERE id = ${update.bench_row_id}
             AND verification_pin = false
             AND status IN ('testing','graduated')
           RETURNING id
        `;
        (updated.length === 1 ? firmsUpdated : firmsSkipped).push(update.bench_row_id);
      }

      const retireIds = plan.collapseRetires.map((r) => r.bench_row_id);
      let retired: { bench_row_id: number; winner_id: string; sim_account_id: number }[] = [];
      if (retireIds.length > 0) {
        retired = await tx<{ bench_row_id: number; winner_id: string; sim_account_id: number }[]>`
          UPDATE forward_test_bench
             SET status = 'retired',
                 retired_at = now(),
                 retire_reason = 'cross_firm_collapse'
           WHERE id IN ${tx(retireIds)}
             AND status IN ('testing','graduated')
             AND verification_pin = false
             AND NOT EXISTS (
                   SELECT 1 FROM live_positions lp
                     JOIN live_strategies ls ON lp.live_strategy_id = ls.id
                    WHERE ls.sim_account_id = forward_test_bench.sim_account_id
                      AND ls.role = 'bench'
                      AND lp.closed_at IS NULL
                 )
           RETURNING id AS bench_row_id,
                     winner_id,
                     sim_account_id
        `;
      }

      // F5: a collapse-retire deferred by the seat-scoped race guard MUST NOT have
      // its ls pair disabled anyway — that would invert the divergence (active ftb
      // row on a disabled seat that silently stops producing fills). Drop deferred
      // pairs from the disable set; the next reconcile run re-plans them.
      const retiredIdSet = new Set(retired.map((r) => r.bench_row_id));
      const deferredPairKeys = new Set(
        plan.collapseRetires
          .filter((r) => !retiredIdSet.has(r.bench_row_id))
          .map((r) => `${r.winner_id}:${r.sim_account_id}`),
      );
      const disablePairs = plan.lsDisablePairs.filter(
        (p) => !deferredPairKeys.has(`${p.winner_id}:${p.sim_account_id}`),
      );

      const disabled = disablePairs.length > 0
        ? await disableBenchLiveStrategyPairs(tx as unknown as Sql, disablePairs, opts)
        : { disabled: 0, disabledPairs: [], skipped: [] } satisfies BenchPairDisableResult;

      return { retireIds, retired, disabled, firmsUpdated, firmsSkipped, deferredPairKeys };
    });

    const retiredIds = new Set(applied.retired.map((r) => r.bench_row_id));
    for (const row of applied.retired) {
      summary.retirements.push({ bench_row_id: row.bench_row_id, reason: 'cross_firm_collapse', was_graduated: false });
    }
    for (const id of applied.retireIds) {
      if (!retiredIds.has(id)) {
        summary.rowErrors.push(`reconcile collapse retire deferred bench_row=${id}: race-protection blocked retire (its ls pair disable was also deferred)`);
      }
    }
    for (const id of applied.firmsSkipped) {
      summary.rowErrors.push(`reconcile firms update skipped bench_row=${id}: row pinned/retired between plan and apply`);
    }
    if (applied.disabled.disabled > MASS_DISABLE_THRESHOLD && opts.wipeBench) {
      summary.rowErrors.push(`reconcile disabled ${applied.disabled.disabled} bench live_strategies with --wipe-bench`);
    }
    for (const skip of applied.disabled.skipped) {
      summary.rowErrors.push(`reconcile disable skipped winner=${skip.winner_id} seat=${skip.sim_account_id}: ${skip.reason}`);
    }
  } catch (e) {
    // Silent-failure F1: reconcile is an operator-run repair command — ANY apply
    // failure is SYSTEMIC (drives errors.length > 0 → non-zero exit / FAILED alert),
    // never a quiet rowErrors line. The txn above already rolled back all writes.
    summary.errors.push(`reconcile: ${(e as Error).message}`);
  }
}

// ============================================================================
// STATUS — per-firm bench inventory
// ============================================================================

async function runStatus(sql: Sql, opts: CliOptions): Promise<number> {
  const coverageRows = await loadFirmCoverage(sql, opts.firm);
  const statsRows = await sql<{
    firm: string;
    target_pa_slots: number;
    target_eval_slots: number;
    testing_n: number;
    graduated_n: number;
    avg_fwd_pa: number | null;
    avg_fwd_eval: number | null;
  }[]>`
    SELECT COALESCE(cfg.firm, b.firm) AS firm,
           COALESCE(MAX(cfg.target_pa_slots), 0)::int AS target_pa_slots,
           COALESCE(MAX(cfg.target_eval_slots), 0)::int AS target_eval_slots,
           COUNT(b.id) FILTER (WHERE b.status = 'testing')::int AS testing_n,
           COUNT(b.id) FILTER (WHERE b.status = 'graduated')::int AS graduated_n,
           AVG(b.forward_score_pa) AS avg_fwd_pa,
           AVG(b.forward_score_eval) AS avg_fwd_eval
    FROM forward_test_config cfg
    FULL OUTER JOIN forward_test_bench b
      ON b.firm = cfg.firm AND b.status IN ('testing', 'graduated')
    WHERE ${opts.firm === null ? sql`true` : sql`COALESCE(cfg.firm, b.firm) = ${opts.firm}`}
    GROUP BY COALESCE(cfg.firm, b.firm)
    ORDER BY 1
  `;
  const statsByFirm = new Map(statsRows.map((row) => [row.firm, row]));
  const coverageByFirm = new Map(coverageRows.map((row) => [row.firm, row]));
  const firms = new Set([...coverageByFirm.keys(), ...statsByFirm.keys()]);
  const rows = [...firms].sort().map((firm) => {
    const coverage = coverageByFirm.get(firm) ?? {
      firm,
      configured: false,
      enabled: false,
      target_bench_size: 0,
      held_accounts: 0,
      active_bench_rows: 0,
      ever_bench_rows: 0,
      held_account_age_hours: null,
    } satisfies FirmCoverageRow;
    const stats = statsByFirm.get(firm);
    return {
      firm,
      target_bench_size: coverage.target_bench_size,
      target_pa_slots: stats?.target_pa_slots ?? 0,
      target_eval_slots: stats?.target_eval_slots ?? 0,
      testing_n: stats?.testing_n ?? 0,
      graduated_n: stats?.graduated_n ?? 0,
      avg_fwd_pa: stats?.avg_fwd_pa ?? null,
      avg_fwd_eval: stats?.avg_fwd_eval ?? null,
      configured: coverage.configured,
      enabled: coverage.enabled,
      held_accounts: coverage.held_accounts,
      active_bench_rows: coverage.active_bench_rows,
      ever_bench_rows: coverage.ever_bench_rows,
      held_account_age_hours: coverage.held_account_age_hours,
      verdict: classifyFirmCoverage(coverage),
    };
  });

  if (opts.json) {
    process.stdout.write(JSON.stringify(rows, null, 2) + '\n');
  } else {
    process.stdout.write('firm        target  pa_target  eval_target  testing  graduated  avg_fwd_pa  avg_fwd_eval  held  enabled  verdict\n');
    process.stdout.write('---------- ------- ---------- ------------ -------- ---------- ----------- ------------- ----- -------- ----------------\n');
    for (const r of rows) {
      const pa = r.avg_fwd_pa === null ? '   n/a' : Number(r.avg_fwd_pa).toFixed(3);
      const ev = r.avg_fwd_eval === null ? '   n/a' : Number(r.avg_fwd_eval).toFixed(3);
      process.stdout.write(
        `${r.firm.padEnd(10)}  ${String(r.target_bench_size).padStart(5)}  ${String(r.target_pa_slots).padStart(8)}  ${String(r.target_eval_slots).padStart(10)}  ${String(r.testing_n).padStart(7)}  ${String(r.graduated_n).padStart(9)}  ${pa.padStart(10)}  ${ev.padStart(12)}  ${String(r.held_accounts).padStart(4)}  ${r.enabled ? 't' : 'f'}       ${r.verdict}\n`,
      );
    }
  }

  const offenders = await assertHeldFirmsHaveBenchCoverage(sql, opts, null, coverageRows);
  for (const row of coverageRows) {
    if (classifyFirmCoverage(row) === 'never_seeded' && !isNeverSeededOffender(row)) {
      process.stderr.write(
        `refresh_bench: ⚠ ${row.firm} has held accounts but ZERO active bench rows (never seeded; within the ${NEVER_SEEDED_GRACE_HOURS}h grace window)\n`,
      );
    }
  }
  return offenders.length > 0 ? COVERAGE_GAP_EXIT_CODE : 0;
}

// ============================================================================
// DRY-RUN EMITTER — prints either tagged SQL or JSON plan.
// ============================================================================

function emitDrySql(opts: CliOptions, tag: string, payload: unknown): void {
  if (opts.json) {
    process.stdout.write(JSON.stringify({ dry_run: true, action: tag, payload }) + '\n');
  } else {
    process.stdout.write(`-- DRY-RUN [${tag}]\n${JSON.stringify(payload, null, 2)}\n\n`);
  }
}

// ============================================================================
// FULL PIPELINE
// PRD §7.3 + #488 order: UPDATE → RETIRE → ENROLL → ROTATE → GRADUATE → PROMOTE → LEARN → DIGEST → ALERT
// ============================================================================

async function runFull(sql: Sql, opts: CliOptions): Promise<RefreshSummary> {
  const summary = freshSummary(opts);

  try {
    await runUpdate(sql, opts, summary);
    await runRetire(sql, opts, summary);
    await runEnroll(sql, opts, summary);
    // #987: reportMatchStalenessImpact already runs at the end of runRotate() itself (so the
    // single-step `rotate` command gets it too) — do NOT call it again here, or the `full`
    // pipeline double-reports (duplicate rowErrors/Telegram-digest lines) since runFull calls
    // runRotate above.
    await runRotate(sql, opts, summary);
    await runGraduate(sql, opts, summary);
    await runPromote(sql, opts, summary);
  } catch (e) {
    summary.errors.push(`runFull aborted: ${(e as Error).message}`);
    await emitTelegramAlert(`refresh_bench full pipeline aborted: ${(e as Error).message}`);
  }

  summary.bypassCount = await countBypassesLast7Days(sql).catch(() => 0);
  summary.finishedAt = new Date().toISOString();

  // Step 6: LEARN (always, even on partial errors).
  if (!opts.dryRun) {
    appendLearning(summary);
  }

  // Step 7: DIGEST.
  if (opts.emitTelegram && !opts.dryRun) {
    await emitTelegramDigest({
      graduations: summary.graduations,
      retirements: summary.retirements,
      enrollments: summary.enrollments,
      rotations: summary.rotations,
      promotions: summary.promotions,
      bypassCount: summary.bypassCount,
      windowStart: summary.startedAt,
      rowErrors: summary.rowErrors,
      coverage: summary.coverage,
      reservedSlices: summary.reservedSlices,
      regimeCapacityFailure: summary.regimeCapacityFailure ?? null,
    });
  }

  return summary;
}

/**
 * runSingleStep — execute a single named step (update/retire/enroll/rotate/graduate/promote),
 * write a learning record (unless dry-run), emit JSON if requested, return exit code.
 * Used for the per-command CLI invocations; `full` uses runFull() instead.
 */
async function runSingleStep(sql: Sql, opts: CliOptions): Promise<number> {
  const s = freshSummary(opts);
  switch (opts.command) {
    case 'update':   await runUpdate(sql, opts, s);   break;
    case 'retire':   await runRetire(sql, opts, s);   break;
    case 'enroll':   await runEnroll(sql, opts, s);   break;
    case 'rotate':   await runRotate(sql, opts, s);   break;
    case 'reconcile': await runReconcile(sql, opts, s); break;
    case 'graduate': await runGraduate(sql, opts, s); break;
    case 'promote':  await runPromote(sql, opts, s);  break;
    case 'enroll-verification-cohort': {
      const exitCode = await runEnrollVerificationCohort(sql, opts, s);
      s.finishedAt = new Date().toISOString();
      if (!opts.dryRun) appendLearning(s);
      if (opts.json) process.stdout.write(JSON.stringify(s, null, 2) + '\n');
      for (const rowErr of s.rowErrors) {
        process.stderr.write(`refresh_bench: row-skip (non-fatal): ${rowErr}\n`);
      }
      for (const errMsg of s.errors) {
        process.stderr.write(`refresh_bench: error: ${errMsg}\n`);
      }
      for (const guardRefusal of s.guardRefusals) {
        process.stderr.write(`refresh_bench: guard-refusal (no write executed; downstream read-only steps still run): ${guardRefusal}\n`);
      }
      for (const coverageGap of s.coverageGaps) {
        process.stderr.write(`refresh_bench: coverage-gap: ${coverageGap}\n`);
      }
      return exitCode === 0 ? resolveExitCode(s) : exitCode;
    }
    default:
      process.stderr.write(`refresh_bench: runSingleStep called with unsupported command ${opts.command}\n`);
      return 2;
  }
  s.finishedAt = new Date().toISOString();
  if (!opts.dryRun) appendLearning(s);
  if (opts.json) process.stdout.write(JSON.stringify(s, null, 2) + '\n');
  for (const rowErr of s.rowErrors) {
    process.stderr.write(`refresh_bench: row-skip (non-fatal): ${rowErr}\n`);
  }
  for (const errMsg of s.errors) {
    process.stderr.write(`refresh_bench: error: ${errMsg}\n`);
  }
  for (const guardRefusal of s.guardRefusals) {
    process.stderr.write(`refresh_bench: guard-refusal (no write executed; downstream read-only steps still run): ${guardRefusal}\n`);
  }
  for (const coverageGap of s.coverageGaps) {
    process.stderr.write(`refresh_bench: coverage-gap: ${coverageGap}\n`);
  }
  return resolveExitCode(s);
}

/** Systemic errors outrank guard refusals, which outrank coverage alarms. */
export function resolveExitCode(
  s: Pick<RefreshSummary, 'errors' | 'guardRefusals' | 'coverageGaps'>,
): number {
  if (s.errors.length > 0) return 5;
  if (s.guardRefusals.length > 0) return GUARD_REFUSAL_EXIT_CODE;
  return s.coverageGaps.length > 0 ? COVERAGE_GAP_EXIT_CODE : 0;
}

export function freshSummary(opts: CliOptions): RefreshSummary {
  const now = new Date().toISOString();
  return {
    startedAt: now,
    finishedAt: now,
    command: opts.command ?? 'full',
    dryRun: opts.dryRun,
    updates: [],
    retirements: [],
    enrollments: [],
    rotations: [],
    graduations: [],
    promotions: [],
    reservedSlices: [],
    errors: [],
    guardRefusals: [],
    coverageGaps: [],
    rowErrors: [],
    bypassCount: 0,
  };
}

// ============================================================================
// WALL-CLOCK WATCHDOG (issue #619)
// ============================================================================
// A one-shot refresh_bench invocation should finish in seconds-to-minutes. On
// 2026-06-15 an `enroll --firm test-single-pass --first-run --confirm` process
// was found pegging a full core at ~100% CPU for 7d10h (issue #619) — a busy
// loop, NOT blocked on the DB (pg_stat_activity showed no active query).
//
// INVESTIGATION (issue ask #2): a full static trace of the `enroll` command path
// found NO unbounded loop. Every loop in this file is a bounded `for…of` over a
// finite array/Map (runEnroll → runCoverageEnrollment / planCoverageEnrollment /
// pickDiversifiedCandidates / enrollFirm / tryEnrollOne / findFreeBenchSeat are
// all bounded); the ONLY `while` is the arg parser (`while (i < argv.length)`),
// which advances `i` on every branch and exits on unknown flags. `--first-run`
// is a DEAD no-op flag — parsed into opts.firstRun but never read by any logic.
// So the busy-loop source is not statically locatable in our enroll code (a
// runtime/library spin — e.g. a driver reconnect loop — or pathological data is
// the likely cause). This watchdog is therefore the catch-all the issue's
// primary ask requests: it bounds total wall-clock for ANY hang, whatever its
// source, and fails loud + exits non-zero.
//
// CRITICAL DESIGN: the watchdog runs in a SEPARATE OS PROCESS, never an in-thread
// `setTimeout`. A `setTimeout` callback can NEVER fire while the main thread is
// CPU-pinned (the exact 100%-CPU failure mode here) — the event loop is starved.
// The child sleeps on its own thread, then fails loud on stderr and SIGKILLs the
// parent PID (SIGKILL → parent exits 137, i.e. non-zero). The child also exits
// harmlessly the instant the parent dies for any other reason (its stdin pipe
// from the parent hits EOF), which both prevents a lingering orphan and closes
// the PID-reuse window — it only ever kills a parent that is provably still alive.

const WATCHDOG_DEFAULT_SEC = 1800; // 30 min — far above the legitimate worst case
                                   // (seconds-to-minutes), far below the 7-day
                                   // runaway it exists to catch.
const WATCHDOG_MAX_SEC = 86400;    // 24h hard ceiling. The child arms
                                   // setTimeout(sec*1000); a value above the ~2^31ms
                                   // (~2147483s) 32-bit timer limit OVERFLOWS to a
                                   // ~1ms timeout in Bun → would SIGKILL the parent
                                   // almost immediately (false-kill). Clamping any
                                   // oversized value DOWN to 24h (never up to ~1ms)
                                   // keeps the cap meaningful instead of degenerate.

/**
 * Resolve the watchdog timeout from REFRESH_BENCH_MAX_RUNTIME_SEC. Fail-SAFE: any
 * missing / empty / non-numeric / < 1 value falls back to the default rather than
 * disabling the guard (a bad env value must never silently uncap the runtime).
 * Oversized values are CLAMPED to WATCHDOG_MAX_SEC (never let a 32-bit setTimeout
 * overflow flip a huge timeout into a ~1ms instant kill).
 */
export function resolveWatchdogSec(raw: string | undefined): number {
  if (raw === undefined) return WATCHDOG_DEFAULT_SEC;
  const trimmed = raw.trim();
  // Strict digits-only: Number.parseInt would truncate '1e9' / '1_800' / '1abc'
  // to 1 (a premature-kill papercut). Reject any non-digit input → default.
  if (!/^\d+$/.test(trimmed)) return WATCHDOG_DEFAULT_SEC;
  const n = Number.parseInt(trimmed, 10);
  if (!Number.isFinite(n) || n < 1) return WATCHDOG_DEFAULT_SEC;
  return Math.min(n, WATCHDOG_MAX_SEC);
}

// Inline child script (run via `bun -e`). argv: <parentPid> <timeoutSec>. Runs on
// its own OS process so it fires even when the parent's main thread busy-loops.
// On parent death (any cause) the inherited stdin pipe EOFs → exit(0), no kill.
const WATCHDOG_CHILD_SRC =
  'const ppid=+process.argv[1],s=+process.argv[2];' +
  "const bail=()=>process.exit(0);" +
  "process.stdin.on('end',bail);process.stdin.on('close',bail);" +
  "try{process.stdin.resume();}catch{}" +
  'setTimeout(()=>{' +
    'try{process.stderr.write("\\uD83D\\uDEA8 refresh_bench WATCHDOG: exceeded "+s+"s wall-clock — SIGKILL pid "+ppid+" (issue #619; set REFRESH_BENCH_MAX_RUNTIME_SEC=<sec> to adjust)\\n");}catch{}' +
    'try{process.kill(ppid,"SIGKILL");}catch{}' +
    'process.exit(1);' +
  '},s*1000);';

interface Watchdog {
  clear: () => void;
  // armed=false ⇒ the watchdog could NOT be started. The entrypoint fail-CLOSES
  // on this (exits non-zero) rather than running uncapped — a refresh that can't
  // arm its runtime cap must not silently re-create the #619 wedge.
  armed: boolean;
}

/**
 * Spawn the separate-process wall-clock watchdog and return a handle. On a spawn
 * failure (e.g. `bun` not on PATH under a cron/systemd launch, ENOENT/EAGAIN/
 * EMFILE) it fails LOUD (🚨 stderr) and returns armed=false so the caller can
 * fail-closed — a watchdog that can't start must NOT leave the run uncapped
 * (SFH + Forge HIGH). `spawnFn` is injectable purely so the failure path is
 * testable; production always uses Bun.spawn.
 */
export function installWatchdog(
  timeoutSec: number,
  spawnFn: typeof Bun.spawn = Bun.spawn,
): Watchdog {
  let child: ReturnType<typeof Bun.spawn> | null = null;
  try {
    // process.execPath is the absolute path to the bun binary that launched this
    // process — using it instead of the bare string 'bun' removes the $PATH lookup
    // that fails under systemd user units (restricted PATH excludes ~/.bun/bin).
    // (issue #689 — forward-test-bench-refresh.service failed nightly because the
    // watchdog could not arm with bare 'bun'.)
    child = spawnFn([process.execPath, '-e', WATCHDOG_CHILD_SRC, String(process.pid), String(timeoutSec)], {
      // stdin: 'pipe' — the parent holds the write end; when the parent process
      // exits (clean OR crash OR external kill) the OS closes it → child EOFs →
      // child exits without killing. stderr inherited so the 🚨 line lands in the
      // same log/terminal the operator/cron wrapper watches.
      stdin: 'pipe',
      stdout: 'ignore',
      stderr: 'inherit',
    });
  } catch (e) {
    process.stderr.write(`🚨 refresh_bench WATCHDOG: could not arm (${(e as Error).message}) — refusing to run uncapped (issue #619)\n`);
    return { clear: () => {}, armed: false };
  }
  let cleared = false;
  return {
    armed: true,
    clear: () => {
      if (cleared) return;
      cleared = true;
      // Close the pipe (→ child EOFs → clean exit) then hard-kill as a backstop.
      try { child?.stdin?.end?.(); } catch { /* already gone */ }
      try { child?.kill(); } catch { /* already gone */ }
    },
  };
}

// ============================================================================
// MAIN
// ============================================================================

async function main(): Promise<number> {
  const opts = parseCli(process.argv.slice(2));
  configureTelegramEmission(opts.emitTelegram);

  if (opts.help) {
    process.stdout.write(USAGE);
    return 0;
  }
  if (opts.command === null) {
    process.stderr.write(USAGE);
    return 2;
  }

  // --re-enroll path (ISC-50, PRD §9 RE_ENROLL). Operator manually re-enrolls a previously
  // retired winner. Steps:
  //  1. Refuse if a non-retired row already exists for this winner_id (idempotency).
  //  2. Load the most recent retired row (carry forward firm + snapshot fields).
  //  3. Re-run all enroll-time guards: assertNoLookAheadLeakage, assertNoContractRoll,
  //     isInstrumentActive, blownRecently, isLiveOnRealAccount, assertNotLiveOnRealAccount.
  //  4. Find a free bench seat.
  //  5. INSERT fresh forward_test_bench row with `status='testing'` + companion live_strategies
  //     row inside one transaction.
  //  6. Telegram alert.
  if (opts.reEnrollWinnerId) {
    const sql = await makeClient();
    try {
      const exitCode = await reEnrollOne(sql, opts.reEnrollWinnerId, opts.dryRun, opts.allowRollTest);
      return exitCode;
    } finally {
      try { await sql.end({ timeout: 5 }); } catch { /* ignore */ }
    }
  }

  try {
    acquireLock();
  } catch (e) {
    if (e instanceof LockAcquisitionError) {
      process.stderr.write(`refresh_bench: ${e.message}\n`);
      return 4;
    }
    throw e;
  }

  installSignalHandlers(() => releaseLock());

  const sql = await makeClient();
  let exitCode = 0;
  try {
    if (opts.command === 'status') {
      exitCode = await runStatus(sql, opts);
    } else if (opts.command === 'full') {
      const s = await runFull(sql, opts);
      if (opts.json) process.stdout.write(JSON.stringify(s, null, 2) + '\n');
      // Non-fatal per-row/per-firm skips: surface for visibility but do NOT fail
      // the cron. One overflowing bench row aborting the whole daily refresh was
      // the 2026-05-31 exit-5 regression this split fixes.
      for (const rowErr of s.rowErrors) {
        process.stderr.write(`refresh_bench: row-skip (non-fatal): ${rowErr}\n`);
      }
      for (const coverageGap of s.coverageGaps) {
        process.stderr.write(`refresh_bench: coverage-gap: ${coverageGap}\n`);
      }
      for (const guardRefusal of s.guardRefusals) {
        process.stderr.write(`refresh_bench: guard-refusal (no write executed; downstream read-only steps still run): ${guardRefusal}\n`);
      }
      if (s.errors.length > 0) {
        // SYSTEMIC failures only — emit to stderr so the cron wrapper's FAILED
        // Telegram carries real context (not a contextless exit 5). Found
        // 2026-05-16: postgres auth failure inside runFull was caught into
        // s.errors[] but never printed.
        for (const errMsg of s.errors) {
          process.stderr.write(`refresh_bench: error: ${errMsg}\n`);
        }
      }
      exitCode = resolveExitCode(s);
    } else {
      exitCode = await runSingleStep(sql, opts);
    }
  } catch (e) {
    const err = e as Error;
    process.stderr.write(`refresh_bench: fatal: ${err.message}\n${err.stack ?? ''}\n`);
    await emitTelegramAlert(`refresh_bench fatal: ${err.message}`).catch(() => { /* best effort */ });
    exitCode = 1;
  } finally {
    try { await sql.end({ timeout: 5 }); } catch { /* ignore */ }
    releaseLock();
  }

  return exitCode;
}

// Bun entrypoint. Gated on `import.meta.main` so test files can `import` the
// module without triggering CLI execution (issue #374 — pure unit tests for
// pickDiversifiedCandidates).
if (import.meta.main) {
  // Arm the separate-process wall-clock watchdog (issue #619) around the ENTIRE
  // run — including parseCli and the --re-enroll early-return path — and clear it
  // on every exit path so a clean run never lingers or false-kills.
  const watchdog = installWatchdog(resolveWatchdogSec(process.env.REFRESH_BENCH_MAX_RUNTIME_SEC));
  if (!watchdog.armed) {
    // Fail-CLOSED (issue #619, SFH/Forge HIGH): a refresh that cannot arm its
    // runtime cap must NOT run uncapped. The 🚨 line from installWatchdog plus
    // this non-zero exit page the (exit-code-driven) cron wrapper instead of
    // silently re-wedging. No lock acquired yet (acquireLock runs inside main).
    process.exit(1);
  }
  main().then((code) => {
    watchdog.clear();
    process.exit(code);
  }).catch((e) => {
    watchdog.clear();
    process.stderr.write(`refresh_bench: unhandled rejection: ${(e as Error).message}\n`);
    releaseLock();
    process.exit(1);
  });
}
