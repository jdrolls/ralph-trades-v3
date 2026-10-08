from copy import deepcopy
from datetime import date, datetime, timezone
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'scripts'))
import canary_session_observations as producer
from canary_rollout_common import executor_event_receipt
from canary_slo_verify import evaluate_slo

COMMIT = 'a' * 40


def inputs(day=8):
    stamp = f'2026-09-{day:02}T15:00:00+00:00'
    detail = dict(feature_name='canary_selfcheck', schema_version='executor-canary-signal/v1', action='canary_signal_exercised',
        target_commit=COMMIT, account='SimRalph-1', winner_id='winner', instrument_id='MES.v.0',
        strategy_type_id='orb', contract_size=1, role='bench', process_id=123, decision_fingerprint='b' * 64,
        candidate={'action': 'Buy'}, source_window={'fingerprint': 'raw'},
        source_bars=[{'timestamp': stamp}], strategy_snapshot={'fingerprint': 'params', 'parameters': {'sl_ticks':40}})
    signal = executor_event_receipt(feature_name='canary_selfcheck', phase='canary',
        live_strategy_id=1, executor_revision='canary', detail=detail)
    signal['created_at'] = stamp
    return dict(feature=dict(feature_name='canary_selfcheck', phase='canary', target_commit=COMMIT,
                             updated_at='2026-09-07T00:00:00+00:00'),
        seat=dict(id=1, role='bench', executor_revision='canary', account='SimRalph-1'),
        strategy=dict(winner_id='winner', instrument_id='MES.v.0', strategy_type_id='orb',
                      contract_size=1, slippage_tier='standard', sl_ticks=40, parameters={'sl_ticks':40}),
        signals=[signal],
        orders=[dict(id=1, live_strategy_id=1, effective_account='SimRalph-1', contract_symbol='MES SEP26',
                     action='Buy', quantity=1, status='Filled', decision_fingerprint='b'*64, created_at=stamp)],
        fills=[dict(id=5, execution_id='export-5', price=100, order_id='nt-order-1',
                    account='SimRalph-1', instrument='MES SEP26', side='Long', quantity=1,
                    nt_time=stamp, classification='matched_order', reconciled_at=stamp, matched_order_id=1)],
        audit=dict(complete=True, category='A_MATCH', run_id=f'audit-{day}', source_commit=COMMIT),
        session_date=date(2026, 9, day), now=datetime(2026, 9, day, 22, tzinfo=timezone.utc))


def test_producer_observations_satisfy_existing_two_session_verifier():
    events = []
    for day in (8, 9):
        kwargs = inputs(day)
        event = producer.build_observation(**kwargs)
        event['created_at'] = kwargs['now'].isoformat()
        events.append(event)
    snapshot = {'feature': inputs()['feature'],
        'canary_seats': [dict(live_strategy_id=1, role='bench', executor_revision='canary')],
        'events': events, 'defects': []}
    result = evaluate_slo(snapshot, now=datetime(2026, 9, 9, 23, tzinfo=timezone.utc))
    assert result['result'] == 'pass', result
    assert result['metrics']['green_session_count'] == 2
    assert events[0]['detail']['source_native_fills'][0]['execution_id'] == 'export-5'
    assert events[0]['detail']['execution_fingerprint']


@pytest.mark.parametrize('surface,key,value', [
    ('feature', 'target_commit', 'c'*40), ('feature', 'updated_at', '2026-09-08T16:00:00Z'),
    ('seat', 'role', 'live'), ('seat', 'executor_revision', 'stable'), ('seat', 'account', 'Real-1'),
    ('audit', 'complete', False), ('audit', 'category', 'G_DATA_QUALITY_DEGRADED'),
    ('audit', 'category', 'F_BUG_EXTRA_TRADES'), ('audit', 'category', 'B_DATA_SOURCE'),
    ('audit', 'run_id', None), ('audit', 'source_commit', None),
])
def test_blocked_session(surface, key, value):
    kwargs = inputs(); kwargs[surface][key] = value
    with pytest.raises(ValueError):
        producer.build_observation(**kwargs)


@pytest.mark.parametrize('surface,key,value', [
    ('orders','decision_fingerprint',None), ('orders','effective_account','Real-1'),
    ('orders','quantity',2), ('orders','status','Unknown'), ('orders','action','Sell'),
    ('fills','classification','pre_session_test'), ('fills','classification','copy_path_canary_mirror'),
    ('fills','classification',None), ('fills','execution_id',None),
    ('fills','account','SimRalph-2'), ('fills','instrument','NQ SEP26'), ('fills','quantity',True),
    ('fills','side','Short'), ('fills','reconciled_at',None), ('fills','order_id',None),
    ('fills','matched_order_id',999),
])
def test_rejects_unproved_native_order_link(surface,key,value):
    kwargs=inputs(); kwargs[surface][0][key]=value
    with pytest.raises(ValueError):
        producer.build_observation(**kwargs)


@pytest.mark.parametrize('surface', ['signals','orders','fills'])
def test_duplicates_and_missing_evidence_block(surface):
    kwargs=inputs(); kwargs[surface] *= 2
    with pytest.raises(ValueError): producer.build_observation(**kwargs)
    kwargs=inputs(); kwargs[surface] = []
    with pytest.raises(ValueError): producer.build_observation(**kwargs)


def test_tampered_receipt_and_premature_session_block():
    kwargs=inputs(); kwargs['signals'][0]['detail']['target_commit']='c'*40
    with pytest.raises(ValueError, match='hash_mismatch'): producer.build_observation(**kwargs)
    kwargs=inputs(); kwargs['now']=datetime(2026,9,8,16,tzinfo=timezone.utc)
    with pytest.raises(ValueError, match='session_not_complete'): producer.build_observation(**kwargs)


def test_equivalent_price_and_time_encoding_cannot_hide_duplicate_fill():
    kwargs=inputs()
    duplicate=deepcopy(kwargs['fills'][0])
    duplicate.update(execution_id='other-export', price='100.00', nt_time='2026-09-08T11:00:00-04:00')
    kwargs['fills'].append(duplicate)
    with pytest.raises(ValueError, match='duplicate_exported_fill_identity'):
        producer.build_observation(**kwargs)


def test_fractional_contract_scale_preserves_decimal_database_identity():
    from decimal import Decimal
    from canary_rollout_common import content_hash
    kwargs=inputs()
    kwargs['strategy']['contract_size']=Decimal('0.1')
    event=kwargs['signals'][0]
    event['detail']['contract_size']=0.1
    event['event_hash']=content_hash({k:event[k] for k in ('feature_name','phase','live_strategy_id','executor_revision','detail')})
    assert producer.build_observation(**kwargs)['detail']['matched_real_fills']==1


class _Result:
    def __init__(self, rows=(), rowcount=0):
        self._rows, self.rowcount = list(rows), rowcount
    def mappings(self): return self
    def all(self): return self._rows
    def __iter__(self): return iter(self._rows)


class _FakeDB:
    """SQL-faithful in-memory stand-in for emit_observations' queries (one seat).

    ``fills`` is the whole nt_executions table: the evidence query keeps only rows
    joined to an in-window seat order, the coverage query keeps every in-window
    row on the seat account regardless of ``matched_order_id``/classification.
    """
    def __init__(self, data):
        self.data, self.inserted = data, []
    def execute(self, statement, params=None):
        sql, d, p = str(statement), self.data, params or {}
        window = lambda ts: p['start'] <= producer.utc(ts) < p['end']
        orders = lambda: [o for o in d['orders'] if o['live_strategy_id'] == p['sid'] and window(o['created_at'])]
        events = lambda: [e for e in d['signals'] + d.get('events', [])
                          if e['live_strategy_id'] == p['sid'] and window(e['created_at'])]
        if 'INSERT INTO executor_canary_events' in sql:
            self.inserted.append(params); return _Result(rowcount=1)
        if 'FROM executor_feature_flags' in sql: return _Result([d['feature']])
        if 'FROM live_strategies' in sql: return _Result([d['seat']])
        if 'JOIN live_orders' in sql:
            ids = {o['id'] for o in orders()}
            return _Result([f for f in d['fills'] if f['matched_order_id'] in ids])
        if 'FROM nt_executions' in sql:
            return _Result([f for f in d['fills'] if f['account'] == p['account'] and window(f['nt_time'])])
        if 'FROM live_orders' in sql: return _Result(orders())
        if 'FROM live_positions' in sql:
            return _Result([r for r in d.get('positions', []) if r['live_strategy_id'] == p['sid']
                            and producer.utc(r['opened_at']) < p['end']
                            and (r['closed_at'] is None or producer.utc(r['closed_at']) >= p['start'])])
        if "IS DISTINCT FROM 'canary_session_observation'" in sql:
            return _Result([e for e in events() if e['detail'].get('action') != 'canary_session_observation'])
        if "'canary_signal_exercised'" in sql:
            return _Result([e for e in events() if e['detail'].get('action') == 'canary_signal_exercised'
                            and e['feature_name'] == p['feature']])
        if "'canary_session_observation'" in sql: return _Result([])
        raise AssertionError(sql)


def _emit(data, coverage, audit_complete=True):
    db = _FakeDB(data)
    result = producer.emit_observations(db, target_date=data['session_date'],
        categories={'A_MATCH': [{'id': 1}]}, strategies={1: data['strategy']},
        audit_complete=audit_complete, audit_run_id='run', audit_source_commit=COMMIT,
        now=data['now'], nt_coverage_max_ts=coverage)
    return result, db


# #2105: the 16:05-ET NT export can never cover the 17:00-ET close, so coverage
# is judged per seat against that seat's own in-window orders and fills.
EXPORT_UTC = datetime(2026, 9, 8, 20, 5, tzinfo=timezone.utc)
INCOMPLETE = {'inserted': 0, 'blocked': [{'seat_id': 1, 'reason': 'audit_not_complete_exact_match'}]}


def exit_fill(data, at='2026-09-08T16:00:00+00:00', fill_id=50):
    """Bracket exit: real NT fill on the seat account with no matched_order_id."""
    return dict(data['fills'][0], id=fill_id, execution_id=f'export-{fill_id}', side='Short',
                nt_time=at, matched_order_id=None, classification='unmatched')


def flat(data):
    data['fills'].append(exit_fill(data)); return data


def test_seat_activity_before_coverage_is_complete():
    import json
    result, db = _emit(flat(inputs()), EXPORT_UTC)
    assert result == {'inserted': 1, 'blocked': []}
    assert json.loads(db.inserted[0]['detail'])['audit']['complete'] is True


@pytest.mark.parametrize('surface,key', [('orders', 'created_at'), ('fills', 'nt_time')])
def test_seat_activity_after_coverage_is_incomplete(surface, key):
    data = inputs(); data[surface][0][key] = '2026-09-08T20:10:00+00:00'
    result, db = _emit(data, EXPORT_UTC)
    assert result == INCOMPLETE and db.inserted == []


@pytest.mark.parametrize('coverage', [EXPORT_UTC, EXPORT_UTC.replace(tzinfo=None)])
def test_naive_db_timestamps_and_coverage_do_not_raise(coverage):
    data = inputs()
    data['orders'][0]['created_at'] = datetime(2026, 9, 8, 15, 0)  # live_orders: timestamp w/o tz
    data['fills'][0]['nt_time'] = datetime(2026, 9, 8, 15, 0, tzinfo=timezone.utc)
    flat(data)['fills'][-1]['nt_time'] = datetime(2026, 9, 8, 16, 0, tzinfo=timezone.utc)
    result, _ = _emit(data, coverage)
    assert result == {'inserted': 1, 'blocked': []}


@pytest.mark.parametrize('coverage,audit_complete', [(None, True), (EXPORT_UTC, False)])
def test_missing_coverage_or_incomplete_audit_blocks(coverage, audit_complete):
    result, db = _emit(inputs(), coverage, audit_complete)
    assert result == INCOMPLETE and db.inserted == []


def test_seat_without_activity_needs_only_some_coverage(monkeypatch):
    seen = []
    def spy(**kwargs):
        seen.append(kwargs['audit']['complete']); raise ValueError('spy')
    monkeypatch.setattr(producer, 'build_observation', spy)
    data = inputs(); data['orders'] = []; data['fills'] = []
    _emit(data, EXPORT_UTC)
    _emit(data, None)
    assert seen == [True, False]


# Sol review (#2105): coverage must reach ALL seat activity in the window and the
# seat must be provably flat at export time, not just its order-joined fills.
AFTER_EXPORT = '2026-09-08T20:10:00+00:00'


def test_exercised_signal_after_coverage_blocks():
    data = inputs()
    detail = dict(data['signals'][0]['detail'], decision_fingerprint='c' * 64)
    late = executor_event_receipt(feature_name='canary_selfcheck', phase='canary',
        live_strategy_id=1, executor_revision='canary', detail=detail)
    late['created_at'] = AFTER_EXPORT
    data['events'] = [late]
    result, db = _emit(data, EXPORT_UTC)
    assert result == INCOMPLETE and db.inserted == []


def test_unmatched_exit_fill_after_coverage_blocks():
    data = inputs()
    data['fills'].append(exit_fill(data, at=AFTER_EXPORT, fill_id=6))
    result, db = _emit(data, EXPORT_UTC)
    assert result == INCOMPLETE and db.inserted == []


@pytest.mark.parametrize('closed_at', [None, AFTER_EXPORT])
def test_open_or_late_closed_position_blocks(closed_at):
    data = flat(inputs())
    data['positions'] = [dict(id=9, live_strategy_id=1, opened_at=datetime(2026, 9, 8, 15, 0),
                              closed_at=closed_at)]
    result, db = _emit(data, EXPORT_UTC)
    assert result == INCOMPLETE and db.inserted == []


def test_flat_position_closed_before_coverage_is_complete():
    data = flat(inputs())
    data['positions'] = [dict(id=9, live_strategy_id=1, opened_at=datetime(2026, 9, 8, 15, 0),
                              closed_at=datetime(2026, 9, 8, 16, 0))]  # naive like prod
    result, _ = _emit(data, EXPORT_UTC)
    assert result == {'inserted': 1, 'blocked': []}


# Sol review round 2 (#2105): a DB close is not proof of flatness; the seat
# account's NT fills in the window must net to zero.
def test_db_closed_position_without_nt_exit_blocks():
    data = inputs()  # one Long qty-1 entry, no NT exit
    data['positions'] = [dict(id=9, live_strategy_id=1, opened_at=datetime(2026, 9, 8, 15, 0),
                              closed_at=datetime(2026, 9, 8, 16, 0))]
    result, db = _emit(data, EXPORT_UTC)
    assert result == INCOMPLETE and db.inserted == []


def test_entry_without_exit_and_no_position_rows_blocks():
    result, db = _emit(inputs(), EXPORT_UTC)
    assert result == INCOMPLETE and db.inserted == []


@pytest.mark.parametrize('key,value', [('side', 'Flat'), ('side', None), ('quantity', None), ('instrument', None)])
def test_unprovable_exit_fill_blocks(key, value):
    data = flat(inputs()); data['fills'][-1][key] = value
    result, db = _emit(data, EXPORT_UTC)
    assert result == INCOMPLETE and db.inserted == []


def test_opposite_fills_in_different_contracts_do_not_cancel():
    # Sol round 3: Long MES entry + unrelated Short MNQ must not net to flat.
    data = inputs(); exit_ = exit_fill(data); exit_['instrument'] = 'MNQ SEP26'
    data['fills'].append(exit_)
    data['positions'] = [dict(id=9, live_strategy_id=1, opened_at='2026-09-08T15:00:00+00:00',
                              closed_at='2026-09-08T16:00:00+00:00')]
    result, db = _emit(data, EXPORT_UTC)
    assert result == INCOMPLETE and db.inserted == []
