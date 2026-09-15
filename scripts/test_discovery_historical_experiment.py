from datetime import date, timedelta
import pandas as pd
import pytest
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


def test_parallel_candidate_jobs_match_sequential_results(monkeypatch):
    import multiprocessing
    from concurrent.futures import ProcessPoolExecutor
    import discovery_historical_experiment as experiment
    frame = pd.DataFrame({'Close': [1.]}, index=pd.to_datetime(['2026-01-01'], utc=True))
    frames = {'NQ': {'calibration': frame, 'holdout': frame, 'outcomes': frame}}
    monkeypatch.setattr(experiment, 'prior_features', lambda row, frame, day: ({'id': row['id']}, {}))
    monkeypatch.setattr(experiment, 'replay', lambda *args, **kwargs: ((), None))
    monkeypatch.setattr(experiment, 'prior_legacy_cash_baseline', lambda *args: {'status': 'unavailable'})
    monkeypatch.setattr(experiment, 'outcome', lambda row, *args: {'id': row['id'], 'status': 'expired'})
    payloads = [(i, {'id': str(i), 'instrument_id': 'NQ', 'strategy_type_id': 'trend', 'parameters': {}}) for i in range(3)]
    experiment._init_worker(frames)
    expected = list(map(experiment._candidate_job, payloads))
    with ProcessPoolExecutor(max_workers=2, mp_context=multiprocessing.get_context('fork'),
                             initializer=experiment._init_worker, initargs=(frames,)) as executor:
        actual = list(executor.map(experiment._candidate_job, payloads))
    assert actual == expected


def test_derived_nullable_session_flags_are_not_reused(tmp_path):
    import discovery_historical_experiment as experiment
    from src.backtest.vectorized import session_close_mask
    path = tmp_path / 'source.parquet'
    frame = pd.DataFrame({'Open': [1., 1.], 'High': [1., 1.], 'Low': [1., 1.],
                          'Close': [1., 1.], 'is_session_close': [False, None]},
        index=pd.to_datetime(['2026-01-05T21:58Z', '2026-01-05T21:59Z']))
    frame.to_parquet(path)
    loaded = experiment.load_frame(path)
    assert 'is_session_close' not in loaded
    assert session_close_mask(loaded).tolist() == [False, True]


def test_source_manifest_attests_each_requested_symbol_and_hash(tmp_path):
    import hashlib
    import json
    paths = {}
    for symbol in ('ES', 'NQ'):
        path = tmp_path / f'{symbol}.parquet'
        frame = pd.DataFrame({'Open': [1.], 'High': [1.], 'Low': [1.], 'Close': [1.]},
                             index=pd.to_datetime(['2026-01-01T00:00Z']))
        frame.to_parquet(path)
        paths[symbol] = {'path': str(path), 'sha256': hashlib.sha256(path.read_bytes()).hexdigest(), 'available': True}
    payload = {'schema': 'historical-source-manifest/v1', 'symbols': {
        symbol: {'available': True, 'calibration': spec, 'holdout': spec, 'outcomes': spec}
        for symbol, spec in paths.items()}}
    manifest = tmp_path / 'sources.json'
    manifest.write_text(json.dumps(payload))
    frames, digest = experiment.load_source_manifest(manifest, ('ES', 'NQ'))
    assert set(frames) == {'ES', 'NQ'} and len(digest) == 64
    payload['symbols']['ES']['available'] = False
    manifest.write_text(json.dumps(payload))
    with pytest.raises(ValueError, match='ES'):
        experiment.load_source_manifest(manifest, ('ES', 'NQ'))
