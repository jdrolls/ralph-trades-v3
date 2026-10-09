"""#2186: an OCO double fill observed only as a net REVERSAL (or an over-size
same-side position) must be contained, never adopted as the seat's position.

Before the fix:
  * ``_check_fills_crosstrade`` counted ANY broker position on the instrument as
    "still open" for the ledger row, so a reversal booked nothing and paged nothing;
  * ``_reconcile_positions`` took its "trusting NinjaTrader" branch and wrote the
    reversed quantity into ``current_position`` (runtime +1 vs open ledger -1)
    with no quarantine.

After: a broker position that contradicts the seat's ledger quantity (opposite
sign, or larger magnitude than the booked row) is routed into the SAME
containment the flat-first OCO path uses (``_quarantine_orphan(...,
suppress_recovery=True)`` + the reconcile-mismatch page). Nothing is adopted or
booked. Healthy shapes (in-sync, same-sign smaller, pending entry, shared
account+instrument seats whose net cannot be attributed) keep their behaviour.

Hermetic: the real ``StrategyExecutor`` methods run against stubbed broker/DB seams.
"""
from __future__ import annotations

import asyncio
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

_STUB_MODULE_NAMES = (
    "src.database.connection", "src.database.models", "src.tradovate.auth",
    "src.tradovate.client", "src.tradovate.contracts", "src.tradovate.data",
    "src.tradovate.trading", "src.tradovate.ibkr_feed", "src.crosstrade.auth",
    "src.crosstrade.client", "src.crosstrade.trading", "src.config",
)
_PREEXISTING = {name: sys.modules.get(name) for name in _STUB_MODULE_NAMES}
_MISSING = object()
_PRE_CONFIG = _PREEXISTING["src.config"]
_PRE_MAP = (_PRE_CONFIG.__dict__.get("MINI_INSTRUMENT_MAP", _MISSING)
            if _PRE_CONFIG is not None else _MISSING)
for _module in _STUB_MODULE_NAMES:
    sys.modules.setdefault(_module, MagicMock())
sys.modules["src.config"].MINI_INSTRUMENT_MAP = {}


@pytest.fixture(scope="module", autouse=True)
def _restore_import_stubs_after_module():
    yield
    if _PRE_CONFIG is not None:
        if _PRE_MAP is _MISSING:
            _PRE_CONFIG.__dict__.pop("MINI_INSTRUMENT_MAP", None)
        else:
            _PRE_CONFIG.__dict__["MINI_INSTRUMENT_MAP"] = _PRE_MAP
    for name, previous in _PREEXISTING.items():
        if previous is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = previous


from src.live import executor as ex_mod  # noqa: E402
from src.live.executor import StrategyExecutor  # noqa: E402

ACCOUNT = "SimCT-2186"
_REAL_SLEEP = asyncio.sleep


class _Result:
    def __init__(self, rows=(), rowcount=1):
        self._rows = list(rows)
        self.rowcount = rowcount

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._rows[0] if self._rows else None


class _DB:
    """Records every statement; models the durable seat gate columns."""

    def __init__(self, ledger_rows=()):
        self.ledger_rows = list(ledger_rows)
        self.executions: list[tuple[str, dict]] = []
        self.seat = {"orphan_quarantined_at": None, "orphan_recovery_suppressed": False}

    def __call__(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def execute(self, statement, params=None):
        sql = " ".join(str(statement).split())
        params = dict(params or {})
        self.executions.append((sql, params))
        if "live_strategy_id = ANY(:strategy_ids)" in sql:
            return _Result(rows=[SimpleNamespace(**r) for r in self.ledger_rows
                                 if r["live_strategy_id"] in set(params["strategy_ids"])])
        if "UPDATE live_strategies" in sql and "orphan_quarantined_at = COALESCE" in sql:
            # Monotonic gate write: never weakens an existing quarantine.
            self.seat["orphan_quarantined_at"] = self.seat["orphan_quarantined_at"] or params["ts"]
            self.seat["orphan_recovery_suppressed"] = (
                self.seat["orphan_recovery_suppressed"]
                or bool(params.get("recovery_suppressed", True))
            )
            return _Result(rowcount=1)
        return _Result()

    def gate_writes(self):
        return [s for s, _ in self.executions if "orphan_quarantined_at = COALESCE" in s]


class _Pos(SimpleNamespace):
    pass


def _pos(net, instrument="NQ DEC26", account=ACCOUNT):
    return _Pos(instrument=instrument, net_pos=net, avg_price=20000.0, account_name=account)


class _Trader:
    def __init__(self, *reads):
        self.reads = [list(r) for r in reads]
        self.flattens: list = []
        self.calls = 0

    async def get_positions(self, account_name=None, raise_on_degraded=False):
        assert raise_on_degraded
        self.calls += 1
        return self.reads.pop(0) if len(self.reads) > 1 else list(self.reads[0])

    async def flatten_position(self, *a, **k):  # pragma: no cover - must never run
        self.flattens.append((a, k))
        raise AssertionError("containment must never send an automatic close")


def _strategy(sid=2186, position=-1, account=ACCOUNT, instrument="NQ.v.0", **kw):
    return SimpleNamespace(
        id=sid, current_position=position, broker_account_name=account,
        live_instrument_id=instrument, instrument_id=instrument,
        follower_accounts=[], orphan_quarantined_at=None,
        orphan_recovery_suppressed=False, parameters={}, **kw,
    )


def _executor(strategies, trader, db, monkeypatch):
    ex = StrategyExecutor.__new__(StrategyExecutor)
    ex.broker = "crosstrade"
    ex.running = True
    ex.strategies = list(strategies)
    ex.ct_trader = trader
    ex._last_mismatch_alert_sent = {}
    ex._pending_orders = []
    ex._flatten_pending = set()
    ex._post_session_flatten_failures = {}
    ex.saved: list[tuple[int, int]] = []
    ex.pages: list[tuple] = []
    ex.suppressed_pages: list[tuple] = []
    ex.closes: list = []
    ex.recoveries: list = []

    async def notify(strategy, instrument, db_pos, nt_pos, suppress_telegram=False):
        ex.pages.append((strategy.id, instrument, db_pos, nt_pos, suppress_telegram))

    ex._notify_reconcile_mismatch = notify
    ex._save_strategy_state = lambda s: ex.saved.append((s.id, s.current_position))
    ex._schedule_recovery_suppressed_page = lambda s, i, reason: ex.suppressed_pages.append((s.id, i, reason))
    ex._spawn_orphan_recovery = lambda s, i: ex.recoveries.append((s.id, i))
    ex._close_position = lambda *a, **k: ex.closes.append((a, k)) or True
    ex._had_recent_broker_fill = lambda *a, **k: False
    ex._schedule_ambiguous_reconcile_positions_page = lambda *a, **k: None
    ex._active_canary_lease = lambda *a, **k: None

    async def _no_update():
        return None

    ex._update_position_prices = _no_update
    monkeypatch.setattr(ex_mod, "get_db", db)

    async def _fast_sleep(_s):
        return None

    monkeypatch.setattr(ex_mod.asyncio, "sleep", _fast_sleep)
    return ex


async def _drain():
    for _ in range(3):
        await _REAL_SLEEP(0)


def _assert_contained(ex, strategy, db, ledger_qty):
    assert strategy.current_position == ledger_qty, "broker quantity must NOT be adopted"
    assert all(sid != strategy.id for sid, _ in ex.saved), \
        "the contradicting quantity must never be persisted as strategy state"
    assert strategy.orphan_quarantined_at is not None
    assert strategy.orphan_recovery_suppressed is True
    assert db.seat["orphan_quarantined_at"] is not None and db.seat["orphan_recovery_suppressed"] is True
    assert db.gate_writes(), "durable gate write must use the monotonic COALESCE form"
    assert ex.suppressed_pages and ex.suppressed_pages[0][0] == strategy.id
    assert ex.recoveries == [], "recovery must stay suppressed"
    assert ex.closes == [], "nothing may be booked from the unresolved state"
    assert ex.ct_trader.flattens == []


# ---------------------------------------------------------------------------
# pure classifier
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("ledger,broker,expected", [
    (-1, 1, True), (1, -1, True), (2, -3, True),   # reversal
    (1, 2, True), (-1, -3, True),                   # over-size same side
    (1, 1, False), (-2, -2, False),                 # in sync
    (2, 1, False), (-3, -1, False),                 # same side, smaller (legacy adopt)
    (0, 1, False), (1, 0, False), (0, 0, False),    # handled by orphan / flat paths
])
def test_contradiction_classifier(ledger, broker, expected):
    assert ex_mod._broker_position_contradicts_ledger(ledger, broker) is expected


# ---------------------------------------------------------------------------
# _reconcile_positions
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reconcile_reversal_is_quarantined_not_adopted(monkeypatch):
    s = _strategy(position=-1)
    db = _DB()
    ex = _executor([s], _Trader([_pos(+1)]), db, monkeypatch)
    await ex._reconcile_positions()
    await _drain()
    _assert_contained(ex, s, db, -1)
    assert any(p[:4] == (s.id, "NQ.v.0", -1, 1) for p in ex.pages), "operator page"


@pytest.mark.asyncio
async def test_reconcile_oversize_same_sign_is_quarantined_not_adopted(monkeypatch):
    s = _strategy(position=1)
    db = _DB()
    ex = _executor([s], _Trader([_pos(+2)]), db, monkeypatch)
    await ex._reconcile_positions()
    await _drain()
    _assert_contained(ex, s, db, 1)


@pytest.mark.asyncio
async def test_reconcile_ledger_restored_flat_seat_reversal_is_contained(monkeypatch):
    """Runtime flat but an open ledger row (-1) exists: the restore path makes
    db_pos=-1, and a reversed broker +1 must still be contained."""
    s = _strategy(position=0)
    db = _DB(ledger_rows=[{"id": 1, "live_strategy_id": s.id, "quantity": -1}])
    ex = _executor([s], _Trader([_pos(+1)]), db, monkeypatch)
    await ex._reconcile_positions()
    await _drain()
    _assert_contained(ex, s, db, -1)


@pytest.mark.asyncio
async def test_reconcile_flat_retracted_reversal_is_contained(monkeypatch):
    """First read flat, confirm read shows the reversal: still not adopted."""
    s = _strategy(position=-1)
    db = _DB()
    ex = _executor([s], _Trader([], [_pos(+1)]), db, monkeypatch)
    await ex._reconcile_positions()
    await _drain()
    _assert_contained(ex, s, db, -1)


@pytest.mark.asyncio
async def test_reconcile_in_sync_is_untouched(monkeypatch):
    s = _strategy(position=-1)
    db = _DB()
    ex = _executor([s], _Trader([_pos(-1)]), db, monkeypatch)
    await ex._reconcile_positions()
    await _drain()
    assert s.current_position == -1 and s.orphan_quarantined_at is None
    assert db.gate_writes() == [] and ex.pages == [] and ex.saved == []


@pytest.mark.asyncio
async def test_reconcile_same_sign_smaller_keeps_legacy_adoption(monkeypatch):
    """A same-side broker position SMALLER than the ledger (e.g. a partial
    bracket exit) is not a #2186 contradiction: legacy behaviour is unchanged."""
    s = _strategy(position=2)
    db = _DB()
    ex = _executor([s], _Trader([_pos(+1)]), db, monkeypatch)
    await ex._reconcile_positions()
    await _drain()
    assert s.current_position == 1 and (s.id, 1) in ex.saved
    assert s.orphan_quarantined_at is None and db.gate_writes() == []


@pytest.mark.asyncio
async def test_reconcile_shared_account_instrument_seats_are_not_attributed(monkeypatch):
    """Two seats on the same account+instrument: the broker net is a SUM, so a
    per-seat contradiction cannot be attributed. No quarantine from #2186;
    the pre-existing behaviour for that (#708/#906-guarded) shape is unchanged."""
    a = _strategy(sid=1, position=1)
    b = _strategy(sid=2, position=-2)
    db = _DB()
    ex = _executor([a, b], _Trader([_pos(-1)]), db, monkeypatch)
    await ex._reconcile_positions()
    await _drain()
    assert a.orphan_quarantined_at is None and b.orphan_quarantined_at is None
    assert db.gate_writes() == []


@pytest.mark.asyncio
async def test_restart_hydration_keeps_quarantine_and_never_adopts(monkeypatch):
    """Containment persisted the gate (not the broker quantity). A restarted
    executor hydrates the quarantined seat at its ledger quantity; the next
    reconcile still refuses adoption and does not start auto-recovery."""
    s = _strategy(position=-1)
    db = _DB()
    ex = _executor([s], _Trader([_pos(+1)]), db, monkeypatch)
    await ex._reconcile_positions()
    await _drain()
    assert db.seat["orphan_quarantined_at"] is not None and ex.saved == []

    # Restart: the in-memory object is rebuilt from durable state only.
    hydrated = _strategy(position=-1)          # current_position was never overwritten
    hydrated.orphan_quarantined_at = db.seat["orphan_quarantined_at"]
    hydrated.orphan_recovery_suppressed = db.seat["orphan_recovery_suppressed"]
    ex2 = _executor([hydrated], _Trader([_pos(+1)]), db, monkeypatch)
    await ex2._reconcile_positions()
    await _drain()
    assert hydrated.current_position == -1 and ex2.saved == []
    assert hydrated.orphan_quarantined_at == db.seat["orphan_quarantined_at"]
    assert hydrated.orphan_recovery_suppressed is True
    assert ex2.recoveries == [] and ex2.closes == []


# ---------------------------------------------------------------------------
# _check_fills_crosstrade
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_check_fills_reversal_is_not_still_open_and_is_contained(monkeypatch):
    s = _strategy(position=-1)
    db = _DB()
    ex = _executor([s], _Trader([_pos(+1)]), db, monkeypatch)
    await ex._check_fills_crosstrade()
    await _drain()
    _assert_contained(ex, s, db, -1)
    assert [p[:4] for p in ex.pages] == [(s.id, "NQ.v.0", -1, 1)]
    # The 5 s poll must not re-page every tick (shared 300 s mismatch dedup).
    await ex._check_fills_crosstrade()
    await _drain()
    assert len(ex.pages) == 1


@pytest.mark.asyncio
async def test_check_fills_oversize_same_sign_is_contained(monkeypatch):
    s = _strategy(position=1)
    db = _DB()
    ex = _executor([s], _Trader([_pos(+2)]), db, monkeypatch)
    await ex._check_fills_crosstrade()
    await _drain()
    _assert_contained(ex, s, db, 1)


@pytest.mark.asyncio
async def test_check_fills_healthy_open_position_is_untouched(monkeypatch):
    s = _strategy(position=-1)
    db = _DB()
    ex = _executor([s], _Trader([_pos(-1)]), db, monkeypatch)
    await ex._check_fills_crosstrade()
    await _drain()
    assert s.current_position == -1 and s.orphan_quarantined_at is None
    assert db.gate_writes() == [] and ex.pages == [] and ex.closes == []
