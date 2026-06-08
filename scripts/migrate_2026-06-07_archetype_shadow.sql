-- Idempotent, additive, read-by-nothing shadow table for #524 §16.
-- Flag-OFF migration: creates only archetype_shadow_verdicts and its indexes.

CREATE TABLE IF NOT EXISTS archetype_shadow_verdicts (
    id bigserial PRIMARY KEY,
    run_at timestamp without time zone NOT NULL DEFAULT now(),
    archetype_key text NOT NULL,
    live_strategy_id integer NOT NULL,
    winner_id uuid,
    instrument_root text,
    entry_mechanic text,
    bracket_band text,
    contract_scale text,
    pooled_matched integer,
    pooled_t0 integer,
    pooled_t1 integer,
    pooled_t2 integer,
    pooled_regimes integer,
    distinct_seats integer,
    pooled_t1_rate numeric,
    archetype_status text,
    seat_matched integer,
    seat_t0 integer,
    seat_t1 integer,
    seat_t1_rate numeric,
    seat_execution_status text,
    seat_edge_status text,
    inherited_status text,
    inherit_reason text,
    gold_gated boolean DEFAULT false,
    soak_outcome text
);

CREATE INDEX IF NOT EXISTS idx_archetype_shadow_verdicts_archetype_key
    ON archetype_shadow_verdicts (archetype_key);

CREATE INDEX IF NOT EXISTS idx_archetype_shadow_verdicts_live_strategy_id
    ON archetype_shadow_verdicts (live_strategy_id);

CREATE INDEX IF NOT EXISTS idx_archetype_shadow_verdicts_run_at
    ON archetype_shadow_verdicts (run_at);

DO $$
BEGIN
    IF to_regclass('public.archetype_shadow_verdicts') IS NOT NULL THEN
        RAISE NOTICE 'archetype_shadow_verdicts exists for #524 §16 shadow phase';
    ELSE
        RAISE EXCEPTION 'archetype_shadow_verdicts was not created';
    END IF;
END $$;
