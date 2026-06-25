-- migrate_2026-06-24_candidate_leaderboard_display_metrics.sql
--
-- Issue #780 (follow-up to #775 / dora-cc#354) — expose pass_rate / avg_days /
-- scored_at on candidate_leaderboard for the FindStrategy NY-tier display.
--
-- WHY: the #775 FindStrategy migration onto /api/leaderboard/candidates (#772)
-- dropped 3 display-only columns from the NY-validated tier because the endpoint
-- does not carry them — FindStrategy renders pass_rate / avg_days / scored_at as
-- "—". This appends the underlying winner_firm_scores columns so dora-cc's
-- Recommend.ts mapCandidateEntries can populate best_pass_rate / avg_days and the
-- #766 scored_at staleness badge from the endpoint instead of placeholders.
--
-- Display-only (P2/P3): selection + deploy SQL are unaffected (they use score +
-- gates + winners-table fields), so this is cosmetic — but the #766 scored_at
-- staleness badge was a deploy-safety diagnostic worth restoring.
--
-- Columns added (all from winner_firm_scores, verified present on dora prod
-- 2026-06-24 via information_schema.columns):
--   eval_pass_rate     double precision  -- eval-tier pass rate
--   pa_survival_rate   double precision  -- PA-tier survival rate
--   eval_avg_days      double precision  -- eval-tier avg days
--   pa_avg_cycles      double precision  -- PA-tier avg payout cycles
--   scored_at          timestamp         -- #766 staleness badge timestamp
--
-- SAFETY:
--   * Additive + non-destructive: CREATE OR REPLACE VIEW with the new columns
--     APPENDED at the end (after account_size, the #772 last column). Postgres
--     rejects CREATE OR REPLACE VIEW if any existing column is renamed, retyped,
--     reordered, or dropped — so this migration STRUCTURALLY cannot drift the
--     columns #771/#772 established.
--   * Read-only: no business rows inserted/updated/deleted; no DROP VIEW (no
--     window where the view is absent for concurrent readers).
--   * Idempotent: CREATE OR REPLACE is safe to re-run.
--   * The function current_session_grid_version() from #771 is reused unchanged.

\set ON_ERROR_STOP on

BEGIN;

CREATE OR REPLACE VIEW candidate_leaderboard AS
WITH live_agg AS (
    SELECT
        ls.winner_id,
        COUNT(*)::integer AS live_seat_count,
        BOOL_OR(ls.execution_status = 'execution_verified') AS any_execution_verified,
        BOOL_OR(ls.execution_status IN ('exec_failed', 'quarantined')) AS any_failed_or_quarantined
    FROM live_strategies ls
    GROUP BY ls.winner_id
),
selected_ftb AS (
    SELECT DISTINCT ON (ftb.winner_id)
        ftb.winner_id,
        ftb.graduated_eval_at AS ft_graduated_eval_at,
        ftb.graduated_pa_at AS ft_graduated_pa_at,
        ftb.forward_score_eval AS ft_forward_score_eval,
        ftb.forward_score_pa AS ft_forward_score_pa,
        ftb.sim_trade_count AS ft_sim_trade_count,
        ftb.status AS ft_status
    FROM forward_test_bench ftb
    ORDER BY
        ftb.winner_id,
        (ftb.status IS DISTINCT FROM 'retired' AND ftb.status IS DISTINCT FROM 'failed') DESC,
        ftb.enrolled_at DESC
),
base AS (
    SELECT
        w.id AS winner_id,
        wfs.firm,
        w.name AS winner_name,
        w.strategy_type_id,
        w.instrument_id,
        w.winner_mode,
        r.profit_factor,
        r.max_drawdown,
        w.best_session,
        w.session_verdict_kind,
        w.session_grid_version,
        w.session_oos_pvalue,
        w.oos_trade_count,
        w.trades_per_tradeable_day,
        wfs.news_safe,
        wfs.news_pct_pnl,
        wfs.contract_compatible,
        wfs.eval_score,
        wfs.pa_score,
        wfs.account_size,
        wfs.eval_pass_rate,
        wfs.pa_survival_rate,
        wfs.eval_avg_days,
        wfs.pa_avg_cycles,
        wfs.scored_at,
        ftb.ft_graduated_eval_at,
        ftb.ft_graduated_pa_at,
        ftb.ft_forward_score_eval,
        ftb.ft_forward_score_pa,
        ftb.ft_sim_trade_count,
        ftb.ft_status,
        COALESCE(la.live_seat_count, 0)::integer AS live_seat_count,
        current_session_grid_version() AS current_grid_version,
        (w.session_grid_version IS DISTINCT FROM current_session_grid_version()) AS stale_session,
        (ftb.winner_id IS NOT NULL) AS has_forward_test_row,
        (la.winner_id IS NOT NULL) AS has_live_seat,
        COALESCE(la.any_execution_verified, false) AS any_execution_verified,
        COALESCE(la.any_failed_or_quarantined, false) AS any_failed_or_quarantined
    FROM winner_firm_scores wfs
    JOIN winners w ON w.id = wfs.winner_id
    JOIN runs r ON r.id = w.run_id
    LEFT JOIN live_agg la ON la.winner_id = w.id
    LEFT JOIN selected_ftb ftb ON ftb.winner_id = w.id
    WHERE w.status != 'disqualified'
)
SELECT
    winner_id,
    firm,
    winner_name,
    strategy_type_id,
    instrument_id,
    winner_mode,
    profit_factor,
    max_drawdown,
    best_session,
    session_verdict_kind,
    session_grid_version,
    session_oos_pvalue,
    oos_trade_count,
    trades_per_tradeable_day,
    news_safe,
    news_pct_pnl,
    contract_compatible,
    eval_score,
    pa_score,
    ft_graduated_eval_at,
    ft_graduated_pa_at,
    ft_forward_score_eval,
    ft_forward_score_pa,
    ft_sim_trade_count,
    ft_status,
    live_seat_count,
    current_grid_version,
    stale_session,
    CASE
        WHEN session_verdict_kind IS NULL THEN 'not_scored'
        WHEN session_verdict_kind = 'discovered' AND stale_session IS FALSE THEN 'passed'
        WHEN session_verdict_kind = 'discovered' AND stale_session IS TRUE THEN 'pending'
        ELSE 'failed'
    END AS gate_session,
    CASE
        WHEN trades_per_tradeable_day IS NULL THEN 'not_scored'
        WHEN trades_per_tradeable_day >= 1.0 THEN 'passed'
        ELSE 'failed'
    END AS gate_daily,
    CASE
        WHEN has_forward_test_row IS FALSE THEN 'not_scored'
        WHEN ft_graduated_eval_at IS NOT NULL OR ft_graduated_pa_at IS NOT NULL THEN 'passed'
        ELSE 'pending'
    END AS gate_forward_test,
    CASE
        WHEN has_live_seat IS FALSE THEN 'not_scored'
        WHEN any_execution_verified IS TRUE THEN 'passed'
        WHEN any_failed_or_quarantined IS TRUE THEN 'failed'
        ELSE 'pending'
    END AS gate_execution_verified,
    CASE
        WHEN news_safe IS NULL THEN 'not_scored'
        WHEN news_safe THEN 'passed'
        ELSE 'failed'
    END AS gate_news_safe,
    CASE
        WHEN contract_compatible IS NULL THEN 'not_scored'
        WHEN contract_compatible THEN 'passed'
        ELSE 'failed'
    END AS gate_contract_compatible,
    -- #772: account_size (kept in its established position).
    account_size,
    -- #780: display-only metrics appended LAST so CREATE OR REPLACE VIEW is
    -- accepted (Postgres permits only end-appended columns; existing columns are
    -- structurally unchanged). FindStrategy's NY-tier display + the #766
    -- scored_at staleness badge read these; selection/deploy SQL does not.
    eval_pass_rate,
    pa_survival_rate,
    eval_avg_days,
    pa_avg_cycles,
    scored_at
FROM base;

COMMENT ON COLUMN candidate_leaderboard.eval_pass_rate IS
    'Issue #780: winner_firm_scores.eval_pass_rate. Display-only (FindStrategy
     pass_rate, eval tier); not used by selection/deploy SQL.';
COMMENT ON COLUMN candidate_leaderboard.pa_survival_rate IS
    'Issue #780: winner_firm_scores.pa_survival_rate. Display-only (FindStrategy
     pass_rate, PA tier); not used by selection/deploy SQL.';
COMMENT ON COLUMN candidate_leaderboard.eval_avg_days IS
    'Issue #780: winner_firm_scores.eval_avg_days. Display-only (FindStrategy
     avg_days, eval tier); not used by selection/deploy SQL.';
COMMENT ON COLUMN candidate_leaderboard.pa_avg_cycles IS
    'Issue #780: winner_firm_scores.pa_avg_cycles. Display-only (FindStrategy
     avg_days, PA tier); not used by selection/deploy SQL.';
COMMENT ON COLUMN candidate_leaderboard.scored_at IS
    'Issue #780: winner_firm_scores.scored_at — the #766 staleness-badge
     timestamp. Display/diagnostic only; not used by selection/deploy SQL.';

-- Structural self-verify: confirm the view exists AND now exposes all 5 columns.
DO $$
DECLARE
    has_view boolean;
    missing text;
BEGIN
    SELECT EXISTS (
        SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
         WHERE c.relkind = 'v' AND c.relname = 'candidate_leaderboard'
           AND n.nspname = current_schema()
    ) INTO has_view;
    IF NOT has_view THEN
        RAISE EXCEPTION 'candidate_leaderboard view missing after CREATE OR REPLACE';
    END IF;

    SELECT string_agg(col, ', ') INTO missing
    FROM unnest(ARRAY[
        'eval_pass_rate','pa_survival_rate','eval_avg_days','pa_avg_cycles','scored_at'
    ]) AS col
    WHERE NOT EXISTS (
        SELECT 1 FROM information_schema.columns
         WHERE table_name = 'candidate_leaderboard' AND column_name = col
    );
    IF missing IS NOT NULL THEN
        RAISE EXCEPTION 'candidate_leaderboard missing #780 columns: %', missing;
    END IF;

    RAISE NOTICE 'candidate_leaderboard #780 display-metrics self-verify OK';
END $$;

COMMIT;
