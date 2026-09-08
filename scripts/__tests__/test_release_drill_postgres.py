"""Real guarded SQL release/rollback in an isolated disposable PostgreSQL 16."""
import json
import os
import re
import subprocess
import time
import uuid
from datetime import datetime,timezone
from pathlib import Path
import psycopg2
from psycopg2.extras import Json,RealDictCursor
import pytest
from test_evidence_velocity_release_drill import d
ROOT=Path(__file__).resolve().parents[2]

@pytest.fixture(scope='module')
def db():
    container='ft1099_release_'+uuid.uuid4().hex[:8]
    def docker(*args,**kw):return subprocess.run(['docker',*args],check=True,capture_output=True,text=True,**kw).stdout
    docker('run','-d','--name',container,'-p','127.0.0.1::5432','-e','POSTGRES_PASSWORD=fixture','postgres:16')
    conn=None
    try:
        port=int(docker('port',container,'5432/tcp').strip().rsplit(':',1)[1]);assert port!=5432
        for _ in range(60):
            try:conn=psycopg2.connect(host='127.0.0.1',port=port,user='postgres',password='fixture',dbname='postgres',cursor_factory=RealDictCursor);break
            except psycopg2.OperationalError:time.sleep(.5)
        assert conn
        conn.autocommit=True
        with conn.cursor() as c:c.execute('CREATE DATABASE ft1099_release')
        conn.close();conn=psycopg2.connect(host='127.0.0.1',port=port,user='postgres',password='fixture',dbname='ft1099_release',cursor_factory=RealDictCursor)
        with conn,conn.cursor() as c:
            c.execute("CREATE ROLE ralph LOGIN PASSWORD 'fixture'; CREATE ROLE fixture_reader; CREATE ROLE fixture_writer")
            fixture=re.search(r"p >/dev/null <<'SQL'\n(.*?)\nSQL",(ROOT/'scripts/__tests__/migrate_evidence_velocity_allocator.test.sh').read_text(),re.S).group(1)
            c.execute(fixture)
            c.execute("DELETE FROM forward_test_bench WHERE sim_account_id=40; ALTER TABLE sim_accounts ADD COLUMN environment text DEFAULT 'sim'; ALTER TABLE sim_accounts ADD COLUMN is_active boolean DEFAULT true; ALTER TABLE sim_accounts ADD COLUMN broker_account_name text; UPDATE sim_accounts SET name='SimRalph-'||id")
            c.execute('SELECT (pg_control_system()).system_identifier::text id');cluster=c.fetchone()['id']
        def migrate(name,extra=()):
            docker('exec','-i',container,'psql','-X','-U','postgres','-d','ft1099_release','-v','ON_ERROR_STOP=1',*extra,input=(ROOT/'scripts'/name).read_text())
        migrate('migrate_2026-07-15_evidence_velocity_allocator.sql')
        pins=['-v','campaign_expected_database=ft1099_release','-v','campaign_expected_port=unix-socket','-v','campaign_expected_cluster_id='+cluster,'-v','campaign_expected_owner=postgres','-v','campaign_reverse_check_producer_role=fixture_writer']
        migrate('migrate_2026-07-18_campaign_reverse_check_results.sql',pins)
        migrate('migrate_2026-07-27_campaign_activation_controls.sql')
        migrate('migrate_2026-08-05_campaign_activation_drills.sql',pins)
        migrate('migrate_2026-09-08_release_drill_receipts.sql',['-v','expected_cluster='+cluster,'-v','expected_database=ft1099_release','-v','reader_role=fixture_reader'])
        migrate('migrate_2026-09-08_release_drill_recovery.sql',['-v','expected_cluster='+cluster,'-v','expected_database=ft1099_release'])
        now=datetime.now(timezone.utc);action={'key':'release_certified:1','disposition':'release_certified','classification':'certified','live_strategy_id':1,'winner_id':'00000000-0000-0000-0000-000000000001','fingerprint':'fp1','reason':'certified','projected_days':0}
        body={'schema_version':'evidence-velocity-plan/v2','input_as_of':now.isoformat(),'freshness':{'fresh':True,'blockers':[]},'max_changes':1,'target_allocations':[],'actions':[action], 'summary':{'keep':0,'repair':0,'replace_candidate':0,'release_certified':1,'blocked':0}}
        with conn,conn.cursor() as c:
            c.execute("INSERT INTO evidence_velocity_plans(plan_hash,mode,input_as_of,body) VALUES('source','observe',%s,%s) RETURNING id",(now,Json(body)));source=c.fetchone()['id']
            c.execute('INSERT INTO evidence_velocity_actions(plan_id,action_key,disposition,live_strategy_id,winner_id,fingerprint,payload) VALUES(%s,%s,%s,%s,%s,%s,%s)',(source,action['key'],action['disposition'],1,action['winner_id'],'fp1',Json(action)))
            c.execute("INSERT INTO evidence_velocity_campaign_reverse_check_results(receipt_hash,run_at,status,checks,payload,producer_version) VALUES('fixture',%s,'degraded',%s,'{}','fixture')",(now,Json([{'id':i,'blocking':True,'ok':i!=d.CAPACITY_CHECK} for i in d.CHECKS])))
        yield conn,source,port
    finally:
        if conn:conn.close()
        docker('rm','-f',container)


def test_real_release_rollback_and_owner_evidence(db):
    conn,source,port=db
    with conn,conn.cursor() as c:
        proof=d.apply(c,source,1,'source','fixture-operator',str(uuid.uuid4()))
    # These assertions are after COMMIT, from an independent connection.
    observer=psycopg2.connect(host='127.0.0.1',port=port,user='postgres',password='fixture',dbname='ft1099_release',cursor_factory=RealDictCursor)
    try:
        with observer,observer.cursor() as c:
            assert d.query(c,'SELECT is_enabled FROM live_strategies WHERE id=1')['is_enabled'] is False
            assert d.query(c,"SELECT enabled FROM campaign_activation_modes WHERE stage=3")['enabled'] is False
            assert d.query(c,'SELECT paused FROM campaign_activation_controller_state')['paused'] is False
            assert d.query(c,'SELECT count(*) n FROM evidence_velocity_daily_plans WHERE id=%s',(proof['plan_id'],))['n']==1
            with pytest.raises(psycopg2.Error):c.execute('INSERT INTO evidence_velocity_release_drill_receipts VALUES(%s,now(),%s)',(proof['plan_id'],Json(proof)))
        restored=d.rollback(conn,proof['plan_id'],proof['action_key'])
        assert restored['inventory']==proof['baseline_inventory']
        proof.update(restored=restored,executor_removed=['strategy_change_detected: added=none removed=[1]','strategies_reloaded: total=8'],executor_restored=['strategy_change_detected: added=[1] removed=none','strategies_reloaded: total=9'],broker_after_release={'account':'SimRalph-1','positions':0,'working_orders':0},broker_restored={'account':'SimRalph-1','positions':0,'working_orders':0})
        malformed={**proof,'executor_removed':[None,None],'executor_restored':[None,None]}
        with pytest.raises(psycopg2.Error):
            with conn,conn.cursor() as c:c.execute('INSERT INTO evidence_velocity_release_drill_receipts(plan_id,evidence) VALUES(%s,%s)',(proof['plan_id'],Json(malformed)))
        with conn,conn.cursor() as c:c.execute('INSERT INTO evidence_velocity_release_drill_receipts(plan_id,evidence) VALUES(%s,%s)',(proof['plan_id'],Json(proof)))
        with observer,observer.cursor() as c:
            assert d.query(c,'SELECT count(*) n FROM evidence_velocity_daily_plans WHERE id=%s',(proof['plan_id'],))['n']==0
            assert d.query(c,'SELECT count(*) n FROM evidence_velocity_plans WHERE id=%s',(proof['plan_id'],))['n']==1
            assert d.query(c,"SELECT has_table_privilege('ralph','evidence_velocity_release_drill_receipts','INSERT') p")['p'] is False
            assert d.query(c,"SELECT has_table_privilege('fixture_reader','evidence_velocity_daily_plans','SELECT') p")['p'] is True
            with pytest.raises(psycopg2.Error):c.execute('DELETE FROM evidence_velocity_release_drill_receipts')
    finally:observer.close()


def test_atomic_release_restore_never_exposes_disabled_seat(db):
    conn,source,port=db
    observer=psycopg2.connect(host='127.0.0.1',port=port,user='postgres',password='fixture',dbname='ft1099_release',cursor_factory=RealDictCursor)
    try:
        with conn,conn.cursor() as c:
            proof=d.apply(c,source,1,'source','fixture-atomic',str(uuid.uuid4()))
            assert d.query(c,'SELECT is_enabled FROM live_strategies WHERE id=1')['is_enabled'] is False
            with observer,observer.cursor() as oc:
                assert d.query(oc,'SELECT is_enabled FROM live_strategies WHERE id=1')['is_enabled'] is True
                assert d.query(oc,'SELECT enabled FROM campaign_activation_modes WHERE stage=3')['enabled'] is False
            proof['restored']=d.rollback_in_transaction(c,proof['plan_id'],proof['action_key'])
        pending=[{'id':'fixture-pending','instrument':'MGC fixture','state':'CancelPending','quantity':1,'filled':0}]
        broker={'account':'SimRalph-1','positions':0,'working_orders':1,'pending':pending}
        proof.update(scope='transactional-release-restore',broker_before=broker,broker_restored=broker,
            executor_observation='no committed configuration transition',exposed_inventory_delta=0)
        with observer,observer.cursor() as oc:
            assert d.query(oc,'SELECT is_enabled FROM live_strategies WHERE id=1')['is_enabled'] is True
            assert d.query(oc,'SELECT applied_at=rolled_back_at same_tx FROM evidence_velocity_applied_actions WHERE plan_id=%s',(proof['plan_id'],))['same_tx'] is True
        for delta in [
            {'exposed_inventory_delta':1},
            {'broker_restored':{**broker,'pending':[]}},
            {'broker_before':{**broker,'account':'wrong-account'}},
            {'broker_restored':{**broker,'working_orders':0}},
            {'broker_before':{**broker,'positions':None}},
        ]:
            with pytest.raises(psycopg2.Error):
                with conn,conn.cursor() as c:
                    c.execute('INSERT INTO evidence_velocity_release_drill_receipts(plan_id,evidence) VALUES(%s,%s)',(proof['plan_id'],Json({**proof,**delta})))
        with conn,conn.cursor() as c:
            c.execute('INSERT INTO evidence_velocity_release_drill_receipts(plan_id,evidence) VALUES(%s,%s)',(proof['plan_id'],Json(proof)))
            assert d.query(c,'SELECT count(*) n FROM evidence_velocity_daily_plans WHERE id=%s',(proof['plan_id'],))['n']==0
    finally:observer.close()


def test_late_restoration_receipt_is_not_a_canary_pass(db):
    conn,source,_=db
    with conn,conn.cursor() as c:proof=d.apply(c,source,1,'source','fixture-late',str(uuid.uuid4()))
    d.rollback(conn,proof['plan_id'],proof['action_key'])
    with conn,conn.cursor() as c:proof=d.recovery_proof(c,proof['plan_id'])
    proof.pop('restored_since')
    proof.update(executor_restored=['strategy_change_detected: added=[1] removed=none','strategies_reloaded: total=9'],broker_restored={'account':'SimRalph-1','positions':0,'working_orders':0})
    for delta in [{'outcome':'passed'},{'executor_restored':[None,None]},{'broker_restored':{'account':'wrong','positions':0,'working_orders':0}}]:
        with pytest.raises(psycopg2.Error):
            with conn,conn.cursor() as c:c.execute('INSERT INTO evidence_velocity_release_drill_receipts(plan_id,evidence) VALUES(%s,%s)',(proof['plan_id'],Json({**proof,**delta})))
    with conn,conn.cursor() as c:
        c.execute('INSERT INTO evidence_velocity_release_drill_receipts(plan_id,evidence) VALUES(%s,%s)',(proof['plan_id'],Json(proof)))
        assert d.query(c,'SELECT count(*) n FROM evidence_velocity_daily_plans WHERE id=%s',(proof['plan_id'],))['n']==0
        assert d.query(c,'SELECT evidence->>\'outcome\' outcome FROM evidence_velocity_release_drill_receipts WHERE plan_id=%s',(proof['plan_id'],))['outcome']=='recovered_not_passed'


def test_failed_apply_rolls_back_authority_and_plan(db):
    conn,source,_=db
    with conn,conn.cursor() as c:
        n=d.query(c,'SELECT count(*) n FROM evidence_velocity_plans')['n']
        c.execute("UPDATE archetype_verdicts SET lifecycle_status='candidate_backed' WHERE archetype_key='arc1'")
    with pytest.raises(RuntimeError):
        with conn,conn.cursor() as c:d.apply(c,source,1,'source','fixture-operator',str(uuid.uuid4()))
    with conn,conn.cursor() as c:
        assert d.query(c,'SELECT count(*) n FROM evidence_velocity_plans')['n']==n
        assert d.query(c,'SELECT enabled FROM campaign_activation_modes WHERE stage=3')['enabled'] is False
        assert d.query(c,'SELECT paused FROM campaign_activation_controller_state')['paused'] is False
