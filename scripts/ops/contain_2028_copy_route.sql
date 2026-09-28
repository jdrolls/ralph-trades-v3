-- Attended one-time containment for #2028. Run only after the operator has
-- verified current source/follower flatness, working orders, and copier
-- coverage for the exact route. This does not change account roles or
-- positions. A prior/rearmed halt fails closed rather than overwriting its
-- audit history.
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
     WHERE id = 2826
       AND source_account = 'SimCT-Tradeify-3'
       AND follower_account = 'TDFYSL50948981871'
       AND canonical_contract = 'M2K.v.0'
       AND source_trade_id = 'e30eaae0-1d37-4e17-abb4-48cec13c9bc4'
       AND source_entry_position = 2
       AND state = 'follower_missed_roundtrip'
       AND causal_classification = 'source_open_follower_flat_then_source_exit_without_follower_entry'
       AND source_exit_at > source_entry_at
       AND follower_entry_at IS NULL
       AND follower_exit_at IS NULL
       AND NOT EXISTS (
           SELECT 1
             FROM public.follower_copy_route_halts h
            WHERE h.source_account = 'SimCT-Tradeify-3'
              AND h.follower_account = 'TDFYSL50948981871'
              AND h.canonical_contract = 'M2K.v.0'
       )
    ON CONFLICT (source_account, follower_account, canonical_contract) DO NOTHING
    RETURNING source_account INTO v_source;

    IF v_source IS NULL THEN
        RAISE EXCEPTION 'issue #2028 route-halt evidence was absent, changed, or already handled';
    END IF;
END $$;
