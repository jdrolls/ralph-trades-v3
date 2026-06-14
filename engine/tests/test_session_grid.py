#!/usr/bin/env python3
"""Unit tests for the session-grid translation fn (#598, engine/src/live/session.py).

Loaded via importlib DIRECT FROM PATH (not `from src.live...`) so the suite is
immune to sibling sys.modules pollution and runs on a depless Mac py3.9 —
session.py is stdlib-only (logging/dataclasses/datetime/zoneinfo).

Covers: every grid name -> SessionConfig with correct ET window, GLOBEX -> None
(no filter), unknown/None -> ValueError (typo never silently becomes RTH),
case-insensitivity, ASIA overnight wrap, DST-correct is_active (summer vs winter),
and a sync check that SESSION_GRID_NAMES matches the migration's CHECK enum.

Run:  python3 engine/tests/test_session_grid.py     (also pytest-collectable)
"""
import importlib.util
import os
import re
from datetime import datetime, time, timezone

_HERE = os.path.dirname(__file__)
_SESSION_PY = os.path.join(_HERE, "..", "src", "live", "session.py")
_MIGRATION = os.path.join(_HERE, "..", "..", "scripts", "migrate_2026-06-13_winners_session_columns.sql")

_spec = importlib.util.spec_from_file_location("_session_under_test", _SESSION_PY)
S = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(S)


def _utc(y, mo, d, h, mi):
    return datetime(y, mo, d, h, mi, tzinfo=timezone.utc)


def test_windowed_names_map_to_expected_et_windows():
    expected = {
        "RTH": (time(9, 30), time(16, 0)),
        "NY_EXT": (time(7, 0), time(17, 0)),
        "LONDON": (time(3, 0), time(11, 30)),
        "OVERLAP": (time(8, 0), time(11, 30)),
        "ASIA": (time(19, 0), time(4, 0)),
    }
    for name, (start_t, end_t) in expected.items():
        cfg = S.session_name_to_config(name)
        assert cfg is not None, name
        assert cfg.start_time == start_t and cfg.end_time == end_t, (name, cfg)
        assert cfg.trading_days == ["Mon", "Tue", "Wed", "Thu", "Fri"]


def test_globex_is_no_filter():
    assert S.session_name_to_config("GLOBEX") is None


def test_unknown_and_none_raise():
    for bad in ("RTHH", "overlap_", "EU", "", "globex24"):
        try:
            S.session_name_to_config(bad)
            assert False, f"{bad!r} should raise"
        except ValueError:
            pass
    try:
        S.session_name_to_config(None)
        assert False, "None should raise"
    except ValueError:
        pass


def test_case_insensitive():
    a = S.session_name_to_config("overlap")
    b = S.session_name_to_config("  OvErLaP ")
    assert a is not None and b is not None
    assert a.start_time == b.start_time == time(8, 0)


def test_asia_overnight_wrap():
    cfg = S.session_name_to_config("ASIA")
    assert cfg.start_time > cfg.end_time  # wrap
    # 19:00 ET (start) active; 03:00 ET active (before end); 12:00 ET inactive.
    assert cfg.is_active(_utc(2026, 6, 15, 23, 0)) is True   # 19:00 EDT
    assert cfg.is_active(_utc(2026, 6, 16, 7, 0)) is True    # 03:00 EDT
    assert cfg.is_active(_utc(2026, 6, 15, 16, 0)) is False  # 12:00 EDT


def test_overlap_is_active_is_dst_correct():
    cfg = S.session_name_to_config("OVERLAP")  # 08:00-11:30 ET
    # Summer EDT (UTC-4): 13:00 UTC = 09:00 ET -> active.
    assert cfg.is_active(_utc(2026, 6, 15, 13, 0)) is True
    # Winter EST (UTC-5): 14:00 UTC = 09:00 ET -> active (proves DST handled).
    assert cfg.is_active(_utc(2026, 1, 15, 14, 0)) is True
    # Summer 11:00 UTC = 07:00 ET -> before window.
    assert cfg.is_active(_utc(2026, 6, 15, 11, 0)) is False


def test_grid_names_match_migration_check():
    """SESSION_GRID_NAMES must equal the names in the migration's CHECK — they are
    two halves of one contract; drift = a silent typo-falls-through-to-RTH hole."""
    assert S.SESSION_GRID_NAMES == ("RTH", "NY_EXT", "LONDON", "OVERLAP", "ASIA", "GLOBEX")
    with open(_MIGRATION, "r") as f:
        sql = f.read()
    m = re.search(r"best_session\s+IN\s*\(([^)]*)\)", sql, re.IGNORECASE | re.DOTALL)
    assert m, "could not find best_session IN (...) in the migration"
    check_names = tuple(re.findall(r"'([A-Z_]+)'", m.group(1)))
    assert set(check_names) == set(S.SESSION_GRID_NAMES), (check_names, S.SESSION_GRID_NAMES)


def _run_all():
    fns = [g for n, g in sorted(globals().items()) if n.startswith("test_") and callable(g)]
    passed = failed = 0
    for fn in fns:
        try:
            fn(); passed += 1; print(f"  ok   {fn.__name__}")
        except Exception as ex:  # noqa: BLE001
            failed += 1; print(f"  FAIL {fn.__name__}: {ex!r}")
    print(f"--- PASS={passed} FAIL={failed}")
    return failed == 0


if __name__ == "__main__":
    raise SystemExit(0 if _run_all() else 1)
