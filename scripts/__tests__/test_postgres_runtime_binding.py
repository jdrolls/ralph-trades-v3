"""Real PostgreSQL exercise for the production durable store adapter."""
from __future__ import annotations

import os
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import psycopg2
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
MIGRATION = ROOT / "scripts/migrate_2026-09-04_1700_production_operation_capabilities.sql"
FORWARD_MIGRATION = ROOT / "scripts/migrate_2026-09-08_terminate_fallback.sql"


def _docker(*args, input_text=None):
    result = subprocess.run(["docker", *args], input=input_text, text=True, check=False,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if result.returncode:
        raise RuntimeError(f"docker command failed: {result.stderr[-2000:]}")
    return result


@pytest.fixture(scope="module")
def pg_runtime():
    container = f"ralph-runtime-binding-{os.getpid()}"
    try:
        _docker("run", "--rm", "-d", "--name", container, "-p", "127.0.0.1::5432",
                "-e", "POSTGRES_PASSWORD=postgres", "-e", "POSTGRES_DB=postgres", "postgres:16-alpine")
    except (OSError, subprocess.CalledProcessError) as exc:
        pytest.skip(f"docker unavailable: {exc}")
    try:
        ready = False
        for _ in range(120):
            ready = subprocess.run(["docker", "exec", container, "pg_isready", "-U", "postgres"],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if ready.returncode == 0:
                ready = True
                break
            time.sleep(0.2)
        if ready is not True:
            pytest.skip("temporary PostgreSQL did not become ready")
        port = int(_docker("port", container, "5432/tcp").stdout.rsplit(":", 1)[1].strip())
        for _ in range(30):
            try:
                _docker("exec", container, "psql", "-X", "-U", "postgres", "-d", "postgres", "-c", "CREATE DATABASE ralph")
                break
            except RuntimeError:
                time.sleep(0.2)
        else:
            raise RuntimeError("temporary PostgreSQL did not accept SQL")
        _docker("exec", container, "psql", "-X", "-U", "postgres", "-d", "postgres", "-c",
                "CREATE ROLE ralph LOGIN PASSWORD 'runtime'; CREATE ROLE ralph_production_capability NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS; CREATE ROLE ralph_production_executor NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS;")
        _docker("exec", "-i", container, "psql", "-X", "-U", "postgres", "-d", "ralph",
                "-v", "expected_database=ralph", "-v", "capability_owner_role=postgres", "-v", "runtime_role=ralph",
                input_text=MIGRATION.read_text())
        _docker("exec", "-i", container, "psql", "-X", "-U", "postgres", "-d", "ralph",
                input_text=FORWARD_MIGRATION.read_text())
        _docker("exec", container, "psql", "-X", "-U", "postgres", "-d", "ralph", "-c",
                "ALTER ROLE ralph_production_capability LOGIN PASSWORD 'cap'; ALTER ROLE ralph_production_executor LOGIN PASSWORD 'exec'; ALTER ROLE ralph_production_observer LOGIN PASSWORD 'observer';")
        _docker("exec", container, "psql", "-X", "-U", "postgres", "-d", "ralph", "-v", "ON_ERROR_STOP=1", "-c", """
            SELECT production_capability_set_kill_switch(false);
            SELECT production_capability_register_issuer('issuer1', repeat('x', 32)::bytea);
            SELECT production_capability_register_authorization(
              'auth-real', '00000000-0000-0000-0000-000000000091', 'proposal-real', 'step-real',
              'provider_stop', production_capability_scope_digest('{"host":"nt-windows","account_id":null,"instrument":null,"order_id":null,"copier_id":null,"quantity":null,"feed":null,"side":null,"provider":"ninjatrader"}'::jsonb),
              'agent-real', NULL, '{"host":"nt-windows","account_id":null,"instrument":null,"order_id":null,"copier_id":null,"quantity":null,"feed":null,"side":null,"provider":"ninjatrader"}'::jsonb);
            DO $$ DECLARE gid uuid := '00000000-0000-0000-0000-000000000092'; issued timestamptz := clock_timestamp(); expires timestamptz := issued + interval '60 seconds'; scope_digest text := production_capability_scope_digest('{"host":"nt-windows","account_id":null,"instrument":null,"order_id":null,"copier_id":null,"quantity":null,"feed":null,"side":null,"provider":"ninjatrader"}'::jsonb); sig bytea;
            BEGIN sig := production_capability_crypto_hmac(convert_to(concat_ws('|',gid::text,'00000000-0000-0000-0000-000000000091','proposal-real','step-real','provider_stop',scope_digest,'agent-real',floor(extract(epoch FROM issued)*1000000)::bigint::text,floor(extract(epoch FROM expires)*1000000)::bigint::text,'issuer1','','auth-real'),'UTF8'),repeat('x',32)::bytea); IF NOT production_capability_issue_grant(gid,'00000000-0000-0000-0000-000000000091','proposal-real','step-real','provider_stop',scope_digest,'agent-real',issued,expires,'issuer1',sig,NULL,'auth-real') THEN RAISE EXCEPTION 'grant setup failed'; END IF; END $$;
            SELECT production_capability_acquire_or_takeover_lease('00000000-0000-0000-0000-000000000093','00000000-0000-0000-0000-000000000092','agent-real',clock_timestamp()+interval '30 seconds');
            SELECT production_capability_record_preconditions('proposal-real','step-real','agent-real',ARRAY[]::text[],'evidence-real',clock_timestamp(),NULL,NULL,NULL,NULL,NULL,NULL);
            INSERT INTO production_capability_risk_attestations(risk_attestation_id,incident_id,grant_id,lease_id,owner_id,scope_digest,market_window_open,firm_risk_approved,copier_coverage_confirmed,slippage_within_limit,flatness_confirmed,working_orders_clear,position_quantity,position_side,working_order_count,observed_at,issuer_id,signature)
            VALUES ('risk-real','00000000-0000-0000-0000-000000000091','00000000-0000-0000-0000-000000000092','00000000-0000-0000-0000-000000000093','agent-real',production_capability_scope_digest('{"host":"nt-windows","account_id":null,"instrument":null,"order_id":null,"copier_id":null,"quantity":null,"feed":null,"side":null,"provider":"ninjatrader"}'::jsonb),true,true,true,true,true,true,NULL,NULL,0,clock_timestamp(),'issuer1',repeat('x',32)::bytea);
            """)
        yield port
    finally:
        _docker("rm", "-f", container)


def test_store_uses_real_json_uuid_and_distinct_role_connections(pg_runtime):
    from incident_operational_capability import (CapabilityDenial, CapabilityGrant, CapabilityLease,
        CapabilityOperation, CapabilityResult, DurableOperationIntent, ExecutionReceipt, OperationScope, PostgresDurableIntentStore, RiskAttestation, _receipt_id, scope_digest)

    def connect(user, password):
        return psycopg2.connect(host="127.0.0.1", port=pg_runtime, dbname="ralph", user=user, password=password)

    capability = connect("ralph_production_capability", "cap")
    executor = connect("ralph_production_executor", "exec")
    store = PostgresDurableIntentStore(capability, executor_connection=executor)
    digest = scope_digest(OperationScope(host="nt-windows", provider="ninjatrader"))
    intent = DurableOperationIntent(uuid.UUID("00000000-0000-0000-0000-000000000094"), uuid.UUID("00000000-0000-0000-0000-000000000092"), uuid.UUID("00000000-0000-0000-0000-000000000093"), "00000000-0000-0000-0000-000000000091", "proposal-real", "step-real", CapabilityOperation.PROVIDER_STOP, digest, "replay-real-000001", "agent-real")
    lease = CapabilityLease(intent.lease_id, intent.grant_id, intent.incident_id, intent.owner_id, datetime.now(timezone.utc), True)
    request = SimpleNamespace(incident_id=intent.incident_id, proposal_idempotency_key="proposal-real", step_idempotency_key="step-real", owner_id="agent-real", durable_intent=intent, risk=RiskAttestation(True, True, True, True, True, True, digest, "risk-real", datetime.now(timezone.utc)), completed_step_idempotency_keys=())
    evidence = store.verify_preconditions(request)
    assert evidence is not None and evidence.evidence_id == "evidence-real"
    assert store.consume_once(intent, lease, request) is True
    claim = store.execution_fence(intent, lease, request)
    assert isinstance(claim, uuid.UUID)
    detail = "reconciliation_execution_fence_failed"
    receipt = ExecutionReceipt(_receipt_id(intent.incident_id, intent.replay_key, CapabilityResult.UNKNOWN, detail), CapabilityResult.UNKNOWN, intent.operation, intent.incident_id, intent.replay_key, claim, CapabilityDenial.EXECUTION_FENCE_FAILED, detail, None)
    recorded = store.append_receipt(intent, claim, receipt)
    if not recorded:
        admin = psycopg2.connect(host="127.0.0.1", port=pg_runtime, dbname="ralph", user="postgres", password="postgres")
        with admin.cursor() as cursor:
                cursor.execute("SELECT execution_state, execution_claim_id, execution_claim_owner, incident_id, replay_key FROM production_capability_intents WHERE intent_id=%s", (str(intent.intent_id),))
                state = cursor.fetchone()
                cursor.execute("SELECT 'ralph:production-capability:v1:' || encode(production_capability_crypto_digest(convert_to(concat_ws('|','ralph:production-capability:v1', %s::text, %s, 'unknown', %s), 'UTF8')), 'hex')", (state[3], state[4], receipt.detail))
                expected = cursor.fetchone()[0]
        admin.close()
        raise AssertionError(f"receipt routine rejected claim state={state} receipt={receipt.receipt_id} expected={expected}")
    assert recorded is True
    capability.close(); executor.close()
