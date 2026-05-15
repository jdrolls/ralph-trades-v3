-- v5.2.0f — instrument_roll_calendar table (multi-row roll history)
--
-- Source: GitHub issue #264 (FU-2026-05-25-INSTRUMENT-ROLL-CALENDAR).
-- Supersedes the single-column `instruments.next_roll_date` (v5.2.0e) which only
-- carried the nearest upcoming roll. A multi-row table is simpler to populate
-- statically (hardcoded "next 2 years"), simpler to refresh from CME calendar
-- data later, and supports forward-looking queries naturally.
--
-- `assertNoContractRoll(instrumentId)` updated to query this table:
--   SELECT roll_date FROM instrument_roll_calendar
--    WHERE instrument_id = $1 AND roll_date >= CURRENT_DATE
--    ORDER BY roll_date ASC LIMIT 1
--
-- Population: v5.2.0g hardcodes Mar/Jun/Sep/Dec quarterly futures (equity index,
-- currencies, interest rates) + monthly energy contracts + bi-monthly metals
-- for the next ~24 months. Source tag in `source` column identifies provenance
-- so future automated refreshers can update without clobbering hardcoded rows.

BEGIN;

CREATE TABLE instrument_roll_calendar (
    id BIGSERIAL PRIMARY KEY,
    instrument_id TEXT NOT NULL REFERENCES instruments(id),
    roll_date DATE NOT NULL,
    contract_month VARCHAR(8),     -- e.g., 'JUN2026' (target contract being rolled INTO)
    source TEXT NOT NULL DEFAULT 'hardcoded_v1',
    notes TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Unique index covers both the ON CONFLICT predicate and the lookup pattern
-- (WHERE instrument_id = $1 AND roll_date >= CURRENT_DATE ORDER BY roll_date LIMIT 1).
-- The earlier draft attempted a partial WHERE roll_date >= CURRENT_DATE clause —
-- CURRENT_DATE is not IMMUTABLE so postgres rejects it as an index predicate.
-- The unique index alone is enough; no separate non-unique index needed.
CREATE UNIQUE INDEX uniq_roll_calendar
    ON instrument_roll_calendar(instrument_id, roll_date);

COMMIT;
