-- #1100: durable proof of a confirmed Telegram daily-digest delivery.
-- A row is written only after every Telegram message part returned 2xx.
SELECT current_database(), inet_server_port();

BEGIN;

CREATE TABLE IF NOT EXISTS daily_digest_deliveries (
  trading_date date PRIMARY KEY,
  delivered_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  fingerprint text NOT NULL,
  part_count integer NOT NULL CHECK (part_count >= 1)
);

REVOKE ALL ON TABLE daily_digest_deliveries FROM PUBLIC;

-- The scheduled digest producer can read and rewrite a same-day receipt.
DO $grants$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname='ralph') THEN
    EXECUTE 'REVOKE ALL PRIVILEGES ON TABLE public.daily_digest_deliveries FROM ralph';
    EXECUTE 'GRANT SELECT, INSERT, UPDATE ON TABLE public.daily_digest_deliveries TO ralph';
  END IF;
END
$grants$;

COMMIT;
