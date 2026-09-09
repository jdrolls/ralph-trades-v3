/**
 * CORS config contract (#1708 / GHSA-8j4g-w8fx-2239).
 *
 * Uses the REAL exported corsOptions (not a copy) so a future empty
 * allowHeaders cannot silently re-open the ReDoS reflect-and-parse path.
 */
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { describe, expect, test } from 'bun:test';
import { Hono } from 'hono';
import { cors } from 'hono/cors';
import { corsOptions } from './cors';

function appWithRealCors(): Hono {
  const app = new Hono();
  app.use('*', cors(corsOptions));
  app.get('/', (c) => c.text('ok'));
  return app;
}

const LOCAL = 'http://localhost:3000';
const EVIL = 'http://evil.example';

describe('corsOptions (real config)', () => {
  test('api/src/index.ts uses corsOptions and still mounts live-strategy-history', () => {
    const src = readFileSync(join(import.meta.dir, 'index.ts'), 'utf8');
    expect(src).toContain("from './cors'");
    expect(src).toContain('cors(corsOptions)');
    expect(src).toContain('liveStrategyHistoryRouter');
  });

  test('allowHeaders is nonempty and includes Content-Type + Authorization', () => {
    expect(Array.isArray(corsOptions.allowHeaders)).toBe(true);
    expect(corsOptions.allowHeaders.length).toBeGreaterThan(0);
    const lowered = corsOptions.allowHeaders.map((h) => h.toLowerCase());
    expect(lowered).toContain('content-type');
    expect(lowered).toContain('authorization');
  });

  test('NODE_ENV is not production so localhost:3000 is allowed', () => {
    expect(process.env.NODE_ENV).not.toBe('production');
    expect(corsOptions.origin).toContain(LOCAL);
  });
});

describe('CORS preflight + GET using real corsOptions', () => {
  test('OPTIONS from localhost:3000 allows content-type and authorization', async () => {
    const app = appWithRealCors();
    const res = await app.request('/', {
      method: 'OPTIONS',
      headers: {
        Origin: LOCAL,
        'Access-Control-Request-Method': 'GET',
        'Access-Control-Request-Headers': 'content-type,authorization',
      },
    });
    expect([200, 204]).toContain(res.status);
    const allow = (res.headers.get('Access-Control-Allow-Headers') ?? '').toLowerCase();
    expect(allow).toContain('content-type');
    expect(allow).toContain('authorization');
    expect(res.headers.get('Access-Control-Allow-Origin')).toBe(LOCAL);
  });

  test('preflight from a disallowed origin does not reflect that origin', async () => {
    const app = appWithRealCors();
    const res = await app.request('/', {
      method: 'OPTIONS',
      headers: {
        Origin: EVIL,
        'Access-Control-Request-Method': 'GET',
        'Access-Control-Request-Headers': 'content-type,authorization',
      },
    });
    const acao = res.headers.get('Access-Control-Allow-Origin');
    expect(acao).not.toBe(EVIL);
  });

  test('long whitespace-only Access-Control-Request-Headers completes under 1s', async () => {
    const app = appWithRealCors();
    const spaces = ' '.repeat(20_000);
    const started = performance.now();
    const res = await app.request('/', {
      method: 'OPTIONS',
      headers: {
        Origin: LOCAL,
        'Access-Control-Request-Method': 'GET',
        'Access-Control-Request-Headers': spaces,
      },
    });
    const elapsed = performance.now() - started;
    expect(elapsed).toBeLessThan(1000);
    expect(res.status).toBeGreaterThanOrEqual(200);
    expect(res.status).toBeLessThan(500);
  }, { timeout: 1000 });

  test('GET from localhost:3000 still gets ACAO + credentials', async () => {
    const app = appWithRealCors();
    const res = await app.request('/', {
      method: 'GET',
      headers: { Origin: LOCAL },
    });
    expect(res.status).toBe(200);
    expect(res.headers.get('Access-Control-Allow-Origin')).toBe(LOCAL);
    expect(res.headers.get('Access-Control-Allow-Credentials')).toBe('true');
  });
});
