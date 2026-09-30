"""Issue #654 — event-driven fill detection via nt_executions DB polling.

Tests cover the three detection paths inside _fast_poll_after_send:

  1. DB path wins  — _lookup_broker_fill_price_since (forward-only) returns a price
     within the first delay window (200 ms intervals, via asyncio.to_thread); CT REST
     is never called for that window.  The forward-only helper prevents stale-fill
     phantom detection on fast-close/fast-reopen cycles (code-reviewer HIGH, Forge HIGH).
  2. CT REST wins  — DB never finds a fill; the legacy get_positions() path detects
     the fill as before; detect_method=ct_rest is logged.
  3. DB disabled   — ralph_event_driven_fills=False; only the full-delay CT REST
     path fires (legacy behaviour preserved verbatim).

The bracket-atomicity probe is also covered:

  4. Fast exit within 10 s window — gap_ms logged.
  5. No exit fill within 10 s   — debug-only no_exit_fill log, no error.
  6. Pending already resolved    — fast-poll exits silently.

All tests use ExitStack to nest patches and a real-asyncio-sleep wrapper to avoid
the recursive-mock trap.
"""

import asyncio
import logging
from contextlib import ExitStack
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from src.live.executor import StrategyExecutor

# Capture the real asyncio.sleep ONCE at import time so our wrapper can call
# it without re-entering the patch (which would cause infinite recursion).
_real_asyncio_sleep = asyncio.sleep


async def _instant_sleep(_delay):
    """Yield once to the event loop without real delay."""
    await _real_asyncio_sleep(0)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _executor():
    ex = StrategyExecutor.__new__(StrategyExecutor)
    ex._pending_orders = []
    ex._consecutive_failures = {}
    return ex


def _strategy(sid=42, account="SimRalph-1"):
    s = MagicMock()
    s.id = sid
    s.broker_account_name = account
    s.instrument_id = "ES.v.0"
    s.follower_accounts = []
    return s


def _pending(strategy, instrument="ES.v.0", action="Buy", placed_at=None):
    placed_at = placed_at or datetime(2026, 6, 16, 14, 0, 0)
    return {
        "order_db_id": 9001,
        "tradovate_order_id": 0,
        "strategy": strategy,
        "action": action,
        "quantity": 1,
        "placed_at": placed_at,
        "broker": "crosstrade",
        "instrument": instrument,
    }


def _settings_with(event_driven=True):
    s = MagicMock()
    s.ralph_event_driven_fills = event_driven
    return s


def _apply_noop_post_fill(stack: ExitStack):
    """Enter all post-fill side-effect no-ops into the given ExitStack."""
    stack.enter_context(patch.object(StrategyExecutor, "_update_order_fill"))
    stack.enter_context(patch.object(StrategyExecutor, "_record_fill"))
    stack.enter_context(patch.object(StrategyExecutor, "_create_position"))
    stack.enter_context(
        patch.object(StrategyExecutor, "_try_save_bracket_order_ids", new_callable=AsyncMock)
    )
    stack.enter_context(
        patch.object(StrategyExecutor, "_measure_bracket_atomicity", new_callable=AsyncMock)
    )
    stack.enter_context(
        patch.object(
            StrategyExecutor, "_lookup_broker_fill_time",
            return_value="2026-06-16T14:00:00",
        )
    )


# ---------------------------------------------------------------------------
# 1. DB path wins — fill detected in nt_executions before CT REST poll
# ---------------------------------------------------------------------------

def test_db_path_wins_ct_rest_never_called():
    """DB poll detects fill within first delay window; CT REST get_positions() skipped."""
    ex = _executor()
    strategy = _strategy()
    p = _pending(strategy)
    ex._pending_orders.append(p)
    ex._consecutive_failures[strategy.id] = 0

    ct_mock = AsyncMock(return_value=[])

    with ExitStack() as stack:
        stack.enter_context(patch("src.config.get_settings", return_value=_settings_with(True)))
        # New forward-only detection helper (not the backward-window _lookup_broker_entry_fill_price).
        stack.enter_context(
            patch.object(StrategyExecutor, "_lookup_broker_fill_price_since", return_value=21050.25)
        )
        stack.enter_context(
            patch.object(StrategyExecutor, "_resolve_entry_fill_price", return_value=(21050.25, "broker"))
        )
        # The orchestration fixture stands in for a successful exact native
        # order/account/root/quantity/time preflight; SQL-level identity and
        # ambiguity cases are covered by the PostgreSQL attribution suite.
        preflight = stack.enter_context(patch.object(
            StrategyExecutor, "_preflight_ct_entry_booking",
            return_value={"ok": True, "already_recorded": False, "already_owned": False},
        ))
        update_order = stack.enter_context(patch.object(StrategyExecutor, "_update_order_fill"))
        record_fill = stack.enter_context(patch.object(StrategyExecutor, "_record_fill"))
        create_position = stack.enter_context(patch.object(StrategyExecutor, "_create_position"))
        stack.enter_context(patch("asyncio.sleep", side_effect=_instant_sleep))
        stack.enter_context(
            patch.object(StrategyExecutor, "_try_save_bracket_order_ids", new_callable=AsyncMock)
        )
        stack.enter_context(
            patch.object(StrategyExecutor, "_measure_bracket_atomicity", new_callable=AsyncMock)
        )
        stack.enter_context(patch.object(
            StrategyExecutor, "_lookup_broker_fill_time",
            return_value="2026-06-16T14:00:00",
        ))
        ex.ct_trader = MagicMock()
        ex.ct_trader.get_positions = ct_mock
        asyncio.run(ex._fast_poll_after_send(p))

    ct_mock.assert_not_called()
    assert p not in ex._pending_orders
    preflight.assert_called_once_with(strategy, p, 21050.25, "2026-06-16T14:00:00")
    update_order.assert_called_once_with(
        9001, fill_price=21050.25, quantity=1, fill_timestamp="2026-06-16T14:00:00",
    )
    record_fill.assert_called_once_with(
        9001, 21050.25, 1, "2026-06-16T14:00:00",
    )
    create_position.assert_called_once_with(
        strategy, p, 21050.25, "2026-06-16T14:00:00",
    )


def test_db_path_logs_detect_method_db(caplog):
    """fast_poll_entry_fill_detected log includes detect_method=db and db_poll_count."""
    ex = _executor()
    strategy = _strategy()
    p = _pending(strategy)
    ex._pending_orders.append(p)
    ex._consecutive_failures[strategy.id] = 0

    with ExitStack() as stack:
        stack.enter_context(patch("src.config.get_settings", return_value=_settings_with(True)))
        stack.enter_context(
            patch.object(StrategyExecutor, "_lookup_broker_fill_price_since", return_value=21050.25)
        )
        stack.enter_context(
            patch.object(StrategyExecutor, "_resolve_entry_fill_price", return_value=(21050.25, "broker"))
        )
        stack.enter_context(patch("asyncio.sleep", side_effect=_instant_sleep))
        _apply_noop_post_fill(stack)
        stack.enter_context(caplog.at_level(logging.INFO, logger="src.live.executor"))
        ex.ct_trader = MagicMock()
        ex.ct_trader.get_positions = AsyncMock(return_value=[])
        asyncio.run(ex._fast_poll_after_send(p))

    assert any("detect_method=db" in r.message for r in caplog.records)
    assert any("db_poll_count=" in r.message for r in caplog.records)


# ---------------------------------------------------------------------------
# 2. CT REST observes a position, but without native attribution it cannot book
# ---------------------------------------------------------------------------

def test_ct_rest_position_without_native_identity_stays_pending():
    """CT account/instrument aggregate data cannot attribute the entry trip."""
    ex = _executor()
    strategy = _strategy()
    p = _pending(strategy)
    ex._pending_orders.append(p)
    ex._consecutive_failures[strategy.id] = 0

    ct_pos = SimpleNamespace(instrument="ES 06-26", avg_price=21050.25)
    ct_mock = AsyncMock(return_value=[ct_pos])

    with ExitStack() as stack:
        stack.enter_context(patch("src.config.get_settings", return_value=_settings_with(True)))
        stack.enter_context(
            patch.object(StrategyExecutor, "_lookup_broker_fill_price_since", return_value=0.0)
        )
        stack.enter_context(
            patch.object(StrategyExecutor, "_resolve_entry_fill_price", return_value=(21050.25, "ct"))
        )
        stack.enter_context(patch("asyncio.sleep", side_effect=_instant_sleep))
        _apply_noop_post_fill(stack)
        stack.enter_context(
            patch.object(StrategyExecutor, "_lookup_broker_fill_time", return_value="")
        )
        ex.ct_trader = MagicMock()
        ex.ct_trader.get_positions = ct_mock
        asyncio.run(ex._fast_poll_after_send(p))

    ct_mock.assert_called()
    assert p in ex._pending_orders


def test_ct_rest_wins_logs_detect_method_ct_rest_with_poll_count(caplog):
    """CT REST path logs detect_method=ct_rest with db_poll_count ≥ 1."""
    ex = _executor()
    strategy = _strategy()
    p = _pending(strategy)
    ex._pending_orders.append(p)
    ex._consecutive_failures[strategy.id] = 0

    ct_pos = SimpleNamespace(instrument="ES 06-26", avg_price=21050.25)

    with ExitStack() as stack:
        stack.enter_context(patch("src.config.get_settings", return_value=_settings_with(True)))
        stack.enter_context(
            patch.object(StrategyExecutor, "_lookup_broker_fill_price_since", return_value=0.0)
        )
        stack.enter_context(
            patch.object(StrategyExecutor, "_resolve_entry_fill_price", return_value=(21050.25, "ct"))
        )
        stack.enter_context(patch("asyncio.sleep", side_effect=_instant_sleep))
        _apply_noop_post_fill(stack)
        stack.enter_context(
            patch.object(StrategyExecutor, "_lookup_broker_fill_time", return_value="")
        )
        stack.enter_context(caplog.at_level(logging.INFO, logger="src.live.executor"))
        ex.ct_trader = MagicMock()
        ex.ct_trader.get_positions = AsyncMock(return_value=[ct_pos])
        asyncio.run(ex._fast_poll_after_send(p))

    ct_log = next(
        (r for r in caplog.records if "detect_method=ct_rest" in r.message), None
    )
    assert ct_log is not None, "Expected detect_method=ct_rest log line"
    count_token = next(t for t in ct_log.message.split() if t.startswith("db_poll_count="))
    assert int(count_token.split("=")[1]) >= 1


# ---------------------------------------------------------------------------
# 3. DB disabled — CT REST-only detection remains pending without native identity
# ---------------------------------------------------------------------------

def test_db_disabled_skips_db_lookup_entirely():
    """When ralph_event_driven_fills=False, _lookup_broker_fill_price_since not called."""
    ex = _executor()
    strategy = _strategy()
    p = _pending(strategy)
    ex._pending_orders.append(p)
    ex._consecutive_failures[strategy.id] = 0

    ct_pos = SimpleNamespace(instrument="ES 06-26", avg_price=21050.25)
    ct_mock = AsyncMock(return_value=[ct_pos])
    db_lookup = MagicMock(return_value=0.0)

    with ExitStack() as stack:
        stack.enter_context(patch("src.config.get_settings", return_value=_settings_with(False)))
        stack.enter_context(
            patch.object(StrategyExecutor, "_lookup_broker_fill_price_since", db_lookup)
        )
        stack.enter_context(
            patch.object(StrategyExecutor, "_resolve_entry_fill_price", return_value=(21050.25, "ct"))
        )
        stack.enter_context(patch("asyncio.sleep", side_effect=_instant_sleep))
        _apply_noop_post_fill(stack)
        stack.enter_context(
            patch.object(StrategyExecutor, "_lookup_broker_fill_time", return_value="")
        )
        ex.ct_trader = MagicMock()
        ex.ct_trader.get_positions = ct_mock
        asyncio.run(ex._fast_poll_after_send(p))

    db_lookup.assert_not_called()
    ct_mock.assert_called()
    assert p in ex._pending_orders


# ---------------------------------------------------------------------------
# 4. Bracket-atomicity probe — fast exit fill within 10 s window
# ---------------------------------------------------------------------------

def test_measure_bracket_atomicity_logs_gap_ms_for_fast_exit(caplog):
    """bracket_atomicity_probe logs gap_ms when exit fill found within 10 s."""
    ex = _executor()

    entry_nt = datetime(2026, 6, 16, 14, 0, 0, 150000)
    exit_nt  = datetime(2026, 6, 16, 14, 0, 0, 650000)   # 500 ms later

    entry_row = SimpleNamespace(nt_time=entry_nt, price=21050.25, side="Long")
    exit_row  = SimpleNamespace(nt_time=exit_nt,  price=21046.75)

    _calls = [0]

    def _db_factory():
        class _Cursor:
            def execute(self, *a, **kw):
                return self
            def fetchone(self_inner):
                _calls[0] += 1
                return entry_row if _calls[0] == 1 else exit_row

        class _Conn:
            def __enter__(self):  return _Cursor()
            def __exit__(self, *a): pass

        return _Conn()

    with ExitStack() as stack:
        stack.enter_context(patch("src.live.executor.get_db", side_effect=_db_factory))
        stack.enter_context(patch("asyncio.sleep", side_effect=_instant_sleep))
        stack.enter_context(caplog.at_level(logging.INFO, logger="src.live.executor"))
        asyncio.run(ex._measure_bracket_atomicity(
            "SimRalph-1", "ES", datetime(2026, 6, 16, 14, 0, 0)
        ))

    probe_logs = [r for r in caplog.records if "bracket_atomicity_probe" in r.message]
    assert probe_logs, "Expected at least one bracket_atomicity_probe log"
    assert any("gap_ms=" in r.message for r in probe_logs)


# ---------------------------------------------------------------------------
# 5. Bracket-atomicity probe — no exit fill within 10 s (debug only)
# ---------------------------------------------------------------------------

def test_measure_bracket_atomicity_no_exit_fill_is_debug_only(caplog):
    """When no exit fill within 10 s, emits debug log — no error, no INFO noise."""
    ex = _executor()

    entry_nt  = datetime(2026, 6, 16, 14, 0, 0, 150000)
    entry_row = SimpleNamespace(nt_time=entry_nt, price=21050.25, side="Long")
    _calls    = [0]

    def _db_factory():
        class _Cursor:
            def execute(self, *a, **kw):
                return self
            def fetchone(self_inner):
                _calls[0] += 1
                return entry_row if _calls[0] == 1 else None

        class _Conn:
            def __enter__(self):  return _Cursor()
            def __exit__(self, *a): pass

        return _Conn()

    with ExitStack() as stack:
        stack.enter_context(patch("src.live.executor.get_db", side_effect=_db_factory))
        stack.enter_context(patch("asyncio.sleep", side_effect=_instant_sleep))
        stack.enter_context(caplog.at_level(logging.DEBUG, logger="src.live.executor"))
        asyncio.run(ex._measure_bracket_atomicity(
            "SimRalph-1", "ES", datetime(2026, 6, 16, 14, 0, 0)
        ))

    no_exit_logs = [r for r in caplog.records if "no_exit_fill_within_10s" in r.message]
    assert no_exit_logs, "Expected no_exit_fill_within_10s debug line"
    assert all(r.levelno == logging.DEBUG for r in no_exit_logs)


# ---------------------------------------------------------------------------
# 6. Pending already resolved — fast-poll exits silently (no CT REST called)
# ---------------------------------------------------------------------------

def test_fast_poll_exits_silently_when_pending_already_resolved():
    """If pending not in _pending_orders, fast-poll returns without calling CT REST."""
    ex = _executor()
    strategy = _strategy()
    p = _pending(strategy)
    # Intentionally NOT adding p to ex._pending_orders.
    ex._consecutive_failures[strategy.id] = 0

    ct_mock   = AsyncMock(return_value=[])
    db_lookup = MagicMock(return_value=0.0)

    with ExitStack() as stack:
        stack.enter_context(patch("src.config.get_settings", return_value=_settings_with(True)))
        stack.enter_context(
            patch.object(StrategyExecutor, "_lookup_broker_fill_price_since", db_lookup)
        )
        stack.enter_context(patch("asyncio.sleep", side_effect=_instant_sleep))
        ex.ct_trader = MagicMock()
        ex.ct_trader.get_positions = ct_mock
        asyncio.run(ex._fast_poll_after_send(p))

    ct_mock.assert_not_called()
