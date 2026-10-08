"""Issue #2104: RALPH_TELEGRAM_MODE gates every money-path Telegram send.

Contract (shared with scripts/notify.{sh,py}):
  * unset / empty / unrecognised -> ``off``; case-insensitive, trimmed
  * ``off``      -> no HTTP call
  * ``critical`` -> only CRITICAL alerts send
  * ``all``      -> pre-#2104 behaviour
A suppressed alert still yields exactly one ``alert_fires`` row:
``delivery_action=drop``, ``delivered=False``, ``payload.suppressed_reason``.
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

import src.config as config_module
import src.live._telegram_gate as gate
import src.live.executor as executor_module
from src.live._alert_audit import ACTION_DROP, ACTION_IMMEDIATE, SOURCE_RISK
from src.live.executor import StrategyExecutor


@pytest.fixture(autouse=True)
def _fresh_latch():
    gate.reset_suppression_latch()
    yield
    gate.reset_suppression_latch()


# ---------------------------------------------------------------------------
# Pure gate
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw,expected",
    [
        (None, "off"),
        ("", "off"),
        ("   ", "off"),
        ("garbage", "off"),
        ("on", "off"),
        ("true", "off"),
        ("off", "off"),
        ("OFF", "off"),
        ("critical", "critical"),
        ("  Critical \n", "critical"),
        ("ALL", "all"),
        (" all ", "all"),
    ],
)
def test_mode_parsing(monkeypatch, raw, expected):
    if raw is None:
        monkeypatch.delenv(gate.ENV_VAR, raising=False)
    else:
        monkeypatch.setenv(gate.ENV_VAR, raw)
    assert gate.telegram_mode() == expected


@pytest.mark.parametrize(
    "mode,severity,expected",
    [
        ("off", "CRITICAL", False),
        ("off", "WARNING", False),
        ("off", "INFO", False),
        ("critical", "CRITICAL", True),
        ("critical", "critical", True),
        ("critical", "WARNING", False),
        ("critical", "INFO", False),
        ("critical", None, False),
        ("all", "CRITICAL", True),
        ("all", "WARNING", True),
        ("all", "INFO", True),
        ("all", None, True),
        ("bogus", "CRITICAL", False),
    ],
)
def test_telegram_allowed_truth_table(monkeypatch, mode, severity, expected):
    monkeypatch.setenv(gate.ENV_VAR, mode)
    assert gate.telegram_allowed(severity) is expected


@pytest.mark.parametrize(
    "mode,expected", [("off", False), ("critical", True), ("all", True), ("", False)],
)
def test_transport_backstop_without_severity_only_blocks_off(monkeypatch, mode, expected):
    monkeypatch.setenv(gate.ENV_VAR, mode)
    assert gate.transport_allows() is expected


def test_suppress_if_gated_records_one_drop_row_with_reason(monkeypatch):
    monkeypatch.setenv(gate.ENV_VAR, "critical")
    fire = MagicMock()
    monkeypatch.setattr(gate, "record_fire", fire)

    assert gate.suppress_if_gated(
        "rejection", "9", severity="WARNING", message="m", payload={"k": 1},
    ) is True
    fire.assert_called_once()
    args, kwargs = fire.call_args
    assert args == ("rejection", "9")
    assert kwargs["delivery_action"] == ACTION_DROP
    assert kwargs["delivered"] is False
    assert kwargs["severity"] == "WARNING"
    assert kwargs["message"] == "m"
    assert kwargs["payload"] == {"k": 1, "suppressed_reason": "telegram_mode=critical"}
    # Suppressed pages stay actionable in the ledger (NULL outcome).
    assert kwargs["outcome"] is None


def test_suppress_if_gated_allowed_records_nothing(monkeypatch):
    monkeypatch.setenv(gate.ENV_VAR, "critical")
    fire = MagicMock()
    monkeypatch.setattr(gate, "record_fire", fire)
    assert gate.suppress_if_gated("x", "y", severity="CRITICAL") is False
    fire.assert_not_called()


def test_suppress_if_gated_never_raises_when_audit_explodes(monkeypatch):
    monkeypatch.setenv(gate.ENV_VAR, "off")
    monkeypatch.setattr(gate, "record_fire", MagicMock(side_effect=RuntimeError("boom")))
    assert gate.suppress_if_gated("x", "y", severity="CRITICAL") is True


# ---------------------------------------------------------------------------
# Executor wiring
# ---------------------------------------------------------------------------


class _Http:
    """Counts httpx posts; every post is accepted by 'Telegram'."""

    def __init__(self):
        self.posts: list[dict] = []
        outer = self

        class _Client:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_exc):
                return False

            async def post(self, url, **kwargs):
                outer.posts.append({"url": url, **kwargs})
                response = MagicMock()
                response.status_code = 200
                response.json.return_value = {"ok": True}
                response.raise_for_status.return_value = None
                return response

        self.client = _Client


@pytest.fixture
def http(monkeypatch):
    h = _Http()
    monkeypatch.setattr(httpx, "AsyncClient", lambda **_kw: h.client())
    return h


@pytest.fixture
def fires(monkeypatch):
    """Capture both the gate's DROP rows and the executor's own rows."""
    gate_fire = MagicMock()
    exec_fire = MagicMock()
    monkeypatch.setattr(gate, "record_fire", gate_fire)
    monkeypatch.setattr(executor_module, "record_fire", exec_fire)
    monkeypatch.setattr(config_module, "get_settings", lambda: SimpleNamespace(
        telegram_bot_token="tok", telegram_chat_id="chat",
    ))
    return SimpleNamespace(gate=gate_fire, executor=exec_fire)


def _executor() -> StrategyExecutor:
    ex = object.__new__(StrategyExecutor)
    ex._strategy_names = {7: "Strat"}
    ex._record_rejection_event = MagicMock()
    return ex


def _strategy():
    return SimpleNamespace(
        id=9, strategy_type_id=7, broker_account_name="APEX-123",
        instrument_id="NQ.v.0", live_instrument_id="NQ SEP26",
    )


async def _ensure_subs(ex, monkeypatch):
    monkeypatch.setattr(executor_module, "cme_globex_open", lambda _now: True)
    import src.live._alert_dedup as dedup
    monkeypatch.setattr(dedup, "should_fire", AsyncMock(return_value=True))
    await ex._notify_ensure_subscriptions_failing("ES.v.0", 3)


@pytest.mark.asyncio
async def test_direct_critical_path_off_makes_no_http_call_and_audits_drop(monkeypatch, http, fires):
    monkeypatch.setenv(gate.ENV_VAR, "off")
    await _ensure_subs(_executor(), monkeypatch)

    assert http.posts == []
    fires.executor.assert_not_called()  # no IMMEDIATE row — exactly one row total
    fires.gate.assert_called_once()
    args, kwargs = fires.gate.call_args
    assert args == ("ensure_subscriptions_failing", "ES.v.0")
    assert kwargs["severity"] == "CRITICAL"
    assert kwargs["delivery_action"] == ACTION_DROP
    assert kwargs["delivered"] is False
    assert kwargs["payload"]["suppressed_reason"] == "telegram_mode=off"


@pytest.mark.asyncio
async def test_direct_critical_path_critical_mode_sends(monkeypatch, http, fires):
    monkeypatch.setenv(gate.ENV_VAR, "critical")
    await _ensure_subs(_executor(), monkeypatch)

    assert len(http.posts) == 1
    fires.gate.assert_not_called()
    fires.executor.assert_called_once()
    assert fires.executor.call_args.kwargs["delivery_action"] == ACTION_IMMEDIATE
    assert fires.executor.call_args.kwargs["delivered"] is True


@pytest.mark.asyncio
async def test_warning_path_critical_mode_is_suppressed_but_side_effects_run(monkeypatch, http, fires):
    monkeypatch.setenv(gate.ENV_VAR, "critical")
    ex = _executor()
    await ex._notify_rejection_alert(_strategy(), "NQ SEP26", 2)

    assert http.posts == []
    fires.executor.assert_not_called()
    fires.gate.assert_called_once()
    assert fires.gate.call_args.kwargs["severity"] == "WARNING"
    assert fires.gate.call_args.kwargs["payload"]["suppressed_reason"] == "telegram_mode=critical"
    # The non-Telegram audit (rejection_events) is untouched by the gate.
    ex._record_rejection_event.assert_called_once()


@pytest.mark.asyncio
async def test_warning_path_all_mode_sends(monkeypatch, http, fires):
    monkeypatch.setenv(gate.ENV_VAR, "all")
    await _executor()._notify_rejection_alert(_strategy(), "NQ SEP26", 2)
    assert len(http.posts) == 1
    fires.gate.assert_not_called()
    assert fires.executor.call_args.kwargs["delivery_action"] == ACTION_IMMEDIATE


@pytest.mark.asyncio
async def test_info_path_critical_mode_is_suppressed(monkeypatch, http, fires):
    monkeypatch.setenv(gate.ENV_VAR, "critical")
    await _executor()._notify_ibkr_recovered()
    assert http.posts == []
    fires.executor.assert_not_called()
    assert fires.gate.call_args.kwargs["severity"] == "INFO"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,expected_posts,expected", [("off", 0, False), ("all", 1, True)])
async def test_send_telegram_transport_backstop(monkeypatch, http, fires, mode, expected_posts, expected):
    monkeypatch.setenv(gate.ENV_VAR, mode)
    assert await _executor()._send_telegram("msg") is expected
    assert len(http.posts) == expected_posts


@pytest.mark.asyncio
async def test_send_telegram_with_severity_applies_critical_filter(monkeypatch, http, fires):
    monkeypatch.setenv(gate.ENV_VAR, "critical")
    ex = _executor()
    assert await ex._send_telegram("w", severity="WARNING") is False
    assert http.posts == []
    assert await ex._send_telegram("c", severity="CRITICAL") is True
    assert len(http.posts) == 1


@pytest.mark.asyncio
async def test_shared_transport_caller_off_skips_send_and_audits_drop(monkeypatch, fires):
    monkeypatch.setenv(gate.ENV_VAR, "off")
    ex = _executor()
    ex._send_telegram = AsyncMock(return_value=True)

    await ex._notify_auto_flatten(_strategy(), "FOLLOW-1", 1, "ct_closeposition_sent")

    ex._send_telegram.assert_not_awaited()
    fires.executor.assert_not_called()
    fires.gate.assert_called_once()
    args, kwargs = fires.gate.call_args
    assert args == ("auto_flatten", "9:FOLLOW-1")
    assert kwargs["delivery_action"] == ACTION_DROP and kwargs["delivered"] is False


@pytest.mark.asyncio
async def test_follower_divergence_off_records_suppressed_action(monkeypatch, fires):
    monkeypatch.setenv(gate.ENV_VAR, "off")
    ex = _executor()
    ex._send_telegram = AsyncMock(return_value=True)
    ex._describe_follower_working_orders = AsyncMock(return_value="none")

    await ex._notify_follower_divergence(_strategy(), "FOLLOW-1", 0, 1)

    ex._send_telegram.assert_not_awaited()
    fires.executor.assert_not_called()
    assert fires.gate.call_args.kwargs["severity"] == "CRITICAL"
    assert (
        ex._record_rejection_event.call_args.kwargs["action_taken"]
        == "telegram_suppressed_by_mode"
    )


@pytest.mark.asyncio
async def test_recovery_suppressed_page_counts_suppression_as_handled(monkeypatch, fires):
    """A retry-until-delivered page must not spin forever when Telegram is off."""
    monkeypatch.setenv(gate.ENV_VAR, "off")
    import src.live._alert_dedup as dedup
    monkeypatch.setattr(dedup, "has_fired_once", AsyncMock(return_value=False))
    record_once = AsyncMock()
    monkeypatch.setattr(dedup, "record_fired_once", record_once)
    ex = _executor()
    ex._send_telegram = AsyncMock(return_value=True)
    monkeypatch.setattr(ex, "_orphan_alert_subject", lambda s: f"{s.id}", raising=False)

    assert await ex._notify_recovery_suppressed(_strategy(), "NQ SEP26", "why") is True
    ex._send_telegram.assert_not_awaited()
    record_once.assert_not_awaited()  # durable dedup only on real delivery
    fires.gate.assert_called_once()


# ---------------------------------------------------------------------------
# Risk wiring
# ---------------------------------------------------------------------------


def test_risk_unloaded_page_off_makes_no_http_call(monkeypatch):
    import requests

    import src.live.risk as risk

    monkeypatch.setenv(gate.ENV_VAR, "off")
    monkeypatch.setattr(config_module, "get_settings", lambda: SimpleNamespace(
        telegram_bot_token="tok", telegram_chat_id="chat",
    ))
    post = MagicMock()
    monkeypatch.setattr(requests, "post", post)
    gate_fire, risk_fire = MagicMock(), MagicMock()
    monkeypatch.setattr(gate, "record_fire", gate_fire)
    monkeypatch.setattr(risk, "record_fire", risk_fire)

    risk._post_unloaded_persistent_telegram(42, 900.0, loop=None)

    post.assert_not_called()
    risk_fire.assert_not_called()
    gate_fire.assert_called_once()
    args, kwargs = gate_fire.call_args
    assert args == ("unloaded_persistent", "42")
    assert kwargs["source"] == SOURCE_RISK
    assert kwargs["severity"] == "CRITICAL"
    assert kwargs["delivery_action"] == ACTION_DROP and kwargs["delivered"] is False


def test_risk_unloaded_page_critical_mode_sends(monkeypatch):
    import requests

    import src.live.risk as risk

    monkeypatch.setenv(gate.ENV_VAR, "critical")
    monkeypatch.setattr(config_module, "get_settings", lambda: SimpleNamespace(
        telegram_bot_token="tok", telegram_chat_id="chat",
    ))
    post = MagicMock(return_value=SimpleNamespace(status_code=200, text="ok"))
    monkeypatch.setattr(requests, "post", post)
    risk_fire = MagicMock()
    monkeypatch.setattr(risk, "record_fire", risk_fire)

    risk._post_unloaded_persistent_telegram(42, 900.0, loop=None)

    post.assert_called_once()
    assert risk_fire.call_args.kwargs["delivery_action"] == ACTION_IMMEDIATE


# ---------------------------------------------------------------------------
# Review fixes: suppression latch + gate-before-credentials
# ---------------------------------------------------------------------------


def test_latch_records_one_row_per_window_and_expires(monkeypatch):
    monkeypatch.setenv(gate.ENV_VAR, "off")
    fire = MagicMock()
    monkeypatch.setattr(gate, "record_fire", fire)
    clock = [1000.0]
    monkeypatch.setattr(gate.time, "monotonic", lambda: clock[0])

    for _ in range(5):
        assert gate.suppress_if_gated("a", "s", severity="CRITICAL", latch_seconds=60) is True
    assert fire.call_count == 1
    # A different subject is a different incident.
    assert gate.suppress_if_gated("a", "t", severity="CRITICAL", latch_seconds=60) is True
    assert fire.call_count == 2
    clock[0] += 61
    assert gate.suppress_if_gated("a", "s", severity="CRITICAL", latch_seconds=60) is True
    assert fire.call_count == 3
    # Unlatched callers keep one row per fire.
    gate.suppress_if_gated("b", "s", severity="CRITICAL")
    gate.suppress_if_gated("b", "s", severity="CRITICAL")
    assert fire.call_count == 5


def test_latch_never_blocks_an_allowed_send(monkeypatch):
    monkeypatch.setenv(gate.ENV_VAR, "off")
    monkeypatch.setattr(gate, "record_fire", MagicMock())
    gate.suppress_if_gated("a", "s", severity="CRITICAL", latch_seconds=600)
    monkeypatch.setenv(gate.ENV_VAR, "critical")
    assert gate.suppress_if_gated("a", "s", severity="CRITICAL", latch_seconds=600) is False


def _no_creds(monkeypatch):
    monkeypatch.setattr(config_module, "get_settings", lambda: SimpleNamespace(
        telegram_bot_token="", telegram_chat_id="",
    ))


@pytest.mark.asyncio
async def test_two_consecutive_suppressed_deadline_pages_write_one_drop_row(monkeypatch, http, fires):
    monkeypatch.setenv(gate.ENV_VAR, "off")
    import src.live._alert_dedup as dedup
    monkeypatch.setattr(dedup, "has_fired_once", AsyncMock(return_value=False))
    record_once = AsyncMock()
    monkeypatch.setattr(dedup, "record_fired_once", record_once)
    ex = _executor()

    for _ in range(2):
        assert await ex._notify_flatten_deadline_missed(
            _strategy(), "NQ SEP26", "position remained open",
            alert_class="entry_identity_unresolved",
        ) is True

    assert http.posts == []
    fires.executor.assert_not_called()
    assert fires.gate.call_count == 1
    assert fires.gate.call_args.args[0] == "entry_identity_unresolved_safety"
    assert fires.gate.call_args.kwargs["delivery_action"] == ACTION_DROP
    record_once.assert_not_awaited()  # suppressed is never recorded as delivered


@pytest.mark.asyncio
async def test_two_consecutive_suppressed_cross_close_safety_pages_write_one_drop_row(monkeypatch, http, fires):
    monkeypatch.setenv(gate.ENV_VAR, "off")
    import src.live._alert_dedup as dedup
    monkeypatch.setattr(dedup, "has_fired_once", AsyncMock(return_value=False))
    record_once = AsyncMock()
    monkeypatch.setattr(dedup, "record_fired_once", record_once)
    ex = _executor()

    for _ in range(2):
        assert await ex._notify_flatten_cross_close_blocked(
            _strategy(), "NQ SEP26", "session_close",
        ) is True

    assert http.posts == []
    fires.executor.assert_not_called()
    assert fires.gate.call_count == 1
    record_once.assert_not_awaited()


@pytest.mark.asyncio
async def test_post_session_stuck_retry_ticks_write_one_drop_row(monkeypatch, fires):
    monkeypatch.setenv(gate.ENV_VAR, "off")
    import src.live._alert_dedup as dedup
    monkeypatch.setattr(dedup, "has_fired_once", AsyncMock(return_value=False))
    ex = _executor()
    ex.broker = "crosstrade"
    ex._send_telegram = AsyncMock(return_value=True)

    for n in range(5):
        await ex._notify_post_session_flatten_stuck(_strategy(), "NQ SEP26", 10 + n)

    ex._send_telegram.assert_not_awaited()
    assert fires.gate.call_count == 1


@pytest.mark.asyncio
async def test_recovery_suppressed_off_without_creds_is_handled_not_an_error(monkeypatch, caplog):
    import logging

    import src.live._alert_dedup as dedup

    monkeypatch.setenv(gate.ENV_VAR, "off")
    _no_creds(monkeypatch)
    gate_fire, exec_fire = MagicMock(), MagicMock()
    monkeypatch.setattr(gate, "record_fire", gate_fire)
    monkeypatch.setattr(executor_module, "record_fire", exec_fire)
    monkeypatch.setattr(dedup, "has_fired_once", AsyncMock(return_value=False))
    ex = _executor()
    ex._send_telegram = AsyncMock(return_value=False)
    monkeypatch.setattr(ex, "_orphan_alert_subject", lambda s: f"{s.id}", raising=False)
    monkeypatch.setattr(executor_module.asyncio, "sleep", AsyncMock())

    with caplog.at_level(logging.WARNING):
        assert await ex._notify_recovery_suppressed(_strategy(), "NQ SEP26", "why") is True
        # The retry wrapper must stop after the first (handled) attempt.
        await ex._retry_recovery_suppressed_page(
            _strategy(), "NQ SEP26", "why", require_delivery=True,
        )

    assert "page_unavailable" not in caplog.text
    assert "missing" not in caplog.text.lower()
    exec_fire.assert_not_called()
    assert gate_fire.call_count == 1  # second attempt latched, no second row
    ex._send_telegram.assert_not_awaited()


@pytest.mark.asyncio
async def test_cross_close_blocked_off_without_creds_is_handled_not_an_error(monkeypatch, caplog):
    import logging

    monkeypatch.setenv(gate.ENV_VAR, "off")
    _no_creds(monkeypatch)
    gate_fire, exec_fire = MagicMock(), MagicMock()
    monkeypatch.setattr(gate, "record_fire", gate_fire)
    monkeypatch.setattr(executor_module, "record_fire", exec_fire)
    ex = _executor()

    with caplog.at_level(logging.WARNING):
        for _ in range(3):
            assert await ex._notify_flatten_cross_close_blocked(
                _strategy(), "NQ SEP26", "post_session",
            ) is True

    assert "missing_credentials" not in caplog.text
    exec_fire.assert_not_called()
    assert gate_fire.call_count == 1


@pytest.mark.asyncio
async def test_recovery_suppressed_all_mode_without_creds_keeps_legacy_failure(monkeypatch, caplog):
    """Allowed sends keep the credentials requirement exactly as before."""
    import logging

    monkeypatch.setenv(gate.ENV_VAR, "all")
    _no_creds(monkeypatch)
    exec_fire = MagicMock()
    monkeypatch.setattr(executor_module, "record_fire", exec_fire)
    ex = _executor()
    monkeypatch.setattr(ex, "_orphan_alert_subject", lambda s: f"{s.id}", raising=False)

    with caplog.at_level(logging.CRITICAL):
        assert await ex._notify_recovery_suppressed(_strategy(), "NQ SEP26", "why") is False
    assert "page_unavailable" in caplog.text
    assert exec_fire.call_args.kwargs["delivery_action"] == ACTION_DROP
