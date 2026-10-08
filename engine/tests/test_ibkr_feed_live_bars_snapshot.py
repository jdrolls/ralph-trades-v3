"""Tests for issue #370 (Option A): session-close live_bars snapshot.

`bar_drift_analyzer.py` compares `live_bars` PG (written at minute-close with
with row-aligned capture provenance) against the `daily_bars/*.parquet`
ring-buffer (which reflects IBKR revisions / late-trade adjustments / reconnect
refills). Signal evaluation reads the SAME ring buffer the parquet captures, so
`live_bars` PG is the OUTLIER vs what the executor actually evaluated against —
producing the analyzer's false-positive drift cluster.

Option A: at session close, snapshot the in-memory `md_feed` buffer into PG
`live_bars` with `ON CONFLICT DO UPDATE`, overwriting the intraday original-print
rows for the same minute so the audit's "live bar" source equals the ring-buffer
source it is diffed against.

These tests assert:
  * the NEW snapshot writer uses DO UPDATE (overwrites the same minute);
  * the snapshot preserves the original live `captured_at` provenance;
  * a completed live callback replaces only a historical placeholder;
  * historical subscription loads still use DO NOTHING;
  * both paths share an IDENTICAL column list + conflict target;
  * the snapshot excludes the in-progress trailing bar (== get_bars semantics);
  * a snapshot DB/import failure NEVER raises (trading-safe).
"""
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pandas as pd

from src.tradovate import ibkr_feed as ibkr_feed_module
from src.tradovate.ibkr_feed import IBKRFeed


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------


def _make_bar_dict(ts: datetime, close: float = 100.0) -> dict:
    """Build the internal bar-dict shape that _bar_to_dict produces."""
    return {
        "timestamp": ts,
        "open": close - 0.25,
        "high": close + 0.25,
        "low": close - 0.50,
        "close": close,
        "volume": 1000,
    }


class _FakeResult:
    def __init__(self, rowcount: int = 1) -> None:
        self.rowcount = rowcount


class _FakeDB:
    """Captures executed (sql_text, params) pairs; returns rowcount=1 each."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    def execute(self, stmt, params=None):  # noqa: ANN001 - matches SQLAlchemy shape
        # stmt is a SQLAlchemy TextClause; str() yields the SQL.
        # #1694: get_db_bounded issues SET LOCAL timeouts with no bind params
        # before the INSERT; keep those off the captured INSERT call list.
        sql = str(stmt)
        if params is None:
            params = {}
        if "SET LOCAL" in sql or "set_config(" in sql:
            return _FakeResult(rowcount=0)
        self.calls.append((sql, params))
        return _FakeResult(rowcount=1)


class _FakeDBContext:
    """Context manager yielding a shared _FakeDB (mirrors get_db())."""

    def __init__(self, db) -> None:
        self._db = db

    def __enter__(self):
        return self._db

    def __exit__(self, *exc) -> bool:
        return False


def _seed_feed(instrument_id: str, bars: list[dict]) -> IBKRFeed:
    feed = IBKRFeed()
    feed._bars[instrument_id] = list(bars)
    return feed


def _patch_get_db(fake_db):
    """Patch src.database.connection.get_db to yield fake_db.

    Both _record_live_bars and snapshot_md_feed_to_live_bars import get_db
    lazily from src.database.connection, so patching there covers both.
    """
    return patch(
        "src.database.connection.get_db",
        return_value=_FakeDBContext(fake_db),
    )


def _patch_now(naive_utc: datetime):
    """Pin the snapshot's in-progress-bar 'now' seam to a fixed tz-naive UTC."""
    return patch.object(IBKRFeed, "_now_utc_naive", staticmethod(lambda: naive_utc))


# Far enough past all fixture bar timestamps that nothing looks in-progress.
_LATE = datetime(2026, 5, 22, 17, 0, 0)


def _make_ib_bar(ts: datetime, close: float) -> SimpleNamespace:
    """Minimal ib_async BarData shape consumed by ``_bar_to_dict``."""
    return SimpleNamespace(
        date=ts,
        open=close - 0.25,
        high=close + 0.25,
        low=close - 0.50,
        close=close,
        volume=1000,
    )


def test_rollover_persists_completed_bar_not_new_in_progress_bar():
    """#1988: has_new_bar points at a newly opened bars[-1].

    The audit ledger must persist bars[-2], whose minute has actually closed,
    while the signal-evaluation buffer appends bars[-1] as its new current bar.
    """
    feed = _seed_feed(
        "ES.v.0", [_make_bar_dict(datetime(2026, 9, 21, 13, 30), 100.0)]
    )
    completed = _make_ib_bar(datetime(2026, 9, 21, 13, 30), 101.0)
    current = _make_ib_bar(datetime(2026, 9, 21, 13, 31), 102.0)

    with patch.object(feed, "_record_live_bars") as record:
        feed._on_bar_update("ES.v.0", [completed, current], has_new_bar=True)

    record.assert_called_once()
    instrument_id, records = record.call_args.args[:2]
    assert instrument_id == "ES.v.0"
    assert record.call_args.kwargs["source"] == "live"
    assert records[0]["timestamp"] == completed.date
    assert records[0]["close"] == completed.close
    assert feed._bars["ES.v.0"][-1]["timestamp"] == current.date


def test_rollover_without_completed_bar_does_not_fabricate_capture():
    """A malformed one-row rollover cannot attest the in-progress minute."""
    feed = _seed_feed("ES.v.0", [])
    current = _make_ib_bar(datetime(2026, 9, 21, 13, 31), 102.0)

    with patch.object(feed, "_record_live_bars") as record:
        feed._on_bar_update("ES.v.0", [current], has_new_bar=True)

    record.assert_not_called()
    assert feed._bars["ES.v.0"][-1]["timestamp"] == current.date


# --------------------------------------------------------------------------
# Snapshot writer uses DO UPDATE
# --------------------------------------------------------------------------


def test_snapshot_uses_do_update():
    """snapshot_md_feed_to_live_bars MUST upsert (ON CONFLICT ... DO UPDATE)."""
    bars = [
        _make_bar_dict(datetime(2026, 5, 22, 16, 0), close=7484.25),
        _make_bar_dict(datetime(2026, 5, 22, 16, 1), close=7485.75),
        _make_bar_dict(datetime(2026, 5, 22, 16, 2), close=7486.00),
    ]
    feed = _seed_feed("ES.v.0", bars)
    fake_db = _FakeDB()

    with _patch_now(_LATE), _patch_get_db(fake_db):
        feed.snapshot_md_feed_to_live_bars("ES.v.0")

    assert fake_db.calls, "snapshot wrote no rows"
    sql = fake_db.calls[0][0]
    assert "DO UPDATE" in sql, f"snapshot must use DO UPDATE, got: {sql}"
    assert "DO NOTHING" not in sql, "snapshot must NOT use DO NOTHING"
    assert "captured_at = now()" not in sql, (
        "session-close revision must preserve the original live capture time"
    )
    assert "ON CONFLICT (instrument_id, timeframe, bar_start_utc)" in sql
    assert all(
        p["executor_version"] == ibkr_feed_module.LIVE_BARS_SNAPSHOT_VERSION
        for _s, p in fake_db.calls
    )


def test_intraday_writer_replaces_only_historical_placeholder():
    """A completed live callback repairs a historical placeholder's provenance."""
    feed = IBKRFeed()
    fake_db = _FakeDB()
    rec = _make_bar_dict(datetime(2026, 5, 22, 16, 0), close=7484.25)

    with _patch_get_db(fake_db):
        feed._record_live_bars("ES.v.0", [rec], source="live")

    assert fake_db.calls, "intraday writer wrote no rows"
    sql = fake_db.calls[0][0]
    assert "DO UPDATE" in sql
    assert "captured_at = now()" in sql
    assert "WHERE live_bars.executor_version = :historical_executor_version" in sql
    assert "(:legacy_writer_version, :legacy_snapshot_version)" in sql
    assert "> INTERVAL '6 minutes'" in sql
    assert "executor_version = :buggy_writer_version" in sql
    assert "bar_start_utc + INTERVAL '1 minute'" in sql
    assert all(
        p["executor_version"] == ibkr_feed_module.LIVE_BARS_WRITER_VERSION
        for _s, p in fake_db.calls
    )
    assert all(
        p["legacy_writer_version"]
        == ibkr_feed_module.LIVE_BARS_LEGACY_WRITER_VERSION
        and p["legacy_snapshot_version"]
        == ibkr_feed_module.LIVE_BARS_LEGACY_SNAPSHOT_VERSION
        for _s, p in fake_db.calls
    )
    assert all(
        p["historical_executor_version"]
        == ibkr_feed_module.LIVE_BARS_HISTORICAL_VERSION
        for _s, p in fake_db.calls
    )
    assert all(
        p["buggy_writer_version"]
        == ibkr_feed_module.LIVE_BARS_BUGGY_WRITER_VERSION
        for _s, p in fake_db.calls
    )


def test_historical_writer_still_uses_do_nothing():
    """A late historical load cannot manufacture fresh capture provenance."""
    feed = IBKRFeed()
    fake_db = _FakeDB()
    rec = _make_bar_dict(datetime(2026, 5, 22, 16, 0), close=7484.25)

    with _patch_get_db(fake_db):
        feed._record_live_bars("ES.v.0", [rec], source="historical")

    assert fake_db.calls, "historical writer wrote no rows"
    sql = fake_db.calls[0][0]
    assert "DO NOTHING" in sql
    assert "DO UPDATE" not in sql
    assert all(
        p["executor_version"] == ibkr_feed_module.LIVE_BARS_HISTORICAL_VERSION
        for _s, p in fake_db.calls
    )


def test_both_paths_share_column_list_and_conflict_target():
    """Intraday + snapshot paths MUST agree on columns + conflict-target columns.

    Guards against the two writers drifting apart (the exact failure mode #370
    is fixing — a divergent live_bars surface).
    """
    feed = IBKRFeed()

    intraday_db = _FakeDB()
    with _patch_get_db(intraday_db):
        feed._record_live_bars(
            "ES.v.0", [_make_bar_dict(datetime(2026, 5, 22, 16, 0))], source="live"
        )

    feed._bars["ES.v.0"] = [_make_bar_dict(datetime(2026, 5, 22, 16, 0))]
    snap_db = _FakeDB()
    with _patch_now(_LATE), _patch_get_db(snap_db):
        feed.snapshot_md_feed_to_live_bars("ES.v.0")

    intraday_sql = intraday_db.calls[0][0]
    snap_sql = snap_db.calls[0][0]

    insert_cols = (
        "INSERT INTO live_bars (\n"
        "                instrument_id, timeframe, bar_start_utc,\n"
        "                open, high, low, close, volume,\n"
        "                executor_version\n"
        "            )"
    )
    assert insert_cols in intraday_sql
    assert insert_cols in snap_sql
    target = "ON CONFLICT (instrument_id, timeframe, bar_start_utc)"
    assert target in intraday_sql
    assert target in snap_sql
    assert set(intraday_db.calls[0][1].keys()) == set(snap_db.calls[0][1].keys())


# --------------------------------------------------------------------------
# Snapshot reflects ring-buffer (the divergence example from the issue)
# --------------------------------------------------------------------------


def test_snapshot_persists_revised_close():
    """Snapshot persists the post-revision close (7485.75), not the original print.

    Mirrors the issue's concrete divergence: live_bars original-print close was
    7484.25; the ring buffer (== parquet, == what signal-eval saw) had 7485.75.
    The snapshot must write the revised value.
    """
    bars = [
        _make_bar_dict(datetime(2026, 5, 22, 16, 0), close=7483.00),
        _make_bar_dict(datetime(2026, 5, 22, 16, 1), close=7485.75),  # revised value
    ]
    feed = _seed_feed("ES.v.0", bars)
    fake_db = _FakeDB()

    with _patch_now(_LATE), _patch_get_db(fake_db):
        feed.snapshot_md_feed_to_live_bars("ES.v.0")

    revised = [p for _s, p in fake_db.calls if p["bar_start_utc"].minute == 1]
    assert revised, "16:01 bar not written"
    assert revised[0]["close"] == 7485.75


# --------------------------------------------------------------------------
# In-progress bar exclusion (matches get_bars default)
# --------------------------------------------------------------------------


def test_snapshot_excludes_in_progress_bar():
    """The trailing in-progress 1m bar MUST NOT be snapshotted (get_bars parity)."""
    bars = [
        _make_bar_dict(datetime(2026, 5, 22, 16, 0)),
        _make_bar_dict(datetime(2026, 5, 22, 16, 1)),
        _make_bar_dict(datetime(2026, 5, 22, 16, 2)),  # in-progress at 16:02:30
    ]
    feed = _seed_feed("ES.v.0", bars)
    fake_db = _FakeDB()

    now = datetime(2026, 5, 22, 16, 2, 30)  # 30s into the 16:02 minute
    with _patch_now(now), _patch_get_db(fake_db):
        feed.snapshot_md_feed_to_live_bars("ES.v.0")

    written_minutes = {p["bar_start_utc"].minute for _s, p in fake_db.calls}
    assert written_minutes == {0, 1}, (
        f"in-progress 16:02 bar leaked into snapshot: {written_minutes}"
    )


def test_completed_last_bar_is_snapshotted():
    """A last bar whose minute is fully past IS completed → it gets snapshotted."""
    bars = [
        _make_bar_dict(datetime(2026, 5, 22, 16, 0)),
        _make_bar_dict(datetime(2026, 5, 22, 16, 1)),
    ]
    feed = _seed_feed("ES.v.0", bars)
    fake_db = _FakeDB()

    # #2083: no successor → final only at T+60s+grace (default 10s).
    now = datetime(2026, 5, 22, 16, 2, 11)  # 16:01 + 71s → 16:01 final
    with _patch_now(now), _patch_get_db(fake_db):
        feed.snapshot_md_feed_to_live_bars("ES.v.0")

    written_minutes = {p["bar_start_utc"].minute for _s, p in fake_db.calls}
    assert written_minutes == {0, 1}


# --------------------------------------------------------------------------
# Trading-safe failure semantics
# --------------------------------------------------------------------------


def test_snapshot_db_failure_never_raises():
    """A DB error inside the snapshot MUST be swallowed (cannot crash executor)."""
    feed = _seed_feed("ES.v.0", [_make_bar_dict(datetime(2026, 5, 22, 16, 0))])

    failing_db = MagicMock()
    failing_db.execute.side_effect = RuntimeError("pg exploded")

    with _patch_now(_LATE), patch(
        "src.database.connection.get_db",
        return_value=_FakeDBContext(failing_db),
    ):
        # Must NOT raise.
        feed.snapshot_md_feed_to_live_bars("ES.v.0")


def test_snapshot_empty_buffer_no_write():
    """No buffered bars → snapshot is a no-op (no DB call, no crash)."""
    feed = IBKRFeed()
    fake_db = _FakeDB()
    with _patch_get_db(fake_db):
        feed.snapshot_md_feed_to_live_bars("ES.v.0")
    assert fake_db.calls == []


def test_snapshot_disabled_when_writer_disabled():
    """LIVE_BARS_WRITER_ENABLED=False short-circuits the snapshot."""
    feed = _seed_feed("ES.v.0", [_make_bar_dict(datetime(2026, 5, 22, 16, 0))])
    fake_db = _FakeDB()
    with patch.object(ibkr_feed_module, "LIVE_BARS_WRITER_ENABLED", False), _patch_get_db(
        fake_db
    ):
        feed.snapshot_md_feed_to_live_bars("ES.v.0")
    assert fake_db.calls == []


def test_snapshot_timestamp_is_tz_aware_utc():
    """bar_start_utc bound param MUST be tz-aware UTC (no naive-drift bug)."""
    feed = _seed_feed("ES.v.0", [_make_bar_dict(datetime(2026, 5, 22, 16, 0))])
    fake_db = _FakeDB()
    with _patch_now(_LATE), _patch_get_db(fake_db):
        feed.snapshot_md_feed_to_live_bars("ES.v.0")
    ts = fake_db.calls[0][1]["bar_start_utc"]
    assert ts.tzinfo is not None
    assert ts.utcoffset() == timezone.utc.utcoffset(None)
