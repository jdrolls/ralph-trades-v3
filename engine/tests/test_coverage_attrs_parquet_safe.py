"""Issue #1845: coverage-provenance attrs must be JSON-safe so daily bar
exports survive ``DataFrame.to_parquet``.

``attach_cme_coverage_provenance`` used to store ``pd.Timestamp`` objects in
``DataFrame.attrs`` (``coverage_session_windows`` / ``known_feed_gaps``).
``to_parquet`` serializes attrs into the parquet key-value metadata, and one
Timestamp in there raises ``TypeError: Object of type Timestamp is not JSON
serializable`` — every daily bar export failed from 2026-09-08 23:57 UTC
onward (158,646 ``daily_bar_export_failed`` lines on 09-09 alone; zero
parquets written for any instrument), and because the exported-today marker
sat after the failing write, the export re-armed every ~2s and re-fired the
bar_export_short_rollup alert 7,760 times in 2 days.

Pinned here:

- attrs are ``json.dumps``-able after attach (the exact production TypeError)
- a frame carrying provenance attrs round-trips through parquet
- attach is idempotent and self-heals legacy Timestamp-form values
- string-form attrs feed ``resample_ohlcv_with_coverage`` identically to the
  old Timestamp-form inputs (consumer compatibility)
"""

import asyncio
import json
import logging
import sys
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

# --- Pollution immunity (graduated sibling-pollution gotcha) --------------
# Sibling files (test_bar_export_alert.py et al.) stub pandas/numpy with
# MagicMock at import time; alphabetically earlier files win under full-suite
# collection. Only evict modules that are ACTUALLY MagicMock stubs.
def _is_stub(_name):
    _m = sys.modules.get(_name)
    return _m is not None and isinstance(_m, MagicMock)


if _is_stub("pandas") or _is_stub("numpy"):
    for _name in list(sys.modules):
        if (
            _name in ("pandas", "numpy")
            or _name.startswith("pandas.")
            or _name.startswith("numpy.")
        ) and isinstance(sys.modules.get(_name), MagicMock):
            del sys.modules[_name]
import pandas as pd  # noqa: E402  (real: already-real or freshly re-imported)

from src.data.resampling import (  # noqa: E402
    attach_cme_coverage_provenance,
    resample_ohlcv_with_coverage,
)


def _bars_ending_at(last_utc: datetime, periods: int = 5) -> pd.DataFrame:
    idx = pd.date_range(end=last_utc, periods=periods, freq="1min")
    return pd.DataFrame(
        {"Open": 1.0, "High": 1.0, "Low": 1.0, "Close": 1.0, "Volume": 1},
        index=idx,
    )


def _attached_frame() -> pd.DataFrame:
    df = _bars_ending_at(datetime(2026, 9, 9, 18, 19))
    gaps = [
        (datetime(2026, 9, 9, 17, 0), datetime(2026, 9, 9, 17, 3)),
    ]
    return attach_cme_coverage_provenance(df, "ZS.v.0", known_feed_gaps=gaps)


class TestAttrsAreJsonSafe:
    def test_attrs_json_dumps_after_attach(self):
        """The exact production failure: json.dumps(attrs) raised
        TypeError on a pd.Timestamp. Must succeed post-attach."""
        df = _attached_frame()
        encoded = json.dumps(df.attrs)  # must not raise
        assert "coverage_session_windows" in encoded
        assert "known_feed_gaps" in encoded

    def test_session_windows_are_iso_string_pairs(self):
        df = _attached_frame()
        windows = df.attrs["coverage_session_windows"]
        assert isinstance(windows, list) and windows
        for pair in windows:
            assert isinstance(pair, list) and len(pair) == 2
            assert all(isinstance(v, str) for v in pair)
            # parseable back to a timestamp
            pd.Timestamp(pair[0])
            pd.Timestamp(pair[1])

    def test_known_feed_gaps_are_iso_string_pairs(self):
        df = _attached_frame()
        gaps = df.attrs["known_feed_gaps"]
        assert gaps == [["2026-09-09T17:00:00", "2026-09-09T17:03:00"]]

    def test_to_parquet_round_trip_with_provenance(self, tmp_path):
        """End-to-end through the REAL parquet writer — the exact statement
        that raised 158k times per evening in production."""
        df = _attached_frame()
        path = tmp_path / "20260909_ZS.parquet"
        df.to_parquet(path)  # must not raise
        rt = pd.read_parquet(path)
        assert rt.attrs["coverage_instrument_id"] == "ZS.v.0"
        assert rt.attrs["known_feed_gaps"] == [
            ["2026-09-09T17:00:00", "2026-09-09T17:03:00"]
        ]


class TestAttachIdempotentAndSelfHealing:
    def test_attach_twice_is_idempotent(self):
        gaps = [(datetime(2026, 9, 9, 17, 0), datetime(2026, 9, 9, 17, 3))]
        df = _bars_ending_at(datetime(2026, 9, 9, 18, 19))
        attach_cme_coverage_provenance(df, "ZS.v.0", known_feed_gaps=gaps)
        once = json.dumps(df.attrs, sort_keys=True)
        attach_cme_coverage_provenance(df, "ZS.v.0", known_feed_gaps=gaps)
        assert json.dumps(df.attrs, sort_keys=True) == once

    def test_legacy_timestamp_form_is_healed(self):
        """A frame carrying the OLD non-JSON-safe values (in-memory producer
        or parquet written by older code) must come out JSON-safe."""
        df = _bars_ending_at(datetime(2026, 9, 9, 18, 19))
        df.attrs["coverage_instrument_id"] = "ZS.v.0"
        df.attrs["coverage_session_windows"] = [
            (pd.Timestamp("2026-09-08 22:00:00"), pd.Timestamp("2026-09-09 21:00:00"))
        ]
        attach_cme_coverage_provenance(df, "ZS.v.0")
        json.dumps(df.attrs)  # must not raise

    def test_corrupt_session_windows_falls_back_to_recompute(self):
        df = _bars_ending_at(datetime(2026, 9, 9, 18, 19))
        df.attrs["coverage_instrument_id"] = "ZS.v.0"
        df.attrs["coverage_session_windows"] = [("garbage", "nonsense")]
        attach_cme_coverage_provenance(df, "ZS.v.0")
        windows = df.attrs["coverage_session_windows"]
        assert windows and all(isinstance(v, str) for pair in windows for v in pair)


class TestConsumerCompatibility:
    def test_resample_accepts_string_attrs_like_timestamp_attrs(self):
        """resample_ohlcv_with_coverage receives attrs values straight from
        df.attrs (executor.py / loader.py). String pairs must produce the
        same coverage outcome as the old Timestamp pairs."""
        df = _bars_ending_at(datetime(2026, 9, 9, 18, 19), periods=10)
        ts_form = resample_ohlcv_with_coverage(
            df,
            "5m",
            label="right",
            closed="left",
            session_windows=[
                (pd.Timestamp("2026-09-09 13:00:00"), pd.Timestamp("2026-09-09 21:00:00"))
            ],
            known_feed_gaps=[(pd.Timestamp("2026-09-09 18:10:00"), pd.Timestamp("2026-09-09 18:13:00"))],
        )
        str_form = resample_ohlcv_with_coverage(
            df,
            "5m",
            label="right",
            closed="left",
            session_windows=[["2026-09-09T13:00:00", "2026-09-09T21:00:00"]],
            known_feed_gaps=[["2026-09-09T18:10:00", "2026-09-09T18:13:00"]],
        )
        assert ts_form.attrs["coverage_summary"] == str_form.attrs["coverage_summary"]
