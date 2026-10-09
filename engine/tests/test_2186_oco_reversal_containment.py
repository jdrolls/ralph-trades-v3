"""#2186: an OCO double fill observed only as a net REVERSAL (or an over-size
same-side position) must be contained, never adopted as the seat's position.

Before the fix:
  * ``_check_fills_crosstrade`` counted ANY broker position on the instrument as
    "still open" for the ledger row, so a reversal booked nothing and paged nothing;
  * ``_reconcile_positions`` took its "trusting NinjaTrader" branch and wrote the
    reversed quantity into ``current_position`` (runtime +1 vs open ledger -1)
    with no quarantine.

After: a broker position that contradicts the seat's DURABLE open ledger
quantity (opposite sign, or larger magnitude than the booked row) on >= 2
consecutive observations is contained: runtime quarantine + recovery
suppression applied synchronously, the durable gate persisted off-loop through
the bounded, retrying ``_reassert_orphan_gate``, plus the recovery-suppressed
and reconcile-mismatch pages. A first observation (or an unreadable ledger) is
held: nothing adopted or booked. Healthy shapes (in-sync, same-sign <= ledger
including a lagged snapshot after a partial exit, shared account+instrument
seats whose net cannot be attributed) keep their behaviour.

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

import threading  # noqa: E402
import time  # noqa: E402

ACCOUNT = "SimCT-2186"


def _c(ex):
    """#2186 executor-level containment state (keyed by seat id)."""
    return StrategyExecutor._c2186_state(ex)
SID = 2186


class _Result:
    def __init__(self, rows=(), rowcount=1):
        self._rows = list(rows)
        self.rowcount = rowcount

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._rows[0] if self._rows else None


class _DB:
    """Records every statement; models the open ledger and the durable seat gate.

    ``latency`` is injected into every statement (a blocking ``time.sleep``, as a
    slow Postgres would block a synchronous driver call). ``fail_gate_write``
    makes the durable gate UPDATE raise.
    """

    def __init__(self, ledger_qty=None, latency=0.0, fail_gate_write=False, ledger_rows=None):
        if ledger_rows is not None:
            self.ledger_rows = list(ledger_rows)
        else:
            self.ledger_rows = [] if ledger_qty is None else [
                {"id": 1, "live_strategy_id": SID, "quantity": ledger_qty}
            ]
        self.latency = latency
        self.fail_gate_write = fail_gate_write
        self.fail_row_mark = False
        self.nt_executions: list[dict] = []
        self.executions: list[tuple[str, dict]] = []
        self.threads: set[str] = set()
        self.off_loop_ledger_reads = 0
        self.bounded_calls: list[dict] = []
        self.seat = {"orphan_quarantined_at": None, "orphan_recovery_suppressed": False}
        self._txn = threading.local()
        self.on_execute = None

    def __call__(self, **kwargs):
        if kwargs:
            self.bounded_calls.append(kwargs)
        return self

    def __enter__(self):
        import copy
        stack = self._txn.__dict__.setdefault("stack", [])
        stack.append((copy.deepcopy(self.ledger_rows), dict(self.seat)))
        return self

    def __exit__(self, exc_type, *_):
        rows, seat = self._txn.stack.pop()
        if exc_type is not None:          # rollback: nothing in the txn committed
            self.ledger_rows[:] = rows
            self.seat.clear()
            self.seat.update(seat)
        return False

    def execute(self, statement, params=None):
        sql = " ".join(str(statement).split())
        params = dict(params or {})
        thread = threading.current_thread().name
        if self.on_execute is not None:
            self.on_execute(sql)
        self.executions.append((sql, params))
        if "live_strategy_id = ANY(:strategy_ids)" in sql and thread != "MainThread":
            self.off_loop_ledger_reads += 1
        if not ("live_strategy_id = ANY(:strategy_ids)" in sql and thread == "MainThread"):
            # The pre-existing on-loop flat-seat ledger sweep is not #2186 work.
            self.threads.add(thread)
        if self.latency:
            time.sleep(self.latency)
        if "live_strategy_id = ANY(:strategy_ids)" in sql:
            return _Result(rows=[SimpleNamespace(**r) for r in self.ledger_rows
                                 if r["live_strategy_id"] in set(params["strategy_ids"])])
        if "FROM nt_executions" in sql and "bracket_ids" in params:
            acct = params["account"]
            return _Result(rows=[
                SimpleNamespace(**e) for e in self.nt_executions
                if e["account"].strip().lower() == acct
                and params["start_t"] <= e["nt_time"] <= params["end_t"]
                and (e.get("matched_position_id") == params["pid"]
                     or e["order_id"] in params["bracket_ids"])
            ])
        if "UPDATE live_positions SET close_reason = :reason" in sql:
            if self.fail_row_mark:
                raise RuntimeError("statement timeout")
            for r in self.ledger_rows:
                if r["live_strategy_id"] == params["sid"]:
                    r["close_reason"] = params["reason"]
            return _Result(rowcount=1)
        if "UPDATE live_strategies" in sql and "orphan_quarantined_at = COALESCE" in sql:
            if self.fail_gate_write:
                raise RuntimeError("statement timeout")
            # Monotonic gate write: never weakens an existing quarantine.
            self.seat["orphan_quarantined_at"] = self.seat["orphan_quarantined_at"] or params["ts"]
            self.seat["orphan_recovery_suppressed"] = (
                self.seat["orphan_recovery_suppressed"]
                or bool(params.get("suppressed", params.get("recovery_suppressed", True)))
            )
            return _Result(rowcount=1)
        return _Result()

    def gate_writes(self):
        return [s for s, _ in self.executions if "orphan_quarantined_at = COALESCE" in s]

    def ledger_reads(self):
        """#2186 verdict / hydration reads (bounded, off-loop)."""
        return [None] * self.off_loop_ledger_reads


def _pos(net, instrument="NQ DEC26", account=ACCOUNT):
    return SimpleNamespace(instrument=instrument, net_pos=net, avg_price=20000.0, account_name=account)


class _Trader:
    """Serves scripted snapshots; the last one repeats."""

    def __init__(self, *reads):
        self.reads = [list(r) for r in reads]
        self.flattens: list = []

    async def get_positions(self, account_name=None, raise_on_degraded=False):
        assert raise_on_degraded
        return self.reads.pop(0) if len(self.reads) > 1 else list(self.reads[0])

    async def flatten_position(self, *a, **k):  # pragma: no cover - must never run
        self.flattens.append((a, k))
        raise AssertionError("containment must never send an automatic close")


def _strategy(sid=SID, position=-1, account=ACCOUNT, instrument="NQ.v.0"):
    return SimpleNamespace(
        id=sid, current_position=position, broker_account_name=account,
        live_instrument_id=instrument, instrument_id=instrument,
        follower_accounts=[], orphan_quarantined_at=None,
        orphan_recovery_suppressed=False, parameters={},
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

    async def contradiction_page(strategy, instrument, ledger_qty, broker_qty):
        ex.pages.append((strategy.id, instrument, ledger_qty, broker_qty, False))

    # The #2186 page body (real one exercised in the timing test below).
    ex._send_broker_contradiction_page = contradiction_page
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

    async def _no_defer(*_a, **_k):
        return False, None

    ex._defer_flat_confirmation_when_market_closed = _no_defer
    ex.md_feed = SimpleNamespace(get_bars=lambda *a, **k: __import__("pandas").DataFrame())
    ex._compute_bracket_exit_price = lambda s, close: (close, "test")
    monkeypatch.setattr(ex_mod, "get_db", db)
    monkeypatch.setattr(ex_mod, "get_db_bounded", db)
    return ex


async def _drain():
    for _ in range(5):
        await asyncio.sleep(0)


def _assert_contained(ex, strategy, db, ledger_qty):
    assert strategy.current_position == ledger_qty, "broker quantity must NOT be adopted"
    assert all(sid != strategy.id for sid, _ in ex.saved), \
        "the contradicting quantity must never be persisted as strategy state"
    assert strategy.orphan_quarantined_at is not None
    assert strategy.orphan_recovery_suppressed is True
    assert db.seat["orphan_quarantined_at"] is not None and db.seat["orphan_recovery_suppressed"] is True
    assert db.gate_writes(), "durable gate write must use the monotonic COALESCE form"
    assert all(c.get("statement_timeout") and c.get("lock_timeout") for c in db.bounded_calls), \
        "every containment DB call must be bounded"
    assert "MainThread" not in db.threads, "containment DB work must run off the event loop"
    assert ex.suppressed_pages and ex.suppressed_pages[0][0] == strategy.id
    assert ex.recoveries == [], "recovery must stay suppressed"
    assert ex.closes == [], "nothing may be booked from the unresolved state"
    assert ex.ct_trader.flattens == []


def _assert_untouched(ex, strategy, db):
    assert strategy.orphan_quarantined_at is None and not strategy.orphan_recovery_suppressed
    assert db.gate_writes() == [] and ex.suppressed_pages == []


# ---------------------------------------------------------------------------
# pure classifier
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("ledger,broker,expected", [
    (-1, 1, True), (1, -1, True), (2, -3, True),   # reversal
    (1, 2, True), (-1, -3, True),                   # over-size same side
    (1, 1, False), (-2, -2, False),                 # in sync
    (2, 1, False), (-3, -1, False),                 # same side, smaller (partial exit / lag)
    (0, 1, False), (1, 0, False), (0, 0, False),    # handled by orphan / flat paths
])
def test_contradiction_classifier(ledger, broker, expected):
    assert ex_mod._broker_position_contradicts_ledger(ledger, broker) is expected


# ---------------------------------------------------------------------------
# _reconcile_positions
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reconcile_reversal_is_held_then_quarantined_not_adopted(monkeypatch):
    s = _strategy(position=-1)
    db = _DB(ledger_qty=-1)
    ex = _executor([s], _Trader([_pos(+1)]), db, monkeypatch)
    await ex._reconcile_positions()
    await _drain()
    # First observation: held (not adopted), not yet contained.
    assert s.current_position == -1 and ex.saved == []
    _assert_untouched(ex, s, db)
    await ex._reconcile_positions()
    await _drain()
    _assert_contained(ex, s, db, -1)
    assert any(p[:4] == (s.id, "NQ.v.0", -1, 1) for p in ex.pages), "operator page"


@pytest.mark.asyncio
async def test_reconcile_oversize_same_sign_vs_durable_ledger_is_quarantined(monkeypatch):
    s = _strategy(position=1)
    db = _DB(ledger_qty=1)
    ex = _executor([s], _Trader([_pos(+2)]), db, monkeypatch)
    for _ in range(2):
        await ex._reconcile_positions()
        await _drain()
    _assert_contained(ex, s, db, 1)


@pytest.mark.asyncio
async def test_sol_repro_runtime_reduced_below_ledger_then_lagged_snapshot_is_not_a_contradiction(monkeypatch):
    """Sol r1 HIGH-1: durable ledger=2, a reconcile already reduced runtime to 1
    (partial exit), then a LAGGED broker snapshot still shows 2. Against the
    durable ledger this is same-side and <= ledger: never quarantined, on any
    number of observations (merge-base behaviour: adopt the broker size)."""
    s = _strategy(position=1)
    db = _DB(ledger_qty=2)
    ex = _executor([s], _Trader([_pos(+2)]), db, monkeypatch)
    for _ in range(3):
        await ex._reconcile_positions()
        await _drain()
    _assert_untouched(ex, s, db)
    assert s.current_position == 2 and (s.id, 2) in ex.saved


@pytest.mark.asyncio
async def test_sol_repro_on_the_fill_poll_is_not_a_contradiction(monkeypatch):
    s = _strategy(position=1)
    db = _DB(ledger_qty=2)
    ex = _executor([s], _Trader([_pos(+2)]), db, monkeypatch)
    for _ in range(3):
        await ex._check_fills_crosstrade()
        await _drain()
    _assert_untouched(ex, s, db)
    assert ex.closes == [] and s.current_position == 1


@pytest.mark.asyncio
async def test_single_lagged_contradictory_snapshot_never_quarantines(monkeypatch):
    """Debounce: a contradiction must persist across >= 2 CONSECUTIVE
    observations. One stray snapshot between consistent ones is held (nothing
    adopted or booked) and then forgotten."""
    s = _strategy(position=-1)
    db = _DB(ledger_qty=-1)
    ex = _executor([s], _Trader([_pos(+1)], [_pos(-1)], [_pos(+1)], [_pos(-1)]), db, monkeypatch)
    for _ in range(4):
        await ex._check_fills_crosstrade()
        await _drain()
    _assert_untouched(ex, s, db)
    assert s.current_position == -1 and ex.closes == []


@pytest.mark.asyncio
async def test_reconcile_ledger_restored_flat_seat_reversal_is_contained(monkeypatch):
    """Runtime flat but an open ledger row (-1) exists: the restore path makes
    db_pos=-1, and a reversed broker +1 must still be contained."""
    s = _strategy(position=0)
    db = _DB(ledger_qty=-1)
    ex = _executor([s], _Trader([_pos(+1)]), db, monkeypatch)
    for _ in range(2):
        await ex._reconcile_positions()
        await _drain()
    _assert_contained(ex, s, db, -1)


@pytest.mark.asyncio
async def test_reconcile_flat_retracted_reversal_is_never_adopted(monkeypatch):
    """First read flat, confirm read shows the reversal: held, then contained."""
    s = _strategy(position=-1)
    db = _DB(ledger_qty=-1)
    ex = _executor([s], _Trader([], [_pos(+1)]), db, monkeypatch)
    await ex._reconcile_positions()
    await _drain()
    assert s.current_position == -1 and ex.saved == []
    await ex._reconcile_positions()
    await _drain()
    _assert_contained(ex, s, db, -1)


@pytest.mark.asyncio
async def test_reconcile_in_sync_is_untouched_and_reads_no_ledger(monkeypatch):
    """In sync: untouched. The only ledger read is the one-time hydration check
    (bounded, off-loop); later in-sync cycles read nothing."""
    s = _strategy(position=-1)
    db = _DB(ledger_qty=-1)
    ex = _executor([s], _Trader([_pos(-1)]), db, monkeypatch)
    for _ in range(3):
        await ex._reconcile_positions()
        await _drain()
    assert s.current_position == -1
    _assert_untouched(ex, s, db)
    # One-time hydration only: the ledger prefilter + the durable double-fill
    # evidence read (Sol r7). Later in-sync cycles read nothing.
    assert ex.pages == [] and ex.saved == [] and len(db.ledger_reads()) == 2


@pytest.mark.asyncio
async def test_reconcile_same_sign_smaller_keeps_legacy_adoption(monkeypatch):
    """A same-side broker position SMALLER than the ledger (a partial bracket
    exit) is not a #2186 contradiction: legacy behaviour is unchanged."""
    s = _strategy(position=2)
    db = _DB(ledger_qty=2)
    ex = _executor([s], _Trader([_pos(+1)]), db, monkeypatch)
    await ex._reconcile_positions()
    await _drain()
    assert s.current_position == 1 and (s.id, 1) in ex.saved
    _assert_untouched(ex, s, db)


@pytest.mark.asyncio
async def test_reconcile_shared_account_instrument_seats_are_not_attributed(monkeypatch):
    """Two seats on the same account+instrument: the broker net is a SUM, so a
    per-seat contradiction cannot be attributed. No #2186 quarantine."""
    a = _strategy(sid=1, position=1)
    b = _strategy(sid=2, position=-2)
    db = _DB(ledger_qty=1)
    ex = _executor([a, b], _Trader([_pos(-1)]), db, monkeypatch)
    for _ in range(2):
        await ex._reconcile_positions()
        await _drain()
    assert a.orphan_quarantined_at is None and b.orphan_quarantined_at is None
    assert db.gate_writes() == []


@pytest.mark.asyncio
async def test_ledger_read_failure_holds_without_adopting_or_quarantining(monkeypatch):
    s = _strategy(position=-1)
    db = _DB(ledger_qty=-1)
    ex = _executor([s], _Trader([_pos(+1)]), db, monkeypatch)

    def _boom(_ids):
        return None

    ex._read_open_ledger_rows_bounded = _boom
    for _ in range(3):
        await ex._reconcile_positions()
        await _drain()
    assert s.current_position == -1 and ex.saved == []
    _assert_untouched(ex, s, db)


@pytest.mark.asyncio
async def test_restart_hydration_keeps_quarantine_and_never_adopts(monkeypatch):
    """Containment persisted the gate (not the broker quantity). A restarted
    executor hydrates the quarantined seat at its ledger quantity; the next
    reconciles still refuse adoption and do not start auto-recovery."""
    s = _strategy(position=-1)
    db = _DB(ledger_qty=-1)
    ex = _executor([s], _Trader([_pos(+1)]), db, monkeypatch)
    for _ in range(2):
        await ex._reconcile_positions()
        await _drain()
    assert db.seat["orphan_quarantined_at"] is not None and ex.saved == []

    hydrated = _strategy(position=-1)          # current_position was never overwritten
    hydrated.orphan_quarantined_at = db.seat["orphan_quarantined_at"]
    hydrated.orphan_recovery_suppressed = db.seat["orphan_recovery_suppressed"]
    ex2 = _executor([hydrated], _Trader([_pos(+1)]), db, monkeypatch)
    for _ in range(2):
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
    db = _DB(ledger_qty=-1)
    ex = _executor([s], _Trader([_pos(+1)]), db, monkeypatch)
    for _ in range(2):
        await ex._check_fills_crosstrade()
        await _drain()
    _assert_contained(ex, s, db, -1)
    assert [p[:4] for p in ex.pages] == [(s.id, "NQ.v.0", -1, 1)]
    # The 5 s poll must not re-page every tick (shared 300 s mismatch dedup).
    await ex._check_fills_crosstrade()
    await _drain()
    assert len(ex.pages) == 1


@pytest.mark.asyncio
async def test_already_contained_seat_issues_no_repeated_reads_or_writes(monkeypatch):
    s = _strategy(position=-1)
    db = _DB(ledger_qty=-1)
    ex = _executor([s], _Trader([_pos(+1)]), db, monkeypatch)
    for _ in range(2):
        await ex._check_fills_crosstrade()
        await _drain()
    _assert_contained(ex, s, db, -1)
    writes, reads, statements = len(db.gate_writes()), len(db.ledger_reads()), len(db.executions)
    for _ in range(5):
        await ex._check_fills_crosstrade()
        await _drain()
    for _ in range(2):
        await ex._reconcile_positions()
        await _drain()
    assert len(db.gate_writes()) == writes, "no repeated suppression write on a contained seat"
    # Only the one-time hydration check reads the ledger again (runtime -1 vs
    # ledger -1 is consistent); the contained seat itself is never re-read.
    assert len(db.ledger_reads()) == reads + 1
    assert len(ex.suppressed_pages) == 1


@pytest.mark.asyncio
async def test_check_fills_oversize_same_sign_is_contained(monkeypatch):
    s = _strategy(position=1)
    db = _DB(ledger_qty=1)
    ex = _executor([s], _Trader([_pos(+2)]), db, monkeypatch)
    for _ in range(2):
        await ex._check_fills_crosstrade()
        await _drain()
    _assert_contained(ex, s, db, 1)


@pytest.mark.asyncio
async def test_check_fills_healthy_open_position_is_untouched(monkeypatch):
    s = _strategy(position=-1)
    db = _DB(ledger_qty=-1)
    ex = _executor([s], _Trader([_pos(-1)]), db, monkeypatch)
    for _ in range(3):
        await ex._check_fills_crosstrade()
        await _drain()
    assert s.current_position == -1
    _assert_untouched(ex, s, db)
    assert ex.pages == [] and ex.closes == [] and db.executions == []


# ---------------------------------------------------------------------------
# Sol r1 HIGH-2: the event loop is never blocked by containment DB work
# ---------------------------------------------------------------------------


async def _max_loop_stall(coro_factory, period=0.005):
    stalls: list[float] = []
    done = asyncio.Event()

    async def _ticker():
        last = time.perf_counter()
        while not done.is_set():
            await asyncio.sleep(period)
            now = time.perf_counter()
            stalls.append(now - last - period)
            last = now

    ticker = asyncio.create_task(_ticker())
    try:
        await coro_factory()
    finally:
        done.set()
        await ticker
    return max(stalls) if stalls else 0.0


@pytest.mark.asyncio
async def test_300ms_db_latency_does_not_block_the_event_loop(monkeypatch):
    """Sol r1 + r4: every DB statement takes 300 ms and the Telegram POST takes
    500 ms. The REAL #2186 page helper runs (gate, shared ``_send_telegram``
    transport, ``record_fire``, ``nt_rejection_events`` audit) with only the HTTP
    transport faked. The loop never stalls and the fill pass never waits for
    the page."""
    import httpx

    posts: list[float] = []

    class _Resp:
        status_code = 200

        def raise_for_status(self):
            return None

        def json(self):
            return {"ok": True}

    class _Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

        async def post(self, url, json=None):
            await asyncio.sleep(0.5)
            posts.append(time.perf_counter())
            return _Resp()

    monkeypatch.setattr(httpx, "AsyncClient", _Client)
    monkeypatch.setenv("RALPH_TELEGRAM_MODE", "all")
    # Credentials only (order-independent of other modules' config stubs).
    monkeypatch.setattr(
        sys.modules["src.config"], "get_settings",
        lambda: SimpleNamespace(telegram_bot_token="t", telegram_chat_id="c"), raising=False,
    )
    s = _strategy(position=-1)
    db = _DB(ledger_qty=-1, latency=0.3)
    ex = _executor([s], _Trader([_pos(+1)]), db, monkeypatch)
    del ex._send_broker_contradiction_page          # the REAL helper from here on
    ex.recorded_fires: list[tuple] = []
    monkeypatch.setattr(
        ex_mod, "record_fire",
        lambda alert_type, subject, **kw: ex.recorded_fires.append((alert_type, subject, kw)),
    )
    _c(ex)["hydration_checked"].add(s.id)

    async def _two_polls():
        for _ in range(2):
            await ex._check_fills_crosstrade()
        # The pass that contained the seat returned without waiting on the page.
        assert posts == [], "the fill pass must not await the Telegram send"

    stall = await _max_loop_stall(_two_polls)
    tasks = list(vars(ex).get("_broker_contradiction_page_tasks", set()))
    assert tasks, "the page is a detached task"
    await asyncio.gather(*tasks)
    _assert_contained(ex, s, db, -1)
    assert db.ledger_reads() and db.gate_writes()
    assert stall < 0.1, f"event loop stalled {stall:.3f}s behind containment DB / alert work"
    assert len(posts) == 1
    assert [f[0] for f in ex.recorded_fires] == ["reconcile_mismatch"]
    assert ex.recorded_fires[0][2]["delivered"] is True
    audit = [sql for sql, _ in db.executions if "INSERT INTO nt_rejection_events" in sql]
    assert audit, "audit row written"


@pytest.mark.asyncio
async def test_persist_failure_keeps_runtime_containment_and_queues_retry(monkeypatch):
    s = _strategy(position=-1)
    db = _DB(ledger_qty=-1, fail_gate_write=True)
    ex = _executor([s], _Trader([_pos(+1)]), db, monkeypatch)
    for _ in range(2):
        await ex._check_fills_crosstrade()
        await _drain()
    # Runtime containment stands: no entry can be dispatched for the seat.
    assert s.orphan_quarantined_at is not None and s.orphan_recovery_suppressed is True
    assert s.current_position == -1 and ex.closes == [] and ex.recoveries == []
    assert db.seat["orphan_quarantined_at"] is None
    assert s.id in _c(ex)["persist_pending"], "durable gate queued for retry"
    # The existing sweep retry persists it once the DB recovers.
    db.fail_gate_write = False
    await ex._retry_orphan_gate_repersists()
    assert db.seat["orphan_quarantined_at"] is not None and db.seat["orphan_recovery_suppressed"] is True
    assert s.id not in _c(ex)["persist_pending"]


# ---------------------------------------------------------------------------
# Sol r2
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sol_r2_close_race_during_ledger_read_never_contains(monkeypatch):
    """Sol r2 HIGH-1 probe: observation 1 is held; during observation 2's
    offloaded ledger read the seat is CLOSED (runtime 0, row closed, broker
    flat). The stale verdict must be dropped and the debounce reset, leaving a
    healthy flat seat un-quarantined."""
    s = _strategy(position=-1)
    db = _DB(ledger_qty=-1)
    trader = _Trader([_pos(+1)])
    ex = _executor([s], trader, db, monkeypatch)
    _c(ex)["hydration_checked"].add(s.id)
    real_read = ex._read_open_ledger_rows_bounded
    calls = {"n": 0}

    def _read_with_concurrent_close(ids):
        rows = real_read(ids)                 # stale snapshot: the row was still open
        calls["n"] += 1
        if calls["n"] == 2:
            s.current_position = 0            # the close lands while the read is in flight
            s._last_closed_position_id = 1
            db.ledger_rows.clear()
            trader.reads = [[]]
        return rows

    ex._read_open_ledger_rows_bounded = _read_with_concurrent_close
    await ex._reconcile_positions()           # observation 1: held
    await _drain()
    await ex._reconcile_positions()           # observation 2: close races the read
    await _drain()
    for _ in range(2):                        # broker/runtime/ledger now all flat
        await ex._reconcile_positions()
        await _drain()
    assert s.current_position == 0
    _assert_untouched(ex, s, db)
    assert vars(ex).get("_broker_contradiction_obs", {}).get(s.id) is None


@pytest.mark.asyncio
async def test_sol_r2_broker_consistent_on_the_locked_reread_never_contains(monkeypatch):
    """The second observation passes the epoch check, but the strict broker
    re-read under the seat lock no longer shows the contradiction: dropped."""
    s = _strategy(position=-1)
    db = _DB(ledger_qty=-1)
    # full snapshot obs1, full snapshot obs2, locked strict re-read: consistent.
    trader = _Trader([_pos(+1)], [_pos(+1)], [_pos(-1)])
    ex = _executor([s], trader, db, monkeypatch)
    _c(ex)["hydration_checked"].add(s.id)
    for _ in range(2):
        await ex._reconcile_positions()
        await _drain()
    _assert_untouched(ex, s, db)
    assert s.current_position == -1 and ex.saved == []


@pytest.mark.asyncio
async def test_sol_r2_ambiguous_ledger_is_never_adopted_and_contains_when_persistent(monkeypatch):
    """Sol r2 HIGH-2 probe: two open ledger rows of -1 vs broker +1. Before,
    the "no single row" verdict fell through to the trusting-NT adoption."""
    s = _strategy(position=-1)
    db = _DB(ledger_rows=[{"id": 1, "live_strategy_id": SID, "quantity": -1},
                          {"id": 2, "live_strategy_id": SID, "quantity": -1}])
    ex = _executor([s], _Trader([_pos(+1)]), db, monkeypatch)
    await ex._reconcile_positions()
    await _drain()
    assert s.current_position == -1 and ex.saved == [], "ambiguity is never permission to adopt"
    assert any(p[:4] == (s.id, "NQ.v.0", -1, 1) for p in ex.pages), "held ambiguity is paged"
    _assert_untouched(ex, s, db)
    await ex._reconcile_positions()
    await _drain()
    _assert_contained(ex, s, db, -1)


@pytest.mark.asyncio
async def test_missing_ledger_row_with_reversed_broker_is_held_then_contained(monkeypatch):
    s = _strategy(position=-1)
    db = _DB(ledger_qty=None)
    ex = _executor([s], _Trader([_pos(+1)]), db, monkeypatch)
    await ex._reconcile_positions()
    await _drain()
    assert s.current_position == -1 and ex.saved == []
    _assert_untouched(ex, s, db)
    await ex._reconcile_positions()
    await _drain()
    _assert_contained(ex, s, db, -1)


@pytest.mark.asyncio
async def test_missing_ledger_row_same_side_smaller_keeps_legacy(monkeypatch):
    s = _strategy(position=2)
    db = _DB(ledger_qty=None)
    ex = _executor([s], _Trader([_pos(+1)]), db, monkeypatch)
    await ex._reconcile_positions()
    await _drain()
    assert s.current_position == 1 and (s.id, 1) in ex.saved
    _assert_untouched(ex, s, db)


@pytest.mark.asyncio
async def test_sol_r2_pre_patch_adopted_reversal_is_contained_at_hydration(monkeypatch):
    """Sol r2 MEDIUM: a reversal adopted BEFORE #2186 was persisted, so after a
    restart runtime +1 == broker +1 and the equality fast path never looks. The
    one-time hydration prefilter flags it; the debounced, locked verdict
    against the current broker contains it; nothing is adopted, closed or booked."""
    s = _strategy(position=+1)
    db = _DB(ledger_qty=-1)
    ex = _executor([s], _Trader([_pos(+1)]), db, monkeypatch)
    await ex._reconcile_positions()
    await _drain()
    assert s.id in _c(ex)["hydration_pending"]
    _assert_untouched(ex, s, db)              # first observation: held
    await ex._reconcile_positions()
    await _drain()
    assert s.orphan_quarantined_at is not None and s.orphan_recovery_suppressed is True
    assert db.seat["orphan_recovery_suppressed"] is True and db.gate_writes()
    assert ex.saved == [] and ex.closes == [] and ex.recoveries == []
    assert ex.suppressed_pages and ex.suppressed_pages[0][0] == s.id
    assert "MainThread" not in db.threads
    assert s.id not in _c(ex)["hydration_pending"]
    reads = len(db.ledger_reads())
    await ex._reconcile_positions()
    await _drain()
    assert len(db.ledger_reads()) == reads, "hydration check runs once per seat"


@pytest.mark.asyncio
async def test_sol_r3_pre_patch_adopted_oversize_is_contained_at_hydration(monkeypatch):
    """Sol r3 HIGH driver: ledger 1, broker 2, runtime 2 (an over-size adopted
    before #2186). The full rule (same-side larger than the ledger) applies at
    hydration, confirmed against the current broker: contained."""
    s = _strategy(position=2)
    db = _DB(ledger_qty=1)
    ex = _executor([s], _Trader([_pos(+2)]), db, monkeypatch)
    for _ in range(2):
        await ex._reconcile_positions()
        await _drain()
    # Containment never rewrites runtime: the hydrated value stays, held by the gate.
    _assert_contained(ex, s, db, 2)
    assert ex.saved == [] and ex.closes == []


@pytest.mark.asyncio
async def test_sol_r3_hydration_debounce_survives_consistent_fill_polls(monkeypatch):
    """Between the two reconcile observations the 5 s fill poll sees runtime ==
    broker; that must not reset the hydration suspect's streak."""
    s = _strategy(position=2)
    db = _DB(ledger_qty=1)
    ex = _executor([s], _Trader([_pos(+2)]), db, monkeypatch)
    await ex._reconcile_positions()
    await _drain()
    for _ in range(3):
        await ex._check_fills_crosstrade()
        await _drain()
    await ex._reconcile_positions()
    await _drain()
    _assert_contained(ex, s, db, 2)


@pytest.mark.asyncio
async def test_sol_r3_hydrated_seat_matching_ledger_and_broker_is_untouched(monkeypatch):
    """Negative: ledger 2, runtime 2, broker 2 — verified, never quarantined."""
    s = _strategy(position=2)
    db = _DB(ledger_qty=2)
    ex = _executor([s], _Trader([_pos(+2)]), db, monkeypatch)
    for _ in range(3):
        await ex._reconcile_positions()
        await _drain()
    _assert_untouched(ex, s, db)
    assert s.id not in _c(ex)["hydration_pending"]
    assert s.current_position == 2 and ex.saved == []


@pytest.mark.asyncio
async def test_hydration_suspect_whose_broker_now_matches_ledger_is_released(monkeypatch):
    """Runtime 2 contradicts ledger 1, but the CURRENT broker is 1: the broker
    disagreement goes through the normal branch (legacy same-side adoption to
    the ledger size); never quarantined."""
    s = _strategy(position=2)
    db = _DB(ledger_qty=1)
    ex = _executor([s], _Trader([_pos(+1)]), db, monkeypatch)
    for _ in range(3):
        await ex._reconcile_positions()
        await _drain()
    _assert_untouched(ex, s, db)
    assert s.current_position == 1


@pytest.mark.asyncio
async def test_hydration_check_consistent_seat_is_untouched(monkeypatch):
    s = _strategy(position=-1)
    db = _DB(ledger_qty=-1)
    ex = _executor([s], _Trader([_pos(-1)]), db, monkeypatch)
    await ex._reconcile_positions()
    await _drain()
    _assert_untouched(ex, s, db)
    assert s.id in _c(ex)["hydration_checked"]


@pytest.mark.asyncio
async def test_sol_r2_close_race_with_lagged_broker_is_dropped_by_the_epoch_check(monkeypatch):
    """Same race, but the broker re-read is still LAGGED (+1), so only the seat
    epoch (runtime position / last closed id / gate generation) can tell the
    verdict is stale. Observation 2 must not contain."""
    s = _strategy(position=-1)
    db = _DB(ledger_qty=-1)
    ex = _executor([s], _Trader([_pos(+1)]), db, monkeypatch)
    _c(ex)["hydration_checked"].add(s.id)
    real_read = ex._read_open_ledger_rows_bounded
    calls = {"n": 0}

    def _read_with_concurrent_close(ids):
        rows = real_read(ids)
        calls["n"] += 1
        if calls["n"] == 2:
            s.current_position = 0
            s._last_closed_position_id = 1
            db.ledger_rows.clear()
        return rows

    ex._read_open_ledger_rows_bounded = _read_with_concurrent_close
    for _ in range(2):
        await ex._reconcile_positions()
        await _drain()
    assert calls["n"] == 2
    _assert_untouched(ex, s, db)
    assert vars(ex).get("_broker_contradiction_obs", {}).get(s.id) is None


# ---------------------------------------------------------------------------
# Sol r4: no ordinary exit booking against an unresolved contradiction
# ---------------------------------------------------------------------------


def _contain_long_reversed_to_short(monkeypatch, db=None):
    """Ledger +1 (original long); TP and SL both filled, so the broker shows -1."""
    s = _strategy(position=1)
    db = db or _DB(ledger_qty=1)
    trader = _Trader([_pos(-1)])
    ex = _executor([s], trader, db, monkeypatch)
    _c(ex)["hydration_checked"].add(s.id)
    return s, db, trader, ex


@pytest.mark.asyncio
async def test_sol_r4_operator_flatten_after_reversal_books_no_strategy_exit(monkeypatch):
    """Sol r4 HIGH-1 scenario: TP closes the original long, the SL leg reverses
    it (broker -1), the operator flattens, and delayed native history would let
    the ordinary flat-poll / reconcile close book the SL fill as the strategy
    exit (wrong price and P&L). While the contradiction is unresolved nothing is
    booked; the open row stays visible with the durable marker, paged once."""
    s, db, trader, ex = _contain_long_reversed_to_short(monkeypatch)
    for _ in range(2):
        await ex._check_fills_crosstrade()
        await _drain()
    _assert_contained(ex, s, db, 1)
    assert db.ledger_rows[0]["close_reason"] == "unresolved_broker_contradiction"
    assert s.id in _c(ex)["marked"]
    pages_before = len(ex.pages)

    trader.reads = [[]]                          # operator flattened the -1
    for _ in range(4):
        await ex._check_fills_crosstrade()
        await _drain()
    for _ in range(2):
        await ex._reconcile_positions()
        await _drain()
    assert ex.closes == [], "no ordinary strategy exit may be booked"
    assert s.current_position == 1 and ex.saved == []
    assert db.ledger_rows and db.ledger_rows[0].get("closed_at") is None, "row stays open/unresolved"
    refusal_pages = [p for p in ex.pages[pages_before:] if p[3] == 0]
    assert len(refusal_pages) == 1, "booking refusal paged once"


@pytest.mark.asyncio
async def test_sol_r4_restart_keeps_refusing_exit_booking_from_the_durable_marker(monkeypatch):
    """After a restart the seat hydrates quarantined + suppressed with the row
    marker; the broker is flat. Neither the fill poll (before hydration has
    read the marker) nor reconcile (after it) books an exit."""
    db = _DB(ledger_rows=[{"id": 1, "live_strategy_id": SID, "quantity": 1,
                           "close_reason": "unresolved_broker_contradiction"}])
    s = _strategy(position=1)
    s.orphan_quarantined_at = datetime_now()
    s.orphan_recovery_suppressed = True
    ex = _executor([s], _Trader([]), db, monkeypatch)
    await ex._check_fills_crosstrade()            # before the hydration read
    await _drain()
    assert ex.closes == []
    for _ in range(2):
        await ex._reconcile_positions()
        await _drain()
    await ex._check_fills_crosstrade()
    await _drain()
    assert s.id in _c(ex)["unresolved"]
    assert ex.closes == [] and ex.saved == [] and s.current_position == 1


@pytest.mark.asyncio
async def test_unmarked_healthy_seat_still_books_its_bracket_exit(monkeypatch):
    """Control: an ordinary seat (no contradiction, not quarantined) whose
    broker goes flat still books its bracket exit through the normal path."""
    s = _strategy(position=1)
    db = _DB(ledger_qty=1)
    ex = _executor([s], _Trader([]), db, monkeypatch)
    _c(ex)["hydration_checked"].add(s.id)
    await ex._check_fills_crosstrade()
    await _drain()
    assert len(ex.closes) == 1


@pytest.mark.asyncio
async def test_row_marker_failure_is_retried_while_booking_stays_refused(monkeypatch):
    s, db, trader, ex = _contain_long_reversed_to_short(monkeypatch)
    db.fail_row_mark = True
    for _ in range(2):
        await ex._check_fills_crosstrade()
        await _drain()
    assert s.id in _c(ex)["unresolved"]
    assert s.id not in _c(ex)["marked"]
    assert db.ledger_rows[0].get("close_reason") is None
    db.fail_row_mark = False
    await ex._check_fills_crosstrade()             # contained fast path retries the mark
    await _drain()
    assert s.id in _c(ex)["marked"]
    assert db.ledger_rows[0]["close_reason"] == "unresolved_broker_contradiction"
    trader.reads = [[]]
    await ex._check_fills_crosstrade()
    await _drain()
    assert ex.closes == []


def test_clear_orphan_resolves_the_marked_row_without_strategy_pnl(monkeypatch):
    """Operator resolution: ``clear_orphan --strategy-id N --confirm`` (after
    verifying the broker flat) closes the marked row with realized_pnl left
    NULL — never a strategy trade — and clears the quarantine + suppression."""
    from src.live import clear_orphan

    statements: list[tuple[str, dict]] = []

    class _Nested:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

    class _ClearDB:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def begin_nested(self):
            return _Nested()

        def execute(self, statement, params=None):
            statements.append((" ".join(str(statement).split()), dict(params or {})))
            return _Result(rowcount=1)

    monkeypatch.setattr(clear_orphan, "get_db", lambda: _ClearDB())
    assert clear_orphan.clear_in_db(SID) == (1, 1)
    strat = next(sql for sql, _ in statements if sql.startswith("UPDATE live_strategies"))
    rows = next(sql for sql, _ in statements if sql.startswith("UPDATE live_positions"))
    assert "orphan_quarantined_at = NULL" in strat and "orphan_recovery_suppressed = FALSE" in strat
    assert "closed_at = NOW()" in rows and "realized_pnl = COALESCE(realized_pnl, NULL)" in rows
    assert "close_reason" not in rows, "the #2186 marker is kept as the row's audit trail"


def datetime_now():
    from datetime import datetime
    return datetime.utcnow()


# ---------------------------------------------------------------------------
# Sol r5: gate + marker are one atomic write; restart fails closed for booking
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sol_r5_marker_failure_rolls_back_the_gate_and_retries_both(monkeypatch):
    """Probe 1: the marker UPDATE fails inside the combined transaction, so the
    gate does not commit either (never a gate without its marker). In-memory
    containment holds; the sweep retry later commits both together."""
    s, db, trader, ex = _contain_long_reversed_to_short(monkeypatch)
    db.fail_row_mark = True
    for _ in range(2):
        await ex._check_fills_crosstrade()
        await _drain()
    assert s.orphan_quarantined_at is not None and s.orphan_recovery_suppressed is True
    assert s.id in _c(ex)["unresolved"]
    assert db.seat["orphan_quarantined_at"] is None, "gate rolled back with the failed marker"
    assert db.ledger_rows[0].get("close_reason") is None
    assert s.id in _c(ex)["persist_pending"]
    trader.reads = [[]]                                     # operator flattened meanwhile
    await ex._check_fills_crosstrade()
    await _drain()
    assert ex.closes == [], "runtime containment still refuses booking"
    db.fail_row_mark = False
    await ex._retry_orphan_gate_repersists()                # the existing sweep hook
    assert db.seat["orphan_quarantined_at"] is not None and db.seat["orphan_recovery_suppressed"] is True
    assert db.ledger_rows[0]["close_reason"] == "unresolved_broker_contradiction"
    assert s.id not in _c(ex)["persist_pending"]


@pytest.mark.asyncio
async def test_sol_r5_cancel_after_the_gate_statement_still_commits_both_or_neither(monkeypatch):
    """Probe 2: the polling task is cancelled right after the gate UPDATE runs.
    The shielded offload waits for the worker, so the combined transaction
    finishes and its outcome is recorded before the cancel propagates: gate and
    marker are both committed, never just the gate."""
    s, db, trader, ex = _contain_long_reversed_to_short(monkeypatch)
    await ex._check_fills_crosstrade()                      # observation 1: held
    await _drain()
    loop = asyncio.get_running_loop()
    holder: dict = {}

    def _cancel_on_gate(sql):
        if sql.startswith("UPDATE live_strategies") and "orphan_quarantined_at = COALESCE" in sql:
            loop.call_soon_threadsafe(holder["task"].cancel)
            time.sleep(0.05)                                # let the cancel land mid-transaction

    db.on_execute = _cancel_on_gate
    holder["task"] = asyncio.create_task(ex._check_fills_crosstrade())
    with pytest.raises(asyncio.CancelledError):
        await holder["task"]
    db.on_execute = None
    assert db.seat["orphan_quarantined_at"] is not None
    assert db.ledger_rows[0]["close_reason"] == "unresolved_broker_contradiction"
    assert s.id not in _c(ex)["persist_pending"]
    assert s.id in _c(ex)["marked"]


@pytest.mark.asyncio
async def test_sol_r5_cancel_with_failed_marker_leaves_neither_and_stays_queued(monkeypatch):
    s, db, trader, ex = _contain_long_reversed_to_short(monkeypatch)
    await ex._check_fills_crosstrade()
    await _drain()
    db.fail_row_mark = True
    loop = asyncio.get_running_loop()
    holder: dict = {}

    def _cancel_on_gate(sql):
        if sql.startswith("UPDATE live_strategies") and "orphan_quarantined_at = COALESCE" in sql:
            loop.call_soon_threadsafe(holder["task"].cancel)
            time.sleep(0.05)

    db.on_execute = _cancel_on_gate
    holder["task"] = asyncio.create_task(ex._check_fills_crosstrade())
    with pytest.raises(asyncio.CancelledError):
        await holder["task"]
    db.on_execute = None
    assert db.seat["orphan_quarantined_at"] is None and db.ledger_rows[0].get("close_reason") is None
    assert s.id in _c(ex)["persist_pending"]
    assert s.id in _c(ex)["unresolved"] and s.orphan_recovery_suppressed is True


@pytest.mark.asyncio
async def test_sol_r5_restart_with_gate_but_no_marker_never_books_an_exit(monkeypatch):
    """Probe 3: a restart lands between a committed gate and a missing marker
    (e.g. state persisted by an older build). The seat hydrates quarantined +
    suppressed with an open row and NO marker; the operator has flattened.
    Booking stays refused before AND after hydration (realized_pnl would have
    been -200 otherwise)."""
    db = _DB(ledger_rows=[{"id": 1, "live_strategy_id": SID, "quantity": 1}])   # unmarked
    db.seat.update(orphan_quarantined_at=datetime_now(), orphan_recovery_suppressed=True)
    s = _strategy(position=1)
    s.orphan_quarantined_at = db.seat["orphan_quarantined_at"]
    s.orphan_recovery_suppressed = True
    ex = _executor([s], _Trader([]), db, monkeypatch)
    await ex._check_fills_crosstrade()                      # before hydration
    await _drain()
    for _ in range(2):
        await ex._reconcile_positions()                     # hydrates, broker flat
        await _drain()
    for _ in range(3):
        await ex._check_fills_crosstrade()
        await _drain()
    assert s.id in _c(ex)["hydration_checked"] and s.id in _c(ex)["restart_refusal"]
    assert ex.closes == [] and ex.saved == [] and s.current_position == 1


@pytest.mark.asyncio
async def test_sol_r5_gate_clear_lifts_the_restart_refusal(monkeypatch):
    """Only the gate clear (operator clear_orphan + reload, or the existing
    gate-clear path) lifts the fail-closed refusal: once the quarantine is
    cleared, the ordinary exit path runs again."""
    db = _DB(ledger_rows=[{"id": 1, "live_strategy_id": SID, "quantity": 1}])
    s = _strategy(position=1)
    s.orphan_quarantined_at = datetime_now()
    s.orphan_recovery_suppressed = True
    ex = _executor([s], _Trader([]), db, monkeypatch)
    await ex._reconcile_positions()
    await _drain()
    assert ex.closes == []
    s.orphan_quarantined_at = None                          # gate cleared
    s.orphan_recovery_suppressed = False
    await ex._check_fills_crosstrade()
    await _drain()
    assert len(ex.closes) == 1


# ---------------------------------------------------------------------------
# Sol r6: all #2186 state is executor-level by seat id and survives a reload
# ---------------------------------------------------------------------------


def _wire_reload(ex, db, monkeypatch):
    """Drive the REAL ``_reload_strategies``: ``load_strategies`` rebuilds every
    seat object from the durable row (as production does); everything else in
    the reload is the production code."""
    ex._consecutive_failures = {}
    ex._failure_pause_until = {}
    ex._follower_divergence_streak = {}
    ex._follower_divergence_streak_ts = {}
    ex._copy_leg_halted = {}
    ex._copy_leg_halt_last_divergence = {}
    ex._record_containment = lambda *a, **k: None
    ex._reconcile_deferred_for_session_flatten = lambda: False

    async def _subscribe(_inst):
        return True

    ex.md_feed.subscribe_instrument = _subscribe
    ex.md_feed.unsubscribe_instrument = lambda _inst: None
    ex.durable_position = {SID: None}

    async def _load():
        old = ex.strategies[0]
        fresh = _strategy(position=ex.durable_position[SID]
                          if ex.durable_position[SID] is not None else old.current_position)
        fresh.orphan_quarantined_at = db.seat["orphan_quarantined_at"]
        fresh.orphan_recovery_suppressed = bool(db.seat["orphan_recovery_suppressed"])
        ex.strategies = [fresh]

    ex.load_strategies = _load


@pytest.mark.asyncio
async def test_sol_r6_reload_after_failed_persist_never_books_an_exit(monkeypatch):
    """Sol r6 probe: the combined gate + marker write failed (nothing durable),
    the operator flattened, then a hot reload rebuilt the seat object from the
    unquarantined row. Before: old_contained=True, fresh_quarantine=None,
    pending_references_old=True, ordinary_exit_calls=1. Now: the containment is
    keyed by seat id, re-applied to the fresh object, the retry resolves the
    CURRENT object, and no ordinary exit is booked."""
    s, db, trader, ex = _contain_long_reversed_to_short(monkeypatch)
    _wire_reload(ex, db, monkeypatch)
    db.fail_row_mark = True
    for _ in range(2):
        await ex._check_fills_crosstrade()
        await _drain()
    assert s.id in _c(ex)["unresolved"] and s.id in _c(ex)["persist_pending"]
    assert db.seat["orphan_quarantined_at"] is None
    trader.reads = [[]]                                      # operator flattened

    await ex._reload_strategies()                            # includes the reload reconcile
    await _drain()
    fresh = ex.strategies[0]
    assert fresh is not s
    assert fresh.orphan_quarantined_at is not None and fresh.orphan_recovery_suppressed is True
    for _ in range(3):
        await ex._check_fills_crosstrade()
        await _drain()
    await ex._reconcile_positions()
    await _drain()
    assert ex.closes == [], "no ordinary exit may be booked against the unresolved row"

    db.fail_row_mark = False
    await ex._retry_orphan_gate_repersists()                 # retry binds the CURRENT object
    assert s.id not in _c(ex)["persist_pending"] and s.id in _c(ex)["marked"]
    assert db.seat["orphan_quarantined_at"] is not None and db.seat["orphan_recovery_suppressed"] is True
    assert db.ledger_rows[0]["close_reason"] == "unresolved_broker_contradiction"
    assert ex.closes == []


@pytest.mark.asyncio
async def test_debounce_survives_a_reload(monkeypatch):
    """Observation 1 is held, a hot reload rebuilds the seat object, and
    observation 2 (on the NEW object) still confirms and contains."""
    s, db, trader, ex = _contain_long_reversed_to_short(monkeypatch)
    _wire_reload(ex, db, monkeypatch)
    await ex._check_fills_crosstrade()
    await _drain()
    assert _c(ex)["unresolved"] == {}
    ex._reconcile_deferred_for_session_flatten = lambda: True   # isolate: no reload reconcile
    await ex._reload_strategies()
    fresh = ex.strategies[0]
    assert fresh is not s
    await ex._check_fills_crosstrade()
    await _drain()
    assert fresh.orphan_quarantined_at is not None and fresh.orphan_recovery_suppressed is True
    assert db.seat["orphan_quarantined_at"] is not None
    assert db.ledger_rows[0]["close_reason"] == "unresolved_broker_contradiction"


@pytest.mark.asyncio
async def test_booking_refusal_survives_a_reload_and_lifts_only_on_gate_clear(monkeypatch):
    s, db, trader, ex = _contain_long_reversed_to_short(monkeypatch)
    _wire_reload(ex, db, monkeypatch)
    for _ in range(2):
        await ex._check_fills_crosstrade()
        await _drain()
    assert s.id in _c(ex)["marked"]
    trader.reads = [[]]                                      # operator flattened
    await ex._reload_strategies()
    await _drain()
    for _ in range(3):
        await ex._check_fills_crosstrade()
        await _drain()
    assert ex.closes == [] and s.id in _c(ex)["unresolved"]

    # Operator resolution: clear_orphan clears the gate, closes the row (NULL
    # P&L) and zeroes the position; the next reload lifts the #2186 state.
    db.seat.update(orphan_quarantined_at=None, orphan_recovery_suppressed=False)
    db.ledger_rows.clear()
    ex.durable_position[SID] = 0
    await ex._reload_strategies()
    await _drain()
    assert s.id not in _c(ex)["unresolved"] and s.id not in _c(ex)["marked"]
    assert ex.closes == []


# ---------------------------------------------------------------------------
# Sol r7: durable OCO double-fill evidence (nt_executions) refuses booking even
# after in-memory containment was lost
# ---------------------------------------------------------------------------

from datetime import datetime as _dt, timedelta as _td  # noqa: E402

_T0 = _dt(2026, 10, 9, 14, 0, 0)


def _bracketed_row(qty=1, sl="SL-1", tp="TP-1"):
    return {"id": 1, "live_strategy_id": SID, "quantity": qty, "opened_at": _T0,
            "stop_order_id": sl, "take_profit_order_id": tp}


def _fill(order_id, side="Short", qty=1, minutes=1, matched_position_id=None):
    return {"order_id": order_id, "account": ACCOUNT, "nt_time": _T0 + _td(minutes=minutes),
            "side": side, "quantity": qty, "matched_order_id": None,
            "matched_position_id": matched_position_id}


@pytest.mark.parametrize("rows,brackets,qty,expected", [
    ([_fill("TP-1"), _fill("SL-1")], ["SL-1", "TP-1"], 1, True),            # both OCO legs filled
    ([_fill("TP-1")], ["SL-1", "TP-1"], 1, False),                         # ordinary single-leg exit
    ([_fill("X", matched_position_id=1), _fill("Y", matched_position_id=1)], [], 1, True),  # over-fill
    ([_fill("X", matched_position_id=1)], [], 1, False),
    ([_fill("X", side=None, matched_position_id=1),
      _fill("Y", side=None, matched_position_id=1)], [], 1, False),        # unmeasurable over-fill
    ([_fill("TP-1", side="Long"), _fill("SL-1", side="Long")], ["SL-1", "TP-1"], -1, True),
])
def test_oco_double_fill_signature_core(rows, brackets, qty, expected):
    objs = [SimpleNamespace(**r) for r in rows]
    assert ex_mod._oco_double_fill_from_rows(objs, 1, brackets, qty) is expected


@pytest.mark.asyncio
async def test_sol_r7_restart_after_failed_persist_with_durable_double_fill_books_nothing(monkeypatch):
    """Sol r7 probe: the gate + marker write failed (nothing durable), the
    operator flattened, and the PROCESS restarted (fresh executor, no in-memory
    state). The delayed SL evidence is now in nt_executions next to the TP
    fill. Before: the flat poll booked an ordinary exit at -$300. Now the
    durable double-fill signature refuses booking and contains the seat."""
    s, db, trader, ex = _contain_long_reversed_to_short(monkeypatch)
    db.ledger_rows[:] = [_bracketed_row()]
    db.fail_row_mark = True
    for _ in range(2):
        await ex._check_fills_crosstrade()
        await _drain()
    assert db.seat["orphan_quarantined_at"] is None, "persist failed: nothing durable"

    # Operator flattened; the SL leg's execution lands late; the process restarts.
    db.fail_row_mark = False
    db.nt_executions[:] = [_fill("TP-1", minutes=1), _fill("SL-1", minutes=1)]
    fresh = _strategy(position=1)                     # durable runtime +1, no quarantine
    ex2 = _executor([fresh], _Trader([]), db, monkeypatch)
    assert _c(ex2)["unresolved"] == {}
    for _ in range(3):
        await ex2._check_fills_crosstrade()           # before any hydration
        await _drain()
    assert ex2.closes == [], "no ordinary exit may be booked against the double-filled row"
    assert fresh.id in _c(ex2)["unresolved"] and fresh.id in _c(ex2)["marked"]
    assert fresh.orphan_quarantined_at is not None and fresh.orphan_recovery_suppressed is True
    assert db.seat["orphan_quarantined_at"] is not None and db.seat["orphan_recovery_suppressed"] is True
    assert db.ledger_rows[0]["close_reason"] == "unresolved_broker_contradiction"
    assert ex2.pages, "paged"
    for _ in range(2):
        await ex2._reconcile_positions()
        await _drain()
    assert ex2.closes == []


@pytest.mark.asyncio
async def test_sol_r7_hydration_contains_a_durable_double_fill(monkeypatch):
    db = _DB(ledger_rows=[_bracketed_row()])
    db.nt_executions[:] = [_fill("TP-1"), _fill("SL-1", minutes=2)]
    s = _strategy(position=1)
    ex = _executor([s], _Trader([]), db, monkeypatch)
    await ex._reconcile_positions()
    await _drain()
    assert s.id in _c(ex)["unresolved"] and s.id in _c(ex)["marked"]
    assert ex.closes == []
    assert "MainThread" not in db.threads


@pytest.mark.asyncio
async def test_sol_r7_control_ordinary_single_leg_exit_still_books(monkeypatch):
    db = _DB(ledger_rows=[_bracketed_row()])
    db.nt_executions[:] = [_fill("TP-1")]
    s = _strategy(position=1)
    ex = _executor([s], _Trader([]), db, monkeypatch)
    _c(ex)["hydration_checked"].add(s.id)
    await ex._check_fills_crosstrade()
    await _drain()
    assert len(ex.closes) == 1
    assert _c(ex)["unresolved"] == {} and db.gate_writes() == []


@pytest.mark.asyncio
async def test_sol_r7_exit_side_over_fill_without_bracket_ids_is_contained(monkeypatch):
    db = _DB(ledger_rows=[_bracketed_row(sl=None, tp=None)])
    db.nt_executions[:] = [_fill("X-1", matched_position_id=1), _fill("X-2", matched_position_id=1)]
    s = _strategy(position=1)
    ex = _executor([s], _Trader([]), db, monkeypatch)
    _c(ex)["hydration_checked"].add(s.id)
    await ex._check_fills_crosstrade()
    await _drain()
    assert ex.closes == [] and s.id in _c(ex)["unresolved"]


@pytest.mark.asyncio
async def test_sol_r7_unreadable_evidence_holds_the_booking_this_cycle(monkeypatch):
    db = _DB(ledger_rows=[_bracketed_row()])
    s = _strategy(position=1)
    ex = _executor([s], _Trader([]), db, monkeypatch)
    _c(ex)["hydration_checked"].add(s.id)
    ex._read_oco_double_fill_evidence_bounded = lambda *_a, **_k: None
    monkeypatch.setattr(
        StrategyExecutor, "_read_oco_double_fill_evidence_bounded", lambda *_a, **_k: None,
    )
    await ex._check_fills_crosstrade()
    await _drain()
    assert ex.closes == [] and _c(ex)["unresolved"] == {}
