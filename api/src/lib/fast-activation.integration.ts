/*
 * Executable isolated-PostgreSQL coverage for #1986.
 * Run through scripts/__tests__/fast-activation.integration.test.sh; it expects
 * DATABASE_URL to point at an ephemeral database owned by that shell harness.
 */
import postgres from 'postgres';
import { activatePropFarm } from './fast-activation';
import { parseFastActivation, type FastActivationRequest } from './fast-activation-contract';

const databaseUrl = process.env.DATABASE_URL;
if (!databaseUrl) throw new Error('DATABASE_URL is required for the isolated #1986 integration test');
const db = postgres(databaseUrl, { max: 1 });
const winnerId = '11111111-1111-4111-8111-111111111111';
const incumbentWinnerId = '22222222-2222-4222-8222-222222222222';

function assert(condition: unknown, message: string): asserts condition {
  if (!condition) throw new Error(`ASSERTION FAILED: ${message}`);
}

function request(value: Record<string, unknown>): FastActivationRequest {
  const parsed = parseFastActivation(value);
  if (!parsed.ok) throw new Error(parsed.error);
  return parsed.value;
}

function timeoutDependencies() {
  const times = [0, 0, 9_000];
  return {
    now: () => new Date(times.shift() ?? 9_000),
    sleep: async () => undefined,
  };
}

const preflight = async (route: { master: string; instrument: string; follower: string; firm: string }) => ({
  ok: true as const,
  route: {
    verdict: 'mirrorable', requested_master: route.master, follower: route.follower,
    follower_on: true, resolved_contract: 'CL 11-26',
  },
});

async function count(table: string): Promise<number> {
  const rows = await db.unsafe(`SELECT count(*)::int AS count FROM ${table}`);
  return Number(rows[0]?.count ?? 0);
}

async function setup(): Promise<void> {
  await db.unsafe(`
    DROP SCHEMA public CASCADE;
    CREATE SCHEMA public;
    CREATE TABLE winners (
      id uuid PRIMARY KEY, instrument_id text NOT NULL, strategy_type_id text,
      live_enabled boolean NOT NULL DEFAULT false, edge_status text,
      parameters jsonb NOT NULL DEFAULT '{"sl_ticks":10}'::jsonb
    );
    CREATE TABLE sim_accounts (
      id integer PRIMARY KEY, name text NOT NULL, broker_account_name text,
      is_active boolean NOT NULL DEFAULT true
    );
    CREATE TABLE prop_farm_accounts (
      id serial PRIMARY KEY, firm text NOT NULL, account_name text, account_size numeric NOT NULL,
      drawdown_type text, status text NOT NULL, eval_cost numeric, activation_cost numeric,
      eval_start_date timestamptz, eval_pass_date timestamptz, pa_activation_date timestamptz,
      first_payout_date timestamptz, notes text, current_balance numeric, high_water_mark numeric,
      profit_target_amount numeric, sim_account_id integer, winner_id uuid, strategy_type text,
      instrument text, apex_trail_type text, updated_at timestamptz NOT NULL DEFAULT now()
    );
    CREATE TABLE live_strategies (
      id serial PRIMARY KEY, winner_id uuid NOT NULL, sim_account_id integer NOT NULL,
      is_enabled boolean NOT NULL DEFAULT false, role text, contract_size numeric,
      max_positions integer, daily_loss_limit numeric, max_drawdown numeric,
      execution_status text, gate_codes text[] NOT NULL DEFAULT '{}', updated_at timestamptz NOT NULL DEFAULT now(),
      UNIQUE (winner_id, sim_account_id)
    );
    CREATE TABLE live_strategy_execution_authorizations (
      id serial PRIMARY KEY, live_strategy_id integer NOT NULL, authorization_revision integer NOT NULL,
      idempotency_key text NOT NULL UNIQUE, winner_id uuid NOT NULL, sim_account_id integer NOT NULL,
      allowed_gate_codes text[] NOT NULL DEFAULT '{}', edge_status_snapshot text, execution_status_snapshot text,
      evidence_snapshot jsonb, configuration_snapshot jsonb, configuration_fingerprint text NOT NULL,
      authorization_tier text NOT NULL DEFAULT 'operator_direct', actor text NOT NULL, reason text NOT NULL,
      expires_at timestamptz, revoked_at timestamptz, revoked_by text, revoked_reason text
    );
    CREATE UNIQUE INDEX one_active_authorization ON live_strategy_execution_authorizations (live_strategy_id) WHERE revoked_at IS NULL;
    CREATE TABLE live_strategy_operator_events (
      id serial PRIMARY KEY, live_strategy_id integer, authorization_id integer, action text NOT NULL,
      actor text NOT NULL, reason text NOT NULL, request_key text NOT NULL UNIQUE, payload jsonb NOT NULL DEFAULT '{}'
    );
    CREATE TABLE live_strategy_runtime_acknowledgements (
      id serial PRIMARY KEY, live_strategy_id integer NOT NULL, configuration_fingerprint text NOT NULL,
      authorization_revision integer NOT NULL, state text NOT NULL, observed_at timestamptz NOT NULL DEFAULT now()
    );
    CREATE TABLE live_strategy_gate_taxonomy (gate_code text PRIMARY KEY, gate_class text, operator_direct_allowed boolean NOT NULL DEFAULT false);
    CREATE TABLE instrument_sl_floor (instrument_id text PRIMARY KEY, min_sl_ticks numeric NOT NULL);
    CREATE TABLE live_positions (live_strategy_id integer, closed_at timestamptz);
    CREATE TABLE live_orders (live_strategy_id integer, status text);
    CREATE FUNCTION live_strategy_gate_codes(strategy_id integer) RETURNS text[] LANGUAGE sql STABLE AS $$
      SELECT gate_codes FROM live_strategies WHERE id = strategy_id
    $$;
    CREATE FUNCTION live_strategy_activation_eligibility_for_values(strategy_id integer, ignored jsonb) RETURNS jsonb LANGUAGE sql STABLE AS $$
      SELECT '{"normal_eligible":true}'::jsonb
    $$;
    CREATE FUNCTION live_strategy_configuration_snapshot(strategy_id integer) RETURNS jsonb LANGUAGE sql STABLE AS $$
      SELECT jsonb_build_object('id', strategy_id)
    $$;
    CREATE FUNCTION live_strategy_configuration_fingerprint(strategy_id integer) RETURNS text LANGUAGE sql STABLE AS $$
      SELECT 'sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
    $$;
    INSERT INTO winners(id, instrument_id, strategy_type_id) VALUES
      ('${winnerId}', 'CL.v.0', 'trend'), ('${incumbentWinnerId}', 'CL.v.0', 'old-trend');
    INSERT INTO sim_accounts(id, name, broker_account_name, is_active) VALUES (1, 'SimCT-1', 'SimCT-1', true);
    INSERT INTO instrument_sl_floor(instrument_id, min_sl_ticks) VALUES ('CL.v.0', 5);
    INSERT INTO live_strategy_gate_taxonomy(gate_code, gate_class, operator_direct_allowed)
      VALUES ('stop_floor', 'operational', false);
  `);
}

async function main(): Promise<void> {
  await setup();
  const direct = request({
    idempotency_key: '1986-direct-new', winner_id: winnerId, sim_account_id: 1,
    account: { kind: 'new', firm: 'Apex', account_name: 'PA-new', account_size: 50000, drawdown_type: 'trailing', status: 'eval' },
    config: { contract_size: 0.5, max_positions: 1, daily_loss_limit: 500, max_drawdown: 1500 },
    mode: 'operator_direct', reason: 'isolated test', direct_confirmation: true,
  });
  const created = await activatePropFarm(direct, 'operator-a', db as never, { preflight, ...timeoutDependencies() });
  assert(created.committed && created.outcome === 'ack_timeout', `new direct activation commits and classifies no ACK as timeout: ${JSON.stringify(created)}`);
  assert(await count('prop_farm_accounts') === 1, 'new PFA commits atomically');
  assert(await count('live_strategies') === 1 && await count('live_strategy_execution_authorizations') === 1 && await count('live_strategy_operator_events') === 1, 'assignment, authorization, and event commit atomically');
  const pfa = await db`SELECT current_balance, high_water_mark, profit_target_amount FROM prop_farm_accounts WHERE account_name='PA-new'`;
  assert(Number(pfa[0]?.current_balance) === 50000 && Number(pfa[0]?.high_water_mark) === 50000 && Number(pfa[0]?.profit_target_amount) === 3000, 'new PFA retains balance/HWM seeding and canonical profit target');
  const strategy = await db`SELECT contract_size, daily_loss_limit, max_drawdown FROM live_strategies`;
  assert(Number(strategy[0]?.contract_size) === 0.5 && Number(strategy[0]?.daily_loss_limit) === 500 && Number(strategy[0]?.max_drawdown) === 1500, 'fractional mini and tighter internal limits persist');

  const duplicatePurchase = request({
    ...direct,
    idempotency_key: '1986-new-account-identity-conflict',
    account: { kind: 'new', firm: ' apex ', account_name: ' pa-NEW ', account_size: 50000, drawdown_type: 'trailing', status: 'eval' },
  });
  const duplicate = await activatePropFarm(duplicatePurchase, 'operator-a', db as never, { preflight, ...timeoutDependencies() });
  assert(duplicate.outcome === 'conflict' && !duplicate.committed && duplicate.detail?.startsWith('prop_farm_account_identity_conflict'), 'a new purchase never silently reuses a normalized PFA identity');
  assert(await count('prop_farm_accounts') === 1, 'normalized new-account conflict creates no duplicate PFA');

  let replayPreflightCalls = 0;
  const replay = await activatePropFarm(direct, 'operator-a', db as never, {
    preflight: async () => { replayPreflightCalls += 1; throw new Error('must not preflight replay'); },
    ...timeoutDependencies(),
  });
  assert(replay.committed && replay.replayed && replay.assignment_id === created.assignment_id && replayPreflightCalls === 0, 'same actor/digest replay skips Copier and returns original IDs');
  const conflict = await activatePropFarm(direct, 'operator-b', db as never, { preflight, ...timeoutDependencies() });
  assert(conflict.outcome === 'conflict' && !conflict.committed, 'same key with another actor conflicts');

  await db`UPDATE live_strategies SET is_enabled=false WHERE id=${created.assignment_id}`;
  const reactivation = request({ ...direct, idempotency_key: '1986-direct-reactivate', reason: 'isolated reactivation', account: { kind: 'existing', prop_farm_account_id: 1 } });
  const reactivated = await activatePropFarm(reactivation, 'operator-a', db as never, { preflight, ...timeoutDependencies() });
  assert(reactivated.committed, `legitimate direct reactivation commits: ${JSON.stringify(reactivated)}`);
  const grants = await db`SELECT count(*) FILTER (WHERE revoked_at IS NULL)::int AS active, count(*)::int AS total FROM live_strategy_execution_authorizations`;
  assert(Number(grants[0]?.active) === 1 && Number(grants[0]?.total) === 2, 'direct reactivation revokes the old active authorization before inserting its replacement');

  await db`INSERT INTO prop_farm_accounts(firm, account_name, account_size, status, sim_account_id, winner_id, strategy_type, instrument)
    VALUES ('apex', 'PA-old', 50000, 'eval', 1, ${incumbentWinnerId}, 'old-trend', 'CL.v.0')`;
  await db`INSERT INTO live_strategies(winner_id, sim_account_id, is_enabled, role, contract_size, max_positions, daily_loss_limit, max_drawdown)
    VALUES (${incumbentWinnerId}, 1, true, 'live', 1, 1, 500, 1500)`;
  const beforeConflictEvents = await count('live_strategy_operator_events');
  const cachedConflict = request({ ...direct, idempotency_key: '1986-cached-conflict', account: { kind: 'existing', prop_farm_account_id: 2 } });
  const rejectedCachedAttribution = await activatePropFarm(cachedConflict, 'operator-a', db as never, { preflight, ...timeoutDependencies() });
  assert(rejectedCachedAttribution.outcome === 'blocked' && rejectedCachedAttribution.detail?.startsWith('pfa_cached_attribution_conflict'), 'cached PFA attribution is not overwritten while a different winner is enabled');
  assert(await count('live_strategy_operator_events') === beforeConflictEvents, 'in-transaction cached-attribution guard rolls back all writes');

  await db`UPDATE live_strategies SET is_enabled=false, gate_codes=ARRAY['stop_floor'] WHERE id=${created.assignment_id}`;
  await db`UPDATE live_strategies SET is_enabled=false WHERE winner_id=${incumbentWinnerId}`;
  const beforeGatePfas = await count('prop_farm_accounts');
  const directOperationalGate = request({ ...direct, idempotency_key: '1986-direct-operational-gate', account: { kind: 'new', firm: 'Apex', account_name: 'PA-gate', account_size: 50000, drawdown_type: 'trailing', status: 'eval' } });
  const rejectedGate = await activatePropFarm(directOperationalGate, 'operator-a', db as never, { preflight, ...timeoutDependencies() });
  assert(rejectedGate.outcome === 'blocked' && rejectedGate.detail?.startsWith('direct_gate_blocked'), 'operator_direct cannot waive an operational gate');
  assert(await count('prop_farm_accounts') === beforeGatePfas, 'operational-gate rejection rolls back the new PFA and assignment');

  console.log('PASS #1986 isolated PostgreSQL: atomic creation, rollback guards, replay/conflict, direct gate rejection, authorization supersession, and ACK timeout classification');
}

try {
  await main();
} finally {
  await db.end({ timeout: 1 });
}
