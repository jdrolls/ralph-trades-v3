import { describe, expect, test } from 'bun:test';
import { createReadCache } from './read-cache';

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

describe('createReadCache', () => {
  test('coalesces concurrent identical misses onto one loader', async () => {
    const cache = createReadCache<string>({ ttlMs: 60_000, maxEntries: 16 });
    const gate = deferred<string>();
    let loads = 0;
    const load = () => {
      loads += 1;
      return gate.promise;
    };

    const pending = Promise.all([
      cache.coalesce('eval:30d', load),
      cache.coalesce('eval:30d', load),
      cache.coalesce('eval:30d', load),
    ]);
    expect(loads).toBe(1);
    expect(cache.inflightCount()).toBe(1);
    gate.resolve('payload');
    expect(await pending).toEqual(['payload', 'payload', 'payload']);
    expect(loads).toBe(1);
    expect(cache.inflightCount()).toBe(0);
    expect(cache.getFresh('eval:30d')).toBe('payload');
  });

  test('failed inflight is removed and the next call retries', async () => {
    const cache = createReadCache<string>({ ttlMs: 60_000, maxEntries: 16 });
    let loads = 0;
    await expect(
      cache.coalesce('eval:all', async () => {
        loads += 1;
        throw new Error('sql down');
      }),
    ).rejects.toThrow('sql down');
    expect(cache.inflightCount()).toBe(0);
    expect(cache.getFresh('eval:all')).toBeUndefined();

    const value = await cache.coalesce('eval:all', async () => {
      loads += 1;
      return 'ok';
    });
    expect(value).toBe('ok');
    expect(loads).toBe(2);
  });

  test('fresh hit does not call load', async () => {
    const cache = createReadCache<number>({ ttlMs: 60_000, maxEntries: 16 });
    let loads = 0;
    await cache.coalesce('k', async () => {
      loads += 1;
      return 1;
    });
    const hit = await cache.coalesce('k', async () => {
      loads += 1;
      return 2;
    });
    expect(hit).toBe(1);
    expect(loads).toBe(1);
  });

  test('expired entry is stale-readable but coalesces a reload', async () => {
    let t = 1_000;
    const cache = createReadCache<string>({ ttlMs: 10, maxEntries: 16, now: () => t });
    await cache.coalesce('k', async () => 'old');
    t = 1_020;
    expect(cache.getFresh('k')).toBeUndefined();
    expect(cache.getStale('k')).toBe('old');
    const reloaded = await cache.coalesce('k', async () => 'new');
    expect(reloaded).toBe('new');
  });

  test('evicts oldest when maxEntries is exceeded', async () => {
    const cache = createReadCache<number>({ ttlMs: 60_000, maxEntries: 2 });
    await cache.coalesce('a', async () => 1);
    await cache.coalesce('b', async () => 2);
    await cache.coalesce('c', async () => 3);
    expect(cache.size()).toBe(2);
    expect(cache.getFresh('a')).toBeUndefined();
    expect(cache.getFresh('b')).toBe(2);
    expect(cache.getFresh('c')).toBe(3);
  });
});
