-- Correct the already-applied ZS rows seeded by v5.2.0g.
--
-- Soybeans list Jan/Mar/May/Jul/Aug/Sep/Nov, unlike the ZC schedule that
-- v5.2.0g applied to both products. Each date is an exact front-month
-- transition from CrossTrade's physical-delivery resolver, including the
-- January year-wrap. This is intentionally a forward repair: do not edit or
-- re-run the historical seed migration.
BEGIN;

DELETE FROM instrument_roll_calendar
WHERE instrument_id = 'ZS'
  AND source = 'hardcoded_v1'
  AND notes = 'grains: Mar/May/Jul/Sep/Dec';

WITH zs_rolls(roll_date, contract_month) AS (
    VALUES
        ('2026-02-26'::date, 'MAY2026'),
        ('2026-04-26'::date, 'JUL2026'),
        ('2026-06-26'::date, 'AUG2026'),
        ('2026-07-26'::date, 'SEP2026'),
        ('2026-08-26'::date, 'NOV2026'),
        ('2026-10-26'::date, 'JAN2027'),
        ('2027-01-01'::date, 'MAR2027'),
        ('2027-02-26'::date, 'MAY2027'),
        ('2027-04-26'::date, 'JUL2027'),
        ('2027-06-26'::date, 'AUG2027'),
        ('2027-07-26'::date, 'SEP2027'),
        ('2027-08-26'::date, 'NOV2027'),
        ('2027-10-26'::date, 'JAN2028'),
        ('2028-01-01'::date, 'MAR2028'),
        ('2028-02-26'::date, 'MAY2028'),
        ('2028-04-26'::date, 'JUL2028')
)
INSERT INTO instrument_roll_calendar (instrument_id, roll_date, contract_month, source, notes)
SELECT 'ZS', roll_date, contract_month, 'zs_cycle_correction_v1',
       'soybeans: exact resolver transitions; corrects v5.2.0g ZC-derived seed'
FROM zs_rolls
ON CONFLICT (instrument_id, roll_date) DO NOTHING;

DO $$
DECLARE
    unmatched_rows integer;
    invalid_rows integer;
BEGIN
    SELECT count(*) INTO unmatched_rows
    FROM (
        VALUES
            ('2026-02-26'::date, 'MAY2026'), ('2026-04-26'::date, 'JUL2026'),
            ('2026-06-26'::date, 'AUG2026'), ('2026-07-26'::date, 'SEP2026'),
            ('2026-08-26'::date, 'NOV2026'), ('2026-10-26'::date, 'JAN2027'),
            ('2027-01-01'::date, 'MAR2027'), ('2027-02-26'::date, 'MAY2027'),
            ('2027-04-26'::date, 'JUL2027'), ('2027-06-26'::date, 'AUG2027'),
            ('2027-07-26'::date, 'SEP2027'), ('2027-08-26'::date, 'NOV2027'),
            ('2027-10-26'::date, 'JAN2028'), ('2028-01-01'::date, 'MAR2028'),
            ('2028-02-26'::date, 'MAY2028'), ('2028-04-26'::date, 'JUL2028')
    ) AS expected(roll_date, contract_month)
    LEFT JOIN instrument_roll_calendar actual
      ON actual.instrument_id = 'ZS'
     AND actual.roll_date = expected.roll_date
     AND actual.contract_month = expected.contract_month
    WHERE actual.id IS NULL;

    IF unmatched_rows <> 0 THEN
        RAISE EXCEPTION 'ZS roll-calendar correction did not establish % resolver row(s)', unmatched_rows;
    END IF;

    SELECT count(*) INTO invalid_rows
    FROM instrument_roll_calendar
    WHERE instrument_id = 'ZS'
      AND source = 'zs_cycle_correction_v1'
      AND contract_month !~ '^(JAN|MAR|MAY|JUL|AUG|SEP|NOV)[0-9]{4}$';

    IF invalid_rows <> 0 THEN
        RAISE EXCEPTION 'ZS roll-calendar correction wrote % invalid contract month(s)', invalid_rows;
    END IF;
END $$;

COMMIT;
