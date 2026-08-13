-- Issue #1580: durable provenance for automatic eval protective takes.
--
-- The executor may flatten from a transient net-liq estimate, but only a fresh
-- post-flatten NinjaTrader CashValue may graduate the eval.  This ledger keeps
-- the pending gate durable across executor restarts and records exactly which
-- strategies an automatic pass disabled so a false pass can be reversed
-- without enabling unrelated seats.

BEGIN;

CREATE TABLE IF NOT EXISTS eval_auto_transitions (
    id                      BIGSERIAL PRIMARY KEY,
    account_id              INTEGER NOT NULL REFERENCES prop_farm_accounts(id),
    sim_account_id          INTEGER,
    trigger_strategy_id     INTEGER REFERENCES live_strategies(id),
    source                  TEXT NOT NULL,
    state                   TEXT NOT NULL,
    trigger_net_liq         NUMERIC(14,2),
    target_balance          NUMERIC(14,2) NOT NULL,
    pre_trigger_snapshot_id BIGINT,
    settled_snapshot_id     BIGINT,
    settled_cash            NUMERIC(14,2),
    disabled_strategy_ids   INTEGER[] NOT NULL DEFAULT '{}',
    reenabled_strategy_ids  INTEGER[] NOT NULL DEFAULT '{}',
    pass_txid               BIGINT,
    triggered_at            TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    flatten_confirmed_at    TIMESTAMPTZ,
    passed_at               TIMESTAMPTZ,
    completed_at            TIMESTAMPTZ,
    failure_reason          TEXT,
    created_at              TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at              TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT eval_auto_transitions_source_chk CHECK (
        source IN ('executor_protective_take', 'eval_threshold_monitor')
    ),
    CONSTRAINT eval_auto_transitions_state_chk CHECK (
        state IN (
            'flattening', 'awaiting_settlement', 'released_below_target',
            'passed', 'flatten_failed', 'reconciled_below_target'
        )
    )
);

CREATE INDEX IF NOT EXISTS idx_eval_auto_transitions_account
    ON eval_auto_transitions (account_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_eval_auto_transitions_sim_state
    ON eval_auto_transitions (sim_account_id, state);
CREATE UNIQUE INDEX IF NOT EXISTS uq_eval_auto_transition_pending_account
    ON eval_auto_transitions (account_id)
    WHERE state IN ('flattening', 'awaiting_settlement');
CREATE UNIQUE INDEX IF NOT EXISTS uq_eval_auto_transition_unreconciled_pass
    ON eval_auto_transitions (account_id)
    WHERE state = 'passed';

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
          FROM pg_constraint
         WHERE conrelid = 'eval_auto_transitions'::regclass
           AND conname = 'eval_auto_transitions_state_chk'
    ) THEN
        RAISE EXCEPTION 'eval_auto_transitions migration failed: state constraint missing';
    END IF;
    IF NOT EXISTS (
        SELECT 1
          FROM pg_indexes
         WHERE schemaname = 'public'
           AND indexname = 'uq_eval_auto_transition_pending_account'
    ) THEN
        RAISE EXCEPTION 'eval_auto_transitions migration failed: pending uniqueness missing';
    END IF;
END $$;

COMMIT;
