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
    CREATE FUNCTION live_strategy_product_permission_denials(winner uuid, sim integer) RETURNS jsonb LANGUAGE sql STABLE AS $$
      SELECT '[]'::jsonb
    $$;
    CREATE FUNCTION live_strategy_entry_eligibility(strategy_id integer) RETURNS jsonb LANGUAGE sql STABLE AS $$
      SELECT jsonb_build_object('eligible', true, 'authorization_revision',
        (SELECT max(authorization_revision) FROM live_strategy_execution_authorizations
         WHERE live_strategy_id=strategy_id AND revoked_at IS NULL AND (expires_at IS NULL OR expires_at>now())))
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
  const strategy = await db`SELECT contract_size, daily_loss_limit::text, max_drawdown::text FROM live_strategies`;
  assert(Number(strategy[0]?.contract_size) === 0.5 && strategy[0]?.daily_loss_limit === '500' && strategy[0]?.max_drawdown === '1500', 'fractional mini and configured positive DLL/MDD literals persist unchanged');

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
    VALUES ('tradeify', 'PA-old', 50000, 'eval', 1, ${incumbentWinnerId}, 'old-trend', 'CL.v.0')`;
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

  // A successful external preflight must not authorize a changed broker route.
  await setup();
  const stale = await activatePropFarm(direct, 'operator-a', db as never, {
    ...timeoutDependencies(), preflight: async (route) => {
      await db`UPDATE sim_accounts SET broker_account_name='changed-master' WHERE id=1`;
      return preflight(route);
    },
  });
  assert(!stale.committed && stale.detail?.startsWith('preflight_stale'), 'changed master identity fails closed');
  assert(await count('prop_farm_accounts') === 0 && await count('live_strategy_operator_events') === 0, 'stale preflight writes nothing');

  // #2200: a SQL product-entitlement denial is refused by name in both modes and
  // rolls back the new PFA/assignment. The SQL function itself is covered by
  // scripts/__tests__/migrate_2026-10-18_2200_permitted_products.test.sh.
  for (const mode of ['normal', 'operator_direct'] as const) {
    await setup();
    await db.unsafe(`CREATE OR REPLACE FUNCTION live_strategy_product_permission_denials(winner uuid, sim integer) RETURNS jsonb LANGUAGE sql STABLE AS $$
      SELECT '[{"firm":"bulenox","account_name":"BX-M103090050562","product_root":"CL","scope":"firm","source":"observed_reject"}]'::jsonb
    $$`);
    const denied = request({
      ...direct, idempotency_key: `2200-product-${mode}`, mode,
      ...(mode === 'normal' ? { reason: undefined, direct_confirmation: undefined } : {}),
      account: { kind: 'new', firm: 'Bulenox', account_name: 'BX-M103090050562', account_size: 50000, drawdown_type: 'eod', status: 'funded' },
    });
    const refused = await activatePropFarm(denied, 'operator-a', db as never, { preflight, ...timeoutDependencies() });
    assert(refused.outcome === 'blocked' && !refused.committed && refused.detail?.startsWith('product_not_permissioned:')
      && refused.detail.includes('bulenox/BX-M103090050562 cannot trade CL'), `${mode} activation names the product refusal: ${JSON.stringify(refused)}`);
    assert(await count('prop_farm_accounts') === 0 && await count('live_strategies') === 0
      && await count('live_strategy_execution_authorizations') === 0 && await count('live_strategy_operator_events') === 0,
      `${mode} product refusal writes nothing`);
  }

  await setup();
  const eod = request({ ...direct, idempotency_key: 'eod', account: { ...direct.account, drawdown_type: 'eod' },
    config: { contract_size: 1, max_positions: 1, daily_loss_limit: 5000, max_drawdown: 5000 } });
  const eodResult = await activatePropFarm(eod, 'operator-a', db as never, { preflight, ...timeoutDependencies() });
  assert(eodResult.committed, `EOD activation commits: ${JSON.stringify(eodResult)}`);
  const eodPfa = (await db`SELECT apex_trail_type FROM prop_farm_accounts`)[0];
  const eodLimits = (await db`SELECT daily_loss_limit, max_drawdown FROM live_strategies`)[0];
  assert(eodPfa.apex_trail_type === 'eod' && Number(eodLimits.daily_loss_limit) === 5000 && Number(eodLimits.max_drawdown) === 5000, 'EOD trail type persists while configured positive DLL/MDD values remain unchanged');

  const insertAck = async (revision: number, observed: string, fingerprint = eodResult.configuration_fingerprint!) => {
    await db`INSERT INTO live_strategy_runtime_acknowledgements(live_strategy_id, configuration_fingerprint, authorization_revision, state, observed_at)
      VALUES (${eodResult.assignment_id}, ${fingerprint}, ${revision}, 'loaded', ${observed}::timestamptz)`;
  };
  await insertAck(1, '2020-01-01');
  const old = await activatePropFarm(eod, 'operator-a', db as never, timeoutDependencies());
  assert(old.replayed && old.outcome === 'ack_timeout', 'historical matching ACK cannot satisfy replay');
  await insertAck(1, '2099-01-01');
  const future = await activatePropFarm(eod, 'operator-a', db as never, timeoutDependencies());
  assert(future.outcome === 'ack_timeout', 'future-dated ACK cannot satisfy replay');
  await db`DELETE FROM live_strategy_runtime_acknowledgements`;
  let injected = false;
  const fresh = await activatePropFarm(eod, 'operator-a', db as never, {
    sleep: async () => {
      if (!injected) {
        injected = true;
        await db`INSERT INTO live_strategy_runtime_acknowledgements(live_strategy_id, configuration_fingerprint, authorization_revision, state)
          VALUES (${eodResult.assignment_id}, ${eodResult.configuration_fingerprint}, 1, 'loaded')`;
      }
    },
  });
  assert(fresh.outcome === 'loaded' && fresh.enabled && fresh.replayed, 'fresh exact current ACK reports loaded');
  await db`UPDATE live_strategies SET is_enabled=false WHERE id=${eodResult.assignment_id}`;
  const disabled = await activatePropFarm(eod, 'operator-a', db as never, timeoutDependencies());
  assert(disabled.committed && !disabled.enabled && disabled.outcome === 'blocked' && disabled.runtime_state === 'disabled', 'disabled historical operation is not reported enabled or loaded');
  const normal = request({ idempotency_key: 'normal-after-direct', winner_id: winnerId, sim_account_id: 1,
    account: { kind: 'existing', prop_farm_account_id: eodResult.prop_farm_account_id }, config: eod.config, mode: 'normal' });
  const normalResult = await activatePropFarm(normal, 'operator-a', db as never, { preflight, ...timeoutDependencies() });
  assert(normalResult.committed && normalResult.authorization_revision === 0, 'normal reactivation commits at revision zero');
  assert(Number((await db`SELECT count(*) AS n FROM live_strategy_execution_authorizations WHERE revoked_at IS NULL`)[0].n) === 0, 'normal activation retires prior direct grants');
  const superseded = await activatePropFarm(eod, 'operator-a', db as never, timeoutDependencies());
  assert(superseded.outcome === 'blocked' && superseded.runtime_state === 'superseded', 'old direct receipt cannot represent normal reactivation');
  await db`UPDATE live_strategies SET is_enabled=false`;
  const normalAgain = request({ ...normal, idempotency_key: 'normal-again' });
  await activatePropFarm(normalAgain, 'operator-a', db as never, { preflight, ...timeoutDependencies() });
  const normalSuperseded = await activatePropFarm(normal, 'operator-a', db as never, timeoutDependencies());
  assert(normalSuperseded.runtime_state === 'superseded', 'request identity distinguishes two normal revision-zero generations');

  await setup();
  await db`INSERT INTO live_strategies(winner_id, sim_account_id, is_enabled) VALUES (${incumbentWinnerId}, 1, true)`;
  const sibling = await activatePropFarm(direct, 'operator-a', db as never, { preflight, ...timeoutDependencies() });
  assert(!sibling.committed && sibling.detail?.startsWith('pfa_cached_attribution_conflict'), 'new follower cannot change an enabled sibling seat');
  assert(await count('prop_farm_accounts') === 0, 'sibling rejection rolls back the purchase');

  await setup();
  // #2022: the internal stop-floor proxy is not broker authority. A real new
  // seat remains authorizable with no DLL/MDD even when its winner SL is below
  // the configured internal instrument floor.
  await db`UPDATE winners SET parameters='{"sl_ticks":1}'::jsonb WHERE id=${winnerId}`;
  const stopFloor = (await db`SELECT w.parameters->>'sl_ticks' AS winner_sl_ticks, f.min_sl_ticks
    FROM winners w JOIN instrument_sl_floor f ON f.instrument_id=w.instrument_id WHERE w.id=${winnerId}`)[0];
  assert(stopFloor?.winner_sl_ticks === '1' && Number(stopFloor.min_sl_ticks) === 5, 'fixture has winner SL below the internal instrument floor');
  const noLimits = request({
    ...direct,
    idempotency_key: '2022-no-limits-below-stop-floor',
    account: { kind: 'new', firm: 'Tradeify', account_name: 'PA-no-limits', account_size: 50000, drawdown_type: 'eod', status: 'eval' },
    config: { contract_size: 0.5, max_positions: 1 },
  });
  const noLimitsRoutes: Array<{ master: string; instrument: string; follower: string; firm: string }> = [];
  const noLimitsResult = await activatePropFarm(noLimits, 'operator-a', db as never, {
    preflight: async (route) => {
      noLimitsRoutes.push(route);
      return preflight(route);
    },
    ...timeoutDependencies(),
  });
  const noLimitsRoute = noLimitsRoutes[0];
  assert(noLimitsRoute !== undefined, 'broker route preflight receives a route');
  assert(noLimitsRoute.master === 'SimCT-1' && noLimitsRoute.instrument === 'CL.v.0'
    && noLimitsRoute.follower === 'PA-no-limits' && noLimitsRoute.firm === 'tradeify', 'broker route preflight receives the new seat route without placing an order');
  assert(noLimitsResult.committed && noLimitsResult.enabled === true && noLimitsResult.authorization_revision === 1, `authorized missing-limit/below-stop-floor activation commits enabled: ${JSON.stringify(noLimitsResult)}`);
  const absentLimits = (await db`SELECT is_enabled, daily_loss_limit, max_drawdown FROM live_strategies WHERE id=${noLimitsResult.assignment_id}`)[0];
  assert(absentLimits?.is_enabled === true && absentLimits.daily_loss_limit === null && absentLimits.max_drawdown === null, 'new enabled real seat retains absent DLL/MDD without a derived replacement');
  assert(await count('live_strategy_execution_authorizations') === 1, 'new enabled real seat receives its direct authorization');

  await setup();
  // The executor's exact receipt can arrive while optional diagnostics are
  // running. Its DB timestamp must still be newer than the post-commit cutoff.
  const receiptDuringTelemetryDb = new Proxy(db, {
    apply(target, context, args) {
      if (String(args[0]?.[0]).includes('SELECT ls.sim_account_id, w.id AS winner_id')) {
        return (async () => {
          const assignment = (await db`
            SELECT ls.id, live_strategy_configuration_fingerprint(ls.id) AS fingerprint,
                   auth.authorization_revision
            FROM live_strategies ls
            JOIN live_strategy_execution_authorizations auth ON auth.live_strategy_id = ls.id
            WHERE ls.is_enabled=TRUE
            ORDER BY auth.authorization_revision DESC
            LIMIT 1
          `)[0];
          assert(assignment?.id && assignment.fingerprint && assignment.authorization_revision,
            'activation and exact authorization are committed before optional telemetry');
          await db`INSERT INTO live_strategy_runtime_acknowledgements
            (live_strategy_id, configuration_fingerprint, authorization_revision, state, observed_at)
            VALUES (${assignment.id}, ${assignment.fingerprint}, ${assignment.authorization_revision}, 'loaded', clock_timestamp())`;
          await Bun.sleep(50);
          return Reflect.apply(target, context, args);
        })();
      }
      return Reflect.apply(target, context, args);
    },
  });
  const receiptDuringTelemetry = await activatePropFarm(direct, 'operator-a', receiptDuringTelemetryDb as never, {
    preflight, acknowledgementTimeoutMs: 1_000,
  });
  assert(receiptDuringTelemetry.committed && receiptDuringTelemetry.outcome === 'loaded'
    && receiptDuringTelemetry.runtime_state === 'loaded',
  `executor receipt during optional telemetry remains fresh: ${JSON.stringify(receiptDuringTelemetry)}`);

  await setup();
  const unavailableDb = new Proxy(db, {
    apply(target, context, args) {
      if (String(args[0]?.[0]).includes('SELECT clock_timestamp()::text')) throw new Error('simulated post-commit connection failure');
      return Reflect.apply(target, context, args);
    },
  });
  const unavailable = await activatePropFarm(direct, 'operator-a', unavailableDb as never, { preflight });
  assert(unavailable.committed && unavailable.enabled === null && unavailable.runtime_state === 'unavailable', 'post-commit read failure reports unknown enablement, never disabled');
  assert((await db`SELECT is_enabled FROM live_strategies`)[0].is_enabled === true, 'failed receipt read leaves the committed enablement intact');
  await db`UPDATE live_strategies SET is_enabled=false`;
  const unavailableReplay = await activatePropFarm(direct, 'operator-a', unavailableDb as never);
  assert(unavailableReplay.committed && unavailableReplay.replayed && unavailableReplay.enabled === null, 'unavailable replay cannot assert either current enabled state');

  console.log('PASS #1986 isolated PostgreSQL: atomic creation, rollback guards, replay/conflict, direct gate rejection, authorization supersession, and ACK timeout classification');
}

try {
  await main();
} finally {
  await db.end({ timeout: 1 });
}
