-- 2026-07-30 -- issue #1343: recent-window metrics + regime transition series.
--
-- WHY THIS EXISTS
-- ---------------
-- `winner_score_history` was assumed (in #1343's body) to already carry the 30-day
-- recency evidence. It does not. Both writers -- scripts/bulk_refresh_winners.py:131
-- and scripts/refresh_winner_scores.py:679 -- persist `net_profit`, `total_trades`,
-- `win_rate`, `profit_factor`, `max_drawdown`, `avg_trade`, `data_*` from the FRESH
-- window (all available data), while only `recent_score` describes the trailing 30
-- days. The recent-window dollars and trade count ARE computed (the `recent` dict in
-- both scorers) and then discarded.
--
-- That makes the pre-existing columns unusable for #1343 AC7, which requires the
-- transition test to be expressed on NET DOLLARS over a stated TRADE FLOOR. Worse,
-- the fresh window's span is not constant: measured on prod, winner
-- `Cosmic Defender-daad` carries data_days=481 on 2026-07-29 and data_days=28 on
-- 2026-07-24 (a fresh backtest over a degraded cache span, NOT a recency row). A
-- transition detector reading `net_profit` across consecutive rows would compare a
-- 481-day net against a 28-day net and emit garbage.
--
-- So: add explicit recent-window columns, and build the regime series on those only.
--
-- NO BACKFILL IS POSSIBLE. The 81,899 pre-existing rows have no retained 30-day
-- dollar figure, and the short-span rows are degraded FRESH backtests rather than
-- recency computations -- deriving one from the other is precisely the bug above.
-- The transition series therefore begins accruing at the first sweep after this
-- migration applies. `recent_score` history remains queryable further back, but
-- AC7-grade (dollar-arbitrated) transitions start here.

BEGIN;

-- ---------------------------------------------------------------------------
-- 1. Recent-window (trailing 30d) metrics, parallel to the fresh-window columns.
-- ---------------------------------------------------------------------------
ALTER TABLE winner_score_history
    ADD COLUMN IF NOT EXISTS recent_net_profit   REAL,
    ADD COLUMN IF NOT EXISTS recent_total_trades INTEGER,
    ADD COLUMN IF NOT EXISTS recent_max_drawdown REAL,
    ADD COLUMN IF NOT EXISTS recent_win_rate     REAL,
    ADD COLUMN IF NOT EXISTS recent_data_days    INTEGER;

-- Name the ambiguity in the catalog so the next reader does not repeat #1343's
-- premise error.
COMMENT ON COLUMN winner_score_history.net_profit IS
    'FRESH-window net profit (all available data; span varies 26-504d with cache health). NOT the 30-day figure -- use recent_net_profit for recency/regime work (#1343).';
COMMENT ON COLUMN winner_score_history.total_trades IS
    'FRESH-window trade count. NOT the 30-day figure -- use recent_total_trades (#1343).';
COMMENT ON COLUMN winner_score_history.recent_net_profit IS
    'Trailing 30-day net profit, one lot. The dollar term AC7 arbitrates on (#1343).';
COMMENT ON COLUMN winner_score_history.recent_total_trades IS
    'Trailing 30-day trade count. Sample-size gate for regime arbitration (#1343).';

-- ---------------------------------------------------------------------------
-- 2. AC6 -- per-winner recency timeline with an arbitrated regime state.
--
--    AC7: the state is decided on NET DOLLARS over a TRADE FLOOR, never on the
--    score band. Both documented traps are handled:
--      * `Cosmic Defender-daad` -- recent_score 21.5 (band says "critical") at
--        +$2,775 over 349 trades -> working. Correctly kept.
--      * `Phantom Hawk` -- recent_score 0.0 at -$3,321 over 116 trades
--        -> not_working. Correctly killed.
--      * a 0.0 over 4 trades -> insufficient, NOT not_working. A thin sample is
--        an absence of evidence, not evidence of failure.
--
--    TRADE FLOOR = 10, matching the floor already documented on the leaderboard
--    API (`recent_score` 0.0 "can also mean fewer than 10 trades in the window")
--    and enforced in api/src/routes/winner-decision-brief.ts classifyScore().
-- ---------------------------------------------------------------------------
DROP VIEW IF EXISTS winner_regime_transitions;
DROP VIEW IF EXISTS winner_recency_timeline;

CREATE VIEW winner_recency_timeline AS
-- One row per (winner, computed_at). The scorers can double-write a timestamp
-- under concurrency (observed: 3 identical rows for 2026-07-22), so collapse to
-- the highest id rather than letting duplicates fan out the timeline.
WITH deduped AS (
    SELECT DISTINCT ON (winner_id, computed_at)
           winner_id, computed_at, recent_score,
           recent_net_profit, recent_total_trades, recent_data_days,
           trigger_type
    FROM winner_score_history
    ORDER BY winner_id, computed_at, id DESC
)
SELECT
    d.winner_id,
    d.computed_at,
    d.recent_score,
    d.recent_net_profit,
    d.recent_total_trades,
    d.recent_data_days,
    d.trigger_type,
    CASE
        WHEN d.recent_net_profit IS NULL OR d.recent_total_trades IS NULL
            THEN 'unmeasured'      -- pre-migration row: no retained 30d dollars
        WHEN d.recent_total_trades < 10
            THEN 'insufficient'    -- thin sample; cannot arbitrate either way
        WHEN d.recent_net_profit > 0
            THEN 'working'
        ELSE 'not_working'
    END AS regime_state
FROM deduped d;

COMMENT ON VIEW winner_recency_timeline IS
    '#1343 AC6: per-winner trailing-30d recency series with an AC7 dollar-arbitrated regime_state (working / not_working / insufficient / unmeasured). Trade floor 10.';

-- ---------------------------------------------------------------------------
-- 3. AC6 -- the transitions themselves: worked -> stopped, stopped -> started.
--
--    Only ARBITRABLE observations (working / not_working) participate. Rows that
--    are `insufficient` or `unmeasured` are skipped entirely rather than treated
--    as a state, so a single thin-sample day cannot manufacture a
--    working -> insufficient -> working pair of phantom transitions. The
--    comparison is therefore against the previous *arbitrable* observation, which
--    is what "stopped working, then started working again" actually means.
-- ---------------------------------------------------------------------------
CREATE VIEW winner_regime_transitions AS
WITH arbitrable AS (
    SELECT winner_id, computed_at, regime_state,
           recent_score, recent_net_profit, recent_total_trades
    FROM winner_recency_timeline
    WHERE regime_state IN ('working', 'not_working')
),
seq AS (
    SELECT
        a.*,
        LAG(regime_state)       OVER w AS prev_state,
        LAG(computed_at)        OVER w AS prev_computed_at,
        LAG(recent_net_profit)  OVER w AS prev_recent_net_profit
    FROM arbitrable a
    WINDOW w AS (PARTITION BY winner_id ORDER BY computed_at)
)
SELECT
    winner_id,
    computed_at            AS transition_at,
    prev_computed_at       AS previous_observation_at,
    prev_state             AS from_state,
    regime_state           AS to_state,
    CASE
        WHEN prev_state = 'working'     AND regime_state = 'not_working' THEN 'stopped_working'
        ELSE 'started_working_again'
    END                    AS transition,
    prev_recent_net_profit AS from_recent_net_profit,
    recent_net_profit      AS to_recent_net_profit,
    recent_total_trades    AS to_recent_total_trades,
    recent_score           AS to_recent_score
FROM seq
WHERE prev_state IS NOT NULL
  AND prev_state <> regime_state;

COMMENT ON VIEW winner_regime_transitions IS
    '#1343 AC6/AC7: regime transitions per winner (stopped_working / started_working_again), arbitrated on trailing-30d net dollars over a 10-trade floor. Thin-sample and pre-migration observations are skipped, never treated as a state.';

COMMIT;
