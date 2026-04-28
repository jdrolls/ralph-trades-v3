/**
 * /health, /api/health, /api/notifications/* — system health and push subscriptions.
 *
 * Has mutations (POST/DELETE /api/notifications/subscribe). Bearer-auth attached.
 * GET /health and GET /api/health are exempt by AUTH_EXEMPT_PATHS.
 */

import { Hono } from 'hono';
import { sql } from '../db';
import { authMiddleware } from '../middleware/auth';

const router = new Hono();
router.use('*', authMiddleware);

const healthHandler = (c: any) => c.json({ status: 'ok', version: '5.1.1' });
router.get('/health', healthHandler);
router.get('/api/health', healthHandler);

interface PushKeys {
  p256dh: string;
  auth: string;
}
interface PushSubscriptionPayload {
  endpoint: string;
  keys: PushKeys;
  expirationTime?: number | null;
}

function isValidPushSubscription(value: unknown): value is PushSubscriptionPayload {
  if (!value || typeof value !== 'object') return false;
  const v = value as Record<string, unknown>;
  if (typeof v.endpoint !== 'string' || !v.endpoint.startsWith('https://')) return false;
  const keys = v.keys as Record<string, unknown> | undefined;
  if (!keys || typeof keys !== 'object') return false;
  if (typeof keys.p256dh !== 'string' || typeof keys.auth !== 'string') return false;
  return true;
}

router.post('/api/notifications/subscribe', async (c) => {
  let body: unknown;
  try {
    body = await c.req.json();
  } catch {
    return c.json({ error: 'invalid-json' }, 400);
  }

  if (!isValidPushSubscription(body)) {
    return c.json(
      { error: 'invalid-subscription', detail: 'expected { endpoint, keys: { p256dh, auth } }' },
      400,
    );
  }

  const sub = body as PushSubscriptionPayload;
  try {
    // Best-effort persistence. If the table doesn't exist yet we don't fail
    // the subscribe — Telegram remains the primary delivery channel.
    await sql`
      CREATE TABLE IF NOT EXISTS push_subscriptions (
        endpoint TEXT PRIMARY KEY,
        p256dh TEXT NOT NULL,
        auth TEXT NOT NULL,
        expiration_time BIGINT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
      )
    `;
    await sql`
      INSERT INTO push_subscriptions (endpoint, p256dh, auth, expiration_time)
      VALUES (${sub.endpoint}, ${sub.keys.p256dh}, ${sub.keys.auth}, ${sub.expirationTime ?? null})
      ON CONFLICT (endpoint) DO UPDATE
        SET p256dh = EXCLUDED.p256dh,
            auth = EXCLUDED.auth,
            expiration_time = EXCLUDED.expiration_time,
            updated_at = NOW()
    `;
    return c.json({ ok: true, status: 'subscribed' });
  } catch (err) {
    console.error('[notifications/subscribe] persistence failed:', err);
    // Caller still gets a 202 — subscription was accepted at the wire, just
    // not stored. Avoids a hard failure for an opt-in feature.
    return c.json({ ok: true, status: 'accepted-not-persisted' }, 202);
  }
});

router.delete('/api/notifications/subscribe', async (c) => {
  let body: unknown;
  try {
    body = await c.req.json();
  } catch {
    return c.json({ error: 'invalid-json' }, 400);
  }
  const endpoint = (body as { endpoint?: unknown })?.endpoint;
  if (typeof endpoint !== 'string' || !endpoint.startsWith('https://')) {
    return c.json({ error: 'invalid-endpoint' }, 400);
  }
  try {
    await sql`DELETE FROM push_subscriptions WHERE endpoint = ${endpoint}`;
    return c.json({ ok: true });
  } catch (err) {
    console.error('[notifications/subscribe DELETE] failed:', err);
    return c.json({ ok: true, status: 'no-op' });
  }
});


const ENGINE_DIR = process.env.RALPH_ENGINE_DIR ?? '/home/administrator/live/ralph-trades-v3/engine';
const REPO_DIR = process.env.RALPH_REPO_DIR ?? '/home/administrator/live/ralph-trades-v3';

async function probeService(name: string, scope: 'user' | 'system'): Promise<{
  name: string;
  scope: string;
  active_state: string;
  sub_state: string;
  active_enter_ts: string | null;
  uptime_seconds: number | null;
  main_pid: number;
  error: string | null;
}> {
  // `systemctl show` is read-only and works without sudo for system services.
  const args = scope === 'user'
    ? ['--user', 'show', name, '--property=ActiveState,SubState,ActiveEnterTimestamp,MainPID']
    : ['show', name, '--property=ActiveState,SubState,ActiveEnterTimestamp,MainPID'];
  try {
    const proc = Bun.spawn(['systemctl', ...args], {
      stdout: 'pipe',
      stderr: 'pipe',
      env: { ...process.env, XDG_RUNTIME_DIR: process.env.XDG_RUNTIME_DIR ?? '/run/user/1000' },
    });
    // 2s timeout — systemctl show should be sub-second
    const timeout = setTimeout(() => proc.kill(), 2000);
    const output = await new Response(proc.stdout).text();
    clearTimeout(timeout);
    await proc.exited;

    const props: Record<string, string> = {};
    for (const line of output.split('\n')) {
      const eq = line.indexOf('=');
      if (eq > 0) props[line.slice(0, eq)] = line.slice(eq + 1);
    }
    const enterStr = props.ActiveEnterTimestamp || '';
    let enterTs: string | null = null;
    let uptime: number | null = null;
    if (enterStr && enterStr !== 'n/a') {
      const parsed = new Date(enterStr);
      if (!isNaN(parsed.getTime())) {
        enterTs = parsed.toISOString();
        uptime = Math.max(0, Math.floor((Date.now() - parsed.getTime()) / 1000));
      }
    }
    return {
      name,
      scope,
      active_state: props.ActiveState || 'unknown',
      sub_state: props.SubState || 'unknown',
      active_enter_ts: enterTs,
      uptime_seconds: uptime,
      main_pid: parseInt(props.MainPID || '0', 10),
      error: null,
    };
  } catch (e) {
    return {
      name,
      scope,
      active_state: 'unknown',
      sub_state: 'probe_failed',
      active_enter_ts: null,
      uptime_seconds: null,
      main_pid: 0,
      error: String(e),
    };
  }
}

router.get('/api/health/services', async (c) => {
  const services = await Promise.all([
    probeService('ralph-engine', 'user'),
    probeService('ralph-api', 'user'),
    probeService('ralph-dashboard', 'user'),
    probeService('ralph-live', 'system'),
  ]);
  return c.json({ services, checked_at: new Date().toISOString() });
});

router.get('/api/health/checks', async (c) => {
  // No formal artifact mechanism for pre/post-market checks (skills run interactively).
  // Best signal: mtime of post_market_audit.py output if a known artifact path exists.
  // We also surface live-trading-check.sh activity via the executor log mtime.
  const probes: Array<{ name: string; path: string; last_run: string | null; age_hours: number | null; note: string }> = [];

  const audits: Array<{ name: string; path: string; note: string }> = [
    {
      name: 'post_market_audit (script)',
      path: `${REPO_DIR}/scripts/post_market_audit.py`,
      note: 'Source script mtime — invoke via /post-market-check skill to run audit.',
    },
    {
      name: 'live_executor_log',
      path: `${ENGINE_DIR}/live-executor.log`,
      note: 'Executor log file mtime — heartbeat proxy if executor active.',
    },
    {
      name: 'ibkr_backfill_log',
      path: `${ENGINE_DIR}/ibkr_backfill.log`,
      note: 'Sunday IBKR backfill cron output (rolls weekly).',
    },
  ];

  for (const a of audits) {
    try {
      const file = Bun.file(a.path);
      const exists = await file.exists();
      if (!exists) {
        probes.push({ name: a.name, path: a.path, last_run: null, age_hours: null, note: `${a.note} (file not found)` });
        continue;
      }
      const mtime = file.lastModified;
      const ageH = mtime > 0 ? (Date.now() - mtime) / 3_600_000 : null;
      probes.push({
        name: a.name,
        path: a.path,
        last_run: mtime > 0 ? new Date(mtime).toISOString() : null,
        age_hours: ageH !== null ? +ageH.toFixed(2) : null,
        note: a.note,
      });
    } catch (e) {
      probes.push({ name: a.name, path: a.path, last_run: null, age_hours: null, note: `error: ${String(e)}` });
    }
  }

  return c.json({
    probes,
    checked_at: new Date().toISOString(),
    notice: 'Pre/Post-MarketCheck skills are operator-invoked (Claude Code). No structured artifact yet — see issue #39.',
  });
});

router.get('/api/health/ibkr-freshness', async (c) => {
  const STALE_HOURS = 240; // 10 days
  const cacheDir = `${ENGINE_DIR}/data/nt_exports/cache`;

  // Live-traded instruments only (strip .v.0 suffix to match parquet basename)
  let liveInstruments: string[] = [];
  try {
    const rows = await sql`
      SELECT DISTINCT split_part(w.instrument_id, '.', 1) AS sym
      FROM live_strategies ls
      JOIN winners w ON ls.winner_id = w.id
      WHERE ls.is_enabled = true
    `;
    liveInstruments = rows.map((r: any) => r.sym).filter(Boolean);
  } catch (e) {
    return c.json({ instruments: [], error: `db: ${String(e)}` }, 200);
  }

  // Also surface MAX(backtest_end) per instrument as a DB cross-check
  let dbFreshness: Record<string, string> = {};
  try {
    const rows = await sql`
      SELECT split_part(instrument_id, '.', 1) AS sym,
             MAX(backtest_end)::text AS latest_bt
      FROM runs
      WHERE run_timestamp > NOW() - INTERVAL '7 days'
        AND instrument_id IS NOT NULL
      GROUP BY split_part(instrument_id, '.', 1)
    `;
    for (const r of rows as any[]) dbFreshness[r.sym] = r.latest_bt;
  } catch {
    // non-fatal
  }

  const instruments: Array<{
    instrument: string;
    parquet_path: string;
    parquet_exists: boolean;
    parquet_mtime: string | null;
    age_hours: number | null;
    is_stale: boolean;
    db_latest_backtest_end: string | null;
  }> = [];

  for (const sym of liveInstruments) {
    const path = `${cacheDir}/${sym}_stitched.parquet`;
    try {
      const file = Bun.file(path);
      const exists = await file.exists();
      if (!exists) {
        instruments.push({
          instrument: sym,
          parquet_path: path,
          parquet_exists: false,
          parquet_mtime: null,
          age_hours: null,
          is_stale: true,
          db_latest_backtest_end: dbFreshness[sym] || null,
        });
        continue;
      }
      const mtime = file.lastModified;
      const ageH = mtime > 0 ? (Date.now() - mtime) / 3_600_000 : null;
      instruments.push({
        instrument: sym,
        parquet_path: path,
        parquet_exists: true,
        parquet_mtime: mtime > 0 ? new Date(mtime).toISOString() : null,
        age_hours: ageH !== null ? +ageH.toFixed(2) : null,
        is_stale: ageH !== null ? ageH > STALE_HOURS : true,
        db_latest_backtest_end: dbFreshness[sym] || null,
      });
    } catch (e) {
      instruments.push({
        instrument: sym,
        parquet_path: path,
        parquet_exists: false,
        parquet_mtime: null,
        age_hours: null,
        is_stale: true,
        db_latest_backtest_end: dbFreshness[sym] || null,
      });
    }
  }

  // Sort: stale first, then by age
  instruments.sort((a, b) => {
    if (a.is_stale !== b.is_stale) return a.is_stale ? -1 : 1;
    return (b.age_hours ?? 0) - (a.age_hours ?? 0);
  });

  return c.json({
    instruments,
    stale_threshold_hours: STALE_HOURS,
    checked_at: new Date().toISOString(),
  });
});

router.get('/api/health/rejections', async (c) => {
  // CrossTrade-side rejections + any other Rejected status. Last 30 in last 7 days.
  try {
    const rows = await sql`
      SELECT lo.id,
             lo.created_at,
             lo.action,
             lo.contract_symbol,
             lo.quantity,
             lo.status,
             lo.error_message,
             lo.signal_reason,
             ls.id AS live_strategy_id,
             st.name AS strategy_name,
             w.instrument_id,
             sa.name AS account_name
      FROM live_orders lo
      LEFT JOIN live_strategies ls ON ls.id = lo.live_strategy_id
      LEFT JOIN winners w ON w.id = ls.winner_id
      LEFT JOIN strategy_types st ON st.id = w.strategy_type_id
      LEFT JOIN sim_accounts sa ON sa.id = ls.sim_account_id
      WHERE lo.status = 'Rejected'
        AND lo.created_at > NOW() - INTERVAL '7 days'
      ORDER BY lo.created_at DESC
      LIMIT 30
    `;

    const counts = await sql`
      SELECT COUNT(*)::int AS rejections_24h
      FROM live_orders
      WHERE status = 'Rejected'
        AND created_at > NOW() - INTERVAL '24 hours'
    `;

    return c.json({
      rejections: rows,
      rejections_24h: counts[0]?.rejections_24h ?? 0,
      checked_at: new Date().toISOString(),
    });
  } catch (e) {
    return c.json({ rejections: [], rejections_24h: 0, error: String(e) }, 200);
  }
});

router.get('/api/health/throughput', async (c) => {
  try {
    const byMode = await sql`
      SELECT COALESCE(optimization_mode, 'unknown') AS mode,
             COUNT(*)::int AS runs_24h
      FROM runs
      WHERE run_timestamp > NOW() - INTERVAL '24 hours'
      GROUP BY optimization_mode
    `;
    const last1h = await sql`
      SELECT COUNT(*)::int AS runs_1h
      FROM runs
      WHERE run_timestamp > NOW() - INTERVAL '1 hour'
    `;
    const refinementQueue = await sql`
      SELECT COUNT(*) FILTER (WHERE refinement_status = 'pending')::int AS pending,
             COUNT(*) FILTER (WHERE refinement_status = 'in_progress')::int AS in_progress
      FROM winners
    `.catch(() => [{ pending: 0, in_progress: 0 }]);

    const evalCount = (byMode as any[]).find((r) => r.mode === 'eval')?.runs_24h ?? 0;
    const paCount = (byMode as any[]).find((r) => r.mode === 'pa')?.runs_24h ?? 0;
    const otherCount = (byMode as any[])
      .filter((r) => r.mode !== 'eval' && r.mode !== 'pa')
      .reduce((s, r) => s + (r.runs_24h ?? 0), 0);

    return c.json({
      runs_24h: {
        eval: evalCount,
        pa: paCount,
        other: otherCount,
        total: evalCount + paCount + otherCount,
      },
      runs_1h: last1h[0]?.runs_1h ?? 0,
      refinement_queue: refinementQueue[0] ?? { pending: 0, in_progress: 0 },
      checked_at: new Date().toISOString(),
    });
  } catch (e) {
    return c.json({
      runs_24h: { eval: 0, pa: 0, other: 0, total: 0 },
      runs_1h: 0,
      refinement_queue: { pending: 0, in_progress: 0 },
      error: String(e),
    }, 200);
  }
});


export default router;
