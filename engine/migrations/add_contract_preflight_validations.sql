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
