/**
 * /api/forward-test/* — read-only Forward-Test Bench views.
 *
 * Four GET endpoints power the dashboard `/forward-test` route (F4) and the
 * FindStrategy skill's three-tier ranking (PRD §7.6, issue #353):
 *   1. summary             — per-firm rollup of bench size + status counts
 *   2. bench               — full bench rows with winner JOIN + days_on_bench
 *   3. bench/provisional   — bench-provisional tier (enrolled with trades, NOT graduated)
 *   4. learnings           — recent forward-test learning records from JSONL log
 *
 * No mutations, no auth middleware (matches `leaderboard.ts` pattern).
 *
 * Schema notes (verified live on dora 2026-05-22):
 *   - `forward_test_bench` has `winner_id`, `firm`, `sim_account_id`, `status`,
 *     `forward_score_pa`, `forward_score_eval`, `sim_trade_count`,
 *     `sim_session_count`, `sim_eligible_session_count`, `enrolled_at`,
 *     `retired_at`, `retire_reason`, etc. Status check: testing | graduated |
 *     retired | failed | re_evaluate.
 *   - `graduated_pa_at` / `graduated_eval_at` are 0%-populated on dora today
 *     (0/64 rows). Tier-1 graduated query returns 0 — bench-provisional tier
 *     is the empirically actionable tier. See PRD §7.6.
 *   - `forward_test_config` has 6 firms with `target_bench_size`,
 *     `target_pa_slots`, `target_eval_slots`.
 *   - `winners` JOIN columns used: `name`, `instrument_id`, `strategy_type_id`.
 *     Avoid `phase1_score`/`phase2_score`/`validated_at` (0%-populated; see
 *     PR #260 / #266 follow-up).
 *
 * Backwards-compat: existing /summary, /bench, /learnings consumers unchanged.
 * The new /bench/provisional endpoint is additive. The existing /bench endpoint
 * also accepts `?include_provisional=1` to attach a tier label to each row
 * without changing the existing row shape. /bench also now always attaches
 * `verification_pin` (from forward_test_bench) and a computed `selection_reason`
 * string explaining why each bench winner is currently selected (issue #961).
 */

import { Hono } from 'hono';
import * as fs from 'fs';
import { createHash } from 'node:crypto';
import { sql } from '../db';
import { requireBearerAuth } from '../middleware/auth';
import { CATALOG_SOFT_BLOCKERS } from '../lib/evidence-velocity-campaign';

const router = new Hono();
router.use('/api/forward-test/archetype-catalog', requireBearerAuth);

// GET /api/forward-test/archetype-catalog
// #1098 authenticated target-first read model. It exposes campaign aggregates
// and semantic certificate identity plus exact target candidate maps for #1099.
const TARGET_IDENTITY_FIELDS = ['strategy_type_id', 'instrument_id', 'contract_scale', 'bracket_band'] as const;
const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i;

function canonicalJson(value: unknown): string {
  if (Array.isArray(value)) return `[${value.map(canonicalJson).join(',')}]`;
  if (value !== null && typeof value === 'object') {
    const object = value as Record<string, unknown>;
    return `{${Object.keys(object).sort().map((key) => `${JSON.stringify(key)}:${canonicalJson(object[key])}`).join(',')}}`;
  }
  return JSON.stringify(value);
}

function targetIdForIdentity(identity: Record<string, unknown>): string {
  return `sha256:${createHash('sha256').update(canonicalJson(identity)).digest('hex')}`;
}

function exactTarget(row: any) {
  if (row.identity_unavailable === true) throw new Error(`target identity unavailable for ${row.target_id}; republish required`);
  const identity = row.target_identity;
  if (!identity || typeof identity !== 'object' || Array.isArray(identity) ||
      Object.keys(identity).length !== TARGET_IDENTITY_FIELDS.length ||
      TARGET_IDENTITY_FIELDS.some((field) => typeof identity[field] !== 'string' || identity[field] !== row[field])) {
    throw new Error(`invalid target identity for ${row.target_id}`);
  }
  if (targetIdForIdentity(identity) !== row.target_id) throw new Error(`target id hash mismatch for ${row.target_id}`);
  for (const name of ['candidate_winner_ids', 'edge_candidate_winner_ids'] as const) {
    const values = row[name];
    if (!Array.isArray(values) || values.some((value) => typeof value !== 'string' || !UUID_RE.test(value)) ||
        JSON.stringify(values) !== JSON.stringify([...new Set(values)].sort())) {
      throw new Error(`invalid ${name} for ${row.target_id}`);
    }
  }
  if (!row.edge_candidate_winner_ids.every((id: string) => row.candidate_winner_ids.includes(id)) ||
      Number(row.candidate_supply) !== row.candidate_winner_ids.length ||
      Number(row.edge_validated_supply) !== row.edge_candidate_winner_ids.length ||
      (Number(row.candidate_supply) > 0 && row.candidate_winner_ids.length === 0) ||
      (Number(row.edge_validated_supply) > 0 && row.edge_candidate_winner_ids.length === 0)) {
    throw new Error(`target candidate map/count mismatch for ${row.target_id}`);
  }
  return {
    target_id: row.target_id, target_identity: identity,
    strategy_type_id: row.strategy_type_id, instrument_id: row.instrument_id,
    contract_scale: row.contract_scale, bracket_band: row.bracket_band,
    candidate_winner_ids: row.candidate_winner_ids,
    edge_candidate_winner_ids: row.edge_candidate_winner_ids,
    candidate_supply: Number(row.candidate_supply),
    edge_validated_supply: Number(row.edge_validated_supply),
  };
}

router.get('/api/forward-test/archetype-catalog', async (c) => {
  try {
    const snapshots = await sql`
      SELECT id,snapshot_hash,catalog_schema_version,key_schema_version,
             fingerprint_schema_version,baseline_version,baseline_denominator,
             current_denominator,denominator_delta,reconciliation,source_versions,drift
      FROM archetype_catalog_snapshots WHERE is_current=true ORDER BY id
    ` as any[];
    if (snapshots.length !== 1) throw new Error(`expected exactly one current catalog snapshot, found ${snapshots.length}`);
    const snapshot = snapshots[0];
    if (snapshot.catalog_schema_version !== 'archetype-catalog/v3' ||
        snapshot.key_schema_version !== 'archetype-key/v1' ||
        snapshot.fingerprint_schema_version !== 'execution-fingerprint/v1') {
      throw new Error(`unknown catalog schema for snapshot ${snapshot.id}`);
    }
    const targetRows = await sql`
      SELECT t.archetype_key AS key,t.key_schema_version,t.execution_fingerprint,
             t.fingerprint_schema_version,t.strategy_types,t.instrument_ids,t.lifecycle_status,
             t.lane,t.primary_blocker,t.blockers,t.candidate_supply,t.edge_validated_supply,
             t.target_id,t.target_identity,t.strategy_type_id,t.instrument_id,t.contract_scale,t.bracket_band,
             t.candidate_winner_ids,t.edge_candidate_winner_ids,t.identity_unavailable,
             av.status AS current_status,ev.event_type AS latest_event_type,
             ev.resulting_lifecycle AS latest_event_lifecycle
      FROM archetype_catalog_targets t
      LEFT JOIN archetype_verdicts av
        ON av.archetype_key=t.archetype_key
       AND av.key_schema_version=t.key_schema_version
       AND av.execution_fingerprint=t.execution_fingerprint
       AND av.fingerprint_schema_version=t.fingerprint_schema_version
      LEFT JOIN LATERAL (
        SELECT event_type,resulting_lifecycle
        FROM archetype_certificate_events e
        WHERE e.archetype_key=t.archetype_key
          AND e.key_schema_version=t.key_schema_version
          AND e.execution_fingerprint=t.execution_fingerprint
          AND e.fingerprint_schema_version=t.fingerprint_schema_version
        ORDER BY e.created_at DESC,e.id DESC LIMIT 1
      ) ev ON true
      WHERE t.snapshot_id=${snapshot.id}
      ORDER BY t.archetype_key,t.target_id
    ` as any[];
    const history = await sql`
      WITH current_targets AS (
        SELECT DISTINCT archetype_key,key_schema_version,execution_fingerprint,fingerprint_schema_version
        FROM archetype_catalog_targets WHERE snapshot_id=${snapshot.id}
      ), ranked AS (
        SELECT e.archetype_key AS key,e.key_schema_version,e.execution_fingerprint,
               e.fingerprint_schema_version,e.event_type,e.resulting_lifecycle,
               e.supersedes_fingerprint,e.created_at,
               row_number() OVER (PARTITION BY e.archetype_key ORDER BY e.created_at DESC,e.id DESC) AS history_rank
        FROM archetype_certificate_events e
        JOIN current_targets t
          ON t.archetype_key=e.archetype_key
         AND t.key_schema_version=e.key_schema_version
         AND t.fingerprint_schema_version=e.fingerprint_schema_version
        WHERE e.event_type IN ('reopened','recertified','superseded')
      )
      SELECT key,key_schema_version,execution_fingerprint,fingerprint_schema_version,
             event_type,resulting_lifecycle,supersedes_fingerprint,created_at
      FROM ranked WHERE history_rank<=20
      ORDER BY key,created_at,execution_fingerprint
    ` as any[];
    const badTarget = targetRows.find((row) => row.key_schema_version !== 'archetype-key/v1' ||
      row.fingerprint_schema_version !== 'execution-fingerprint/v1');
    if (badTarget) throw new Error(`unknown target schema for key ${badTarget.key}`);
    const badHistory = history.find((row) => row.key_schema_version !== 'archetype-key/v1' ||
      row.fingerprint_schema_version !== 'execution-fingerprint/v1');
    if (badHistory) throw new Error(`unknown history schema for key ${badHistory.key}`);

    const byKey = new Map<string, any>();
    for (const row of targetRows) {
      const blockersForTarget = new Set<string>(row.blockers ?? []);
      const hardBlocked = row.lifecycle_status === 'blocked' || [...blockersForTarget]
        .some((blocker) => !CATALOG_SOFT_BLOCKERS.has(blocker));
      const exactCurrentCertified = row.current_status === 'archetype_verified'
        && row.latest_event_lifecycle === 'certified';
      const lifecycle = hardBlocked
        ? 'blocked'
        : exactCurrentCertified
          ? 'certified'
          : row.latest_event_type === 'reopened'
            || row.latest_event_lifecycle === 'certifying'
            || row.current_status === 'archetype_unverified'
            || row.lifecycle_status === 'certified'
            ? 'certifying'
            : row.lifecycle_status;
      const lane = lifecycle === 'certified' ? 4 : lifecycle === 'certifying' ? 3
        : lifecycle === 'eligible' ? 2 : lifecycle === 'candidate_backed' ? 1 : 0;
      const target = { ...exactTarget(row), lifecycle_status: lifecycle, lane,
        primary_blocker: row.primary_blocker, blockers: row.blockers ?? [] };
      const existing = byKey.get(row.key);
      if (!existing) {
        const { target_id, target_identity, strategy_type_id, instrument_id, contract_scale, bracket_band,
          candidate_winner_ids, edge_candidate_winner_ids, identity_unavailable, ...aggregate } = row;
        byKey.set(row.key, { ...aggregate, lifecycle_status: lifecycle, lane,
          target_count: 1, strategy_types: [...(row.strategy_types ?? [])],
          instrument_ids: [...(row.instrument_ids ?? [])], targets: [target] });
      } else {
        if (existing.execution_fingerprint !== row.execution_fingerprint) {
          throw new Error(`contradictory current target projection for key ${row.key}`);
        }
        if (existing.targets.some((prior: any) => prior.target_id === target.target_id)) {
          throw new Error(`duplicate exact target projection for key ${row.key}`);
        }
        existing.target_count++;
        existing.strategy_types = [...new Set([...existing.strategy_types, ...(row.strategy_types ?? [])])].sort();
        existing.instrument_ids = [...new Set([...existing.instrument_ids, ...(row.instrument_ids ?? [])])].sort();
        existing.candidate_supply += Number(row.candidate_supply);
        existing.edge_validated_supply += Number(row.edge_validated_supply);
        if (lane > existing.lane) {
          existing.lifecycle_status = lifecycle;
          existing.lane = lane;
        }
        existing.targets.push(target);
      }
    }
    const entries = [...byKey.values()].sort((a, b) => a.key.localeCompare(b.key));
    if (entries.length !== Number(snapshot.current_denominator)) {
      throw new Error(`snapshot denominator ${snapshot.current_denominator} != projected keys ${entries.length}`);
    }
    const lanes: Record<string, number> = { '0': 0, '1': 0, '2': 0, '3': 0, '4': 0 };
    const blockers: Record<string, number> = {
      unknown_schema: 0, instrument_unavailable: 0, roll: 0, no_supply: 0,
      no_edge_validated: 0, firm_unavailable: 0, enrollment_guard: 0, capacity: 0, other: 0,
    };
    const states: Record<string, number> = {};
    for (const entry of entries) {
      lanes[String(entry.lane)]++;
      states[entry.lifecycle_status] = (states[entry.lifecycle_status] ?? 0) + 1;
      for (const blocker of entry.blockers ?? []) blockers[blocker] = (blockers[blocker] ?? 0) + 1;
    }
    const certified = entries.filter((entry) => entry.lifecycle_status === 'certified');
    return c.json({
      snapshot: { hash: snapshot.snapshot_hash, catalog_schema_version: snapshot.catalog_schema_version,
        key_schema_version: snapshot.key_schema_version,
        fingerprint_schema_version: snapshot.fingerprint_schema_version,
        baseline_version: snapshot.baseline_version, source_versions: snapshot.source_versions },
      denominator: { baseline: Number(snapshot.baseline_denominator), current: Number(snapshot.current_denominator),
        delta: Number(snapshot.denominator_delta) },
      reconciliation: snapshot.reconciliation, drift: snapshot.drift,
      counts: { lanes, states, blockers }, lanes, blockers,
      certified_exact_keys: certified.map((entry) => entry.key),
      certified_exact_fingerprints: certified.map((entry) => ({ key: entry.key, fingerprint: entry.execution_fingerprint })),
      entries, history,
    });
  } catch (error) {
    console.error('Forward-test archetype catalog error:', error);
    return c.json({ error: 'archetype catalog data-contract failure' }, 500);
  }
});

// ────────────────────────────────────────────────────────────────────────
// computeSelectionReason — pure, single-row "why is this bench winner
// selected" classifier (issue #961). Lighter-weight than the sibling Python
// `scripts/bench_roster_report.py` classifier: this operates on one row at a
// time using data already available on the /bench query, with no
// cross-row/category context. Precedence: first matching branch wins.
// ────────────────────────────────────────────────────────────────────────
export interface BenchRowForReason {
  status: string;
  retire_reason: string | null;
  verification_pin: boolean | null;
  execution_status: string | null;
  matched_trades: number | null;
  t0_count: number | null;
}

export function computeSelectionReason(row: BenchRowForReason): string {
  // 1. Terminal states first — retired/failed/re_evaluate always explain via
  //    retire_reason regardless of any other field.
  if (row.status === 'retired') {
    return `Retired: ${row.retire_reason ?? 'reason not recorded'}`;
  }
  if (row.status === 'failed') {
    return `Failed: ${row.retire_reason ?? 'reason not recorded'}`;
  }
  if (row.status === 're_evaluate') {
    return `Re-evaluation: ${row.retire_reason ?? 'reason not recorded'}`;
  }

  // 2. Pinned verification cohort seats are protected from rotation
  //    regardless of execution/trade state.
  if (row.verification_pin === true) {
    return 'Pinned verification cohort seat — protected from rotation';
  }

  // 3. Execution-verified — proven coverage for its category.
  if (row.execution_status === 'execution_verified') {
    return 'Execution-verified — retained as proven coverage for its category';
  }

  // 4. Known execution problems, still under investigation.
  if (row.execution_status === 'exec_failed' || row.execution_status === 'quarantined') {
    return `Execution issue detected (${row.execution_status}) — under investigation`;
  }

  // 5. No fills yet at all.
  if ((row.matched_trades ?? 0) === 0) {
    return 'Awaiting first fill evidence';
  }

  // 6. Default: has some fills, not yet verified/failed/pinned.
  return 'Accumulating execution evidence toward verification';
}

// ────────────────────────────────────────────────────────────────────────
// GET /api/forward-test/summary
// Returns per-firm rollup: target size + status counts + ready-to-deploy
// counts (graduated rows split by phase).
// ────────────────────────────────────────────────────────────────────────
router.get('/api/forward-test/summary', async (c) => {
  try {
    // Single query: LEFT JOIN config against bench-aggregated counts.
    // ready_pa = graduated rows with forward_score_pa NOT NULL
    // ready_eval = graduated rows with forward_score_eval NOT NULL
    const rows = await sql`
      SELECT
        cfg.firm,
        cfg.target_bench_size,
        COALESCE(SUM(CASE WHEN b.status = 'testing'   THEN 1 ELSE 0 END), 0)::int AS current_testing,
        COALESCE(SUM(CASE WHEN b.status = 'graduated' THEN 1 ELSE 0 END), 0)::int AS current_graduated,
        COALESCE(SUM(CASE WHEN b.status = 'retired'   THEN 1 ELSE 0 END), 0)::int AS current_retired,
        COALESCE(SUM(CASE WHEN b.status = 'failed'    THEN 1 ELSE 0 END), 0)::int AS current_failed,
        COALESCE(SUM(CASE WHEN b.status = 'graduated' AND b.forward_score_pa   IS NOT NULL THEN 1 ELSE 0 END), 0)::int AS ready_pa,
        COALESCE(SUM(CASE WHEN b.status = 'graduated' AND b.forward_score_eval IS NOT NULL THEN 1 ELSE 0 END), 0)::int AS ready_eval
      FROM forward_test_config cfg
      LEFT JOIN forward_test_bench b ON b.firm = cfg.firm
      WHERE cfg.enabled = true
      GROUP BY cfg.firm, cfg.target_bench_size
      ORDER BY cfg.firm
    `;

    return c.json({ firms: rows });
  } catch (error) {
    console.error('Forward-test summary error:', error);
    return c.json({ firms: [], error: String(error) });
  }
});

// ────────────────────────────────────────────────────────────────────────
// GET /api/forward-test/bench?firm=<firm>&status=<status>
// Returns array of bench rows JOINed to winners. Optional firm/status filter.
// `days_on_bench` computed from enrolled_at (rounded to whole days).
// ────────────────────────────────────────────────────────────────────────
router.get('/api/forward-test/bench', async (c) => {
  const firm = c.req.query('firm');
  const status = c.req.query('status');
  // Optional flag: when set, each row is decorated with a `tier` label
  // ('graduated' | 'provisional' | 'testing' | 'retired' | 'failed') so
  // consumers can render the three-tier FindStrategy view from a single
  // /bench call. Existing consumers (no flag) get the unchanged row shape.
  const includeProvisional = c.req.query('include_provisional') === '1';

  // Validate status against the CHECK constraint values; ignore garbage.
  const validStatuses = new Set(['testing', 'graduated', 'retired', 'failed', 're_evaluate']);
  const statusFilter = status && validStatuses.has(status) ? sql`AND b.status = ${status}` : sql``;
  const firmFilter = firm ? sql`AND b.firm = ${firm}` : sql``;

  try {
    const rows = await sql`
      SELECT
        b.id                                   AS bench_row_id,
        b.winner_id,
        b.firm,
        b.sim_account_id,
        b.status,
        b.forward_score_pa,
        b.forward_score_eval,
        b.graduated_pa_at,
        b.graduated_eval_at,
        b.sim_trade_count,
        b.sim_session_count,
        b.sim_eligible_session_count,
        b.last_fill_at,
        b.quarantine_events,
        b.dll_breaches,
        b.enrolled_at,
        b.retired_at,
        b.retire_reason,
        b.verification_pin,
        ROUND(EXTRACT(EPOCH FROM (now() - b.enrolled_at)) / 86400.0)::int AS days_on_bench,
        w.name             AS winner_name,
        w.instrument_id,
        w.strategy_type_id,
        sa.name            AS sim_account_name,
        ls.execution_status,
        ls.matched_trades,
        ls.t0_count
      FROM forward_test_bench b
      JOIN winners w ON w.id = b.winner_id
      LEFT JOIN sim_accounts sa ON sa.id = b.sim_account_id
      LEFT JOIN live_strategies ls
        ON ls.winner_id = b.winner_id
       AND ls.sim_account_id = b.sim_account_id
       AND ls.role = 'bench'
      WHERE 1 = 1
      ${firmFilter}
      ${statusFilter}
      ORDER BY b.firm ASC, b.enrolled_at DESC
    `;

    // selection_reason is attached unconditionally (issue #961) — every /bench
    // consumer, tiered or not, gets an explanation of why the row is selected.
    const rowsWithReason = (rows as any[]).map((r) => ({
      ...r,
      selection_reason: computeSelectionReason(r),
    }));

    if (!includeProvisional) {
      // Backwards-compat: no flag → same row shape plus the new additive
      // verification_pin / selection_reason fields (existing fields unchanged).
      return c.json(rowsWithReason);
    }

    // include_provisional=1 → attach a tier label per row.
    // tier semantics (PRD §7.6):
    //   graduated  — graduated_pa_at IS NOT NULL OR graduated_eval_at IS NOT NULL
    //   provisional — status='testing' AND sim_trade_count > 0 (and not graduated)
    //   testing    — status='testing' but no trades yet
    //   retired/failed/re_evaluate — pass through status
    const decorated = rowsWithReason.map((r) => {
      let tier: string;
      if (r.graduated_pa_at !== null || r.graduated_eval_at !== null) {
        tier = 'graduated';
      } else if (r.status === 'testing' && (r.sim_trade_count ?? 0) > 0) {
        tier = 'provisional';
      } else {
        tier = r.status;
      }
      return { ...r, tier };
    });
    return c.json(decorated);
  } catch (error) {
    console.error('Forward-test bench error:', error);
    return c.json([]);
  }
});

// ────────────────────────────────────────────────────────────────────────
// GET /api/forward-test/bench/provisional?firm=<firm>&phase=<eval|pa>
// Returns the BENCH-PROVISIONAL tier — strategies enrolled on the bench with
// trades observed but NOT YET GRADUATED. Designed for the three-tier
// FindStrategy ranking (PRD §7.6, issue #353).
//
// Ranking rule (byte-aligned with PRD §7.6):
//   - Latest snapshot per (firm, winner_id): collapse multi-row history via
//     MAX(enrolled_at).
//   - Filter: status='testing' AND sim_trade_count > 0
//             AND graduated_pa_at IS NULL AND graduated_eval_at IS NULL.
//   - Order: sim_trade_count DESC, forward_score_<phase> DESC NULLS LAST.
//
// Each row includes trade and score graduation evidence. `enrolled_at` and
// `days_on_bench` remain diagnostic age fields, not graduation requirements.
//
// Response shape includes `tier: 'provisional'` and explicit `graduation_distance`
// per row, so dashboard / skill consumers can render the loud "NOT graduated"
// warning without inferring it from joined fields.
// ────────────────────────────────────────────────────────────────────────
router.get('/api/forward-test/bench/provisional', async (c) => {
  const firm = c.req.query('firm');
  const phase = c.req.query('phase') === 'pa' ? 'pa' : 'eval';
  const firmFilter = firm ? sql`AND b.firm = ${firm}` : sql``;
  const scoreCol = phase === 'pa' ? sql`b.forward_score_pa` : sql`b.forward_score_eval`;

  // Graduation evidence thresholds — see PRD §7.6.
  const TRADES_THRESHOLD = 20;
  const SCORE_THRESHOLD = 0.70;

  try {
    const rows = await sql`
      WITH latest_snapshot AS (
        SELECT firm, winner_id, MAX(enrolled_at) AS latest_enrolled_at
        FROM forward_test_bench
        WHERE status = 'testing'
          AND sim_trade_count > 0
          AND graduated_pa_at IS NULL
          AND graduated_eval_at IS NULL
        GROUP BY firm, winner_id
      )
      SELECT
        b.id                                   AS bench_row_id,
        b.winner_id,
        b.firm,
        b.sim_account_id,
        b.sim_trade_count,
        b.sim_session_count,
        b.sim_eligible_session_count,
        b.forward_score_pa,
        b.forward_score_eval,
        ${scoreCol}                            AS forward_score_phase,
        b.enrolled_at,
        ROUND(EXTRACT(EPOCH FROM (now() - b.enrolled_at)) / 86400.0)::int AS days_on_bench,
        GREATEST(0, ${TRADES_THRESHOLD} - b.sim_trade_count)::int       AS trades_to_graduation,
        w.name             AS winner_name,
        w.instrument_id,
        w.strategy_type_id,
        sa.name            AS sim_account_name
      FROM forward_test_bench b
      JOIN latest_snapshot ls
        ON ls.firm = b.firm
       AND ls.winner_id = b.winner_id
       AND ls.latest_enrolled_at = b.enrolled_at
      JOIN winners w ON w.id = b.winner_id
      LEFT JOIN sim_accounts sa ON sa.id = b.sim_account_id
      WHERE 1 = 1
      ${firmFilter}
      ORDER BY b.sim_trade_count DESC, ${scoreCol} DESC NULLS LAST
    `;

    // Decorate each row with the tier label + graduation evidence so consumers
    // don't have to reconstruct the "X/20 trades" string.
    const decorated = rows.map((r: any) => ({
      ...r,
      tier: 'provisional' as const,
      requires_bypass_bench: true as const,
      graduation_distance: {
        trades: `${r.sim_trade_count}/${TRADES_THRESHOLD}`,
        score_phase: phase,
        score_threshold: SCORE_THRESHOLD,
      },
    }));

    return c.json({
      tier: 'provisional',
      phase,
      firm: firm || null,
      requires_bypass_bench_to_deploy: true,
      ranking_contract: {
        status: 'provisional_execution_analytics_only',
        recommendation_allowed: false,
        canonical_url: '/api/opportunities',
        reason: 'Bench graduation distance is not corrected net-received-cash opportunity evidence.',
      },
      thresholds: {
        trades: TRADES_THRESHOLD,
        forward_score: SCORE_THRESHOLD,
      },
      rows: decorated,
    });
  } catch (error) {
    console.error('Forward-test bench/provisional error:', error);
    return c.json({
      tier: 'provisional',
      phase,
      firm: firm || null,
      requires_bypass_bench_to_deploy: true,
      ranking_contract: {
        status: 'provisional_execution_analytics_only',
        recommendation_allowed: false,
        canonical_url: '/api/opportunities',
        reason: 'Bench graduation distance is not corrected net-received-cash opportunity evidence.',
      },
      thresholds: {
        trades: TRADES_THRESHOLD,
        forward_score: SCORE_THRESHOLD,
      },
      rows: [],
      error: String(error),
    });
  }
});

// ────────────────────────────────────────────────────────────────────────
// GET /api/forward-test/learnings?days=<n>
// Reads ~/.pai/MEMORY/LEARNING/forward_test/forward_test_learnings.jsonl
// and filters records by `ts` timestamp newer than now - days*86400 sec.
//
// Defensive: file may not exist yet (returns []); malformed lines skipped.
// `days` clamped to [1, 90], default 14.
// ────────────────────────────────────────────────────────────────────────
router.get('/api/forward-test/learnings', async (c) => {
  const daysRaw = parseInt(c.req.query('days') || '14');
  const days = Number.isFinite(daysRaw)
    ? Math.min(90, Math.max(1, daysRaw))
    : 14;

  const home = process.env.HOME || '';
  const jsonlPath = `${home}/.pai/MEMORY/LEARNING/forward_test/forward_test_learnings.jsonl`;

  try {
    if (!fs.existsSync(jsonlPath)) {
      // File not seeded yet; that's expected before F7 weekly digest fires.
      return c.json([]);
    }

    const cutoffMs = Date.now() - days * 86400 * 1000;
    const raw = fs.readFileSync(jsonlPath, 'utf-8');
    const lines = raw.split('\n').filter((l) => l.trim().length > 0);

    const records: Array<Record<string, unknown>> = [];
    for (const line of lines) {
      try {
        const parsed = JSON.parse(line) as Record<string, unknown>;
        const tsRaw = parsed.ts;
        let tsMs: number | null = null;
        if (typeof tsRaw === 'string') {
          const parsedDate = Date.parse(tsRaw);
          if (Number.isFinite(parsedDate)) tsMs = parsedDate;
        } else if (typeof tsRaw === 'number') {
          // Treat as epoch seconds vs ms heuristically.
          tsMs = tsRaw < 1e12 ? tsRaw * 1000 : tsRaw;
        }
        if (tsMs === null || tsMs >= cutoffMs) {
          // Include records with no ts (best-effort) and recent ones.
          records.push(parsed);
        }
      } catch {
        // Skip malformed JSONL line silently.
      }
    }

    return c.json(records);
  } catch (error) {
    console.error('Forward-test learnings error:', error);
    return c.json([]);
  }
});

export default router;
