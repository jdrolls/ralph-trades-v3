import { expect, test } from 'bun:test';
import { spawnSync } from 'node:child_process';
import { resolve } from 'node:path';

test('prop-farm attach / re-point / revival paths refuse product_not_permissioned (#2200)', () => {
  // Isolated process: sibling route tests install global Hono/db mocks.
  const result = spawnSync(process.execPath, ['-e', `
    import { mock } from 'bun:test';
    import assert from 'node:assert/strict';

    let denials = [];
    let queries = [];
    let committed = 0;
    let rolledBack = 0;
    let failGuard = false;
    const sql = Object.assign((strings, ...values) => {
      if (!Array.isArray(strings)) return { helper: strings, keys: values };
      const query = strings.join('?');
      queries.push(query);
      if (query.includes('live_strategy_product_permission_denials')) {
        if (failGuard) return Promise.reject(new Error('guard query failed'));
        return Promise.resolve(denials);
      }
      if (query.includes('INSERT INTO prop_farm_accounts')) return Promise.resolve([{ id: 41, firm: 'bulenox', account_name: 'BX-M103090050562' }]);
      if (query.includes('UPDATE prop_farm_accounts')) return Promise.resolve([{ id: 41, firm: 'bulenox', account_name: 'BX-M103090050562' }]);
      throw new Error('unexpected database query: ' + query);
    }, {
      begin: async (callback) => {
        try { const out = await callback(sql); committed += 1; return out; }
        catch (error) { rolledBack += 1; throw error; }
      },
      array: (value) => value,
      json: (value) => value,
    });
    for (const path of ['./src/db', process.cwd() + '/src/db', process.cwd() + '/src/db.ts']) mock.module(path, () => ({ sql }));
    const auth = { authMiddleware: async (_c, next) => next(), getTrustedOperator: () => ({ subject: 'test-operator' }) };
    for (const path of ['./src/middleware/auth', process.cwd() + '/src/middleware/auth', process.cwd() + '/src/middleware/auth.ts']) mock.module(path, () => auth);
    const { default: router } = await import('./src/routes/prop-farm');

    const DENIED = [{ live_strategy_id: 1336, product_root: 'ZB', scope: 'firm', source: 'observed_reject', account_name: 'BX-M103090050562', firm: 'bulenox' }];
    async function call(method, path, body, scenario) {
      denials = scenario.denials; failGuard = Boolean(scenario.failGuard);
      queries = []; committed = 0; rolledBack = 0;
      const response = await router.request(path, { method, headers: { 'content-type': 'application/json' }, body: JSON.stringify(body) });
      let parsed = null;
      try { parsed = await response.json(); } catch {}
      return { status: response.status, body: parsed, queries: [...queries], committed, rolledBack };
    }

    // 1. Attach a new Bulenox follower onto a master with an enabled ZB seat.
    const attach = await call('POST', '/api/prop-farm/accounts',
      { firm: 'bulenox', account_name: 'BX-M103090050562', account_size: 50000, sim_account_id: 34, status: 'funded' },
      { denials: DENIED });
    assert.equal(attach.status, 422, JSON.stringify(attach.body));
    assert.equal(attach.body.code, 'product_not_permissioned');
    assert.match(attach.body.error, /seat 1336: bulenox\\/BX-M103090050562 cannot trade ZB/);
    assert.equal(attach.committed, 0); assert.equal(attach.rolledBack, 1);

    // 2. Benign update (notes) skips the check and commits.
    const notes = await call('PUT', '/api/prop-farm/accounts/41', { notes: 'hello' }, { denials: DENIED });
    assert.equal(notes.status, 200, JSON.stringify(notes.body));
    assert.equal(notes.queries.some((q) => q.includes('live_strategy_product_permission_denials')), false);
    assert.equal(notes.committed, 1);

    // 3. Revival blown -> funded onto a denied product is refused and rolled back.
    const revive = await call('PUT', '/api/prop-farm/accounts/41', { status: 'funded' }, { denials: DENIED });
    assert.equal(revive.status, 422, JSON.stringify(revive.body));
    assert.equal(revive.body.code, 'product_not_permissioned');
    assert.equal(revive.committed, 0); assert.equal(revive.rolledBack, 1);

    // 4. Re-point with no denial commits; the check ran on the post-write row.
    const repoint = await call('PUT', '/api/prop-farm/accounts/41', { sim_account_id: 35 }, { denials: [] });
    assert.equal(repoint.status, 200);
    assert.ok(repoint.queries.findIndex((q) => q.includes('UPDATE prop_farm_accounts'))
      < repoint.queries.findIndex((q) => q.includes('live_strategy_product_permission_denials')));
    assert.equal(repoint.committed, 1);

    // 5. A failing check fails closed: no commit.
    const broken = await call('PUT', '/api/prop-farm/accounts/41', { firm: 'bulenox' }, { denials: [], failGuard: true });
    assert.notEqual(broken.status, 200);
    assert.equal(broken.committed, 0); assert.equal(broken.rolledBack, 1);
  `], {
    cwd: resolve(import.meta.dir, '../../..'),
    env: { ...process.env, NODE_ENV: 'test', RALPH_API_INTERNAL_SECRET: 'test-internal-secret' },
    encoding: 'utf8',
    timeout: 15_000,
  });
  expect(result.error).toBeUndefined();
  // Case 5 intentionally surfaces the injected guard failure through Hono's
  // error logger on stderr; assertion failures are what must be absent.
  expect(result.stderr).not.toContain('AssertionError');
  expect(result.status).toBe(0);
});
