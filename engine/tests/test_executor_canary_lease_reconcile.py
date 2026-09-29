"""Regression proof for the 2026-08-10 canary/orphan-reconciler collision (#1538).

The incident, on the money path:

    12:45:07  ralph-copy-path-canary starts
    12:45:10  canary buys 1 GC DEC26 on SimCT-Bulenox-2
    12:45:10  the Apex Copier mirrors it onto funded follower BX-M103090050562
    12:46:02  the executor sees DB 0 vs NinjaTrader +1 and pages a mismatch
              attributed to strategy 913 (Micro Scalp) — a seat that never traded
    12:46:03  the executor flattens the "orphan"; the copier mirrors the close
    12:47:39  the canary reports PASS, 53s into a 150s hold it never got

Every test below drives the REAL ``StrategyExecutor._reconcile_positions`` — not
a reimplementation of it — through the exact db=0 / broker=+1 shape, and asserts
which of the two outcomes happens: defer (an exact, valid, unexpired lease) or
page and durably quarantine (everything else). An automatic account-wide
``closeposition`` is unsafe without a ledger quantity/native close proof because
CrossTrade may cancel the broker OCO before fill proof exists.

The executor imports broker/feed integrations at module load, so this runs in an
isolated interpreter with those stubbed — the same containment
``test_executor_canary_plumbing.py`` uses.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path


ENGINE_ROOT = Path(__file__).resolve().parents[1]

# Shared preamble: stub the integrations, then build a StrategyExecutor with only
# the attributes the reconcile path actually touches. `__new__` avoids the real
# constructor's broker/feed wiring while keeping the method under test genuine.
_HARNESS = r'''
import asyncio
import io
import logging
import sys
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

for module_name in (
    "src.database.connection",
    "src.database.models",
    "src.tradovate.auth",
    "src.tradovate.client",
    "src.tradovate.contracts",
    "src.tradovate.data",
    "src.tradovate.trading",
    "src.tradovate.ibkr_feed",
    "src.crosstrade.auth",
    "src.crosstrade.client",
    "src.crosstrade.trading",
    "src.config",
):
    sys.modules.setdefault(module_name, MagicMock())
sys.modules["src.config"].MINI_INSTRUMENT_MAP = {}

from src.live.executor import StrategyExecutor

ACCOUNT = "SimCT-Bulenox-2"
SYMBOL = "GC"
STRATEGY_ID = 913


class Position:
    def __init__(self, instrument, net_pos, avg_price=3400.0, account_name=None):
        self.account_name = account_name or ACCOUNT
        self.instrument = instrument
        self.net_pos = net_pos
        self.avg_price = avg_price


class Trader:
    """Broker holds +1 GC until a modeled closeposition fill makes it flat."""

    def __init__(self):
        self.flattens = []
        self.open = True
        self.position_reads = []

    async def get_positions(self, account_name=None, raise_on_degraded=False):
        # The first reconcile read is a strict full snapshot. A flatten verify
        # is a separate strict account-scoped confirmation, not an ACK proxy.
        if not self.position_reads:
            assert account_name is None, "reconcile must request the full snapshot"
        else:
            assert account_name == ACCOUNT, "verification must scope to the affected account"
        assert raise_on_degraded, "all safety reads must fail closed"
        self.position_reads.append((account_name, raise_on_degraded))
        return [Position("GC DEC26", 1)] if self.open else []

    async def flatten_position(self, account_name, instrument_id):
        self.flattens.append((account_name, instrument_id))
        self.open = False
        return True


class Strategy:
    id = STRATEGY_ID
    broker_account_name = ACCOUNT
    live_instrument_id = "GC.v.0"
    instrument_id = "GC.v.0"
    current_position = 0          # the DB believes this seat is flat
    follower_accounts = []
    orphan_quarantined_at = None
    orphan_recovery_suppressed = False


def build(lease_row, *, lease_raises=False):
    """A real StrategyExecutor with a scripted `copy_path_canary_leases` read."""
    ex = StrategyExecutor.__new__(StrategyExecutor)
    ex.broker = "crosstrade"
    ex.strategies = [Strategy()]
    ex.ct_trader = Trader()
    ex._last_mismatch_alert_sent = {}
    ex.notified = []
    ex.db_writes = []

    async def notify(*args, **kwargs):
        ex.notified.append((args, kwargs))

    ex._notify_reconcile_mismatch = notify
    ex._flatten_cross_close_risk = lambda account, instrument: False
    ex._schedule_follower_reconcile_after_master_flatten = lambda *a, **k: None
    # Bind the real exit-hours decision to the incident's Monday open clock;
    # this is a deterministic clock, not a production-gate bypass.
    ex._is_cme_market_open = lambda now=None, instrument=None: StrategyExecutor._is_cme_market_open(
        ex, now=NOW, instrument=instrument,
    )

    async def deadline_alert(*_args, **_kwargs):
        raise AssertionError("an open-market canary reconcile must not page a missed deadline")
    ex._notify_flatten_deadline_missed = deadline_alert

    class Row:
        def __init__(self, mapping):
            self._mapping = mapping

    class Result:
        def __init__(self, row=None, rows=None, rowcount=0):
            self.row = row
            self.rows = rows or []
            self.rowcount = rowcount

        def fetchone(self):
            return self.row

        def fetchall(self):
            return self.rows

    class Db:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return None

        def execute(self, statement, params=None):
            sql = " ".join(str(statement).split())
            if "FROM live_positions" in sql:
                assert "closed_at IS NULL" in sql and "live_strategy_id" in sql, sql
                return Result(rows=[])
            if "UPDATE live_strategies" in sql:
                assert "orphan_quarantined_at" in sql and "orphan_recovery_suppressed" in sql, sql
                ex.db_writes.append((sql, params))
                return Result(rowcount=1)
            assert "copy_path_canary_leases" in sql, sql
            if lease_raises:
                raise RuntimeError("relation copy_path_canary_leases does not exist")
            # Honour the WHERE clause the executor actually sends: an exact-match
            # lookup on (account, symbol_root) with released_at IS NULL.
            assert "account = :account" in sql and "symbol_root = :symbol" in sql, sql
            assert "released_at IS NULL" in sql, sql
            if lease_row is None:
                return Result(None)
            if (
                lease_row.get("_stored_account", lease_row.get("account")) != params["account"]
                or lease_row.get("_stored_symbol", lease_row.get("symbol_root")) != params["symbol"]
            ):
                return Result(None)
            return Result(Row({k: v for k, v in lease_row.items() if not k.startswith("_")}))

    import src.live.executor as executor_module
    executor_module.get_db = lambda: Db()
    return ex


def sweep(ex):
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    logger = logging.getLogger("src.live.executor")
    logger.setLevel(logging.INFO)
    logger.addHandler(handler)
    try:
        asyncio.run(ex._reconcile_positions())
    finally:
        logger.removeHandler(handler)
    return stream.getvalue()


NOW = datetime(2026, 8, 10, 12, 46, 2, tzinfo=timezone.utc)


def lease(**overrides):
    row = {
        "run_id": "9f2c1de4c0a7407fb2a1d3e5c6b70981",
        "account": ACCOUNT,
        "symbol_root": SYMBOL,
        "expires_at": NOW + timedelta(seconds=248),
        "db_now": NOW,
    }
    row.update(overrides)
    return row
'''


def _run(body: str) -> None:
    result = subprocess.run(
        [sys.executable, "-c", _HARNESS + body],
        cwd=ENGINE_ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_valid_lease_defers_the_flatten_and_the_strategy_attributed_page() -> None:
    """The incident itself: reproduce it, then prove the lease stops it."""
    _run(r'''
ex = build(lease())
log = sweep(ex)

assert ex.ct_trader.flattens == [], (
    "the canary position was flattened despite a valid lease: %r" % (ex.ct_trader.flattens,)
)
assert ex.ct_trader.open is True, "deferred canary position must remain genuinely open"
assert ex.ct_trader.position_reads == [(None, True)], ex.ct_trader.position_reads
assert ex.notified == [], (
    "a strategy-attributed Ralph Position Mismatch was raised for a canary hold: %r"
    % (ex.notified,)
)
# Ownership evidence must survive in the log — silence would be its own defect.
assert "reconcile_canary_lease_deferred:" in log, log
assert "strategy_id=913" in log, log
assert "canary_run_id=9f2c1de4c0a7407fb2a1d3e5c6b70981" in log, log
assert "symbol=GC" in log, log
''')


def test_no_lease_pages_and_quarantines_without_account_wide_close() -> None:
    """No lease/ledger proof means preserve the live OCO and await review."""
    _run(r'''
ex = build(None)
log = sweep(ex)

assert ex.ct_trader.flattens == [], ex.ct_trader.flattens
assert ex.ct_trader.open is True, "page-only reconciliation must preserve broker position and OCO"
assert ex.ct_trader.position_reads == [(None, True)], ex.ct_trader.position_reads
assert len(ex.notified) == 1, ex.notified
assert "reconcile_orphan_flatten_refused_missing_ledger_evidence:" in log, log
assert "no automatic close" in log, log
assert "reconcile_canary_lease_deferred:" not in log, log
assert ex.strategies[0].orphan_quarantined_at is not None
assert ex.strategies[0].orphan_recovery_suppressed is True
assert len(ex.db_writes) == 1, ex.db_writes
''')


def test_expired_lease_fails_closed() -> None:
    """Bounded expiry is the whole safety story for an abandoned lease."""
    _run(r'''
from datetime import timedelta
ex = build(lease(expires_at=NOW - timedelta(seconds=1)))
log = sweep(ex)

assert ex.ct_trader.flattens == [], ex.ct_trader.flattens
assert len(ex.notified) == 1, ex.notified
assert "canary_lease_expired:" in log, log
assert ex.ct_trader.open is True
assert ex.ct_trader.position_reads == [(None, True)]
assert ex.strategies[0].orphan_recovery_suppressed is True
''')


def test_expiry_is_judged_on_the_database_clock_not_the_executor_host() -> None:
    """A skewed executor host can neither extend nor curtail a lease."""
    _run(r'''
from datetime import timedelta
# Lease is live by the DB clock; the wall clock of this process is irrelevant.
ex = build(lease(expires_at=NOW + timedelta(seconds=5), db_now=NOW))
assert sweep(ex) and ex.ct_trader.flattens == []

# Same absolute expiry, but the DB says it has passed.
ex = build(lease(expires_at=NOW + timedelta(seconds=5), db_now=NOW + timedelta(seconds=6)))
sweep(ex)
assert ex.ct_trader.flattens == [], ex.ct_trader.flattens
assert ex.strategies[0].orphan_recovery_suppressed is True
''')


def test_lease_for_another_account_or_symbol_never_applies() -> None:
    """Wrong-key leases cannot defer; unresolved orphan remains page-only."""
    _run(r'''
for wrong in ({"_stored_account": "SimCT-Apex-1"}, {"_stored_symbol": "MNQ"}):
    ex = build(lease(**wrong))
    log = sweep(ex)
    assert ex.ct_trader.flattens == [], (wrong, ex.ct_trader.flattens)
    assert ex.ct_trader.open is True
    assert ex.ct_trader.position_reads == [(None, True)]
    assert len(ex.notified) == 1, (wrong, ex.notified)
    assert ex.strategies[0].orphan_recovery_suppressed is True
    assert "reconcile_orphan_flatten_refused_missing_ledger_evidence:" in log
''')


def test_malformed_lease_rows_fail_closed() -> None:
    """Every unusable lease shape pages/quarantines without an account-wide close."""
    _run(r'''
cases = [
    {"run_id": ""},                 # blank identity
    {"run_id": None},               # wrong type
    {"expires_at": None},           # no bound at all
    {"expires_at": "2026-08-10"},   # a string is not an instant
    {"db_now": None},               # cannot judge expiry
    {"symbol_root": None},          # unusable key echo
    {"account": "SimCT-Apex-1"},    # row disagrees with its own lookup key
]
for case in cases:
    row = lease(**case)
    row.setdefault("_stored_account", ACCOUNT)
    row.setdefault("_stored_symbol", SYMBOL)
    ex = build(row)
    log = sweep(ex)
    assert ex.ct_trader.flattens == [], (case, ex.ct_trader.flattens)
    assert ex.ct_trader.open is True
    assert ex.ct_trader.position_reads == [(None, True)]
    assert ex.strategies[0].orphan_recovery_suppressed is True
    assert len(ex.notified) == 1
    assert "canary_lease_malformed:" in log, (case, log)
''')


def test_a_missing_lease_table_fails_closed() -> None:
    """Missing lease schema cannot authorize a close; quarantine and page instead."""
    _run(r'''
ex = build(None, lease_raises=True)
log = sweep(ex)

assert ex.ct_trader.flattens == [], ex.ct_trader.flattens
assert len(ex.notified) == 1, ex.notified
assert ex.ct_trader.open is True
assert ex.ct_trader.position_reads == [(None, True)]
assert ex.strategies[0].orphan_recovery_suppressed is True
assert "canary_lease_lookup_failed:" in log, log
assert "treating as UNLEASED" in log, log
assert "reconcile_orphan_flatten_refused_missing_ledger_evidence:" in log, log
''')


def test_lease_is_not_consulted_for_the_db_open_broker_flat_direction() -> None:
    """The lease covers the orphan direction only.

    A DB-open/broker-flat disagreement is a different failure with a different
    remedy, and a canary lease must not reach into it.
    """
    _run(r'''
class FlatTrader(Trader):
    async def get_positions(self, account_name, raise_on_degraded=False):
        return []

ex = build(lease())
ex.ct_trader = FlatTrader()
ex.strategies[0].current_position = 1
ex._had_recent_broker_fill = lambda *a, **k: False
ex._close_position = lambda *a, **k: None
ex._save_strategy_state = lambda *a, **k: None
ex.md_feed = type("F", (), {"get_bars": staticmethod(lambda *a, **k: __import__("pandas").DataFrame())})()

log = sweep(ex)
assert "reconcile_canary_lease_deferred:" not in log, log
assert len(ex.notified) == 1, ex.notified
''')
