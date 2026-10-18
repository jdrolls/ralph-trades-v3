import { expect, test } from 'bun:test';
import { spawnSync } from 'node:child_process';
import { resolve } from 'node:path';
import { PRODUCT_NOT_PERMISSIONED, productPermissionRefusal } from '../../lib/operator-activation-policy';

const DENIED = [{ prop_farm_account_id: 3, firm: 'bulenox', account_name: 'BX-M103090050562', product_root: 'ZB', scope: 'firm', source: 'observed_reject' }];

test('productPermissionRefusal names the follower and product only for a non-empty denial set (#2200)', () => {
  expect(PRODUCT_NOT_PERMISSIONED).toBe('product_not_permissioned');
  expect(productPermissionRefusal(DENIED)).toBe(
    'follower not entitled to this product — bulenox/BX-M103090050562 cannot trade ZB (firm:observed_reject)',
  );
  expect(productPermissionRefusal([{ prop_farm_account_id: 9, firm: 'tradeify', product_root: 'ZN', scope: 'firm_instrument_policy', source: 'firm_instrument_policy' }]))
    .toContain('tradeify/pfa#9 cannot trade ZN');
  expect(productPermissionRefusal([])).toBeNull();
  expect(productPermissionRefusal({ gate_codes: ['product_not_permissioned'] })).toBeNull();
  expect(productPermissionRefusal(null)).toBeNull();
  expect(productPermissionRefusal('product_not_permissioned')).toBeNull();
});

test('assignment activation and direct enable refuse product_not_permissioned by name (#2200)', () => {
  // Isolated process: sibling route tests install global db mocks.
  const result = spawnSync(process.execPath, ['-e', `
    import { mock } from 'bun:test';
    import assert from 'node:assert/strict';
    const DENIED = ${JSON.stringify(DENIED)};
    const winnerId = '11111111-1111-4111-8111-111111111111';
    let enabledUpdates = 0;
    const sql = Object.assign((strings, ...values) => {
      const query = Array.isArray(strings) ? strings.join('?') : String(strings);
      if (query.includes('FROM live_strategy_operator_events') && query.includes('request_key')) return Promise.resolve([]);
      if (query.includes('FROM live_strategy_execution_authorizations') && query.includes('idempotency_key')) return Promise.resolve([]);
      if (query.includes('SELECT sim_account_id FROM live_strategies')) return Promise.resolve([{ sim_account_id: 7 }]);
      if (query.includes('pg_advisory_xact_lock')) return Promise.resolve([]);
      if (query.includes('SELECT ls.*, w.edge_status')) return Promise.resolve([{
        id: 9, sim_account_id: 7, winner_id: winnerId, daily_loss_limit: null, max_drawdown: null,
        role: 'live', execution_status: 'execution_verified', gate_codes: [],
        activation_eligibility: { normal_eligible: true, gate_codes: [] }, product_denials: DENIED,
        fingerprint: 'test-fingerprint', configuration_snapshot: {},
      }]);
      if (query.includes('SELECT w.instrument_id')) return Promise.resolve([{ instrument_id: 'ZB.v.0' }]);
      if (query.includes('SELECT ls.id FROM live_strategies')) return Promise.resolve([]);
      if (query.includes('w.name as winner_name')) return Promise.resolve([]);
      if (query.includes('SELECT instrument_id FROM winners')) return Promise.resolve([{ instrument_id: 'ZB.v.0' }]);
      if (query.includes('open_position_count')) return Promise.resolve([{ id: 9, winner_id: winnerId, sim_account_id: 7, is_enabled: false, open_position_count: 0 }]);
      if (query.includes('INSERT INTO live_strategies')) return Promise.resolve([{ id: 9, winner_id: winnerId, sim_account_id: 7, is_enabled: false, contract_size: 1, max_positions: 1, daily_loss_limit: null, max_drawdown: null }]);
      if (query.includes('live_strategy_activation_eligibility_for_values')) return Promise.resolve([{ entry_eligible: true, role: 'live', product_denials: DENIED }]);
      if (query.includes('UPDATE live_strategies SET is_enabled = TRUE')) { enabledUpdates += 1; return Promise.resolve([{ id: 9 }]); }
      if (query.includes('UPDATE live_strategy_execution_authorizations')) return Promise.resolve([]);
      if (query.includes('INSERT INTO live_strategy_execution_authorizations')) return Promise.resolve([{ id: 1 }]);
      if (query.includes('UPDATE winners SET live_enabled')) return Promise.resolve([]);
      if (query.includes('INSERT INTO live_strategy_operator_events')) return Promise.resolve([]);
      if (query.includes('live_strategy_gate_taxonomy')) return Promise.resolve([{ gate_code: 'product_not_permissioned', gate_class: 'operational', ordinary_override_allowed: false, operator_direct_allowed: false }]);
      throw new Error('unexpected database query: ' + query);
    }, { begin: async (callback) => callback(sql), array: (value) => value, json: (value) => value });
    for (const path of ['./src/db', process.cwd() + '/src/db', process.cwd() + '/src/db.ts']) mock.module(path, () => ({ sql }));
    const auth = { authMiddleware: async (_c, next) => next(), getTrustedOperator: () => ({ subject: 'test-operator' }) };
    for (const path of ['./src/middleware/auth', process.cwd() + '/src/middleware/auth', process.cwd() + '/src/middleware/auth.ts']) mock.module(path, () => auth);
    const { default: router } = await import('./src/routes/live');

    let seq = 0;
    for (const mode of ['normal', 'override']) {
      enabledUpdates = 0;
      const response = await router.request('/api/live/assignments/9/activate', {
        method: 'POST', headers: { 'content-type': 'application/json' },
        body: JSON.stringify({ mode, idempotency_key: 'product-' + (++seq),
          ...(mode === 'override' ? { reason: 'test override', gate_codes: ['winner_assignment_ineligible'] } : {}) }),
      });
      const body = await response.json();
      assert.equal(response.status, 422, mode + ' status ' + JSON.stringify(body));
      assert.equal(body.code, 'product_not_permissioned', mode + ' code ' + JSON.stringify(body));
      assert.match(body.error, /bulenox\\/BX-M103090050562 cannot trade ZB/);
      assert.equal(enabledUpdates, 0, mode + ' must not enable');
    }

    enabledUpdates = 0;
    const response = await router.request('/api/live/strategies/' + winnerId + '/enable', {
      method: 'POST',
      headers: { authorization: 'Bearer test-internal-secret', 'content-type': 'application/json' },
      body: JSON.stringify({ sim_account_id: 7 }),
    });
    const body = await response.json();
    assert.equal(response.status, 422, 'direct enable status ' + JSON.stringify(body));
    assert.equal(body.code, 'product_not_permissioned');
    assert.equal(enabledUpdates, 0, 'direct enable must not enable');
  `], {
    cwd: resolve(import.meta.dir, '../../..'),
    env: { ...process.env, NODE_ENV: 'test', RALPH_API_INTERNAL_SECRET: 'test-internal-secret' },
    encoding: 'utf8',
    timeout: 15_000,
  });
  expect(result.error).toBeUndefined();
  expect({ status: result.status, stderr: result.stderr }).toEqual({ status: 0, stderr: '' });
});
