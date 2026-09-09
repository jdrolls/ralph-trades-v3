import { afterEach, describe, expect, test } from 'bun:test';
import { QueryObserver } from '@tanstack/react-query';
import { api, fetchAPI } from './api';
import { POLL_POSITIONS_MS } from './poll-policy';
import { createDashboardQueryClient } from './query-client';
import { queryKeys } from './query-keys';

function delay(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

describe('createDashboardQueryClient', () => {
  afterEach(() => {
    globalThis.fetch = originalFetch;
  });

  const originalFetch = globalThis.fetch;

  test('A shared key: parallel fetchQuery with same key invokes queryFn once', async () => {
    const client = createDashboardQueryClient();
    let calls = 0;
    const queryFn = async () => {
      calls += 1;
      await delay(50);
      return 'ok';
    };
    const key = queryKeys.engineStatus;
    const [a, b] = await Promise.all([
      client.fetchQuery({ queryKey: key, queryFn }),
      client.fetchQuery({ queryKey: key, queryFn }),
    ]);
    expect(a).toBe('ok');
    expect(b).toBe('ok');
    expect(calls).toBe(1);
  });

  test('B overlap: refetch while in flight does not stack (max concurrent === 1)', async () => {
    const client = createDashboardQueryClient();
    let calls = 0;
    let concurrent = 0;
    let maxConcurrent = 0;
    const queryFn = async () => {
      calls += 1;
      concurrent += 1;
      maxConcurrent = Math.max(maxConcurrent, concurrent);
      await delay(200);
      concurrent -= 1;
      return calls;
    };
    const observer = new QueryObserver(client, {
      queryKey: ['overlap-refetch'],
      queryFn,
    });
    const unsub = observer.subscribe(() => {});
    await delay(30);
    expect(calls).toBe(1);
    const inFlightRefetch = observer.refetch();
    await delay(20);
    expect(calls).toBe(1);
    await inFlightRefetch;
    await observer.refetch();
    unsub();
    expect(maxConcurrent).toBe(1);
    expect(calls).toBeGreaterThanOrEqual(2);
  });

  test('C abort: cancelQueries aborts the in-flight signal; a new key is independent', async () => {
    const client = createDashboardQueryClient();
    let aborted = false;
    const hung = client.fetchQuery({
      queryKey: ['abort-old'],
      queryFn: ({ signal }) =>
        new Promise((_resolve, reject) => {
          const fail = () => {
            aborted = true;
            reject(Object.assign(new Error('Aborted'), { name: 'AbortError' }));
          };
          if (signal.aborted) {
            fail();
            return;
          }
          signal.addEventListener('abort', fail);
        }),
    });
    await client.cancelQueries({ queryKey: ['abort-old'] });
    await Promise.allSettled([hung]);
    expect(aborted).toBe(true);

    const independent = await client.fetchQuery({
      queryKey: ['abort-new'],
      queryFn: async () => 'independent',
    });
    expect(independent).toBe('independent');
  });

  test('D defaults: mutations.retry and queries.retry are false/0', () => {
    const opts = createDashboardQueryClient().getDefaultOptions();
    const mutationRetry = opts.mutations?.retry;
    const queryRetry = opts.queries?.retry;
    expect(mutationRetry === false || mutationRetry === 0).toBe(true);
    expect(queryRetry === false || queryRetry === 0).toBe(true);
  });

  test('E refetchInterval waits for settle: POLL_POSITIONS_MS=5000 with 8000ms response would overlap under setInterval (overlappingIntervalWouldBe 2, actualMaxConcurrent 1)', async () => {
    const client = createDashboardQueryClient();
    let calls = 0;
    let concurrent = 0;
    let maxConcurrent = 0;
    // Scaled analog of 5000ms poll / 8000ms response: 50ms interval, 80ms fetch.
    const observer = new QueryObserver(client, {
      queryKey: ['interval-measure'],
      queryFn: async () => {
        calls += 1;
        concurrent += 1;
        maxConcurrent = Math.max(maxConcurrent, concurrent);
        await delay(80);
        concurrent -= 1;
        return 'ok';
      },
      refetchInterval: 50,
      refetchIntervalInBackground: false,
    });
    const unsub = observer.subscribe(() => {});
    await delay(60);
    // Naive setInterval(POLL_POSITIONS_MS) would have started a second 8000ms fetch at t=5s.
    expect(calls).toBe(1);
    expect(maxConcurrent).toBe(1);
    await delay(120);
    unsub();
    await client.cancelQueries({ queryKey: ['interval-measure'] });
    expect(maxConcurrent, `overlappingIntervalWouldBe 2, actualMaxConcurrent ${maxConcurrent}`).toBe(1);
    expect(POLL_POSITIONS_MS).toBe(5_000);
  });

  test('engineStatus/fetchAPI forwards AbortSignal to fetch', async () => {
    let captured: RequestInit | undefined;
    globalThis.fetch = (async (_input, init) => {
      captured = init;
      return new Response(JSON.stringify({ running: true, current_task: null, last_update: null }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    }) as typeof fetch;
    const controller = new AbortController();
    await api.engineStatus({ signal: controller.signal });
    expect(captured?.signal).toBe(controller.signal);
  });

  test('aborted fetchAPI does not convert AbortError into parseApiError', async () => {
    globalThis.fetch = (async (_input, init) => {
      const signal = init?.signal;
      return new Promise((_resolve, reject) => {
        const fail = () => {
          reject(Object.assign(new Error('The operation was aborted.'), { name: 'AbortError' }));
        };
        if (signal?.aborted) {
          fail();
          return;
        }
        signal?.addEventListener('abort', fail);
      });
    }) as typeof fetch;
    const controller = new AbortController();
    const pending = fetchAPI('/api/engine/status', { signal: controller.signal });
    controller.abort();
    try {
      await pending;
      throw new Error('expected abort to reject');
    } catch (error) {
      expect(error).toBeInstanceOf(Error);
      expect((error as Error).name).toBe('AbortError');
      expect((error as Error).message).not.toMatch(/^API Error:/);
    }
  });
});
