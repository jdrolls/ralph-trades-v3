\set ON_ERROR_STOP on
-- Migration: backfill session_start/session_end for bench live_strategies rows (#664)
--
-- Root cause: refresh_bench.ts never wrote session_start/session_end at enrollment, so
-- all bench seats defaulted to NULL → get_session_config(NULL, NULL) → RTH 09:30-16:00,
-- blocking non-RTH archetypes (GLOBEX/ASIA/NY_EXT) from ever accumulating matched_trades
-- in execution_verify and reaching execution_verified status.
--
-- This backfill copies winners.best_session → live_strategies session window using the
-- same SESSION_GRID mapping as SESSION_GRID_TIMES in refresh_bench.ts and SESSION_GRID
-- in engine/src/live/session.py.
--
-- GLOBEX rows intentionally keep session_start=NULL, session_end=NULL. After the
-- execution_verify fix (#664), _resolve_live_session prefers session_name_to_config
-- (best_session='GLOBEX') → None (no filter), so explicit NULL is the correct sentinel.
--
-- NULL best_session rows keep NULL session_start/session_end — unknown session falls
-- back to the RTH default (safe, since we don't know the intended window).
--
-- SAFETY GATES:
--   1. Only updates role='bench' rows — never touches live seats.
--   2. Uses a JOIN through winners so only rows with a known best_session get values.
--   3. GLOBEX is explicitly excluded from the CASE so those rows stay NULL.
--   4. Run in a transaction — rollback on any error before committing.
--
-- To run against prod (on dora):
--   PGPASSWORD=ralph psql -h localhost -U ralph -d ralph -f scripts/migrate_2026-06-16_bench_session_backfill.sql

BEGIN;

UPDATE live_strategies ls
SET
    session_start = CASE w.best_session
        WHEN 'RTH'     THEN '09:30:00'::time
        WHEN 'NY_EXT'  THEN '07:00:00'::time
        WHEN 'LONDON'  THEN '03:00:00'::time
        WHEN 'OVERLAP' THEN '08:00:00'::time
        WHEN 'ASIA'    THEN '19:00:00'::time
        ELSE NULL  -- GLOBEX and NULL best_session stay NULL
    END,
    session_end = CASE w.best_session
        WHEN 'RTH'     THEN '16:00:00'::time
        WHEN 'NY_EXT'  THEN '17:00:00'::time
        WHEN 'LONDON'  THEN '11:30:00'::time
        WHEN 'OVERLAP' THEN '11:30:00'::time
        WHEN 'ASIA'    THEN '04:00:00'::time
        ELSE NULL  -- GLOBEX and NULL best_session stay NULL
    END,
    updated_at = now()
FROM winners w
WHERE ls.winner_id = w.id
  AND ls.role = 'bench'
  AND w.best_session IS NOT NULL
  AND w.best_session <> 'GLOBEX';

-- Verify: show the updated distribution
SELECT
    w.best_session,
    ls.session_start,
    ls.session_end,
    COUNT(*) AS seat_count
FROM live_strategies ls
JOIN winners w ON ls.winner_id = w.id
WHERE ls.role = 'bench'
GROUP BY w.best_session, ls.session_start, ls.session_end
ORDER BY w.best_session;

COMMIT;
