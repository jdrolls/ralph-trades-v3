-- Attended one-time containment for #2000. Run only after the operator has
-- verified current source/follower flatness, working orders, and copier coverage.
-- This does not change account roles or positions. A prior/rearmed halt fails
-- closed rather than silently overwriting its audit history.
DO $$
DECLARE
    v_source text;
BEGIN
    INSERT INTO public.follower_copy_route_halts (
        source_account, follower_account, canonical_contract, source_trade_id,
        source_entry_at, reason, evidence
    )
    SELECT source_account, follower_account, canonical_contract, source_trade_id,
           source_entry_at, causal_classification, evidence
      FROM public.follower_copy_episodes
     WHERE id = 1941
       AND source_account = 'SimCT-Bulenox-3'
       AND follower_account = 'BX103090-09'
       AND canonical_contract = 'CL.v.0'
       AND state = 'follower_early_exit'
       AND causal_classification = 'follower_exited_while_source_open'
       AND source_exit_at IS NOT NULL
       AND follower_exit_at IS NOT NULL
       AND follower_exit_at < source_exit_at
       AND NOT EXISTS (
           SELECT 1 FROM public.follower_copy_route_halts h
            WHERE h.source_account = 'SimCT-Bulenox-3'
              AND h.follower_account = 'BX103090-09'
              AND h.canonical_contract = 'CL.v.0'
       )
    ON CONFLICT (source_account, follower_account, canonical_contract) DO NOTHING
    RETURNING source_account INTO v_source;

    IF v_source IS NULL THEN
        RAISE EXCEPTION 'issue #2000 route-halt evidence was absent, changed, or already handled';
    END IF;
END $$;
