-- #723 — activate guarded instrument/archetype execution-fidelity inheritance.
--
-- This is a NEW unattended write path to live_strategies. The caller may promote
-- exactly one role='bench' + enabled + verifying row, and only when the current
-- live archetype verdict and the exact same-run shadow decision both authorize it.
-- Strategy alpha remains winner-specific via winners.edge_status='edge_validated'.
-- Execution fidelity is reusable only inside the exact archetype_key, whose first
-- segment is the instrument root.

BEGIN;

CREATE TABLE IF NOT EXISTS archetype_verdicts (
    archetype_key                 text PRIMARY KEY,
    status                        text NOT NULL CHECK (status IN ('archetype_verified','archetype_unverified')),
    pooled_matched                integer NOT NULL,
    pooled_t0                     integer NOT NULL,
    pooled_regimes                integer NOT NULL,
    distinct_seats                integer NOT NULL,
    verified_seats                integer NOT NULL,
    every_contributor_t0_zero     boolean NOT NULL,
    source_run_at                 timestamp without time zone NOT NULL,
    reason                        text,
    updated_at                    timestamp without time zone NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_archetype_verdicts_verified
    ON archetype_verdicts (updated_at DESC)
    WHERE status = 'archetype_verified';

-- Provenance must not survive a later verification-state revocation. Keeping
-- this as a trigger covers every guarded demotion path (including the already
-- deployed #989 function) without rewriting a historical migration.
CREATE OR REPLACE FUNCTION revoke_inherited_execution_provenance()
RETURNS trigger AS $$
BEGIN
    IF OLD.execution_status = 'execution_verified'
       AND NEW.execution_status <> 'execution_verified'
       AND OLD.inherited_status = 'inherited_from_archetype' THEN
        NEW.inherited_status := 'inheritance_revoked';
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_revoke_inherited_execution_provenance ON live_strategies;
CREATE TRIGGER trg_revoke_inherited_execution_provenance
    BEFORE UPDATE OF execution_status ON live_strategies
    FOR EACH ROW EXECUTE FUNCTION revoke_inherited_execution_provenance();

CREATE OR REPLACE FUNCTION inherit_archetype_bench_strategy(
    p_id             integer,
    p_archetype_key  text,
    p_source_run_at  timestamp without time zone,
    p_actor          text DEFAULT NULL
) RETURNS TABLE(id integer, promoted boolean, reason text) AS $$
DECLARE
    v_open integer;
    v_winner uuid;
BEGIN
    IF p_id IS NULL OR NULLIF(p_archetype_key, '') IS NULL OR p_source_run_at IS NULL THEN
        RAISE EXCEPTION 'inherit_archetype_bench_strategy: id, archetype_key, and source_run_at are required';
    END IF;

    -- Shared single-writer lock used by position opens, promotion, and demotion.
    PERFORM pg_advisory_xact_lock(1163218053);

    -- Pin the current seat identity for the remainder of the transaction. The
    -- shadow authorization must belong to this exact winner, not merely a reused
    -- live_strategy id.
    SELECT ls.winner_id INTO v_winner
      FROM live_strategies ls
     WHERE ls.id = p_id
     FOR UPDATE;
    IF v_winner IS NULL THEN
        id := p_id; promoted := false; reason := 'skipped: seat not found';
        RETURN NEXT; RETURN;
    END IF;

    -- Re-prove the pooled verdict inside the database. Status alone is not trusted.
    IF NOT EXISTS (
        SELECT 1
          FROM archetype_verdicts av
         WHERE av.archetype_key = p_archetype_key
           AND av.source_run_at = p_source_run_at
           AND av.status = 'archetype_verified'
           AND av.pooled_matched >= 20
           AND av.pooled_regimes >= 2
           AND av.distinct_seats >= 3
           AND av.verified_seats >= 3
           AND av.pooled_t0 = 0
           AND av.every_contributor_t0_zero = true
    ) THEN
        id := p_id; promoted := false;
        reason := 'skipped: current pooled archetype verdict is absent or below the guarded floor';
        RETURN NEXT; RETURN;
    END IF;

    -- Bind the write to this producer run's exact per-seat decision. This prevents
    -- a caller typo from assigning a seat to a different instrument/archetype.
    IF NOT EXISTS (
        SELECT 1
          FROM archetype_shadow_verdicts sv
         WHERE sv.run_at = p_source_run_at
           AND sv.live_strategy_id = p_id
           AND sv.winner_id = v_winner
           AND sv.archetype_key = p_archetype_key
           AND sv.archetype_status = 'archetype_verified'
           AND sv.inherited_status = 'inherit_execution_verified'
           AND sv.seat_edge_status = 'edge_validated'
           AND COALESCE(sv.seat_t0, 0) = 0
           AND COALESCE(sv.seat_matched, 0) >= 5
    ) THEN
        id := p_id; promoted := false;
        reason := 'skipped: exact same-run per-seat inheritance decision is absent';
        RETURN NEXT; RETURN;
    END IF;

    SELECT count(*) INTO v_open
      FROM live_positions lp
     WHERE lp.live_strategy_id = p_id
       AND lp.closed_at IS NULL;
    IF v_open > 0 THEN
        id := p_id; promoted := false;
        reason := format('deferred: %s open position(s)', v_open);
        RETURN NEXT; RETURN;
    END IF;

    UPDATE live_strategies ls
       SET execution_status = 'execution_verified',
           execution_verified_at = now(),
           archetype_key = p_archetype_key,
           archetype_status = 'archetype_verified',
           inherited_status = 'inherited_from_archetype',
           fail_reason = NULL,
           updated_at = now()
      FROM winners w
     WHERE ls.id = p_id
       AND w.id = ls.winner_id
       AND ls.winner_id = v_winner
       AND w.edge_status = 'edge_validated'
       AND ls.role = 'bench'
       AND ls.is_enabled = true
       AND ls.execution_status = 'verifying'
       AND ls.archetype_key = p_archetype_key
       AND COALESCE(ls.t0_count, 0) = 0
       AND COALESCE(ls.matched_trades, 0) >= 5
       AND COALESCE(ls.regime_buckets_covered, 0) >= 1
       AND NOT EXISTS (
             SELECT 1 FROM live_positions lp
              WHERE lp.live_strategy_id = ls.id AND lp.closed_at IS NULL
       );

    id := p_id;
    promoted := FOUND;
    reason := CASE WHEN FOUND
        THEN format('inherited execution fidelity from %s by %s', p_archetype_key, COALESCE(NULLIF(p_actor,''),'unknown'))
        ELSE 'skipped: seat failed guarded role/status/edge/evidence conditions at write time'
    END;
    RETURN NEXT;
END;
$$ LANGUAGE plpgsql;

DO $$
DECLARE fn_src text;
BEGIN
    SELECT pg_get_functiondef('inherit_archetype_bench_strategy(integer,text,timestamp without time zone,text)'::regprocedure)
      INTO fn_src;
    IF fn_src NOT LIKE '%pg_advisory_xact_lock(1163218053)%'
       OR fn_src NOT LIKE '%archetype_shadow_verdicts%'
       OR fn_src NOT LIKE '%edge_status = ''edge_validated''%'
       OR fn_src NOT LIKE '%closed_at IS NULL%'
       OR fn_src NOT LIKE '%execution_status = ''verifying''%' THEN
        RAISE EXCEPTION '#723 migration FAILED structural guard verification';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_trigger
         WHERE tgrelid = 'live_strategies'::regclass
           AND tgname = 'trg_revoke_inherited_execution_provenance'
           AND NOT tgisinternal
    ) THEN
        RAISE EXCEPTION '#723 migration FAILED provenance-revocation trigger verification';
    END IF;
    RAISE NOTICE '#723 migration OK — live archetype verdicts + guarded one-seat inheritance writer installed';
END $$;

COMMIT;
