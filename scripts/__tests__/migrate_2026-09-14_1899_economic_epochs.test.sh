#!/usr/bin/env bash
# Focused #1899 schema proof on an isolated ephemeral PostgreSQL instance.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
MIGRATION="$ROOT/scripts/migrate_2026-09-14_1899_economic_epochs.sql"
CONTAINER="ralph-1899-economic-test-$$"
[[ -f "$MIGRATION" ]] || { echo "FAIL: migration not found" >&2; exit 1; }

cleanup() { docker rm -f "$CONTAINER" >/dev/null 2>&1 || true; }
trap cleanup EXIT

echo "── booting isolated ephemeral postgres:16 ──"
docker run -d --name "$CONTAINER" -e POSTGRES_PASSWORD=test -e POSTGRES_DB=postgres postgres:16 >/dev/null
for _ in $(seq 1 60); do
    docker exec "$CONTAINER" pg_isready -U postgres >/dev/null 2>&1 && break
    sleep 1
done
docker exec "$CONTAINER" pg_isready -U postgres >/dev/null 2>&1 || {
    echo "FAIL: postgres never became ready" >&2; exit 1;
}

psql() { docker exec -i "$CONTAINER" psql -U postgres -d postgres -X -v ON_ERROR_STOP=1 "$@"; }
q() { psql -Atq "$@"; }
try() { psql -q -c "$1" >/dev/null 2>&1; }
apply_migration() { docker exec -i "$CONTAINER" psql -U postgres -d postgres -X -v ON_ERROR_STOP=1 < "$MIGRATION"; }

IDENTITY="$(q -c "SELECT current_database() || '|' || current_setting('port');")"
echo "  db identity: $IDENTITY"
[[ "$IDENTITY" == "postgres|5432" ]] || { echo "FAIL: unexpected target" >&2; exit 1; }

psql >/dev/null <<'SQL'
CREATE TABLE winners (id UUID PRIMARY KEY);
CREATE TABLE winner_firm_scores (
  id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  winner_id UUID NOT NULL REFERENCES winners(id),
  firm TEXT NOT NULL,
  account_size INTEGER NOT NULL,
  score_version SMALLINT NOT NULL DEFAULT 1,
  UNIQUE (winner_id, firm, account_size)
);
INSERT INTO winners VALUES ('00000000-0000-0000-0000-000000000001');
INSERT INTO winner_firm_scores (winner_id, firm, account_size, score_version)
VALUES ('00000000-0000-0000-0000-000000000001', 'tradeify', 50000, 4);
SQL

echo "── applying migration twice (idempotency) ──"
apply_migration >/dev/null
apply_migration >/dev/null

[[ "$(q -c "SELECT count(*) FROM information_schema.tables WHERE table_schema='public' AND table_name IN ('economic_model_epochs','winner_economic_evaluations');")" == 2 ]] || {
    echo "FAIL: economic tables missing" >&2; exit 1;
}
[[ "$(q -c "SELECT count(*) FROM pg_trigger WHERE tgname='trg_winner_firm_scores_score_version_regression' AND NOT tgisinternal;")" == 1 ]] || {
    echo "FAIL: score-version trigger missing" >&2; exit 1;
}
[[ "$(q -c "SELECT score_version FROM winner_firm_scores_pre_1899 WHERE firm='tradeify';")" == 4 ]] || {
    echo "FAIL: pre-cutover rollback snapshot missing or changed" >&2; exit 1;
}
if try "UPDATE winner_firm_scores_pre_1899 SET score_version=5 WHERE firm='tradeify';"; then
    echo "FAIL: rollback snapshot UPDATE was accepted" >&2; exit 1
fi

psql >/dev/null <<'SQL'
INSERT INTO economic_model_epochs (
  epoch_key, model_version, cost_model_version, fill_model_version, rule_version,
  source_revision, source_snapshot_id, source_snapshot_hash, data_as_of, effective_at
) VALUES (
  'epoch-1', 'pa-cash-v2', 'prop-fees-v3', 'fills-v4', 'tradeify-select-v1',
  'abc123', 'bars-2026-09-14', 'sha256:bars', '2026-09-14 00:00+00', '2026-09-14 01:00+00'
);
INSERT INTO winner_economic_evaluations (
  evaluation_key, winner_id, epoch_id, firm, product, plan, stage, account_size,
  horizon_days, currency, model_version, cost_model_version, fill_model_version,
  rule_version, source_snapshot_id, source_snapshot_hash, source_revision,
  data_as_of, evaluated_at, gross_cash_received, total_fees, net_received_cash,
  integrity_status, integrity_reasons
) VALUES (
  'eval-1', '00000000-0000-0000-0000-000000000001', 1, 'tradeify', 'select',
  'flex', 'fresh_pa_conditional', 50000, 90, 'USD', 'pa-cash-v2',
  'prop-fees-v3', 'fills-v4', 'tradeify-select-v1', 'bars-2026-09-14',
  'sha256:bars', 'abc123', '2026-09-14 00:00+00', '2026-09-14 02:00+00',
  1000, 100, 900, 'valid', '[]'
);
SQL

echo "── append-only + idempotent evidence ──"
if try "UPDATE winner_economic_evaluations SET net_received_cash=1 WHERE evaluation_key='eval-1';"; then
    echo "FAIL: evaluation UPDATE was accepted" >&2; exit 1
fi
if try "DELETE FROM economic_model_epochs WHERE epoch_key='epoch-1';"; then
    echo "FAIL: epoch DELETE was accepted" >&2; exit 1
fi
if try "TRUNCATE winner_economic_evaluations;"; then
    echo "FAIL: evaluation TRUNCATE was accepted" >&2; exit 1
fi
psql -c "INSERT INTO winner_economic_evaluations (evaluation_key, winner_id, epoch_id, firm, product, plan, stage, account_size, horizon_days, currency, model_version, cost_model_version, fill_model_version, rule_version, source_snapshot_id, source_snapshot_hash, source_revision, data_as_of, evaluated_at, integrity_status) SELECT evaluation_key, winner_id, epoch_id, firm, product, plan, stage, account_size, horizon_days, currency, model_version, cost_model_version, fill_model_version, rule_version, source_snapshot_id, source_snapshot_hash, source_revision, data_as_of, evaluated_at, integrity_status FROM winner_economic_evaluations WHERE evaluation_key='eval-1' ON CONFLICT (evaluation_key) DO NOTHING;" >/dev/null
[[ "$(q -c "SELECT count(*) FROM winner_economic_evaluations;")" == 1 ]] || { echo "FAIL: duplicate changed evidence count" >&2; exit 1; }
psql -c "INSERT INTO winner_economic_evaluations (evaluation_key, winner_id, epoch_id, firm, product, plan, stage, account_size, horizon_days, currency, model_version, cost_model_version, fill_model_version, rule_version, source_snapshot_id, source_snapshot_hash, source_revision, data_as_of, evaluated_at, integrity_status) SELECT 'retry-with-new-key', winner_id, epoch_id, firm, product, plan, stage, account_size, horizon_days, currency, model_version, cost_model_version, fill_model_version, rule_version, source_snapshot_id, source_snapshot_hash, source_revision, data_as_of, evaluated_at, integrity_status FROM winner_economic_evaluations WHERE evaluation_key='eval-1';" >/dev/null
[[ "$(q -c "SELECT count(*) FROM winner_economic_evaluations;")" == 2 ]] || { echo "FAIL: refreshed evidence was not appended" >&2; exit 1; }

if try "INSERT INTO winner_economic_evaluations (evaluation_key, winner_id, epoch_id, firm, product, plan, stage, account_size, horizon_days, currency, model_version, cost_model_version, fill_model_version, rule_version, source_snapshot_id, source_snapshot_hash, source_revision, data_as_of, evaluated_at, integrity_status) SELECT 'mismatched-epoch', winner_id, epoch_id, firm, product, plan, stage, account_size, horizon_days, currency, 'wrong-model', cost_model_version, fill_model_version, rule_version, source_snapshot_id, source_snapshot_hash, source_revision, data_as_of, evaluated_at, integrity_status FROM winner_economic_evaluations WHERE evaluation_key='eval-1';"; then
    echo "FAIL: mismatched epoch identity was accepted" >&2; exit 1
fi

echo "── score-version regression guard ──"
if try "UPDATE winner_firm_scores SET score_version=3 WHERE firm='tradeify';"; then
    echo "FAIL: score_version regression was accepted" >&2; exit 1
fi
psql -c "UPDATE winner_firm_scores SET score_version=5 WHERE firm='tradeify';" >/dev/null
psql -c "INSERT INTO winner_firm_scores (winner_id, firm, account_size, score_version) VALUES ('00000000-0000-0000-0000-000000000001', 'topstep', 50000, 1);" >/dev/null

echo "── rollback anchor restores the pre-cutover cache ──"
psql >/dev/null <<'SQL'
BEGIN;
DROP TRIGGER trg_winner_firm_scores_score_version_regression ON winner_firm_scores;
LOCK TABLE winner_firm_scores IN ACCESS EXCLUSIVE MODE;
DELETE FROM winner_firm_scores;
INSERT INTO winner_firm_scores (winner_id, firm, account_size, score_version)
SELECT winner_id, firm, account_size, score_version
FROM winner_firm_scores_pre_1899;
COMMIT;
SQL
[[ "$(q -c "SELECT count(*) || ':' || min(score_version) FROM winner_firm_scores;")" == "1:4" ]] || {
    echo "FAIL: rollback snapshot did not restore the exact legacy cache" >&2; exit 1;
}
apply_migration >/dev/null
if try "UPDATE winner_firm_scores SET score_version=3 WHERE firm='tradeify';"; then
    echo "FAIL: roll-forward did not reinstall score regression fence" >&2; exit 1
fi

echo "── late first migration refuses a false rollback anchor ──"
docker exec "$CONTAINER" createdb -U postgres late_migration
docker exec -i "$CONTAINER" psql -U postgres -d late_migration -X -v ON_ERROR_STOP=1 >/dev/null <<'SQL'
CREATE TABLE winners (id UUID PRIMARY KEY);
CREATE TABLE winner_firm_scores (
  id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  winner_id UUID NOT NULL REFERENCES winners(id),
  firm TEXT NOT NULL,
  account_size INTEGER NOT NULL,
  score_version SMALLINT NOT NULL DEFAULT 1,
  UNIQUE (winner_id, firm, account_size)
);
INSERT INTO winners VALUES ('00000000-0000-0000-0000-000000000001');
INSERT INTO winner_firm_scores (winner_id, firm, account_size, score_version)
VALUES ('00000000-0000-0000-0000-000000000001', 'tradeify', 50000, 9);
SQL
if docker exec -i "$CONTAINER" psql -U postgres -d late_migration -X -v ON_ERROR_STOP=1 \
    < "$MIGRATION" >/dev/null 2>&1; then
    echo "FAIL: migration accepted a false pre-cutover snapshot after v9 publication" >&2
    exit 1
fi
echo 'issue #1899: economic epoch/evaluation schema and guards passed on ephemeral PostgreSQL'
