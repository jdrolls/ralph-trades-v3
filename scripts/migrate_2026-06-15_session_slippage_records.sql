-- migrate_2026-06-15_session_slippage_records.sql
--
-- EPIC #595 P2 · Gate C (#635). Creates the per-seat, per-session, survivorship-
-- aware slippage RECORD table that the #599 foundation reads. Until this producer
-- exists, evaluate_nonrth_deploy_gate() / refresh_bench promotion / live-trading
-- Gate 13 all fail-closed (every non-RTH seat blocked) — correct, but nothing
-- non-RTH can ever deploy. This table is the source they consult.
--
-- ADDITIVE + IDEMPOTENT: CREATE TABLE IF NOT EXISTS, no existing table touched, no
-- row mutated. Zero live-trading behavior change on apply (no consumer ALLOWS a
-- non-RTH seat until a PASS row lands here, which requires a sim/bench-measured
-- ≥30 in-window sample first — the chicken-and-egg sequencing in the issue).
--
-- Record SHAPE contract — consumed at the DEPLOY-DECISION layer:
--   * engine/src/core/session_deploy_gate.py  — SlippageRecord Protocol {.passing}
--   * scripts/refresh_bench.ts                 — match (winner_id, session_name)
-- NOT read by the live-trading-check.sh Gate 13 runtime canary: that canary stays
-- fail-closed on EVERY non-RTH funded seat (a slippage record alone is necessary but
-- not sufficient — legality/tight-stop/gap + overnight chain are deferred). The
-- strategy_id + window columns exist so a future unified all-gates attestation can
-- wire the canary once those legs land.
--
-- Self-verify is STRUCTURAL (catalog probes + RAISE), never a row-write probe, so
-- the apply can never abort on an unrelated NOT NULL / trigger side-effect.

\set ON_ERROR_STOP on

BEGIN;

CREATE TABLE IF NOT EXISTS session_slippage_records (
    id                SERIAL PRIMARY KEY,
    -- The sim/bench seat the measurement was taken on (FK guarantees validity —
    -- the producer always resolves a real live_strategies row first).
    strategy_id       INTEGER NOT NULL REFERENCES live_strategies(id),
    -- Denormalized winner UUID so refresh_bench can match a promotion candidate by
    -- (winner_id, session_name) without re-joining. No FK (convenience column).
    winner_id         UUID,
    -- The candidate session this record certifies (e.g. 'OVERLAP', 'NY_EXT').
    session_name      TEXT NOT NULL,
    -- The exact ET window measured — Gate 13 matches a live seat's session_start/
    -- session_end against these so a record only certifies the window it measured.
    session_start_et  TIME NOT NULL,
    session_end_et    TIME NOT NULL,
    -- Sample composition (survivorship-aware): clean both-filled pairs, plus the
    -- adverse signals the naive pairing hides — unfilled (nt_rejection_events) and
    -- fill-then-instant-stop (live_positions). n_total is the ≥30 gate denominator.
    n_pairs           INTEGER NOT NULL,
    n_unfilled        INTEGER NOT NULL DEFAULT 0,
    n_instant_stop    INTEGER NOT NULL DEFAULT 0,
    n_total           INTEGER NOT NULL,
    median_ticks      NUMERIC,
    p95_ticks         NUMERIC,
    survivorship_rate NUMERIC,
    -- Only terminal, ≥min-sample verdicts are persisted. INSUFFICIENT_DATA / ERROR
    -- write NO row (issue acceptance: "n<30 / no-data -> no record -> still blocked").
    verdict           TEXT NOT NULL,
    passing           BOOLEAN NOT NULL,
    confidence        TEXT NOT NULL,
    -- Per-ET-hour floor + survivorship breakdown (the silver-killer thin-hour guard).
    -- The producer always writes a JSON ARRAY of hour objects; default matches that shape.
    per_hour          JSONB NOT NULL DEFAULT '[]'::jsonb,
    days_lookback     INTEGER NOT NULL,
    measured_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    notes             TEXT,
    CONSTRAINT session_slippage_records_verdict_chk
        CHECK (verdict IN ('PASS', 'FAIL')),
    CONSTRAINT session_slippage_records_confidence_chk
        CHECK (confidence IN ('medium', 'high')),
    -- passing is structurally tied to the verdict — no consumer can read a true
    -- `passing` that disagrees with a non-PASS verdict.
    CONSTRAINT session_slippage_records_passing_chk
        CHECK (passing = (verdict = 'PASS')),
    -- One current record per (seat, exact window). The producer UPSERTs so the
    -- latest nightly measurement wins; a stale PASS can never linger past a new FAIL.
    CONSTRAINT session_slippage_records_seat_window_uniq
        UNIQUE (strategy_id, session_start_et, session_end_et)
);

-- Consumer lookup paths.
CREATE INDEX IF NOT EXISTS idx_ssr_passing_window
    ON session_slippage_records (strategy_id, session_start_et, session_end_et)
    WHERE passing = TRUE;
CREATE INDEX IF NOT EXISTS idx_ssr_winner_session
    ON session_slippage_records (winner_id, session_name)
    WHERE passing = TRUE;

-- ---- Structural self-verify (RAISE on absence; never a row-write probe) --------
DO $$
DECLARE
    col_count   INTEGER;
    con_count   INTEGER;
BEGIN
    SELECT count(*) INTO col_count
      FROM information_schema.columns
     WHERE table_name = 'session_slippage_records'
       AND column_name IN ('strategy_id', 'winner_id', 'session_name',
                           'session_start_et', 'session_end_et', 'n_total',
                           'survivorship_rate', 'verdict', 'passing',
                           'confidence', 'per_hour');
    IF col_count <> 11 THEN
        RAISE EXCEPTION 'session_slippage_records missing expected columns (found %/11)', col_count;
    END IF;

    SELECT count(*) INTO con_count
      FROM pg_constraint
     WHERE conrelid = 'session_slippage_records'::regclass
       AND conname IN ('session_slippage_records_verdict_chk',
                       'session_slippage_records_confidence_chk',
                       'session_slippage_records_passing_chk',
                       'session_slippage_records_seat_window_uniq');
    IF con_count <> 4 THEN
        RAISE EXCEPTION 'session_slippage_records missing expected constraints (found %/4)', con_count;
    END IF;

    RAISE NOTICE 'session_slippage_records OK: % columns, % constraints verified', col_count, con_count;
END $$;

COMMIT;
