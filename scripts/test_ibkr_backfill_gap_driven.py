#!/usr/bin/env python3
"""Unit tests for the issue #928 gap-driven fetch window (compute_gap_days).

Proves the STRUCTURAL fix: the daily IBKR backfill self-sizes each instrument's
fetch window from its cache gap (now - last cached bar) instead of a fixed
`--days N`, so an outage/skip cluster longer than the old fixed window can still
heal on the first successful run. Covers the fail-safe paths (missing/corrupt/
empty cache -> fixed fallback, never a smaller window) and the clamp bounds.

`compute_gap_days` is a pure function (reads a parquet, does arithmetic) with an
injectable `now`, so these run without a live IB Gateway. `ib_async` is stubbed
into sys.modules so the module import succeeds on any host; pandas is required
(present in the engine venv). Authoritative run — dora's engine venv:
    ~/live/ralph-trades-v3/engine/.venv/bin/python3 \
        scripts/test_ibkr_backfill_gap_driven.py
Exit 0 = all pass, non-zero = failure.
"""
import importlib.util
import inspect
import sys
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent

# --- Stub ib_async so the module import never hard-exits on a host without it.
# compute_gap_days does not touch IB at all; the import guard in ibkr_backfill.py
# only needs the names to exist.
if "ib_async" not in sys.modules:
    _stub = types.ModuleType("ib_async")
    for _name in ("IB", "ContFuture", "Future"):
        setattr(_stub, _name, type(_name, (), {}))
    sys.modules["ib_async"] = _stub

try:
    import pandas as pd
except ImportError:
    print("ERROR: pandas not available — run on the engine venv "
          "(~/live/ralph-trades-v3/engine/.venv/bin/python3)")
    sys.exit(2)


def _load_backfill_module():
    spec = importlib.util.spec_from_file_location(
        "ibkr_backfill_gap_under_test", SCRIPT_DIR / "ibkr_backfill.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


mod = _load_backfill_module()

# Fixed anchor so every case is deterministic. UTC-aware.
NOW = datetime(2026, 7, 6, 18, 30, 0, tzinfo=timezone.utc)


def _write_cache(tmp: Path, symbol: str, last_bar, *, tz="UTC", empty=False):
    """Write a minimal *_stitched.parquet whose last index entry is `last_bar`."""
    path = tmp / f"{symbol}_stitched.parquet"
    if empty:
        df = pd.DataFrame(columns=["Open", "High", "Low", "Close", "Volume"])
        df.index = pd.to_datetime([], utc=(tz == "UTC"))
    else:
        # Build a NAIVE index first (last_bar is tz-aware), then localize per tz.
        prev = (last_bar - timedelta(minutes=1)).replace(tzinfo=None)
        idx = pd.to_datetime([prev, last_bar.replace(tzinfo=None)])
        if tz == "UTC":
            idx = idx.tz_localize(timezone.utc)
        # tz == "naive" -> leave naive
        df = pd.DataFrame(
            {"Open": [1, 1], "High": [1, 1], "Low": [1, 1],
             "Close": [1, 1], "Volume": [1, 1]},
            index=idx,
        )
    df.to_parquet(path)
    return path


# ---- test cases -------------------------------------------------------------

def _run(tmp: Path) -> list[tuple[str, bool, str]]:
    results: list[tuple[str, bool, str]] = []

    def check(name, got, want):
        ok = got == want
        results.append((name, ok, f"got={got!r} want={want!r}"))

    # A fallback sentinel DISTINCT from the floor/clamp bounds so a "returned the
    # fallback" case can never be confused with a "hit the floor/clamp" case.
    FB = 99

    # 1. No cache file -> fixed fallback (fresh instrument path). FB proves it is
    #    the fallback branch, not a coincidental floor/clamp value.
    check("no_cache_returns_fallback",
          mod.compute_gap_days("NOCACHE", FB, now=NOW), FB)

    # 2. Fresh cache (~1-day gap) -> floors to GAP_MIN_WINDOW_DAYS, NOT below the
    #    #927 fixed window: gap-driven is never an under-reach on the happy path.
    #    fallback=FB, so returning the floor (not FB) proves the floor fired.
    _write_cache(tmp, "FRESH", NOW - timedelta(days=1))
    check("fresh_gap_floors_to_min",
          mod.compute_gap_days("FRESH", FB, now=NOW), mod.GAP_MIN_WINDOW_DAYS)

    # 3. Moderate gap (15 days) -> 15 + GAP_OVERLAP_DAYS = 17 (self-sizes UP past
    #    the fixed 7-day floor — the whole point of #928 — but under the max).
    _write_cache(tmp, "MID", NOW - timedelta(days=15))
    check("mid_gap_self_sizes_up",
          mod.compute_gap_days("MID", FB, now=NOW), 15 + mod.GAP_OVERLAP_DAYS)

    # 4. Long gap (60 days) -> clamped to GAP_MAX_WINDOW_DAYS; beyond that the
    #    weekly 365-day re-baseline is the backstop.
    _write_cache(tmp, "LONG", NOW - timedelta(days=60))
    check("long_gap_clamps_to_max",
          mod.compute_gap_days("LONG", FB, now=NOW), mod.GAP_MAX_WINDOW_DAYS)

    # 5. Future-dated last bar (clock skew / corrupt ts) -> ANOMALY, returns the
    #    fixed fallback (FB), NOT the floor — honors the fail-safe invariant
    #    (Forge #928 HIGH). FB != floor proves it took the anomaly path.
    _write_cache(tmp, "FUTURE", NOW + timedelta(days=1))
    check("future_bar_returns_fallback",
          mod.compute_gap_days("FUTURE", FB, now=NOW), FB)

    # 6. Corrupt/unreadable parquet -> fail-safe to fixed fallback (a LARGER
    #    window than under-fetching), never a crash.
    corrupt = tmp / "CORRUPT_stitched.parquet"
    corrupt.write_bytes(b"not a parquet file")
    check("corrupt_cache_returns_fallback",
          mod.compute_gap_days("CORRUPT", FB, now=NOW), FB)

    # 7. Empty dataframe cache -> fallback (no last bar to measure from).
    _write_cache(tmp, "EMPTY", None, empty=True)
    check("empty_cache_returns_fallback",
          mod.compute_gap_days("EMPTY", FB, now=NOW), FB)

    # 8. tz-naive cache index (legacy file) -> localized defensively, computes a
    #    real gap instead of raising offset-naive-vs-aware (graduated tz gotcha).
    _write_cache(tmp, "NAIVE", NOW - timedelta(days=15), tz="naive")
    check("naive_index_computes_not_crashes",
          mod.compute_gap_days("NAIVE", FB, now=NOW), 15 + mod.GAP_OVERLAP_DAYS)

    # 9. Naive `now` argument -> treated as UTC (no crash), same result as aware.
    _write_cache(tmp, "NAIVENOW", NOW - timedelta(days=15))
    naive_now = NOW.replace(tzinfo=None)
    check("naive_now_treated_as_utc",
          mod.compute_gap_days("NAIVENOW", FB, now=naive_now), 15 + mod.GAP_OVERLAP_DAYS)

    # 9b. NaT final index entry (partially-corrupt parquet) -> fallback, and
    #     crucially does NOT raise. A NaT survives read + tz coercion silently,
    #     makes gap_seconds NaN (the `< 0` guard misses it), and math.ceil(nan)
    #     would raise ValueError and abort the WHOLE backfill (run_backfill's loop
    #     has no try/except). Forge #928 re-verify MED.
    nat_df = pd.DataFrame(
        {"Open": [1, 1], "High": [1, 1], "Low": [1, 1], "Close": [1, 1], "Volume": [1, 1]},
        index=pd.to_datetime([NOW.replace(tzinfo=None), pd.NaT]),
    )
    nat_df.to_parquet(tmp / "NATIDX_stitched.parquet")
    try:
        nat_result = mod.compute_gap_days("NATIDX", FB, now=NOW)
    except Exception as e:  # a raise here IS the bug
        nat_result = f"RAISED: {e}"
    check("nat_index_returns_fallback_no_raise", nat_result, FB)

    # 10. run_backfill actually exposes the gap_driven wiring (catch a threading
    #     regression without a live gateway).
    sig = inspect.signature(mod.run_backfill)
    check("run_backfill_has_gap_driven_param",
          "gap_driven" in sig.parameters, True)

    # 11. Bounds sanity: floor < max and overlap >= 1 (a mis-set constant that
    #     inverts the clamp would make every gap collapse to a single value).
    check("bounds_are_sane",
          (mod.GAP_MIN_WINDOW_DAYS < mod.GAP_MAX_WINDOW_DAYS
           and mod.GAP_OVERLAP_DAYS >= 1
           and mod.GAP_MAX_WINDOW_DAYS <= mod.CHUNK_DAYS), True)

    # 12. Loud paths are NOT dead code — capture the module logger and assert the
    #     warning actually fires (a) on a future-dated bar and (b) when the gap
    #     exceeds the ceiling (Forge #928: the interior-hole path must be
    #     detectable, not silent). Uses distinct symbols so cache-read warnings
    #     from earlier corrupt/anomaly cases can't leak in.
    import logging as _logging

    class _Capture(_logging.Handler):
        def __init__(self):
            super().__init__()
            self.msgs: list[str] = []

        def emit(self, record):
            self.msgs.append(record.getMessage())

    cap = _Capture()
    cap.setLevel(_logging.WARNING)
    mod.log.addHandler(cap)
    try:
        cap.msgs.clear()
        _write_cache(tmp, "FUTWARN", NOW + timedelta(days=2))
        mod.compute_gap_days("FUTWARN", FB, now=NOW)
        fut_warned = any("AHEAD of now" in m and "FUTWARN" in m for m in cap.msgs)

        cap.msgs.clear()
        _write_cache(tmp, "HOLEWARN", NOW - timedelta(days=60))
        mod.compute_gap_days("HOLEWARN", FB, now=NOW)
        hole_warned = any("exceeds the daily window ceiling" in m and "HOLEWARN" in m
                          for m in cap.msgs)
    finally:
        mod.log.removeHandler(cap)

    check("future_anomaly_warns", fut_warned, True)
    check("gap_exceeds_ceiling_warns", hole_warned, True)

    return results


def main() -> int:
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        # Point the module's cache dir at our fixture dir.
        mod.CACHE_DIR = tmp
        results = _run(tmp)

    passed = sum(1 for _, ok, _ in results if ok)
    failed = len(results) - passed
    for name, ok, detail in results:
        print(f"{'PASS' if ok else 'FAIL'}  {name}  {'' if ok else detail}")
    print(f"\n{passed}/{len(results)} passed, {failed} failed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
