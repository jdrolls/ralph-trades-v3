import { Hono } from 'hono';
import { sql } from '../db';
import { requireBearerAuth } from '../middleware/auth';
import { buildEvidenceVelocityCampaign } from '../lib/evidence-velocity-campaign';

const router = new Hono();
router.use('/api/forward-test/campaign', requireBearerAuth);
const positiveInt = (value: string | undefined, fallback: number, maximum: number) => {
  const parsed = Number(value); return Number.isInteger(parsed) && parsed >= 0 ? Math.min(parsed, maximum) : fallback;
};
const validHistoryDate = (value: string | undefined) => {
  if (!value || !/^\d{4}-\d{2}-\d{2}$/.test(value)) return false;
  const parsed = new Date(`${value}T00:00:00.000Z`);
  return !Number.isNaN(parsed.valueOf()) && parsed.toISOString().slice(0, 10) === value;
};

/**
 * #1100 completed-RTH-session witness memo. The DISTINCT scan over live_bars costs
 * ~3.4 s on prod (a per-day EXISTS probe was ~33 s: weekend/holiday probes walk the
 * captured_at index), and this endpoint is polled by the dashboard against the
 * money-path DB. Past session dates are immutable, so the result for one lower-bound
 * date is reused for a short TTL. Only today's session can appear within the TTL; until
 * it does, today's post-close input resolves to the prior session — a fail-closed
 * duplicate signal, never a hidden one. Errors are never cached.
 */
export const RTH_SESSION_CACHE_TTL_MS = 10 * 60_000;
/** Lookback before the oldest evaluated input: covers the 10-day session lookback of
 *  every session peer (inputs >= oldest - 11 days) with margin. */
const RTH_SESSION_WITNESS_LOOKBACK_DAYS = 22;
let rthSessionCache: { key: string; storedAt: number; rows: unknown[] } | null = null;
/** Test seam: module-scope state otherwise leaks across route tests. */
export function resetRthSessionCacheForTests() { rthSessionCache = null; }

async function loadRthSessionRows(plans: Array<Record<string, any>>): Promise<unknown[]> {
  // Same window as the plans query (latest 20 by generated_at): its oldest input bounds the witness.
  const inputs = plans.map((plan) => new Date(plan.input_as_of).getTime()).filter(Number.isFinite);
  if (inputs.length === 0) return [];
  // Key on the UTC date of the lower bound and query from that date's midnight, so a
  // cached result is exactly what a fresh query for the same key returns (up to new bars).
  const key = new Date(Math.min(...inputs) - RTH_SESSION_WITNESS_LOOKBACK_DAYS * 86_400_000).toISOString().slice(0, 10);
  const nowMs = Date.now();
  if (rthSessionCache && rthSessionCache.key === key && nowMs - rthSessionCache.storedAt >= 0
    && nowMs - rthSessionCache.storedAt < RTH_SESSION_CACHE_TTL_MS) return rthSessionCache.rows;
  const lo = `${key}T00:00:00Z`;
  // NY dates with RTH live_bars — the same existence witness as the #1099 shadow evaluator.
  // captured_at is a sargable superset filter: a bar is never captured before it starts.
  const rows = await sql`SELECT DISTINCT (b.bar_start_utc AT TIME ZONE 'America/New_York')::date::text AS session_date
    FROM live_bars b
    WHERE b.captured_at >= ${lo}::timestamptz AND b.bar_start_utc >= ${lo}::timestamptz AND b.bar_start_utc <= now()
      AND (b.bar_start_utc AT TIME ZONE 'America/New_York')::time >= '09:30'
      AND (b.bar_start_utc AT TIME ZONE 'America/New_York')::time < '16:00'
    ORDER BY 1` as unknown as unknown[];
  rthSessionCache = { key, storedAt: nowMs, rows };
  return rows;
}

router.get('/api/forward-test/campaign', async (c) => {
  const historyDate = c.req.query('history_date');
  if (historyDate !== undefined && !validHistoryDate(historyDate)) {
    return c.json({ error: 'history_date must be a valid YYYY-MM-DD date' }, 400);
  }
  try {
    const limit = Math.max(1, positiveInt(c.req.query('limit'), 50, 100));
    const offset = positiveInt(c.req.query('offset'), 0, Number.MAX_SAFE_INTEGER);
    const snapshots = await sql`SELECT id,snapshot_hash,baseline_denominator,current_denominator,denominator_delta
      FROM archetype_catalog_snapshots WHERE is_current=true ORDER BY id` as any[];
    if (snapshots.length !== 1) throw new Error(`expected exactly one current catalog snapshot, found ${snapshots.length}`);
    const snapshot = snapshots[0];
    const [targets, history, plans, actionCounts, dailyMutations, freshness, persistedBlockers, auditRows, capacityRows, reverseCheckRows,
      canaryConfigRows, canaryLatestEventRows, activationModeRows, activationTransitionRows, activationDrillRows,
      sessionPeerPlans] = await Promise.all([
      sql`SELECT t.archetype_key AS key,t.target_id,t.target_identity,t.strategy_type_id,t.instrument_id,t.identity_unavailable,
        st.category AS strategy_category,t.execution_fingerprint,t.fingerprint_schema_version,t.lifecycle_status,t.lane,t.blockers,
        t.candidate_supply,t.edge_validated_supply,
        COALESCE(av.pooled_matched,0)::int AS pooled_matched,COALESCE(av.pooled_regimes,0)::int AS pooled_regimes,
        COALESCE(av.distinct_seats,0)::int AS distinct_seats,COALESCE(av.verified_seats,0)::int AS verified_seats,
        av.status AS current_status,ev.event_type AS latest_event_type,ev.resulting_lifecycle AS latest_event_lifecycle,
        EXISTS(SELECT 1 FROM archetype_certificate_events ce
          WHERE ce.archetype_key=t.archetype_key AND ce.key_schema_version=t.key_schema_version
            AND ce.execution_fingerprint=t.execution_fingerprint AND ce.fingerprint_schema_version=t.fingerprint_schema_version
            AND ce.event_type IN ('certified','recertified') AND ce.resulting_lifecycle='certified'
            AND ce.status='archetype_verified' AND ce.source_verifier_run_id IS NOT NULL AND ce.source_run_at IS NOT NULL
            AND ce.source_config_version IS NOT NULL AND ce.source_threshold_version IS NOT NULL
            AND ce.pooled_matched >= 20 AND ce.pooled_regimes >= 2 AND ce.distinct_seats >= 3 AND ce.verified_seats >= 3
            AND jsonb_array_length(ce.contributing_seat_ids) > 0 AND jsonb_array_length(ce.contributing_winner_ids) > 0
        ) AS certificate_evidence_current,
        (SELECT max(ce.created_at) FROM archetype_certificate_events ce
          WHERE ce.archetype_key=t.archetype_key AND ce.key_schema_version=t.key_schema_version
            AND ce.execution_fingerprint=t.execution_fingerprint AND ce.fingerprint_schema_version=t.fingerprint_schema_version
            AND ce.event_type IN ('certified','recertified') AND ce.resulting_lifecycle='certified'
        ) AS certificate_granted_at,
        COALESCE((SELECT max(COALESCE(w.trades_per_tradeable_day,b.expected_weekly_trades / 7.0,0))
          FROM winners w LEFT JOIN forward_test_bench b ON b.winner_id=w.id
          WHERE w.id::text IN (SELECT jsonb_array_elements_text(t.edge_candidate_winner_ids))),0)::float AS velocity_per_day,
        COALESCE((SELECT count(*) FROM live_strategies cls JOIN winners cw ON cw.id=cls.winner_id
          JOIN archetype_verdicts cav ON cav.archetype_key=cls.archetype_key AND cav.key_schema_version=t.key_schema_version
            AND cav.execution_fingerprint=t.execution_fingerprint AND cav.fingerprint_schema_version=t.fingerprint_schema_version
          WHERE cls.role='bench' AND cls.is_enabled=true AND cls.archetype_key=t.archetype_key
            AND cw.strategy_type_id=t.strategy_type_id AND cw.instrument_id=t.instrument_id),0)::int AS current_lanes
        FROM archetype_catalog_targets t LEFT JOIN archetype_verdicts av ON av.archetype_key=t.archetype_key
          AND av.key_schema_version=t.key_schema_version AND av.execution_fingerprint=t.execution_fingerprint
          AND av.fingerprint_schema_version=t.fingerprint_schema_version
        LEFT JOIN strategy_types st ON st.id=t.strategy_type_id
        LEFT JOIN LATERAL (SELECT event_type,resulting_lifecycle FROM archetype_certificate_events e
          WHERE e.archetype_key=t.archetype_key AND e.key_schema_version=t.key_schema_version
            AND e.execution_fingerprint=t.execution_fingerprint AND e.fingerprint_schema_version=t.fingerprint_schema_version
          ORDER BY e.created_at DESC,e.id DESC LIMIT 1) ev ON true
        WHERE t.snapshot_id=${snapshot.id} ORDER BY t.archetype_key,t.target_id`,
      historyDate ? sql`SELECT e.archetype_key AS key,e.key_schema_version,e.execution_fingerprint,e.fingerprint_schema_version,
        e.event_type,e.resulting_lifecycle,e.supersedes_fingerprint,e.created_at,
        EXISTS (SELECT 1 FROM archetype_catalog_targets t WHERE t.snapshot_id=${snapshot.id}
          AND t.archetype_key=e.archetype_key AND t.key_schema_version=e.key_schema_version
          AND t.fingerprint_schema_version=e.fingerprint_schema_version) AS schema_version_current,
        EXISTS (SELECT 1 FROM archetype_catalog_targets t WHERE t.snapshot_id=${snapshot.id}
          AND t.archetype_key=e.archetype_key AND t.execution_fingerprint=e.execution_fingerprint
          AND t.fingerprint_schema_version=e.fingerprint_schema_version) AS fingerprint_in_current_catalog
        FROM archetype_certificate_events e
        WHERE e.event_type IN ('reopened','recertified','superseded') AND EXISTS (
          SELECT 1 FROM archetype_catalog_targets t WHERE t.snapshot_id=${snapshot.id} AND t.archetype_key=e.archetype_key
        ) AND ((e.created_at AT TIME ZONE 'America/Denver')::date)::text=${historyDate}
        ORDER BY e.created_at DESC,e.id DESC` : sql`SELECT e.archetype_key AS key,e.key_schema_version,e.execution_fingerprint,e.fingerprint_schema_version,
        e.event_type,e.resulting_lifecycle,e.supersedes_fingerprint,e.created_at,
        EXISTS (SELECT 1 FROM archetype_catalog_targets t WHERE t.snapshot_id=${snapshot.id}
          AND t.archetype_key=e.archetype_key AND t.key_schema_version=e.key_schema_version
          AND t.fingerprint_schema_version=e.fingerprint_schema_version) AS schema_version_current,
        EXISTS (SELECT 1 FROM archetype_catalog_targets t WHERE t.snapshot_id=${snapshot.id}
          AND t.archetype_key=e.archetype_key AND t.execution_fingerprint=e.execution_fingerprint
          AND t.fingerprint_schema_version=e.fingerprint_schema_version) AS fingerprint_in_current_catalog
        FROM archetype_certificate_events e
        WHERE e.event_type IN ('reopened','recertified','superseded') AND EXISTS (
          SELECT 1 FROM archetype_catalog_targets t WHERE t.snapshot_id=${snapshot.id} AND t.archetype_key=e.archetype_key
        ) ORDER BY e.created_at DESC,e.id DESC LIMIT 200`,
      sql`SELECT p.id,p.plan_hash,p.mode,p.generated_at,p.input_as_of,p.body,p.applied_at,
        ((SELECT count(*) FROM evidence_velocity_actions a WHERE a.plan_id=p.id AND a.applied_at IS NOT NULL)
          + (SELECT count(*) FROM evidence_velocity_applied_actions a WHERE a.plan_id=p.id))::int AS recorded_write_count
        FROM evidence_velocity_daily_plans p ORDER BY p.generated_at DESC,p.id DESC LIMIT 20`,
      sql`SELECT a.plan_id,a.disposition,count(*)::int AS count,count(a.applied_at)::int AS applied_count
        FROM evidence_velocity_actions a JOIN (SELECT id FROM evidence_velocity_daily_plans ORDER BY generated_at DESC,id DESC LIMIT 20) p ON p.id=a.plan_id
        GROUP BY a.plan_id,a.disposition ORDER BY a.plan_id,a.disposition`,
      sql`SELECT trading_date,count(*)::int AS mutations FROM evidence_velocity_applied_actions
        WHERE seat_changed AND rolled_back_at IS NULL GROUP BY trading_date ORDER BY trading_date DESC LIMIT 20`,
      sql`SELECT f.plan_id,f.producer,f.observed_at,f.is_fresh,f.blockers FROM evidence_velocity_producer_freshness f
        WHERE f.plan_id=(SELECT id FROM evidence_velocity_daily_plans ORDER BY generated_at DESC,id DESC LIMIT 1) ORDER BY f.producer`,
      sql`WITH latest_plan AS (SELECT id FROM evidence_velocity_daily_plans ORDER BY generated_at DESC,id DESC LIMIT 1)
        SELECT b.target_id,array_agg(b.blocker ORDER BY b.blocker) AS blockers FROM evidence_velocity_target_blockers b
        JOIN latest_plan p ON p.id=b.plan_id GROUP BY b.target_id ORDER BY b.target_id`,
      sql`SELECT
        (SELECT count(*) FROM (SELECT winner_id FROM forward_test_bench WHERE status IN ('testing','graduated') GROUP BY winner_id HAVING count(*)>1) q) AS duplicate_bench_winners,
        (SELECT count(*) FROM (SELECT sim_account_id FROM forward_test_bench WHERE status IN ('testing','graduated') GROUP BY sim_account_id HAVING count(*)>1) q) AS bench_multi_occupancy,
        (SELECT count(*) FROM (SELECT winner_id FROM live_strategies WHERE role='bench' AND is_enabled GROUP BY winner_id HAVING count(*)>1) q) AS duplicate_live_winners,
        (SELECT count(*) FROM (SELECT sim_account_id FROM live_strategies WHERE role='bench' AND is_enabled GROUP BY sim_account_id HAVING count(*)>1) q) AS live_multi_occupancy,
        (SELECT count(*) FROM forward_test_bench b WHERE b.status IN ('testing','graduated') AND NOT EXISTS (SELECT 1 FROM live_strategies ls WHERE ls.winner_id=b.winner_id AND ls.sim_account_id=b.sim_account_id AND ls.role='bench' AND ls.is_enabled)) AS bench_without_live,
        (SELECT count(*) FROM live_strategies ls WHERE ls.role='bench' AND ls.is_enabled AND NOT EXISTS (SELECT 1 FROM forward_test_bench b WHERE b.winner_id=ls.winner_id AND b.sim_account_id=ls.sim_account_id AND b.status IN ('testing','graduated'))) AS live_without_bench,
        (SELECT count(*) FROM forward_test_bench b FULL JOIN live_strategies ls ON ls.winner_id=b.winner_id AND ls.sim_account_id=b.sim_account_id AND ls.role='bench' AND ls.is_enabled WHERE b.status IN ('testing','graduated') AND (ls.id IS NULL OR b.id IS NULL)) AS ledger_divergence`,
      sql`WITH capacity AS (
        SELECT count(*) FILTER (WHERE COALESCE(broker_account_name,name) ~ '^SimRalph-[0-9]+$')::int AS configured_numbered_accounts,
          count(*) FILTER (WHERE role='bench' AND is_active)::int AS active_bench_accounts,
          count(*) FILTER (WHERE role='bench' AND is_active AND EXISTS (SELECT 1 FROM live_strategies ls WHERE ls.sim_account_id=sa.id AND ls.role='bench' AND ls.is_enabled))::int AS occupied_active_bench_seats,
          count(*) FILTER (WHERE role='bench' AND is_active AND NOT EXISTS (SELECT 1 FROM live_strategies ls WHERE ls.sim_account_id=sa.id AND ls.role='bench' AND ls.is_enabled))::int AS cold_spares
        FROM sim_accounts sa
      ) SELECT capacity.*,proven.safe_capacity_ceiling,proven.measured_at
        FROM capacity LEFT JOIN LATERAL (
          SELECT safe_capacity_ceiling,measured_at FROM campaign_safe_capacity_measurements
          WHERE verdict='proven' ORDER BY measured_at DESC,id DESC LIMIT 1
        ) proven ON true`,
      sql`SELECT id,receipt_hash,run_at,status,plan_id,checks,payload
        FROM evidence_velocity_campaign_reverse_check_results ORDER BY run_at DESC,id DESC LIMIT 1`,
      sql`SELECT id,mode,max_actions_per_run,updated_at,updated_by FROM canary_rollout_config ORDER BY id LIMIT 1`,
      sql`SELECT DISTINCT ON (feature_name) id,event_hash,feature_name,action,from_phase,to_phase,
        target_commit,rollback_to_commit,created_at
        FROM canary_rollout_events ORDER BY feature_name,created_at DESC,id DESC`,
      // #1240: the ten #1100 activation stages plus their append-only transition
      // receipts. Read-only here — the audited SQL function is the only write path.
      sql`SELECT mode,stage,enabled,updated_at,updated_by,rollback_procedure
        FROM campaign_activation_modes ORDER BY stage`,
      sql`SELECT id,mode,previous_enabled,new_enabled,actor,reason,rollback_procedure,transitioned_at,rolled_back_from
        FROM campaign_activation_transitions ORDER BY transitioned_at DESC,id DESC LIMIT 50`,
      // Join transition facts at the read boundary. A pair of numeric foreign keys is
      // not proof that the rows enabled, then revoked, this exact drilled mode.
      sql`SELECT d.id,d.started_at::text,d.actor,d.git_head,d.drilled_mode,d.drilled_stage,d.outcome,d.finished_at::text,d.steps,
        d.enable_transition_id,d.rollback_transition_id,d.canary_evidence,d.failure_reason,
        enable_transition.mode AS enable_transition_mode,
        enable_transition.previous_enabled AS enable_previous_enabled,
        enable_transition.new_enabled AS enable_new_enabled,
        enable_transition.actor AS enable_transition_actor,
        enable_transition.transitioned_at::text AS enable_transitioned_at,
        rollback_transition.mode AS rollback_transition_mode,
        rollback_transition.previous_enabled AS rollback_previous_enabled,
        rollback_transition.new_enabled AS rollback_new_enabled,
        rollback_transition.actor AS rollback_transition_actor,
        rollback_transition.transitioned_at::text AS rollback_transitioned_at,
        rollback_transition.rolled_back_from AS rollback_rolled_back_from
        FROM campaign_activation_drill_runs d
        LEFT JOIN campaign_activation_transitions enable_transition ON enable_transition.id=d.enable_transition_id
        LEFT JOIN campaign_activation_transitions rollback_transition ON rollback_transition.id=d.rollback_transition_id
        ORDER BY d.finished_at DESC NULLS LAST,d.id DESC LIMIT 1`,
      // #1100 exact-session duplicate lookup: every persisted plan whose input could
      // resolve to the same completed session as an evaluated plan (a session is at
      // most 10 days before its input), bounded by time and never by a row count.
      sql`WITH evaluated AS (SELECT input_as_of FROM evidence_velocity_daily_plans ORDER BY generated_at DESC,id DESC LIMIT 20),
        bounds AS (SELECT min(input_as_of) - interval '11 days' AS lo FROM evaluated)
        SELECT p.id,p.mode,p.input_as_of,p.applied_at,
        ((SELECT count(*) FROM evidence_velocity_actions a WHERE a.plan_id=p.id AND a.applied_at IS NOT NULL)
          + (SELECT count(*) FROM evidence_velocity_applied_actions a WHERE a.plan_id=p.id))::int AS recorded_write_count
        FROM evidence_velocity_daily_plans p CROSS JOIN bounds
        WHERE p.input_as_of >= bounds.lo ORDER BY p.input_as_of DESC,p.id DESC`,
    ]) as any[];
    const rthSessionRows = await loadRthSessionRows(plans);
    return c.json(buildEvidenceVelocityCampaign({ snapshot, targets, fingerprint_history: history, plans, action_counts: actionCounts,
      daily_mutations: dailyMutations, producer_freshness: freshness, persisted_blockers: persistedBlockers,
      audit: auditRows[0], capacity: capacityRows[0], reverse_check: reverseCheckRows[0],
      canary_config: canaryConfigRows[0], canary_latest_events: canaryLatestEventRows,
      activation_modes: activationModeRows, activation_transitions: activationTransitionRows,
      activation_drill: activationDrillRows[0], rth_session_dates: rthSessionRows,
      session_peer_plans: sessionPeerPlans }, { limit, offset }));
  } catch (error) {
    console.error('Evidence velocity campaign projection error:', error);
    return c.json({ error: 'evidence velocity campaign data-contract failure' }, 500);
  }
});
export default router;
