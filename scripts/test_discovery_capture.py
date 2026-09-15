"""Exercise the research producer with actual corrected backtest paths."""
import numpy as np
import pandas as pd
import discovery_capture as capture
from src.backtest.vectorized import VectorizedBacktester
from src.backtest.execution_profile import build_instrument_backtest_config
from src.core.apex import ApexPhaseSimulator


def test_recent_short_history_is_not_excluded_by_cash_horizon(monkeypatch):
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
        'strategy_type_id': 'orb', 'instrument_id': 'NQ', 'parameters': params, 'winner_mode': 'eval'})
    assert result['quality']['starts']
    assert result['quality']['censored_count'] > 0
    assert result['fully_observed_through_day'] < data.index[-1].date().toordinal()
    assert all(start['decision_day'] <= result['fully_observed_through_day']
        for start in result['quality']['starts'])
    assert 'fee_context' not in result
    assert result['historical_run_provenance_available'] is False
    assert result['post_discovery']['status'] == 'unavailable'


def test_recent_insufficiency_does_not_disable_legacy_critical_live_score():
    from refresh_winner_scores import compute_proxy_score
    from src.core.performance_evidence import proxy_score
    assert compute_proxy_score(-100, 200, 5) == 0.0
    assert proxy_score(-100, 200, 5) is None
