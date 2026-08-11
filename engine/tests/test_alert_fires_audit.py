"""Issue #1315 (wave 5 of #1310): `alert_fires` audit rows for the money path.

The whole risk of wave 5 is that an audit write reaches into the executor's event
loop and changes alerting behaviour. These tests pin the three properties that make
that impossible, all of them stated as acceptance criteria on #1315:

  * `record_fire()` never awaits and never raises — an alert path can call it
    without changing its own timing or its own error handling;
  * a write failure (dead pool, missing table, unserialisable payload) is logged and
    swallowed, never propagated into the caller's `try` where it could be mistaken
    for a delivery failure;
  * the pending queue is bounded, so a stalled Postgres degrades the ledger and
    nothing else.

Deliberately importable without `ib_async`: this module tests the audit helper in
isolation plus a static coverage guard over the two money-path files, so it runs in
every environment. The behavioural wiring assertions — which need the real executor
import — live in `test_executor_alert_fires_wiring.py`.
"""
from __future__ import annotations

import ast
import asyncio
import contextlib
import hashlib
import pathlib

import pytest

from src.live import _alert_audit


@pytest.fixture(autouse=True)
def _clean_pending():
    """Isolate the module-level task set between tests."""
    _alert_audit._pending.clear()
    yield
    _alert_audit._pending.clear()


class _CapturingInsert:
    """Stand-in for `_insert` that records rows instead of touching Postgres."""

    def __init__(self, *, delay: float = 0.0, boom: bool = False):
        self.rows: list[dict] = []
        self._delay = delay
        self._boom = boom

    async def __call__(self, row: dict) -> None:
        self.rows.append(row)
        if self._delay:
            await asyncio.sleep(self._delay)
        if self._boom:
            raise RuntimeError("simulated audit write failure")


@pytest.mark.asyncio
async def test_record_fire_schedules_row_without_awaiting(monkeypatch):
    """The caller returns immediately; the row lands on the loop afterwards."""
    capture = _CapturingInsert()
    monkeypatch.setattr(_alert_audit, "_insert", capture)

    _alert_audit.record_fire(
        "critical_task_down",
        "heartbeat",
        severity=_alert_audit.SEVERITY_CRITICAL,
        delivery_action=_alert_audit.ACTION_IMMEDIATE,
        delivered=True,
        message="🚨 executor safety loop DOWN",
    )

    # Nothing has run yet — record_fire scheduled work, it did not perform it.
    assert capture.rows == []
    assert len(_alert_audit._pending) == 1

    await asyncio.sleep(0)  # let the scheduled task run
    assert len(capture.rows) == 1

    row = capture.rows[0]
    assert row["alert_type"] == "critical_task_down"
    assert row["subject_id"] == "heartbeat"
    assert row["severity"] == "CRITICAL"
    assert row["delivery_action"] == "immediate"
    assert row["delivered"] is True
    assert row["source"] == "engine/src/live/executor.py"
    assert row["message_hash"] == hashlib.sha256(
        "🚨 executor safety loop DOWN".encode()
    ).hexdigest()
    assert row["payload"] is None


@pytest.mark.asyncio
async def test_suppressed_alert_records_a_drop_row(monkeypatch):
    """A dedup-suppressed fire is the row #1311 needs most — it must be logged."""
    capture = _CapturingInsert()
    monkeypatch.setattr(_alert_audit, "_insert", capture)

    _alert_audit.record_fire(
        "instrument_dark",
        "ES",
        severity=_alert_audit.SEVERITY_WARNING,
        delivery_action=_alert_audit.ACTION_DROP,
        delivered=False,
    )
    await asyncio.sleep(0)

    assert len(capture.rows) == 1
    assert capture.rows[0]["delivery_action"] == "drop"
    assert capture.rows[0]["delivered"] is False
    # No message is built at the dedup gate, so the hash is legitimately NULL.
    assert capture.rows[0]["message_hash"] is None


@pytest.mark.asyncio
async def test_completed_task_is_released_from_the_pending_set(monkeypatch):
    """Strong refs are held only while in flight — no unbounded growth."""
    monkeypatch.setattr(_alert_audit, "_insert", _CapturingInsert())

    for i in range(5):
        _alert_audit.record_fire(
            "trade",
            str(i),
            severity=_alert_audit.SEVERITY_INFO,
            delivery_action=_alert_audit.ACTION_IMMEDIATE,
            delivered=True,
        )
    assert len(_alert_audit._pending) == 5

    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert _alert_audit._pending == set()


@pytest.mark.asyncio
async def test_write_failure_never_reaches_the_caller(monkeypatch):
    """An exploding audit write must not surface anywhere near the alert path."""
    monkeypatch.setattr(_alert_audit, "_insert", _CapturingInsert(boom=True))

    _alert_audit.record_fire(
        "orphan_quarantine",
        "56",
        severity=_alert_audit.SEVERITY_CRITICAL,
        delivery_action=_alert_audit.ACTION_IMMEDIATE,
        delivered=True,
    )
    # Draining the failing task must not raise into this coroutine either.
    await asyncio.sleep(0)
    await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_unserialisable_payload_degrades_to_null(monkeypatch):
    """A bad payload costs the payload column, never the row and never the alert."""
    capture = _CapturingInsert()
    monkeypatch.setattr(_alert_audit, "_insert", capture)

    _alert_audit.record_fire(
        "reconcile_mismatch",
        "1",
        severity=_alert_audit.SEVERITY_CRITICAL,
        delivery_action=_alert_audit.ACTION_IMMEDIATE,
        delivered=True,
        payload={"unserialisable": object()},
    )
    await asyncio.sleep(0)

    assert len(capture.rows) == 1
    assert capture.rows[0]["payload"] is None


@pytest.mark.asyncio
async def test_queue_full_drops_rather_than_growing(monkeypatch):
    """A stalled Postgres bounds the ledger, it does not bloat executor state."""
    capture = _CapturingInsert(delay=60.0)
    monkeypatch.setattr(_alert_audit, "_insert", capture)
    monkeypatch.setattr(_alert_audit, "_MAX_PENDING", 3)

    for i in range(10):
        _alert_audit.record_fire(
            "stale_tick_suspect",
            str(i),
            severity=_alert_audit.SEVERITY_CRITICAL,
            delivery_action=_alert_audit.ACTION_IMMEDIATE,
            delivered=True,
        )

    assert len(_alert_audit._pending) == 3

    for task in list(_alert_audit._pending):
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


def test_record_fire_outside_a_loop_is_a_noop():
    """Startup probes and sync unit tests call this without a running loop."""
    _alert_audit.record_fire(
        "migration_missing",
        "alert_dedup",
        severity=_alert_audit.SEVERITY_CRITICAL,
        delivery_action=_alert_audit.ACTION_IMMEDIATE,
        delivered=True,
    )
    assert _alert_audit._pending == set()


@pytest.mark.asyncio
async def test_insert_swallows_database_errors(monkeypatch):
    """Fail-open at the DB boundary: the ledger degrades, the executor does not."""
    import sys
    import types

    module = types.ModuleType("src.database.connection")

    def _boom(*_args, **_kwargs):
        raise RuntimeError("pool exhausted")

    module.get_async_db = _boom
    monkeypatch.setitem(sys.modules, "src.database.connection", module)

    # Must return normally despite the connection factory raising.
    await _alert_audit._insert(
        {
            "alert_type": "x",
            "subject_id": "y",
            "severity": "CRITICAL",
            "delivery_action": "immediate",
            "delivered": True,
            "source": _alert_audit.SOURCE_EXECUTOR,
            "message_hash": None,
            "payload": None,
        }
    )


@pytest.mark.asyncio
async def test_audited_send_returns_the_send_result_and_records_it(monkeypatch):
    """Wrapping a detached send must not change what the caller observes."""
    capture = _CapturingInsert()
    monkeypatch.setattr(_alert_audit, "_insert", capture)

    async def _send() -> bool:
        return True

    result = await _alert_audit.audited_send(
        _send(),
        alert_type="leftover_legs",
        subject_id="56:ES",
        severity=_alert_audit.SEVERITY_CRITICAL,
        message="🚨 leftover legs",
    )
    await asyncio.sleep(0)

    assert result is True
    assert capture.rows[0]["delivered"] is True
    assert capture.rows[0]["delivery_action"] == "immediate"


@pytest.mark.asyncio
async def test_audited_send_records_a_failed_send_as_undelivered(monkeypatch):
    capture = _CapturingInsert()
    monkeypatch.setattr(_alert_audit, "_insert", capture)

    async def _send() -> bool:
        return False

    result = await _alert_audit.audited_send(
        _send(),
        alert_type="leftover_legs",
        subject_id="56:ES",
        severity=_alert_audit.SEVERITY_CRITICAL,
    )
    await asyncio.sleep(0)

    assert result is False
    assert capture.rows[0]["delivered"] is False


# ---------------------------------------------------------------------------
# Coverage guard — static, so it runs without `ib_async` and cannot rot silently
# ---------------------------------------------------------------------------


#: The shared transport helper. It is deliberately NOT required to audit itself:
#: several existing tests stub it with a `(self, msg)`-only signature that must keep
#: working, so its *callers* own the row instead — and this guard checks them.
_SHARED_TRANSPORT = "_send_telegram"


def _telegram_senders(path: str) -> dict[str, ast.AST]:
    """Every function that reaches Telegram — directly, or via the shared transport.

    Two shapes count, and missing the second is how the first draft of wave 5 left
    four live alert paths unaudited: a function that builds a `sendMessage` URL
    itself, and a function that hands its message to `self._send_telegram(...)`.
    The latter contains no `api.telegram.org` literal at all, so a URL-only scan
    reports full coverage while the ledger silently misses those alerts.
    """
    tree = ast.parse(pathlib.Path(path).read_text())
    found: dict[str, ast.AST] = {}
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if node.name == _SHARED_TRANSPORT:
            continue
        body = ast.dump(node)
        calls_shared_transport = any(
            isinstance(call.func, ast.Attribute) and call.func.attr == _SHARED_TRANSPORT
            for call in ast.walk(node)
            if isinstance(call, ast.Call)
        )
        if "api.telegram.org" in body or calls_shared_transport:
            found[node.name] = node
    return found


@pytest.mark.parametrize(
    "path",
    ["src/live/executor.py", "src/live/risk.py"],
)
def test_every_telegram_sender_records_an_alert_fire(path):
    """#1315 AC1: no money-path alert may reach Telegram unaudited.

    A static check rather than a behavioural one on purpose — the executor has ~30
    alert paths, most of them reachable only with a live broker, and a new
    `_notify_*` added later would otherwise slip into the ledger's blind spot
    exactly the way wave 5 itself did.
    """
    senders = _telegram_senders(path)
    assert senders, f"no Telegram senders found in {path} — did the file move?"

    unaudited = [
        name
        for name, node in senders.items()
        if not any(
            marker in ast.dump(node) for marker in ("record_fire", "audited_send")
        )
    ]
    assert not unaudited, (
        f"{path}: these alert paths send to Telegram without appending an "
        f"alert_fires row (#1315): {sorted(unaudited)}"
    )


def test_the_coverage_guard_would_catch_an_unaudited_shared_transport_caller(tmp_path):
    """The guard's own regression test — a URL-free sender must still be caught.

    Without this, the guard could quietly revert to a `api.telegram.org`-literal
    scan and keep reporting green while `_send_telegram` callers went unaudited.
    """
    sample = tmp_path / "sample.py"
    sample.write_text(
        "class E:\n"
        "    async def _send_telegram(self, msg):\n"
        "        url = 'https://api.telegram.org/botX/sendMessage'\n"
        "        return url\n"
        "    async def _notify_unaudited(self, msg):\n"
        "        await self._send_telegram(msg)\n"
        "    async def _notify_audited(self, msg):\n"
        "        record_fire('x', 'y', severity='CRITICAL',\n"
        "                    delivery_action='immediate', delivered=True)\n"
        "        await self._send_telegram(msg)\n"
    )
    senders = _telegram_senders(str(sample))
    assert set(senders) == {"_notify_unaudited", "_notify_audited"}
    unaudited = [
        name
        for name, node in senders.items()
        if not any(
            marker in ast.dump(node) for marker in ("record_fire", "audited_send")
        )
    ]
    assert unaudited == ["_notify_unaudited"]
