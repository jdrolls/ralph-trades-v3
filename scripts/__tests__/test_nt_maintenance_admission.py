"""Real disposable PostgreSQL tests for the #1616 admission gate."""
from __future__ import annotations

import os
import asyncio
import subprocess
import sys
import threading
import time
from pathlib import Path
from uuid import UUID

import psycopg2
import pytest

ROOT = Path(__file__).resolve().parents[2]
MIGRATION = ROOT / "scripts/migrate_2026-09-08_nt_maintenance_admission.sql"
sys.path.insert(0, str(ROOT / "scripts"))


def docker(*args, input_text=None):
    result = subprocess.run(["docker", *args], input=input_text, text=True,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
    if result.returncode:
        raise RuntimeError(result.stderr[-2000:])
    return result


@pytest.fixture(scope="module")
def pg_runtime():
    name = f"ralph-nt-maintenance-{os.getpid()}"
    try:
        docker("run", "--rm", "-d", "--name", name, "-p", "127.0.0.1::5432",
               "-e", "POSTGRES_PASSWORD=postgres", "-e", "POSTGRES_DB=postgres",
               "postgres:16-alpine")
    except (OSError, RuntimeError) as exc:
        pytest.fail(f"docker unavailable: {exc}")
    try:
        for _ in range(120):
            if subprocess.run(["docker", "exec", name, "pg_isready", "-U", "postgres"],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0:
                break
            time.sleep(0.2)
        else:
            pytest.fail("temporary PostgreSQL did not become ready")
        port = int(docker("port", name, "5432/tcp").stdout.rsplit(":", 1)[1].strip())
        for _ in range(30):
            try:
                docker("exec", name, "psql", "-X", "-U", "postgres", "-d", "postgres",
                       "-v", "ON_ERROR_STOP=1", "-c", "CREATE DATABASE ralph")
                break
            except RuntimeError:
                time.sleep(0.2)
        else:
            raise RuntimeError("temporary PostgreSQL did not accept CREATE DATABASE")
        docker("exec", "-i", name, "psql", "-X", "-U", "postgres", "-d", "ralph",
               "-v", "ON_ERROR_STOP=1", input_text=MIGRATION.read_text())
        docker("exec", name, "psql", "-X", "-U", "postgres", "-d", "ralph", "-v", "ON_ERROR_STOP=1", "-c", """
          ALTER ROLE ralph_nt_maintenance_owner LOGIN PASSWORD 'owner';
          ALTER ROLE ralph_nt_entry_producer LOGIN PASSWORD 'producer';
          ALTER ROLE ralph_nt_evidence_reconciler LOGIN PASSWORD 'reconciler';
        """)
        yield port
    finally:
        docker("rm", "-f", name)


def conn(port, role, password, dbname="ralph"):
    return psycopg2.connect(host="127.0.0.1", port=port, dbname=dbname, user=role, password=password)


def test_hold_and_admission_are_serialized(pg_runtime):
    producer = conn(pg_runtime, "ralph_nt_entry_producer", "producer")
    owner = conn(pg_runtime, "ralph_nt_maintenance_owner", "owner")
    with owner.cursor() as cur:
        cur.execute("SELECT nt_register_producer('nt-test','producer-a','ralph_nt_entry_producer')")
    owner.commit()
    producer.autocommit = False
    with producer.cursor() as cur:
        cur.execute("BEGIN")
        cur.execute("SELECT nt_acquire_entry_admission('nt-test','producer-a','dispatch-serial')")
        assert cur.fetchone()[0] is True
        started = threading.Event()
        done = threading.Event()
        result = {}

        def request():
            started.set()
            try:
                with owner.cursor() as held:
                    held.execute("SELECT nt_request_maintenance_hold('nt-test','operator')")
                    result["hold"] = held.fetchone()[0]
                owner.commit()
            finally:
                done.set()

        thread = threading.Thread(target=request)
        thread.start()
        assert started.wait(2)
        time.sleep(0.25)
        assert not done.is_set(), "hold acquisition must wait on the admission host lock"
        producer.commit()
    thread.join(timeout=5)
    assert done.is_set()
    assert UUID(str(result["hold"]))
    with producer.cursor() as cur:
        cur.execute("SELECT nt_acquire_entry_admission('nt-test','producer-a','dispatch-blocked')")
        assert cur.fetchone()[0] is False
    producer.rollback()
    producer.close(); owner.close()


def test_production_gate_blocks_real_crosstrade_dispatch_and_keeps_sent_open(pg_runtime):
    """Compose the production gate and trader against disposable PostgreSQL."""
    sys.path.insert(0, str(ROOT / "engine"))
    from src.crosstrade.trading import CrossTradeTrader
    from src.live.maintenance_admission import AUTHORITATIVE_PRODUCER, EntryAdmissionGate

    owner = conn(pg_runtime, "ralph_nt_maintenance_owner", "owner")
    with owner.cursor() as cur:
        cur.execute("SELECT nt_register_producer('nt-windows', %s, 'ralph_nt_entry_producer')",
                    (AUTHORITATIVE_PRODUCER,))
    owner.commit()
    owner.close()

    def producer_connection():
        return conn(pg_runtime, "ralph_nt_entry_producer", "producer")

    class Client:
        auth = type("Auth", (), {"secret_key": "test-secret"})()
        def __init__(self):
            self.webhooks = []
        async def send_webhook(self, signal):
            self.webhooks.append(signal)
            return {"accepted": True}

    client = Client()
    trader = CrossTradeTrader(client, EntryAdmissionGate(producer_connection))
    sent = asyncio.run(trader.place_bracket("acct", "NQ.v.0", "Buy", 1))
    assert sent.status == "Sent"
    assert len(client.webhooks) == 1

    admin = conn(pg_runtime, "postgres", "postgres")
    with admin.cursor() as cur:
        cur.execute("SELECT state FROM nt_entry_admissions ORDER BY admitted_at DESC LIMIT 1")
        assert cur.fetchone()[0] == "open", "HTTP acceptance must not drain admission"
        cur.execute("SELECT nt_request_maintenance_hold('nt-windows', 'integration-test')")
        hold_id = cur.fetchone()[0]
        cur.execute("SELECT nt_activate_after_drain('nt-windows', %s)", (hold_id,))
        assert cur.fetchone()[0] is False
    admin.commit()

    from src.live.maintenance_admission import MaintenanceAdmissionDenied
    with pytest.raises(MaintenanceAdmissionDenied):
        asyncio.run(trader.place_bracket("acct", "NQ.v.0", "Buy", 1))
    assert len(client.webhooks) == 1
    admin.close()


def test_unknown_stays_open_and_blocks_drain_without_timeout_release(pg_runtime):
    from nt_maintenance_admission import finish_entry_admission

    producer = conn(pg_runtime, "ralph_nt_entry_producer", "producer")
    owner = conn(pg_runtime, "ralph_nt_maintenance_owner", "owner")
    reconciler = conn(pg_runtime, "ralph_nt_evidence_reconciler", "reconciler")
    admin = conn(pg_runtime, "postgres", "postgres")
    admin.autocommit = True
    with owner.cursor() as cur:
        cur.execute("SELECT nt_register_producer('nt-unknown','producer-a','ralph_nt_entry_producer')")
    owner.commit()
    with producer.cursor() as cur:
        cur.execute("SELECT nt_acquire_entry_admission('nt-unknown','producer-a','dispatch-unknown')")
        assert cur.fetchone()[0] is True
    producer.commit()
    with owner.cursor() as cur:
        cur.execute("SELECT nt_request_maintenance_hold('nt-unknown','operator')")
        hold_id = cur.fetchone()[0]
        cur.execute("SELECT nt_activate_after_drain('nt-unknown', %s)", (hold_id,))
        assert cur.fetchone()[0] is False
    owner.commit()
    assert finish_entry_admission(producer, "nt-unknown", "producer-a", "dispatch-unknown", "timeout") is False
    producer.commit()
    with admin.cursor() as cur:
        cur.execute("SELECT state FROM nt_entry_admissions WHERE dispatch_id='dispatch-unknown'")
        assert cur.fetchone()[0] == "open"
    with admin.cursor() as cur:
        cur.execute("SELECT state FROM nt_maintenance_holds WHERE hold_id=%s", (hold_id,))
        assert cur.fetchone()[0] == "requested"
    with reconciler.cursor() as cur:
        cur.execute("SELECT nt_reconcile_entry_admission('dispatch-unknown','confirmed','evidence-1')")
        assert cur.fetchone()[0] is True
    reconciler.commit()
    with owner.cursor() as cur:
        cur.execute("SELECT nt_activate_after_drain('nt-unknown', %s)", (hold_id,))
        assert cur.fetchone()[0] is True
    owner.commit()
    producer.close(); owner.close(); reconciler.close(); admin.close()


def test_roles_and_release_readiness_are_separate(pg_runtime):
    producer = conn(pg_runtime, "ralph_nt_entry_producer", "producer")
    owner = conn(pg_runtime, "ralph_nt_maintenance_owner", "owner")
    reconciler = conn(pg_runtime, "ralph_nt_evidence_reconciler", "reconciler")
    with owner.cursor() as cur:
        cur.execute("SELECT nt_request_maintenance_hold('nt-release','operator')")
        hold_id = cur.fetchone()[0]
        cur.execute("SELECT nt_activate_after_drain('nt-release', %s)", (hold_id,))
        assert cur.fetchone()[0] is True
    owner.commit()
    with pytest.raises(psycopg2.errors.InsufficientPrivilege):
        with producer.cursor() as cur:
            cur.execute("SELECT nt_explicit_release('nt-release', %s, 'proof')", (hold_id,))
    producer.rollback()
    with pytest.raises(psycopg2.errors.InsufficientPrivilege):
        with owner.cursor() as cur:
            cur.execute("SELECT nt_record_release_readiness('nt-release', %s, 'proof', clock_timestamp())", (hold_id,))
    owner.rollback()
    with reconciler.cursor() as cur:
        cur.execute("SELECT nt_record_release_readiness('nt-release', %s, 'proof', clock_timestamp())", (hold_id,))
        assert cur.fetchone()[0] is True
    reconciler.commit()
    with owner.cursor() as cur:
        cur.execute("SELECT nt_explicit_release('nt-release', %s, 'proof')", (hold_id,))
        assert cur.fetchone()[0] is True
    owner.commit()
    producer.close(); owner.close(); reconciler.close()


def test_registration_replay_and_readiness_freshness_fail_closed(pg_runtime):
    owner = conn(pg_runtime, "ralph_nt_maintenance_owner", "owner")
    producer = conn(pg_runtime, "ralph_nt_entry_producer", "producer")
    reconciler = conn(pg_runtime, "ralph_nt_evidence_reconciler", "reconciler")
    with owner.cursor() as cur:
        cur.execute("SELECT nt_register_producer('nt-adversarial','producer-a','ralph_nt_entry_producer')")
    owner.commit()
    with producer.cursor() as cur:
        cur.execute("CREATE TEMP TABLE nt_entry_admissions(dispatch_id text)")
        cur.execute("SELECT nt_acquire_entry_admission('nt-adversarial','producer-a','dispatch-replay')")
        assert cur.fetchone()[0] is True
    producer.commit()
    with pytest.raises(psycopg2.errors.InsufficientPrivilege):
        with producer.cursor() as cur:
            cur.execute("SELECT nt_acquire_entry_admission('wrong-host','producer-a','dispatch-other')")
    producer.rollback()
    with pytest.raises(psycopg2.errors.UniqueViolation):
        with producer.cursor() as cur:
            cur.execute("SELECT nt_acquire_entry_admission('nt-adversarial','producer-a','dispatch-replay')")
    producer.rollback()
    with owner.cursor() as cur:
        cur.execute("SELECT nt_request_maintenance_hold('nt-fresh','operator')")
        hold_id = cur.fetchone()[0]
        cur.execute("SELECT nt_activate_after_drain('nt-fresh', %s)", (hold_id,))
        assert cur.fetchone()[0] is True
    owner.commit()
    with pytest.raises(psycopg2.errors.InvalidParameterValue):
        with reconciler.cursor() as cur:
            cur.execute("SELECT nt_record_release_readiness('nt-fresh', %s, 'stale', clock_timestamp() - interval '6 minutes')", (hold_id,))
    reconciler.rollback()
    with pytest.raises(psycopg2.errors.InvalidParameterValue):
        with reconciler.cursor() as cur:
            cur.execute("SELECT nt_record_release_readiness('nt-fresh', %s, 'future', clock_timestamp() + interval '1 hour')", (hold_id,))
    reconciler.rollback()
    owner.close(); producer.close(); reconciler.close()


def test_readiness_expires_at_release(pg_runtime):
    owner = conn(pg_runtime, "ralph_nt_maintenance_owner", "owner")
    reconciler = conn(pg_runtime, "ralph_nt_evidence_reconciler", "reconciler")
    admin = conn(pg_runtime, "postgres", "postgres")
    with owner.cursor() as cur:
        cur.execute("SELECT nt_request_maintenance_hold('nt-expiry','operator')")
        hold_id = cur.fetchone()[0]
        cur.execute("SELECT nt_activate_after_drain('nt-expiry', %s)", (hold_id,))
    owner.commit()
    with reconciler.cursor() as cur:
        cur.execute("SELECT nt_record_release_readiness('nt-expiry', %s, 'proof-expiry', clock_timestamp())", (hold_id,))
        assert cur.fetchone()[0] is True
    reconciler.commit()
    with admin.cursor() as cur:
        cur.execute("UPDATE nt_maintenance_readiness SET recorded_at = clock_timestamp() - interval '11 seconds' WHERE evidence_id='proof-expiry'")
    admin.commit()
    # Reusing an evidence identity cannot refresh its original observation time.
    with reconciler.cursor() as cur:
        cur.execute("SELECT nt_record_release_readiness('nt-expiry', %s, 'proof-expiry', clock_timestamp())", (hold_id,))
        assert cur.fetchone()[0] is False
    reconciler.commit()
    with pytest.raises(psycopg2.errors.InsufficientPrivilege):
        with owner.cursor() as cur:
            cur.execute("SELECT nt_explicit_release('nt-expiry', %s, 'proof-expiry')", (hold_id,))
    owner.rollback()
    owner.close(); reconciler.close(); admin.close()


def test_migration_rejects_preexisting_public_table(pg_runtime):
    admin = conn(pg_runtime, "postgres", "postgres")
    admin.autocommit = True
    dbname = "ralph_nt_preexisting"
    with admin.cursor() as cur:
        cur.execute(f"CREATE DATABASE {dbname}")
    admin.commit()
    target = conn(pg_runtime, "postgres", "postgres", dbname)
    # psycopg2 does not process psql's meta-command; the SQL itself must fail
    # during the explicit preflight before adopting the pre-created table.
    pre = conn(pg_runtime, "postgres", "postgres", dbname)
    with pre.cursor() as cur:
        cur.execute("CREATE TABLE public.nt_maintenance_holds (sentinel integer)")
    pre.commit(); pre.close()
    try:
        with pytest.raises(psycopg2.errors.RaiseException):
            with target.cursor() as cur:
                cur.execute(MIGRATION.read_text().replace("\\set ON_ERROR_STOP on", ""))
        target.rollback()
    finally:
        target.close()
        with admin.cursor() as cur:
            cur.execute(f"DROP DATABASE {dbname}")
        admin.close()


def test_stock_psycopg2_adapter_hold_lifecycle_and_aware_evidence(pg_runtime):
    from datetime import datetime, timedelta, timezone
    from nt_maintenance_admission import (
        request_maintenance_hold, read_hold, activate_after_drain,
        record_release_readiness, explicit_release,
    )
    owner = conn(pg_runtime, 'ralph_nt_maintenance_owner', 'owner')
    reconciler = conn(pg_runtime, 'ralph_nt_evidence_reconciler', 'reconciler')
    try:
        with owner.cursor() as cur:
            cur.execute("SELECT '11111111-1111-1111-1111-111111111111'::uuid")
            assert type(cur.fetchone()[0]) is str  # No register_uuid workaround.
        assert read_hold(owner, 'adapter-roundtrip') is None
        hold_id = request_maintenance_hold(owner, 'adapter-roundtrip', 'operator')
        assert isinstance(hold_id, UUID)
        assert request_maintenance_hold(owner, 'adapter-roundtrip', 'operator') == hold_id
        hold = read_hold(owner, 'adapter-roundtrip')
        assert hold.hold_id == hold_id and hold.state == 'requested'
        assert hold.requested_at.utcoffset() is not None
        assert activate_after_drain(owner, hold.host, hold_id)
        assert read_hold(owner, hold.host).activated_at.utcoffset() is not None
        with pytest.raises(ValueError, match='timezone-aware'):
            record_release_readiness(reconciler, hold.host, hold_id, 'naive', datetime.now())
        when = datetime.now(timezone(timedelta(hours=5)))
        assert record_release_readiness(reconciler, hold.host, hold_id, 'aware', when)
        assert not record_release_readiness(reconciler, hold.host, hold_id, 'aware', when)
        assert explicit_release(owner, hold.host, hold_id, 'aware')
        released = read_hold(owner, hold.host)
        assert released.state == 'released'
        assert released.released_at.utcoffset() is not None
        assert released.release_evidence_id == 'aware'
    finally:
        owner.close(); reconciler.close()


def test_finish_requires_exact_authenticated_registration(pg_runtime):
    from nt_maintenance_admission import register_producer, acquire_entry_admission, finish_entry_admission
    admin = conn(pg_runtime, 'postgres', 'postgres')
    owner = conn(pg_runtime, 'ralph_nt_maintenance_owner', 'owner')
    producers = []
    try:
        with admin.cursor() as cur:
            for role in ('producer_a', 'producer_b', 'producer_unregistered'):
                cur.execute(f"CREATE ROLE {role} LOGIN NOINHERIT PASSWORD 'local-test'")
                cur.execute(f'GRANT ralph_nt_entry_producer TO {role}')
                cur.execute(f'GRANT EXECUTE ON FUNCTION nt_acquire_entry_admission(text,text,text), nt_finish_entry_admission(text,text,text,text) TO {role}')
            cur.execute("CREATE ROLE producer_inherit LOGIN INHERIT PASSWORD 'local-test'")
        admin.commit()
        with pytest.raises(psycopg2.errors.InvalidParameterValue):
            register_producer(owner, 'host-unsafe', 'unsafe', 'producer_inherit')
        for suffix in ('a', 'b'):
            register_producer(owner, f'host-{suffix}', f'id-{suffix}', f'producer_{suffix}')
        producers = [conn(pg_runtime, role, 'local-test') for role in
                     ('producer_a', 'producer_b', 'producer_unregistered')]
        a, b, unregistered = producers
        acquire_entry_admission(a, 'host-a', 'id-a', 'owned-a')
        acquire_entry_admission(b, 'host-b', 'id-b', 'owned-b')
        for caller, host, producer_id in ((a, 'host-b', 'id-b'),
                                          (unregistered, 'host-b', 'id-b'),
                                          (a, 'host-a', 'id-b')):
            with pytest.raises(psycopg2.errors.InsufficientPrivilege):
                finish_entry_admission(caller, host, producer_id, 'owned-b', 'rejected')
        # A legitimate registration cannot resolve a dispatch belonging elsewhere.
        assert not finish_entry_admission(a, 'host-a', 'id-a', 'owned-b', 'rejected')
        for outcome in ('confirmed', 'cancelled', 'exited', 'timeout', None):
            assert not finish_entry_admission(b, 'host-b', 'id-b', 'owned-b', outcome)
        with admin.cursor() as cur:
            cur.execute("SELECT state FROM nt_entry_admissions WHERE dispatch_id='owned-b'")
            assert cur.fetchone()[0] == 'open'
        assert finish_entry_admission(b, 'host-b', 'id-b', 'owned-b', 'rejected')
        assert not finish_entry_admission(b, 'host-b', 'id-b', 'owned-b', 'rejected')
    finally:
        for connection in producers:
            connection.close()
        admin.close(); owner.close()
