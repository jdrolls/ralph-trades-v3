CREATE TABLE IF NOT EXISTS payout_eligibility_snapshots (
  id                        SERIAL PRIMARY KEY,
  account_id                INTEGER NOT NULL REFERENCES prop_farm_accounts(id) ON DELETE CASCADE,
  snapshot_date             DATE    NOT NULL,
  verdict                   VARCHAR(24) NOT NULL
                            CHECK (verdict IN ('eligible','not_eligible','cannot_determine')),
  withdrawable_amount       NUMERIC,
  payout_ordinal            INTEGER,
  total_profit              NUMERIC,
  max_day_profit            NUMERIC,
  max_day_date              DATE,
  consistency_ratio         NUMERIC,
  consistency_threshold     NUMERIC,
  qualifying_days           INTEGER,
  qualifying_days_required  INTEGER,
  buffer_above_floor        NUMERIC,
  binding_constraint        VARCHAR(48),
  binding_constraint_detail TEXT,
  next_eligible_date        DATE,
  data_quality_flags        TEXT[],
  computed_at               TIMESTAMP NOT NULL DEFAULT NOW(),
  UNIQUE (account_id, snapshot_date)
);

CREATE INDEX IF NOT EXISTS idx_payout_eligibility_snapshots_snapshot_date
  ON payout_eligibility_snapshots (snapshot_date DESC);

-- Development databases may not define the production application role.
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ralph') THEN
    GRANT SELECT, INSERT, UPDATE, DELETE ON payout_eligibility_snapshots TO ralph;
    GRANT USAGE, SELECT ON SEQUENCE payout_eligibility_snapshots_id_seq TO ralph;
  END IF;
END $$;
