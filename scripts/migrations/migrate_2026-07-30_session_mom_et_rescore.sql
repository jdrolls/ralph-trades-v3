-- ═══════════════════════════════════════════════════════════════════════════
-- migrate_2026-07-30_session_mom_et_rescore.sql  (#1367)
-- ═══════════════════════════════════════════════════════════════════════════
-- Re-score only session_mom winners after correcting its session hours from UTC
-- to ET. Existing session-grid verdicts may reflect windows blocked by the ET
-- session-close mask. This UPDATE is idempotent: re-running leaves the same
-- cleared scoring state.
-- ═══════════════════════════════════════════════════════════════════════════

UPDATE winners
   SET session_scored_at       = NULL,
       session_verdict_kind    = NULL,
       best_session            = NULL,
       sessions_tried          = NULL,
       session_selected_window = NULL,
       session_defer_count     = 0,
       session_last_attempt_at = NULL
 WHERE strategy_type_id = 'session_mom';

SELECT count(*)
  FROM winners
 WHERE strategy_type_id = 'session_mom'
   AND session_scored_at IS NULL
   AND session_verdict_kind IS NULL
   AND best_session IS NULL
   AND sessions_tried IS NULL
   AND session_selected_window IS NULL
   AND session_defer_count = 0
   AND session_last_attempt_at IS NULL;
