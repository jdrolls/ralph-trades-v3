-- #2020: an authoritative NT rejected copied entry is a durable exact-route
-- containment signal. It remains active until a documented operator rearm.
\set ON_ERROR_STOP on
SET lock_timeout = '3s';
SET search_path TO public;

BEGIN;
ALTER TABLE public.follower_copy_route_halts
    DROP CONSTRAINT IF EXISTS follower_copy_route_halts_reason_known;
ALTER TABLE public.follower_copy_route_halts
    ADD CONSTRAINT follower_copy_route_halts_reason_known CHECK (
        reason IN (
            'source_open_follower_flat_then_source_exit_without_follower_entry',
            'follower_exited_while_source_open',
            'follower_exited_while_source_open_then_reversed',
            'follower_entry_rejected'
        )
    );
COMMIT;
RESET lock_timeout;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
         WHERE conrelid = 'public.follower_copy_route_halts'::regclass
           AND conname = 'follower_copy_route_halts_reason_known'
           AND pg_get_constraintdef(oid) LIKE '%follower_entry_rejected%'
    ) THEN
        RAISE EXCEPTION '#2020 refused: rejected-entry route halt reason is not accepted';
    END IF;
END $$;
