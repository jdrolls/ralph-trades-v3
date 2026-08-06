-- #1455: durable broker-acceptance evidence for resolved live contracts.
-- One row per enabled instrument is sufficient: the preflight probes again when
-- either the resolved contract changes or this successful validation is >=7 days old.
CREATE TABLE IF NOT EXISTS contract_preflight_validations (
    instrument TEXT PRIMARY KEY,
    resolved_contract TEXT NOT NULL,
    validated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_contract_preflight_validations_validated_at
    ON contract_preflight_validations (validated_at);

-- Applying this as `postgres` (rather than as the app role) leaves the table
-- owned by postgres, and the preflight then dies with InsufficientPrivilege on
-- its first write — observed on ralph-live 2026-08-06. Grant explicitly so the
-- migration is correct regardless of which role runs it. Development databases
-- may not define the production application role.
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ralph') THEN
    GRANT SELECT, INSERT, UPDATE, DELETE ON contract_preflight_validations TO ralph;
  END IF;
END
$$;
