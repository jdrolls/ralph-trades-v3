#!/usr/bin/env python3
"""Unit tests for engine/scripts/concurrency_harness.py (issue #407).

Synthetic fixtures only — no DB, no broker. Covers the grouping heuristic,
per-group metrics, N-bucket aggregation + drop detection, and the
serial-vs-concurrent dispatch benchmark math.

Run:
    pytest engine/scripts/test_concurrency_harness.py -q
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

import importlib.util
import os
import sys

# Load the sibling module by path so the test runs regardless of sys.path /
# package layout (engine/scripts is not an importable package).
_HERE = os.path.dirname(os.path.abspath(__file__))
_SPEC = importlib.util.spec_from_file_location(
    "concurrency_harness", os.path.join(_HERE, "concurrency_harness.py")
)
ch = importlib.util.module_from_spec(_SPEC)
assert _SPEC and _SPEC.loader
# Register in sys.modules BEFORE exec so @dataclass's type resolution
# (dataclasses._is_type → sys.modules.get(cls.__module__)) doesn't hit None.
sys.modules["concurrency_harness"] = ch
_SPEC.loader.exec_module(ch)


BASE = datetime(2026, 5, 28, 14, 16, 0)


def _order(
    sim_account_id: int,
    created_offset_s: float,
    *,
    winner_id: str = "w1",
    action: str = "Sell",
    fill_price: float | None = None,
    roundtrip_s: float = 2.0,
    tick_size: float | None = 0.01,
    signal_reason: str = "entry_short (bars_ago=1)",
) -> "ch.OrderRow":
    created = BASE + timedelta(seconds=created_offset_s)
    filled = created + timedelta(seconds=roundtrip_s) if fill_price is not None else None
    return ch.OrderRow(
        winner_id=winner_id,
        codename="Alpha Monk-1ebd",
        instrument="CL",
        strategy_type="Donchian Breakout",
        sim_account_id=sim_account_id,
        order_id=sim_account_id * 100 + int(created_offset_s),
        action=action,
        signal_reason=signal_reason,
        created_at=created,
        filled_at=filled,
        avg_fill_price=fill_price,
        status="Filled" if fill_price is not None else "Working",
        tick_size=tick_size,
    )


# --------------------------------------------------------------------------- grouping


def test_group_orders_clusters_same_signal_within_window():
    # Four accounts firing the same signal within ~9 seconds.
    rows = [
        _order(3, 0.0, fill_price=88.98),
        _order(9, 3.0, fill_price=88.95),
        _order(12, 6.0, fill_price=88.92),
        _order(16, 9.0, fill_price=88.93),
    ]
    groups = ch.group_orders(rows, window_seconds=120.0)
    assert len(groups) == 1
    g = groups[0]
    assert g.n_accounts == 4
    assert g.action == "Sell"


def test_group_orders_splits_on_window_gap():
    # Two signals far apart in time → two groups.
    rows = [
        _order(3, 0.0, fill_price=88.98),
        _order(9, 4.0, fill_price=88.95),
        _order(3, 600.0, fill_price=89.50),   # +10 min → new signal
        _order(9, 603.0, fill_price=89.48),
    ]
    groups = ch.group_orders(rows, window_seconds=120.0)
    assert len(groups) == 2
    assert all(g.n_accounts == 2 for g in groups)


def test_group_orders_separates_buy_and_sell():
    rows = [
        _order(3, 0.0, action="Buy", fill_price=90.93),
        _order(9, 2.0, action="Sell", fill_price=90.92),
    ]
    groups = ch.group_orders(rows, window_seconds=120.0)
    # Different actions never group together even if simultaneous.
    assert len(groups) == 2
    assert {g.action for g in groups} == {"Buy", "Sell"}


# --------------------------------------------------------------------------- metrics


def test_dispatch_spread_seconds():
    rows = [_order(3, 0.0), _order(9, 5.0), _order(12, 12.0)]
    g = ch.group_orders(rows, window_seconds=120.0)[0]
    assert g.dispatch_spread_s() == 12.0


def test_fill_spread_ticks_uses_tick_size():
    # 90.95 vs 90.92 = 0.03 price; CL tick 0.01 → 3 ticks.
    rows = [
        _order(3, 0.0, fill_price=90.95),
        _order(9, 3.0, fill_price=90.92),
    ]
    g = ch.group_orders(rows, window_seconds=120.0)[0]
    assert abs(g.fill_spread_price() - 0.03) < 1e-9
    assert abs(g.fill_spread_ticks() - 3.0) < 1e-9


def test_fill_spread_none_when_under_two_fills():
    rows = [_order(3, 0.0, fill_price=90.95), _order(9, 3.0, fill_price=None)]
    g = ch.group_orders(rows, window_seconds=120.0)[0]
    assert g.fill_spread_price() is None
    assert g.fill_spread_ticks() is None


def test_roundtrips_seconds():
    rows = [_order(3, 0.0, fill_price=90.95, roundtrip_s=2.0),
            _order(9, 3.0, fill_price=90.92, roundtrip_s=4.0)]
    g = ch.group_orders(rows, window_seconds=120.0)[0]
    assert sorted(g.roundtrips_s()) == [2.0, 4.0]


# --------------------------------------------------------------------------- aggregation + drops


def test_summarize_by_n_buckets_and_drop_detection():
    # One full 4-account signal, and one signal where only 2 of 4 fired (drop).
    full = [
        _order(3, 0.0, fill_price=88.98),
        _order(9, 3.0, fill_price=88.95),
        _order(12, 6.0, fill_price=88.92),
        _order(16, 9.0, fill_price=88.93),
    ]
    partial = [
        _order(3, 600.0, fill_price=89.50),
        _order(9, 603.0, fill_price=89.49),
    ]
    groups = ch.group_orders(full + partial, window_seconds=120.0)
    summary = ch.summarize_by_n(groups, deploy_counts={"w1": 4})

    by_n = {row["n_accounts"]: row for row in summary["by_n"]}
    assert 4 in by_n and 2 in by_n
    assert by_n[4]["groups"] == 1
    assert by_n[4]["max_fill_spread_ticks"] == 6.0  # 88.98 - 88.92 = 0.06 → 6 ticks

    # The 2-of-4 signal is flagged as a drop.
    drops = summary["dropped_signals"]
    assert len(drops) == 1
    assert drops[0]["fired_accounts"] == 2
    assert drops[0]["deployed_accounts"] == 4
    assert drops[0]["dropped"] == 2


def test_single_account_groups_excluded_from_buckets():
    rows = [_order(3, 0.0, fill_price=90.0)]
    groups = ch.group_orders(rows, window_seconds=120.0)
    summary = ch.summarize_by_n(groups, deploy_counts={"w1": 1})
    assert summary["by_n"] == []


def test_percentile_nearest_rank():
    assert ch._percentile([], 95) is None
    assert ch._percentile([5.0], 95) == 5.0
    assert ch._percentile([1.0, 2.0, 3.0, 4.0], 95) == 4.0
    assert ch._percentile([1.0, 2.0, 3.0, 4.0], 50) in (2.0, 3.0)


# --------------------------------------------------------------------------- bench-dispatch math


def test_serial_dispatch_spread_grows_with_k():
    # latency 50ms; serial spread ≈ (K-1) * latency.
    latency = 0.05
    s2 = ch._spread(asyncio.run(ch._dispatch_serial(2, latency)))
    s8 = ch._spread(asyncio.run(ch._dispatch_serial(8, latency)))
    assert s8 > s2
    # ~ (K-1)*latency with generous tolerance for scheduler jitter.
    assert s8 == 0.0 or s8 > 0.05 * 5


def test_concurrent_dispatch_spread_near_zero():
    latency = 0.05
    spread = ch._spread(asyncio.run(ch._dispatch_concurrent(16, latency)))
    # All 16 fire concurrently; spread is scheduler jitter, far below one latency.
    assert spread < latency


def test_concurrent_beats_serial_spread():
    latency = 0.02
    serial = ch._spread(asyncio.run(ch._dispatch_serial(16, latency)))
    concurrent = ch._spread(asyncio.run(ch._dispatch_concurrent(16, latency)))
    assert concurrent < serial


def test_run_bench_dispatch_shape():
    class _Args:
        latency_ms = 20.0
        k_values = [2, 4]
    out = ch.run_bench_dispatch(_Args())
    assert out["meta"]["latency_ms"] == 20.0
    assert [r["k"] for r in out["by_k"]] == [2, 4]
    for r in out["by_k"]:
        assert r["serial_dispatch_spread_s"] >= r["concurrent_dispatch_spread_s"]


def test_parse_k_values():
    assert ch._parse_k_values("2,4,8") == [2, 4, 8]
    assert ch._parse_k_values("3") == [3]


# --------------------------------------------------------------------------- F1: loud-on-empty


def test_measure_existing_warns_on_empty_db(monkeypatch, capsys):
    # No duplicate winners → must emit a loud, distinguishable warning, not a
    # silent "no divergence" (issue #407 review F1).
    monkeypatch.setattr(ch, "fetch_orders", lambda days: ([], {}))

    class _Args:
        days = 7
        window_seconds = 120.0

    summary = ch.run_measure_existing(_Args())
    assert summary["warnings"], "empty DB result must produce a warning"
    assert "duplicate-winner" in summary["warnings"][0]
    assert "WARNING" in capsys.readouterr().err


def test_measure_existing_warns_on_orders_but_no_groups(monkeypatch, capsys):
    # Duplicate winners exist and orders exist, but none cluster into a
    # multi-account group → distinct warning, distinct from the empty-DB case.
    one_order = [_order(3, 0.0, fill_price=90.0)]
    monkeypatch.setattr(ch, "fetch_orders", lambda days: (one_order, {"w1": 4}))

    class _Args:
        days = 7
        window_seconds = 120.0

    summary = ch.run_measure_existing(_Args())
    assert summary["warnings"]
    assert "multi-account signal groups" in summary["warnings"][0]
    assert "WARNING" in capsys.readouterr().err


def test_measure_existing_no_warning_on_healthy(monkeypatch, capsys):
    healthy = [
        _order(3, 0.0, fill_price=88.98),
        _order(9, 3.0, fill_price=88.92),
    ]
    monkeypatch.setattr(ch, "fetch_orders", lambda days: (healthy, {"w1": 2}))

    class _Args:
        days = 7
        window_seconds = 120.0

    summary = ch.run_measure_existing(_Args())
    assert summary["warnings"] == []
    assert "WARNING" not in capsys.readouterr().err
