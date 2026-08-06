/*
 * Regime-capacity measurement for archetype bench allocation.
 *
 * This reads only live_bars. It never changes a seat or trading table.
 */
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
}

type Sql = ReturnType<typeof postgresType>;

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

/**
 * Load all 1m sessions in one round trip, then classify the ordered close arrays in
 * TypeScript so this module shares the exact execution verifier decision order.
 */
export async function loadRegimeCapacity(
  sql: Sql,
  opts: RegimeCapacityOptions = {},
): Promise<Map<string, RegimeCapacity>> {
  const windowDays = validatedWindowDays(opts.windowDays);
  const rows = await sql<{ instrument_id: unknown; closes: unknown }[]>`
    SELECT instrument_id,
           array_agg(close ORDER BY bar_start_utc) AS closes
      FROM live_bars
     WHERE timeframe = '1m'
       AND bar_start_utc >= now() - (${windowDays} * INTERVAL '1 day')
     -- live_bars.bar_start_utc is timestamptz; pin the session key to UTC so a
     -- connection TimeZone cannot disagree with execution_verify.py (#1441 pattern).
     GROUP BY instrument_id, (bar_start_utc AT TIME ZONE 'UTC')::date
     ORDER BY instrument_id, min((bar_start_utc AT TIME ZONE 'UTC')::date)
  `;

  const bucketCounts = new Map<string, Record<string, number>>();
  for (const row of rows) {
    if (typeof row.instrument_id !== 'string' || row.instrument_id.length === 0) {
      throw new Error('regime_capacity: invalid live_bars instrument_id response');
    }
    if (
      !Array.isArray(row.closes)
      || row.closes.some((close) => close !== null && typeof close !== 'number')
    ) {
      throw new Error(`regime_capacity: invalid live_bars closes response for ${row.instrument_id}`);
    }
    // A trailing executor preload is a partial date, not evidence about that date's
    // regime. Exclude its entire session from both the denominator and buckets.
    if (row.closes.length < REGIME_CAPACITY_MIN_BARS_PER_SESSION) continue;
    // NULL bars are unusable just like Python's _is_finite_number rejects them.
    const closes = row.closes.filter((close): close is number => typeof close === 'number');
    const regime = classifySessionRegime(closes);
    const buckets = bucketCounts.get(row.instrument_id) ?? {};
    buckets[regime] = (buckets[regime] ?? 0) + 1;
    bucketCounts.set(row.instrument_id, buckets);
  }

  const capacity = new Map<string, RegimeCapacity>();
  for (const [instrumentId, buckets] of bucketCounts) {
    const sessions = Object.values(buckets).reduce((sum, count) => sum + count, 0);
    const modalCount = Math.max(...Object.values(buckets));
    capacity.set(instrumentId, {
      sessions,
      distinctRegimes: Object.keys(buckets).length,
      buckets,
      minorityShare: sessions === 0 ? 0 : (sessions - modalCount) / sessions,
    });
  }
  return capacity;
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
