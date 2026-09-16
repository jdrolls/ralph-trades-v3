-- Issue #1935 — archive two PA winners whose discovery provenance is absent.
--
-- This is an attended, exact-manifest repair.  It changes only winners.status,
-- winners.assignment_eligible, and winners.assignment_ineligible_reason.  In
-- particular it does not mint a boundary, alter an edge verdict/appeal, or
-- write to runs.  Apply as the database owner after reviewing the manifest.
\set ON_ERROR_STOP on

BEGIN;
SET LOCAL lock_timeout = '3s';
SET LOCAL statement_timeout = '30s';
SET LOCAL search_path = public, pg_temp;

CREATE TABLE IF NOT EXISTS issue_1935_winner_archive_receipts (
    winner_id uuid PRIMARY KEY REFERENCES winners(id),
    run_id uuid NOT NULL REFERENCES runs(id),
    reason text NOT NULL,
    source_evidence jsonb NOT NULL CHECK (jsonb_typeof(source_evidence) = 'object'),
    before_winner jsonb NOT NULL CHECK (jsonb_typeof(before_winner) = 'object'),
    after_winner jsonb NOT NULL CHECK (jsonb_typeof(after_winner) = 'object'),
    before_run jsonb NOT NULL CHECK (jsonb_typeof(before_run) = 'object'),
    after_run jsonb NOT NULL CHECK (jsonb_typeof(after_run) = 'object'),
    changed_fields text[] NOT NULL,
    applied_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    applied_by name NOT NULL DEFAULT current_user,
    applied_txid bigint NOT NULL DEFAULT txid_current(),
    CONSTRAINT issue_1935_reason_chk CHECK (reason = 'missing immutable discovery provenance'),
    CONSTRAINT issue_1935_changed_fields_chk CHECK (
        changed_fields = ARRAY['assignment_eligible', 'assignment_ineligible_reason', 'status']::text[]
    )
);

CREATE OR REPLACE FUNCTION issue_1935_receipts_immutable()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'issue #1935 receipts are immutable';
END;
$$;
DROP TRIGGER IF EXISTS trg_issue_1935_receipts_immutable ON issue_1935_winner_archive_receipts;
CREATE TRIGGER trg_issue_1935_receipts_immutable
BEFORE UPDATE OR DELETE ON issue_1935_winner_archive_receipts
FOR EACH ROW EXECUTE FUNCTION issue_1935_receipts_immutable();
DROP TRIGGER IF EXISTS trg_issue_1935_receipts_no_truncate ON issue_1935_winner_archive_receipts;
CREATE TRIGGER trg_issue_1935_receipts_no_truncate
BEFORE TRUNCATE ON issue_1935_winner_archive_receipts
FOR EACH STATEMENT EXECUTE FUNCTION issue_1935_receipts_immutable();

DO $$
DECLARE
    receipt_count integer;
    changed integer;
    v_w record;
    v_r record;
    expected_reason constant text := 'missing immutable discovery provenance';
BEGIN
    PERFORM pg_advisory_xact_lock(1935);
    LOCK TABLE winners IN SHARE ROW EXCLUSIVE MODE;
    LOCK TABLE runs IN SHARE MODE;

    SELECT count(*) INTO receipt_count FROM issue_1935_winner_archive_receipts;
    IF receipt_count > 0 THEN
        IF receipt_count <> 2
           OR (SELECT array_agg(winner_id ORDER BY winner_id)
                 FROM issue_1935_winner_archive_receipts)
              IS DISTINCT FROM ARRAY[
                '67444abc-e955-495c-80f3-9f782f9be53b'::uuid,
                'd8850bb7-4085-40c5-b52e-8184ca5cad4e'::uuid
              ] THEN
            RAISE EXCEPTION '#1935 refused: prior receipt set is not exactly the two-row manifest';
        END IF;

        IF EXISTS (
            SELECT 1
              FROM issue_1935_winner_archive_receipts q
              JOIN winners w ON w.id = q.winner_id
             WHERE w.status IS DISTINCT FROM 'archived'
                OR w.assignment_eligible IS DISTINCT FROM false
                OR w.assignment_ineligible_reason IS DISTINCT FROM expected_reason
                OR (to_jsonb(w) - ARRAY['status','assignment_eligible','assignment_ineligible_reason'])
                   IS DISTINCT FROM (q.before_winner - ARRAY['status','assignment_eligible','assignment_ineligible_reason'])
        ) THEN
            RAISE EXCEPTION '#1935 refused: applied winner state drifted since receipt';
        END IF;
        IF EXISTS (
            SELECT 1 FROM issue_1935_winner_archive_receipts q
             WHERE q.before_run IS DISTINCT FROM q.after_run
                OR q.reason IS DISTINCT FROM expected_reason
        ) THEN
            RAISE EXCEPTION '#1935 refused: receipt contains run mutation or reason drift';
        END IF;
        IF EXISTS (
            SELECT 1 FROM issue_1935_winner_archive_receipts q
            LEFT JOIN runs r ON r.id = q.run_id AND r.optimization_mode = 'pa'
            WHERE to_jsonb(r) IS DISTINCT FROM q.before_run
               OR EXISTS (SELECT 1 FROM live_strategies WHERE winner_id = q.winner_id)
               OR EXISTS (SELECT 1 FROM forward_test_bench WHERE winner_id = q.winner_id)
               OR EXISTS (SELECT 1 FROM run_trade_artifacts WHERE run_id = q.run_id)
        ) THEN RAISE EXCEPTION '#1935 refused: source run or occupancy drifted since receipt'; END IF;
        RAISE NOTICE '#1935 idempotent: exact two-row archive already applied';
        RETURN;
    END IF;

    IF (SELECT count(*) FROM winners WHERE id IN (
        '67444abc-e955-495c-80f3-9f782f9be53b'::uuid,
        'd8850bb7-4085-40c5-b52e-8184ca5cad4e'::uuid)) <> 2 THEN
        RAISE EXCEPTION '#1935 refused: exact two winners are not both present';
    END IF;

    FOR v_w IN
        SELECT * FROM winners WHERE id IN (
            '67444abc-e955-495c-80f3-9f782f9be53b'::uuid,
            'd8850bb7-4085-40c5-b52e-8184ca5cad4e'::uuid
        ) ORDER BY id FOR UPDATE
    LOOP
        SELECT * INTO v_r FROM runs WHERE id = v_w.run_id AND optimization_mode = 'pa' FOR UPDATE;
        IF NOT FOUND THEN RAISE EXCEPTION '#1935 refused: winner % run is missing', v_w.id; END IF;
        IF v_w.run_id IS DISTINCT FROM (CASE v_w.id
            WHEN '67444abc-e955-495c-80f3-9f782f9be53b'::uuid THEN '0b1bb9f1-507c-4864-a617-7b5270a8f7ec'::uuid
            WHEN 'd8850bb7-4085-40c5-b52e-8184ca5cad4e'::uuid THEN 'd27dfa05-cc37-4ca0-9d6f-551d6974132c'::uuid END)
        THEN RAISE EXCEPTION '#1935 refused: winner % run identity drift', v_w.id; END IF;
        IF v_w.strategy_type_id IS DISTINCT FROM (CASE v_w.id WHEN '67444abc-e955-495c-80f3-9f782f9be53b'::uuid THEN 'donchian' WHEN 'd8850bb7-4085-40c5-b52e-8184ca5cad4e'::uuid THEN 'stoch_pop' END)
           OR v_w.instrument_id IS DISTINCT FROM (CASE v_w.id WHEN '67444abc-e955-495c-80f3-9f782f9be53b'::uuid THEN 'MES.v.0' WHEN 'd8850bb7-4085-40c5-b52e-8184ca5cad4e'::uuid THEN 'MYM.v.0' END)
           OR v_r.strategy_type_id IS DISTINCT FROM v_w.strategy_type_id OR v_r.instrument_id IS DISTINCT FROM v_w.instrument_id
           OR v_w.winner_mode IS DISTINCT FROM 'pa' OR v_r.optimization_mode IS DISTINCT FROM 'pa'
           OR v_r.holdout_boundary IS NOT NULL OR v_r.provenance IS NOT NULL
           OR v_r.train_start IS NOT NULL OR v_r.train_end IS NOT NULL OR v_r.holdout_end IS NOT NULL OR v_r.evaluated_start IS NOT NULL OR v_r.evaluated_end IS NOT NULL
           OR v_r.dataset_hash IS NOT NULL OR v_r.dataset_manifest IS NOT NULL OR v_r.code_revision IS NOT NULL OR v_r.rule_version IS NOT NULL OR v_r.metric_version IS NOT NULL
           OR v_r.calendar_version IS NOT NULL OR v_r.fill_model_version IS NOT NULL OR v_r.source_contract_policy IS NOT NULL OR v_r.objective_identity IS NOT NULL OR v_r.trial_identity IS NOT NULL OR v_r.random_seed IS NOT NULL
           OR v_w.edge_status IS DISTINCT FROM 'discovered'
           OR v_w.discovery_source IS DISTINCT FROM 'live' OR v_w.discovery_data_end IS NOT NULL
           OR v_w.status IS DISTINCT FROM 'discovered'
           OR v_w.assignment_eligible IS DISTINCT FROM true
           OR v_w.assignment_ineligible_reason IS NOT NULL
        THEN
            RAISE EXCEPTION '#1935 refused: winner % exact identity/provenance state drift', v_w.id;
        END IF;
        IF (SELECT count(*) FROM live_strategies WHERE winner_id = v_w.id) <> 0
           OR (SELECT count(*) FROM forward_test_bench WHERE winner_id = v_w.id) <> 0 THEN
            RAISE EXCEPTION '#1935 refused: winner % has a seat or bench row', v_w.id;
        END IF;
        IF EXISTS (SELECT 1 FROM run_trade_artifacts WHERE run_id = v_w.run_id) THEN
            RAISE EXCEPTION '#1935 refused: winner % has run-trade artifacts', v_w.id;
        END IF;
    END LOOP;

    CREATE TEMP TABLE _issue_1935_before (
        winner_id uuid PRIMARY KEY, run_id uuid NOT NULL,
        before_winner jsonb NOT NULL, before_run jsonb NOT NULL
    ) ON COMMIT DROP;
    INSERT INTO _issue_1935_before
    SELECT w.id, r.id, to_jsonb(w), to_jsonb(r)
      FROM winners w JOIN runs r ON r.id = w.run_id AND r.optimization_mode = 'pa'
     WHERE w.id IN ('67444abc-e955-495c-80f3-9f782f9be53b'::uuid,
                    'd8850bb7-4085-40c5-b52e-8184ca5cad4e'::uuid);

    UPDATE winners
       SET status = 'archived',
           assignment_eligible = false,
           assignment_ineligible_reason = expected_reason
     WHERE id IN ('67444abc-e955-495c-80f3-9f782f9be53b'::uuid,
                  'd8850bb7-4085-40c5-b52e-8184ca5cad4e'::uuid)
       AND status = 'discovered'
       AND assignment_eligible = true
       AND assignment_ineligible_reason IS NULL;
    GET DIAGNOSTICS changed = ROW_COUNT;
    IF changed <> 2 THEN RAISE EXCEPTION '#1935 refused: expected exactly two winner updates, got %', changed; END IF;

    IF EXISTS (
        SELECT 1 FROM _issue_1935_before b JOIN winners w ON w.id = b.winner_id
         WHERE (to_jsonb(w) - ARRAY['status','assignment_eligible','assignment_ineligible_reason'])
               IS DISTINCT FROM (b.before_winner - ARRAY['status','assignment_eligible','assignment_ineligible_reason'])
            OR w.status IS DISTINCT FROM 'archived'
            OR w.assignment_eligible IS DISTINCT FROM false
            OR w.assignment_ineligible_reason IS DISTINCT FROM expected_reason
    ) THEN RAISE EXCEPTION '#1935 refused: post-update winner assertion failed'; END IF;
    IF EXISTS (
        SELECT 1 FROM _issue_1935_before b JOIN runs r ON r.id = b.run_id AND r.optimization_mode = 'pa'
         WHERE to_jsonb(r) IS DISTINCT FROM b.before_run
    ) THEN RAISE EXCEPTION '#1935 refused: run row changed'; END IF;

    INSERT INTO issue_1935_winner_archive_receipts
        (winner_id, run_id, reason, source_evidence, before_winner, after_winner,
         before_run, after_run, changed_fields)
    SELECT b.winner_id, b.run_id, expected_reason,
           jsonb_build_object('issue', 1935, 'manifest', 'null-boundary-pa-discovered',
                              'boundary_null', true, 'discovery_provenance_null', true,
                              'edge_status_preserved', true, 'appeals_preserved', true,
                              'seat_count', 0, 'bench_count', 0),
           b.before_winner, to_jsonb(w), b.before_run, to_jsonb(r),
           ARRAY['assignment_eligible','assignment_ineligible_reason','status']::text[]
      FROM _issue_1935_before b
      JOIN winners w ON w.id = b.winner_id
      JOIN runs r ON r.id = b.run_id AND r.optimization_mode = 'pa';
    IF (SELECT count(*) FROM issue_1935_winner_archive_receipts) <> 2 THEN
        RAISE EXCEPTION '#1935 refused: durable receipt count is not two';
    END IF;
END $$;

COMMIT;
