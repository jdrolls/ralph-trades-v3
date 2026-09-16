/**
 * Candidate leaderboard diagnostic mapper (#1942).
 *
 * Pure, DB-free helpers for the `/api/leaderboard/candidates` endpoint:
 *   - the raw `candidate_leaderboard` view row shape,
 *   - the diagnostic gate fields and sort whitelist,
 *   - `toCandidateEntry()` — maps one view row to the structured `gates` entry.
 *
 * Kept free of any DB import so the response-shape contract is unit-testable
 * against fixture rows (no live database). The route in `routes/leaderboard.ts`
 * owns the SQL; this module owns the shape.
 */

export type GateStatus = 'passed' | 'pending' | 'failed' | 'not_scored';

/**
 * One row of the read-only `candidate_leaderboard` view, fenced to technically
 * evaluable corrected economics by the #1942 forward migration. Grain: one row per
 * (winner_id, firm, account_size). postgres.js returns NUMERIC/int8 as strings and float8/int4
 * as numbers; the mapper coerces, so numeric fields are typed loosely here.
 */
export interface CandidateLeaderboardRow {
  winner_id: string;
  firm: string;
  winner_name: string | null;
  strategy_type_id: string;
  instrument_id: string;
  winner_mode: string | null;
  winner_status?: string | null;
  assignment_eligible?: boolean | null;
  /** Persisted stop-loss floor verdict; diagnostic only. */
  sl_floor_status: string | null;
  /**
   * #1486: persisted L1 edge verdict (`winners.edge_status`). It is retained as a
   * diagnostic, including historical rejection values. Typed as a plain string
   * because the verdict vocabulary is a DB-side closed set that grows.
   *
   * Optional because migration and API restart are separately ordered: an API that
   * comes up before the #1486 migration is applied still gets rows from `SELECT *`,
   * just without this key. Typing it as required would make that transition window
   * a silent lie rather than an explicit null.
   */
  edge_status?: string | null;
  profit_factor: number | string | null;
  max_drawdown: number | string | null;
  best_session: string | null;
  session_verdict_kind: string | null;
  session_grid_version: number | string | null;
  session_oos_pvalue: number | string | null;
  oos_trade_count: number | string | null;
  trades_per_tradeable_day: number | string | null;
  news_safe: boolean | null;
  news_pct_pnl: number | string | null;
  contract_compatible: boolean | null;
  eval_score: number | string | null;
  pa_score: number | string | null;
  account_size: number | string | null;
  // #780/#941: display-only scoring/freshness metrics for FindStrategy.
  eval_pass_rate: number | string | null;
  pa_survival_rate: number | string | null;
  eval_avg_days: number | string | null;
  pa_avg_cycles: number | string | null;
  scored_at: string | Date | null;
  data_end_timestamp: string | Date | null;
  /** Active corrected economic epoch; absent on every pre-#1899 legacy view. */
  economic_publication_epoch_key?: string | null;
  economic_objective?: number | string | null;
  economic_objective_name?: string | null;
  ft_graduated_eval_at: string | Date | null;
  ft_graduated_pa_at: string | Date | null;
  ft_forward_score_eval: number | string | null;
  ft_forward_score_pa: number | string | null;
  ft_sim_trade_count: number | string | null;
  ft_status: string | null;
  live_seat_count: number | string | null;
  current_grid_version: number | string | null;
  stale_session: boolean | null;
  gate_session: GateStatus;
  gate_daily: GateStatus;
  gate_forward_test: GateStatus;
  gate_execution_verified: GateStatus;
  gate_news_safe: GateStatus;
  gate_contract_compatible: GateStatus;
}

export interface CandidateGates {
  session: {
    best_session: string | null;
    verdict: string | null;
    p_value: number | null;
    oos_count: number | null;
    grid_version: number | null;
    stale: boolean | null;
    status: GateStatus;
  };
  daily: {
    tpd: number | null;
    passes: boolean;
    status: GateStatus;
  };
  forward_test: {
    graduated_eval: boolean;
    graduated_pa: boolean;
    forward_score_eval: number | null;
    forward_score_pa: number | null;
    sim_trade_count: number | null;
    status: GateStatus;
  };
  // Tri-state by design: null = never deployed (no live seat, deployed-subset
  // only); true = at least one execution_verified seat; false = deployed but
  // not yet verified (pending) or failed/quarantined.
  execution_verified: boolean | null;
  news_safe: boolean | null;
  contract_compatible: boolean | null;
}

export interface CandidateEntry {
  winner_id: string;
  firm: string;
  winner_name: string | null;
  strategy_type_id: string;
  instrument_id: string;
  winner_mode: string | null;
  winner_status: string | null;
  assignment_eligible: boolean | null;
  sl_floor_status: string | null;
  /**
   * #1486: L1 edge verdict, retained for diagnostics.
   * null only in the pre-migration transition window described on the row type.
   */
  edge_status: string | null;
  profit_factor: number | null;
  max_drawdown: number | null;
  eval_score: number | null;
  pa_score: number | null;
  account_size: number | null;
  economic_objective: number | null;
  economic_objective_name: string | null;
  recommendation_eligible: boolean;
  // #780/#941: display-only scoring/freshness metrics (FindStrategy NY-tier display +
  // staleness badges). NOT used by selection or deploy SQL.
  eval_pass_rate: number | null;
  pa_survival_rate: number | null;
  eval_avg_days: number | null;
  pa_avg_cycles: number | null;
  scored_at: string | null;
  data_end_timestamp: string | null;
  live_seat_count: number;
  current_grid_version: number | null;
  gates: CandidateGates;
}

/** Coerce a possibly-stringified numeric (postgres.js NUMERIC/int8) to number|null. */
function num(v: number | string | null | undefined): number | null {
  if (v === null || v === undefined) return null;
  const n = typeof v === 'number' ? v : Number(v);
  return Number.isFinite(n) ? n : null;
}

/** Coerce live_seat_count to a non-negative integer (view casts ::integer, COALESCE 0). */
function intOr0(v: number | string | null | undefined): number {
  const n = num(v);
  return n === null ? 0 : Math.trunc(n);
}

/**
 * Coerce a timestamp (postgres.js returns `timestamp` as a Date, or a string in
 * fixtures) to an ISO-8601 string, or null. Used for the #780 scored_at badge.
 */
function tsIso(v: string | Date | null | undefined): string | null {
  if (v === null || v === undefined) return null;
  if (v instanceof Date) return Number.isNaN(v.getTime()) ? null : v.toISOString();
  const d = new Date(v);
  return Number.isNaN(d.getTime()) ? null : d.toISOString();
}

/**
 * Map a `candidate_leaderboard` view row to the structured candidate entry with
 * the per-gate `gates` object specified in #772.
 *
 * Gate statuses come straight from the view's derived `gate_*` columns (#771) —
 * we do NOT re-derive them here, so the API and the DB agree by construction.
 */
export function toCandidateEntry(row: CandidateLeaderboardRow): CandidateEntry {
  const execStatus = row.gate_execution_verified;
  return {
    winner_id: row.winner_id,
    firm: row.firm,
    winner_name: row.winner_name,
    strategy_type_id: row.strategy_type_id,
    instrument_id: row.instrument_id,
    winner_mode: row.winner_mode,
    winner_status: row.winner_status ?? null,
    assignment_eligible: row.assignment_eligible ?? null,
    sl_floor_status: row.sl_floor_status,
    edge_status: row.edge_status ?? null,
    profit_factor: num(row.profit_factor),
    max_drawdown: num(row.max_drawdown),
    eval_score: num(row.eval_score),
    pa_score: num(row.pa_score),
    account_size: num(row.account_size),
    economic_objective: num(row.economic_objective),
    economic_objective_name: row.economic_objective_name ?? null,
    recommendation_eligible: (num(row.economic_objective) ?? 0) > 0,
    // #780/#941: display-only scoring/freshness metrics.
    eval_pass_rate: num(row.eval_pass_rate),
    pa_survival_rate: num(row.pa_survival_rate),
    eval_avg_days: num(row.eval_avg_days),
    pa_avg_cycles: num(row.pa_avg_cycles),
    scored_at: tsIso(row.scored_at),
    data_end_timestamp: tsIso(row.data_end_timestamp),
    live_seat_count: intOr0(row.live_seat_count),
    current_grid_version: num(row.current_grid_version),
    gates: {
      session: {
        best_session: row.best_session,
        verdict: row.session_verdict_kind,
        p_value: num(row.session_oos_pvalue),
        oos_count: num(row.oos_trade_count),
        grid_version: num(row.session_grid_version),
        stale: row.stale_session,
        status: row.gate_session,
      },
      daily: {
        tpd: num(row.trades_per_tradeable_day),
        passes: row.gate_daily === 'passed',
        status: row.gate_daily,
      },
      forward_test: {
        graduated_eval: row.ft_graduated_eval_at != null,
        graduated_pa: row.ft_graduated_pa_at != null,
        forward_score_eval: num(row.ft_forward_score_eval),
        forward_score_pa: num(row.ft_forward_score_pa),
        sim_trade_count: num(row.ft_sim_trade_count),
        status: row.gate_forward_test,
      },
      // null when never deployed ('not_scored'); else true iff a verified seat.
      execution_verified: execStatus === 'not_scored' ? null : execStatus === 'passed',
      news_safe: row.news_safe,
      contract_compatible: row.contract_compatible,
    },
  };
}

/**
 * Gate-aware sort whitelist. Keys are the `sort` query values; values are the
 * raw `candidate_leaderboard` column names. Identifiers are emitted via
 * postgres.js `sql(col)` (escaped) — never string-interpolated.
 */
export const CANDIDATE_SORT_COLUMNS: Record<string, string> = {
  pa_score: 'pa_score',
  eval_score: 'eval_score',
  profit_factor: 'profit_factor',
  max_drawdown: 'max_drawdown',
  trades_per_tradeable_day: 'trades_per_tradeable_day',
  tpd: 'trades_per_tradeable_day',
  session_oos_pvalue: 'session_oos_pvalue',
  oos_trade_count: 'oos_trade_count',
  live_seat_count: 'live_seat_count',
  winner_name: 'winner_name',
};

export const DEFAULT_CANDIDATE_SORT = 'pa_score';
