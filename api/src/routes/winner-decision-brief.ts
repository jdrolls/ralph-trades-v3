import { assessFreshness } from '../lib/leaderboard-freshness';
import { toUtcIso, type BacktestSynchronizationStatus } from './live-backtest-history';
import { rankDiscoveryCandidates, validateDiscoveryPublication, type DiscoveryPublication } from '../lib/discovery-contract';

export type EvidenceHealth =
  | 'strong' | 'passing' | 'degraded' | 'critical'
  | 'insufficient' | 'unavailable' | 'stale';

/**
 * #1343 AC7 regime state. Deliberately NOT a score band.
 *
 * `classifyScore` below buckets the 0-100 proxy score, which cannot arbitrate a
 * regime on its own -- both directions are documented on prod:
 *   - `Cosmic Defender-daad` scored 21.5 ("critical" band) at +$2,775 over 349
 *     trades and was correctly KEPT.
 *   - `Phantom Hawk` scored 0.0 at -$3,321 over 116 trades and was correctly KILLED.
 *   - a 0.0 over 4 trades is a thin sample, not a failure.
 * So the regime verdict reads net dollars over a trade floor, and the band is
 * carried alongside it as a separate, non-authoritative signal.
 */
export type RegimeState = 'working' | 'not_working' | 'insufficient' | 'unmeasured';

/** Matches the SQL floor in scripts/migrate_2026-07-30_recent_window_metrics.sql. */
export const REGIME_TRADE_FLOOR = 10;

export function regimeState(
  netProfit: number | null | undefined,
  tradeCount: number | null | undefined,
): RegimeState {
  const net = num(netProfit);
  const trades = num(tradeCount);
  if (net == null || trades == null) return 'unmeasured';
  if (trades < REGIME_TRADE_FLOOR) return 'insufficient';
  return net > 0 ? 'working' : 'not_working';
}

/** Whole days between `scoredAt` and `now`; null when the timestamp is unusable. */
export function evidenceAgeDays(
  scoredAt: string | Date | null | undefined,
  now: Date,
): number | null {
  if (scoredAt == null) return null;
  const then = scoredAt instanceof Date ? scoredAt : new Date(scoredAt);
  const ms = then.getTime();
  if (!Number.isFinite(ms)) return null;
  return Math.floor((now.getTime() - ms) / 86_400_000);
}

export type WinnerDecisionRow = {
  id: string;
  name?: string | null;
  strategy_type_id: string;
  instrument_id: string;
  base_timeframe?: string | null;
  winner_mode?: string | null;
  edge_status?: string | null;
  edge_validated_at?: string | Date | null;
  oos_trade_count?: number | string | null;
  oos_expectancy?: number | string | null;
  oos_ci_low?: number | string | null;
  discovery_data_end?: string | Date | null;
  recent_score?: number | string | null;
  recent_score_at?: string | Date | null;
  fresh_score?: number | string | null;
  fresh_score_at?: string | Date | null;
  fresh_data_end?: string | Date | null;
  apex_potential_score?: number | string | null;
  created_at?: string | Date | null;
  sl_floor_status?: 'pass' | 'fail' | 'unknown' | null;
  sl_ticks?: number | string | null;
  min_sl_ticks?: number | string | null;
  discovery_publication?: unknown;
};

export type DiscoveryDecisionEvidence = {
  publication_id: string;
  as_of: string | null;
  source: { snapshot_id: string | null; snapshot_hash: string | null; revision: string | null };
  policy: { version: string | null; validation_status: string | null };
  conditionality: { recommendation_eligible: boolean; status: string | null; explanation: string };
  metrics: Record<string, { value: number | null; label: string; window: string; unit: string; source_path: string }>;
};

function discoveryMetric(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? value : null;
}

/** Project publisher evidence for display; this function does not rank or authorize candidates. */
export function buildDiscoveryDecisionEvidence(publicationValue: unknown, winnerId: string): DiscoveryDecisionEvidence | null {
  if (!publicationValue || typeof publicationValue !== 'object' || Array.isArray(publicationValue)) return null;
  const wrapper = publicationValue as Record<string, unknown>;
  const payload = wrapper.payload && typeof wrapper.payload === 'object' && !Array.isArray(wrapper.payload) ? wrapper.payload as Record<string, unknown> : wrapper;
  const publicationId = typeof wrapper.publication_id === 'string' ? wrapper.publication_id : typeof payload.publication_id === 'string' ? payload.publication_id : null;
  const candidates = Array.isArray(payload.items) ? payload.items : Array.isArray(payload.candidates) ? payload.candidates : [];
  const candidate = candidates.find((entry) => entry && typeof entry === 'object' && !Array.isArray(entry) && ((entry as Record<string, unknown>).winner_id ?? (entry as Record<string, unknown>).candidate_id) === winnerId) as Record<string, unknown> | undefined;
  if (!publicationId || !candidate) return null;
  const publication = payload as DiscoveryPublication;
  const validationError = validateDiscoveryPublication(publication, publicationId);
  const rankedIds = validationError ? new Set<string>() : new Set(rankDiscoveryCandidates(publication).map((row) => String(row.winner_id ?? row.candidate_id ?? '')));
  const eligible = validationError === null && rankedIds.has(winnerId);
  const research = researchRecord(candidate.research);
  const recent = researchRecord(research.recent);
  const forward = researchRecord(research.forward);
  const policy = researchRecord(payload.policy);
  const source = researchRecord(payload.source);
  return {
    publication_id: publicationId,
    as_of: typeof payload.as_of === 'string' ? payload.as_of : null,
    source: { snapshot_id: typeof source.snapshot_id === 'string' ? source.snapshot_id : null, snapshot_hash: typeof source.snapshot_hash === 'string' ? source.snapshot_hash : null, revision: typeof source.revision === 'string' ? source.revision : null },
    policy: { version: typeof policy.version === 'string' ? policy.version : null, validation_status: typeof policy.validation_status === 'string' ? policy.validation_status : null },
    conditionality: { recommendation_eligible: eligible, status: typeof research.status === 'string' ? research.status : null, explanation: eligible ? 'Eligible under the published discovery policy; this is research evidence, not a deployment authorization.' : `Research evidence only; publisher validation is ${validationError ?? 'not satisfied by this candidate'}.` },
    metrics: {
      recent_strength: { value: discoveryMetric(recent.strength), label: 'Discovery recent strength', window: `${String(recent.window_start ?? 'unknown')} to ${String(recent.window_end ?? 'unknown')}`, unit: 'publisher score', source_path: 'research.recent.strength' },
      recent_net_profit: { value: discoveryMetric(recent.net_profit), label: 'Discovery recent net profit', window: `${String(recent.window_start ?? 'unknown')} to ${String(recent.window_end ?? 'unknown')}`, unit: 'USD', source_path: 'research.recent.net_profit' },
      eval_pass_probability_5_sessions: { value: discoveryMetric(forward.pass_probability_5_sessions), label: 'Evaluation pass probability lower bound', window: '5 evaluation sessions', unit: 'probability (0–1)', source_path: 'research.forward.pass_probability_5_sessions' },
      forward_failure_probability: { value: discoveryMetric(forward.failure_probability), label: 'Discovery replay failure upper bound', window: 'Historical replay evidence', unit: 'probability (0–1), replay upper bound', source_path: 'research.forward.failure_probability' },
    },
  };
}

function researchRecord(value: unknown): Record<string, unknown> {
  return value && typeof value === 'object' && !Array.isArray(value) ? value as Record<string, unknown> : {};
}

export type DecisionSeatRow = {
  id: number | string;
  sim_account_id: number | string;
  account_name?: string | null;
  role?: string | null;
  is_enabled?: boolean | null;
  account_active?: boolean | null;
  execution_status?: string | null;
  execution_verified_at?: string | Date | null;
  matched_trades?: number | string | null;
  t0_count?: number | string | null;
  t1_count?: number | string | null;
  t2_count?: number | string | null;
  regime_buckets_covered?: number | string | null;
  pnl_gap?: number | string | null;
  fail_reason?: string | null;
  archetype_key?: string | null;
  archetype_status?: string | null;
  inherited_status?: string | null;
  firm?: string | null;
  account_size?: number | string | null;
  promotion_cap_block_reason?: string | null;
};

export type FirmCandidateRow = {
  firm: string;
  account_size?: number | string | null;
  contract_compatible?: boolean | null;
  decision_score?: number | string | null;
};

export type FirmDecision = {
  firm: string;
  account_size: number | null;
  compatible: boolean;
  available_account_count: number;
  recommended_account: {
    sim_account_id: number;
    account_name: string | null;
    status: string | null;
  } | null;
  estimated_cost_to_funded: number | null;
  diversification_impact: {
    enabled_strategy_count: number;
    impact: 'none' | 'loaded' | 'concentrated';
    message: string;
  };
} | null;

export type DecisionHistory = {
  synchronization: BacktestSynchronizationStatus;
  recent_trade_count: number;
  recent_net_pnl: number;
  recent_profit_factor: number | null;
  recent_wins: number;
  recent_losses: number;
};

const num = (value: unknown): number | null => {
  if (value == null) return null;
  const n = Number(value);
  return Number.isFinite(n) ? n : null;
};
const int = (value: unknown): number => Math.max(0, Math.trunc(num(value) ?? 0));

export function classifyScore(
  score: unknown,
  options: { tradeCount?: number | null; stale?: boolean } = {},
): EvidenceHealth {
  const value = num(score);
  if (value == null || value < 0 || value > 100) return 'unavailable';
  if (options.stale) return 'stale';
  if (options.tradeCount != null && options.tradeCount < 10) return 'insufficient';
  if (value >= 70) return 'strong';
  if (value >= 50) return 'passing';
  if (value >= 30) return 'degraded';
  return 'critical';
}

function scoreEvidence(
  kind: 'recent_proxy_30d' | 'fresh_proxy_all_history' | 'discovery_apex_simulation',
  rawValue: unknown,
  scoredAt: string | Date | null | undefined,
  options: { tradeCount?: number | null; stale?: boolean; now?: Date } = {},
) {
  const value = num(rawValue);
  const valid = value != null && value >= 0 && value <= 100;
  return {
    kind,
    value: valid ? value : null,
    valid,
    classification: classifyScore(rawValue, options),
    scored_at: toUtcIso(scoredAt),
    // #1343 AC8: a 7-week-old score must never present identically to a current
    // one. `Omega Widow-497c` was recommended off a recent_score stamped
    // 2026-06-06 that rendered exactly like a same-day score; this is the field
    // that makes that visible at the decision surface.
    age_days: options.now ? evidenceAgeDays(scoredAt, options.now) : null,
    trade_count: options.tradeCount ?? null,
  };
}

function normalizeSeat(row: DecisionSeatRow) {
  return {
    id: int(row.id),
    sim_account_id: int(row.sim_account_id),
    account_name: row.account_name ?? null,
    role: row.role === 'live' ? 'live' as const : 'bench' as const,
    is_enabled: row.is_enabled === true,
    account_active: row.account_active === true,
    execution_status: row.execution_status ?? 'pending',
    execution_verified_at: toUtcIso(row.execution_verified_at),
    matched_trades: int(row.matched_trades),
    t0_count: int(row.t0_count),
    t1_count: int(row.t1_count),
    t2_count: int(row.t2_count),
    regime_buckets_covered: int(row.regime_buckets_covered),
    pnl_gap: num(row.pnl_gap),
    fail_reason: row.fail_reason ?? null,
    archetype_key: row.archetype_key ?? null,
    archetype_status: row.archetype_status ?? null,
    inherited_status: row.inherited_status ?? null,
    firm: row.firm ?? null,
    account_size: num(row.account_size),
    promotion_cap_block_reason: row.promotion_cap_block_reason === undefined
      ? 'Promotion cap status unavailable.'
      : row.promotion_cap_block_reason,
  };
}

/** Compatibility outranks preferred account size; no rows means no fit claim. */
export function selectFirmCandidate(rows: FirmCandidateRow[]): FirmCandidateRow | null {
  return [...rows].sort((a, b) => {
    const compatible = Number(b.contract_compatible === true) - Number(a.contract_compatible === true);
    if (compatible !== 0) return compatible;
    const preferredSize = Number(Number(b.account_size) === 50_000) - Number(Number(a.account_size) === 50_000);
    if (preferredSize !== 0) return preferredSize;
    return (num(b.decision_score) ?? -Infinity) - (num(a.decision_score) ?? -Infinity);
  })[0] ?? null;
}

type Blocker = { code: string; severity: 'critical' | 'warning' | 'info'; message: string };
const severityOrder = { critical: 0, warning: 1, info: 2 } as const;

export function buildDecisionBrief(input: {
  winner: WinnerDecisionRow;
  seats: DecisionSeatRow[];
  history: DecisionHistory;
  firm: FirmDecision;
  invariantEnforced: boolean;
  discovery?: DiscoveryDecisionEvidence | null;
  now?: Date;
}) {
  const { winner, history, firm } = input;
  const now = input.now ?? new Date();
  const seats = input.seats.map(normalizeSeat);
  const edgeStatus = winner.edge_status ?? 'discovered';
  // #1473 — L1 rejection is now TWO literals: 'edge_rejected' (one appeal outstanding) and
  // 'edge_rejected_final' (appeal spent and upheld at the stricter bar). Comparing against the
  // single literal would show the MOST definitively rejected winners as merely 'pending' with
  // L2/L3 unlocked — the exact opposite of the truth, on an operator-facing money-path brief.
  const edgeRejected = edgeStatus === 'edge_rejected' || edgeStatus === 'edge_rejected_final';
  const freshness = assessFreshness(toUtcIso(winner.fresh_data_end), now);
  const liveSeats = seats.filter((s) => s.role === 'live' && s.is_enabled && s.account_active);
  const verifiedSeats = seats.filter((s) => s.execution_status === 'execution_verified');
  const promotionEligibleSeats = verifiedSeats.filter(
    (s) => s.role === 'bench'
      && s.promotion_cap_block_reason == null
      && firm?.recommended_account?.sim_account_id === s.sim_account_id,
  );
  const failedSeats = seats.filter((s) => s.execution_status === 'exec_failed' || s.execution_status === 'quarantined');
  const activeVerification = seats.filter((s) => s.execution_status === 'verifying');

  const recent = scoreEvidence('recent_proxy_30d', winner.recent_score, winner.recent_score_at, {
    tradeCount: history.recent_trade_count,
    stale: freshness.stale,
    now,
  });
  const fresh = scoreEvidence('fresh_proxy_all_history', winner.fresh_score, winner.fresh_score_at, {
    stale: freshness.stale,
    now,
  });
  const original = scoreEvidence('discovery_apex_simulation', winner.apex_potential_score, winner.created_at, { now });

  // #1343 AC7: the dollar-arbitrated regime verdict, computed independently of
  // the score band above. `history` carries the synchronized 30-day payload, so
  // this is the same window `recent_score` describes.
  const regime = {
    state: history.synchronization === 'missing' || history.synchronization === 'mismatched'
      ? 'unmeasured' as const
      : regimeState(history.recent_net_pnl, history.recent_trade_count),
    recent_net_pnl: history.recent_net_pnl ?? null,
    recent_trade_count: history.recent_trade_count ?? null,
    trade_floor: REGIME_TRADE_FLOOR,
    basis: 'net dollars over the trailing 30-day window, gated by a 10-trade floor',
  };
  const health: EvidenceHealth = history.synchronization === 'mismatched' || history.synchronization === 'missing'
    ? 'unavailable'
    : recent.classification;

  const l1Status = edgeStatus === 'edge_validated' ? 'passed' as const
    : edgeRejected ? 'failed' as const
      : 'pending' as const;
  const l2Status = edgeRejected ? 'locked' as const
    : verifiedSeats.length > 0 ? 'passed' as const
      : activeVerification.length > 0 ? 'in_progress' as const
        : failedSeats.length > 0 && failedSeats.length === seats.length ? 'failed' as const
          : 'pending' as const;
  const l3Status = edgeRejected ? 'locked' as const
    : liveSeats.length > 0 ? 'passed' as const : 'pending' as const;
  const currentLevel = liveSeats.length > 0 ? 'L3' as const
    : verifiedSeats.length > 0 ? 'L2' as const
      : edgeStatus === 'edge_validated' ? 'L1' as const : 'L0' as const;
  const slFloorStatus = winner.sl_floor_status === 'pass' ? 'pass' as const
    : winner.sl_floor_status === 'fail' ? 'fail' as const : 'unknown' as const;
  const slTicks = num(winner.sl_ticks);
  const minSlTicks = num(winner.min_sl_ticks);
  const hasSlFloorRisk = slFloorStatus !== 'pass';

  const blockers: Blocker[] = [];
  if (hasSlFloorRisk) {
    // `instrument_sl_floor` predicts whether the broker may reject the configured
    // stop. It is a diagnostic risk, not an authorization gate: deployment still
    // preserves the configured stop and the broker remains authoritative on reject.
    blockers.push({
      code: 'sub_floor',
      severity: 'warning',
      message: slFloorStatus === 'fail'
        ? `Model stop-floor status=fail: sl_ticks=${slTicks ?? 'unknown'} is below the ${minSlTicks ?? 'unknown'}-tick floor for ${winner.instrument_id}. The configured stop is unchanged; this is a broker stop-through-rejection risk, not a deployment veto.`
        : `Model stop-floor status=unknown for ${winner.instrument_id}: sl_ticks=${slTicks ?? 'unknown'}, floor=${minSlTicks ?? 'unknown'}. The configured stop is unchanged; broker stop-through-rejection risk cannot be assessed and is not a deployment veto.`,
    });
  }
  if (!recent.valid || !fresh.valid || !original.valid) {
    blockers.push({ code: 'invalid_score', severity: 'critical', message: 'One or more scores are missing or outside the declared 0–100 range.' });
  }
  if (history.synchronization === 'missing') {
    blockers.push({ code: 'fresh_trades_missing', severity: 'critical', message: 'No synchronized fresh trade payload is available.' });
  } else if (history.synchronization === 'mismatched') {
    blockers.push({ code: 'fresh_trades_mismatched', severity: 'critical', message: 'Fresh score and trade payload timestamps do not match.' });
  } else if (history.synchronization === 'empty') {
    blockers.push({ code: 'insufficient_recent_sample', severity: 'warning', message: 'The synchronized recent window contains no trades.' });
  }
  if (freshness.stale) {
    blockers.push({ code: 'stale_current_data', severity: 'critical', message: 'Current evidence data is stale or its data-through date is unknown.' });
  }
  if (recent.classification === 'critical') {
    // #1343 AC7: a critical BAND alone does not justify a critical blocker. When
    // the same window is net-positive over the trade floor, the winner is still
    // working (`Cosmic Defender-daad`: band critical at 21.5, +$2,775 / 349
    // trades, correctly kept) -- so degrade to a warning that names the conflict
    // instead of blocking the deploy on the band.
    if (regime.state === 'working') {
      blockers.push({
        code: 'recent_band_conflicts_with_dollars',
        severity: 'warning',
        message: `Recent score sits in the critical band but the same 30-day window is net-positive (${history.recent_net_pnl.toLocaleString('en-US', { style: 'currency', currency: 'USD' })} over ${history.recent_trade_count} trades). Dollars arbitrate; review rather than reject.`,
      });
    } else {
      blockers.push({ code: 'critical_recent_evidence', severity: 'critical', message: `Recent evidence is critical over ${history.recent_trade_count} trades.` });
    }
  } else if (recent.classification === 'degraded') {
    blockers.push({ code: 'degraded_recent_evidence', severity: 'warning', message: `Recent evidence is degraded over ${history.recent_trade_count} trades.` });
  } else if (recent.classification === 'insufficient') {
    blockers.push({ code: 'insufficient_recent_sample', severity: 'warning', message: `Recent evidence has only ${history.recent_trade_count} trades; at least 10 are required.` });
  }
  if (edgeRejected) {
    blockers.push({ code: 'edge_rejected', severity: 'critical',
      message: edgeStatus === 'edge_rejected_final'
        ? 'L1 edge validation rejected this winner and its one appeal was upheld (terminal); later levels are locked.'
        : 'L1 edge validation rejected this winner; later levels are locked. One appeal remains available.' });
  } else if (edgeStatus !== 'edge_validated') {
    blockers.push({ code: 'edge_not_validated', severity: 'warning', message: 'L1 edge validation has not passed.' });
  }
  if (edgeStatus === 'edge_validated' && verifiedSeats.length === 0) {
    blockers.push({ code: 'execution_not_verified', severity: 'warning', message: activeVerification.length > 0 ? 'L2 execution verification is in progress.' : 'Awaiting an execution-verified bench seat.' });
  }
  if (verifiedSeats.length > 0 && promotionEligibleSeats.length === 0 && liveSeats.length === 0) {
    const reasons = [...new Set(verifiedSeats.map((s) => s.promotion_cap_block_reason).filter(Boolean))];
    blockers.push({
      code: 'promotion_cap_blocked', severity: 'critical',
      message: reasons.length > 0 ? `Canonical promotion cap blocks every verified seat: ${reasons.join('; ')}` : 'No execution-verified bench seat is eligible for guarded promotion.',
    });
  }
  if (!input.invariantEnforced) {
    blockers.push({ code: 'promotion_guard_unavailable', severity: 'critical', message: 'The server promotion invariant is not enforced.' });
  }
  if (!firm) {
    blockers.push({ code: 'firm_fit_unavailable', severity: 'critical', message: 'No server-authoritative firm recommendation is available.' });
  } else {
    if (!firm.compatible) blockers.push({ code: 'firm_incompatible', severity: 'critical', message: `${firm.firm} is incompatible with this strategy or contract.` });
    if (firm.available_account_count < 1) blockers.push({ code: 'no_available_account', severity: 'warning', message: `${firm.firm} has no available account for deployment.` });
  }
  blockers.sort((a, b) => severityOrder[a.severity] - severityOrder[b.severity]);

  const acceptableHealth = recent.classification === 'strong' || recent.classification === 'passing';
  const eligible = liveSeats.length === 0
    && edgeStatus === 'edge_validated'
    && promotionEligibleSeats.length > 0
    && history.synchronization === 'current'
    && !freshness.stale
    && recent.valid && fresh.valid && original.valid
    && acceptableHealth
    && input.invariantEnforced
    && firm != null && firm.compatible && firm.available_account_count > 0;

  const warning = recent.classification === 'critical' && history.recent_trade_count >= 10
    ? `Recent evidence is critical: ${history.recent_net_pnl.toLocaleString('en-US', { style: 'currency', currency: 'USD' })}, PF ${history.recent_profit_factor?.toFixed(3) ?? 'n/a'}, ${history.recent_wins}W / ${history.recent_losses}L over ${history.recent_trade_count} trades. This does not automatically change the canonical pipeline level.`
    : null;

  const nextAction = (() => {
    if (liveSeats.length > 0) return { kind: 'view_live' as const, label: 'View live strategy' };
    if (edgeRejected || (seats.length > 0 && seats.every((s) => s.execution_status === 'quarantined' || s.execution_status === 'exec_failed'))) return { kind: 'none' as const, label: 'No deployment action available' };
    if (verifiedSeats.length > 0) return { kind: 'review_deployment' as const, label: 'Review deployment' };
    if (recent.classification === 'critical' || history.synchronization === 'mismatched' || freshness.stale) return { kind: 'investigate_evidence' as const, label: 'Investigate current evidence' };
    if (edgeStatus === 'edge_validated') return { kind: 'view_bench_eligibility' as const, label: 'View bench eligibility' };
    if (!edgeRejected) return { kind: 'view_validation' as const, label: 'View validation details' };
    return { kind: 'none' as const, label: 'No deployment action available' };
  })();

  return {
    identity: {
      id: winner.id,
      name: winner.name ?? null,
      strategy_type: winner.strategy_type_id,
      instrument: winner.instrument_id,
      timeframe: winner.base_timeframe ?? '1m',
      winner_mode: winner.winner_mode ?? null,
    },
    verification: {
      current_level: currentLevel,
      stages: [
        { level: 'L0' as const, label: 'Discovered', grain: 'winner' as const, status: 'passed' as const, detail: 'Backtested edge candidate exists.' },
        { level: 'L1' as const, label: 'Edge-Validated', grain: 'winner' as const, status: l1Status, detail: edgeStatus === 'edge_validated' ? 'Out-of-sample edge passed.' : edgeRejected ? 'Out-of-sample edge rejected.' : 'Awaiting out-of-sample validation.' },
        { level: 'L2' as const, label: 'Exec-Verified', grain: 'seat' as const, status: l2Status, detail: verifiedSeats.length > 0 ? `${verifiedSeats.length} execution-verified ${verifiedSeats.length === 1 ? 'seat' : 'seats'}.` : activeVerification.length > 0 ? `${activeVerification.length} seat verification in progress.` : 'Awaiting bench seat evidence.' },
        { level: 'L3' as const, label: 'Live', grain: 'seat' as const, status: l3Status, detail: liveSeats.length > 0 ? `${liveSeats.length} active live ${liveSeats.length === 1 ? 'seat' : 'seats'}.` : 'No active live seat.' },
      ],
      seats,
    },
    edge: {
      status: edgeStatus,
      validated_at: toUtcIso(winner.edge_validated_at),
      oos_trade_count: num(winner.oos_trade_count),
      oos_expectancy: num(winner.oos_expectancy),
      oos_ci_low: num(winner.oos_ci_low),
      discovery_data_end: toUtcIso(winner.discovery_data_end),
    },
    evidence: {
      health,
      regime,
      recent,
      fresh,
      original,
      freshness,
      synchronization: history.synchronization,
      warning,
      models_comparable: false as const,
    },
    discovery: input.discovery ?? null,
    deployment: {
      eligible,
      already_live: liveSeats.length > 0,
      invariant_enforced: input.invariantEnforced,
      promotion_seat_id: promotionEligibleSeats[0]?.id ?? null,
      promotion_cap_blocker: promotionEligibleSeats.length > 0
        ? null
        : verifiedSeats.map((s) => s.promotion_cap_block_reason).find((reason) => reason != null) ?? null,
      recommended_firm: firm,
    },
    blockers,
    next_action: nextAction,
  };
}
