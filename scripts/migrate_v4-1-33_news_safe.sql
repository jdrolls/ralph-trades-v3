-- V4.1.33 — issue #186
-- Add news-exposure columns to winner_firm_scores so Bulenox firm scoring
-- can mark whether a strategy's edge is robust to firm-side news lockouts.
--
-- Background: Bulenox auto-locks eval/PA accounts during high-impact news
-- (FOMC, CPI, NFP, ECB, Treasury refunding). Orders placed inside those
-- windows are silently rejected ("Order can be placed by administrators
-- only"), so a strategy whose edge depends on those windows will under-
-- perform live vs. backtest. We persist three columns on
-- winner_firm_scores so the scorer + dashboard can prefer news-safe
-- strategies for Bulenox accounts.
--
-- news_safe BOOLEAN              — true iff pct_pnl_in_lockout < threshold
--                                  (default RALPH_NEWS_EXPOSURE_THRESHOLD=0.05)
-- news_pct_pnl FLOAT             — share of profit attributable to lockout windows
-- news_n_trades_in_lockout INT   — count of trades closed inside any lockout window
--
-- Idempotent: ADD COLUMN IF NOT EXISTS, CREATE INDEX IF NOT EXISTS. Existing
-- rows keep NULL until re-scored under CURRENT_SCORE_VERSION = 5.
--
-- Other firms (apex/tradeify/mffu/lucid/...) intentionally leave these
-- columns NULL — only Bulenox enforces firm-side news lockouts as of
-- 2026-05-06. When another firm adds the same behavior, populate windows
-- in firm_news_calendar.py and the worker will start writing the columns
-- for that firm too.

BEGIN;

ALTER TABLE winner_firm_scores
  ADD COLUMN IF NOT EXISTS news_safe BOOLEAN DEFAULT NULL;

ALTER TABLE winner_firm_scores
  ADD COLUMN IF NOT EXISTS news_pct_pnl FLOAT DEFAULT NULL;

ALTER TABLE winner_firm_scores
  ADD COLUMN IF NOT EXISTS news_n_trades_in_lockout INTEGER DEFAULT NULL;

CREATE INDEX IF NOT EXISTS idx_wfs_news_safe
  ON winner_firm_scores (news_safe)
  WHERE news_safe IS NOT NULL;

COMMIT;
