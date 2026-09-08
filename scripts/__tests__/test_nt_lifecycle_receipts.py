"""Exercise the actual receipt SQL and CLI on disposable PostgreSQL."""
import asyncio
from datetime import datetime, timezone
from pathlib import Path
import sys
import uuid

import psycopg2
from psycopg2.extras import Json
import pytest

from test_nt_maintenance_admission import pg_runtime, conn

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'engine'))
sys.path.insert(0, str(ROOT / 'scripts'))


@pytest.fixture(scope='module')
def lifecycle_runtime(pg_runtime):
    admin = conn(pg_runtime, 'postgres', 'postgres')
    admin.autocommit = True
    with admin.cursor() as cur:
        cur.execute('CREATE DATABASE lifecycle')
    admin.close()
    db = conn(pg_runtime, 'postgres', 'postgres', 'lifecycle')
    for name in ('migrate_2026-09-08_nt_maintenance_admission.sql',
                 'migrate_2026-09-09_nt_entry_lifecycle_correlation.sql'):
        with db.cursor() as cur:
            cur.execute((ROOT / 'scripts' / name).read_text().replace('\\set ON_ERROR_STOP on', ''))
        db.commit()
    with db.cursor() as cur:
        cur.execute("SELECT nt_register_producer('nt-windows','ralph-live-entry','ralph_nt_entry_producer')")
    db.commit(); db.close()
    return pg_runtime


def payload(marker):
    return dict(success=True, account='Sim-1', orderId='native-'+marker,
                originalOrderId=marker, count=1, events=[dict(
                    source='order_update', orderState='Filled', account='Sim-1',
                    orderId='native-'+marker, originalOrderId=marker,
                    instrument='ES 09-26', orderAction='Buy', quantity=2, filled=2,
                    timestamp='2026-09-08T20:00:00Z', epoch=datetime.now(timezone.utc).timestamp()*1000)])


def admission(port):
    from src.live.maintenance_admission import EntryAdmissionGate
    marker = str(uuid.uuid4())
    gate = EntryAdmissionGate(lambda: conn(port, 'ralph_nt_entry_producer', 'producer', 'lifecycle'))
    return marker, gate.acquire(account='Sim-1', canonical_contract='ES 09-26',
        requested_action='Buy', requested_quantity=2, custom_order_id=marker).dispatch_id


def record(db, dispatch, marker, data):
    with db.cursor() as cur:
        cur.execute('SELECT nt_record_entry_lifecycle_receipt(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)',
            (dispatch, 'Sim-1', marker, 'native-'+marker, 'ES 09-26', 'Buy', 2,
             'Filled', datetime.now(timezone.utc), Json(data)))
        return cur.fetchone()[0]


@pytest.mark.parametrize('defect', ['pending', 'partial', 'missing_success', 'old_terminal', 'tie', 'missing_epoch', 'missing_count', 'wrong_marker', 'predates_admission'])
def test_database_rejects_unproved_terminal_claim(lifecycle_runtime, defect):
    marker, dispatch = admission(lifecycle_runtime)
    data = payload(marker)
    event = data['events'][0]
    if defect == 'predates_admission': event['epoch'] -= 60000
    elif defect == 'pending': event['orderState'] = 'CancelPending'
    elif defect == 'partial': event['filled'] = 1
    elif defect == 'missing_success': data.pop('success')
    elif defect in ('old_terminal', 'tie'):
        data['events'].append(dict(event, orderState='Working', epoch=event['epoch']+(1000 if defect == 'old_terminal' else 0)))
        data['count'] = 2
    elif defect == 'missing_epoch': event.pop('epoch')
    elif defect == 'missing_count': data.pop('count')
    elif defect == 'wrong_marker': event['originalOrderId'] = 'wrong'
    db = conn(lifecycle_runtime, 'ralph_nt_evidence_reconciler', 'reconciler', 'lifecycle')
    try:
        with pytest.raises(psycopg2.Error): record(db, dispatch, marker, data)
        db.rollback()
        with db.cursor() as cur:
            cur.execute('SELECT state FROM nt_entry_admissions WHERE dispatch_id=%s', (dispatch,))
            assert cur.fetchone()[0] == 'open'
    finally: db.close()


def test_actual_cli_resolves_from_fixed_reader(lifecycle_runtime, monkeypatch, capsys):
    import reconcile_nt_entry_admission as cli
    marker, dispatch = admission(lifecycle_runtime)
    data = payload(marker)
    class Client:
        def __init__(self, auth): pass
        async def get_order_lifecycle(self, account, order_id, **kwargs):
            assert (account, order_id) == ('Sim-1', marker)
            assert kwargs == dict(include_fills=False, limit=200)
            return data
        async def close(self): pass
    monkeypatch.setattr(cli, 'CrossTradeClient', Client)
    monkeypatch.setattr(cli, 'CrossTradeAuth', lambda: None)
    monkeypatch.setattr(sys, 'argv', ['reconcile_nt_entry_admission.py', dispatch])
    monkeypatch.setenv('NT_EVIDENCE_RECONCILER_DATABASE_URL',
        f'postgresql://ralph_nt_evidence_reconciler:reconciler@127.0.0.1:{lifecycle_runtime}/lifecycle')
    assert cli.main() == 0
    db = conn(lifecycle_runtime, 'postgres', 'postgres', 'lifecycle')
    with db.cursor() as cur:
        cur.execute('SELECT state,outcome,lifecycle_evidence_digest FROM nt_entry_admissions WHERE dispatch_id=%s', (dispatch,))
        state, outcome, digest = cur.fetchone()
        assert (state, outcome) == ('resolved','confirmed')
        assert digest.startswith('sha256:')
        cur.execute('SELECT payload FROM nt_entry_lifecycle_receipts WHERE dispatch_id=%s', (dispatch,))
        assert cur.fetchone()[0] == data
    db.close()


def test_production_gate_blocks_real_crosstrade_dispatch_and_keeps_sent_open(lifecycle_runtime):
    """Compose the production gate and trader against disposable PostgreSQL."""
    sys.path.insert(0, str(ROOT / "engine"))
    from src.crosstrade.trading import CrossTradeTrader
    from src.live.maintenance_admission import AUTHORITATIVE_PRODUCER, EntryAdmissionGate

    owner = conn(lifecycle_runtime, "ralph_nt_maintenance_owner", "owner", "lifecycle")
    with owner.cursor() as cur:
        cur.execute("SELECT nt_register_producer('nt-windows', %s, 'ralph_nt_entry_producer')",
                    (AUTHORITATIVE_PRODUCER,))
    owner.commit()
    owner.close()

    def producer_connection():
        return conn(lifecycle_runtime, "ralph_nt_entry_producer", "producer", "lifecycle")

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

    admin = conn(lifecycle_runtime, "postgres", "postgres", "lifecycle")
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




@pytest.mark.parametrize('unexpected',[
    'CREATE TABLE public.nt_entry_lifecycle_receipts(bogus text)',
    'CREATE INDEX nt_entry_admissions_custom_order_id ON public.nt_entry_admissions(dispatch_id)',
    'ALTER TABLE public.nt_entry_admissions ADD COLUMN account text',
    "CREATE FUNCTION public.nt_record_entry_lifecycle_receipt() RETURNS boolean LANGUAGE sql AS 'SELECT true'",
    "CREATE FUNCTION public.nt_acquire_entry_admission(text,text,text,text) RETURNS boolean LANGUAGE sql AS 'SELECT true'",
])
def test_migration_refuses_preexisting_objects_without_adoption(pg_runtime,unexpected):
    name='lifecycle_guard_'+uuid.uuid4().hex
    bootstrap=conn(pg_runtime,'postgres','postgres');bootstrap.autocommit=True
    with bootstrap.cursor() as cur: cur.execute('CREATE DATABASE '+name)
    db=conn(pg_runtime,'postgres','postgres',name)
    try:
        with db.cursor() as cur:
            cur.execute((ROOT/'scripts/migrate_2026-09-08_nt_maintenance_admission.sql').read_text().replace('\\set ON_ERROR_STOP on',''))
            cur.execute(unexpected)
        db.commit()
        with db.cursor() as cur:
            cur.execute("SELECT count(*) FROM pg_attribute WHERE attrelid='public.nt_entry_admissions'::regclass AND attnum>0 AND NOT attisdropped")
            columns=cur.fetchone()[0]
        db.commit()
        with pytest.raises(psycopg2.errors.RaiseException,match='refusing adoption'):
            with db.cursor() as cur:
                cur.execute((ROOT/'scripts/migrate_2026-09-09_nt_entry_lifecycle_correlation.sql').read_text().replace('\\set ON_ERROR_STOP on',''))
        db.rollback()
        with db.cursor() as cur:
            cur.execute("SELECT count(*) FROM pg_attribute WHERE attrelid='public.nt_entry_admissions'::regclass AND attnum>0 AND NOT attisdropped")
            assert cur.fetchone()[0]==columns
            cur.execute("SELECT to_regprocedure('public.nt_acquire_entry_admission(text,text,text,text,text,text,integer,text)')")
            assert cur.fetchone()[0] is None
    finally:
        db.close()
        with bootstrap.cursor() as cur: cur.execute('DROP DATABASE '+name+' WITH (FORCE)')
        bootstrap.close()


def test_successful_lifecycle_migration_is_not_rerunnable(lifecycle_runtime):
    db=conn(lifecycle_runtime,'postgres','postgres','lifecycle')
    query="SELECT pg_get_functiondef('public.nt_record_entry_lifecycle_receipt(text,text,text,text,text,text,integer,text,timestamptz,jsonb)'::regprocedure)"
    try:
        with db.cursor() as cur: cur.execute(query);before=cur.fetchone()[0]
        db.commit()
        with pytest.raises(psycopg2.errors.RaiseException,match='refusing adoption'):
            with db.cursor() as cur:
                cur.execute((ROOT/'scripts/migrate_2026-09-09_nt_entry_lifecycle_correlation.sql').read_text().replace('\\set ON_ERROR_STOP on',''))
        db.rollback()
        with db.cursor() as cur: cur.execute(query);assert cur.fetchone()[0]==before
    finally: db.close()
def test_lifecycle_migration_refuses_open_legacy_admission(pg_runtime):
    """Forward migration must stop before producers can run against unbound rows."""
    admin = conn(pg_runtime, 'postgres', 'postgres')
    dbname = 'legacy_guard'
    try:
        admin.autocommit = True
        with admin.cursor() as cur:
            cur.execute(f'CREATE DATABASE {dbname}')
        db = conn(pg_runtime, 'postgres', 'postgres', dbname)
        try:
            with db.cursor() as cur:
                cur.execute((ROOT / 'scripts' / 'migrate_2026-09-08_nt_maintenance_admission.sql').read_text()
                            .replace('\\set ON_ERROR_STOP on', ''))
                cur.execute(
                    "INSERT INTO nt_entry_admissions(dispatch_id, host, producer_id) "
                    "VALUES ('legacy-dispatch', 'nt-legacy', 'old-producer')"
                )
            db.commit()
            with pytest.raises(psycopg2.Error, match='open legacy NT admissions'):
                with db.cursor() as cur:
                    cur.execute((ROOT / 'scripts' / 'migrate_2026-09-09_nt_entry_lifecycle_correlation.sql').read_text()
                                .replace('\\set ON_ERROR_STOP on', ''))
            db.rollback()
            with db.cursor() as cur:
                cur.execute("SELECT state FROM nt_entry_admissions WHERE dispatch_id='legacy-dispatch'")
                assert cur.fetchone()[0] == 'open'
        finally:
            db.close()
    finally:
        with admin.cursor() as cur:
            cur.execute(f'DROP DATABASE IF EXISTS {dbname}')
        admin.close()
