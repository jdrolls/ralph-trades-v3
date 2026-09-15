import numpy as np
import pandas as pd
import pytest

from discovery_timed_paths import build_timed_paths


def _bars():
    # 18:00 ET session boundary: 22:00 UTC -> 23:00 UTC belongs to next session.
    return pd.date_range("2026-01-05 21:59:00+00:00", periods=3, freq="h")


def _trade(reason, points):
    return pd.DataFrame([{
        "EntryTime": _bars()[0], "ExitTime": _bars()[-1],
        "ExitReason": reason, "Profit": points[-1], "MAE": 1.0,
    }])


@pytest.mark.parametrize("reason, final_count", [("TP", 3), ("SL", 2), ("DATA_END", 8)])
def test_actual_vectorized_path_shapes_map_cross_session_points(reason, final_count):
    points = tuple(float(i) for i in range(8 + final_count))
    timed = build_timed_paths(
        _trade(reason, points), _bars(), "cme-globex",
        np.asarray(points), np.asarray([0, len(points)], dtype=np.int64),
        np.asarray([1.0]),
    )[0]
    assert timed.entry_session_day != timed.trade_path.session_day
    kept = len(points) - 4 if reason == "DATA_END" else len(points)
    assert len(timed.point_session_days) == kept
    # The first two bars are in the entry session; the exit bar is in the next one.
    assert timed.point_session_days[:8] == (timed.entry_session_day,) * 8
    expected_final = 4 if reason == "DATA_END" else final_count
    assert timed.point_session_days[8:] == (timed.trade_path.session_day,) * expected_final
    assert timed.closed is (reason != "DATA_END")


def test_rejects_unexplainable_compressed_path():
    with pytest.raises(ValueError, match="path length"):
        build_timed_paths(
            _trade("TP", (1.0,) * 5), _bars(), "cme-globex",
            np.ones(5), np.asarray([0, 5], dtype=np.int64), np.asarray([1.0]),
        )
