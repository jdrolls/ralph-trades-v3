import { expect, test } from 'bun:test';
import { spawnSync } from 'node:child_process';
import { resolve } from 'node:path';

test('mounted API separates strategy trade history from authorization history', () => {
  // Sibling suites mock Hono globally. Use an isolated process so this exercises
  // real routing and the production mount order, not just individual handlers.
  const result = spawnSync(process.execPath, ['-e', `
    import { mock } from 'bun:test';
    import assert from 'node:assert/strict';

    let responses = [];
    mock.module('./src/db', () => ({
      sql: () => ({
        then: (resolve, reject) => {
          assert.ok(responses.length > 0, 'unexpected database query');
          return Promise.resolve(responses.shift()).then(resolve, reject);
        },
      }),
    }));
    const { default: api } = await import('./src/index');
    const request = async (path, rows) => {
      responses = rows;
      const response = await api.fetch(new Request('http://localhost' + path));
      const body = await response.json();
      assert.equal(responses.length, 0, 'expected queries were not consumed');
      return { response, body };
    };
    const strategy = { id: 7, sim_account_id: 3, contract_size: 2 };
    const fresh = { fresh_winner_id: 'winner-1', fresh_trades: [] };
    const trade = {
      id: 22, contract_symbol: 'NQ', quantity: 2,
      avg_entry_price: '23000.25', current_price: '23010.75',
      realized_pnl: '210.00', opened_at: '2026-09-21T14:00:00Z',
      closed_at: '2026-09-21T14:05:00Z',
    };

    const populated = await request('/api/live/strategies/7/history?limit=1&offset=1', [
      [strategy], [{ total: 3 }], [trade], [], [], [fresh],
    ]);
    assert.equal(populated.response.status, 200);
    assert.deepEqual(populated.body.pagination, { total: 3, limit: 1, offset: 1, has_more: true });
    assert.equal(populated.body.strategy_id, 7);
    assert.equal(populated.body.trade_source, 'live_positions');
    assert.equal(populated.body.trades[0].pnl, 210);
    assert.ok(Array.isArray(populated.body.backtest_trades));
    assert.equal(populated.body.authorizations, undefined);

    const empty = await request('/api/live/strategies/7/history', [
      [strategy], [{ total: 0 }], [], [], [], [fresh],
    ]);
    assert.equal(empty.response.status, 200);
    assert.deepEqual(empty.body.pagination, { total: 0, limit: 200, offset: 0, has_more: false });
    assert.deepEqual(empty.body.trades, []);

    const missing = await request('/api/live/strategies/999/history', [[]]);
    assert.equal(missing.response.status, 404);
    assert.equal(missing.body.error, 'Strategy not found');

    for (const path of [
      '/api/live/strategies/7/authorization-history',
      '/api/live/assignments/7/authorization-history',
      '/api/live/assignments/7/history',
    ]) {
      const authorization = { id: 31, live_strategy_id: 7, revision: 1 };
      const event = { id: 41, event_type: 'authorize' };
      const history = await request(path, [[authorization], [event]]);
      assert.equal(history.response.status, 200);
      assert.deepEqual(history.body, { authorizations: [authorization], events: [event] });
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
