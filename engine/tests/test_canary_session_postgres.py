"""Disposable Postgres integration; requires an explicit local test database."""
import os
from pathlib import Path
import sys

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_canary_session_observations import inputs
import canary_session_observations as producer
from canary_rollout_common import canonical_json, insert_executor_event
from canary_slo_verify import evaluate_slo

URL = os.environ.get('CANARY_TEST_DATABASE_URL')
pytestmark = pytest.mark.skipif(not URL, reason='explicit disposable Postgres URL required')


@pytest.fixture
def database():
    url = make_url(URL)
    assert url.host in {'127.0.0.1', 'localhost'} and url.database == 'canary_1097_test'
    engine = create_engine(url, isolation_level='SERIALIZABLE')
    schema = '''
    DROP TABLE IF EXISTS executor_feature_flags, live_strategies, sim_accounts, live_orders, nt_executions, executor_canary_events, live_signal_decisions;
    CREATE TABLE live_signal_decisions(id serial primary key, live_strategy_id int, candidate_time timestamp,
      action text, signal_reason text, decision_fingerprint text, source_bars jsonb, source_window jsonb,
      strategy_snapshot jsonb, candidate jsonb, captured_at timestamptz default now(),
      UNIQUE(live_strategy_id,candidate_time,action,decision_fingerprint));
    CREATE TABLE executor_feature_flags(feature_name text, phase text, target_commit text, updated_at timestamptz);
    CREATE TABLE sim_accounts(id int primary key, broker_account_name text);
    CREATE TABLE live_strategies(id int primary key, role text, executor_revision text, sim_account_id int);
    CREATE TABLE live_orders(id int primary key, live_strategy_id int, effective_account text, contract_symbol text,
      action text, quantity int, status text, decision_fingerprint text, created_at timestamp);
    CREATE TABLE nt_executions(id int primary key, execution_id text, order_id text, account text, price numeric,
      instrument text, side text, quantity int, nt_time timestamptz, classification text,
      reconciled_at timestamptz, matched_order_id int);
    CREATE TABLE executor_canary_events(id serial primary key, event_hash text unique, feature_name text, phase text,
      live_strategy_id int, executor_revision text, detail jsonb, created_at timestamptz default now());
    '''
    data=inputs()
    with engine.begin() as conn:
        conn.execute(text(schema))
        conn.execute(text('INSERT INTO executor_feature_flags VALUES (:feature_name,:phase,:target_commit,:updated_at)'),data['feature'])
        conn.execute(text("INSERT INTO sim_accounts VALUES (1,'SimRalph-1'); INSERT INTO live_strategies VALUES (1,'bench','canary',1)"))
        conn.execute(text('''INSERT INTO live_orders VALUES (:id,:live_strategy_id,:effective_account,:contract_symbol,
            :action,:quantity,:status,:decision_fingerprint,:created_at)'''),data['orders'][0])
        conn.execute(text('''INSERT INTO nt_executions VALUES (:id,:execution_id,:order_id,:account,:price,:instrument,:side,
            :quantity,:nt_time,:classification,:reconciled_at,:matched_order_id)'''),data['fills'][0])
        insert_executor_event(conn, data['signals'][0])
        conn.execute(text('UPDATE executor_canary_events SET created_at=:stamp'),{'stamp':data['signals'][0]['created_at']})
    yield engine, data
    engine.dispose()


def emit(engine, data, complete=True, run_id='first'):
    with Session(engine) as db:
        result=producer.emit_observations(db,target_date=data['session_date'], categories={'A_MATCH':[{'id':1}]},
            strategies={1:data['strategy']}, audit_complete=complete, audit_run_id=run_id,
            audit_source_commit=data['audit']['source_commit'], now=data['now'])
        db.commit()
        return result


def test_sql_producer_is_idempotent_and_preserves_source_evidence(database):
    engine,data=database
    assert emit(engine,data)=={'inserted':1,'blocked':[]}
    assert emit(engine,data,run_id='retry')=={'inserted':0,'blocked':[]}
    with engine.connect() as conn:
        details=conn.execute(text("SELECT detail FROM executor_canary_events WHERE detail->>'action'='canary_session_observation'")).scalars().all()
    assert len(details)==1
    assert details[0]['source_native_fills'][0]['execution_id']=='export-5'
    assert details[0]['matched_real_fills']==1


def test_later_degraded_audit_invalidates_old_green(database):
    engine,data=database
    assert emit(engine,data)['inserted']==1
    assert emit(engine,data,complete=False)['blocked']
    with engine.connect() as conn:
        events=[dict(r) for r in conn.execute(text('SELECT * FROM executor_canary_events')).mappings()]
    # No previous green may rescue the later explicitly invalid observation.
    result=evaluate_slo({'feature':data['feature'], 'canary_seats':[
        {'live_strategy_id':1,'role':'bench','executor_revision':'canary'}],
        'events':events,'defects':[]}, now=data['now'])
    assert result['result']=='inconclusive'
    assert 'malformed_canary_observation' in result['reasons']


def test_ambiguous_physical_fill_blocks_even_with_distinct_export_ids(database):
    engine,data=database
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO nt_executions SELECT 6,'different-export-id',order_id,account,price,instrument,side,quantity,nt_time,classification,reconciled_at,matched_order_id FROM nt_executions WHERE id=5"))
    assert emit(engine,data)['blocked']
    with engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM executor_canary_events WHERE detail->>'action'='canary_session_observation'")).scalar()==0


def test_canary_insert_failure_preserves_existing_candidate_receipt(database, caplog):
    from src.live.signal_evidence import persist_candidate_decision_evidence
    engine,data=database
    detail=data['signals'][0]['detail']
    evidence={
        'live_strategy_id':1, 'decision_fingerprint':detail['decision_fingerprint'],
        'candidate':{'candidate_time':data['signals'][0]['created_at'],'action':'Buy','reason':'entry_long'},
        'source_bars':detail['source_bars'],'source_window':detail['source_window'],
        'strategy_snapshot':detail['strategy_snapshot'],'_canary_exercise':detail,
    }
    with engine.begin() as conn:
        conn.execute(text('DROP TABLE executor_canary_events'))
    assert persist_candidate_decision_evidence(lambda:Session(engine), evidence)
    with engine.connect() as conn:
        assert conn.execute(text('SELECT count(*) FROM live_signal_decisions')).scalar()==1
    assert 'canary_signal_evidence_persist_failed' in caplog.text


def test_runtime_needs_no_feature_flag_update_privilege(database):
    engine,data=database
    with engine.begin() as conn:
        conn.execute(text("""DO $$ BEGIN
            IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='canary_1097_reader') THEN
                CREATE ROLE canary_1097_reader;
            END IF;
        END $$;
        GRANT SELECT ON ALL TABLES IN SCHEMA public TO canary_1097_reader;
        GRANT UPDATE ON live_strategies, sim_accounts TO canary_1097_reader;
        GRANT INSERT ON executor_canary_events TO canary_1097_reader;
        GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO canary_1097_reader;
        """))
    with Session(engine) as db:
        db.execute(text('SET LOCAL ROLE canary_1097_reader'))
        assert not db.execute(text("SELECT has_table_privilege(current_user,'executor_feature_flags','UPDATE')")).scalar()
        result=producer.emit_observations(db,target_date=data['session_date'],categories={'A_MATCH':[{'id':1}]},
            strategies={1:data['strategy']},audit_complete=True,audit_run_id='restricted-role',
            audit_source_commit=data['audit']['source_commit'],now=data['now'])
        assert result=={'inserted':1,'blocked':[]}
        db.commit()


def test_two_sql_sessions_reach_slo_then_attributable_fault_fails(database):
    """Controlled virtual time, local SQL only: no forward market evidence."""
    from datetime import datetime, timezone
    engine, first = database
    second = inputs(9)
    second['orders'][0]['id'] = 2
    second['fills'][0].update(id=6, execution_id='export-6', order_id='nt-order-2', matched_order_id=2)
    with engine.begin() as conn:
        conn.execute(text('''INSERT INTO live_orders VALUES (:id,:live_strategy_id,:effective_account,:contract_symbol,
            :action,:quantity,:status,:decision_fingerprint,:created_at)'''), second['orders'][0])
        conn.execute(text('''INSERT INTO nt_executions VALUES (:id,:execution_id,:order_id,:account,:price,:instrument,:side,
            :quantity,:nt_time,:classification,:reconciled_at,:matched_order_id)'''), second['fills'][0])
        insert_executor_event(conn, second['signals'][0])
        conn.execute(text('UPDATE executor_canary_events SET created_at=:stamp WHERE event_hash=:hash'),
                     {'stamp':second['signals'][0]['created_at'], 'hash':second['signals'][0]['event_hash']})
    assert emit(engine, first)['inserted'] == 1
    assert emit(engine, second)['inserted'] == 1
    # Virtual-time discipline: insert_executor_event leaves created_at to the
    # DB default (REAL now()). Once real UTC crossed the fixture window end
    # (2026-09-09 23:00Z) evaluate_slo's window binding rejected every
    # observation as 'invalid' and this test went inconclusive day-after-day.
    # Stamp the emitted observation events into their own virtual sessions.
    with engine.begin() as conn:
        conn.execute(text("""UPDATE executor_canary_events SET created_at=:stamp
            WHERE detail->>'action'='canary_session_observation'
              AND detail->>'session_date'=:sdate"""),
            [{'stamp': first['now'], 'sdate': first['session_date'].isoformat()},
             {'stamp': second['now'], 'sdate': second['session_date'].isoformat()}])
    with engine.connect() as conn:
        events = [dict(r) for r in conn.execute(text('SELECT * FROM executor_canary_events')).mappings()]
    snapshot = {'feature':first['feature'], 'canary_seats':[
        {'live_strategy_id':1, 'role':'bench', 'executor_revision':'canary'}],
        'events':events, 'defects':[]}
    now = datetime(2026, 9, 9, 23, tzinfo=timezone.utc)
    passed = evaluate_slo(snapshot, now=now)
    assert passed['result'] == 'pass', passed
    assert passed['metrics']['green_session_count'] == 2
    assert passed['metrics']['real_fills_by_seat'] == {'1':2}
    snapshot['defects'] = [{'bundle_hash':'sha256:'+'d'*64,
        'category':'F_BUG_EXTRA_TRADES', 'live_strategy_id':1,
        'audit_date':'2026-09-09', 'source_versions':{'executor_git_sha':first['feature']['target_commit']}}]
    failed = evaluate_slo(snapshot, now=now)
    assert failed['result'] == 'fail'
    assert failed['reasons'] == ['new_attributable_fidelity_defect']
    # A later incomplete audit invalidates the successful SQL observation too.
    assert emit(engine, second, complete=False)['blocked']
    with engine.connect() as conn:
        snapshot['events'] = [dict(r) for r in conn.execute(text('SELECT * FROM executor_canary_events')).mappings()]
    snapshot['defects'] = []
    assert evaluate_slo(snapshot, now=now)['result'] == 'inconclusive'
