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
    const sql = Object.assign((strings, ...values) => {
      const query = Array.isArray(strings) ? strings.join('?') : String(strings);
      queries.push({ query, values });
      if (query.includes('SELECT instrument_id FROM winners')) return Promise.resolve([{ instrument_id: 'ES.v.0' }]);
      if (query.includes('w.name as winner_name')) return Promise.resolve([]);
      if (query.includes('open_position_count')) return Promise.resolve([{ ...scenario.existing, open_position_count: 0 }]);
      if (query.includes('INSERT INTO live_strategies')) return Promise.resolve([scenario.effective]);
      if (query.includes('live_strategy_activation_eligibility_for_values')) return Promise.resolve([{ entry_eligible: true }]);
      if (query.includes('UPDATE live_strategies SET is_enabled = TRUE')) {
        enabledUpdates += 1;
        return Promise.resolve([]);
      }
      if (query.includes('UPDATE winners SET live_enabled')) return Promise.resolve([]);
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
    }

    const repaired = disabled(250, null);
    const repairedResult = await request(
      { sim_account_id: 7, daily_loss_limit: 250 },
      { existing: disabled(-10, null), effective: repaired },
    );
    assert.equal(repairedResult.response.status, 200);
    assert.equal(repairedResult.body.daily_loss_limit, 250);
    assert.equal(repairedResult.enabledUpdates, 1, 'explicit positive replacement repairs the corrupt literal');

    for (const effective of [disabled(0, 0), disabled(null, null), disabled(25, 50)]) {
      const literalResult = await request({ sim_account_id: 7 }, { existing: effective, effective });
      assert.equal(literalResult.response.status, 200, 'zero, null, and positive effective literals remain valid');
      assert.equal(literalResult.enabledUpdates, 1);
    }
  `], {
    cwd: resolve(import.meta.dir, '../../..'),
    env: { ...process.env, NODE_ENV: 'test', RALPH_API_INTERNAL_SECRET: 'test-internal-secret' },
    encoding: 'utf8',
    timeout: 15_000,
  });
  expect(result.error).toBeUndefined();
  expect({ status: result.status, stderr: result.stderr }).toEqual({ status: 0, stderr: '' });
});
