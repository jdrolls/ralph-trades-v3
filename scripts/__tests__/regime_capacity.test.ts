import { describe, expect, test } from 'bun:test';
import { mkdtemp, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import {
  capacityFromSessions,
  classifyCapacitySessions,
  classifySessionRegime,
  recalibrateCapacitySessions,
  sessionReturnStd,
  isRegimeReachable,
  regimeCapacityVerdict,
  loadRegimeCapacityCached,
  loadRegimeCapacity,
  REGIME_CAPACITY_CACHE_VERSION,
  REGIME_CAPACITY_MIN_BARS_PER_SESSION,
  REGIME_CAPACITY_MIN_SESSIONS,
  REGIME_HIGH_VOL_RET_STD,
  REGIME_LOW_VOL_RET_STD,
  REGIME_TREND_NET_MOVE_FRAC,
  REGIME_LOW_VOL_PCTL,
  REGIME_HIGH_VOL_PCTL,
  REGIME_BASELINE_MIN_SESSIONS,
  REGIME_CAPACITY_SNAPSHOT_VERSION,
  REGIME_CAPACITY_SNAPSHOT_MAX_AGE_MS,
  loadRegimeCapacitySnapshot,
  type RegimeCapacity,
} from '../regime_capacity.ts';

// Cache-only tests must not read ralph-discovery's real nightly snapshot.
process.env.REGIME_CAPACITY_SNAPSHOT_PATH = '';

type TaggedSql = Parameters<typeof loadRegimeCapacity>[0];

function session(instrumentId: string, sessionDate: string, closes = Array.from({ length: REGIME_CAPACITY_MIN_BARS_PER_SESSION }, () => 100)) {
  return { instrument_id: instrumentId, session_date: sessionDate, closes };
}

async function tempDirectory(): Promise<string> {
  return mkdtemp(join(Bun.env.TMPDIR ?? tmpdir(), 'regime-capacity-'));
}

function snapshot(sessions: unknown[], overrides: Record<string, unknown> = {}) {
  return {
    version: REGIME_CAPACITY_SNAPSHOT_VERSION, source: 'dataloader', session_keying: 'utc_date',
    generated_at: '2026-08-03T00:00:00.000Z', window_days: 90, min_bars_per_session: 120,
    thresholds: {
      high_vol_ret_std: REGIME_HIGH_VOL_RET_STD, low_vol_ret_std: REGIME_LOW_VOL_RET_STD,
      trend_net_move_frac: REGIME_TREND_NET_MOVE_FRAC, low_vol_pctl: REGIME_LOW_VOL_PCTL,
      high_vol_pctl: REGIME_HIGH_VOL_PCTL, baseline_min_sessions: REGIME_BASELINE_MIN_SESSIONS,
    },
    instruments: ['ES.v.0', 'CL.v.0'], errors: [], sessions, ...overrides,
  };
}

describe('classifySessionRegime — execution_verify parity', () => {
  test.each([
    { name: 'high volatility', closes: [100, 100.2, 99.8], expected: 'high_vol' },
    { name: 'low volatility', closes: [100, 100.01, 100.02], expected: 'low_vol' },
    { name: 'trend after mid-range volatility', closes: [100, 100.1, 100.2, 100.3, 100.6], expected: 'trend' },
    { name: 'chop after mid-range volatility', closes: [100, 100.1, 100, 100.1, 100], expected: 'chop' },
    { name: 'empty session', closes: [], expected: 'low_vol' },
    { name: 'single bar', closes: [100], expected: 'low_vol' },
    { name: 'non-finite values leave fewer than two usable closes', closes: [Number.NaN, Number.POSITIVE_INFINITY, 100], expected: 'low_vol' },
    { name: 'non-finite values are filtered before returns', closes: [100, Number.NaN, 100.2], expected: 'low_vol' },
    { name: 'zero previous close is skipped', closes: [0, 100, 0], expected: 'low_vol' },
    { name: 'all zero previous closes leave empty returns', closes: [0, 0], expected: 'low_vol' },
  ])('$name', ({ closes, expected }) => {
    expect(classifySessionRegime(closes)).toBe(expected);
  });

  test('classifies treasury-like and trend real-number shapes', () => {
    const treasuryLike = [112, 112.0008, 112.0001, 112.0009, 112.0003];
    const trend = [100, 100.1, 100.2, 100.3, 100.6];
    expect(classifySessionRegime(treasuryLike)).toBe('low_vol');
    expect(classifySessionRegime(trend)).toBe('trend');
  });

  test('short and degenerate baselines fall back to absolute cutoffs', () => {
    const highVol = [100, 100.2, 99.8];
    expect(classifySessionRegime(highVol, Array(REGIME_BASELINE_MIN_SESSIONS - 1).fill(0.00001))).toBe('high_vol');
    expect(classifySessionRegime(highVol, Array(REGIME_BASELINE_MIN_SESSIONS).fill(0.00001))).toBe('high_vol');
  });

  test('treats a NaN variance as uncomputable, while retaining finite stds', () => {
    expect(sessionReturnStd([100, 101, 100.5])).toBeFinite();
    const nanVariance = [1e308, -1e308, 1e308];
    expect(sessionReturnStd(nanVariance)).toBeUndefined();
    expect(classifySessionRegime(nanVariance)).toBe('low_vol');
  });
});

function closesForStd(amplitude: number): number[] {
  const closes = [100];
  for (let index = 1; index < REGIME_CAPACITY_MIN_BARS_PER_SESSION; index += 1) {
    closes.push(closes[index - 1] * (1 + (index % 2 === 0 ? -amplitude : amplitude)));
  }
  return closes;
}

describe('classifyCapacitySessions — #1095 instrument-relative calibration', () => {
  test('splits a treasury-shaped instrument that absolute cutoffs pin to low_vol', () => {
    const rows = Array.from({ length: REGIME_BASELINE_MIN_SESSIONS }, (_, index) => session(
      'ZF.v.0', `session-${index}`, closesForStd(0.00002 + index * 0.000006),
    ));
    expect(new Set(rows.map((row) => classifySessionRegime(row.closes as number[]))).size).toBe(1);
    expect(new Set(classifyCapacitySessions(rows, false).map((item) => item.regime)).size).toBeGreaterThanOrEqual(2);
  });

  test('derives each instrument baseline independently', () => {
    const rows = [
      ...Array.from({ length: REGIME_BASELINE_MIN_SESSIONS }, (_, index) => session(
        'ZF.v.0', `low-${index}`, closesForStd(0.00002 + index * 0.000006),
      )),
      ...Array.from({ length: REGIME_BASELINE_MIN_SESSIONS }, (_, index) => session(
        'CL.v.0', `high-${index}`, closesForStd(0.003 + index * 0.0002),
      )),
    ];
    const lowScaleRegimes = classifyCapacitySessions(rows, false)
      .filter((item) => item.instrumentId === 'ZF.v.0').map((item) => item.regime);
    expect(new Set(lowScaleRegimes).size).toBeGreaterThanOrEqual(2);
  });

  test('recalibration reproduces a single-pass classification', () => {
    const rows = Array.from({ length: REGIME_BASELINE_MIN_SESSIONS + 5 }, (_, index) => session(
      'ZF.v.0', `session-${index}`, closesForStd(0.00002 + index * 0.000006),
    ));
    const classified = classifyCapacitySessions(rows, false);
    expect(recalibrateCapacitySessions(classified).map((item) => item.regime))
      .toEqual(classified.map((item) => item.regime));
  });

  test('recalibration closes the one-session incremental absolute-cutoff hazard', () => {
    const rows = Array.from({ length: REGIME_BASELINE_MIN_SESSIONS + 5 }, (_, index) => session(
      'ZF.v.0', `session-${index}`, closesForStd(0.00002 + index * 0.000006),
    ));
    const singlePass = classifyCapacitySessions(rows, false);
    const target = rows[rows.length - 1];
    const freshSingle = classifyCapacitySessions([target], false)[0];
    const merged = singlePass.map((item) => item.sessionDate === freshSingle.sessionDate ? freshSingle : item);
    expect(freshSingle.regime).toBe('low_vol');
    expect(recalibrateCapacitySessions(merged).find((item) => item.sessionDate === freshSingle.sessionDate)?.regime)
      .toBe(singlePass.find((item) => item.sessionDate === freshSingle.sessionDate)?.regime);
  });
});

describe('capacityFromSessions', () => {
  test('reproduces the allocator capacity shape', () => {
    expect(capacityFromSessions([
      { instrumentId: 'ES.v.0', sessionDate: '2026-08-01', regime: 'low_vol', bars: 120, std: 0, netMoveFrac: 0 },
      { instrumentId: 'ES.v.0', sessionDate: '2026-08-02', regime: 'trend', bars: 120, std: 0, netMoveFrac: 0.01 },
      { instrumentId: 'ES.v.0', sessionDate: '2026-08-03', regime: 'low_vol', bars: 120, std: 0, netMoveFrac: 0 },
    ]).get('ES.v.0')).toEqual({
      sessions: 3,
      distinctRegimes: 2,
      buckets: { low_vol: 2, trend: 1 },
      minorityShare: 1 / 3,
    });
  });
});

describe('loadRegimeCapacity — query restrictions', () => {
  test('empty instrumentIds short-circuits without a query', async () => {
    let calls = 0;
    const sql = (async () => {
      calls += 1;
      return [];
    }) as unknown as TaggedSql;
    expect(await loadRegimeCapacity(sql, { instrumentIds: [] })).toEqual(new Map());
    expect(calls).toBe(0);
  });

  test('passes requested instruments and the server-side complete-session gate', async () => {
    let source = '';
    let values: unknown[] = [];
    const sql = (async (strings: TemplateStringsArray, ...params: unknown[]) => {
      source = strings.join('?');
      values = params;
      return [session('ES.v.0', '2026-08-01')];
    }) as unknown as TaggedSql;
    await loadRegimeCapacity(sql, { instrumentIds: ['ES.v.0'] });
    expect(source).toContain('instrument_id = ANY(?::text[])');
    expect(source).toContain('HAVING count(*) >= ?');
    expect(values).toContain(REGIME_CAPACITY_MIN_BARS_PER_SESSION);
    expect(values).toContainEqual(['ES.v.0']);
  });
});

describe('loadRegimeCapacityCached', () => {
  test('prefers a valid certifier-source snapshot without querying SQL', async () => {
    const directory = await tempDirectory(); const snapshotPath = join(directory, 'snapshot.json');
    await writeFile(snapshotPath, JSON.stringify(snapshot([{ instrument_id: 'ES.v.0', session_date: '2026-08-02', regime: 'trend', bars: 120 }])));
    const sql = (() => { throw new Error('SQL must not run for usable snapshot'); }) as unknown as TaggedSql;
    try {
      expect(await loadRegimeCapacityCached(sql, { snapshotPath, now: () => Date.parse('2026-08-03T00:00:00.000Z') })).toEqual(capacityFromSessions([{ instrumentId: 'ES.v.0', sessionDate: '2026-08-02', regime: 'trend', bars: 120, std: 0, netMoveFrac: 0 }]));
    } finally { await rm(directory, { recursive: true, force: true }); }
  });

  test.each([
    ['stale snapshot', snapshot([], { generated_at: '2026-07-26T00:00:00.000Z' })],
    ['version mismatch', snapshot([], { version: 'wrong' })],
    ['short window', snapshot([], { window_days: 30 })],
    ['malformed snapshot', { nope: true }],
  ])('%s warns and falls back to live_bars', async (_name, body) => {
    const directory = await tempDirectory(); const snapshotPath = join(directory, 'snapshot.json'); const warnings: string[] = [];
    await writeFile(snapshotPath, JSON.stringify(body));
    const sql = (async (strings: TemplateStringsArray) => strings.join('?').includes('SELECT now()')
      ? [{ now: new Date('2026-08-03T00:00:00.000Z') }] : [session('ES.v.0', '2026-08-01')]) as unknown as TaggedSql;
    try {
      expect((await loadRegimeCapacityCached(sql, { snapshotPath, windowDays: _name === 'short window' ? 90 : undefined, onCacheWarning: (warning) => warnings.push(warning) })).get('ES.v.0')?.sessions).toBe(1);
      expect(warnings.length).toBeGreaterThan(0);
    } finally { await rm(directory, { recursive: true, force: true }); }
  });

  test('missing snapshot silently falls back to live_bars', async () => {
    const directory = await tempDirectory(); const warnings: string[] = [];
    const sql = (async (strings: TemplateStringsArray) => strings.join('?').includes('SELECT now()')
      ? [{ now: new Date('2026-08-03T00:00:00.000Z') }] : [session('ES.v.0', '2026-08-01')]) as unknown as TaggedSql;
    try {
      await loadRegimeCapacityCached(sql, { snapshotPath: join(directory, 'missing.json'), onCacheWarning: (warning) => warnings.push(warning) });
      expect(warnings).toEqual([]);
    } finally { await rm(directory, { recursive: true, force: true }); }
  });

  test('matches snapshot sessions by base symbol for every requested instrument id', async () => {
    const directory = await tempDirectory(); const snapshotPath = join(directory, 'snapshot.json');
    await writeFile(snapshotPath, JSON.stringify(snapshot([
      { instrument_id: 'ES.v.0', session_date: '2026-08-02', regime: 'trend', bars: 120 },
      { instrument_id: 'CL.v.0', session_date: '2026-08-02', regime: 'low_vol', bars: 120 },
      { instrument_id: 'ES.v.0', session_date: '2026-07-01', regime: 'chop', bars: 120 },
    ])));
    try {
      const loaded = await loadRegimeCapacitySnapshot({ snapshotPath, instrumentIds: ['ES.v.1', 'ES.v.2'], windowDays: 2, now: () => Date.parse('2026-08-03T00:00:00.000Z') });
      const expected = { sessions: 1, distinctRegimes: 1, buckets: { trend: 1 }, minorityShare: 0 };
      expect(loaded?.capacity).toEqual(new Map([['ES.v.1', expected], ['ES.v.2', expected]]));
    } finally { await rm(directory, { recursive: true, force: true }); }
  });

  test('snapshot version matches the Python certifier constants', () => {
    const result = Bun.spawnSync(['python3', '-c', "import sys; sys.path.insert(0, 'scripts'); from execution_verify import REGIME_HIGH_VOL_RET_STD as h, REGIME_LOW_VOL_RET_STD as l, REGIME_TREND_NET_MOVE_FRAC as t, REGIME_LOW_VOL_PCTL as lp, REGIME_HIGH_VOL_PCTL as hp, REGIME_BASELINE_MIN_SESSIONS as b; print(f'2:{h}:{l}:{t}:{lp}:{hp}:{b}:120')"]);
    expect(result.exitCode).toBe(0);
    expect(new TextDecoder().decode(result.stdout).trim()).toBe(REGIME_CAPACITY_SNAPSHOT_VERSION);
    expect(REGIME_CAPACITY_SNAPSHOT_MAX_AGE_MS).toBe(604800000);
  });
  test('uses cached sessions without querying closes when no session is dirty', async () => {
    const directory = await tempDirectory();
    const cachePath = join(directory, 'capacity.json');
    const cached = { instrumentId: 'ES.v.0', sessionDate: '2026-08-01', regime: 'low_vol' as const, bars: 120, std: 0, netMoveFrac: 0 };
    await writeFile(cachePath, JSON.stringify({
      version: REGIME_CAPACITY_CACHE_VERSION,
      watermark: '2026-08-02T00:00:00.000Z',
      windowDays: 90,
      scope: null,
      sessions: [cached],
    }));
    const calls: string[] = [];
    const sql = (async (strings: TemplateStringsArray) => {
      const source = strings.join('?');
      calls.push(source);
      if (source.includes('SELECT now()')) return [{ now: new Date('2026-08-03T00:00:00.000Z') }];
      if (source.includes('SELECT DISTINCT')) return [];
      if (source.includes('SELECT max(captured_at)')) return [];
      throw new Error(`unexpected query: ${source}`);
    }) as unknown as TaggedSql;
    try {
      expect(await loadRegimeCapacityCached(sql, { cachePath })).toEqual(capacityFromSessions([cached]));
      expect(calls.some((source) => source.includes('JOIN unnest'))).toBe(false);
    } finally {
      await rm(directory, { recursive: true, force: true });
    }
  });

  test('reclassifies a dirty session and replaces its cached classification', async () => {
    const directory = await tempDirectory();
    const cachePath = join(directory, 'capacity.json');
    await writeFile(cachePath, JSON.stringify({
      version: REGIME_CAPACITY_CACHE_VERSION,
      watermark: '2026-08-02T00:00:00.000Z',
      windowDays: 90,
      scope: null,
      sessions: [{ instrumentId: 'ES.v.0', sessionDate: '2026-08-01', regime: 'low_vol', bars: 120, std: 0, netMoveFrac: 0 }],
    }));
    const sql = (async (strings: TemplateStringsArray) => {
      const source = strings.join('?');
      if (source.includes('SELECT now()')) return [{ now: new Date('2026-08-03T00:00:00.000Z') }];
      if (source.includes('SELECT DISTINCT')) return [{ instrument_id: 'ES.v.0', session_date: '2026-08-01' }];
      if (source.includes('JOIN unnest')) return [session('ES.v.0', '2026-08-01', Array.from({ length: 120 }, (_, index) => 100 + index * 0.1 + (index % 2) * 0.05))];
      if (source.includes('SELECT max(captured_at)')) return [];
      throw new Error(`unexpected query: ${source}`);
    }) as unknown as TaggedSql;
    try {
      expect((await loadRegimeCapacityCached(sql, { cachePath })).get('ES.v.0')).toEqual({
        sessions: 1, distinctRegimes: 1, buckets: { trend: 1 }, minorityShare: 0,
      });
    } finally {
      await rm(directory, { recursive: true, force: true });
    }
  });

  test('removes a dirty session that no longer clears the complete-session gate', async () => {
    const directory = await tempDirectory();
    const cachePath = join(directory, 'capacity.json');
    await writeFile(cachePath, JSON.stringify({
      version: REGIME_CAPACITY_CACHE_VERSION,
      watermark: '2026-08-02T00:00:00.000Z',
      windowDays: 90,
      scope: null,
      sessions: [{ instrumentId: 'ES.v.0', sessionDate: '2026-08-01', regime: 'low_vol', bars: 120, std: 0, netMoveFrac: 0 }],
    }));
    const sql = (async (strings: TemplateStringsArray) => {
      const source = strings.join('?');
      if (source.includes('SELECT now()')) return [{ now: new Date('2026-08-03T00:00:00.000Z') }];
      if (source.includes('SELECT DISTINCT')) return [{ instrument_id: 'ES.v.0', session_date: '2026-08-01' }];
      if (source.includes('JOIN unnest')) return [];
      if (source.includes('SELECT max(captured_at)')) return [];
      throw new Error(`unexpected query: ${source}`);
    }) as unknown as TaggedSql;
    try {
      expect(await loadRegimeCapacityCached(sql, { cachePath })).toEqual(new Map());
    } finally {
      await rm(directory, { recursive: true, force: true });
    }
  });

  test('prunes sessions before the window without pruning future sessions', async () => {
    const directory = await tempDirectory();
    const cachePath = join(directory, 'capacity.json');
    const future = { instrumentId: 'NQ.v.0', sessionDate: '2026-08-10', regime: 'trend' as const, bars: 120, std: 0.001, netMoveFrac: 0.01 };
    await writeFile(cachePath, JSON.stringify({
      version: REGIME_CAPACITY_CACHE_VERSION,
      watermark: '2026-08-02T00:00:00.000Z',
      windowDays: 10,
      scope: null,
      sessions: [
        { instrumentId: 'ES.v.0', sessionDate: '2026-07-01', regime: 'low_vol', bars: 120, std: 0, netMoveFrac: 0 },
        future,
      ],
    }));
    const sql = (async (strings: TemplateStringsArray) => {
      const source = strings.join('?');
      if (source.includes('SELECT now()')) return [{ now: new Date('2026-08-03T00:00:00.000Z') }];
      if (source.includes('SELECT DISTINCT')) return [];
      if (source.includes('SELECT max(captured_at)')) return [];
      throw new Error(`unexpected query: ${source}`);
    }) as unknown as TaggedSql;
    try {
      expect(await loadRegimeCapacityCached(sql, { cachePath, windowDays: 10 })).toEqual(capacityFromSessions([future]));
    } finally {
      await rm(directory, { recursive: true, force: true });
    }
  });

  test('discards a stale version and fingerprints classification thresholds', async () => {
    const directory = await tempDirectory();
    const cachePath = join(directory, 'capacity.json');
    await writeFile(cachePath, JSON.stringify({ version: 'stale', watermark: '2026-08-02T00:00:00.000Z', windowDays: 90, scope: null, sessions: [] }));
    const warnings: string[] = [];
    const calls: string[] = [];
    const sql = (async (strings: TemplateStringsArray) => {
      const source = strings.join('?');
      calls.push(source);
      if (source.includes('SELECT now()')) return [{ now: new Date('2026-08-03T00:00:00.000Z') }];
      return [session('ES.v.0', '2026-08-01')];
    }) as unknown as TaggedSql;
    try {
      await loadRegimeCapacityCached(sql, { cachePath, onCacheWarning: (warning) => warnings.push(warning) });
      expect(calls.some((source) => source.includes('array_agg'))).toBe(true);
      expect(warnings.some((warning) => warning.includes('stale cache version'))).toBe(true);
      expect(REGIME_CAPACITY_CACHE_VERSION).toContain(String(REGIME_HIGH_VOL_RET_STD));
      expect(REGIME_CAPACITY_CACHE_VERSION).toContain(String(REGIME_LOW_VOL_RET_STD));
      expect(REGIME_CAPACITY_CACHE_VERSION).toContain(String(REGIME_TREND_NET_MOVE_FRAC));
      expect(REGIME_CAPACITY_CACHE_VERSION).toContain(String(REGIME_LOW_VOL_PCTL));
      expect(REGIME_CAPACITY_CACHE_VERSION).toContain(String(REGIME_HIGH_VOL_PCTL));
      expect(REGIME_CAPACITY_CACHE_VERSION).toContain(String(REGIME_BASELINE_MIN_SESSIONS));
      expect(REGIME_CAPACITY_CACHE_VERSION).toContain(String(REGIME_CAPACITY_MIN_BARS_PER_SESSION));
    } finally {
      await rm(directory, { recursive: true, force: true });
    }
  });

  test('warns and fully recomputes for corrupt cache data', async () => {
    const directory = await tempDirectory();
    const cachePath = join(directory, 'capacity.json');
    await writeFile(cachePath, '{not json');
    const warnings: string[] = [];
    const sql = (async (strings: TemplateStringsArray) => {
      const source = strings.join('?');
      if (source.includes('SELECT now()')) return [{ now: new Date('2026-08-03T00:00:00.000Z') }];
      return [session('ES.v.0', '2026-08-01')];
    }) as unknown as TaggedSql;
    try {
      expect((await loadRegimeCapacityCached(sql, { cachePath, onCacheWarning: (warning) => warnings.push(warning) })).get('ES.v.0')?.sessions).toBe(1);
      expect(warnings.some((warning) => warning.includes('unable to parse cache'))).toBe(true);
    } finally {
      await rm(directory, { recursive: true, force: true });
    }
  });

  test.each([
    ['missing measures', { std: undefined, netMoveFrac: undefined }],
    ['non-finite std', { std: 1e999, netMoveFrac: 0 }],
  ])('rejects cached sessions with %s and fully recomputes', async (_name, measures) => {
    const directory = await tempDirectory(); const cachePath = join(directory, 'capacity.json'); const warnings: string[] = [];
    const cached = { instrumentId: 'ES.v.0', sessionDate: '2026-08-01', regime: 'low_vol', bars: 120, ...measures };
    const cache = { version: REGIME_CAPACITY_CACHE_VERSION, watermark: '2026-08-02T00:00:00.000Z', windowDays: 90, scope: null, sessions: [cached] };
    await writeFile(cachePath, _name === 'non-finite std'
      ? JSON.stringify(cache).replace('"std":null', '"std":1e999')
      : JSON.stringify(cache));
    const sql = (async (strings: TemplateStringsArray) => strings.join('?').includes('SELECT now()')
      ? [{ now: new Date('2026-08-03T00:00:00.000Z') }] : [session('ES.v.0', '2026-08-01')]) as unknown as TaggedSql;
    try {
      expect((await loadRegimeCapacityCached(sql, { cachePath, onCacheWarning: (warning) => warnings.push(warning) })).get('ES.v.0')?.sessions).toBe(1);
      expect(warnings.some((warning) => warning.includes('invalid cache shape'))).toBe(true);
    } finally { await rm(directory, { recursive: true, force: true }); }
  });

  test('warns on cache writes that cannot succeed but returns recomputed capacity', async () => {
    const directory = await tempDirectory();
    const blocker = join(directory, 'not-a-directory');
    await writeFile(blocker, 'blocker');
    const warnings: string[] = [];
    const sql = (async (strings: TemplateStringsArray) => {
      const source = strings.join('?');
      if (source.includes('SELECT now()')) return [{ now: new Date('2026-08-03T00:00:00.000Z') }];
      return [session('ES.v.0', '2026-08-01')];
    }) as unknown as TaggedSql;
    try {
      expect((await loadRegimeCapacityCached(sql, {
        cachePath: join(blocker, 'capacity.json'),
        onCacheWarning: (warning) => warnings.push(warning),
      })).get('ES.v.0')?.sessions).toBe(1);
      expect(warnings.some((warning) => warning.includes('unable to write cache'))).toBe(true);
    } finally {
      await rm(directory, { recursive: true, force: true });
    }
  });

  test('scope miss fully recomputes without a cache warning', async () => {
    const directory = await tempDirectory();
    const cachePath = join(directory, 'capacity.json');
    await writeFile(cachePath, JSON.stringify({
      version: REGIME_CAPACITY_CACHE_VERSION, watermark: '2026-08-02T00:00:00.000Z', windowDays: 90, scope: ['ES.v.0'],
      sessions: [ { instrumentId: 'ES.v.0', sessionDate: '2026-08-01', regime: 'low_vol', bars: 120, std: 0, netMoveFrac: 0 } ],
    }));
    const warnings: string[] = [];
    const calls: string[] = [];
    const sql = (async (strings: TemplateStringsArray) => {
      const source = strings.join('?'); calls.push(source);
      if (source.includes('SELECT now()')) return [{ now: new Date('2026-08-03T00:00:00.000Z') }];
      return [session('ES.v.0', '2026-08-01'), session('CL.v.0', '2026-08-01')];
    }) as unknown as TaggedSql;
    try {
      expect((await loadRegimeCapacityCached(sql, { cachePath, instrumentIds: ['ES.v.0', 'CL.v.0'], onCacheWarning: (warning) => warnings.push(warning) })).has('CL.v.0')).toBe(true);
      expect(calls.some((source) => source.includes('array_agg'))).toBe(true);
      expect(warnings).toEqual([]);
    } finally { await rm(directory, { recursive: true, force: true }); }
  });

  test('a covering restricted scope serves a subset from cache', async () => {
    const directory = await tempDirectory(); const cachePath = join(directory, 'capacity.json');
    const sessions = [
      { instrumentId: 'ES.v.0', sessionDate: '2026-08-01', regime: 'low_vol' as const, bars: 120, std: 0, netMoveFrac: 0 },
      { instrumentId: 'CL.v.0', sessionDate: '2026-08-01', regime: 'trend' as const, bars: 120, std: 0.001, netMoveFrac: 0.01 },
    ];
    await writeFile(cachePath, JSON.stringify({ version: REGIME_CAPACITY_CACHE_VERSION, watermark: '2026-08-02T00:00:00.000Z', windowDays: 90, scope: ['CL.v.0', 'ES.v.0'], sessions }));
    const calls: string[] = [];
    const sql = (async (strings: TemplateStringsArray) => { const source = strings.join('?'); calls.push(source); return source.includes('SELECT now()') ? [{ now: new Date('2026-08-03T00:00:00.000Z') }] : []; }) as unknown as TaggedSql;
    try {
      expect(await loadRegimeCapacityCached(sql, { cachePath, instrumentIds: ['ES.v.0'] })).toEqual(capacityFromSessions([sessions[0]]));
      expect(calls.some((source) => source.includes('array_agg'))).toBe(false);
    } finally { await rm(directory, { recursive: true, force: true }); }
  });

  test('an unrestricted cache serves a restricted request', async () => {
    const directory = await tempDirectory(); const cachePath = join(directory, 'capacity.json');
    const cached = { instrumentId: 'ES.v.0', sessionDate: '2026-08-01', regime: 'low_vol' as const, bars: 120, std: 0, netMoveFrac: 0 };
    await writeFile(cachePath, JSON.stringify({ version: REGIME_CAPACITY_CACHE_VERSION, watermark: '2026-08-02T00:00:00.000Z', windowDays: 90, scope: null, sessions: [cached] }));
    const calls: string[] = [];
    const sql = (async (strings: TemplateStringsArray) => { const source = strings.join('?'); calls.push(source); return source.includes('SELECT now()') ? [{ now: new Date('2026-08-03T00:00:00.000Z') }] : []; }) as unknown as TaggedSql;
    try {
      expect(await loadRegimeCapacityCached(sql, { cachePath, instrumentIds: ['ES.v.0'] })).toEqual(capacityFromSessions([cached]));
      expect(calls.some((source) => source.includes('array_agg'))).toBe(false);
    } finally { await rm(directory, { recursive: true, force: true }); }
  });

  test('window mismatch fully recomputes without a cache warning', async () => {
    const directory = await tempDirectory(); const cachePath = join(directory, 'capacity.json'); const warnings: string[] = []; const calls: string[] = [];
    await writeFile(cachePath, JSON.stringify({ version: REGIME_CAPACITY_CACHE_VERSION, watermark: '2026-08-02T00:00:00.000Z', windowDays: 90, scope: null, sessions: [] }));
    const sql = (async (strings: TemplateStringsArray) => { const source = strings.join('?'); calls.push(source); return source.includes('SELECT now()') ? [{ now: new Date('2026-08-03T00:00:00.000Z') }] : [session('ES.v.0', '2026-08-01')]; }) as unknown as TaggedSql;
    try {
      await loadRegimeCapacityCached(sql, { cachePath, windowDays: 180, onCacheWarning: (warning) => warnings.push(warning) });
      expect(calls.some((source) => source.includes('array_agg'))).toBe(true); expect(warnings).toEqual([]);
    } finally { await rm(directory, { recursive: true, force: true }); }
  });

  test('writes windowDays and normalized scope, while old cache shapes recompute', async () => {
    const directory = await tempDirectory(); const cachePath = join(directory, 'capacity.json'); const warnings: string[] = []; const calls: string[] = [];
    await writeFile(cachePath, JSON.stringify({ version: REGIME_CAPACITY_CACHE_VERSION, watermark: '2026-08-02T00:00:00.000Z', sessions: [] }));
    const sql = (async (strings: TemplateStringsArray) => { const source = strings.join('?'); calls.push(source); return source.includes('SELECT now()') ? [{ now: new Date('2026-08-03T00:00:00.000Z') }] : [session('ES.v.0', '2026-08-01')]; }) as unknown as TaggedSql;
    try {
      await loadRegimeCapacityCached(sql, { cachePath, windowDays: 30, instrumentIds: ['ES.v.0', 'CL.v.0', 'ES.v.0'], onCacheWarning: (warning) => warnings.push(warning) });
      expect(calls.some((source) => source.includes('array_agg'))).toBe(true);
      expect(warnings.some((warning) => warning.includes('invalid cache shape'))).toBe(true);
      expect(JSON.parse(await Bun.file(cachePath).text())).toMatchObject({ windowDays: 30, scope: ['CL.v.0', 'ES.v.0'] });
    } finally { await rm(directory, { recursive: true, force: true }); }
  });
});

describe('loadRegimeCapacity — complete-session evidence', () => {
  test('excludes a sub-120-bar preload stub from every capacity bucket', async () => {
    const rows = [
      { instrument_id: 'ES.v.0', closes: Array.from({ length: REGIME_CAPACITY_MIN_BARS_PER_SESSION - 1 }, () => 100) },
      { instrument_id: 'ES.v.0', closes: Array.from({ length: REGIME_CAPACITY_MIN_BARS_PER_SESSION }, () => 100) },
    ];
    // The loader performs one tagged SQL call; this fixture returns the two grouped sessions.
    const sql = (async () => rows) as unknown as Parameters<typeof loadRegimeCapacity>[0];
    const capacity = await loadRegimeCapacity(sql);
    expect(capacity.get('ES.v.0')).toEqual({
      sessions: 1,
      distinctRegimes: 1,
      buckets: { low_vol: 1 },
      minorityShare: 0,
    });
  });
});

describe('isRegimeReachable', () => {
  test('requires both regime count and a meaningful minority share', () => {
    const balanced: RegimeCapacity = {
      sessions: 20,
      distinctRegimes: 2,
      buckets: { low_vol: 15, trend: 5 },
      minorityShare: 0.25,
    };
    const rareTail: RegimeCapacity = { ...balanced, buckets: { low_vol: 19, trend: 1 }, minorityShare: 0.05 };
    expect(isRegimeReachable(balanced, 2, 0.1)).toBe(true);
    expect(isRegimeReachable(rareTail, 2, 0.1)).toBe(false);
  });
});

describe('regimeCapacityVerdict — bootstrap-safe capacity evidence', () => {
  const dead: RegimeCapacity = {
    sessions: REGIME_CAPACITY_MIN_SESSIONS,
    distinctRegimes: 1,
    buckets: { low_vol: REGIME_CAPACITY_MIN_SESSIONS },
    minorityShare: 0,
  };

  test('marks absent capacity unmeasured instead of capped', () => {
    expect(regimeCapacityVerdict(undefined, 2, 0.05)).toBe('unmeasured');
  });

  test('marks an under-sampled one-bucket instrument unmeasured', () => {
    expect(regimeCapacityVerdict({ ...dead, sessions: REGIME_CAPACITY_MIN_SESSIONS - 1, buckets: { low_vol: REGIME_CAPACITY_MIN_SESSIONS - 1 } }, 2, 0.05)).toBe('unmeasured');
  });

  test('caps only a well-sampled instrument that fails capacity', () => {
    expect(regimeCapacityVerdict(dead, 2, 0.05)).toBe('capped');
  });

  test('keys timestamptz sessions in UTC rather than the connection TimeZone', async () => {
    const source = await Bun.file(new URL('../regime_capacity.ts', import.meta.url)).text();
    expect(source).toContain("(bar_start_utc AT TIME ZONE 'UTC')::date");
  });

  test('projects every session key as unambiguous UTC text and rejects Date values', async () => {
    const source = await Bun.file(new URL('../regime_capacity.ts', import.meta.url)).text();
    expect(source.match(/to_char\([^\n]*::date, 'YYYY-MM-DD'\) AS session_date/g)?.length).toBe(7);
    const directory = await tempDirectory();
    const cachePath = join(directory, 'capacity.json');
    const sql = (async (strings: TemplateStringsArray) => strings.join('?').includes('SELECT now()')
      ? [{ now: new Date('2026-08-03T00:00:00.000Z') }]
      : [session('ES.v.0', new Date('2026-08-01T00:00:00.000Z') as unknown as string)]) as unknown as TaggedSql;
    try {
      await expect(loadRegimeCapacityCached(sql, { cachePath })).rejects.toThrow('invalid live_bars session_date response');
    } finally { await rm(directory, { recursive: true, force: true }); }
  });
});
