import { expect, test } from 'bun:test';
import { spawnSync } from 'node:child_process';
import { resolve } from 'node:path';

test('direct enable validates effective upserted risk limits before eligibility or enablement', () => {
  // Run in isolation: sibling route tests install global Hono/db mocks, while
  // this test needs the real direct-enable transaction and its query order.
  const result = spawnSync(process.execPath, ['-e', `
    import { mock } from 'bun:test';
    import assert from 'node:assert/strict';

    const winnerId = '11111111-1111-4111-8111-111111111111';
    let scenario;
    let queries = [];
    let enabledUpdates = 0;
    let disableWasEnabled = true;
    const sql = Object.assign((strings, ...values) => {
      const query = Array.isArray(strings) ? strings.join('?') : String(strings);
      queries.push({ query, values });
      if (query.includes('SELECT instrument_id FROM winners')) return Promise.resolve([{ instrument_id: 'ES.v.0' }]);
      if (query.includes('w.name as winner_name')) return Promise.resolve([]);
      if (query.includes('open_position_count')) return Promise.resolve([{ ...scenario.existing, open_position_count: 0 }]);
      if (query.includes('INSERT INTO live_strategies')) return Promise.resolve(scenario.effective ? [scenario.effective] : []);
      if (query.includes('live_strategy_activation_eligibility_for_values')) return Promise.resolve([{ entry_eligible: true }]);
      if (query.includes('UPDATE live_strategies SET is_enabled = TRUE')) {
        enabledUpdates += 1;
        return Promise.resolve([]);
      }
      if (query.includes('UPDATE winners SET live_enabled')) return Promise.resolve([]);
      if (query.includes('SELECT winner_id, updated_at, is_enabled')) return Promise.resolve([{
        winner_id: winnerId, updated_at: new Date().toISOString(), is_enabled: disableWasEnabled,
        has_open_position: false, has_pending_order: false,
      }]);
      if (query.includes('UPDATE live_strategies SET is_enabled = FALSE')) return Promise.resolve([]);
      if (query.includes('INSERT INTO live_strategy_operator_events')) return Promise.resolve([]);
      if (query.includes('SELECT EXISTS (')) return Promise.resolve([{ has_prop_farm_account: true }]);
      if (query.includes('FROM live_strategies ls') && query.includes('instrument_sl_floor')) {
        return Promise.resolve([{ sim_account_id: 7, winner_id: winnerId, instrument_id: 'ES.v.0', sl_ticks: 2, floor: 1 }]);
      }
      throw new Error('unexpected database query: ' + query);
    }, {
      begin: async (callback) => callback(sql),
      array: (value) => value,
      json: (value) => value,
    });
    mock.module('./src/db', () => ({ sql }));
    mock.module(process.cwd() + '/src/db', () => ({ sql }));
    mock.module(process.cwd() + '/src/db.ts', () => ({ sql }));

    const { default: router } = await import('./src/routes/live');
    const request = async (body, nextScenario) => {
      scenario = nextScenario;
      queries = [];
      enabledUpdates = 0;
      const response = await router.request('/api/live/strategies/' + winnerId + '/enable', {
        method: 'POST',
        headers: { authorization: 'Bearer test-internal-secret', 'content-type': 'application/json' },
        body: JSON.stringify(body),
      });
      return { response, body: await response.json(), queries: [...queries], enabledUpdates };
    };
    const disabled = (daily_loss_limit, max_drawdown) => ({
      id: 9, winner_id: winnerId, sim_account_id: 7, is_enabled: false,
      contract_size: 1, max_positions: 1, daily_loss_limit, max_drawdown,
    });

    for (const [field, effective] of [
      ['daily_loss_limit', disabled(-10, null)],
      ['max_drawdown', disabled(null, -25)],
    ]) {
      const result = await request({ sim_account_id: 7 }, { existing: effective, effective });
      assert.equal(result.response.status, 422, field + ' must reject a preserved negative literal');
      assert.equal(result.body.code, 'existing_risk_limit_negative');
      assert.match(result.body.error, /cannot be negative/);
      assert.equal(result.enabledUpdates, 0, field + ' must not reach is_enabled=TRUE');
      assert.equal(result.queries.some(({ query }) => query.includes('INSERT INTO live_strategy_operator_events')), false);
      assert.equal(result.queries.some(({ query }) => query.includes('live_strategy_activation_eligibility_for_values')), false,
        field + ' must reject before the eligibility lookup');
    }

    for (const [field, effective] of [
      ['daily_loss_limit', disabled('Infinity', null)],
      ['max_drawdown', disabled(null, 'NaN')],
    ]) {
      const result = await request({ sim_account_id: 7 }, { existing: effective, effective });
      assert.equal(result.response.status, 422, field + ' must reject a preserved non-finite literal');
      assert.equal(result.body.code, 'existing_risk_limit_invalid');
      assert.match(result.body.error, /must be finite numeric/);
      assert.equal(result.enabledUpdates, 0, field + ' must not reach is_enabled=TRUE');
      assert.equal(result.queries.some(({ query }) => query.includes('INSERT INTO live_strategy_operator_events')), false);
    }

    const repaired = disabled(250, null);
    const repairedResult = await request(
      { sim_account_id: 7, daily_loss_limit: 250 },
      { existing: disabled(-10, null), effective: repaired },
    );
    assert.equal(repairedResult.response.status, 200);
    assert.equal(repairedResult.body.daily_loss_limit, 250);
    assert.equal(repairedResult.enabledUpdates, 1, 'explicit positive replacement repairs the corrupt literal');
    assert.equal(repairedResult.queries.filter(({ query }) => query.includes('INSERT INTO live_strategy_operator_events')).length, 1,
      'committed legacy enable must close a durable disable window');

    const racedEnable = await request(
      { sim_account_id: 7, daily_loss_limit: 250 },
      { existing: disabled(250, null), effective: null },
    );
    assert.equal(racedEnable.response.status, 409, 'a concurrent enable cannot write a second activation boundary');
    assert.equal(racedEnable.body.code, 'already_enabled');
    assert.equal(racedEnable.enabledUpdates, 0);
    assert.equal(racedEnable.queries.some(({ query }) => query.includes('INSERT INTO live_strategy_operator_events')), false);
    assert.ok(racedEnable.queries.some(({ query }) => query.includes('WHERE live_strategies.is_enabled = FALSE')),
      'the upsert checks the committed enabled state under the unique-row conflict lock');

    for (const effective of [disabled(0, 0), disabled(null, null), disabled(25, 50)]) {
      const literalResult = await request({ sim_account_id: 7 }, { existing: effective, effective });
      assert.equal(literalResult.response.status, 200, 'zero, null, and positive effective literals remain valid');
      assert.equal(literalResult.enabledUpdates, 1);
      assert.equal(literalResult.queries.filter(({ query }) => query.includes('INSERT INTO live_strategy_operator_events')).length, 1);
    }

    queries = [];
    const disable = await router.request('/api/live/strategies/9/disable', {
      method: 'POST',
      headers: { authorization: 'Bearer test-internal-secret', 'content-type': 'application/json' },
      body: JSON.stringify({ reason: 'explicit legacy disable' }),
    });
    assert.equal(disable.status, 200);
    const disableEvents = queries.filter(({ query }) => query.includes('INSERT INTO live_strategy_operator_events'));
    assert.equal(disableEvents.length, 1, 'enabled-to-disabled transition must write an event');
    assert.ok(disableEvents[0].values.includes('legacy_api_bearer'), 'bearer provenance must remain explicit');
    assert.ok(disableEvents[0].values.includes('explicit legacy disable'));

    disableWasEnabled = false;
    queries = [];
    const repeatDisable = await router.request('/api/live/strategies/9/disable', {
      method: 'POST',
      headers: { authorization: 'Bearer test-internal-secret', 'content-type': 'application/json' },
      body: JSON.stringify({ reason: 'repeat disable' }),
    });
    assert.equal(repeatDisable.status, 200);
    assert.equal(queries.some(({ query }) => query.includes('INSERT INTO live_strategy_operator_events')), false,
      'a row already disabled must not invent a new stop window');
  `], {
    cwd: resolve(import.meta.dir, '../../..'),
    env: { ...process.env, NODE_ENV: 'test', RALPH_API_INTERNAL_SECRET: 'test-internal-secret' },
    encoding: 'utf8',
    timeout: 15_000,
  });
  expect(result.error).toBeUndefined();
  expect({ status: result.status, stderr: result.stderr }).toEqual({ status: 0, stderr: '' });
});

test('assignment activation rejects corrupt persisted limits before enabling', () => {
  const result = spawnSync(process.execPath, ['-e', `
    import { mock } from 'bun:test';
    import assert from 'node:assert/strict';

    let limits;
    let enabledUpdates = 0;
    const sql = Object.assign((strings, ...values) => {
      const query = Array.isArray(strings) ? strings.join('?') : String(strings);
      if (query.includes('FROM live_strategy_operator_events') && query.includes('request_key')) return Promise.resolve([]);
      if (query.includes('FROM live_strategy_execution_authorizations') && query.includes('idempotency_key')) return Promise.resolve([]);
      if (query.includes('SELECT sim_account_id FROM live_strategies')) return Promise.resolve([{ sim_account_id: 7 }]);
      if (query.includes('pg_advisory_xact_lock')) return Promise.resolve([]);
      if (query.includes('SELECT ls.*, w.edge_status')) return Promise.resolve([{
        id: 9, sim_account_id: 7, winner_id: '11111111-1111-4111-8111-111111111111',
        daily_loss_limit: limits.daily_loss_limit, max_drawdown: limits.max_drawdown,
        execution_status: 'verified', gate_codes: [],
        activation_eligibility: { normal_eligible: true, gate_codes: [] },
        fingerprint: 'test-fingerprint', configuration_snapshot: {},
      }]);
      if (query.includes('SELECT w.instrument_id')) return Promise.resolve([{ instrument_id: 'ES.v.0' }]);
      if (query.includes('SELECT ls.id FROM live_strategies')) return Promise.resolve([]);
      if (query.includes('UPDATE live_strategies SET is_enabled = TRUE')) {
        enabledUpdates += 1;
        return Promise.resolve([{ id: 9, winner_id: '11111111-1111-4111-8111-111111111111' }]);
      }
      if (query.includes('UPDATE winners SET live_enabled')) return Promise.resolve([]);
      if (query.includes('INSERT INTO live_strategy_operator_events')) return Promise.resolve([]);
      if (query.includes('instrument_sl_floor')) return Promise.resolve([{
        sim_account_id: 7, winner_id: '11111111-1111-4111-8111-111111111111',
        instrument_id: 'ES.v.0', sl_ticks: 20, floor: 10,
      }]);
      throw new Error('unexpected database query: ' + query);
    }, {
      begin: async (callback) => callback(sql),
      array: (value) => value,
      json: (value) => value,
    });
    for (const path of ['./src/db', process.cwd() + '/src/db', process.cwd() + '/src/db.ts']) {
      mock.module(path, () => ({ sql }));
    }
    const auth = {
      authMiddleware: async (_c, next) => next(),
      getTrustedOperator: () => ({ subject: 'test-operator' }),
    };
    for (const path of ['./src/middleware/auth', process.cwd() + '/src/middleware/auth', process.cwd() + '/src/middleware/auth.ts']) {
      mock.module(path, () => auth);
    }
    const { default: router } = await import('./src/routes/live');
    let seq = 0;
    async function activate(nextLimits, mode = 'normal') {
      limits = nextLimits;
      enabledUpdates = 0;
      const response = await router.request('/api/live/assignments/9/activate', {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify({
          mode, idempotency_key: 'limit-check-' + (++seq),
          ...(mode === 'override' ? { reason: 'test override', gate_codes: ['winner_assignment_ineligible'] } : {}),
        }),
      });
      return { response, body: await response.json(), enabledUpdates };
    }
    for (const [field, bad, code] of [
      ['daily_loss_limit', -10, 'existing_risk_limit_negative'],
      ['max_drawdown', -25, 'existing_risk_limit_negative'],
      ['daily_loss_limit', 'Infinity', 'existing_risk_limit_invalid'],
      ['max_drawdown', 'NaN', 'existing_risk_limit_invalid'],
    ]) {
      const nextLimits = { daily_loss_limit: null, max_drawdown: null, [field]: bad };
      for (const mode of ['normal', 'override']) {
        const result = await activate(nextLimits, mode);
        assert.equal(result.response.status, 422, field + ' must reject ' + bad + ' in ' + mode);
        assert.equal(result.body.code, code);
        assert.equal(result.enabledUpdates, 0, field + ' cannot enable the row');
      }
    }
    for (const nextLimits of [
      { daily_loss_limit: null, max_drawdown: null },
      { daily_loss_limit: 0, max_drawdown: 0 },
      { daily_loss_limit: 500, max_drawdown: 2500 },
    ]) {
      const result = await activate(nextLimits);
      assert.equal(result.response.status, 200, 'valid stored literals remain activatable');
      assert.equal(result.enabledUpdates, 1);
    }
  `], {
    cwd: resolve(import.meta.dir, '../../..'),
    env: { ...process.env, NODE_ENV: 'test' },
    encoding: 'utf8',
    timeout: 15_000,
  });
  expect(result.error).toBeUndefined();
  expect({ status: result.status, stderr: result.stderr }).toEqual({ status: 0, stderr: '' });
});
