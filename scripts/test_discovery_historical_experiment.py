from datetime import date, timedelta
import pandas as pd
import discovery_historical_experiment as experiment
from src.core.apex_evaluation_product import purchased_apex_50k_contracts
from src.core.pa_lifecycle import TradePath
from src.utils.trading_calendar import get_trading_days


def test_future_bars_never_enter_prior_replay(monkeypatch):
    decision = date(2026, 7, 1)
    dates = pd.DatetimeIndex([pd.Timestamp(day, tz='UTC') + pd.Timedelta(hours=15)
        for day in get_trading_days(date(2026, 6, 1), date(2026, 7, 30))])
    frame = pd.DataFrame({'Close': range(len(dates))}, index=dates)
    inspected = []
    def replay(row, data, **kwargs):
        inspected.append(data.copy())
        assert data.index.max() < pd.Timestamp(decision, tz='UTC')
        return (), purchased_apex_50k_contracts(1, platform='tradovate')[0]
    monkeypatch.setattr(experiment, 'replay', replay)
    row = {'run_timestamp': '2026-05-31T00:00:00'}
    first, _ = experiment.prior_features(row, frame, decision)
    frame.loc[frame.index >= pd.Timestamp(decision, tz='UTC'), 'Close'] = 1000000
    second, _ = experiment.prior_features(row, frame, decision)
    assert first == second
    pd.testing.assert_frame_equal(inspected[0], inspected[1])


def test_eventual_pass_does_not_become_five_session_pass(monkeypatch):
    decision = date(2026, 7, 1)
    sessions = get_trading_days(decision, decision + timedelta(days=29))
    index = pd.DatetimeIndex([pd.Timestamp(day, tz='UTC') + pd.Timedelta(hours=15) for day in sessions])
    future = pd.DataFrame({'Close': 1}, index=index)
    path = TradePath(sessions[7].toordinal(), 3000., (0., 3000.), 0.)
    monkeypatch.setattr(experiment, 'replay', lambda *a, **k: ((path,), purchased_apex_50k_contracts(1, platform='tradovate')[0]))
    result = experiment.outcome({'parameters': {}}, future.iloc[:0], future, decision)
    assert result['status'] == 'passed'
    assert result['pass5'] is False
    assert result['failure'] is False
    assert result['outcome_end'].startswith('2026-07-31')
