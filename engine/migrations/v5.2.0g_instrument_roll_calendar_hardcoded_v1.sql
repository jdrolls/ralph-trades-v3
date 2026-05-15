-- v5.2.0g — hardcoded roll-calendar data for active futures (next ~2.5 years)
--
-- Source: GitHub issue #264. PROJECTS / NJustice ventures + Jonathan directive
-- 2026-05-15: "the rollover schedule won't change so we can hardcode the next
-- couple years of data no problem".
--
-- Conventions
-- ----------
-- Quarterly futures (equity indices, currencies, interest rates) roll into the
-- next contract ~8 calendar days before 3rd Friday of Mar/Jun/Sep/Dec.
--
-- Monthly energy futures (CL, NG, etc.) roll ~8 calendar days before standard
-- expiration. CL/MCL expire ~3 business days before the 25th of the month
-- preceding the contract month — approximated as 17th of prev month - 8d = ~9th
-- of prev month. NG/MNG expire ~3 business days before delivery month - 8d.
-- Approximated uniformly as 15th of prev month minus 8d = 7th of prev month
-- for energy contracts (close enough for the 14-day pre-roll guard).
--
-- Bi-monthly metals (GC, SI active months) roll ~8 days before delivery month.
-- HG monthly. PL Jan/Apr/Jul/Oct. Grains (ZC/ZS) Mar/May/Jul/Sep/Dec.
--
-- The 14-day pre-roll guard in assertNoContractRoll is forgiving — these dates
-- only need to be within ±2 days of actual roll to behave correctly. The first
-- 2 years are hardcoded; refresh cadence post-2028 can come from issue #264
-- follow-on work (automated CME calendar scrape).

BEGIN;

-- ============================================================================
-- Quarterly cycle (Mar/Jun/Sep/Dec): equity indices, currencies, interest rates
-- 3rd Friday of contract month minus 8 days = roll date.
--
-- 2026-Jun-19 - 8d = 2026-06-11
-- 2026-Sep-18 - 8d = 2026-09-10
-- 2026-Dec-18 - 8d = 2026-12-10
-- 2027-Mar-19 - 8d = 2027-03-11
-- 2027-Jun-18 - 8d = 2027-06-10
-- 2027-Sep-17 - 8d = 2027-09-09
-- 2027-Dec-17 - 8d = 2027-12-09
-- 2028-Mar-17 - 8d = 2028-03-09
-- 2028-Jun-16 - 8d = 2028-06-08
-- 2028-Sep-15 - 8d = 2028-09-07
-- 2028-Dec-15 - 8d = 2028-12-07
-- ============================================================================

WITH quarterly_instruments(instrument_id) AS (
    VALUES
        ('ES.v.0'),   ('NQ.v.0'),   ('RTY.v.0'),  ('YM.v.0'),
        ('MES.v.0'),  ('MNQ.v.0'),  ('M2K.v.0'),  ('MYM.v.0'),
        ('6A.v.0'),   ('6B'),       ('6C.v.0'),   ('6J.v.0'),   ('6S'),
        ('M6A.v.0'),  ('M6E.v.0'),
        ('UB.v.0'),   ('ZB.v.0'),   ('ZN.v.0'),   ('ZF.v.0'),   ('ZT.v.0')
),
quarterly_rolls(roll_date, contract_month) AS (
    VALUES
        ('2026-06-11'::date, 'JUN2026'),
        ('2026-09-10'::date, 'SEP2026'),
        ('2026-12-10'::date, 'DEC2026'),
        ('2027-03-11'::date, 'MAR2027'),
        ('2027-06-10'::date, 'JUN2027'),
        ('2027-09-09'::date, 'SEP2027'),
        ('2027-12-09'::date, 'DEC2027'),
        ('2028-03-09'::date, 'MAR2028'),
        ('2028-06-08'::date, 'JUN2028'),
        ('2028-09-07'::date, 'SEP2028'),
        ('2028-12-07'::date, 'DEC2028')
)
INSERT INTO instrument_roll_calendar (instrument_id, roll_date, contract_month, source, notes)
SELECT q.instrument_id, r.roll_date, r.contract_month, 'hardcoded_v1', 'quarterly: 3rd-Friday-minus-8d'
FROM quarterly_instruments q
CROSS JOIN quarterly_rolls r
WHERE EXISTS (SELECT 1 FROM instruments i WHERE i.id = q.instrument_id)
ON CONFLICT (instrument_id, roll_date) DO NOTHING;

-- ============================================================================
-- Monthly energy futures (CL, MCL, NG, MNG, QM): ~7th of prev month
-- 2026-Jun contract → roll 2026-05-07 (already past — start from Jun)
-- ============================================================================

WITH monthly_instruments(instrument_id) AS (
    VALUES ('CL.v.0'), ('MCL.v.0'), ('NG.v.0'), ('MNG.v.0'), ('QM.v.0')
),
monthly_rolls(roll_date, contract_month) AS (
    VALUES
        ('2026-05-19'::date, 'JUN2026'),  -- already-near, post-PR effective for Jul
        ('2026-06-19'::date, 'JUL2026'),
        ('2026-07-21'::date, 'AUG2026'),
        ('2026-08-19'::date, 'SEP2026'),
        ('2026-09-21'::date, 'OCT2026'),
        ('2026-10-19'::date, 'NOV2026'),
        ('2026-11-19'::date, 'DEC2026'),
        ('2026-12-21'::date, 'JAN2027'),
        ('2027-01-21'::date, 'FEB2027'),
        ('2027-02-19'::date, 'MAR2027'),
        ('2027-03-22'::date, 'APR2027'),
        ('2027-04-21'::date, 'MAY2027'),
        ('2027-05-19'::date, 'JUN2027'),
        ('2027-06-21'::date, 'JUL2027'),
        ('2027-07-21'::date, 'AUG2027'),
        ('2027-08-19'::date, 'SEP2027'),
        ('2027-09-21'::date, 'OCT2027'),
        ('2027-10-19'::date, 'NOV2027'),
        ('2027-11-19'::date, 'DEC2027'),
        ('2027-12-21'::date, 'JAN2028'),
        ('2028-01-21'::date, 'FEB2028'),
        ('2028-02-21'::date, 'MAR2028'),
        ('2028-03-21'::date, 'APR2028'),
        ('2028-04-19'::date, 'MAY2028'),
        ('2028-05-19'::date, 'JUN2028')
)
INSERT INTO instrument_roll_calendar (instrument_id, roll_date, contract_month, source, notes)
SELECT q.instrument_id, r.roll_date, r.contract_month, 'hardcoded_v1', 'monthly energy: ~6d-before-expiration'
FROM monthly_instruments q
CROSS JOIN monthly_rolls r
WHERE EXISTS (SELECT 1 FROM instruments i WHERE i.id = q.instrument_id)
ON CONFLICT (instrument_id, roll_date) DO NOTHING;

-- ============================================================================
-- Bi-monthly metals (GC, MGC, PL): even-month delivery (Feb/Apr/Jun/Aug/Oct/Dec for GC)
-- Roll ~8 days before contract delivery month start.
-- ============================================================================

WITH gold_instruments(instrument_id) AS (
    VALUES ('GC.v.0'), ('MGC.v.0')
),
gold_rolls(roll_date, contract_month) AS (
    VALUES
        ('2026-05-23'::date, 'JUN2026'),
        ('2026-07-24'::date, 'AUG2026'),
        ('2026-09-23'::date, 'OCT2026'),
        ('2026-11-23'::date, 'DEC2026'),
        ('2027-01-22'::date, 'FEB2027'),
        ('2027-03-24'::date, 'APR2027'),
        ('2027-05-24'::date, 'JUN2027'),
        ('2027-07-23'::date, 'AUG2027'),
        ('2027-09-23'::date, 'OCT2027'),
        ('2027-11-23'::date, 'DEC2027'),
        ('2028-01-24'::date, 'FEB2028'),
        ('2028-03-23'::date, 'APR2028'),
        ('2028-05-23'::date, 'JUN2028')
)
INSERT INTO instrument_roll_calendar (instrument_id, roll_date, contract_month, source, notes)
SELECT q.instrument_id, r.roll_date, r.contract_month, 'hardcoded_v1', 'gold bi-monthly: even-month delivery'
FROM gold_instruments q
CROSS JOIN gold_rolls r
WHERE EXISTS (SELECT 1 FROM instruments i WHERE i.id = q.instrument_id)
ON CONFLICT (instrument_id, roll_date) DO NOTHING;

-- PL: quarterly Jan/Apr/Jul/Oct
WITH platinum_rolls(roll_date, contract_month) AS (
    VALUES
        ('2026-06-23'::date, 'JUL2026'),
        ('2026-09-23'::date, 'OCT2026'),
        ('2026-12-23'::date, 'JAN2027'),
        ('2027-03-23'::date, 'APR2027'),
        ('2027-06-23'::date, 'JUL2027'),
        ('2027-09-23'::date, 'OCT2027'),
        ('2027-12-23'::date, 'JAN2028'),
        ('2028-03-23'::date, 'APR2028')
)
INSERT INTO instrument_roll_calendar (instrument_id, roll_date, contract_month, source, notes)
SELECT 'PL.v.0', r.roll_date, r.contract_month, 'hardcoded_v1', 'platinum quarterly'
FROM platinum_rolls r
WHERE EXISTS (SELECT 1 FROM instruments i WHERE i.id = 'PL.v.0')
ON CONFLICT (instrument_id, roll_date) DO NOTHING;

-- HG (copper): monthly, even-month-heavy. Conservative: same as gold cadence.
WITH hg_rolls(roll_date, contract_month) AS (
    VALUES
        ('2026-05-23'::date, 'JUN2026'),
        ('2026-06-23'::date, 'JUL2026'),
        ('2026-07-23'::date, 'AUG2026'),
        ('2026-08-23'::date, 'SEP2026'),
        ('2026-09-23'::date, 'OCT2026'),
        ('2026-10-23'::date, 'NOV2026'),
        ('2026-11-23'::date, 'DEC2026'),
        ('2026-12-23'::date, 'JAN2027'),
        ('2027-01-23'::date, 'FEB2027'),
        ('2027-02-23'::date, 'MAR2027'),
        ('2027-03-23'::date, 'APR2027'),
        ('2027-04-23'::date, 'MAY2027'),
        ('2027-05-23'::date, 'JUN2027'),
        ('2027-06-23'::date, 'JUL2027'),
        ('2027-07-23'::date, 'AUG2027'),
        ('2027-08-23'::date, 'SEP2027'),
        ('2027-09-23'::date, 'OCT2027'),
        ('2027-10-23'::date, 'NOV2027'),
        ('2027-11-23'::date, 'DEC2027'),
        ('2027-12-23'::date, 'JAN2028'),
        ('2028-01-23'::date, 'FEB2028'),
        ('2028-02-23'::date, 'MAR2028'),
        ('2028-03-23'::date, 'APR2028'),
        ('2028-04-23'::date, 'MAY2028'),
        ('2028-05-23'::date, 'JUN2028')
)
INSERT INTO instrument_roll_calendar (instrument_id, roll_date, contract_month, source, notes)
SELECT 'HG.v.0', r.roll_date, r.contract_month, 'hardcoded_v1', 'copper monthly'
FROM hg_rolls r
WHERE EXISTS (SELECT 1 FROM instruments i WHERE i.id = 'HG.v.0')
ON CONFLICT (instrument_id, roll_date) DO NOTHING;

-- ============================================================================
-- Grains (ZC, ZS) — Mar/May/Jul/Sep/Dec contracts; roll ~8 days before delivery
-- ============================================================================

WITH grain_instruments(instrument_id) AS (
    VALUES ('ZC'), ('ZS')
),
grain_rolls(roll_date, contract_month) AS (
    VALUES
        ('2026-06-22'::date, 'JUL2026'),
        ('2026-08-23'::date, 'SEP2026'),
        ('2026-11-22'::date, 'DEC2026'),
        ('2027-02-21'::date, 'MAR2027'),
        ('2027-04-22'::date, 'MAY2027'),
        ('2027-06-22'::date, 'JUL2027'),
        ('2027-08-23'::date, 'SEP2027'),
        ('2027-11-22'::date, 'DEC2027'),
        ('2028-02-21'::date, 'MAR2028'),
        ('2028-04-22'::date, 'MAY2028')
)
INSERT INTO instrument_roll_calendar (instrument_id, roll_date, contract_month, source, notes)
SELECT q.instrument_id, r.roll_date, r.contract_month, 'hardcoded_v1', 'grains: Mar/May/Jul/Sep/Dec'
FROM grain_instruments q
CROSS JOIN grain_rolls r
WHERE EXISTS (SELECT 1 FROM instruments i WHERE i.id = q.instrument_id)
ON CONFLICT (instrument_id, roll_date) DO NOTHING;

COMMIT;
