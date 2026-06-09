-- ops_2026-06-09_idle_in_transaction_timeout.sql
-- Root-fix 1 for #533 (born from the #531 deploy lock-pileup) — the SERVER BACKSTOP.
--
-- WHAT: set a server-level idle_in_transaction_session_timeout so an ABANDONED
-- transaction can never again sit `idle in transaction` long enough to hold locks
-- that pile-block DDL on the live tables. The 2026-06-08 incident: a ~55-min idle
-- `INSERT INTO winner_score_history` backend held an AccessShareLock the #530
-- `ALTER TABLE live_strategies ADD COLUMN` could never acquire, stalling the
-- live executor until the backend was terminated by hand.
--
-- WHY 30min (NOT 10min): this is a per-IDLE-GAP timer — it counts how long a session
-- sits `idle in transaction` BETWEEN queries, and RESETS on each new query. It does
-- NOT measure cumulative transaction age, and it NEVER touches `active` work
-- (backtests/scorers are `active`, not idle). The number must sit safely ABOVE the
-- worst-case LEGITIMATE single-backtest idle gap and below the abandoned-leak window:
--   * Legitimate gap = one backtest between two db.execute calls. Worst observed was
--     a pathological SI full-history backtest at ~4.3 min (pre-#538; now seconds).
--   * Abandoned leak = the #531 backend idled continuously for ~55 min.
-- 30min clears any realistic single backtest with wide margin while still auto-killing
-- the 55-min abandoned class. The issue's original "10min" was too tight: Forge (#540
-- review) showed an un-hardened sibling scorer (edge_validate.py — a live P1 cron) holds
-- `idle in transaction` across a full OOS backtest, and a fat-tail backtest > 10min
-- would be killed mid-run, losing its verdicts. 30min removes that footgun.
--
-- PAIRS WITH root-fix 2 (this same PR): the winner_score_history producers no longer
-- hold a transaction open across backtest compute (refresh_winner_scores.py precomputes
-- all scores BEFORE the persist transaction; bulk_refresh_winners.py commits per-winner).
-- This timeout is the server-side backstop so a *future* leak from any producer still
-- auto-releases. NOTE: edge_validate.py / firm_score_worker.py still hold the
-- transaction-across-backtest pattern and are protected ONLY by this backstop until
-- they are hardened to precompute-then-persist (follow-up issue).
--
-- RUN: on dora's Postgres, AFTER market close (flat book — touches the live DB),
-- as a role that can ALTER SYSTEM (superuser). If `ralph` is not a superuser,
-- run as the `postgres` role:
--   ssh dora "sudo -u postgres psql -d ralph -f - " < scripts/ops_2026-06-09_idle_in_transaction_timeout.sql
-- or, if ralph has the privilege:
--   PGPASSWORD=ralph psql -h localhost -U ralph -d ralph -f scripts/ops_2026-06-09_idle_in_transaction_timeout.sql
--
-- Idempotent: ALTER SYSTEM just rewrites the value in postgresql.auto.conf; safe to
-- re-run. Does NOT require a Postgres restart — pg_reload_conf() (SIGHUP) is enough.

-- ON_ERROR_STOP: a permission-denied on ALTER SYSTEM (under-privileged role) MUST
-- abort with a non-zero exit, NOT print an error mid-stream and still exit 0 (which
-- would leave the operator believing the backstop is armed when it is not).
\set ON_ERROR_STOP on

\echo '== STEP 1: pre-apply spot-check =='
\echo '   Any backend that has been idle-in-transaction for > 30 min RIGHT NOW?'
\echo '   Rows here that are NOT abandoned leaks (a legitimately-long idle-in-txn'
\echo '   job) would be auto-terminated by this setting — reconsider the value if so.'
SELECT pid,
       usename,
       application_name,
       state,
       now() - state_change AS idle_in_txn_for,
       now() - xact_start   AS xact_age,
       left(query, 80)      AS last_query
FROM   pg_stat_activity
WHERE  state = 'idle in transaction'
  AND  now() - state_change > interval '30 min'
ORDER  BY idle_in_txn_for DESC;

\echo ''
\echo '== STEP 2: apply server-level timeout (30 min) =='
ALTER SYSTEM SET idle_in_transaction_session_timeout = '30min';
SELECT pg_reload_conf();

\echo ''
\echo '== STEP 3: verify the reloaded config value — HARD-FAIL if not applied =='
-- pg_settings reflects the reloaded postgresql.auto.conf value (in MILLISECONDS).
-- 30min = 1800000 ms. RAISE (not just SELECT) so a non-applied value aborts loudly.
DO $$
DECLARE
    v text;
BEGIN
    SELECT setting INTO v
    FROM pg_settings
    WHERE name = 'idle_in_transaction_session_timeout';
    IF v IS DISTINCT FROM '1800000' THEN
        RAISE EXCEPTION
            'idle_in_transaction_session_timeout NOT applied: reloaded value is % ms (expected 1800000 = 30min)', v;
    END IF;
    RAISE NOTICE 'OK: idle_in_transaction_session_timeout = % ms (30min), reloaded.', v;
END $$;

SELECT name, setting, unit, source, pending_restart
FROM   pg_settings
WHERE  name = 'idle_in_transaction_session_timeout';
\echo ''
\echo '   NOTE: the definitive SESSION check is a FRESH psql connection:'
\echo '     psql ... -c "SHOW idle_in_transaction_session_timeout;"  -> expect 30min'
\echo '   (this running session inherited the old default at connect time).'
