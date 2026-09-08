-- #1663 forward migration: durable early follower-exit containment.
\set ON_ERROR_STOP on
SET lock_timeout = '3s';
SET search_path TO public;

ALTER TABLE public.follower_copy_episodes
    ADD COLUMN IF NOT EXISTS source_entry_position INTEGER;
ALTER TABLE public.follower_copy_episodes
    ADD COLUMN IF NOT EXISTS follower_entry_position INTEGER;

BEGIN;
ALTER TABLE public.follower_copy_episodes
    DROP CONSTRAINT IF EXISTS follower_copy_episodes_state_known;
ALTER TABLE public.follower_copy_episodes
    ADD CONSTRAINT follower_copy_episodes_state_known CHECK (
        state IN ('open', 'copy_pass', 'follower_missed_roundtrip', 'follower_early_exit')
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
    );
ALTER TABLE public.follower_copy_route_halts
    DROP CONSTRAINT IF EXISTS follower_copy_route_halts_reason_known;
ALTER TABLE public.follower_copy_route_halts
    ADD CONSTRAINT follower_copy_route_halts_reason_known CHECK (
        reason IN (
            'source_open_follower_flat_then_source_exit_without_follower_entry',
            'follower_exited_while_source_open',
            'follower_exited_while_source_open_then_reversed'
        )
    );
COMMIT;

CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_follower_copy_episodes_early_exit_created
    ON public.follower_copy_episodes (created_at DESC)
    WHERE state = 'follower_early_exit';

RESET lock_timeout;
