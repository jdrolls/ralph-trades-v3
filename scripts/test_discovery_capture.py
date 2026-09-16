"""Exercise the research producer with actual corrected backtest paths."""
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest
import discovery_capture as capture
from src.backtest.vectorized import VectorizedBacktester
from src.backtest.execution_profile import build_instrument_backtest_config
from src.core.apex import ApexPhaseSimulator


def test_scenario_clock_cache_isolated_by_calendar(monkeypatch):
    calls = []

    def build_clock(_replay, calendar, _values, _offsets, _costs):
        calls.append(calendar)
        return capture._ScenarioClock(paths=(), end_day=2, decisions=(1, 2))

    monkeypatch.setattr(capture, '_build_scenario_clock', build_clock)
    monkeypatch.setattr(capture, 'get_firm_config', lambda firm, _size:
        SimpleNamespace(drawdown_type='intraday', session_calendar_id=f'calendar-{firm}'))
    replay = {
        'market_bar_index': [1],
        'market_session_days': {'calendar-one': [], 'calendar-two': []},
    }
    cache = {}
    common = dict(replay=replay, winner={}, sizing=1, values=(), offsets=(), costs=(),
                  clock_cache=cache)
    one = SimpleNamespace(firm='one', account_size=50000, platform='rithmic',
                          drawdown_type='intraday')
    two = SimpleNamespace(firm='two', account_size=50000, platform='rithmic',
                          drawdown_type='intraday')

    with pytest.raises(capture.CandidateExclusion, match='missing_market_sessions'):
        capture._evaluate_product_scenario(product=one, **common)
    with pytest.raises(capture.CandidateExclusion, match='missing_market_sessions'):
        capture._evaluate_product_scenario(product=one, **common)
    with pytest.raises(capture.CandidateExclusion, match='missing_market_sessions'):
        capture._evaluate_product_scenario(product=two, **common)

    assert calls == ['calendar-one', 'calendar-two']
    assert set(cache) == {'calendar-one', 'calendar-two'}


def test_recent_short_history_is_not_excluded_by_cash_horizon(monkeypatch):
    timed_path_calls = []
    original_build_timed_paths = capture.build_timed_paths

    def counted_build_timed_paths(*args, **kwargs):
        timed_path_calls.append(args[2])
        return original_build_timed_paths(*args, **kwargs)

    monkeypatch.setattr(capture, 'build_timed_paths', counted_build_timed_paths)
    sessions = pd.date_range('2026-09-01', periods=8, freq='B', tz='UTC')
    times = pd.DatetimeIndex([day + pd.Timedelta(hours=15, minutes=minute)
        for day in sessions for minute in range(4)])
    data = pd.DataFrame({'Open': 100., 'High': 130., 'Low': 100., 'Close': 100.,
        'Volume': 10000.}, index=times)
    signals = pd.DataFrame({'entry_long': np.arange(len(times)) % 4 == 0,
        'entry_short': False}, index=times)
    config = build_instrument_backtest_config('NQ', ApexPhaseSimulator.INSTRUMENT_CONFIG['NQ'],
        slippage_eta=0, historical_replay=False, fill_profile='baseline')
    backtester = VectorizedBacktester(config)
    trades = backtester.run(data, signals, tp_ticks=100, sl_ticks=100)
    params = {'tp_ticks': 100, 'sl_ticks': 100, 'contract_size': 1}
    replay = {'trades': trades, 'data_end_timestamp': data.index[-1],
        'market_bar_index': data.index,
        'market_session_days': {'cme_futures': []},
        'dataset_provenance': {'dataset_hash': 'fixture', 'start': data.index[0].isoformat()},
        'backtest_execution_contract': backtester.execution_assumptions,
        'equity_path_contract': backtester.equity_path_contract,
        'strategy_contracts': 1., 'parameters': params}
    from src.core.apex_evaluation_product import purchased_apex_50k_contracts
    from src.utils.trading_calendar import trading_session_ordinals
    calendar = purchased_apex_50k_contracts(1, platform='tradovate')[0].session_calendar_id
    replay['market_session_days'] = {calendar: sorted(set(map(int, trading_session_ordinals(data.index, calendar))))}
    monkeypatch.setattr(capture, 'score_winner_all_firms_batched', lambda *a, **k: {'__backtest__': replay})
    result = capture.replay_candidate({'winner_id': 'fixture', 'run_id': 'fixture-run',
        'strategy_type_id': 'orb', 'instrument_id': 'NQ', 'parameters': params, 'winner_mode': 'eval',
        'status': 'archived', 'edge_status': 'edge_rejected', 'edge_validated_at': None,
        'assignment_eligible': False, 'assignment_ineligible_reason': 'legacy_gate',
        'sl_floor_status': 'nonpass'})
    assert {scenario['product']['firm'] for scenario in result['scenarios']} == {
        'apex', 'tradeify', 'bulenox', 'mffu', 'lucid', 'blusky', 'goat',
        'tradeday', 'blueguardian'}
    apex = next(scenario for scenario in result['scenarios']
                if scenario['product']['firm'] == 'apex')
    goat = next(scenario for scenario in result['scenarios']
                if scenario['product']['firm'] == 'goat')
    bulenox = next(scenario for scenario in result['scenarios']
                   if scenario['product']['firm'] == 'bulenox')
    assert apex['quality']['starts']
    assert apex['quality']['censored_count'] > 0
    assert apex['fully_observed_through_day'] < data.index[-1].date().toordinal()
    assert all(start['decision_day'] <= apex['fully_observed_through_day']
        for start in apex['quality']['starts'])
    assert goat['product']['drawdown_type'] == 'eod'
    assert bulenox['product']['platform'] == 'rithmic'
    assert 'fee_context' not in result
    assert result['historical_run_provenance_available'] is False
    assert apex['post_discovery']['status'] == 'unavailable'
    assert timed_path_calls == [calendar]
    assert result['legacy_selection'] == {
        'status': 'archived', 'edge_status': 'edge_rejected', 'edge_validated_at': None,
        'edge_gate_version': None, 'edge_fill_model': None,
        'edge_oos_start': None, 'edge_oos_end': None,
        'assignment_eligible': False, 'assignment_ineligible_reason': 'legacy_gate',
        'sl_floor_status': 'nonpass',
    }


def test_recent_insufficiency_does_not_disable_legacy_critical_live_score():
    from refresh_winner_scores import compute_proxy_score
    from src.core.performance_evidence import proxy_score
    assert compute_proxy_score(-100, 200, 5) == 0.0
    assert proxy_score(-100, 200, 5) is None


def test_unknown_backtest_failure_remains_fatal(monkeypatch):
    monkeypatch.setattr(capture, 'score_winner_all_firms_batched',
        lambda *a, **k: {('apex', 50000): {'error': 'Backtest: feed has an incomplete gap'}})
    with pytest.raises(RuntimeError, match='corrected backtest failed'):
        capture.replay_candidate({'winner_id': 'broken', 'run_id': 'run',
            'strategy_type_id': 'orb', 'instrument_id': 'NQ',
            'parameters': {'contract_size': 1}, 'winner_mode': 'eval'})


def test_product_local_exclusion_preserves_other_firm_scenarios(monkeypatch):
    class FakeFrame:
        def copy(self):
            return self

    replay = {
        'trades': FakeFrame(), 'strategy_contracts': 1.0,
        'parameters': {'contract_size': 1},
        'equity_path_contract': {},
        'dataset_provenance': {'start': '2026-01-01T00:00:00+00:00'},
        'data_end_timestamp': '2026-09-15T00:00:00+00:00',
        'backtest_execution_contract': {},
    }
    monkeypatch.setattr(capture, 'score_winner_all_firms_batched',
        lambda *args, **kwargs: {'__backtest__': replay})
    monkeypatch.setattr(capture, '_transaction_costs_for_eval', lambda frame: [0.0])
    monkeypatch.setattr(capture, '_equity_paths_for_simulation',
        lambda frame, contract: ([0.0], [0, 1], True))

    def evaluate(replay, winner, product, **kwargs):
        if product.firm == 'goat':
            raise capture.CandidateExclusion(
                'missing_market_sessions',
                '{"missing_session_days":[739509],"session_calendar":"cme_futures"}',
            )
        return {'product': product.as_dict()}

    monkeypatch.setattr(capture, '_evaluate_product_scenario', evaluate)
    result = capture.replay_candidate({
        'winner_id': 'fixture', 'run_id': 'fixture-run',
        'strategy_type_id': 'orb', 'instrument_id': 'NQ',
        'parameters': {'contract_size': 1}, 'winner_mode': 'eval',
    })

    assert {scenario['product']['firm'] for scenario in result['scenarios']} == {
        'apex', 'tradeify', 'bulenox', 'mffu', 'lucid', 'blusky', 'tradeday', 'blueguardian',
    }
    assert result['scenario_exclusions'] == [{
        'product': next(product.as_dict() for product in capture.DISCOVERY_EVALUATION_PRODUCTS
                        if product.firm == 'goat'),
        'reason': 'missing_market_sessions',
        'detail': '{"missing_session_days":[739509],"session_calendar":"cme_futures"}',
    }]


def test_population_scope_describes_full_inventory_without_prior_publication():
    report = {
        'product_catalog': [{'firm': 'apex'}, {'firm': 'goat'}],
        'candidates': [{
            'source': {'dataset_hash': 'dataset-a'},
            'data_end': '2026-09-15T00:00:00+00:00',
            'scenarios': [{'product': {'firm': 'apex'}}],
            'scenario_exclusions': [{
                'product': {'firm': 'goat'}, 'reason': 'missing_market_sessions',
            }],
        }],
        'excluded': [{'reasons': ['missing_market_sessions']}],
    }
    scope = capture._full_inventory_population_scope(
        [{'instrument_id': 'NQ'}, {'instrument_id': 'NQ'}, {'instrument_id': 'ES'}],
        [{'winner_id': 'w1'}], report, inventory_hash='a' * 64,
        attempted_at='2026-09-16T00:00:00+00:00',
        completed_at='2026-09-16T00:01:00+00:00',
    )
    assert scope['kind'] == 'full_inventory'
    assert 'source_publication_id' not in scope
    assert scope['inventory_count'] == 3
    assert scope['coverage']['scenarios_by_firm'] == {'apex': 1}
    assert scope['coverage']['scenario_exclusions_by_firm'] == {'goat': 1}
    assert scope['counts']['instruments'] == {'ES': 1, 'NQ': 2}
    assert scope['counts']['winner_exclusions_by_reason'] == {'missing_market_sessions': 1}
    assert scope['dataset_identities'] == ['dataset-a']
