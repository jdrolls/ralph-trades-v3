-- migrate_2026-06-24_candidate_leaderboard_account_size.sql
--
-- Issue #772 (wave 2/5 of #769) — expose account_size on candidate_leaderboard.
--
-- WHY: the #771 view sources from winner_firm_scores, whose grain is
-- (winner_id, firm, account_size) — but the view neither filtered nor exposed
-- account_size, so the same winner surfaced 2x (50000 + 100000) as rows that
-- are INDISTINGUISHABLE in the view output (identical exposed columns, slightly
-- different scores). Live probe (2026-06-24): 49,795 duplicate (winner_id, firm)
-- groups; at account_size=50000 the grain is clean (0 dups). The legacy
-- /api/categories/firm endpoint already standardizes on account_size = 50000.
--
-- This appends `account_size` as the LAST view column so the #772 candidate
-- endpoint can default-filter to 50000 (one row per winner+firm, matching the
-- issue's stated grain) while still allowing other sizes to be queried, and so
-- /FindStrategy (#769-E) — whose bypass query is account-size-specific — can
-- migrate to this endpoint (acceptance criterion 5).
--
-- SAFETY:
--   * Additive + non-destructive: CREATE OR REPLACE VIEW with the new column
--     APPENDED at the end. Postgres rejects CREATE OR REPLACE VIEW if any
--     existing column is renamed, retyped, reordered, or dropped — so this
--     migration STRUCTURALLY cannot drift the columns #771 established.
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
    -- #772: appended LAST so CREATE OR REPLACE VIEW is accepted (Postgres permits
    -- only end-appended columns; existing columns are structurally unchanged).
    account_size
FROM base;

COMMENT ON COLUMN candidate_leaderboard.account_size IS
    'Issue #772: winner_firm_scores.account_size. The view grain is one row per
     (winner_id, firm, account_size); the #772 API defaults to account_size=50000
     (the legacy firm-leaderboard convention) so the default grain is one row per
     (winner_id, firm).';

-- Structural self-verify: confirm the view exists AND now exposes account_size.
DO $$
DECLARE
    has_view boolean;
    has_account_size boolean;
BEGIN
    SELECT EXISTS (
        SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
         WHERE c.relkind = 'v' AND c.relname = 'candidate_leaderboard'
           AND n.nspname = current_schema()
    ) INTO has_view;
    IF NOT has_view THEN
        RAISE EXCEPTION 'candidate_leaderboard view missing after CREATE OR REPLACE';
    END IF;

    SELECT EXISTS (
        SELECT 1 FROM information_schema.columns
         WHERE table_name = 'candidate_leaderboard' AND column_name = 'account_size'
    ) INTO has_account_size;
    IF NOT has_account_size THEN
        RAISE EXCEPTION 'candidate_leaderboard.account_size column was not added';
    END IF;

    RAISE NOTICE 'candidate_leaderboard.account_size self-verify OK';
END $$;

COMMIT;
