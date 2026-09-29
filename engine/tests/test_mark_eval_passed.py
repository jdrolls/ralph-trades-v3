"""Unit tests for `scripts/mark_eval_passed.py` — issue #341.

Mirrors the test posture of `engine/tests/test_eval_threshold_monitor.py`
(PR #345): same stub-modules approach for `src.database.connection` and
`src.crosstrade.*`, same `_FakeSession` shape for SQLAlchemy probing.

Covers:
  - Pre-flight: missing account → exit 1
  - Pre-flight: wrong status → exit 1
  - Gate A: open sim-master position → exit 2
  - Gate B: CrossTrade error → exit 3
  - Gotcha-#83 trigger raises on disable → rollback + REFUSE Telegram + exit 4
  - Happy path: status flips, audit row appended, strategies disabled,
                Telegram contains 'manual override by operator', exit 0
  - --dry-run: no DB writes, prints would-be actions, exit 0
  - send_telegram: no parse_mode, '<' survives end-to-end (M3 inheritance)
  - --no-crosstrade: Gate B is skipped, happy path still works
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest

# Skip cleanly if sqlalchemy isn't available in the runner's venv.
try:
    from sqlalchemy.exc import SQLAlchemyError  # noqa: E402
except ImportError:  # pragma: no cover
    pytest.skip("sqlalchemy not installed", allow_module_level=True)

# Make the scripts/ directory importable as a top-level package source.
_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
_SCRIPTS_DIR = _REPO_ROOT / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

# Stub `src.database.connection` and `src.crosstrade.*` BEFORE importing the
# CLI module — these pull psycopg / httpx etc. that aren't needed for the
# logic we're testing.
_stub_db = type(sys)("src.database.connection")
_stub_db.get_db = lambda: MagicMock()
sys.modules.setdefault("src.database.connection", _stub_db)

for sub in ("auth", "client", "trading"):
    name = f"src.crosstrade.{sub}"
    if name not in sys.modules:
        mod = type(sys)(name)
        if sub == "auth":
            mod.CrossTradeAuth = MagicMock
        elif sub == "client":
            mod.CrossTradeAPIError = type("CrossTradeAPIError", (Exception,), {})
            mod.CrossTradeClient = MagicMock
        elif sub == "trading":
            mod.CrossTradeTrader = MagicMock
        sys.modules[name] = mod

import mark_eval_passed as mep  # noqa: E402


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _args(**kwargs) -> argparse.Namespace:
    """Build an args namespace with sensible test defaults."""
    defaults = dict(
        account=1,
        peak_balance="53070.38",
        firm_confirmation_url=None,
        operator="cli",
        notes=None,
        dry_run=False,
        no_telegram=True,        # default-quiet in tests
        no_crosstrade=True,      # default-skip CrossTrade so most tests stay terse
        yes=True,                # default-skip the input() prompt
    )
    defaults.update(kwargs)
    return argparse.Namespace(**defaults)


class _FakeSession:
    """Stub session that returns canned rows by SQL substring matching.

    The fake session understands:
      - ACCOUNT_QUERY  ('FROM prop_farm_accounts')
      - STRATEGIES_FOR_SIM_QUERY ('FROM live_strategies ls')
      - MARK_EVAL_PASSED_QUERY   ('UPDATE prop_farm_accounts')
      - INSERT_AUDIT_QUERY       ('INSERT INTO eval_manual_overrides')
      - DISABLE_STRATEGY_QUERY   ('UPDATE live_strategies')
    """

    def __init__(
        self,
        account_row: dict | None,
        strategies: list[dict] | None = None,
        update_rowcount: int = 1,
        audit_id: int = 999,
        raise_on_disable: bool = False,
    ):
        self.account_row = account_row
        self.strategies = strategies or []
        self.update_rowcount = update_rowcount
        self.audit_id = audit_id
        self.raise_on_disable = raise_on_disable
        self.calls: list[str] = []
        self.committed = False
        self.rolled_back = False
        self.disabled_ids: list[int] = []

    def execute(self, stmt, params=None):
        sql = str(stmt)
        self.calls.append(sql)

        if "FROM prop_farm_accounts" in sql and "UPDATE" not in sql:
            # ACCOUNT_QUERY
            if self.account_row is None:
                return SimpleNamespace(fetchone=lambda: None)
            return SimpleNamespace(
                fetchone=lambda: SimpleNamespace(_mapping=self.account_row)
            )

        if "FROM live_strategies ls" in sql:
            # STRATEGIES_FOR_SIM_QUERY
            rows = [SimpleNamespace(_mapping=dict(r)) for r in self.strategies]
            return SimpleNamespace(fetchall=lambda: rows)

        if "UPDATE prop_farm_accounts" in sql:
            return SimpleNamespace(rowcount=self.update_rowcount)

        if "INSERT INTO eval_manual_overrides" in sql:
            return SimpleNamespace(fetchone=lambda: (self.audit_id,))

        if "UPDATE live_strategies" in sql:
            if self.raise_on_disable:
                raise SQLAlchemyError(
                    "gotcha_83_violation: cannot disable live_strategies.id=42 "
                    "— 1 open live_positions row(s) exist (closed_at IS NULL)"
                )
            sid = (params or {}).get("strategy_id")
            if sid is not None:
                self.disabled_ids.append(int(sid))
            return SimpleNamespace(rowcount=1)

        return SimpleNamespace(rowcount=0)

    def commit(self):
        self.committed = True

    def rollback(self):
        self.rolled_back = True


class _FakeSessionCtx:
    """Context-manager wrapper so we can swap `mep.get_db` cleanly."""

    def __init__(self, session: _FakeSession):
        self._session = session

    def __enter__(self):
        return self._session

    def __exit__(self, *exc_info):
        return False


def _patch_session(session: _FakeSession):
    """Patch get_db (looked up lazily inside run()) to yield the fake session.

    The CLI imports `from src.database.connection import get_db` INSIDE run(),
    so we must patch the module attribute that the import resolves to.
    """
    fake_get_db = lambda: _FakeSessionCtx(session)  # noqa: E731
    return patch.dict(
        sys.modules["src.database.connection"].__dict__,
        {"get_db": fake_get_db},
    )


# Default valid eval-account row.
def _eval_row(**overrides) -> dict:
    row = {
        "id": 21,
        "account_name": "BX103090-05",
        "firm": "bulenox",
        "account_size": Decimal("50000"),
        "current_balance": Decimal("50980.38"),
        "profit_target_amount": Decimal("3000"),
        "sim_account_id": 34,
        "status": "eval",
        "high_water_mark": Decimal("50980.38"),
    }
    row.update(overrides)
    return row


# ---------------------------------------------------------------------------
# Pre-flight failures
# ---------------------------------------------------------------------------


def test_preflight_account_not_found_returns_1():
    session = _FakeSession(account_row=None)
    sent = []
    with _patch_session(session), \
         patch.object(mep, "send_telegram",
                      lambda msg, no_tg: sent.append(msg) or (True, "OK")), \
         patch.object(mep, "init_trader", lambda no_ct: None):
        exit_code = mep.run(_args(account=999))
    assert exit_code == 1
    assert session.committed is False
    assert sent and "not found" in sent[0]
    assert "manual override by operator" in sent[0]


def test_preflight_wrong_status_returns_1():
    session = _FakeSession(account_row=_eval_row(status="eval_passed"))
    sent = []
    with _patch_session(session), \
         patch.object(mep, "send_telegram",
                      lambda msg, no_tg: sent.append(msg) or (True, "OK")), \
         patch.object(mep, "init_trader", lambda no_ct: None):
        exit_code = mep.run(_args())
    assert exit_code == 1
    assert session.committed is False
    assert sent and "REFUSED" in sent[0]
    assert "manual override by operator" in sent[0]


# ---------------------------------------------------------------------------
# Gate A — open sim-master position
# ---------------------------------------------------------------------------


def test_gate_a_open_position_returns_2():
    """Gotcha #83 — open live_positions on sim master refuses."""
    strategies = [
        {"id": 42, "is_enabled": True, "open_positions": 1},
    ]
    session = _FakeSession(account_row=_eval_row(), strategies=strategies)
    sent = []
    with _patch_session(session), \
         patch.object(mep, "send_telegram",
                      lambda msg, no_tg: sent.append(msg) or (True, "OK")), \
         patch.object(mep, "init_trader", lambda no_ct: None):
        exit_code = mep.run(_args())
    assert exit_code == 2
    assert session.committed is False
    assert sent and "REFUSED" in sent[0] and "open sim-master position" in sent[0]
    assert "manual override by operator" in sent[0]


# ---------------------------------------------------------------------------
# Gate B — CrossTrade error
# ---------------------------------------------------------------------------


def test_gate_b_crosstrade_error_returns_3():
    """CrossTrade get_positions raises → REFUSE, exit 3."""
    strategies = [
        {"id": 42, "is_enabled": True, "open_positions": 0},
    ]
    session = _FakeSession(account_row=_eval_row(), strategies=strategies)

    fake_trader = MagicMock()
    # get_positions is awaited inside confirm_broker_flat — async exception.
    async def _raise(*a, **kw):
        from src.crosstrade.client import CrossTradeAPIError
        raise CrossTradeAPIError("broker timeout")
    fake_trader.get_positions = _raise
    fake_trader.client = MagicMock()
    fake_trader.client.close = MagicMock(return_value=_async_noop())

    sent = []
    with _patch_session(session), \
         patch.object(mep, "send_telegram",
                      lambda msg, no_tg: sent.append(msg) or (True, "OK")), \
         patch.object(mep, "init_trader", lambda no_ct: fake_trader):
        exit_code = mep.run(_args(no_crosstrade=False))

    assert exit_code == 3
    assert session.committed is False
    assert sent and "REFUSED" in sent[0]
    assert "broker not flat" in sent[0] or "crosstrade" in sent[0].lower()
    assert "manual override by operator" in sent[0]


def test_broker_gate_errors_do_not_return_exception_text():
    secret_url = "https://hooks.example/private?key=must-not-escape"

    async def fail_positions(*_args, **_kwargs):
        from src.crosstrade.client import CrossTradeAPIError
        raise CrossTradeAPIError(secret_url)

    async def fail_orders(*_args, **_kwargs):
        raise RuntimeError(secret_url)

    position_ok, position_error = asyncio.run(
        mep.confirm_broker_flat(SimpleNamespace(get_positions=fail_positions), "A1"),
    )
    orders_ok, orders_error = asyncio.run(
        mep.confirm_broker_orders_clear(SimpleNamespace(get_orders=fail_orders), "A1"),
    )
    assert position_ok is False
    assert position_error == "crosstrade_get_positions_failed: CrossTradeAPIError"
    assert orders_ok is False
    assert orders_error == "crosstrade_get_orders_failed: RuntimeError"
    assert "must-not-escape" not in (position_error + orders_error)


def test_post_pass_order_check_is_strict_and_account_scoped():
    trader = SimpleNamespace(
        get_orders=AsyncMock(return_value=[{"account": "APEX2573690000058"}])
    )

    clear, error = asyncio.run(
        mep.confirm_broker_orders_clear(trader, "APEX2573690000058")
    )

    assert clear is False
    assert error == "working broker orders: 1"
    trader.get_orders.assert_awaited_once_with(
        account_name="APEX2573690000058", raise_on_degraded=True,
    )


def test_manual_gate_defers_flat_account_with_working_entry_order():
    session = _FakeSession(account_row=_eval_row(), strategies=[])
    trader = SimpleNamespace(
        get_positions=AsyncMock(return_value=[]),
        get_orders=AsyncMock(return_value=[{
            "account": "BX103090-05", "instrument": "NQ JUN26",
        }]),
        client=SimpleNamespace(close=AsyncMock()),
    )
    sent = []

    with _patch_session(session), \
         patch.object(mep, "send_telegram",
                      lambda msg, no_tg: sent.append(msg) or (True, "OK")), \
         patch.object(mep, "init_trader", lambda no_ct: trader):
        exit_code = mep.run(_args(no_crosstrade=False))

    assert exit_code == 3
    assert session.committed is False
    trader.get_positions.assert_awaited_once_with(
        account_name="BX103090-05", raise_on_degraded=True,
    )
    trader.get_orders.assert_awaited_once_with(
        account_name="BX103090-05", raise_on_degraded=True,
    )
    assert sent and "working broker orders: 1" in sent[0]


def _async_noop():
    """Helper — an awaitable that immediately resolves to None."""
    async def _f():
        return None
    return _f()


# ---------------------------------------------------------------------------
# Gotcha-#83 trigger raises on disable (TOCTOU)
# ---------------------------------------------------------------------------


def test_gotcha83_trigger_raise_on_disable_returns_4():
    """Producer/consumer cross-check: PR #345 trigger raises on TOCTOU race.

    The CLI's Gate A snapshot at L271 shows zero open positions, but a new
    position opens between Gate A and the disable UPDATE. The PR #345
    BEFORE UPDATE trigger raises gotcha_83_violation. The CLI MUST:
      - rollback the txn (MARK_EVAL_PASSED + audit INSERT both undone)
      - emit a REFUSE-TRIGGER Telegram
      - exit non-zero (exit 4)
    """
    # Strategies snapshot shows zero open positions at Gate A — TOCTOU window.
    strategies = [
        {"id": 42, "is_enabled": True, "open_positions": 0},
    ]
    session = _FakeSession(
        account_row=_eval_row(),
        strategies=strategies,
        raise_on_disable=True,
    )
    sent = []
    with _patch_session(session), \
         patch.object(mep, "send_telegram",
                      lambda msg, no_tg: sent.append(msg) or (True, "OK")), \
         patch.object(mep, "init_trader", lambda no_ct: None):
        exit_code = mep.run(_args())

    assert exit_code == 4, f"expected exit 4 on trigger raise, got {exit_code}"
    assert session.rolled_back is True, "txn must rollback when trigger raises"
    assert session.committed is False, "no commit allowed after trigger raise"
    assert sent and "REFUSED" in sent[0]
    assert "gotcha-#83" in sent[0] or "gotcha_83" in sent[0]
    assert "BX103090-05" in sent[0]
    assert "manual override by operator" in sent[0]


# ---------------------------------------------------------------------------
# Happy path
# ---------------------------------------------------------------------------


def test_happy_path_no_crosstrade_returns_0_and_audits():
    """All gates pass → status flips, audit row appended, strategies disable,
    Telegram contains 'manual override by operator'.
    """
    strategies = [
        {"id": 42, "is_enabled": True, "open_positions": 0},
        {"id": 43, "is_enabled": False, "open_positions": 0},  # already off
        {"id": 44, "is_enabled": True, "open_positions": 0},
    ]
    session = _FakeSession(
        account_row=_eval_row(),
        strategies=strategies,
        update_rowcount=1,
        audit_id=777,
    )
    sent = []
    with _patch_session(session), \
         patch.object(mep, "send_telegram",
                      lambda msg, no_tg: sent.append(msg) or (True, "OK")), \
         patch.object(mep, "init_trader", lambda no_ct: None):
        exit_code = mep.run(_args(
            firm_confirmation_url="https://example.invalid/screenshot.png",
            operator="jonathan",
            notes="BX103090-05 peaked 2026-05-20 via firm dashboard",
        ))

    assert exit_code == 0
    assert session.committed is True
    assert session.rolled_back is False
    # Only the is_enabled=True rows should be disabled.
    assert session.disabled_ids == [42, 44]

    assert sent, "exactly one Telegram should fire on happy path"
    body = sent[0]
    assert "EVAL PASS" in body
    assert "manual override by operator" in body
    assert "BX103090-05" in body
    assert "$53,070.38" in body
    assert "jonathan" in body  # operator surfaced in Telegram
    assert "777" in body       # audit id surfaced in Telegram
    assert "https://example.invalid/screenshot.png" in body

    # Verify the SQL writers fired: MARK_EVAL_PASSED + INSERT audit + 2 disables.
    pfa_updates = [c for c in session.calls if "UPDATE prop_farm_accounts" in c]
    inserts = [c for c in session.calls if "INSERT INTO eval_manual_overrides" in c]
    disables = [c for c in session.calls if "UPDATE live_strategies" in c]
    assert len(pfa_updates) == 1
    assert len(inserts) == 1
    assert len(disables) == 2


def test_manual_pass_rechecks_account_read_only_without_flatten():
    session = _FakeSession(account_row=_eval_row(), strategies=[])
    trader = SimpleNamespace(
        get_positions=AsyncMock(return_value=[]),
        get_orders=AsyncMock(return_value=[]),
        flatten_account=AsyncMock(),
        client=SimpleNamespace(close=AsyncMock()),
    )
    sent = []

    with _patch_session(session), \
         patch.object(mep, "send_telegram",
                      lambda msg, no_tg: sent.append(msg) or (True, "OK")), \
         patch.object(mep, "init_trader", lambda no_ct: trader):
        exit_code = mep.run(_args(no_crosstrade=False, yes=True))

    assert exit_code == 0
    assert session.committed is True
    assert trader.get_positions.await_count == 2  # Gate B and post-commit check
    assert trader.get_orders.await_args_list == [
        call(account_name="BX103090-05", raise_on_degraded=True),
        call(account_name="BX103090-05", raise_on_degraded=True),
    ]
    trader.flatten_account.assert_not_awaited()
    assert any("post-pass verified" in message for message in sent)


def test_manual_postcommit_page_delivery_failure_returns_nonzero():
    session = _FakeSession(account_row=_eval_row(), strategies=[])
    trader = SimpleNamespace(
        get_positions=AsyncMock(side_effect=[[], [SimpleNamespace(instrument="NQ", net_pos=1)]]),
        get_orders=AsyncMock(return_value=[]),
        client=SimpleNamespace(close=AsyncMock()),
    )
    calls = []

    def _send(message, no_telegram, **kwargs):
        calls.append((message, kwargs))
        if "POST-PASS BROKER EXPOSURE NEEDS OPERATOR" in message:
            return False, "FAILED:delivery"
        return True, "OK"

    with _patch_session(session), \
         patch.object(mep, "send_telegram", _send), \
         patch.object(mep, "init_trader", lambda no_ct: trader):
        exit_code = mep.run(_args(no_crosstrade=False, yes=True))

    assert exit_code == 7
    assert session.committed is True  # pass remains applied; never roll back on paging failure
    page = next(item for item in calls if "POST-PASS BROKER EXPOSURE" in item[0])
    assert page[1]["subject_id"] == "21"


# ---------------------------------------------------------------------------
# --dry-run
# ---------------------------------------------------------------------------


def test_dry_run_writes_nothing_returns_0():
    """--dry-run must NOT issue any UPDATE / INSERT, but still print actions."""
    strategies = [
        {"id": 42, "is_enabled": True, "open_positions": 0},
    ]
    session = _FakeSession(account_row=_eval_row(), strategies=strategies)
    sent = []
    with _patch_session(session), \
         patch.object(mep, "send_telegram",
                      lambda msg, no_tg: sent.append(msg) or (True, "OK")), \
         patch.object(mep, "init_trader", lambda no_ct: None):
        exit_code = mep.run(_args(dry_run=True))

    assert exit_code == 0
    assert session.committed is False, "dry-run must not commit"
    assert session.disabled_ids == [], "dry-run must not issue UPDATE live_strategies"
    pfa_updates = [c for c in session.calls if "UPDATE prop_farm_accounts" in c]
    inserts = [c for c in session.calls if "INSERT INTO eval_manual_overrides" in c]
    assert pfa_updates == []
    assert inserts == []
    # Telegram still fires with the DRY-RUN prefix.
    assert sent and "DRY-RUN" in sent[0]
    assert "manual override by operator" in sent[0]


# ---------------------------------------------------------------------------
# send_telegram inherits the M3 (no parse_mode) posture
# ---------------------------------------------------------------------------


def test_send_telegram_drops_parse_mode():
    """Inherited from eval_threshold_monitor M3 (issue #340).

    A raw `<` in CrossTrade error bodies / instrument names would otherwise
    cause Telegram to return 400 and silently lose the alert.
    """
    captured = {}

    class _FakeResp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def getcode(self):
            return self.status

    def _fake_urlopen(request, timeout=None):
        captured["url"] = request.full_url
        captured["data"] = request.data
        captured["timeout"] = timeout
        return _FakeResp()

    notification = sys.modules["notify"]
    with patch.object(mep, "TELEGRAM_BOT_TOKEN", "xxx"), \
         patch.object(mep, "TELEGRAM_CHAT_ID", "111"), \
         patch.object(notification, "_load_telegram_environment", lambda: None), \
         patch.dict(notification.os.environ, {
             "TELEGRAM_BOT_TOKEN": "xxx", "TELEGRAM_CHAT_ID": "111",
         }), \
         patch.object(notification.urlrequest, "urlopen", _fake_urlopen), \
         patch.object(notification, "_append_alert_fire", lambda **_row: True), \
         patch.object(notification, "_send_buzz_alert", lambda *_args, **_kwargs: None):
        ok, audit = mep.send_telegram(
            "instrument <NQ.v.0> failed: <oops>",
            no_telegram=False,
        )

    assert ok is True and audit == "OK"
    assert captured, "requests.post must have been called"
    from urllib.parse import parse_qs

    payload = parse_qs(captured["data"].decode())
    assert "parse_mode" not in payload, (
        "M3 regression: parse_mode reappeared — '<' in user-controlled "
        "strings will 400 the request and silently lose the alert"
    )
    assert "<NQ.v.0>" in payload["text"][0]
    assert "<oops>" in payload["text"][0]


def test_send_telegram_non_200_returns_failed():
    """A 401/404/5xx must yield (False, 'FAILED:<code>') not silent OK."""
    class _FakeResp:
        status = 401

        def getcode(self):
            return self.status

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    notification = sys.modules["notify"]
    with patch.object(mep, "TELEGRAM_BOT_TOKEN", "xxx"), \
         patch.object(mep, "TELEGRAM_CHAT_ID", "111"), \
         patch.object(notification, "_load_telegram_environment", lambda: None), \
         patch.dict(notification.os.environ, {
             "TELEGRAM_BOT_TOKEN": "xxx", "TELEGRAM_CHAT_ID": "111",
         }), \
         patch.object(notification.urlrequest, "urlopen", lambda *_args, **_kwargs: _FakeResp()), \
         patch.object(notification, "_append_alert_fire", lambda **_row: True), \
         patch.object(notification, "_send_buzz_alert", lambda *_args, **_kwargs: None):
        ok, audit = mep.send_telegram("msg", no_telegram=False)

    assert ok is False
    assert audit == "FAILED:delivery"


def test_postpass_page_is_audited_even_without_credentials_and_uses_account_subject():
    captured = {}

    def _notify(alert_type, subject_id, severity, message, **kwargs):
        captured.update(alert_type=alert_type, subject_id=subject_id, severity=severity)
        return False

    with patch.object(mep, "notify", _notify), \
         patch.object(mep, "TELEGRAM_BOT_TOKEN", ""), \
         patch.object(mep, "TELEGRAM_CHAT_ID", ""):
        delivered, reason = mep.send_telegram(
            "MANUAL EVAL PASS APPLIED — POST-PASS BROKER EXPOSURE NEEDS OPERATOR",
            no_telegram=False,
            subject_id="241",
        )

    assert delivered is False and reason == "FAILED:delivery"
    assert captured == {
        "alert_type": "eval_pass_postcommit_broker_exposure",
        "subject_id": "241",
        "severity": "CRITICAL",
    }


def test_no_telegram_postpass_page_is_undelivered_and_audited_for_retry():
    captured = {}

    def _notify(alert_type, subject_id, severity, message, **kwargs):
        captured.update(alert_type=alert_type, subject_id=subject_id, kwargs=kwargs)
        return False

    with patch.object(mep, "notify", _notify):
        delivered, reason = mep.send_telegram(
            "MANUAL EVAL PASS APPLIED — POST-PASS BROKER EXPOSURE NEEDS OPERATOR",
            no_telegram=True,
            subject_id="241",
        )

    assert not delivered and reason == "FAILED:delivery"
    assert captured["subject_id"] == "241"
    assert captured["kwargs"]["suppress_telegram"] is True


def test_manual_degraded_postpass_read_uses_verification_alert_type():
    captured = {}

    def _notify(alert_type, subject_id, severity, message, **kwargs):
        captured.update(alert_type=alert_type, subject_id=subject_id, message=message)
        return False

    page = mep.postpass_broker_page(
        "A1", "Apex", "crosstrade_get_positions_failed: TimeoutError",
    )
    with patch.object(mep, "notify", _notify):
        delivered, _reason = mep.send_telegram(page, False, subject_id="17")

    assert not delivered
    assert "BROKER STATE COULD NOT BE VERIFIED" in captured["message"]
    assert "BROKER EXPOSURE NEEDS OPERATOR" not in captured["message"]
    assert captured["alert_type"] == "eval_pass_postcommit_broker_exposure"
    assert captured["subject_id"] == "17"


def test_manual_mixed_ct_error_and_working_order_is_classified_as_exposure():
    mixed = "crosstrade_get_positions_failed: TimeoutError; working broker orders: 1"
    page = mep.postpass_broker_page("A1", "Apex", mixed)

    assert "POST-PASS BROKER EXPOSURE NEEDS OPERATOR" in page
    assert "No conclusion about flatness or exposure is implied" not in page


# ---------------------------------------------------------------------------
# Invalid peak-balance
# ---------------------------------------------------------------------------


def test_invalid_peak_balance_returns_6():
    """Non-numeric --peak-balance is rejected at parse time → exit 6."""
    exit_code = mep.run(_args(peak_balance="not-a-number"))
    assert exit_code == 6


def test_zero_peak_balance_returns_6():
    """A peak of zero or negative is rejected → exit 6."""
    exit_code = mep.run(_args(peak_balance="0"))
    assert exit_code == 6


# ---------------------------------------------------------------------------
# Confirmation prompt
# ---------------------------------------------------------------------------


def test_confirmation_decline_returns_5_without_writing():
    """If operator says anything other than 'yes', abort before any write."""
    strategies = [{"id": 42, "is_enabled": True, "open_positions": 0}]
    session = _FakeSession(account_row=_eval_row(), strategies=strategies)
    sent = []
    with _patch_session(session), \
         patch.object(mep, "send_telegram",
                      lambda msg, no_tg: sent.append(msg) or (True, "OK")), \
         patch.object(mep, "init_trader", lambda no_ct: None), \
         patch("builtins.input", lambda *_args, **_kw: "no"):
        exit_code = mep.run(_args(yes=False))

    assert exit_code == 5
    assert session.committed is False
    pfa_updates = [c for c in session.calls if "UPDATE prop_farm_accounts" in c]
    assert pfa_updates == [], "decline must abort before MARK_EVAL_PASSED"
