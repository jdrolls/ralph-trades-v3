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
    container = f"ralph-attended-outage-pg-{os.getpid()}"
    try:
        _docker("run", "--rm", "-d", "--name", container, "-p", "127.0.0.1::5432",
                "-e", "POSTGRES_PASSWORD=postgres", "-e", "POSTGRES_DB=postgres", "postgres:16-alpine")
    except (OSError, subprocess.CalledProcessError) as exc:
        pytest.fail(f"required Docker PostgreSQL unavailable: {exc}")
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
            pytest.fail("required temporary PostgreSQL did not become ready")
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
                "-v", "ON_ERROR_STOP=1", "-v", "expected_database=ralph", "-v", "capability_owner_role=postgres", "-v", "runtime_role=ralph",
                input_text=MIGRATION.read_text())
        _docker("exec", "-i", container, "psql", "-X", "-U", "postgres", "-d", "ralph", "-v", "ON_ERROR_STOP=1",
                input_text=FORWARD_MIGRATION.read_text())
        _docker("exec", container, "psql", "-X", "-U", "postgres", "-d", "ralph", "-c", "INSERT INTO production_capability_observer_keys(observer_id,observer_secret) VALUES ('observer1', repeat('x',32)::bytea)")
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


def test_real_postgres_authenticated_lifecycle_fallback_cases(pg_runtime):
    """Exercise observer identity, stale proof, replay, and UNKNOWN preservation."""
    from lifecycle_observer_codec import close_attempt_signature, observer_proof_signature
    def connect(user, password):
        return psycopg2.connect(host="127.0.0.1", port=pg_runtime, dbname="ralph", user=user, password=password)
    admin = connect("postgres", "postgres")
    observer = connect("ralph_production_observer", "observer")
    scope = '{"host":"nt-windows","account_id":null,"instrument":null,"order_id":null,"copier_id":null,"quantity":null,"feed":null,"side":null,"provider":"ninjatrader"}'
    close_id = "00000000-0000-0000-0000-000000000095"
    term_id = "00000000-0000-0000-0000-000000000096"
    incident = "00000000-0000-0000-0000-000000000091"
    grant = "00000000-0000-0000-0000-000000000092"
    lease = "00000000-0000-0000-0000-000000000093"
    digest = ""  # populated by SQL below
    with admin.cursor() as c:
        c.execute("SELECT production_capability_scope_digest(%s::jsonb)", (scope,)); digest = c.fetchone()[0]
        c.execute("SELECT precondition_version_id FROM production_capability_preconditions WHERE evidence_id='evidence-real'")
        precondition = c.fetchone()[0]
        c.execute("""INSERT INTO production_capability_intents
          (intent_id,grant_id,lease_id,incident_id,owner_id,proposal_idempotency_key,step_idempotency_key,source_intent_id,risk_attestation_id,replay_key,required_predecessor_keys,precondition_version_id,operation,scope_digest,scope,execution_state,execution_claim_id,execution_claimed_at,execution_claim_owner)
          VALUES (%s,%s,%s,%s,'agent-real','close-fallback','close-fallback-step',NULL,'risk-real','close-fallback-replay',ARRAY[]::text[],%s,'ninjatrader_close',%s,%s::jsonb,'claimed','00000000-0000-0000-0000-000000000097',clock_timestamp(),'agent-real')""", (close_id,grant,lease,incident,precondition,digest,scope))
        c.execute("""INSERT INTO production_capability_intents
          (intent_id,grant_id,lease_id,incident_id,owner_id,proposal_idempotency_key,step_idempotency_key,source_intent_id,risk_attestation_id,replay_key,required_predecessor_keys,precondition_version_id,operation,scope_digest,scope)
          VALUES (%s,%s,%s,%s,'agent-real','terminate-fallback','terminate-fallback-step',NULL,'risk-real','terminate-fallback-replay',ARRAY[]::text[],%s,'ninjatrader_terminate',%s,%s::jsonb)""", (term_id,grant,lease,incident,precondition,digest,scope))
        c.execute("INSERT INTO production_capability_receipt_outbox(intent_id,replay_key) VALUES (%s,'close-fallback-replay'),(%s,'terminate-fallback-replay')", (close_id,term_id))
        c.execute("SELECT 'ralph:production-capability:v1:'||encode(production_capability_crypto_digest(convert_to(concat_ws('|','ralph:production-capability:v1',%s::text,'close-fallback-replay','unknown','reconciliation_close_failed'),'UTF8')),'hex')", (incident,))
        receipt_id = c.fetchone()[0]
        c.execute("INSERT INTO production_capability_receipts(receipt_id,intent_id,result,detail_code) VALUES (%s,%s,'unknown','reconciliation_close_failed')", (receipt_id,close_id))
        admin.commit()
    started = datetime.now(timezone.utc) - __import__('datetime').timedelta(seconds=2)
    observed = datetime.now(timezone.utc)
    def sig(kind, pid, when, evidence, term=term_id, gates=(True,True,True,True)):
        if kind == "close":
            return close_attempt_signature(close_id, incident, "agent-real", "nt-windows", pid, started, evidence, when, b"x" * 32)
        return observer_proof_signature(close_id, term, incident, "agent-real", "nt-windows", pid, started, evidence, when, gates, b"x" * 32)
    with observer.cursor() as c:
        assert c.execute("SELECT production_capability_publish_close_attempt(%s,'nt-windows',%s,%s,%s,%s,'observer1',%s)", (close_id,1860,started,'close-proof',observed,sig('close',1860,observed,'close-proof'))) is None
        assert c.fetchone()[0] is True
        assert c.execute("SELECT production_capability_publish_observer_proof(%s,%s,'nt-windows',%s,%s,%s,%s,true,true,true,true,'observer1',%s)", (close_id,term_id,1861,started,'wrong-pid',observed,sig('proof',1861,observed,'wrong-pid'))) is None
        assert c.fetchone()[0] is False
        stale = observed - __import__('datetime').timedelta(seconds=11)
        assert c.execute("SELECT production_capability_publish_observer_proof(%s,%s,'nt-windows',%s,%s,%s,%s,true,true,true,true,'observer1',%s)", (close_id,term_id,1860,started,'stale-proof',stale,sig('proof',1860,stale,'stale-proof'))) is None
        assert c.fetchone()[0] is False
        assert c.execute("SELECT production_capability_publish_observer_proof(%s,%s,'nt-windows',%s,%s,%s,%s,true,true,true,true,'observer1',%s)", (close_id,term_id,1860,started,'renewed-proof',observed,sig('proof',1860,observed,'renewed-proof'))) is None
        assert c.fetchone()[0] is True
        observer.commit()
    with admin.cursor() as c:
        c.execute("UPDATE production_capability_intents SET execution_state='completed' WHERE intent_id=%s", (close_id,))
        admin.commit()
    capability = connect("ralph_production_capability", "cap")
    with capability.cursor() as c:
        c.execute("SELECT production_capability_record_lifecycle_fallback(%s,%s)", (close_id,term_id)); assert c.fetchone()[0] is True
        c.execute("SELECT production_capability_record_lifecycle_fallback(%s,%s)", (close_id,term_id)); assert c.fetchone()[0] is False
    capability.commit()
    capability.close(); observer.close(); admin.close()


def test_forward_migration_rejects_unsafe_role_and_adoption(pg_runtime):
    connection = psycopg2.connect(host="127.0.0.1", port=pg_runtime, dbname="ralph", user="postgres", password="postgres")
    try:
        with connection.cursor() as cursor:
            cursor.execute("ALTER ROLE ralph_production_observer SUPERUSER")
            with pytest.raises(psycopg2.errors.RaiseException, match="unsafe preexisting production observer role"):
                cursor.execute(FORWARD_MIGRATION.read_text())
        connection.rollback()
        with connection.cursor() as cursor:
            with pytest.raises(psycopg2.errors.RaiseException, match="refusing preexisting lifecycle object"):
                cursor.execute(FORWARD_MIGRATION.read_text())
        connection.rollback()
        with connection.cursor() as cursor:
            cursor.execute("SELECT rolsuper FROM pg_roles WHERE rolname='ralph_production_observer'")
            assert cursor.fetchone() == (False,)
            cursor.execute("SELECT count(*) FROM production_capability_observer_keys WHERE observer_id='observer1'")
            assert cursor.fetchone() == (1,)
    finally:
        connection.close()


def test_lifecycle_evidence_is_immutable_even_to_owner(pg_runtime):
    connection = psycopg2.connect(host="127.0.0.1", port=pg_runtime, dbname="ralph", user="postgres", password="postgres")
    try:
        # Existing key fixture gives a real mutation attempt, not a catalog-only assertion.
        for statement in ("UPDATE production_capability_observer_keys SET observer_secret=repeat('z',32)::bytea WHERE observer_id='observer1'",
                          "DELETE FROM production_capability_observer_keys WHERE observer_id='observer1'"):
            with connection.cursor() as cursor:
                with pytest.raises(psycopg2.errors.RaiseException, match="append-only"):
                    cursor.execute(statement)
            connection.rollback()
        for table in ("production_capability_lifecycle_close_attempts", "production_capability_lifecycle_observer_proofs", "production_capability_lifecycle_fallbacks"):
            with connection.cursor() as cursor:
                cursor.execute(f"SELECT count(*) FROM public.{table}")
                assert cursor.fetchone()[0] > 0
                with pytest.raises(psycopg2.errors.RaiseException, match="append-only"):
                    cursor.execute(f"UPDATE public.{table} SET process_id=process_id+1")
            connection.rollback()
            with connection.cursor() as cursor:
                with pytest.raises(psycopg2.errors.RaiseException, match="append-only"):
                    cursor.execute(f"DELETE FROM public.{table}")
            connection.rollback()
    finally:
        connection.close()
