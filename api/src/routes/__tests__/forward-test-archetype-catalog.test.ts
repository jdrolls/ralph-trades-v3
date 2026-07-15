import { beforeAll, describe, expect, mock, test } from 'bun:test';
import { resolve } from 'node:path';

let rows: any[] = [];
const sql = ((strings: TemplateStringsArray) => Promise.resolve(rows)) as any;
mock.module('../db', () => ({ sql }));
const db = resolve(import.meta.dir, '..', '..', 'db.ts');
mock.module(db, () => ({ sql })); mock.module(db.replace(/\.ts$/, ''), () => ({ sql }));
let router: any;
beforeAll(async () => { router = (await import('../forward-test')).default; });

describe('archetype catalog read model', () => {
  test('returns lanes, blockers and exact certified keys', async () => {
    rows = [{ key: 'MNQ|micro|stop_breakout|tight', key_schema_version: 'archetype-key/v1', execution_fingerprint: 'sha256:x', fingerprint_schema_version: 'execution-fingerprint/v1', lifecycle_status: 'certified', reason: null, is_current: true }];
    const res = await router.request('/api/forward-test/archetype-catalog');
    expect(res.status).toBe(200); const body = await res.json();
    expect(body.certified_exact_keys).toEqual([rows[0].key]); expect(body.lanes['4']).toBe(1);
  });
  test('unknown schemas fail loud rather than returning an empty catalog', async () => {
    rows = [{ key: 'bad', key_schema_version: 'unknown/v9', fingerprint_schema_version: 'execution-fingerprint/v1', lifecycle_status: 'certified' }];
    expect((await router.request('/api/forward-test/archetype-catalog')).status).toBe(500);
  });
  test('retains superseded certificates but does not count them as current certified keys', async () => {
    rows = [{ key: 'MNQ|micro|stop_breakout|tight', key_schema_version: 'archetype-key/v1', execution_fingerprint: 'sha256:old', fingerprint_schema_version: 'execution-fingerprint/v1', lifecycle_status: 'superseded', reason: null, is_current: false, superseded_at: '2026-07-15T00:00:00Z' }];
    const res = await router.request('/api/forward-test/archetype-catalog');
    expect(res.status).toBe(200); const body = await res.json();
    expect(body.entries[0].lifecycle_status).toBe('superseded');
    expect(body.certified_exact_keys).toEqual([]);
  });
});
