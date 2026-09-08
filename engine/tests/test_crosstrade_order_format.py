"""Issue #750 (AC-4 follow-up) — 2nd CrossTrade order FORMAT + order_format= telemetry.

Covers the producer side of the detect-lag order-format A/B:

  A. place_limit_bracket (src/crosstrade/trading.py) — the marketable-LIMIT-entry
     bracket. Prices the limit `buffer_ticks` THROUGH the market (Buy: up, Sell:
     down), tick-aligns it, and delegates to the single tested place_bracket send
     path with entry_price set (→ order_type=limit).
  B. _resolve_crosstrade_order_format (src/live/executor.py) — per-seat allowlist
     wins so both formats run concurrently on sim; global default otherwise;
     fail-safe to "atomic".
  C. The fast_poll_entry_fill_detected log line carries order_format=<value> on
     BOTH the db and ct_rest detection paths (the value the harness A/Bs on),
     and "unspecified" for a legacy pending dict that predates the tag.
"""

import asyncio
import logging
import sys as _sys
from contextlib import ExitStack
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch
from types import SimpleNamespace

import pytest

# Sibling-pollution immunity (graduated gotcha): test_bar_export_alert.py collects
# alphabetically BEFORE this file and does sys.modules.setdefault("src.crosstrade.trading",
# MagicMock()) at import — so a plain top-level import here would bind MagicMock symbols and
# Part A would fail under full-suite collection. Drop the EXACT crosstrade modules this file
# imports (by name) so the REAL modules re-import. We touch only these three — src.live.* and
# numpy are mocked per-test where needed, not globally.
for _m in ("src.crosstrade.trading", "src.crosstrade.client", "src.crosstrade.auth"):
    _sys.modules.pop(_m, None)

from src.crosstrade.client import CrossTradeAPIError  # noqa: E402
from src.crosstrade.trading import BracketOrderResult, CrossTradeTrader  # noqa: E402
from src.live.executor import StrategyExecutor  # noqa: E402


def test_place_bracket_includes_protocol_safe_caller_marker_only_when_provided():
    t = _trader()
    t.client.send_webhook = AsyncMock(return_value={})
    result = asyncio.run(t.place_bracket(
        "SimRalph-Test", "ES.v.0", "Buy", 1, order_id="simralph-canary-run-ES",
    ))
    assert result.status == "Sent"
    signal = t.client.send_webhook.await_args.args[0]
    assert "order_id=simralph-canary-run-ES;" in signal
    for marker in ("", "   ", "bad;command=place", "bad=marker", "bad\nmarker"):
        with pytest.raises(ValueError):
            asyncio.run(t.place_bracket("SimRalph-Test", "ES.v.0", "Buy", 1, order_id=marker))


# ── A. place_limit_bracket — marketable-limit pricing + delegation ────────────────────────────
class _NoopGate:
    def acquire(self, **kwargs):
        return SimpleNamespace(dispatch_id="test-dispatch")

    def finish(self, admission, outcome):
        return True


def _trader():
    client = MagicMock()
    client.auth.secret_key = "SEKRIT"
    return CrossTradeTrader(client, _NoopGate())


def test_flatten_account_strict_degraded_positions_fails_closed_without_close_signals():
    """Containment must not acknowledge a malformed /positions read as flat."""
    trader = _trader()
    strict_reads = []

    async def degraded_positions(*, raise_on_degraded=False):
        strict_reads.append(raise_on_degraded)
        if raise_on_degraded:
            raise CrossTradeAPIError("malformed /positions response")
        return []

    trader.client.get_positions = degraded_positions
    trader.client.send_webhook = AsyncMock()

    result = asyncio.run(trader.flatten_account("SimRalph-Test", raise_on_degraded=True))

    assert strict_reads == [True], "strict flatten must request a strict positions read"
    assert result["ok"] is False
    assert result["flattened"] == result["failed"] == 0
    assert result["error"] == "get_positions failed: malformed /positions response"
    trader.client.send_webhook.assert_not_awaited()


def test_flatten_account_default_degraded_read_preserves_legacy_empty_behavior():
    """Existing callers retain the default tolerant empty-read behavior."""
    trader = _trader()
    reads = []

    async def degraded_positions(*, raise_on_degraded=False):
        reads.append(raise_on_degraded)
        return []

    trader.client.get_positions = degraded_positions
    trader.client.send_webhook = AsyncMock()

    result = asyncio.run(trader.flatten_account("SimRalph-Test"))

    assert reads == [False]
    assert result["ok"] is True
    assert result["flattened"] == result["failed"] == 0
    trader.client.send_webhook.assert_not_awaited()


@pytest.mark.parametrize(
    "action, ref, tick, buffer, expected_limit",
    [
        ("Buy", 5000.0, 0.25, 4, 5001.0),    # up 4 ticks
        ("Sell", 5000.0, 0.25, 4, 4999.0),   # down 4 ticks
        ("Buy", 5000.0, 0.25, 0, 5000.0),    # no offset, already aligned
        ("Buy", 5000.13, 0.25, 0, 5000.25),  # tick-align a fractional-tick ref (round to nearest)
        ("Sell", 21000.0, 1.0, 2, 20998.0),  # NQ-style 1.0 tick
        ("Buy", 1950.0, 0.1, 3, 1950.3),     # 0.1-tick GC: quantized, no float artifact (1950.3000…1)
        ("Buy", 5000.0, 0.25, -4, 5000.0),   # negative buffer clamped to 0 → limit at ref (not wrong-way)
    ],
)
def test_place_limit_bracket_prices_marketable_limit(action, ref, tick, buffer, expected_limit):
    t = _trader()
    captured = {}

    async def _fake_place_bracket(**kw):
        captured.update(kw)
        return BracketOrderResult(entry_order_id=0, tp_order_id=0, sl_order_id=0, status="Sent")

    with patch.object(t, "place_bracket", side_effect=_fake_place_bracket) as pb:
        res = asyncio.run(t.place_limit_bracket(
            account_name="SimRalph-1", instrument_id="ES.v.0", action=action,
            quantity=1, entry_price=ref, tick_size=tick, tp_ticks=16, sl_ticks=32,
            buffer_ticks=buffer,
        ))

    assert res.status == "Sent"
    pb.assert_called_once()
    # Delegates to the atomic send path with a LIMIT entry price (→ order_type=limit).
    # Exact == (not pytest.approx): expected values are exact floats, and approx calls
    # isinstance(x, numpy.ndarray) which throws when a sibling MagicMock-mocks numpy.
    assert captured["entry_price"] == expected_limit
    assert captured["tp_ticks"] == 16 and captured["sl_ticks"] == 32
    assert captured["action"] == action and captured["quantity"] == 1


def test_place_limit_bracket_zero_tick_disables_offset():
    """tick_size<=0 → no offset, no rounding: limit == reference price (fail-safe)."""
    t = _trader()
    captured = {}

    async def _fake_place_bracket(**kw):
        captured.update(kw)
        return BracketOrderResult(entry_order_id=0, tp_order_id=0, sl_order_id=0, status="Sent")

    with patch.object(t, "place_bracket", side_effect=_fake_place_bracket):
        asyncio.run(t.place_limit_bracket(
            account_name="SimRalph-1", instrument_id="ES.v.0", action="Buy",
            quantity=1, entry_price=5000.13, tick_size=0.0, tp_ticks=16, sl_ticks=32,
        ))
    assert captured["entry_price"] == 5000.13


# ── B. _resolve_crosstrade_order_format — per-seat allowlist + global default ──────────────────
def _executor():
    ex = StrategyExecutor.__new__(StrategyExecutor)
    return ex


def _settings(default="atomic", limit_seats="", buffer=4):
    s = MagicMock()
    s.ralph_crosstrade_order_format = default
    s.ralph_crosstrade_limit_format_seats = limit_seats
    s.ralph_crosstrade_limit_buffer_ticks = buffer
    return s


def _strat(sid, followers=None):
    s = MagicMock()
    s.id = sid
    s.follower_accounts = [] if followers is None else followers  # [] = sim seat (no funded copiers)
    return s


def test_resolver_allowlist_seat_gets_limit():
    ex = _executor()
    with patch("src.config.get_settings", return_value=_settings(default="atomic", limit_seats="7, 42, 99")):
        assert ex._resolve_crosstrade_order_format(_strat(42)) == "limit"
        assert ex._resolve_crosstrade_order_format(_strat(7)) == "limit"
        assert ex._resolve_crosstrade_order_format(_strat(100)) == "atomic"  # not on the list


def test_resolver_funded_followers_downgrade_to_atomic():
    """SIM-ONLY enforcement: an allowlisted seat that drives funded NT-Copier followers
    is downgraded to atomic (the limit format must never route a funded account)."""
    ex = _executor()
    with patch("src.config.get_settings", return_value=_settings(default="limit", limit_seats="42")):
        # Seat 42 is allowlisted AND global default is limit — but it has funded followers.
        assert ex._resolve_crosstrade_order_format(_strat(42, followers=["Apex-12345"])) == "atomic"
        # Same seat, no followers (pure sim) → limit stands.
        assert ex._resolve_crosstrade_order_format(_strat(42, followers=[])) == "limit"


def test_resolver_global_default_limit_applies_when_no_allowlist():
    ex = _executor()
    with patch("src.config.get_settings", return_value=_settings(default="limit", limit_seats="")):
        assert ex._resolve_crosstrade_order_format(_strat(5)) == "limit"


def test_resolver_default_atomic():
    ex = _executor()
    with patch("src.config.get_settings", return_value=_settings(default="atomic", limit_seats="")):
        assert ex._resolve_crosstrade_order_format(_strat(5)) == "atomic"


def test_resolver_fail_safe_atomic_on_error():
    ex = _executor()
    with patch("src.config.get_settings", side_effect=RuntimeError("boom")):
        assert ex._resolve_crosstrade_order_format(_strat(5)) == "atomic"


# ── C. order_format= tag on the fast-poll telemetry (db + ct_rest paths) ──────────────────────
_real_asyncio_sleep = asyncio.sleep


async def _instant_sleep(_delay):
    await _real_asyncio_sleep(0)


def _fp_executor():
    ex = StrategyExecutor.__new__(StrategyExecutor)
    ex._pending_orders = []
    ex._consecutive_failures = {}
    return ex


def _fp_strategy(sid=42, account="SimRalph-1"):
    s = MagicMock()
    s.id = sid
    s.broker_account_name = account
    s.instrument_id = "ES.v.0"
    s.follower_accounts = []
    return s


def _fp_pending(strategy, order_format="limit", include_key=True):
    p = {
        "order_db_id": 9001,
        "tradovate_order_id": 0,
        "strategy": strategy,
        "action": "Buy",
        "quantity": 1,
        "placed_at": datetime(2026, 7, 4, 14, 0, 0),
        "broker": "crosstrade",
        "instrument": "ES.v.0",
    }
    if include_key:
        p["order_format"] = order_format
    return p


def _settings_event(event_driven=True):
    s = MagicMock()
    s.ralph_event_driven_fills = event_driven
    return s


def _noop_post_fill(stack: ExitStack):
    stack.enter_context(patch.object(StrategyExecutor, "_update_order_fill"))
    stack.enter_context(patch.object(StrategyExecutor, "_record_fill"))
    stack.enter_context(patch.object(StrategyExecutor, "_create_position"))
    stack.enter_context(patch.object(StrategyExecutor, "_record_fill_detection_metrics"))
    stack.enter_context(patch.object(StrategyExecutor, "_try_save_bracket_order_ids", new_callable=AsyncMock))
    stack.enter_context(patch.object(StrategyExecutor, "_measure_bracket_atomicity", new_callable=AsyncMock))
    stack.enter_context(patch.object(StrategyExecutor, "_lookup_broker_fill_time", return_value=""))


def _run_fast_poll(pending, db_wins: bool, caplog):
    ex = _fp_executor()
    ex._pending_orders.append(pending)
    ex._consecutive_failures[pending["strategy"].id] = 0
    with ExitStack() as stack:
        stack.enter_context(patch("src.config.get_settings", return_value=_settings_event(True)))
        if db_wins:
            stack.enter_context(patch.object(StrategyExecutor, "_lookup_broker_fill_price_since", return_value=21050.25))
            ct_positions = []
        else:
            stack.enter_context(patch.object(StrategyExecutor, "_lookup_broker_fill_price_since", return_value=0.0))
            pos = MagicMock()
            pos.instrument = "ES 09-26"
            pos.avg_price = 21050.25
            ct_positions = [pos]
        stack.enter_context(patch.object(StrategyExecutor, "_resolve_entry_fill_price", return_value=(21050.25, "broker")))
        stack.enter_context(patch("asyncio.sleep", side_effect=_instant_sleep))
        _noop_post_fill(stack)
        stack.enter_context(caplog.at_level(logging.INFO, logger="src.live.executor"))
        ex.ct_trader = MagicMock()
        ex.ct_trader.get_positions = AsyncMock(return_value=ct_positions)
        asyncio.run(ex._fast_poll_after_send(pending))
    return [r.message for r in caplog.records if "fast_poll_entry_fill_detected" in r.message]


def test_db_path_tags_order_format(caplog):
    msgs = _run_fast_poll(_fp_pending(_fp_strategy(), order_format="limit"), db_wins=True, caplog=caplog)
    assert any("detect_method=db" in m and "order_format=limit" in m for m in msgs)


def test_ct_rest_path_tags_order_format(caplog):
    msgs = _run_fast_poll(_fp_pending(_fp_strategy(), order_format="atomic"), db_wins=False, caplog=caplog)
    assert any("detect_method=ct_rest" in m and "order_format=atomic" in m for m in msgs)


def test_legacy_pending_without_key_tags_unspecified(caplog):
    """A pending dict predating #750 (no order_format key) logs order_format=unspecified."""
    msgs = _run_fast_poll(_fp_pending(_fp_strategy(), include_key=False), db_wins=True, caplog=caplog)
    assert any("order_format=unspecified" in m for m in msgs)


# ── D. _execute_crosstrade routes to the correct broker method per order_format ────────────────
def _ct_strategy():
    s = MagicMock()
    s.id = 42
    s.broker_account_name = "SimRalph-1"
    s.tick_size = 0.25  # real float — _execute_crosstrade does float(strategy.tick_size)
    return s


def test_execute_crosstrade_limit_routes_to_place_limit_bracket():
    ex = StrategyExecutor.__new__(StrategyExecutor)
    ex.ct_trader = MagicMock()
    ex.ct_trader.place_limit_bracket = AsyncMock(return_value="LIMIT")
    ex.ct_trader.place_bracket = AsyncMock(return_value="ATOMIC")
    ex.ct_trader.place_order = AsyncMock(return_value="ORDER")
    with patch("src.config.get_settings", return_value=_settings(buffer=4)):
        res = asyncio.run(ex._execute_crosstrade(
            _ct_strategy(), "Buy", 1, 16, 32, "ES.v.0", entry_price=5000.0, order_format="limit"))
    ex.ct_trader.place_limit_bracket.assert_awaited_once()
    ex.ct_trader.place_bracket.assert_not_called()
    assert res == "LIMIT"


def test_execute_crosstrade_atomic_routes_to_place_bracket():
    ex = StrategyExecutor.__new__(StrategyExecutor)
    ex.ct_trader = MagicMock()
    ex.ct_trader.place_limit_bracket = AsyncMock(return_value="LIMIT")
    ex.ct_trader.place_bracket = AsyncMock(return_value="ATOMIC")
    res = asyncio.run(ex._execute_crosstrade(
        _ct_strategy(), "Buy", 1, 16, 32, "ES.v.0", entry_price=5000.0, order_format="atomic"))
    ex.ct_trader.place_bracket.assert_awaited_once()
    ex.ct_trader.place_limit_bracket.assert_not_called()
    assert res == "ATOMIC"


def test_execute_crosstrade_limit_without_entry_price_uses_atomic_bracket():
    """order_format=limit but no reference price → falls to the atomic place_bracket path."""
    ex = StrategyExecutor.__new__(StrategyExecutor)
    ex.ct_trader = MagicMock()
    ex.ct_trader.place_limit_bracket = AsyncMock(return_value="LIMIT")
    ex.ct_trader.place_bracket = AsyncMock(return_value="ATOMIC")
    res = asyncio.run(ex._execute_crosstrade(
        _ct_strategy(), "Buy", 1, 16, 32, "ES.v.0", entry_price=None, order_format="limit"))
    ex.ct_trader.place_bracket.assert_awaited_once()
    ex.ct_trader.place_limit_bracket.assert_not_called()
    assert res == "ATOMIC"


def test_execute_crosstrade_limit_zero_tick_uses_atomic_bracket():
    """order_format=limit but tick_size<=0 → not eligible → atomic place_bracket (a
    non-marketable limit-at-ref would strand; the shared eligibility guard forbids it)."""
    ex = StrategyExecutor.__new__(StrategyExecutor)
    ex.ct_trader = MagicMock()
    ex.ct_trader.place_limit_bracket = AsyncMock(return_value="LIMIT")
    ex.ct_trader.place_bracket = AsyncMock(return_value="ATOMIC")
    strat = _ct_strategy()
    strat.tick_size = 0.0
    res = asyncio.run(ex._execute_crosstrade(
        strat, "Buy", 1, 16, 32, "ES.v.0", entry_price=5000.0, order_format="limit"))
    ex.ct_trader.place_bracket.assert_awaited_once()
    ex.ct_trader.place_limit_bracket.assert_not_called()
    assert res == "ATOMIC"


def test_crosstrade_limit_eligible_predicate():
    """The shared eligibility predicate (single source for tag + routing) is exact."""
    E = StrategyExecutor._crosstrade_limit_eligible
    assert E(16, 32, 5000.0, 0.25) is True
    assert E(0, 32, 5000.0, 0.25) is False      # no bracket
    assert E(16, 0, 5000.0, 0.25) is False      # no bracket
    assert E(16, 32, None, 0.25) is False       # no reference price
    assert E(16, 32, 0.0, 0.25) is False        # non-positive reference price
    assert E(16, 32, 5000.0, 0.0) is False      # non-positive tick
    assert E(16, 32, 5000.0, None) is False     # missing tick


def test_execute_crosstrade_no_bracket_uses_place_order():
    """tp/sl not both >0 → single market place_order (no bracket), regardless of format."""
    ex = StrategyExecutor.__new__(StrategyExecutor)
    ex.ct_trader = MagicMock()
    ex.ct_trader.place_order = AsyncMock(return_value="ORDER")
    ex.ct_trader.place_bracket = AsyncMock(return_value="ATOMIC")
    ex.ct_trader.place_limit_bracket = AsyncMock(return_value="LIMIT")
    res = asyncio.run(ex._execute_crosstrade(
        _ct_strategy(), "Buy", 1, 0, 0, "ES.v.0", entry_price=5000.0, order_format="limit"))
    ex.ct_trader.place_order.assert_awaited_once()
    ex.ct_trader.place_bracket.assert_not_called()
    ex.ct_trader.place_limit_bracket.assert_not_called()
    assert res == "ORDER"
