\set ON_ERROR_STOP on

-- Issue #565 / #470 — align live seat limits to backtest-modeled firm rules.
--
-- Chunk 1 made the executor/risk path treat NULL or <=0 daily_loss_limit and
-- max_drawdown as disabled limits. This prod migration aligns existing
-- live_strategies rows to that model and removes the generic DB defaults that
-- caused future seats to inherit 500/2000 regardless of firm.
--
-- WHAT THIS DOES (idempotent, single transaction, loud-abort):
--   1. Classifies every live_strategies row into one explicit branch:
--        bench / test / funded-live / non-funded-live / live-with-no-pfa-row /
--        unknown-firm-or-unmapped / out-of-scope.
--   2. Aborts before writing if any row that would be updated has an open
--      live_positions row (closed_at IS NULL), using the real FK column
--      live_positions.live_strategy_id.
--   3. Drops live_strategies.daily_loss_limit and max_drawdown defaults so future
--      omitted inserts land NULL instead of generic 500/2000.
--   4. Updates bench rows to NULL/NULL; test rows are untouched.
--   5. Updates live rows from the chosen prop_farm_accounts seat metadata:
--        - funded (ANY PFA on the sim with status NOT IN eval/blown/closed —
--          covers pa_active, eval_passed, payout_received, future statuses):
--          daily_loss_limit is derived, existing max_drawdown is preserved
--          (it is the #476/#550/#552 real-account breaker threshold).
--        - non-funded: daily_loss_limit and max_drawdown are derived.
--        - live with no PFA row: both limits become NULL.
--        - unknown firm or unmapped size: row is left unchanged and noticed.
--        - apex with NULL apex_trail_type: daily_loss_limit is left unchanged and
--          noticed; max_drawdown still follows the mapped Apex trailing value for
--          non-funded rows.
--   6. Self-verifies enabled-count invariance, bench NULL limits, dropped
--      defaults, and funded max_drawdown preservation.
--
-- Source values embedded below:
--   engine/src/core/apex.py:1475-1481,1534-1568 (Apex 50K trailing + EOD DLL)
--   engine/src/core/firm_configs.py:83-135   (tradeify)
--   engine/src/core/firm_configs.py:137-202  (bulenox)
--   engine/src/core/firm_configs.py:204-254  (lucid)
--   engine/src/core/firm_configs.py:259-289  (mffu)
--   engine/src/core/firm_configs.py:300-353  (blusky)
--   engine/src/core/firm_configs.py:364-418  (goat)
--   engine/src/core/firm_configs.py:429-483  (tradeday)
--   engine/src/core/firm_configs.py:493-549  (blueguardian)

BEGIN;

CREATE TEMP TABLE _seat_limit_enabled_before ON COMMIT DROP AS
SELECT COUNT(*) FILTER (WHERE is_enabled) AS enabled_count
  FROM live_strategies;

CREATE TEMP TABLE _seat_limit_pre ON COMMIT DROP AS
SELECT id, role, is_enabled, sim_account_id, daily_loss_limit, max_drawdown
  FROM live_strategies;

-- Funded-FIRST seat choice (#565 review / Forge CRITICAL-1): funded statuses get
-- strict priority over plain 'eval', which gets priority over terminal rows —
-- a sim holding BOTH a funded PFA and a NEWER eval PFA must still classify
-- funded (the old single-boolean ordering tied them and id DESC picked the
-- newer eval, silently overwriting the funded breaker threshold).
-- "Funded" is fail-safe: any status that is not provably non-funded ('eval')
-- or terminal ('blown','closed') counts — covers pa_active, eval_passed,
-- payout_received, and any future funded-ish status.
CREATE TEMP TABLE _seat_limit_chosen_pfa ON COMMIT DROP AS
SELECT DISTINCT ON (sim_account_id)
       id AS prop_farm_account_id,
       sim_account_id,
       lower(firm) AS firm,
       account_size,
       status,
       apex_trail_type
  FROM prop_farm_accounts
 ORDER BY sim_account_id,
          (status NOT IN ('eval','blown','closed')) DESC,
          (status = 'eval') DESC,
          id DESC;

-- Independent funded flag per sim (#565 review / Forge CRITICAL-1): max_drawdown
-- preservation and its self-verify key off "does ANY funded PFA exist on this
-- sim", NOT off whichever single row DISTINCT ON happened to choose.
CREATE TEMP TABLE _seat_limit_funded_sims ON COMMIT DROP AS
SELECT DISTINCT sim_account_id
  FROM prop_farm_accounts
 WHERE status NOT IN ('eval','blown','closed');

CREATE TEMP TABLE _seat_limit_firm_limits(
    firm VARCHAR,
    account_size INTEGER,
    daily_loss_limit NUMERIC,
    trailing_drawdown NUMERIC
) ON COMMIT DROP;

-- Python daily_loss_limit=0 means no modeled daily limit and is represented as NULL here.
-- Each tuple is cited by the header source ranges above; Apex is from apex.py:1475-1481,1534-1568.
INSERT INTO _seat_limit_firm_limits(firm, account_size, daily_loss_limit, trailing_drawdown)
VALUES
    ('apex', 25000, NULL, 1000),
    ('apex', 50000, NULL, 2000),
    ('apex', 100000, NULL, 3000),
    ('apex', 150000, NULL, 4000),
    ('tradeify', 50000, NULL, 2000),
    ('tradeify', 100000, NULL, 3000),
    ('bulenox', 50000, NULL, 2500),
    ('bulenox', 100000, NULL, 3000),
    ('lucid', 50000, NULL, 2000),
    ('lucid', 100000, NULL, 3000),
    ('mffu', 50000, NULL, 2000),
    ('blusky', 50000, 1000, 2000),
    ('blusky', 100000, 2000, 3000),
    ('goat', 50000, 1250, 2000),
    ('goat', 100000, 2500, 3000),
    ('tradeday', 50000, NULL, 2000),
    ('tradeday', 100000, NULL, 3000),
    ('blueguardian', 50000, NULL, 2500),
    ('blueguardian', 100000, NULL, 3500);

CREATE TEMP TABLE _seat_limit_classified ON COMMIT DROP AS
SELECT ls.id,
       ls.role,
       ls.sim_account_id,
       ls.daily_loss_limit AS pre_daily_loss_limit,
       ls.max_drawdown AS pre_max_drawdown,
       pfa.prop_farm_account_id,
       pfa.firm,
       pfa.account_size,
       pfa.status,
       pfa.apex_trail_type,
       fl.daily_loss_limit AS mapped_daily_loss_limit,
       fl.trailing_drawdown AS mapped_trailing_drawdown,
       CASE
           WHEN ls.role = 'bench' THEN 'bench'
           WHEN ls.role = 'test' THEN 'test'
           WHEN ls.role = 'live' AND pfa.sim_account_id IS NULL THEN 'live-with-no-pfa-row'
           WHEN ls.role = 'live' AND fs.sim_account_id IS NOT NULL THEN 'funded-live'
           WHEN ls.role = 'live' AND fl.firm IS NULL THEN 'unknown-firm-or-unmapped'
           WHEN ls.role = 'live' THEN 'non-funded-live'
           ELSE 'out-of-scope'
       END AS classification,
       CASE
           WHEN ls.role = 'bench' THEN NULL::NUMERIC
           WHEN ls.role = 'test' THEN ls.daily_loss_limit
           WHEN ls.role = 'live' AND pfa.sim_account_id IS NULL THEN NULL::NUMERIC
           WHEN ls.role = 'live' AND fl.firm IS NULL THEN ls.daily_loss_limit
           -- Apex EOD DLL mirrors apex.py apex_daily_loss_limit() EXACTLY:
           -- only sizes present in APEX_EOD_DAILY_LOSS_LIMIT (50K=1000) carry a
           -- limit; any other size degrades to "no modeled limit" (NULL here,
           -- 0.0 in python) rather than inventing a figure (#565 review / Forge H6).
           WHEN ls.role = 'live' AND pfa.firm = 'apex' AND pfa.apex_trail_type = 'eod'
               THEN CASE WHEN pfa.account_size = 50000 THEN 1000::NUMERIC ELSE NULL::NUMERIC END
           WHEN ls.role = 'live' AND pfa.firm = 'apex' AND pfa.apex_trail_type = 'intraday' THEN NULL::NUMERIC
           WHEN ls.role = 'live' AND pfa.firm = 'apex' AND pfa.apex_trail_type IS NULL THEN ls.daily_loss_limit
           WHEN ls.role = 'live' THEN fl.daily_loss_limit
           ELSE ls.daily_loss_limit
       END AS target_daily_loss_limit,
       CASE
           WHEN ls.role = 'bench' THEN NULL::NUMERIC
           WHEN ls.role = 'test' THEN ls.max_drawdown
           WHEN ls.role = 'live' AND pfa.sim_account_id IS NULL THEN NULL::NUMERIC
           -- Funded preservation keys off the EXISTS flag (ANY funded PFA on the
           -- sim), and is checked BEFORE the unmapped-firm branch so a funded
           -- seat can never have its real-account breaker threshold rewritten
           -- (#565 review / Forge CRITICAL-1).
           WHEN ls.role = 'live' AND fs.sim_account_id IS NOT NULL THEN ls.max_drawdown
           WHEN ls.role = 'live' AND fl.firm IS NULL THEN ls.max_drawdown
           WHEN ls.role = 'live' THEN fl.trailing_drawdown
           ELSE ls.max_drawdown
       END AS target_max_drawdown
  FROM live_strategies ls
  LEFT JOIN _seat_limit_chosen_pfa pfa ON pfa.sim_account_id = ls.sim_account_id
  LEFT JOIN _seat_limit_funded_sims fs ON fs.sim_account_id = ls.sim_account_id
  LEFT JOIN _seat_limit_firm_limits fl
    ON fl.firm = pfa.firm
   AND fl.account_size = pfa.account_size;

-- Self-verify snapshot is EXISTS-based (NOT chosen-row-based) so it cannot
-- share a blind spot with the classification it checks (#565 review / Forge C1).
CREATE TEMP TABLE _seat_limit_pre_funded_maxdd ON COMMIT DROP AS
SELECT ls.id, ls.max_drawdown
  FROM live_strategies ls
  JOIN _seat_limit_funded_sims fs ON fs.sim_account_id = ls.sim_account_id
 WHERE ls.role = 'live';

CREATE TEMP TABLE _seat_limit_class_counts_before ON COMMIT DROP AS
SELECT classification,
       COUNT(*) AS row_count,
       COUNT(*) FILTER (WHERE pre_daily_loss_limit IS NOT NULL) AS daily_loss_limit_nonnull,
       COUNT(*) FILTER (WHERE pre_max_drawdown IS NOT NULL) AS max_drawdown_nonnull
  FROM _seat_limit_classified
 GROUP BY classification;

CREATE TEMP TABLE _seat_limit_planned_updates ON COMMIT DROP AS
SELECT *
  FROM _seat_limit_classified
 WHERE target_daily_loss_limit IS DISTINCT FROM pre_daily_loss_limit
    OR target_max_drawdown IS DISTINCT FROM pre_max_drawdown;

-- Pre-flight sanity on prop_farm_accounts (#565 review / silent-failure C2):
-- an EMPTY or partially-restored pfa table would classify EVERY live seat
-- 'live-with-no-pfa-row' → NULL/NULL → fleet-wide breaker disarm that the
-- other self-verifies would wave through GREEN. Abort loudly instead.
-- Pre-wipe ground truth: exactly 1 of ~36 live seats (SimRalph-4) genuinely
-- has no PFA row, so >25% no-pfa classification = corrupted/incomplete table.
DO $$
DECLARE
    n_pfa INT;
    n_live INT;
    n_no_pfa INT;
    no_pfa_ids TEXT;
BEGIN
    SELECT COUNT(*) INTO n_pfa FROM prop_farm_accounts;
    IF n_pfa = 0 THEN
        RAISE EXCEPTION
            '#565 seat-limit alignment refused — prop_farm_accounts is EMPTY. Applying now would NULL every live seat''s limits (fleet-wide breaker disarm). Restore the table first.';
    END IF;

    SELECT COUNT(*) FILTER (WHERE classification = 'live-with-no-pfa-row'),
           COUNT(*) FILTER (WHERE role = 'live')
      INTO n_no_pfa, n_live
      FROM _seat_limit_classified;
    IF n_live > 0 AND n_no_pfa * 4 > n_live THEN
        RAISE EXCEPTION
            '#565 seat-limit alignment refused — % of % live seats classify live-with-no-pfa-row (>25%%). prop_farm_accounts looks incomplete/mid-restore; refusing the implied mass disarm.',
            n_no_pfa, n_live;
    END IF;

    SELECT COALESCE(string_agg(id::TEXT, ',' ORDER BY id::TEXT), '')
      INTO no_pfa_ids
      FROM _seat_limit_classified
     WHERE classification = 'live-with-no-pfa-row';
    IF no_pfa_ids <> '' THEN
        RAISE NOTICE '#565 live seats with NO prop_farm_accounts row get NULL/NULL limits (paper seats, by design); live_strategies.id=%',
            no_pfa_ids;
    END IF;
END $$;

DO $$
DECLARE
    n_open INT;
    open_ids TEXT;
BEGIN
    SELECT COUNT(*),
           COALESCE(string_agg(DISTINCT pu.id::TEXT, ',' ORDER BY pu.id::TEXT), '')
      INTO n_open, open_ids
      FROM _seat_limit_planned_updates pu
     WHERE EXISTS (
           SELECT 1
             FROM live_positions lp
            WHERE lp.live_strategy_id = pu.id
              AND lp.closed_at IS NULL
     );

    IF n_open > 0 THEN
        RAISE EXCEPTION
            '#565 seat-limit alignment refused — % row(s) that would be updated have an open live_positions row (closed_at IS NULL, live_strategy_id): %',
            n_open, open_ids;
    END IF;

    RAISE NOTICE '#565 pre-check OK — no open live_positions on % planned live_strategies updates',
        (SELECT COUNT(*) FROM _seat_limit_planned_updates);
END $$;

ALTER TABLE live_strategies ALTER COLUMN daily_loss_limit DROP DEFAULT;
ALTER TABLE live_strategies ALTER COLUMN max_drawdown DROP DEFAULT;

DO $$
DECLARE
    ids TEXT;
BEGIN
    SELECT COALESCE(string_agg(id::TEXT, ',' ORDER BY id::TEXT), '')
      INTO ids
      FROM _seat_limit_classified
     WHERE role = 'live'
       AND firm = 'apex'
       AND apex_trail_type IS NULL
       AND mapped_trailing_drawdown IS NOT NULL;
    IF ids <> '' THEN
        RAISE NOTICE '#565 apex rows with NULL apex_trail_type keep daily_loss_limit unchanged; live_strategies.id=%',
            ids;
    END IF;

    SELECT COALESCE(string_agg(id::TEXT, ',' ORDER BY id::TEXT), '')
      INTO ids
      FROM _seat_limit_classified
     WHERE classification = 'unknown-firm-or-unmapped';
    IF ids <> '' THEN
        RAISE NOTICE '#565 un-derivable live rows left unchanged (unknown firm or unmapped size); live_strategies.id=%',
            ids;
    END IF;
END $$;

UPDATE live_strategies ls
   SET daily_loss_limit = c.target_daily_loss_limit,
       max_drawdown = c.target_max_drawdown
  FROM _seat_limit_classified c
 WHERE ls.id = c.id
   AND (ls.daily_loss_limit IS DISTINCT FROM c.target_daily_loss_limit
        OR ls.max_drawdown IS DISTINCT FROM c.target_max_drawdown);

DO $$
DECLARE
    before_enabled INT;
    after_enabled INT;
    bad_bench INT;
    changed_funded INT;
    bad_live_null INT;
    default_count INT;
    rec RECORD;
BEGIN
    SELECT enabled_count INTO before_enabled FROM _seat_limit_enabled_before;
    SELECT COUNT(*) FILTER (WHERE is_enabled) INTO after_enabled FROM live_strategies;
    IF before_enabled IS DISTINCT FROM after_enabled THEN
        RAISE EXCEPTION
            '#565 enabled-count invariant violated — enabled before %, after %',
            before_enabled, after_enabled;
    END IF;

    SELECT COUNT(*) INTO bad_bench
      FROM live_strategies
     WHERE role = 'bench'
       AND (daily_loss_limit IS NOT NULL OR max_drawdown IS NOT NULL);
    IF bad_bench <> 0 THEN
        RAISE EXCEPTION '#565 self-verify failed — % bench row(s) still have non-NULL limits',
            bad_bench;
    END IF;

    SELECT COUNT(*) INTO changed_funded
      FROM _seat_limit_pre_funded_maxdd pre
      JOIN live_strategies ls ON ls.id = pre.id
     WHERE ls.max_drawdown IS DISTINCT FROM pre.max_drawdown;
    IF changed_funded <> 0 THEN
        RAISE EXCEPTION '#565 self-verify failed — % funded-classified row(s) changed max_drawdown',
            changed_funded;
    END IF;

    -- #565 review / silent-failure C2: an ENABLED live seat may only end with a
    -- disarmed maxDD if it genuinely has no prop_farm_accounts row (paper seat).
    -- Any other enabled live row landing NULL/<=0 means the derivation went
    -- wrong — abort the whole transaction rather than ship a silent disarm.
    SELECT COUNT(*) INTO bad_live_null
      FROM live_strategies ls
      JOIN _seat_limit_classified c ON c.id = ls.id
     WHERE ls.role = 'live'
       AND ls.is_enabled
       AND (ls.max_drawdown IS NULL OR ls.max_drawdown <= 0)
       AND c.classification <> 'live-with-no-pfa-row';
    IF bad_live_null <> 0 THEN
        RAISE EXCEPTION '#565 self-verify failed — % enabled live seat(s) with a PFA link ended with NULL/0 max_drawdown (breaker disarm)',
            bad_live_null;
    END IF;

    SELECT COUNT(*) INTO default_count
      FROM information_schema.columns
     WHERE table_schema = 'public'
       AND table_name = 'live_strategies'
       AND column_name IN ('daily_loss_limit','max_drawdown')
       AND column_default IS NOT NULL;
    IF default_count <> 0 THEN
        RAISE EXCEPTION '#565 self-verify failed — expected daily_loss_limit/max_drawdown defaults dropped, found % still set',
            default_count;
    END IF;

    RAISE NOTICE '#565 enabled-count invariant OK — enabled before %, after %',
        before_enabled, after_enabled;

    FOR rec IN
        SELECT b.classification,
               b.row_count,
               b.daily_loss_limit_nonnull AS dll_before,
               COUNT(*) FILTER (WHERE ls.daily_loss_limit IS NOT NULL) AS dll_after,
               b.max_drawdown_nonnull AS maxdd_before,
               COUNT(*) FILTER (WHERE ls.max_drawdown IS NOT NULL) AS maxdd_after
          FROM _seat_limit_class_counts_before b
          JOIN _seat_limit_classified c ON c.classification = b.classification
          JOIN live_strategies ls ON ls.id = c.id
         GROUP BY b.classification, b.row_count, b.daily_loss_limit_nonnull, b.max_drawdown_nonnull
         ORDER BY b.classification
    LOOP
        RAISE NOTICE '#565 class % — rows %, daily_loss_limit nonnull % -> %, max_drawdown nonnull % -> %',
            rec.classification, rec.row_count, rec.dll_before, rec.dll_after,
            rec.maxdd_before, rec.maxdd_after;
    END LOOP;

    RAISE NOTICE '#565 seat-limit alignment OK — % row(s) updated; bench limits NULL, funded max_drawdown preserved, DB defaults dropped',
        (SELECT COUNT(*) FROM _seat_limit_planned_updates);
END $$;

COMMIT;
