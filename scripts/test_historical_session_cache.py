from datetime import date, timedelta
from types import SimpleNamespace

import pandas as pd

import discovery_historical_experiment as runner


def _frame(index, value=1.0):
    return pd.DataFrame({"Open": value, "High": value, "Low": value,
                         "Close": value, "Volume": value}, index=index)


def test_cache_key_hashes_complete_normalized_index_and_deduplicates():
    runner._clear_session_set_cache()
    first = pd.date_range("2026-03-06", periods=4, freq="h", tz="America/New_York")
    changed = first.copy().astype("datetime64[ns, America/New_York]")
    changed = changed.insert(2, changed[2] + pd.Timedelta(minutes=1)).delete(3)
    assert first[0] == changed[0] and first[-1] == changed[-1]
    runner._cached_session_set(first, "cme-globex")
    runner._cached_session_set(changed, "cme-globex")
    assert len(runner._SESSION_SET_CACHE) == 2


def test_cache_normalizes_timezone_and_distinguishes_dst():
    runner._clear_session_set_cache()
    utc = pd.date_range("2026-11-01 04:00", periods=5, freq="h", tz="UTC")
    eastern = utc.tz_convert("America/New_York")
    assert runner._cached_session_set(utc, "cme-globex") == runner._cached_session_set(eastern, "cme-globex")
    assert len(runner._SESSION_SET_CACHE) == 1


def test_outcome_preserves_prior_bars_and_excludes_future_beyond_horizon(monkeypatch):
    calendar = "test"
    monkeypatch.setattr(runner, "purchased_apex_50k_contracts",
                        lambda *a, **k: (SimpleNamespace(session_calendar_id=calendar), None))
    monkeypatch.setattr(runner, "trading_session_ordinals",
                        lambda index, _calendar: pd.Series([x.date().toordinal() for x in pd.DatetimeIndex(index)],
                                                           index=getattr(index, "index", index)))
    monkeypatch.setattr(runner, "get_trading_days",
                        lambda start, end: [start])
    seen = {}
    monkeypatch.setattr(runner, "replay", lambda row, frame, **kwargs: (seen.setdefault("frame", frame),
                                                                          SimpleNamespace())[0:2])
    from src.core.evaluation_quality import DeadlineProbability
    quality = SimpleNamespace(starts=[SimpleNamespace(status="expired", max_drawdown=0)],
                              deadlines=[DeadlineProbability(deadline_trading_sessions=n,
                                                             observed_count=1, passed_count=0,
                                                             censored_count=0, lower_bound=0,
                                                             upper_bound=0)
                                         for n in (3, 5, 10)])
    monkeypatch.setattr(runner, "evaluate_quality", lambda *a, **k: quality)
    decision = date(2026, 4, 20)
    known_idx = pd.DatetimeIndex(["2026-04-19 12:00"], tz="UTC")
    future_idx = pd.DatetimeIndex(["2026-04-20 12:00", "2026-05-19 12:00",
                                   "2026-05-20 12:00", "2026-06-01 12:00"], tz="UTC")
    row = {"instrument_id": "NQ.v.0", "parameters": {"contract_size": 1}}
    runner._clear_session_set_cache()
    runner.outcome(row, _frame(known_idx, 1), _frame(future_idx, 2), decision)
    assert list(seen["frame"].index) == [known_idx[0], *future_idx[:2]]


def test_cache_normalizes_timestamp_storage_units():
    runner._clear_session_set_cache()
    index = pd.date_range("2026-04-20T15:00Z", periods=3, freq="D")
    assert runner._cached_session_set(index.as_unit("ns"), "cme-globex") == runner._cached_session_set(index.as_unit("us"), "cme-globex")
    assert len(runner._SESSION_SET_CACHE) == 1
