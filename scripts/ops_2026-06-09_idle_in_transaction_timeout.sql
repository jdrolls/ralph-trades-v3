-- ops_2026-06-09_idle_in_transaction_timeout.sql
-- Root-fix 1 for #533 (born from the #531 deploy lock-pileup).
--
-- WHAT: set a server-level idle_in_transaction_session_timeout so an abandoned
-- transaction can never again sit `idle in transaction` long enough to hold locks
-- that pile-block DDL on the live tables. The 2026-06-08 incident: a ~55-min idle
-- `INSERT INTO winner_score_history` backend held an AccessShareLock the #530
-- `ALTER TABLE live_strategies ADD COLUMN` could never acquire, stalling the
-- live executor until the backend was terminated by hand.
--
-- WHY 10min: generous enough to never touch legitimate work. The timeout ONLY
-- terminates sessions sitting IDLE *inside* a transaction (the leak pattern).
-- `active` long-running work (backtests, scorers, the discovery engine) is
-- unaffected — those backends are `active`, not `idle in transaction`.
--
-- PAIRS WITH root-fix 2 (this same PR): the winner_score_history producers no
-- longer hold a transaction open across backtest compute (refresh_winner_scores.py
-- precomputes all scores BEFORE the persist transaction; bulk_refresh_winners.py
-- commits per-winner). This timeout is the server-side backstop so a *future*
-- leak from any producer still auto-releases.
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

\echo '== STEP 1: pre-apply spot-check =='
\echo '   Any backend that has been idle-in-transaction for > 10 min RIGHT NOW?'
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
  AND  now() - state_change > interval '10 min'
ORDER  BY idle_in_txn_for DESC;

\echo ''
\echo '== STEP 2: apply server-level timeout (10 min) =='
ALTER SYSTEM SET idle_in_transaction_session_timeout = '10min';
SELECT pg_reload_conf();

\echo ''
\echo '== STEP 3: verify the reloaded config value =='
\echo '   pg_settings reflects the reloaded postgresql.auto.conf value.'
\echo '   setting is in MILLISECONDS — expect 600000, source = configuration file.'
SELECT name, setting, unit, source, pending_restart
FROM   pg_settings
WHERE  name = 'idle_in_transaction_session_timeout';
\echo ''
\echo '   NOTE: the definitive session check is a FRESH psql connection:'
\echo '     psql ... -c "SHOW idle_in_transaction_session_timeout;"  -> expect 10min'
\echo '   (this running session inherited the old default at connect time).'
