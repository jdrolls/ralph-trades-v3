-- V5.3 / issues #1310 + #1309: append-only notification fire ledger.
--
-- Every notification attempt needs durable operational evidence, including
-- policy drops, batches, dedup suppression, missing credentials, and failed
-- transports. This table is intentionally an append-only application log:
-- application code must never UPDATE or DELETE its rows.
--
-- Migration order: APPLY THIS SQL BEFORE deploying the notification
-- chokepoint. Its writer is best-effort so a missing table cannot suppress a
-- Telegram delivery, but production observability depends on this schema.
--
-- severity is expected to contain CRITICAL, WARNING, INFO, or DIGEST and
-- delivery_action is expected to contain immediate, batch, or drop. Neither
-- column has a CHECK constraint so future literals remain additive at deploy.

CREATE TABLE IF NOT EXISTS alert_fires (
  id              bigserial   PRIMARY KEY,
  alert_type      text        NOT NULL,
  subject_id      text        NOT NULL,
  severity        text        NOT NULL,
  fired_at        timestamptz NOT NULL DEFAULT now(),
  delivery_action text        NOT NULL,
  delivered       boolean     NOT NULL,
  source          text        NOT NULL,
  message_hash    text,
  payload         jsonb
);

CREATE INDEX IF NOT EXISTS alert_fires_type_subject_time
  ON alert_fires (alert_type, subject_id, fired_at DESC);
CREATE INDEX IF NOT EXISTS alert_fires_fired_at ON alert_fires (fired_at DESC);
CREATE INDEX IF NOT EXISTS alert_fires_severity_time
  ON alert_fires (severity, fired_at DESC);

COMMENT ON TABLE alert_fires IS
  'V5.3 / issues #1310 + #1309: append-only notification fire ledger; never UPDATEd or DELETEd by application code. Expected severity values: CRITICAL, WARNING, INFO, DIGEST; expected delivery_action values: immediate, batch, drop. Values remain open for future literals.';
