"""#813 — DataLoader reads the IBKR-backfill cache parquet directly when no
NinjaTrader ``*_1min.txt`` source files are present.

On ralph-live (post-#743) the NT ``.txt`` exports were Syncthing-only and are no
longer in the code path; ``scripts/ibkr_backfill.py`` writes the stitched parquet
directly to ``nt_exports/cache/``. Pre-fix ``_load_from_nt_exports`` returned empty
the moment no ``.txt`` source matched — before consulting the cache — so the
freshly-filled cache was unreachable and ``rebacktest_winners.py`` failed
``data_not_found`` for every symbol. These pin the new no-source cache-load path.
"""
import importlib.util
import os
import sys

# Pollution immunity (#507/#564 class): a sibling test (test_bar_export_alert) mocks
# pandas/numpy in ``sys.modules`` at import. Drop any MagicMock stand-ins (numpy
# first, then pandas, including cached submodules) so this parquet-I/O test imports
# the REAL packages regardless of collection order. Real already-imported modules
# are left untouched.
for _name in ("numpy", "pandas"):
    for _k in [k for k in list(sys.modules) if k == _name or k.startswith(_name + ".")]:
        _m = sys.modules.get(_k)
        if _m is not None and type(_m).__module__ == "unittest.mock":
            del sys.modules[_k]

import pandas as pd  # noqa: E402

# ``src/data`` has no ``__init__.py`` (namespace package), and a top-level ``data``
# import collides with the runtime ``engine/data/`` dir — so ``from src.data.loader``
# only resolves under the full editable-install tree, not an isolated test run.
# loader.py imports only stdlib + third-party (no package-relative imports), so load
# it directly from its file path; this exercises the real (modified) source in any
# context, isolated or full-suite.
_LOADER_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src", "data", "loader.py"
)
_spec = importlib.util.spec_from_file_location("ralph_loader_under_test_813", _LOADER_PATH)
_loader_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_loader_mod)
DataLoader = _loader_mod.DataLoader


def _loader_with_nt_dir(nt_dir):
    """A DataLoader whose ``nt_exports_dir`` points at a test tree. ``__new__``
    bypasses ``__init__``; ``_load_from_nt_exports`` only reads ``nt_exports_dir``."""
    ldr = DataLoader.__new__(DataLoader)
    ldr.nt_exports_dir = nt_dir
    return ldr


def _write_cache_parquet(nt_dir, symbol, rows=3):
    cache = nt_dir / "cache"
    cache.mkdir(parents=True, exist_ok=True)
    idx = pd.date_range("2026-06-30 13:30", periods=rows, freq="1min", tz="UTC")
    df = pd.DataFrame(
        {
            "Open": [59.7] * rows,
            "High": [59.7] * rows,
            "Low": [59.7] * rows,
            "Close": [59.7] * rows,
            "Volume": [10] * rows,
        },
        index=idx,
    )
    df.to_parquet(cache / f"{symbol}_stitched.parquet")
    return df


def test_loads_cache_parquet_when_no_txt_source(tmp_path):
    """The #813 fix: no ``*_1min.txt`` source files but a backfill-written
    ``cache/MCL_stitched.parquet`` exists -> load it directly (non-empty)."""
    nt = tmp_path / "nt_exports"
    nt.mkdir()
    _write_cache_parquet(nt, "MCL", rows=4)
    ldr = _loader_with_nt_dir(nt)
    out = ldr._load_from_nt_exports("MCL")
    assert not out.empty
    assert len(out) == 4
    assert abs(out["Close"].iloc[-1] - 59.7) < 1e-9


def test_no_txt_and_no_cache_returns_empty(tmp_path):
    """No source AND no cache -> empty (legacy behaviour preserved)."""
    nt = tmp_path / "nt_exports"
    (nt / "cache").mkdir(parents=True)
    ldr = _loader_with_nt_dir(nt)
    assert ldr._load_from_nt_exports("MCL").empty


def test_corrupt_cache_no_source_fails_closed(tmp_path):
    """A present-but-corrupt canonical cache must not fall through to another
    historical data plane as though the stitched cache were merely absent."""
    nt = tmp_path / "nt_exports"
    cache = nt / "cache"
    cache.mkdir(parents=True)
    (cache / "MCL_stitched.parquet").write_bytes(b"not a parquet")
    ldr = _loader_with_nt_dir(nt)
    import pytest

    with pytest.raises(_loader_mod.SourceSnapshotError, match="unreadable stitched cache"):
        ldr._load_from_nt_exports("MCL")


def test_nonexistent_nt_dir_returns_empty(tmp_path):
    """Missing nt_exports dir -> empty (unchanged early return)."""
    ldr = _loader_with_nt_dir(tmp_path / "missing")
    assert ldr._load_from_nt_exports("MCL").empty


def test_txt_source_present_uses_fresh_cache_fast_path(tmp_path):
    """Regression for the moved-up cache_dir/cache_path assignments (#813): when a
    .txt source file IS present and the cache parquet is FRESHER than it, the existing
    fast cache-hit path still fires and returns the cached frame — i.e. the `matches`
    non-empty branch is unchanged by this fix."""
    import os

    nt = tmp_path / "nt_exports"
    nt.mkdir()
    # A .txt source so `matches` is non-empty (content irrelevant on the fast path).
    txt = nt / "MCL_06-26_1min.txt"
    txt.write_text("20260630 133000;59.7;59.7;59.7;59.7;10\n")
    _write_cache_parquet(nt, "MCL", rows=5)
    cache_path = nt / "cache" / "MCL_stitched.parquet"
    # Cache strictly newer than the source -> freshness check takes the fast cache hit.
    os.utime(txt, (1_000_000, 1_000_000))
    os.utime(cache_path, (2_000_000, 2_000_000))
    ldr = _loader_with_nt_dir(nt)
    out = ldr._load_from_nt_exports("MCL")
    assert not out.empty
    assert len(out) == 5  # the 5-row cached frame, NOT a stitch of the 1-row txt
