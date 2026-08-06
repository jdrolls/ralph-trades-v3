/**
 * Recompute persisted winner stop-loss floor verdicts after instrument_sl_floor changes.
 *
 * Run: bun scripts/recheck_sl_floor.ts [--dry-run]
 * --dry-run reports transition counts and writes nothing. In apply mode unchanged is 0 because
 * only transitioned rows are returned. Intended for a systemd timer.
 */
import postgres from 'postgres';

type FloorStatus = 'pass' | 'fail' | 'unknown';
type TransitionCounts = {
  pass_to_fail: number;
  fail_to_pass: number;
  to_unknown: number;
  from_unknown: number;
  unchanged: number;
  changed: number;
};

function connectionString(): string {
  const { POSTGRES_HOST: host, POSTGRES_PORT: port, POSTGRES_DB: database, POSTGRES_USER: user, POSTGRES_PASSWORD: password } = process.env;
  if (host && database && user && password) {
    return `postgres://${encodeURIComponent(user)}:${encodeURIComponent(password)}@${host}:${port || '5432'}/${database}`;
  }
  if (process.env.DATABASE_URL) return process.env.DATABASE_URL;
  throw new Error('DATABASE_URL or POSTGRES_HOST/DB/USER/PASSWORD is required (POSTGRES_PORT defaults to 5432)');
}

function count(value: unknown): number {
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : 0;
}

async function main(): Promise<void> {
  const args = process.argv.slice(2);
  if (args.some((arg) => arg !== '--dry-run')) {
    throw new Error('Usage: bun scripts/recheck_sl_floor.ts [--dry-run]');
  }
  const dryRun = args.includes('--dry-run');
  const sql = postgres(connectionString(), { max: 1, connect_timeout: 10, idle_timeout: 10 });
  try {
    const rows = await sql<TransitionCounts[]>`
      WITH verdicts AS (
        SELECT w.id,
               COALESCE(w.sl_floor_status, 'unknown')::text AS old_status,
               CASE
                 WHEN f.instrument_id IS NULL THEN 'unknown'
                 WHEN jsonb_typeof(w.parameters->'sl_ticks') IS DISTINCT FROM 'number' THEN 'unknown'
                 WHEN (w.parameters->>'sl_ticks')::numeric >= f.min_sl_ticks THEN 'pass'
                 ELSE 'fail'
               END::text AS new_status
          FROM winners w
          LEFT JOIN instrument_sl_floor f ON f.instrument_id = w.instrument_id
      ), changed AS (
        ${dryRun ? sql`
          SELECT old_status, new_status FROM verdicts
           WHERE old_status IS DISTINCT FROM new_status
        ` : sql`
          UPDATE winners w
             SET sl_floor_status = v.new_status,
                 sl_floor_checked_at = now()
            FROM verdicts v
           WHERE w.id = v.id
             AND w.sl_floor_status IS DISTINCT FROM v.new_status
          RETURNING v.old_status, v.new_status
        `}
      )
      SELECT
        COUNT(*) FILTER (WHERE old_status = 'pass' AND new_status = 'fail')::int AS pass_to_fail,
        COUNT(*) FILTER (WHERE old_status = 'fail' AND new_status = 'pass')::int AS fail_to_pass,
        COUNT(*) FILTER (WHERE old_status <> 'unknown' AND new_status = 'unknown')::int AS to_unknown,
        COUNT(*) FILTER (WHERE old_status = 'unknown' AND new_status <> 'unknown')::int AS from_unknown,
        ${dryRun ? sql`((SELECT COUNT(*) FROM verdicts) - COUNT(*))::int` : sql`0::int`} AS unchanged,
        COUNT(*)::int AS changed
      FROM changed
    `;
    const result = rows[0];
    if (!result) throw new Error('floor recheck returned no counts');
    console.log(JSON.stringify({
      dry_run: dryRun,
      pass_to_fail: count(result.pass_to_fail),
      fail_to_pass: count(result.fail_to_pass),
      to_unknown: count(result.to_unknown),
      from_unknown: count(result.from_unknown),
      unchanged: count(result.unchanged),
      changed: count(result.changed),
    }));
  } finally {
    await sql.end({ timeout: 5 });
  }
}

if (import.meta.main) {
  main().catch((error: unknown) => {
    console.error(`recheck_sl_floor: ${(error as Error).message}`);
    process.exit(1);
  });
}

export type { FloorStatus };
