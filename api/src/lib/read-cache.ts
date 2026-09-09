/**
 * TTL cache that coalesces concurrent misses onto one loader (#1702).
 * Failures are not stored; in-flight entries are removed in `finally`.
 */

export type ReadCache<T> = {
  getFresh(key: string): T | undefined;
  getStale(key: string): T | undefined;
  coalesce(key: string, load: () => Promise<T>): Promise<T>;
  reset(): void;
  size(): number;
  inflightCount(): number;
  expireAllForTests(): void;
};

export function createReadCache<T>(opts: {
  ttlMs: number;
  maxEntries: number;
  now?: () => number;
}): ReadCache<T> {
  const now = opts.now ?? Date.now;
  const data = new Map<string, { value: T; ts: number }>();
  const inflight = new Map<string, Promise<T>>();

  function getFresh(key: string): T | undefined {
    const entry = data.get(key);
    if (!entry) return undefined;
    if (now() - entry.ts >= opts.ttlMs) return undefined;
    return entry.value;
  }

  function getStale(key: string): T | undefined {
    return data.get(key)?.value;
  }

  function store(key: string, value: T): void {
    if (!data.has(key) && data.size >= opts.maxEntries) {
      const oldest = data.keys().next().value;
      if (oldest !== undefined) data.delete(oldest);
    }
    data.set(key, { value, ts: now() });
  }

  function coalesce(key: string, load: () => Promise<T>): Promise<T> {
    const fresh = getFresh(key);
    if (fresh !== undefined) return Promise.resolve(fresh);
    const pending = inflight.get(key);
    if (pending) return pending;
    const started = (async () => {
      try {
        const value = await load();
        store(key, value);
        return value;
      } finally {
        inflight.delete(key);
      }
    })();
    inflight.set(key, started);
    return started;
  }

  return {
    getFresh,
    getStale,
    coalesce,
    reset() {
      data.clear();
      inflight.clear();
    },
    size() {
      return data.size;
    },
    inflightCount() {
      return inflight.size;
    },
    expireAllForTests() {
      for (const entry of data.values()) entry.ts = 0;
    },
  };
}
