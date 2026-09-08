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
