-- #2141 forward migration: admit the follower_late_exit copy-episode outcome.
--
-- A follower observed still holding the copied leg more than
-- ralph_copy_episode_late_exit_tolerance_seconds after the source exit is now
-- terminal state 'follower_late_exit' with causal classification
-- 'follower_open_after_source_exit' (it used to fall through to 'copy_pass').
-- When the route-halt policy is enabled, that classification is also written
-- as a follower_copy_route_halts.reason.
--
-- It also admits the non-pass, non-paging 'follower_exit_unconfirmed' /
-- 'superseded_before_follower_exit_confirmed' outcome: a newer source trade
-- opened before the follower exit was corroborated (never a halt reason).
--
-- DEPLOY ORDER: apply this BEFORE deploying the executor change. Without it,
-- every late-exit episode write fails the state/causal CHECK constraints; the
-- writer is best-effort, so trading is unaffected but the incident evidence
-- would not be durable.
--
-- Constraint-only change: no rows are rewritten. Every pre-existing state,
-- classification, and halt reason (including #2000's
-- 'follower_entry_rejected') is preserved.
--
-- Apply as postgres (table owner), then verify:
--   cat scripts/migrate_2026-10-08_2141_follower_late_exit.sql | \
--     sudo -n -u postgres psql -X -v ON_ERROR_STOP=1 -d ralph
\set ON_ERROR_STOP on
SET lock_timeout = '3s';
SET search_path TO public;

BEGIN;
ALTER TABLE public.follower_copy_episodes
    DROP CONSTRAINT IF EXISTS follower_copy_episodes_state_known;
ALTER TABLE public.follower_copy_episodes
    ADD CONSTRAINT follower_copy_episodes_state_known CHECK (
        state IN (
            'open', 'copy_pass', 'follower_missed_roundtrip', 'follower_early_exit',
            'follower_late_exit', 'follower_exit_unconfirmed'
        )
    );

ALTER TABLE public.follower_copy_episodes
    DROP CONSTRAINT IF EXISTS follower_copy_episodes_missed_causal;
ALTER TABLE public.follower_copy_episodes
    ADD CONSTRAINT follower_copy_episodes_missed_causal CHECK (
        (state <> 'follower_missed_roundtrip'
         OR causal_classification = 'source_open_follower_flat_then_source_exit_without_follower_entry')
        AND (state <> 'follower_early_exit'
             OR causal_classification IN (
                 'follower_exited_while_source_open',
                 'follower_exited_while_source_open_then_reversed'
             ))
        AND (state <> 'follower_late_exit'
             OR causal_classification = 'follower_open_after_source_exit')
        AND (state <> 'follower_exit_unconfirmed'
             OR causal_classification = 'superseded_before_follower_exit_confirmed')
    );

ALTER TABLE public.follower_copy_route_halts
    DROP CONSTRAINT IF EXISTS follower_copy_route_halts_reason_known;
ALTER TABLE public.follower_copy_route_halts
    ADD CONSTRAINT follower_copy_route_halts_reason_known CHECK (
        reason IN (
            'source_open_follower_flat_then_source_exit_without_follower_entry',
            'follower_exited_while_source_open',
            'follower_exited_while_source_open_then_reversed',
            'follower_entry_rejected',
            'follower_open_after_source_exit'
        )
    );
COMMIT;

-- Mirrors the early-exit / missed partial indexes used by incident readers.
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_follower_copy_episodes_late_exit_created
    ON public.follower_copy_episodes (created_at DESC)
    WHERE state = 'follower_late_exit';

RESET lock_timeout;
