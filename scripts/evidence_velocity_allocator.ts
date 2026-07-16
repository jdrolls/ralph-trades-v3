/** #1099 deterministic evidence-velocity controller.
 *
 * It has no scheduler.  Invoke only after the documented post-market producers
 * finish.  Default output is a read-only JSON plan; --record persists that
 * immutable plan and --apply is bounded to certificate releases by the SQL
 * function installed in migrate_2026-07-15_evidence_velocity_allocator.sql.
 */
import postgres from 'postgres';

export type Disposition = 'keep' | 'repair' | 'replace_candidate' | 'release_certified' | 'blocked';
export type Seat = { id: number; winner_id: string; archetype_key: string | null; fingerprint: string | null;
  matched_trades: number; t0_count: number; execution_status: string; fail_reason: string | null;
  enrolled_at: string; has_open_position: boolean; certificate_status: string | null; certificate_lifecycle: string | null };
export type Action = { key: string; disposition: Disposition; live_strategy_id: number; winner_id: string;
  fingerprint: string | null; reason: string; projected_days: number | null };

const DAY_MS = 86_400_000;
export function classifySeat(seat: Seat, now = new Date()): Action {
  const age = Math.max(1, (now.getTime() - new Date(seat.enrolled_at).getTime()) / DAY_MS);
  const velocity = seat.matched_trades / age;
  const projected = velocity > 0 ? Math.max(0, (20 - seat.matched_trades) / velocity) : null;
  let disposition: Disposition = 'keep'; let reason = 'healthy_accruing';
  if (seat.has_open_position) { disposition = 'blocked'; reason = 'open_position'; }
  else if (!seat.archetype_key || !seat.fingerprint) { disposition = 'blocked'; reason = 'unknown_degraded'; }
  else if (seat.certificate_status === 'archetype_verified' && seat.certificate_lifecycle === 'certified') {
    disposition = 'release_certified'; reason = 'certificate_current_fingerprint';
  } else if (seat.t0_count > 0) { disposition = 'repair'; reason = 'fidelity_failed'; }
  else if (seat.execution_status === 'exec_failed') { disposition = 'repair'; reason = 'pipeline_failure:' + (seat.fail_reason || 'unknown'); }
  else if (seat.matched_trades === 0 && age >= 5) { disposition = 'blocked'; reason = 'no_counterfactual_signal_or_blocked_data'; }
  const key = `${disposition}:${seat.id}:${seat.winner_id}:${seat.fingerprint || 'none'}`;
  return { key, disposition, live_strategy_id: seat.id, winner_id: seat.winner_id, fingerprint: seat.fingerprint, reason, projected_days: projected };
}

export function buildPlan(seats: Seat[], now = new Date(), cap = 10) {
  const actions = seats.map(s => classifySeat(s, now));
  // A hard daily change breaker.  Everything beyond the cap remains explicit
  // blocked work rather than silently disappearing from the plan.
  let changes = 0;
  for (const action of actions) if (['release_certified', 'replace_candidate'].includes(action.disposition)) {
    if (++changes > cap) { action.disposition = 'blocked'; action.reason = 'daily_change_cap'; }
  }
  return { schema_version: 'evidence-velocity-plan/v1', input_as_of: now.toISOString(), daily_change_cap: cap, actions,
    summary: Object.fromEntries(['keep','repair','replace_candidate','release_certified','blocked'].map(d => [d, actions.filter(a => a.disposition === d).length])) };
}

function hash(value: unknown): string { const h = new Bun.CryptoHasher('sha256'); h.update(JSON.stringify(value)); return h.digest('hex'); }
async function main() {
  const args = new Set(process.argv.slice(2)); const record = args.has('--record'); const apply = args.has('--apply');
  const capArg = process.argv.find(x => x.startsWith('--cap=')); const cap = capArg ? Number(capArg.slice(6)) : 10;
  if (!Number.isInteger(cap) || cap < 0 || cap > 10) throw new Error('--cap must be an integer from 0 to 10');
  if (apply && (!record || !args.has('--confirm'))) throw new Error('--apply requires --record and --confirm');
  const url = process.env.DATABASE_URL; if (!url) throw new Error('DATABASE_URL is required');
  const sql = postgres(url, { max: 1 });
  try {
    const seats = await sql<Seat[]>`SELECT ls.id, ls.winner_id::text, ls.archetype_key, av.execution_fingerprint AS fingerprint,
      COALESCE(ls.matched_trades,0)::int matched_trades, COALESCE(ls.t0_count,0)::int t0_count, ls.execution_status, ls.fail_reason,
      ftb.enrolled_at::text, EXISTS(SELECT 1 FROM live_positions lp WHERE lp.live_strategy_id=ls.id AND lp.closed_at IS NULL) has_open_position,
      av.status certificate_status, av.lifecycle_status certificate_lifecycle
      FROM live_strategies ls JOIN forward_test_bench ftb ON ftb.winner_id=ls.winner_id AND ftb.sim_account_id=ls.sim_account_id AND ftb.status IN ('testing','graduated')
      LEFT JOIN archetype_verdicts av ON av.archetype_key=ls.archetype_key
      WHERE ls.role='bench' AND ls.is_enabled=true ORDER BY ls.id`;
    const plan = buildPlan(seats, new Date(), cap); const planHash = hash(plan); let planId: number | null = null;
    if (record) await sql.begin(async tx => {
      const rows = await tx<{id:number}[]>`INSERT INTO evidence_velocity_plans(plan_hash,mode,input_as_of,body) VALUES (${planHash}, ${apply ? 'bounded_write' : 'observe'}, ${plan.input_as_of}, ${JSON.stringify(plan)}::jsonb) ON CONFLICT(plan_hash) DO UPDATE SET plan_hash=EXCLUDED.plan_hash RETURNING id`;
      planId = rows[0].id;
      for (const a of plan.actions) await tx`INSERT INTO evidence_velocity_actions(plan_id,action_key,disposition,live_strategy_id,winner_id,fingerprint,payload) VALUES (${planId},${a.key},${a.disposition},${a.live_strategy_id},${a.winner_id}::uuid,${a.fingerprint},${JSON.stringify(a)}::jsonb) ON CONFLICT(plan_id,action_key) DO NOTHING`;
    });
    const outcomes: unknown[] = [];
    if (apply && planId !== null) for (const a of plan.actions.filter(a => a.disposition === 'release_certified')) outcomes.push(...await sql`SELECT * FROM apply_evidence_velocity_release(${planId}, ${a.key})`);
    process.stdout.write(JSON.stringify({ plan_id: planId, plan_hash: planHash, plan, outcomes }, null, 2) + '\n');
  } finally { await sql.end({ timeout: 5 }); }
}
if (import.meta.main) main().catch(e => { console.error(`evidence_velocity_allocator: ${e.message}`); process.exit(1); });
