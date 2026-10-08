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
import builtins
import contextlib
import hashlib
import pathlib
import re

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
    # #1781 (as deployed by #1837): the default outcome is NULL — consumers
    # treat NULL as actionable, so an unclassified silent failure stays visible.
    assert row["outcome"] is None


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
        # #1781: suppression rows opt into a non-actionable outcome explicitly.
        outcome=_alert_audit.OUTCOME_EXPECTED_SUPPRESSED,
    )
    await asyncio.sleep(0)

    assert len(capture.rows) == 1
    assert capture.rows[0]["delivery_action"] == "drop"
    assert capture.rows[0]["delivered"] is False
    assert capture.rows[0]["outcome"] == "expected_suppressed"
    # No message is built at the dedup gate, so the hash is legitimately NULL.
    assert capture.rows[0]["message_hash"] is None


@pytest.mark.asyncio
async def test_record_fire_outcome_lands_in_the_row(monkeypatch):
    """V5.4 (#1802/#1781): the outcome literal is written; default stays NULL.

    Only the deliberately non-actionable paths pass a literal. A row without
    one must carry NULL so every consumer keeps treating it as actionable —
    the fail-open that keeps an unclassified silent failure promotable.
    """
    capture = _CapturingInsert()
    monkeypatch.setattr(_alert_audit, "_insert", capture)

    _alert_audit.record_fire(
        "reconcile_mismatch",
        "1054:GC.v.0",
        severity=_alert_audit.SEVERITY_CRITICAL,
        delivery_action=_alert_audit.ACTION_DROP,
        delivered=False,
        outcome=_alert_audit.OUTCOME_EXPECTED_SUPPRESSED,
    )
    _alert_audit.record_fire(
        "reconcile_mismatch",
        "561:M2K.v.0",
        severity=_alert_audit.SEVERITY_CRITICAL,
        delivery_action=_alert_audit.ACTION_IMMEDIATE,
        delivered=True,
    )
    await asyncio.sleep(0)

    assert len(capture.rows) == 2
    assert capture.rows[0]["outcome"] == _alert_audit.OUTCOME_EXPECTED_SUPPRESSED
    assert capture.rows[1]["outcome"] is None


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


class _FakeSession:
    """Records what `_insert` actually hands to SQLAlchemy."""

    def __init__(self, sink: list[tuple[str, dict]]):
        self._sink = sink

    async def execute(self, statement, params):
        self._sink.append((str(statement), params))


class _FakeDb:
    def __init__(self, sink: list[tuple[str, dict]]):
        self._sink = sink

    async def __aenter__(self):
        return _FakeSession(self._sink)

    async def __aexit__(self, *_exc):
        return False


def _patch_connection(monkeypatch, sink):
    import sys
    import types

    module = types.ModuleType("src.database.connection")
    module.get_async_db = lambda: _FakeDb(sink)
    monkeypatch.setitem(sys.modules, "src.database.connection", module)


@pytest.mark.asyncio
async def test_insert_binds_every_column_of_the_real_statement(monkeypatch):
    """Exercise the REAL `_insert` body — the other tests replace it wholesale.

    Without this the production SQL string is never executed by any test, which is
    exactly the plumbing-correct-but-payload-broken shape a mocked writer hides.
    """
    sink: list[tuple[str, dict]] = []
    _patch_connection(monkeypatch, sink)

    row = {
        "alert_type": "naked_bracket",
        "subject_id": "56:ES.v.0",
        "severity": "CRITICAL",
        "delivery_action": "immediate",
        "delivered": True,
        "outcome": None,
        "source": _alert_audit.SOURCE_EXECUTOR,
        "message_hash": "abc",
        "payload": '{"k": 1}',
        "outcome": "actionable",
    }
    await _alert_audit._insert(row)

    assert len(sink) == 1
    statement, params = sink[0]
    assert params == row
    assert "INSERT INTO alert_fires" in statement
    # Every bind in the statement must be supplied, and every supplied key used.
    binds = set(re.findall(r":(\w+)", statement))
    assert binds == set(row), f"bind/param mismatch: {binds ^ set(row)}"
    assert "CAST(:payload AS jsonb)" in statement


def test_write_gate_rebinds_when_the_event_loop_is_replaced(monkeypatch):
    """A long-lived process that swaps loops must not lose the ledger forever."""
    sink: list[tuple[str, dict]] = []
    _patch_connection(monkeypatch, sink)
    monkeypatch.setattr(_alert_audit, "_write_gate", None)
    monkeypatch.setattr(_alert_audit, "_write_gate_loop", None)

    row = {
        "alert_type": "t", "subject_id": "s", "severity": "CRITICAL",
        "delivery_action": "immediate", "delivered": False, "outcome": None,
        "source": _alert_audit.SOURCE_EXECUTOR, "message_hash": None, "payload": None,
    }

    asyncio.run(_alert_audit._insert(dict(row)))
    first_gate = _alert_audit._write_gate
    asyncio.run(_alert_audit._insert(dict(row)))

    assert len(sink) == 2, "second loop's write was lost — the gate did not rebind"
    assert _alert_audit._write_gate is not first_gate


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


def _names_bound_before(fn: ast.AST) -> dict[str, int]:
    """First line at which each local name is bound inside `fn`."""
    bound: dict[str, int] = {}
    args = fn.args
    for arg in [*args.posonlyargs, *args.args, *args.kwonlyargs]:
        bound[arg.arg] = fn.lineno
    for vararg in (args.vararg, args.kwarg):
        if vararg is not None:
            bound[vararg.arg] = fn.lineno

    def _mark(target: ast.AST, lineno: int) -> None:
        for node in ast.walk(target):
            if isinstance(node, ast.Name):
                bound[node.id] = min(bound.get(node.id, lineno), node.lineno)

    for node in ast.walk(fn):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                _mark(target, node.lineno)
        elif isinstance(node, (ast.AugAssign, ast.AnnAssign)):
            _mark(node.target, node.lineno)
        elif isinstance(node, (ast.For, ast.AsyncFor, ast.comprehension)):
            _mark(node.target, getattr(node, "lineno", fn.lineno))
        elif isinstance(node, ast.withitem) and node.optional_vars is not None:
            _mark(node.optional_vars, fn.lineno)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                name = (alias.asname or alias.name).split(".")[0]
                bound[name] = min(bound.get(name, node.lineno), node.lineno)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            bound.setdefault(node.name, node.lineno)
    return bound


def _module_level_names(tree: ast.Module) -> set[str]:
    # `builtins` explicitly: inside an imported module `__builtins__` is a dict, so
    # `dir(__builtins__)` yields dict methods and every real builtin reads as an
    # unbound local — the guard then fails on `str`, `len`, `bool`, and friends.
    names = set(dir(builtins)) | {"self"}
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            names.update((a.asname or a.name).split(".")[0] for a in node.names)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                names.update(n.id for n in ast.walk(target) if isinstance(n, ast.Name))
    return names


@pytest.mark.parametrize(
    "path",
    ["src/live/executor.py", "src/live/risk.py"],
)
def test_no_audit_call_reads_a_name_bound_later_in_its_function(path):
    """#1315 AC2/AC3: an audit row may not crash the alert path that writes it.

    `record_fire` itself never raises — but an argument evaluated *before* the call
    can. The first draft of wave 5 shipped two `record_fire`s in an early-return
    branch that read locals only assigned further down
    (`subject_id`, `instrument`): `UnboundLocalError` escaping
    `_flush_bar_export_short_rollup` and taking the real alert with it. Only two of
    those branches happened to have tests, so this guard covers the other ~30 by
    construction.
    """
    tree = ast.parse(pathlib.Path(path).read_text())
    module_names = _module_level_names(tree)

    problems: list[str] = []
    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        bound = _names_bound_before(fn)
        for call in ast.walk(fn):
            if not isinstance(call, ast.Call):
                continue
            called = (
                call.func.id
                if isinstance(call.func, ast.Name)
                else getattr(call.func, "attr", "")
            )
            if called not in ("record_fire", "audited_send"):
                continue
            read = {
                n.id
                for n in ast.walk(call)
                if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)
            }
            for name in sorted(read - module_names):
                first = bound.get(name)
                if first is None or first > call.lineno:
                    problems.append(
                        f"{path}:{call.lineno} {fn.name}(): audit call reads "
                        f"'{name}', first bound at line {first}"
                    )
    assert not problems, "\n".join(problems)


def test_the_unbound_name_guard_catches_the_shape_it_was_written_for(tmp_path):
    """Replays the exact #1315 defect: an early-return audit row reading a later local.

    Also pins the false-positive side — builtins and module-level names must not
    trip it, or the guard gets muted the first time someone hits the noise.
    """
    sample = tmp_path / "sample.py"
    sample.write_text(
        "import logging\n"
        "from src.live._alert_audit import record_fire\n"
        "SEVERITY = 'WARNING'\n"
        "def flush(self, pending):\n"
        "    if not pending:\n"
        "        record_fire('x', subject_id, severity=SEVERITY,\n"
        "                    delivery_action=str(len(pending)), delivered=False)\n"
        "        return\n"
        "    subject_id = ','.join(sorted(pending))\n"
        "    record_fire('x', subject_id, severity=SEVERITY,\n"
        "                delivery_action='immediate', delivered=True)\n"
    )
    tree = ast.parse(sample.read_text())
    module_names = _module_level_names(tree)
    fn = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef))
    bound = _names_bound_before(fn)

    flagged = []
    for call in ast.walk(fn):
        if not isinstance(call, ast.Call) or getattr(call.func, "id", "") != "record_fire":
            continue
        for name in sorted(
            {
                n.id
                for n in ast.walk(call)
                if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)
            }
            - module_names
        ):
            first = bound.get(name)
            if first is None or first > call.lineno:
                flagged.append((call.lineno, name))

    # The early-return read is caught; the legitimate one below it is not, and
    # neither `str`/`len` (builtins) nor `SEVERITY`/`logging` (module level) trip.
    assert flagged == [(6, "subject_id")]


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


# ---------------------------------------------------------------------------
# Issue #2104: every Telegram send passes the RALPH_TELEGRAM_MODE gate
# ---------------------------------------------------------------------------


def _first_send_line(node: ast.AST) -> int | None:
    """Line of the first Telegram send inside `node` (URL literal or shared transport)."""
    lines: list[int] = []
    for sub in ast.walk(node):
        if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute) and (
            sub.func.attr == _SHARED_TRANSPORT
        ):
            lines.append(sub.lineno)
        elif isinstance(sub, ast.Constant) and isinstance(sub.value, str) and (
            "api.telegram.org" in sub.value
        ):
            lines.append(sub.lineno)
    return min(lines) if lines else None


def _gate_lines(node: ast.AST) -> list[int]:
    return [
        sub.lineno
        for sub in ast.walk(node)
        if isinstance(sub, ast.Call)
        and (getattr(sub.func, "id", None) or getattr(sub.func, "attr", None))
        == "suppress_if_gated"
    ]


@pytest.mark.parametrize("path", ["src/live/executor.py", "src/live/risk.py"])
def test_every_telegram_sender_is_gated_by_telegram_mode(path):
    """#2104: no money-path alert may reach Telegram without the mode gate.

    Each sender must call `suppress_if_gated(...)` (which writes the DROP row when
    the mode forbids the send) at a line before its first send. Same static shape
    as the #1315 audit guard, for the same reason: a `_notify_*` added later must
    not quietly bypass the switch.
    """
    senders = _telegram_senders(path)
    assert senders, f"no Telegram senders found in {path} — did the file move?"
    ungated = []
    for name, node in senders.items():
        first_send = _first_send_line(node)
        gates = _gate_lines(node)
        if first_send is None or not gates or min(gates) > first_send:
            ungated.append(name)
    assert not ungated, (
        f"{path}: these alert paths reach Telegram without passing "
        f"suppress_if_gated() first (#2104): {sorted(ungated)}"
    )


def test_shared_transport_carries_the_mode_backstop():
    """#2104: `_send_telegram` itself refuses HTTP when the mode forbids it."""
    tree = ast.parse(pathlib.Path("src/live/executor.py").read_text())
    transport = next(
        n for n in ast.walk(tree)
        if isinstance(n, ast.AsyncFunctionDef) and n.name == _SHARED_TRANSPORT
    )
    backstop = [
        c.lineno for c in ast.walk(transport)
        if isinstance(c, ast.Call) and getattr(c.func, "id", "") == "_transport_allows"
    ]
    url_line = _first_send_line(transport)
    assert backstop and url_line and min(backstop) < url_line


def test_the_mode_gate_guard_catches_an_ungated_sender(tmp_path):
    """The #2104 guard's own regression test: an ungated sender must be flagged."""
    sample = tmp_path / "sample.py"
    sample.write_text(
        "class E:\n"
        "    async def _notify_ungated(self, msg):\n"
        "        record_fire('x', 'y', severity='CRITICAL',\n"
        "                    delivery_action='immediate', delivered=True)\n"
        "        await self._send_telegram(msg)\n"
        "    async def _notify_gated_too_late(self, msg):\n"
        "        url = 'https://api.telegram.org/botX/sendMessage'\n"
        "        if suppress_if_gated('x', 'y', severity='CRITICAL'):\n"
        "            return\n"
        "    async def _notify_gated(self, msg):\n"
        "        if suppress_if_gated('x', 'y', severity='CRITICAL'):\n"
        "            return\n"
        "        await self._send_telegram(msg)\n"
    )
    senders = _telegram_senders(str(sample))
    flagged = sorted(
        name for name, node in senders.items()
        if not _gate_lines(node) or min(_gate_lines(node)) > _first_send_line(node)
    )
    assert flagged == ["_notify_gated_too_late", "_notify_ungated"]
