-- ============================================================================
-- v5.2.0_forward_test_bench.sql
-- Forward-Test Bench Pipeline — F1 schema migration
-- Source spec: docs/forward-testing/PRD.md §7.1
-- Source ISA: ~/.claude/PAI/MEMORY/WORK/20260514-forward-testing-pipeline-design/ISA.md
-- Satisfies: ISC-1..5, 20, 39, 49, 53 of the design ISA
-- ============================================================================

BEGIN;

-- ===== F1.1: sim_accounts.role column ======================================
ALTER TABLE sim_accounts
    ADD COLUMN role VARCHAR(20) NOT NULL DEFAULT 'copy_master'
        CHECK (role IN ('copy_master','bench','test','retired'));

-- Backfill (verified safe via pre-apply probe — zero SimRalph-N linked to pa_active/funded):
--   SimCT-{firm}-N           → 'copy_master'  (already the default; explicit for clarity)
--   First Demo Test          → 'test'
--   SimRalph-test            → 'test'
--   SimRalph-N (N <> 'test') → 'bench'
UPDATE sim_accounts SET role = 'test'         WHERE name IN ('First Demo Test','SimRalph-test');
UPDATE sim_accounts SET role = 'copy_master'  WHERE name LIKE 'SimCT-%';
UPDATE sim_accounts SET role = 'bench'        WHERE name LIKE 'SimRalph-%' AND name <> 'SimRalph-test';

CREATE INDEX idx_sim_accounts_role ON sim_accounts(role);

-- ===== F1.2: forward_test_config (per-firm bench sizing) ===================
CREATE TABLE forward_test_config (
    firm                VARCHAR(50) PRIMARY KEY,
    target_bench_size   INTEGER NOT NULL DEFAULT 5,
    target_pa_slots     INTEGER NOT NULL DEFAULT 3,
    target_eval_slots   INTEGER NOT NULL DEFAULT 2,
    enabled             BOOLEAN NOT NULL DEFAULT true,
    notes               TEXT,
    created_at          TIMESTAMP DEFAULT now(),
    updated_at          TIMESTAMP DEFAULT now(),
    CONSTRAINT bench_slot_split_check
        CHECK (target_pa_slots + target_eval_slots <= target_bench_size)
);

INSERT INTO forward_test_config (firm, target_bench_size, target_pa_slots, target_eval_slots) VALUES
    ('apex',     5, 3, 2),
    ('tradeify', 5, 3, 2),
    ('mffu',     5, 3, 2),
    ('lucid',    5, 3, 2),
    ('bulenox',  5, 3, 2),
    ('goat',     5, 3, 2);

-- ===== F1.3: forward_test_bench (the canonical bench table) ================
CREATE TABLE forward_test_bench (
    id              SERIAL PRIMARY KEY,
    winner_id       UUID    NOT NULL REFERENCES winners(id)            ON DELETE RESTRICT,
    firm            VARCHAR(50) NOT NULL REFERENCES forward_test_config(firm) ON DELETE RESTRICT,
    sim_account_id  INTEGER NOT NULL REFERENCES sim_accounts(id)       ON DELETE RESTRICT,

    -- Lifecycle status
    status          VARCHAR(20) NOT NULL DEFAULT 'testing',
        -- testing | graduated | retired | failed | re_evaluate

    -- Per-phase forward scores (single seat scores both phases independently)
    forward_score_pa    NUMERIC(6,3),
    forward_score_eval  NUMERIC(6,3),
    graduated_pa_at     TIMESTAMP,
    graduated_eval_at   TIMESTAMP,

    -- Backtest snapshots taken AT ENROLLMENT (immutable — ISC-39 of design ISA)
    backtest_expectancy_per_trade      NUMERIC(12,4) NOT NULL,
    backtest_pa_score_at_enrollment    NUMERIC(12,2),
    backtest_eval_score_at_enrollment  NUMERIC(12,2),
    backtest_training_end_date         DATE NOT NULL,
    expected_weekly_trades             NUMERIC(6,2),

    -- Forward-test observation state (populated by refresh_bench.ts)
    sim_trade_count             INTEGER NOT NULL DEFAULT 0,
    sim_session_count           INTEGER NOT NULL DEFAULT 0,
    sim_eligible_session_count  INTEGER NOT NULL DEFAULT 0,
    last_fill_at                TIMESTAMP,
    quarantine_events           INTEGER NOT NULL DEFAULT 0,
    dll_breaches                INTEGER NOT NULL DEFAULT 0,

    -- Lifecycle timestamps
    enrolled_at          TIMESTAMP NOT NULL DEFAULT now(),
    retired_at           TIMESTAMP,
    upstream_demoted_at  TIMESTAMP,
    retire_reason        VARCHAR(50),
        -- decay | timeout | rule_violation | quarantine | upstream_demoted | rotated_out

    CONSTRAINT bench_status_chk
        CHECK (status IN ('testing','graduated','retired','failed','re_evaluate')),
    CONSTRAINT bench_retire_reason_chk
        CHECK (retire_reason IS NULL OR retire_reason IN
              ('decay','timeout','rule_violation','quarantine','upstream_demoted','rotated_out')),
    CONSTRAINT bench_terminal_has_reason
        CHECK ((status IN ('retired','failed')) = (retire_reason IS NOT NULL))
);

-- One active (testing | graduated) row per (winner, firm). Allows re-enrollment after retirement.
CREATE UNIQUE INDEX idx_bench_unique_active
    ON forward_test_bench (winner_id, firm)
    WHERE status IN ('testing','graduated');

-- One bench strategy per sim master (prevents quarantine cascade — ISC-53)
CREATE UNIQUE INDEX idx_bench_one_per_master
    ON forward_test_bench (sim_account_id)
    WHERE status IN ('testing','graduated');

CREATE INDEX idx_bench_firm_status       ON forward_test_bench(firm, status);
CREATE INDEX idx_bench_winner            ON forward_test_bench(winner_id);
CREATE INDEX idx_bench_status_enrolled   ON forward_test_bench(status, enrolled_at);

-- ===== F1.4: bench_bypass_log (every --bypass-bench writes here) ===========
CREATE TABLE bench_bypass_log (
    id                   SERIAL PRIMARY KEY,
    operator             VARCHAR(50) NOT NULL,                  -- 'jonathan' | 'cron' | <agent-id>
    reason               TEXT NOT NULL,
    winner_id            UUID NOT NULL REFERENCES winners(id),
    firm                 VARCHAR(50) NOT NULL,
    phase                VARCHAR(10) NOT NULL,                  -- 'eval' | 'pa'
    target_account_name  VARCHAR(100),                          -- prop_farm_accounts.account_name this bypass enabled
    bypassed_at          TIMESTAMP NOT NULL DEFAULT now(),
    CONSTRAINT bypass_phase_chk CHECK (phase IN ('eval','pa'))
);

CREATE INDEX idx_bypass_log_firm_time ON bench_bypass_log(firm, bypassed_at DESC);

-- ===== F1.5: hard invariant — bench masters never link to real accounts ====
-- (ISC-20 of design ISA)
CREATE OR REPLACE FUNCTION block_real_account_on_bench_master()
RETURNS TRIGGER AS $$
DECLARE
    sim_role VARCHAR(20);
BEGIN
    SELECT role INTO sim_role FROM sim_accounts WHERE id = NEW.sim_account_id;
    IF sim_role = 'bench'
       AND NEW.status IN ('eval','eval_passed','pa_pending','pa_active','funded') THEN
        RAISE EXCEPTION 'Cannot assign bench master (sim_account_id=%) to real prop firm account (status=%)',
            NEW.sim_account_id, NEW.status;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS prop_farm_accounts_block_bench_master ON prop_farm_accounts;
CREATE TRIGGER prop_farm_accounts_block_bench_master
    BEFORE INSERT OR UPDATE OF status, sim_account_id ON prop_farm_accounts
    FOR EACH ROW
    EXECUTE FUNCTION block_real_account_on_bench_master();

COMMIT;

-- ===== Verification probe (run AFTER apply) ================================
--   SELECT
--       (SELECT COUNT(*) FROM forward_test_config)                     AS firms,           -- expect 6
--       (SELECT COUNT(*) FROM sim_accounts WHERE role = 'bench')       AS bench_seats,     -- expect 20 (SimRalph-1..20 ex -test)
--       (SELECT COUNT(*) FROM sim_accounts WHERE role = 'copy_master') AS copy_masters,    -- expect ~9 (SimCT-*)
--       (SELECT COUNT(*) FROM sim_accounts WHERE role = 'test')        AS test_seats,      -- expect 2 (First Demo Test, SimRalph-test)
--       (SELECT COUNT(*) FROM information_schema.tables
--          WHERE table_name IN ('forward_test_bench','forward_test_config','bench_bypass_log'))
--           AS new_tables;                                                                  -- expect 3
