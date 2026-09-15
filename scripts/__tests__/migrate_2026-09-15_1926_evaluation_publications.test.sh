#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
MIGRATION="$ROOT/scripts/migrate_2026-09-15_1926_evaluation_publications.sql"
CONTAINER="ralph-1926-eval-publication-$$"
cleanup() { docker rm -f "$CONTAINER" >/dev/null 2>&1 || true; }
trap cleanup EXIT
command -v docker >/dev/null || { echo 'SKIP: docker unavailable'; exit 0; }
docker run -d --name "$CONTAINER" -e POSTGRES_PASSWORD=test postgres:16 >/dev/null
for _ in $(seq 1 60); do docker exec "$CONTAINER" pg_isready -U postgres >/dev/null 2>&1 && break; sleep 1; done
p() { docker exec -e PGPASSWORD=test -i "$CONTAINER" psql -X -U postgres -d postgres -v ON_ERROR_STOP=1 "$@"; }
q() { p -tAq -c "$1"; }
expect() { [[ "$1" == "$2" ]] || { echo "FAIL: expected [$2], got [$1]" >&2; exit 1; }; }
expect_fail() { if p -c "$1" >/dev/null 2>&1; then echo 'FAIL: expected SQL failure' >&2; exit 1; fi; }
p <<'SQL'
CREATE TABLE economic_model_epochs (id BIGSERIAL PRIMARY KEY, epoch_key TEXT UNIQUE NOT NULL, objective_identity TEXT NOT NULL, model_version TEXT NOT NULL, cost_model_version TEXT NOT NULL, fill_model_version TEXT NOT NULL, rule_version TEXT NOT NULL, source_revision TEXT NOT NULL, source_snapshot_id TEXT NOT NULL, source_snapshot_hash TEXT NOT NULL, data_as_of TIMESTAMPTZ NOT NULL, effective_at TIMESTAMPTZ NOT NULL, created_at TIMESTAMPTZ DEFAULT now(), metadata JSONB NOT NULL DEFAULT '{}');
CREATE TABLE runs (id UUID PRIMARY KEY, optimization_mode TEXT NOT NULL);
CREATE TABLE winners (id UUID PRIMARY KEY, run_id UUID NOT NULL, winner_mode TEXT NOT NULL);
CREATE TABLE winner_economic_evaluations (id BIGSERIAL PRIMARY KEY, evaluation_key TEXT UNIQUE NOT NULL, winner_id UUID NOT NULL, epoch_id BIGINT NOT NULL, firm TEXT NOT NULL, product TEXT NOT NULL, plan TEXT NOT NULL, stage TEXT NOT NULL, account_size INTEGER NOT NULL, horizon_days INTEGER NOT NULL, currency TEXT NOT NULL, model_version TEXT NOT NULL, cost_model_version TEXT NOT NULL, fill_model_version TEXT NOT NULL, rule_version TEXT NOT NULL, source_snapshot_id TEXT NOT NULL, source_snapshot_hash TEXT NOT NULL, source_revision TEXT NOT NULL, data_as_of TIMESTAMPTZ NOT NULL, evaluated_at TIMESTAMPTZ NOT NULL, available_at TIMESTAMPTZ NOT NULL, objective_identity TEXT NOT NULL, optimization_mode TEXT NOT NULL, integrity_status TEXT NOT NULL, source_completeness NUMERIC, provenance JSONB NOT NULL);
CREATE TABLE economic_model_epoch_events (event_id BIGSERIAL PRIMARY KEY, epoch_id BIGINT, event_type TEXT);
CREATE VIEW economic_active_model_epoch AS SELECT e.*, 'activated'::TEXT AS state, NULL::TIMESTAMPTZ AS event_at, NULL::TEXT AS actor, NULL::TEXT AS reason FROM economic_model_epochs e WHERE false;
SQL
p < "$MIGRATION" >/dev/null
p <<'SQL'
CREATE EXTENSION IF NOT EXISTS pgcrypto;
SELECT public.ralph_create_evaluation_epoch('eval-test','eval:pass-rate:v1','m1','c1','f1','r1','rev1','snap1','hash1',now(),'{"publication_kind":"evaluation-selection-v1","firm":"apex","product":"evaluation","plan":"50k-trailing-intraday","account_size":"50000","horizon_days":"30","economic_context":"purchased_untouched","platform":"tradovate","fee_context":{"evaluation":80}}');
INSERT INTO runs VALUES ('00000000-0000-0000-0000-000000000001','eval');
INSERT INTO winners VALUES ('00000000-0000-0000-0000-000000000002','00000000-0000-0000-0000-000000000001','eval');
INSERT INTO winner_economic_evaluations VALUES (DEFAULT,'ev1','00000000-0000-0000-0000-000000000002',1,'apex','evaluation','50k-trailing-intraday','new_eval_attempt',50000,30,'USD','m1','c1','f1','r1','snap1','hash1','rev1',now(),now(),now(),'eval:pass-rate:v1','eval','valid',1,'{"economic_context":"purchased_untouched","platform":"tradovate","fee_context":{"evaluation":80}}');
SELECT public.ralph_close_evaluation_publication(1,'[{"winner_id":"00000000-0000-0000-0000-000000000002","evaluation_key":"ev1","status":"evaluated"}]',encode(digest(convert_to(('[{"winner_id":"00000000-0000-0000-0000-000000000002","evaluation_key":"ev1","status":"evaluated"}]'::jsonb)::text,'UTF8'),'sha256'),'hex'),1,'purchased_untouched','tradovate','{"evaluation":80}');
SELECT 1 FROM public.opportunity_readable_epochs WHERE id=1 AND publication_state='closed_evaluation';
DO $$
BEGIN
  BEGIN
    INSERT INTO winner_economic_evaluations VALUES (DEFAULT,'ev-after','00000000-0000-0000-0000-000000000002',1,'apex','evaluation','50k-trailing-intraday','new_eval_attempt',50000,30,'USD','m1','c1','f1','r1','snap1','hash1','rev1',now(),now(),now(),'eval:pass-rate:v1','eval','valid',1,'{"economic_context":"purchased_untouched","platform":"tradovate","fee_context":{"evaluation":80}}');
    RAISE EXCEPTION 'append fence did not reject post-close row';
  EXCEPTION WHEN SQLSTATE '55006' THEN NULL;
  END;
END $$;
SQL
expect "$(q 'SELECT count(*) FROM evaluation_publications')" '1'
expect "$(q "SELECT count(*) FROM opportunity_readable_epochs WHERE id=1 AND publication_state='closed_evaluation'")" '1'
expect "$(q "SELECT public.ralph_close_evaluation_publication(1,'[{\"winner_id\":\"00000000-0000-0000-0000-000000000002\",\"evaluation_key\":\"ev1\",\"status\":\"evaluated\"}]',encode(digest(convert_to(('[{\"winner_id\":\"00000000-0000-0000-0000-000000000002\",\"evaluation_key\":\"ev1\",\"status\":\"evaluated\"}]'::jsonb)::text,'UTF8'),'sha256'),'hex'),1,'purchased_untouched','tradovate','{\"evaluation\":80}')")" '1'
expect_fail "SELECT public.ralph_close_evaluation_publication(1,'[{\"winner_id\":\"00000000-0000-0000-0000-000000000002\",\"evaluation_key\":\"ev1\",\"status\":\"evaluated\"}]','$(printf '%064d' 0)',1,'purchased_untouched','tradovate','{\"evaluation\":80}')"
expect_fail "SELECT public.ralph_close_evaluation_publication(1,'[{\"winner_id\":\"00000000-0000-0000-0000-000000000002\",\"evaluation_key\":\"ev1\",\"status\":\"excluded\",\"reason\":\"x\"}]',encode(digest(convert_to(('[{\"winner_id\":\"00000000-0000-0000-0000-000000000002\",\"evaluation_key\":\"ev1\",\"status\":\"excluded\",\"reason\":\"x\"}]'::jsonb)::text,'UTF8'),'sha256'),'hex'),1,'purchased_untouched','tradovate','{\"evaluation\":80}')"
expect_fail "INSERT INTO winner_economic_evaluations VALUES (DEFAULT,'ev-late','00000000-0000-0000-0000-000000000002',1,'apex','evaluation','50k-trailing-intraday','new_eval_attempt',50000,30,'USD','m1','c1','f1','r1','snap1','hash1','rev1',now(),now(),now(),'eval:pass-rate:v1','eval','valid',1,'{\"economic_context\":\"purchased_untouched\",\"platform\":\"tradovate\",\"fee_context\":{\"evaluation\":80}}')"
# A NULL completeness row cannot close a publication.
p -c "SELECT public.ralph_create_evaluation_epoch('eval-null','eval:pass-rate:v1','m1','c1','f1','r1','rev1','snap-null','hash-null',now(),'{\"publication_kind\":\"evaluation-selection-v1\",\"firm\":\"apex\",\"product\":\"evaluation\",\"plan\":\"50k-trailing-intraday\",\"account_size\":\"50000\",\"horizon_days\":\"30\",\"economic_context\":\"purchased_untouched\",\"platform\":\"tradovate\",\"fee_context\":{\"evaluation\":80}}')" >/dev/null
p -c "INSERT INTO winner_economic_evaluations VALUES (DEFAULT,'ev-null','00000000-0000-0000-0000-000000000002',2,'apex','evaluation','50k-trailing-intraday','new_eval_attempt',50000,30,'USD','m1','c1','f1','r1','snap-null','hash-null','rev1',now(),now(),now(),'eval:pass-rate:v1','eval','valid',NULL,'{\"economic_context\":\"purchased_untouched\",\"platform\":\"tradovate\",\"fee_context\":{\"evaluation\":80}}')" >/dev/null
expect_fail "SELECT public.ralph_close_evaluation_publication(2,'[{\"winner_id\":\"00000000-0000-0000-0000-000000000002\",\"evaluation_key\":\"ev-null\",\"status\":\"evaluated\"}]',encode(digest(convert_to(('[{\"winner_id\":\"00000000-0000-0000-0000-000000000002\",\"evaluation_key\":\"ev-null\",\"status\":\"evaluated\"}]'::jsonb)::text,'UTF8'),'sha256'),'hex'),1,'purchased_untouched','tradovate','{\"evaluation\":80}')"
# A strategy-mode mismatch and fee mismatch cannot be relabeled into closure.
p -c "SELECT public.ralph_create_evaluation_epoch('eval-mode','eval:pass-rate:v1','m1','c1','f1','r1','rev1','snap-mode','hash-mode',now(),'{\"publication_kind\":\"evaluation-selection-v1\",\"firm\":\"apex\",\"product\":\"evaluation\",\"plan\":\"50k-trailing-intraday\",\"account_size\":\"50000\",\"horizon_days\":\"30\",\"economic_context\":\"purchased_untouched\",\"platform\":\"tradovate\",\"fee_context\":{\"evaluation\":80}}')" >/dev/null
p -c "INSERT INTO winner_economic_evaluations VALUES (DEFAULT,'ev-mode','00000000-0000-0000-0000-000000000002',3,'apex','evaluation','50k-trailing-intraday','new_eval_attempt',50000,30,'USD','m1','c1','f1','r1','snap-mode','hash-mode','rev1',now(),now(),now(),'eval:pass-rate:v1','pa','valid',1,'{\"economic_context\":\"purchased_untouched\",\"platform\":\"tradovate\",\"fee_context\":{\"evaluation\":80}}')" >/dev/null
expect_fail "SELECT public.ralph_close_evaluation_publication(3,'[{\"winner_id\":\"00000000-0000-0000-0000-000000000002\",\"evaluation_key\":\"ev-mode\",\"status\":\"evaluated\"}]',encode(digest(convert_to(('[{\"winner_id\":\"00000000-0000-0000-0000-000000000002\",\"evaluation_key\":\"ev-mode\",\"status\":\"evaluated\"}]'::jsonb)::text,'UTF8'),'sha256'),'hex'),1,'purchased_untouched','tradovate','{\"evaluation\":80}')"
echo 'PASS migrate_2026-09-15_1926_evaluation_publications'
