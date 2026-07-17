/** #1099 real Postgres.js JSONB parameter regression (run by migration shell test). */
import postgres from 'postgres';
import {
  persistEvidenceVelocityPlan,
  type Action,
  type EvidenceVelocityPlan,
} from '../evidence_velocity_allocator.ts';

const url = process.env.DATABASE_URL;
if (!url) throw new Error('DATABASE_URL is required');

const action: Action = {
  key: 'driver-object-action', disposition: 'blocked', classification: 'blocked_data',
  live_strategy_id: 1, winner_id: '00000000-0000-0000-0000-000000000001',
  fingerprint: 'driver-fp', reason: 'blocked_data', projected_days: null,
};
const plan: EvidenceVelocityPlan = {
  schema_version: 'evidence-velocity-plan/v2', input_as_of: '2026-07-17T12:00:00.000Z',
  freshness: { fresh: true, blockers: [] }, max_changes: 10,
  target_allocations: [{
    target_id: 'driver-target', archetype_key: 'driver-arc', fingerprint: 'driver-fp', priority: 1,
    lanes: [{ lane: 1, winner_id: null, sim_account_id: null, blocker: 'candidate_supply', reason: 'candidate_supply' },
      { lane: 2, winner_id: null, sim_account_id: null, blocker: 'candidate_supply', reason: 'candidate_supply' },
      { lane: 3, winner_id: null, sim_account_id: null, blocker: 'candidate_supply', reason: 'candidate_supply' },
      { lane: 4, winner_id: null, sim_account_id: null, blocker: 'candidate_supply', reason: 'candidate_supply' }],
    blockers: ['candidate_supply'],
  }],
  actions: [action],
  summary: { keep: 0, repair: 0, replace_candidate: 0, release_certified: 0, blocked: 1 },
};

async function expectReject(operation: () => Promise<unknown>, fragment: string): Promise<void> {
  try {
    await operation();
  } catch (error) {
    if (error instanceof Error && error.message.includes(fragment)) return;
    throw error;
  }
  throw new Error(`expected operation to reject with ${fragment}`);
}

const sql = postgres(url, { max: 1 });
try {
  // This is the exact former production shape: a string parameter cast to
  // jsonb. It must reject before the plan row or trigger-expanded rows exist.
  await expectReject(
    () => sql.begin(async (tx) => {
      await tx`INSERT INTO evidence_velocity_plans(plan_hash,mode,input_as_of,body) VALUES ('driver-legacy-string-plan','observe',${plan.input_as_of},${JSON.stringify(plan)}::jsonb)`;
    }),
    'evidence velocity plan body must be an evidence-velocity-plan/v2 object',
  );
  const legacyPlanCount = await sql<{ count: string }[]>`SELECT count(*)::text FROM evidence_velocity_plans WHERE plan_hash='driver-legacy-string-plan'`;
  const legacyChildCount = await sql<{ count: string }[]>`SELECT count(*)::text FROM evidence_velocity_producer_freshness`;
  if (legacyPlanCount[0].count !== '0' || legacyChildCount[0].count !== '0') {
    throw new Error('pre-stringified plan persisted a row or child evidence');
  }

  const planId = await sql.begin((tx) => persistEvidenceVelocityPlan(tx, 'driver-object-plan', 'observe', plan));
  const shape = await sql<{ body_type: string; payload_type: string; classification: string | null; freshness_count: string; allocation_count: string; blocker_count: string }[]>`
    SELECT jsonb_typeof(p.body) AS body_type, jsonb_typeof(a.payload) AS payload_type,
      a.payload->>'classification' AS classification,
      (SELECT count(*)::text FROM evidence_velocity_producer_freshness WHERE plan_id=p.id) AS freshness_count,
      (SELECT count(*)::text FROM evidence_velocity_target_allocations WHERE plan_id=p.id) AS allocation_count,
      (SELECT count(*)::text FROM evidence_velocity_target_blockers WHERE plan_id=p.id) AS blocker_count
    FROM evidence_velocity_plans p JOIN evidence_velocity_actions a ON a.plan_id=p.id
    WHERE p.id=${planId} AND a.action_key='driver-object-action'`;
  const row = shape[0];
  if (!row || row.body_type !== 'object' || row.payload_type !== 'object' || row.classification !== 'blocked_data'
    || row.freshness_count !== '3' || row.allocation_count !== '4' || row.blocker_count !== '1') {
    throw new Error(`Postgres.js object binding did not persist the expected JSONB shape: ${JSON.stringify(row)}`);
  }

  await expectReject(
    () => sql.begin(async (tx) => {
      await tx`INSERT INTO evidence_velocity_actions(plan_id,action_key,disposition,live_strategy_id,winner_id,fingerprint,payload) VALUES (${planId},'driver-legacy-string-action',${action.disposition},${action.live_strategy_id},${action.winner_id}::uuid,${action.fingerprint},${JSON.stringify(action)}::jsonb)`;
    }),
    'evidence velocity action key driver-legacy-string-action must match exactly one immutable plan body action',
  );
  const legacyActionCount = await sql<{ count: string }[]>`SELECT count(*)::text FROM evidence_velocity_actions WHERE action_key='driver-legacy-string-action'`;
  if (legacyActionCount[0].count !== '0') throw new Error('pre-stringified action persisted a row');
} finally {
  await sql.end({ timeout: 5 });
}
