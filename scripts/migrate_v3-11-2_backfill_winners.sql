-- V3.11.2 Migration: Backfill winners that were blocked by old PF threshold
-- This script promotes runs that would have been winners with the new
-- winner_min_profit_factor = 1.05 (was 1.2)
--
-- Run with: PGPASSWORD='ralph' psql -h localhost -U ralph -d ralph -f scripts/migrate_v3-11-2_backfill_winners.sql

BEGIN;

-- Create a function to generate random winner names
CREATE OR REPLACE FUNCTION generate_winner_name() RETURNS TEXT AS $$
DECLARE
    adjectives TEXT[] := ARRAY['Shadow', 'Thunder', 'Silent', 'Crimson', 'Azure', 'Golden', 'Dark', 'Swift', 'Iron', 'Stellar', 'Mystic', 'Phantom', 'Cosmic', 'Lunar', 'Solar', 'Mega', 'Ultra', 'Prime', 'Elite', 'Alpha'];
    nouns TEXT[] := ARRAY['Dragon', 'Phoenix', 'Titan', 'Sentinel', 'Warrior', 'Guardian', 'Storm', 'Falcon', 'Wolf', 'Tiger', 'Hawk', 'Eagle', 'Lion', 'Panther', 'Viper', 'Cobra', 'Raven', 'Samurai', 'Knight', 'Mage'];
BEGIN
    RETURN adjectives[1 + floor(random() * array_length(adjectives, 1))] || ' ' || 
           nouns[1 + floor(random() * array_length(nouns, 1))];
END;
$$ LANGUAGE plpgsql;

-- Insert qualifying runs as winners
INSERT INTO winners (
    run_id,
    strategy_type_id,
    instrument_id,
    parameters,
    net_profit,
    sharpe_ratio,
    profit_factor,
    apex_phase,
    apex_pass_rate,
    apex_contracts,
    apex_avg_days,
    trades_per_tradeable_day,
    apex_potential_score,
    phase1_score,
    phase2_score,
    phase3_score,
    base_timeframe,
    required_timeframes,
    name,
    status,
    trials_at_discovery,
    deflated_sharpe
)
SELECT 
    r.id as run_id,
    r.strategy_type_id,
    r.instrument_id,
    r.parameters,
    r.net_profit,
    r.sharpe_ratio,
    r.profit_factor,
    r.apex_best_phase as apex_phase,
    r.apex_best_pr as apex_pass_rate,
    r.apex_phase1_contracts as apex_contracts,
    r.apex_phase1_avg_days as apex_avg_days,
    r.trades_per_tradeable_day,
    r.apex_potential_score,
    (r.raw_results->>'phase1_score')::double precision as phase1_score,
    (r.raw_results->>'phase2_score')::double precision as phase2_score,
    (r.raw_results->>'phase3_score')::double precision as phase3_score,
    COALESCE(r.raw_results->>'base_timeframe', '1m') as base_timeframe,
    COALESCE(
        (SELECT array_agg(elem::text) FROM jsonb_array_elements_text(r.raw_results->'required_timeframes') elem),
        ARRAY['1m']
    ) as required_timeframes,
    generate_winner_name() as name,
    'discovered' as status,
    (SELECT COUNT(*) FROM runs) as trials_at_discovery,
    -- DSR approximation: sharpe * sqrt(1 - 1/n) where n is trials
    r.sharpe_ratio * sqrt(1 - 1.0 / GREATEST((SELECT COUNT(*) FROM runs), 1)) as deflated_sharpe
FROM runs r
WHERE 
    -- New PF threshold (was blocked by old 1.2)
    r.profit_factor >= 1.05
    AND r.profit_factor < 1.20
    -- Standard winner criteria
    AND r.net_profit > 0
    AND r.trades_per_tradeable_day >= 0.5
    AND r.apex_best_pr >= 0.50
    -- Phase viability: P1 >= 50% AND (P2 >= 40% OR P3 >= 40%)
    AND r.apex_phase1_pr90 >= 0.50
    AND (r.apex_phase2_pr90 >= 0.40 OR r.apex_phase3_pr365 >= 0.40)
    -- Not already a winner (dedupe check)
    AND NOT EXISTS (
        SELECT 1 FROM winners w 
        WHERE w.strategy_type_id = r.strategy_type_id 
        AND w.instrument_id = r.instrument_id
        AND ABS(w.net_profit - r.net_profit) < r.net_profit * 0.001
        AND ABS(w.sharpe_ratio - r.sharpe_ratio) < ABS(r.sharpe_ratio) * 0.001
    );

-- Report what was inserted
SELECT 
    'Backfilled ' || COUNT(*) || ' winners from runs blocked by old PF threshold' as result
FROM winners 
WHERE created_at > NOW() - INTERVAL '1 minute';

-- Show the new winners
SELECT 
    name,
    strategy_type_id,
    instrument_id,
    ROUND(apex_potential_score::numeric, 1) as score,
    ROUND(profit_factor::numeric, 2) as pf,
    ROUND(phase1_score::numeric, 0) as p1,
    ROUND(phase2_score::numeric, 0) as p2,
    ROUND(phase3_score::numeric, 0) as p3
FROM winners 
WHERE created_at > NOW() - INTERVAL '1 minute'
ORDER BY apex_potential_score DESC;

-- Cleanup
DROP FUNCTION IF EXISTS generate_winner_name();

COMMIT;
