"""Actual isolated PostgreSQL bridge tests. Infrastructure failure is a failure."""
from datetime import datetime,timedelta,timezone
import hashlib
import hmac
import os
from pathlib import Path
import subprocess
import sys
import time
import uuid

import psycopg2
from psycopg2.extras import Json
import pytest

ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT/'scripts'))
from maintenance_containment_proof import canonical_bytes,publish
from test_postgres_runtime_binding import _docker


@pytest.fixture(scope='module')
def bridge_pg():
    name='ralph-hold-bridge-'+str(os.getpid())+'-'+uuid.uuid4().hex[:8]
    _docker('run','--rm','-d','--name',name,'-p','127.0.0.1::5432','-e','POSTGRES_PASSWORD=postgres','postgres:16-alpine')
    try:
        for _ in range(120):
            if subprocess.run(['docker','exec',name,'pg_isready','-U','postgres'],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL).returncode==0:
                break
            time.sleep(.2)
        else: pytest.fail('PostgreSQL startup failed')
        port=int(_docker('port',name,'5432/tcp').stdout.rsplit(':',1)[1])
        for _ in range(30):
            try:
                _docker('exec',name,'psql','-X','-U','postgres','-v','ON_ERROR_STOP=1','-c',"CREATE DATABASE ralph")
                break
            except RuntimeError: time.sleep(.2)
        else: pytest.fail('PostgreSQL SQL startup failed')
        def sql(value):
            return _docker('exec','-i',name,'psql','-X','-U','postgres','-d','ralph','-v','ON_ERROR_STOP=1',input_text=value)
        sql("CREATE ROLE ralph LOGIN; CREATE ROLE ralph_production_capability NOLOGIN NOINHERIT; CREATE ROLE ralph_production_executor NOLOGIN NOINHERIT;")
        _docker('exec','-i',name,'psql','-X','-U','postgres','-d','ralph','-v','ON_ERROR_STOP=1','-v','expected_database=ralph','-v','capability_owner_role=postgres','-v','runtime_role=ralph',input_text=(ROOT/'scripts/migrate_2026-09-04_1700_production_operation_capabilities.sql').read_text())
        for migration in ('migrate_2026-09-08_terminate_fallback.sql','migrate_2026-09-08_attended_launch.sql','migrate_2026-09-08_nt_maintenance_admission.sql','migrate_2026-09-09_nt_entry_lifecycle_correlation.sql'):
            sql((ROOT/'scripts'/migration).read_text())
        incident=(ROOT/'scripts/migrate_2026-08-13_incident_observer.sql').read_text()
        sql(incident[incident.index('CREATE TABLE IF NOT EXISTS incidents ('):incident.index('CREATE INDEX IF NOT EXISTS incidents_open_sla_idx')])
        sql((ROOT/'scripts/migrate_2026-09-08_maintenance_capability_bridge.sql').read_text())
        sql("ALTER ROLE ralph_nt_containment_verifier LOGIN PASSWORD 'verifier'; ALTER ROLE ralph_nt_evidence_reconciler LOGIN PASSWORD 'reconciler'; CREATE ROLE bridge_entry LOGIN NOINHERIT PASSWORD 'entry';")
        yield port
    finally:
        _docker('rm','-f',name)  # Exact owned container only.


@pytest.fixture
def case(bridge_pg):
    database='bridge_'+uuid.uuid4().hex
    connect=lambda role='postgres',password='postgres',db=database:psycopg2.connect(host='127.0.0.1',port=bridge_pg,dbname=db,user=role,password=password)
    bootstrap=connect(db='postgres');bootstrap.autocommit=True
    with bootstrap.cursor() as cur: cur.execute('CREATE DATABASE '+database+' TEMPLATE ralph')
    admin=connect();admin.autocommit=True
    verifier=connect('ralph_nt_containment_verifier','verifier');verifier.autocommit=True
    def query(sql,params=(),connection=admin):
        with connection.cursor() as cur:
            cur.execute(sql,params)
            return cur.fetchone()[0] if cur.description else None
    incident=str(uuid.uuid4());hold=str(uuid.uuid4());inventory=str(uuid.uuid4())
    query("INSERT INTO incidents(incident_id,fingerprint,alert_type,classification,hypothetical_route,sla_due_at,first_observed_at,last_observed_at) VALUES(%s,%s,'ninjatrader_unhealthy','actionable','review_operator',now(),now(),now())",(incident,incident))
    query("INSERT INTO nt_entry_producers VALUES('nt-windows','ralph-live-entry','bridge_entry','postgres',clock_timestamp())")
    query("INSERT INTO nt_maintenance_holds(hold_id,host,state,requested_by,activated_at) VALUES(%s,'nt-windows','active','attended-owner',clock_timestamp())",(hold,))
    producers=query('SELECT production_maintenance_current_producers()')
    producer_digest=query("SELECT encode(production_capability_crypto_digest(convert_to(production_maintenance_current_producers()::text,'UTF8')),'hex')")
    query("INSERT INTO production_maintenance_inventory VALUES(%s,'nt-windows',%s,%s,%s,%s,%s,'independent-verifier',%s,clock_timestamp())",(inventory,Json(producers),'a'*40,'b'*64,'c'*64,'d'*64,b'k'*32))
    now=datetime.now(timezone.utc)
    proof=dict(proof_id=str(uuid.uuid4()),inventory_id=inventory,incident_id=incident,owner_id='attended-owner',host='nt-windows',hold_id=hold,generation='1',verifier_id='independent-verifier',observed_at=now.isoformat(),expires_at=(now+timedelta(seconds=120)).isoformat(),deployed_commit='a'*40,deployed_tree_sha256='b'*64,inventory_manifest_sha256='c'*64,external_boundary_sha256='d'*64,runtime_host='ralph-live',runtime_boot_id=str(uuid.uuid4()),runtime_pid='123',runtime_started_at=(now-timedelta(seconds=10)).isoformat(),runtime_producer_id='ralph-live-entry',runtime_db_role='bridge_entry',producer_set_sha256=producer_digest,external_boundary_kind='native_entry_disabled_and_external_senders_denied')
    def send(value=None):
        value=proof if value is None else value
        return publish(verifier,value,hmac.new(b'k'*32,canonical_bytes(value),hashlib.sha256).digest())
    def read(owner='attended-owner'):
        return query('SELECT production_capability_verify_maintenance_hold(%s,%s)',(incident,owner))
    yield dict(query=query,proof=proof,send=send,read=read,admin=admin,verifier=verifier)
    verifier.close();admin.close()
    with bootstrap.cursor() as cur: cur.execute('DROP DATABASE '+database+' WITH (FORCE)')
    bootstrap.close()


def test_real_publisher_requires_proof_and_preserves_original_timestamp(case):
    assert case['read']() is None
    assert case['send']()
    result=case['read']()
    assert result['hold_id']==case['proof']['hold_id'] and result['generation']==1
    assert result['producer_count']==1 and result['release_policy']=='reconcile_only'
    assert datetime.fromisoformat(result['proof_observed_at'])==datetime.fromisoformat(case['proof']['observed_at'])
    assert not case['send']()  # Replay does not refresh or replace the binding.
    assert case['read']('wrong-owner') is None


@pytest.mark.parametrize('mutation',[
 "UPDATE nt_entry_producers SET registered_at=clock_timestamp()",
 "INSERT INTO nt_entry_producers VALUES('nt-windows','unreviewed','ralph_nt_entry_producer','postgres',clock_timestamp())",
 "INSERT INTO nt_entry_admissions(dispatch_id,host,producer_id) VALUES('unknown','nt-windows','ralph-live-entry')",
 "UPDATE nt_maintenance_holds SET state='released',released_at=clock_timestamp(),release_evidence_id='test-only'",
 "UPDATE incidents SET lifecycle_state='resolved'",
 "INSERT INTO production_maintenance_inventory_revocations SELECT inventory_id,clock_timestamp() FROM production_maintenance_inventory",
])
def test_live_fences_refuse_changed_state(case,mutation):
    assert case['send']()
    case['query'](mutation)
    assert case['read']() is None


@pytest.mark.parametrize('field,value',[
 ('owner_id','other-owner'),('deployed_commit','e'*40),('runtime_db_role','ralph_nt_entry_producer'),
 ('producer_set_sha256','f'*64),('inventory_manifest_sha256','f'*64),('external_boundary_sha256','f'*64),
])
def test_signed_mismatching_proof_refused(case,field,value):
    assert not case['send'](dict(case['proof'],**{field:value}))
    assert case['read']() is None


def test_wrong_signature_role_and_direct_table_writes_refused(case):
    assert not publish(case['verifier'],case['proof'],b'x'*32)
    with pytest.raises(ValueError,match='isolated'): publish(case['admin'],case['proof'],b'x'*32)
    with pytest.raises(psycopg2.errors.InsufficientPrivilege):
        case['query']('SELECT * FROM production_maintenance_inventory',connection=case['verifier'])
    with pytest.raises(psycopg2.errors.InsufficientPrivilege):
        case['query']('UPDATE production_maintenance_bindings SET generation=2',connection=case['verifier'])
    assert case['send']()
    with pytest.raises(psycopg2.Error): case['query']('UPDATE production_maintenance_bindings SET generation=2')


def test_stale_proof_and_open_admission_refuse_publication(case):
    stale=dict(case['proof'],observed_at=(datetime.now(timezone.utc)-timedelta(seconds=6)).isoformat(),expires_at=(datetime.now(timezone.utc)+timedelta(seconds=110)).isoformat())
    assert not case['send'](stale)
    case['query']("INSERT INTO nt_entry_admissions(dispatch_id,host,producer_id) VALUES('unknown','nt-windows','ralph-live-entry')")
    assert not case['send']()


def test_closed_proof_schema_rejects_boolean_claims(case):
    with pytest.raises(ValueError): canonical_bytes(dict(case['proof'],complete=True))
    with pytest.raises(ValueError): canonical_bytes(dict(case['proof'],external_boundary_kind='assumed'))


def test_fresh_rebinding_advances_generation_without_retimestamping(case):
    assert case['send']()
    fresh=dict(case['proof'],proof_id=str(uuid.uuid4()),generation='2')
    assert case['send'](fresh)
    assert case['read']()['generation']==2
    assert case['query']('SELECT count(*) FROM production_maintenance_bindings')==2
    assert not case['send'](dict(fresh,proof_id=str(uuid.uuid4()),generation='1'))


def test_expired_attestation_does_not_release_hold(case):
    proof=dict(case['proof'],expires_at=(datetime.now(timezone.utc)+timedelta(seconds=.3)).isoformat())
    assert case['send'](proof)
    time.sleep(.4)
    assert case['read']() is None
    assert case['query']('SELECT state FROM nt_maintenance_holds')=='active'


def test_verification_serializes_legacy_producer_registration(case):
    assert case['send']()
    other=psycopg2.connect(case['admin'].dsn,password='postgres');other.autocommit=True
    case['admin'].autocommit=False
    try:
        assert case['read']()
        with other.cursor() as cursor:
            cursor.execute("SET lock_timeout='100ms'")
            with pytest.raises(psycopg2.errors.LockNotAvailable):
                cursor.execute('UPDATE nt_entry_producers SET registered_at=clock_timestamp()')
        case['admin'].commit()
        with other.cursor() as cursor:
            cursor.execute('UPDATE nt_entry_producers SET registered_at=clock_timestamp()')
        assert case['read']() is None
    finally:
        case['admin'].rollback();case['admin'].autocommit=True;other.close()


def test_coordinator_and_outage_guard_use_real_bridge(case):
    from types import SimpleNamespace
    from ninjatrader_recovery_coordinator import Registry,NotReady
    registry=SimpleNamespace(issuer=case['admin'],config={'owner_id':'attended-owner'})
    with pytest.raises(NotReady): Registry.hold(registry,case['proof']['incident_id'])
    assert case['send']()
    hold=Registry.hold(registry,case['proof']['incident_id'])
    assert hold['proof_id']==case['proof']['proof_id']
    payload={key:case['proof'][key] for key in ('incident_id','owner_id','hold_id','generation')}
    assert case['query']('SELECT production_capability_outage_hold_matches(%s)',(Json(payload),))
    payload['generation']='2'
    assert not case['query']('SELECT production_capability_outage_hold_matches(%s)',(Json(payload),))


def test_only_bound_lifecycle_receipt_allows_drain_and_bridge(case):
    from test_nt_lifecycle_receipts import payload
    marker=str(uuid.uuid4());dispatch=str(uuid.uuid4())
    case['query']("UPDATE nt_maintenance_holds SET state='requested',activated_at=NULL")
    case['query']("INSERT INTO nt_entry_admissions(dispatch_id,host,producer_id,account,canonical_contract,requested_action,requested_quantity,custom_order_id) VALUES(%s,'nt-windows','ralph-live-entry','Sim-1','ES 09-26','Buy',2,%s)",(dispatch,marker))
    assert not case['query']("SELECT nt_activate_after_drain('nt-windows',%s)",(case['proof']['hold_id'],))
    assert not case['send']()
    reconciler=psycopg2.connect(case['admin'].dsn,user='ralph_nt_evidence_reconciler',password='reconciler');reconciler.autocommit=True
    try:
        with pytest.raises(psycopg2.errors.InsufficientPrivilege):
            case['query']("SELECT nt_reconcile_entry_admission(%s,'confirmed','invented')",(dispatch,),connection=reconciler)
        data=payload(marker)
        params=(dispatch,'Sim-1',marker,'native-'+marker,'ES 09-26','Buy',2,'Filled',datetime.now(timezone.utc),Json(data))
        receipt=case['query']('SELECT nt_record_entry_lifecycle_receipt(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)',params,connection=reconciler)
        assert receipt
    finally: reconciler.close()
    assert case['query']("SELECT nt_activate_after_drain('nt-windows',%s)",(case['proof']['hold_id'],))
    assert case['send']()
    assert case['read']()['entry_state']=='blocked'
