/*
 * Regime-capacity measurement for archetype bench allocation.
 *
 * This reads only live_bars. It never changes a seat or trading table.
 */
import { mkdir, readFile, rename, writeFile } from 'node:fs/promises';
import { homedir } from 'node:os';
import { dirname } from 'node:path';
import type postgresType from 'postgres';

export const REGIME_HIGH_VOL_RET_STD = 0.0015;
export const REGIME_LOW_VOL_RET_STD = 0.0004;
export const REGIME_TREND_NET_MOVE_FRAC = 0.005;
// #1450 — never declare an instrument regime-capped from a handful of executor
// sessions; unmeasured instruments need a seat before the executor can collect bars.
export const REGIME_CAPACITY_MIN_SESSIONS = 20;
// A full RTH session has roughly 390 one-minute bars and a Globex day has many more.
// 120 bars excludes executor-startup/reconnect preload stubs without discarding a
// short but genuinely observed trading session from capacity evidence.
export const REGIME_CAPACITY_MIN_BARS_PER_SESSION = 120;
// Keep a small overlap for rows whose transaction was in flight when the prior run
// read its DB clock. Without it, a concurrently committed bar could be skipped forever.
export const REGIME_CAPACITY_WATERMARK_LAG_MS = 15 * 60 * 1000;
const REGIME_CAPACITY_CACHE_SCHEMA_VERSION = 1;
export const REGIME_CAPACITY_CACHE_VERSION = [
  REGIME_CAPACITY_CACHE_SCHEMA_VERSION,
  REGIME_HIGH_VOL_RET_STD,
  REGIME_LOW_VOL_RET_STD,
  REGIME_TREND_NET_MOVE_FRAC,
  REGIME_CAPACITY_MIN_BARS_PER_SESSION,
].join(':');

export type SessionRegime = 'high_vol' | 'low_vol' | 'trend' | 'chop';
export type RegimeVerdict = 'reachable' | 'capped' | 'unmeasured';

export interface RegimeCapacity {
  sessions: number;
  distinctRegimes: number;
  buckets: Record<string, number>;
  /** Share of sessions outside the modal regime bucket. */
  minorityShare: number;
}

export interface RegimeCapacityOptions {
  windowDays?: number;
  /** Restrict the live_bars scan to caller-needed instruments; omit for CLI-wide scans. */
  instrumentIds?: readonly string[];
}

export interface ClassifiedSession {
  instrumentId: string;
  sessionDate: string;
  regime: SessionRegime;
  bars: number;
}

export interface RegimeCapacityCacheOptions extends RegimeCapacityOptions {
  /** Absolute cache-file path. Undefined uses the default path; empty disables caching. */
  cachePath?: string;
  /** Reports non-fatal cache errors. */
  onCacheWarning?: (message: string) => void;
}

interface RegimeCapacityCacheFile {
  version: string;
  watermark: string;
  windowDays: number;
  /** Sorted instrument ids the cache was built from, or null when built unrestricted. */
  scope: string[] | null;
  sessions: ClassifiedSession[];
}

type Sql = ReturnType<typeof postgresType>;

type SessionRow = { instrument_id: unknown; session_date: unknown; closes: unknown };
type DirtySessionRow = { instrument_id: unknown; session_date: unknown };

/**
 * Faithful port of scripts/execution_verify.py::classify_session_regime.
 * Keep the thresholds above aligned with that Python source of truth so classifier
 * drift is visible during review.
 */
export function classifySessionRegime(closes: number[]): SessionRegime {
  if (closes.length < 2) return 'low_vol';

  const usableCloses = closes.filter((close) => Number.isFinite(close));
  if (usableCloses.length < 2) return 'low_vol';

  const returns: number[] = [];
  for (let index = 1; index < usableCloses.length; index += 1) {
    const previous = usableCloses[index - 1];
    if (previous !== 0) {
      returns.push((usableCloses[index] - previous) / previous);
    }
  }
  if (returns.length === 0) return 'low_vol';

  const mean = returns.reduce((sum, value) => sum + value, 0) / returns.length;
  // Python uses / len(rets), i.e. population rather than sample variance.
  const variance = returns.reduce((sum, value) => sum + (value - mean) ** 2, 0) / returns.length;
  const std = Math.sqrt(variance);
  const netMoveFraction = usableCloses[0] === 0
    ? 0
    : Math.abs(usableCloses[usableCloses.length - 1] - usableCloses[0]) / usableCloses[0];

  if (std >= REGIME_HIGH_VOL_RET_STD) return 'high_vol';
  if (std <= REGIME_LOW_VOL_RET_STD) return 'low_vol';
  if (netMoveFraction >= REGIME_TREND_NET_MOVE_FRAC) return 'trend';
  return 'chop';
}

function validatedWindowDays(windowDays: number | undefined): number {
  const value = windowDays ?? 90;
  if (!Number.isSafeInteger(value) || value < 1) {
    throw new Error(`regime_capacity: windowDays must be a positive integer (got ${String(value)})`);
  }
  return value;
}

function normalizedInstrumentIds(instrumentIds: readonly string[] | undefined): string[] | undefined {
  return instrumentIds === undefined ? undefined : [...new Set(instrumentIds)].sort();
}

function validateSessionRow(
  row: SessionRow,
  requireSessionDate: boolean,
): { instrumentId: string; sessionDate: string; closes: Array<number | null> } {
  if (typeof row.instrument_id !== 'string' || row.instrument_id.length === 0) {
    throw new Error('regime_capacity: invalid live_bars instrument_id response');
  }
  if (requireSessionDate && (typeof row.session_date !== 'string' || row.session_date.length === 0)) {
    throw new Error(`regime_capacity: invalid live_bars session_date response for ${row.instrument_id}`);
  }
  if (!Array.isArray(row.closes) || row.closes.some((close) => close !== null && typeof close !== 'number')) {
    throw new Error(`regime_capacity: invalid live_bars closes response for ${row.instrument_id}`);
  }
  return { instrumentId: row.instrument_id, sessionDate: requireSessionDate ? row.session_date as string : '', closes: row.closes };
}

export function classifyCapacitySessions(rows: Iterable<SessionRow>, requireSessionDate: boolean): ClassifiedSession[] {
  const sessions: ClassifiedSession[] = [];
  for (const row of rows) {
    const { instrumentId, sessionDate, closes: rawCloses } = validateSessionRow(row, requireSessionDate);
    // count(*) below counts raw rows, exactly as this historical length gate did,
    // including NULL closes. Keep the invariant explicit when callers use fake rows.
    if (rawCloses.length < REGIME_CAPACITY_MIN_BARS_PER_SESSION) continue;
    const closes = rawCloses.filter((close): close is number => typeof close === 'number');
    sessions.push({
      instrumentId,
      sessionDate,
      regime: classifySessionRegime(closes),
      bars: rawCloses.length,
    });
  }
  return sessions;
}

/** Reduce classified, complete sessions into the allocator's original capacity shape. */
export function capacityFromSessions(sessions: Iterable<ClassifiedSession>): Map<string, RegimeCapacity> {
  const bucketCounts = new Map<string, Record<string, number>>();
  for (const session of sessions) {
    const buckets = bucketCounts.get(session.instrumentId) ?? {};
    buckets[session.regime] = (buckets[session.regime] ?? 0) + 1;
    bucketCounts.set(session.instrumentId, buckets);
  }
  const capacity = new Map<string, RegimeCapacity>();
  for (const [instrumentId, buckets] of bucketCounts) {
    const sessionsCount = Object.values(buckets).reduce((sum, count) => sum + count, 0);
    const modalCount = Math.max(...Object.values(buckets));
    capacity.set(instrumentId, {
      sessions: sessionsCount,
      distinctRegimes: Object.keys(buckets).length,
      buckets,
      minorityShare: sessionsCount === 0 ? 0 : (sessionsCount - modalCount) / sessionsCount,
    });
  }
  return capacity;
}

async function loadSessionRows(
  sql: Sql,
  windowStart: Date,
  instrumentIds: readonly string[] | undefined,
): Promise<SessionRow[]> {
  if (instrumentIds !== undefined && instrumentIds.length === 0) return [];
  if (instrumentIds !== undefined) {
    return sql<SessionRow[]>`
      SELECT instrument_id,
             to_char((bar_start_utc AT TIME ZONE 'UTC')::date, 'YYYY-MM-DD') AS session_date,
             array_agg(close ORDER BY bar_start_utc) AS closes
        FROM live_bars
       WHERE timeframe = '1m'
         AND bar_start_utc >= ${windowStart}
         AND instrument_id = ANY(${[...instrumentIds]}::text[])
       -- live_bars.bar_start_utc is timestamptz; pin the session key to UTC so a
       -- connection TimeZone cannot disagree with execution_verify.py (#1441 pattern).
       GROUP BY instrument_id, (bar_start_utc AT TIME ZONE 'UTC')::date
       HAVING count(*) >= ${REGIME_CAPACITY_MIN_BARS_PER_SESSION}
       ORDER BY instrument_id, min((bar_start_utc AT TIME ZONE 'UTC')::date)
    `;
  }
  return sql<SessionRow[]>`
    SELECT instrument_id,
           to_char((bar_start_utc AT TIME ZONE 'UTC')::date, 'YYYY-MM-DD') AS session_date,
           array_agg(close ORDER BY bar_start_utc) AS closes
      FROM live_bars
     WHERE timeframe = '1m'
       AND bar_start_utc >= ${windowStart}
     -- live_bars.bar_start_utc is timestamptz; pin the session key to UTC so a
     -- connection TimeZone cannot disagree with execution_verify.py (#1441 pattern).
     GROUP BY instrument_id, (bar_start_utc AT TIME ZONE 'UTC')::date
     HAVING count(*) >= ${REGIME_CAPACITY_MIN_BARS_PER_SESSION}
     ORDER BY instrument_id, min((bar_start_utc AT TIME ZONE 'UTC')::date)
  `;
}

async function loadUncachedSessionRows(
  sql: Sql,
  windowDays: number,
  instrumentIds: readonly string[] | undefined,
): Promise<SessionRow[]> {
  if (instrumentIds !== undefined && instrumentIds.length === 0) return [];
  if (instrumentIds !== undefined) {
    return sql<SessionRow[]>`
      SELECT instrument_id,
             to_char((bar_start_utc AT TIME ZONE 'UTC')::date, 'YYYY-MM-DD') AS session_date,
             array_agg(close ORDER BY bar_start_utc) AS closes
        FROM live_bars
       WHERE timeframe = '1m'
         AND bar_start_utc >= now() - (${windowDays} * INTERVAL '1 day')
         AND instrument_id = ANY(${[...instrumentIds]}::text[])
       -- live_bars.bar_start_utc is timestamptz; pin the session key to UTC so a
       -- connection TimeZone cannot disagree with execution_verify.py (#1441 pattern).
       GROUP BY instrument_id, (bar_start_utc AT TIME ZONE 'UTC')::date
       HAVING count(*) >= ${REGIME_CAPACITY_MIN_BARS_PER_SESSION}
       ORDER BY instrument_id, min((bar_start_utc AT TIME ZONE 'UTC')::date)
    `;
  }
  return sql<SessionRow[]>`
    SELECT instrument_id,
           to_char((bar_start_utc AT TIME ZONE 'UTC')::date, 'YYYY-MM-DD') AS session_date,
           array_agg(close ORDER BY bar_start_utc) AS closes
      FROM live_bars
     WHERE timeframe = '1m'
       AND bar_start_utc >= now() - (${windowDays} * INTERVAL '1 day')
     -- live_bars.bar_start_utc is timestamptz; pin the session key to UTC so a
     -- connection TimeZone cannot disagree with execution_verify.py (#1441 pattern).
     GROUP BY instrument_id, (bar_start_utc AT TIME ZONE 'UTC')::date
     HAVING count(*) >= ${REGIME_CAPACITY_MIN_BARS_PER_SESSION}
     ORDER BY instrument_id, min((bar_start_utc AT TIME ZONE 'UTC')::date)
  `;
}

/**
 * Load all 1m sessions in one round trip, then classify the ordered close arrays in
 * TypeScript so this module shares the exact execution verifier decision order.
 */
export async function loadRegimeCapacity(
  sql: Sql,
  opts: RegimeCapacityOptions = {},
): Promise<Map<string, RegimeCapacity>> {
  const windowDays = validatedWindowDays(opts.windowDays);
  const instrumentIds = normalizedInstrumentIds(opts.instrumentIds);
  if (instrumentIds?.length === 0) return new Map<string, RegimeCapacity>();
  // The uncached CLI path intentionally uses a live server-side clock.
  const rows = await loadUncachedSessionRows(sql, windowDays, instrumentIds);
  // The uncached caller only needs aggregated capacity, not cacheable session keys.
  return capacityFromSessions(classifyCapacitySessions(rows, false));
}

function defaultCachePath(): string {
  return `${process.env.XDG_CACHE_HOME ?? `${homedir()}/.cache`}/ralph/regime_capacity.json`;
}

function cacheWarning(opts: RegimeCapacityCacheOptions, message: string): void {
  (opts.onCacheWarning ?? ((warning: string) => process.stderr.write(`${warning}\n`)))(message);
}

function hasErrorCode(error: unknown, code: string): boolean {
  return typeof error === 'object' && error !== null && 'code' in error && error.code === code;
}

function isSessionRegime(value: unknown): value is SessionRegime {
  return value === 'high_vol' || value === 'low_vol' || value === 'trend' || value === 'chop';
}

function cacheFileFromUnknown(value: unknown): RegimeCapacityCacheFile | undefined {
  if (typeof value !== 'object' || value === null || Array.isArray(value)) return undefined;
  const candidate = value as { version?: unknown; watermark?: unknown; windowDays?: unknown; scope?: unknown; sessions?: unknown };
  if (
    typeof candidate.version !== 'string' || typeof candidate.watermark !== 'string'
    || !Number.isSafeInteger(candidate.windowDays) || candidate.windowDays < 1
    || !(candidate.scope === null || (Array.isArray(candidate.scope) && candidate.scope.every((id) => typeof id === 'string' && id.length > 0)))
    || !Array.isArray(candidate.sessions)
  ) {
    return undefined;
  }
  if (Number.isNaN(new Date(candidate.watermark).getTime())) return undefined;
  const sessions: ClassifiedSession[] = [];
  for (const session of candidate.sessions) {
    if (typeof session !== 'object' || session === null || Array.isArray(session)) return undefined;
    const value = session as { instrumentId?: unknown; sessionDate?: unknown; regime?: unknown; bars?: unknown };
    if (
      typeof value.instrumentId !== 'string' || value.instrumentId.length === 0
      || typeof value.sessionDate !== 'string' || value.sessionDate.length === 0
      || !isSessionRegime(value.regime)
      || typeof value.bars !== 'number' || !Number.isSafeInteger(value.bars)
      || value.bars < REGIME_CAPACITY_MIN_BARS_PER_SESSION
    ) return undefined;
    sessions.push({ instrumentId: value.instrumentId, sessionDate: value.sessionDate, regime: value.regime, bars: value.bars });
  }
  return { version: candidate.version, watermark: candidate.watermark, windowDays: candidate.windowDays, scope: candidate.scope, sessions };
}

async function readCacheFile(path: string, opts: RegimeCapacityCacheOptions): Promise<RegimeCapacityCacheFile | undefined> {
  let text: string;
  try {
    text = await readFile(path, 'utf8');
  } catch (error) {
    if (!hasErrorCode(error, 'ENOENT')) cacheWarning(opts, `regime_capacity: unable to read cache ${path}: ${String(error)}`);
    return undefined;
  }
  try {
    const cache = cacheFileFromUnknown(JSON.parse(text));
    if (cache === undefined) {
      cacheWarning(opts, `regime_capacity: invalid cache shape at ${path}; recomputing`);
      return undefined;
    }
    if (cache.version !== REGIME_CAPACITY_CACHE_VERSION) {
      cacheWarning(opts, `regime_capacity: stale cache version at ${path}; recomputing`);
      return undefined;
    }
    return cache;
  } catch (error) {
    cacheWarning(opts, `regime_capacity: unable to parse cache ${path}: ${String(error)}`);
    return undefined;
  }
}

async function loadDirtySessions(
  sql: Sql,
  watermark: Date,
  watermarkCeiling: Date,
  windowStart: Date,
  instrumentIds: readonly string[] | undefined,
): Promise<Array<{ instrumentId: string; sessionDate: string }>> {
  if (instrumentIds !== undefined && instrumentIds.length === 0) return [];
  const rows = instrumentIds === undefined
    ? await sql<DirtySessionRow[]>`
        SELECT DISTINCT instrument_id, to_char((bar_start_utc AT TIME ZONE 'UTC')::date, 'YYYY-MM-DD') AS session_date
          FROM live_bars
         WHERE timeframe = '1m'
           AND captured_at > ${watermark}
           AND captured_at <= ${watermarkCeiling}
           AND bar_start_utc >= ${windowStart}
      `
    : await sql<DirtySessionRow[]>`
        SELECT DISTINCT instrument_id, to_char((bar_start_utc AT TIME ZONE 'UTC')::date, 'YYYY-MM-DD') AS session_date
          FROM live_bars
         WHERE timeframe = '1m'
           AND captured_at > ${watermark}
           AND captured_at <= ${watermarkCeiling}
           AND bar_start_utc >= ${windowStart}
           AND instrument_id = ANY(${[...instrumentIds]}::text[])
      `;
  return rows.map((row) => {
    if (typeof row.instrument_id !== 'string' || row.instrument_id.length === 0 || typeof row.session_date !== 'string' || row.session_date.length === 0) {
      throw new Error('regime_capacity: invalid dirty-session response');
    }
    return { instrumentId: row.instrument_id, sessionDate: row.session_date };
  });
}

async function loadDirtySessionRows(
  sql: Sql,
  dirtySessions: readonly { instrumentId: string; sessionDate: string }[],
  windowStart: Date,
): Promise<SessionRow[]> {
  if (dirtySessions.length === 0) return [];
  const instrumentIds = dirtySessions.map((session) => session.instrumentId);
  const sessionDates = dirtySessions.map((session) => session.sessionDate);
  return sql<SessionRow[]>`
    SELECT bars.instrument_id,
           to_char((bars.bar_start_utc AT TIME ZONE 'UTC')::date, 'YYYY-MM-DD') AS session_date,
           array_agg(bars.close ORDER BY bars.bar_start_utc) AS closes
      FROM live_bars bars
      JOIN unnest(${instrumentIds}::text[], ${sessionDates}::date[]) AS dirty(instrument_id, session_date)
        ON dirty.instrument_id = bars.instrument_id
       AND dirty.session_date = (bars.bar_start_utc AT TIME ZONE 'UTC')::date
     WHERE bars.timeframe = '1m'
       AND bars.bar_start_utc >= ${windowStart}
     GROUP BY bars.instrument_id, (bars.bar_start_utc AT TIME ZONE 'UTC')::date
     HAVING count(*) >= ${REGIME_CAPACITY_MIN_BARS_PER_SESSION}
     ORDER BY bars.instrument_id, min((bars.bar_start_utc AT TIME ZONE 'UTC')::date)
  `;
}

async function loadWatermark(
  sql: Sql,
  watermarkCeiling: Date,
  instrumentIds: readonly string[] | undefined,
): Promise<Date> {
  const rows = instrumentIds === undefined
    ? await sql<Array<{ watermark: unknown }>>`
        SELECT max(captured_at) AS watermark FROM live_bars WHERE captured_at <= ${watermarkCeiling}
      `
    : await sql<Array<{ watermark: unknown }>>`
        SELECT max(captured_at) AS watermark
          FROM live_bars
         WHERE captured_at <= ${watermarkCeiling}
           AND instrument_id = ANY(${[...instrumentIds]}::text[])
      `;
  const value = rows[0]?.watermark;
  const watermark = value instanceof Date ? value : new Date(typeof value === 'string' ? value : '');
  return Number.isNaN(watermark.getTime()) ? watermarkCeiling : watermark;
}

async function writeCacheFile(path: string, cache: RegimeCapacityCacheFile, opts: RegimeCapacityCacheOptions): Promise<void> {
  const temporaryPath = `${path}.tmp-${process.pid}`;
  try {
    await mkdir(dirname(path), { recursive: true });
    await writeFile(temporaryPath, `${JSON.stringify(cache)}\n`, 'utf8');
    await rename(temporaryPath, path);
  } catch (error) {
    cacheWarning(opts, `regime_capacity: unable to write cache ${path}: ${String(error)}`);
  }
}

/**
 * #1463 — completed UTC sessions are immutable. Reclassify only sessions with bars
 * captured since the prior watermark, preserving the TypeScript classifier as truth.
 */
export async function loadRegimeCapacityCached(
  sql: Sql,
  opts: RegimeCapacityCacheOptions = {},
): Promise<Map<string, RegimeCapacity>> {
  const configuredPath = opts.cachePath ?? process.env.REGIME_CAPACITY_CACHE_PATH ?? defaultCachePath();
  if (configuredPath === '') return loadRegimeCapacity(sql, opts);
  const instrumentIds = normalizedInstrumentIds(opts.instrumentIds);
  if (instrumentIds?.length === 0) return new Map<string, RegimeCapacity>();
  const windowDays = validatedWindowDays(opts.windowDays);
  const clockRows = await sql<Array<{ now: unknown }>>`SELECT now() AS now`;
  const dbNowValue = clockRows[0]?.now;
  const dbNow = dbNowValue instanceof Date ? dbNowValue : new Date(typeof dbNowValue === 'string' ? dbNowValue : '');
  if (Number.isNaN(dbNow.getTime())) throw new Error('regime_capacity: invalid database clock response');
  const windowStart = new Date(dbNow.getTime() - windowDays * 24 * 60 * 60 * 1000);
  const watermarkCeiling = new Date(dbNow.getTime() - REGIME_CAPACITY_WATERMARK_LAG_MS);
  const cache = await readCacheFile(configuredPath, opts);
  let sessions: ClassifiedSession[];
  // #1463: volumeByArchetype churn changes requested instruments between runs, so a
  // cache may only be incrementally reused when it fully covers this request and window.
  const cacheUsable = cache !== undefined
    && cache.windowDays === windowDays
    && (cache.scope === null || (instrumentIds !== undefined && instrumentIds.every((id) => cache.scope!.includes(id))));
  if (!cacheUsable) {
    sessions = classifyCapacitySessions(await loadSessionRows(sql, windowStart, instrumentIds), true);
  } else {
    // cacheUsable implies cache is defined.
    const dirtySessions = await loadDirtySessions(sql, new Date(cache.watermark), watermarkCeiling, windowStart, instrumentIds);
    const dirtyKeys = new Set(dirtySessions.map((session) => `${session.instrumentId}|${session.sessionDate}`));
    const updates = classifyCapacitySessions(await loadDirtySessionRows(sql, dirtySessions, windowStart), true);
    const merged = new Map<string, ClassifiedSession>();
    for (const session of cache.sessions) merged.set(`${session.instrumentId}|${session.sessionDate}`, session);
    for (const dirtyKey of dirtyKeys) merged.delete(dirtyKey);
    for (const session of updates) merged.set(`${session.instrumentId}|${session.sessionDate}`, session);
    sessions = [...merged.values()];
  }
  const windowStartDate = windowStart.toISOString().slice(0, 10);
  // YYYY-MM-DD strings sort chronologically, so this lexicographic prune is date-correct.
  sessions = sessions.filter((session) => session.sessionDate >= windowStartDate);
  const nextWatermark = await loadWatermark(sql, watermarkCeiling, instrumentIds);
  await writeCacheFile(configuredPath, {
    version: REGIME_CAPACITY_CACHE_VERSION,
    // Use the newest actually captured row, not the DB clock, so delayed ingestion
    // remains visible while the next dirty lookup stays index-selective.
    watermark: nextWatermark.toISOString(),
    windowDays,
    scope: instrumentIds === undefined ? null : instrumentIds,
    sessions,
  }, opts);
  const requested = instrumentIds === undefined ? sessions : sessions.filter((session) => instrumentIds.includes(session.instrumentId));
  return capacityFromSessions(requested);
}

/** Pure capacity predicate used by the bench allocator and unit tests. */
export function isRegimeReachable(
  capacity: RegimeCapacity,
  minRegimes: number,
  minMinorityShare: number,
): boolean {
  return capacity.distinctRegimes >= minRegimes && capacity.minorityShare >= minMinorityShare;
}

/**
 * #1450 — capacity is three-state, not a boolean. A missing or under-sampled
 * instrument must be seated so the executor can begin measuring it; only a
 * well-sampled failure is evidence that the archetype is regime-capped.
 */
export function regimeCapacityVerdict(
  capacity: RegimeCapacity | undefined,
  minRegimes: number,
  minMinorityShare: number,
): RegimeVerdict {
  if (capacity === undefined || capacity.sessions < REGIME_CAPACITY_MIN_SESSIONS) {
    return 'unmeasured';
  }
  return isRegimeReachable(capacity, minRegimes, minMinorityShare) ? 'reachable' : 'capped';
}

async function makeClient(): Promise<Sql> {
  let postgres: typeof postgresType;
  try {
    ({ default: postgres } = await import('postgres'));
  } catch {
    throw new Error('regime_capacity: postgres client is unavailable; install scripts dependencies with bun install');
  }

  const host = process.env.POSTGRES_HOST;
  const port = process.env.POSTGRES_PORT;
  const database = process.env.POSTGRES_DB;
  const user = process.env.POSTGRES_USER;
  const password = process.env.POSTGRES_PASSWORD;
  const databaseUrl = process.env.DATABASE_URL;
  let connectionString: string;
  if (host && port && database && user && password) {
    connectionString = `postgres://${encodeURIComponent(user)}:${encodeURIComponent(password)}@${host}:${port}/${database}`;
  } else if (databaseUrl) {
    try {
      new URL(databaseUrl);
    } catch {
      throw new Error('regime_capacity: DATABASE_URL is not a valid connection URL');
    }
    connectionString = databaseUrl;
  } else {
    throw new Error('regime_capacity: set DATABASE_URL or POSTGRES_HOST/PORT/DB/USER/PASSWORD to query live_bars');
  }
  return postgres(connectionString, { max: 1, idle_timeout: 10, connect_timeout: 10 });
}

function formatPercent(value: number): string {
  return `${(value * 100).toFixed(1)}%`;
}

async function main(): Promise<void> {
  const args = process.argv.slice(2);
  if (args.some((arg) => arg !== '--json')) {
    throw new Error('Usage: bun scripts/regime_capacity.ts [--json]');
  }
  const sql = await makeClient();
  try {
    const capacity = await loadRegimeCapacity(sql);
    const rows = [...capacity.entries()]
      .map(([instrumentId, value]) => ({ instrumentId, ...value }))
      .sort((left, right) => left.instrumentId.localeCompare(right.instrumentId));
    if (args.includes('--json')) {
      process.stdout.write(`${JSON.stringify(rows, null, 2)}\n`);
      return;
    }
    process.stdout.write('instrument  sessions  regimes  minority  buckets\n');
    process.stdout.write('----------  --------  -------  --------  -------------------------------\n');
    for (const row of rows) {
      const buckets = Object.entries(row.buckets)
        .sort(([left], [right]) => left.localeCompare(right))
        .map(([bucket, count]) => `${bucket}=${count}`)
        .join(', ');
      process.stdout.write(
        `${row.instrumentId.padEnd(10)}  ${String(row.sessions).padStart(8)}  ` +
        `${String(row.distinctRegimes).padStart(7)}  ${formatPercent(row.minorityShare).padStart(8)}  ${buckets}\n`,
      );
    }
  } finally {
    await sql.end({ timeout: 5 });
  }
}

if (import.meta.main) {
  main().catch((error: unknown) => {
    process.stderr.write(`${error instanceof Error ? error.message : String(error)}\n`);
    process.exit(1);
  });
}
