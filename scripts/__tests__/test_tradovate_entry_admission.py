"""Actual PostgreSQL provider separation and production adapter/reader composition."""
import asyncio
from datetime import datetime, timezone, timedelta
from pathlib import Path
import sys
import uuid

import psycopg2
from psycopg2.extras import Json
import pytest

from test_nt_maintenance_admission import pg_runtime, conn

ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT/'engine'))
sys.path.insert(0,str(ROOT/'scripts'))
from src.live.maintenance_admission import EntryAdmissionGate, EntryProvider, EntryKind, MaintenanceAdmissionDenied

MIGRATION=ROOT/'scripts/migrate_2026-09-10_tradovate_entry_admission.sql'


@pytest.fixture(scope='module')
def runtime(pg_runtime):
    db=conn(pg_runtime,'postgres','postgres');db.autocommit=True
    with db.cursor() as c: c.execute('CREATE DATABASE tradovate')
    db.close()
    db=conn(pg_runtime,'postgres','postgres','tradovate')
    for name in ['migrate_2026-09-08_nt_maintenance_admission.sql','migrate_2026-09-09_nt_entry_lifecycle_correlation.sql',MIGRATION.name]:
        with db.cursor() as c: c.execute((ROOT/'scripts'/name).read_text().replace('\\set ON_ERROR_STOP on',''))
        db.commit()
    with db.cursor() as c: c.execute("SELECT nt_register_producer('nt-windows','ralph-live-entry','ralph_nt_entry_producer')")
    db.commit();db.close()
    return pg_runtime


def connect(port,role='ralph_nt_evidence_reconciler',password='reconciler'):
    return conn(port,role,password,'tradovate')


def admission(port,kind=EntryKind.SINGLE):
    gate=EntryAdmissionGate(lambda:connect(port,'ralph_nt_entry_producer','producer'))
    a=gate.acquire(provider=EntryProvider.TRADOVATE,account='12',canonical_contract='ESU6',requested_action='Buy',
                   requested_quantity=2,native_account_id=12,native_contract_id=34,entry_kind=kind)
    now=datetime.now(timezone.utc).isoformat()
    payload=dict(command=dict(id=100,orderId=200,clOrdId=a.custom_order_id,commandType='New',timestamp=now),
        order=dict(id=200,accountId=12,contractId=34,action='Buy',ordStatus='Filled',timestamp=now),
        version=dict(id=300,orderId=200,orderQty=2),
        reports=[dict(id=400,commandId=100,orderId=200,accountId=12,contractId=34,action='Buy',ordStatus='Filled',cumQty=2,timestamp=now)])
    # Fixtures are synthetic but preserve native uniqueness across admissions.
    oid=uuid.uuid4().int % 1000000000 + 1
    payload['order']['id']=oid
    for row in (payload['command'],payload['version'],payload['reports'][0]): row['orderId']=oid
    return a,payload


def record(db,a,p):
    with db.cursor() as c:
        c.execute('SELECT nt_record_tradovate_entry_receipt(%s,%s,%s)',(a.dispatch_id,datetime.now(timezone.utc),Json(p)))
        return c.fetchone()[0]


@pytest.mark.parametrize('defect',['account','contract','marker','command','partial','quantity','pending','tie','old','naive','bracket','strategy','empty','unknown_provider'])
def test_database_refuses_unproved_receipt(runtime,defect):
    a,p=admission(runtime,EntryKind.BRACKET if defect=='bracket' else EntryKind.SINGLE)
    if defect=='account': p['order']['accountId']=13
    elif defect=='contract': p['reports'][0]['contractId']=35
    elif defect=='marker': p['command']['clOrdId']='other'
    elif defect=='command': p['reports'][0]['commandId']=101
    elif defect=='partial': p['reports'][0]['cumQty']=1
    elif defect=='quantity': p['version']['orderQty']=1
    elif defect=='pending': p['order']['ordStatus']='PendingCancel'
    elif defect=='tie': p['reports'].append(dict(p['reports'][0]))
    elif defect=='old': p['reports'][0]['timestamp']=(datetime.now(timezone.utc)-timedelta(seconds=60)).isoformat()
    elif defect=='naive': p['command']['timestamp']=datetime.now().isoformat()
    elif defect=='strategy': p['order']['id']=199
    elif defect=='empty': p['reports']=[]
    elif defect=='unknown_provider':
        gate=EntryAdmissionGate(lambda:connect(runtime,'ralph_nt_entry_producer','producer'))
        a=gate.acquire(account='12',canonical_contract='ESU6',requested_action='Buy',requested_quantity=2)
    db=connect(runtime)
    with pytest.raises(psycopg2.Error): record(db,a,p)
    db.rollback()
    with db.cursor() as c:
        c.execute('SELECT state FROM nt_entry_admissions WHERE dispatch_id=%s',(a.dispatch_id,));assert c.fetchone()[0]=='open'
    db.close()


def test_receipt_replay_append_only_and_no_producer_completion(runtime):
    a,p=admission(runtime)
    producer=connect(runtime,'ralph_nt_entry_producer','producer')
    with pytest.raises(psycopg2.Error):
        with producer.cursor() as c: c.execute('SELECT nt_finish_entry_admission(%s,%s,%s,%s)',(a.host,a.producer_id,a.dispatch_id,'rejected'))
    producer.rollback()
    with pytest.raises(psycopg2.Error): record(producer,a,p)
    producer.rollback();producer.close()
    db=connect(runtime)
    rid=record(db,a,p);db.commit()
    assert record(db,a,p)==rid;db.commit();db.close()
    db=connect(runtime,'postgres','postgres')
    with db.cursor() as c:
        c.execute('SELECT state,outcome FROM nt_entry_admissions WHERE dispatch_id=%s',(a.dispatch_id,));assert c.fetchone()==('resolved','confirmed')
    with pytest.raises(psycopg2.Error):
        with db.cursor() as c: c.execute('DELETE FROM nt_tradovate_entry_receipts WHERE receipt_id=%s',(rid,))
    db.rollback();db.close()


def test_ct_receipt_cannot_be_used_for_tradovate(runtime):
    from test_nt_lifecycle_receipts import payload
    a,_=admission(runtime);p=payload(a.custom_order_id)
    p['account']='12';p['events'][0]['account']='12';p['events'][0]['instrument']='ESU6'
    db=connect(runtime)
    with pytest.raises(psycopg2.Error):
        with db.cursor() as c:
            c.execute('SELECT nt_record_entry_lifecycle_receipt(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)',
                (a.dispatch_id,'12',a.custom_order_id,'native-'+a.custom_order_id,'ESU6','Buy',2,'Filled',datetime.now(timezone.utc),Json(p)))
    db.rollback();db.close()


def test_cli_reads_provider_and_exact_dependencies(runtime,monkeypatch,capsys):
    import reconcile_tradovate_entry_admission as cli
    a,p=admission(runtime)
    calls=[]
    class Client:
        async def get_entry_evidence(self,path,**params):
            calls.append((path,params))
            return {'/command/list':[p['command']],'/orderVersion/deps':[p['version']],'/executionReport/deps':p['reports'],'/order/item':p['order']}[path]
        async def close(self): pass
    monkeypatch.setattr(cli,'TradovateClient',Client)
    monkeypatch.setattr(sys,'argv',['reconcile_tradovate_entry_admission.py',a.dispatch_id])
    monkeypatch.setenv('NT_EVIDENCE_RECONCILER_DATABASE_URL',f'postgresql://ralph_nt_evidence_reconciler:reconciler@127.0.0.1:{runtime}/tradovate')
    assert cli.main()==0
    assert calls==[('/command/list',{}),('/orderVersion/deps',{'masterid':p['order']['id']}),('/executionReport/deps',{'masterid':100}),('/order/item',{'id':p['order']['id']})]
    assert 'clOrdId' not in capsys.readouterr().out


def test_actual_dispatch_once_stays_open(runtime):
    from src.tradovate.trading import TradovateTrader
    from unittest.mock import AsyncMock
    from types import SimpleNamespace
    a,p=admission(runtime)
    client=SimpleNamespace(post_entry_once=AsyncMock(return_value={'orderId':200}),post=AsyncMock())
    result=asyncio.run(TradovateTrader(client).place_order(12,34,'Buy','Market',2,symbol='ESU6',attempt_marker=a.custom_order_id))
    assert client.post_entry_once.await_count==1
    db=connect(runtime,'postgres','postgres')
    with db.cursor() as c:
        c.execute('SELECT state FROM nt_entry_admissions WHERE dispatch_id=%s',(a.dispatch_id,));assert c.fetchone()[0]=='open'
    db.close()


def test_migration_rerun_rejected(runtime):
    db=connect(runtime,'postgres','postgres')
    with pytest.raises(psycopg2.Error,match='preexisting provider objects'):
        with db.cursor() as c: c.execute(MIGRATION.read_text().replace('\\set ON_ERROR_STOP on',''))
    db.rollback();db.close()



REQUIRED_NATIVE_FIELDS = (
    ('command','id'), ('command','orderId'), ('command','clOrdId'),
    ('command','commandType'), ('command','timestamp'),
    ('order','id'), ('order','accountId'), ('order','contractId'),
    ('order','action'), ('order','ordStatus'), ('order','timestamp'),
    ('version','id'), ('version','orderId'), ('version','orderQty'),
    ('report','commandId'), ('report','orderId'), ('report','accountId'),
    ('report','contractId'), ('report','action'), ('report','ordStatus'),
    ('report','cumQty'), ('report','timestamp'),
)


@pytest.mark.parametrize('container,key',REQUIRED_NATIVE_FIELDS)
@pytest.mark.parametrize('defect',['missing','json_null'])
def test_real_sql_rejects_each_missing_or_null_required_native_field(runtime,container,key,defect):
    a,p=admission(runtime)
    row=p['reports'][0] if container=='report' else p[container]
    if defect=='missing': del row[key]
    else: row[key]=None
    db=connect(runtime)
    try:
        with pytest.raises(psycopg2.Error): record(db,a,p)
        db.rollback()
        with db.cursor() as c:
            c.execute('SELECT state FROM nt_entry_admissions WHERE dispatch_id=%s',(a.dispatch_id,))
            assert c.fetchone()[0]=='open'
    finally: db.close()


@pytest.mark.parametrize('pair',[
    (('command','id'),('report','commandId')),
    (('order','id'),('command','orderId'),('version','orderId'),('report','orderId')),
    (('order','accountId'),('report','accountId')),
    (('order','contractId'),('report','contractId')),
    (('order','action'),('report','action')),
    (('order','ordStatus'),('report','ordStatus')),
])
@pytest.mark.parametrize('defect',['missing','json_null'])
def test_real_sql_rejects_both_matching_sides_missing_or_null(runtime,pair,defect):
    a,p=admission(runtime)
    for container,key in pair:
        row=p['reports'][0] if container=='report' else p[container]
        if defect=='missing': del row[key]
        else: row[key]=None
    db=connect(runtime)
    try:
        with pytest.raises(psycopg2.Error): record(db,a,p)
        db.rollback()
        with db.cursor() as c:
            c.execute('SELECT state FROM nt_entry_admissions WHERE dispatch_id=%s',(a.dispatch_id,))
            assert c.fetchone()[0]=='open'
    finally: db.close()


def test_postgres_distinct_from_is_null_safe(runtime):
    db=connect(runtime)
    try:
        with db.cursor() as c:
            c.execute("SELECT NULL IS DISTINCT FROM 1, NULL IS DISTINCT FROM NULL, '{}'::jsonb->'absent' IS DISTINCT FROM '12'::jsonb")
            assert c.fetchone()==(True,False,True)
    finally: db.close()

def test_hold_denies_exact_provider_and_open_native_attempt_prevents_drain(runtime):
    # Last test that needs a new admission: a requested hold never expires open.
    a,_=admission(runtime)
    db=connect(runtime,'ralph_nt_maintenance_owner','owner')
    with db.cursor() as c:
        c.execute("SELECT nt_request_maintenance_hold('nt-windows','test-operator')")
        hold=c.fetchone()[0]
    db.commit()
    with pytest.raises(MaintenanceAdmissionDenied): admission(runtime)
    with db.cursor() as c:
        c.execute("SELECT nt_activate_after_drain('nt-windows',%s)",(str(hold),))
        assert c.fetchone()[0] is False
    db.rollback();db.close()
