"""#2101 — a session-flatten exit must close the source replay, and a matched
copy (diff≈0, gross_diff≈0) must never escalate to Category F on a source
replay warning alone.

Fixture is the production 2026-10-07 strategy 561 roundtrip (bb_fade M2K,
source SimCT-Tradeify-3 → mirror TDFYSL50948981871). The 19:59:20 exit is the
session-close flatten: the source leg is a Filled NinjaTrader "Close" order the
reconciler leaves pending (classification NULL, no matched_position_id), which
the loader labels ``unreconciled_close`` since #2098. Pure-function coverage.
"""
from datetime import datetime, timezone
import importlib.util
import os
import sys

_HERE = os.path.dirname(__file__)
_SCRIPTS = os.path.abspath(os.path.join(_HERE, ".."))
sys.path.insert(0, _SCRIPTS)
sys.path.insert(0, os.path.abspath(os.path.join(_SCRIPTS, "..", "engine")))

_spec = importlib.util.spec_from_file_location(
    "pma", os.path.join(_SCRIPTS, "post_market_audit.py")
)
pma = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pma)

_UTC = timezone.utc
_SOURCE = "SimCT-Tradeify-3"
_MIRROR = "TDFYSL50948981871"


def _position(realized_pnl=-96.0):
    # live_positions row 22489 (naive UTC, as stored).
    return {
        "live_strategy_id": 561,
        "source_account": _SOURCE,
        "mirror_account": _MIRROR,
        "instrument_id": "M2K.v.0",
        "position_id": 22489,
        "contract_symbol": "M2K",
        "quantity": 2,
        "avg_entry_price": 2820.6,
        "opened_at": datetime(2026, 10, 7, 13, 35, 32, 274747),
        "closed_at": datetime(2026, 10, 7, 20, 1, 14, 632131),
        "realized_pnl": realized_pnl,
        "entry_suspect": False,
        "mirror_account_status": "eval",
        "mirror_account_blown_date": None,
    }


def _mirror_fills(include_exit=True):
    fills = [
        {
            "account": _MIRROR, "instrument": "M2K DEC26", "side": "Long",
            "quantity": 2, "price": 2820.6,
            "nt_time": datetime(2026, 10, 7, 13, 35, 31, 469000, tzinfo=_UTC),
            "classification": "mirror", "matched_position_id": None,
            "order_id": "562593062465",
        },
        {
            "account": _MIRROR, "instrument": "M2K DEC26", "side": "Short",
            "quantity": 2, "price": 2811.0,
            "nt_time": datetime(2026, 10, 7, 19, 59, 20, 103000, tzinfo=_UTC),
            "classification": "mirror", "matched_position_id": None,
            "order_id": "562593062486",
        },
    ]
    return fills if include_exit else fills[:1]


def _source_entry():
    return {
        "account": _SOURCE, "instrument": "M2K DEC26", "side": "Long",
        "quantity": 2, "price": 2820.6,
        "nt_time": datetime(2026, 10, 7, 13, 35, 32, 274747, tzinfo=_UTC),
        "classification": "matched_order", "matched_position_id": None,
    }


def _source_flatten_exit():
    return {
        "account": _SOURCE, "instrument": "M2K DEC26", "side": "Short",
        "quantity": 2, "price": 2811.0,
        "nt_time": datetime(2026, 10, 7, 19, 59, 20, 464422, tzinfo=_UTC),
        "classification": pma.COPY_TRADE_UNRECONCILED_SOURCE_CLASSIFICATION,
        "matched_position_id": None,
    }


def _build(source_fills, mirror_fills=None, realized_pnl=-96.0):
    return pma.build_copy_trade_parity_records(
        [_position(realized_pnl)],
        _mirror_fills() if mirror_fills is None else mirror_fills,
        source_fills,
        [],
        copied_filled_orders=[],
    )


def test_session_flatten_exit_closes_source_replay_and_parity_is_clean():
    records = _build([_source_entry(), _source_flatten_exit()])

    assert records == []


def test_flatten_exit_missing_from_source_replay_is_coverage_note_not_cat_f():
    # Pre-#2098 loader shape: the pending Close-order exit never reached the
    # builder, so the source replay ends with 2 unclosed contracts while the
    # mirror matched the source to the cent.
    records = _build([_source_entry()])

    assert len(records) == 1
    record = records[0]
    assert record["kind"] == "B_COPY_TRADE_VARIANCE"
    assert "[SOURCE REPLAY INCOMPLETE]" in record["audit_coverage_note"]
    assert abs(record["diff"]) < 0.01
    assert record["gross_diff"] < 0.01
    position = record["positions"][0]
    assert position["source_warnings"] == ["unclosed mirror quantity 2 after replay"]
    assert position["warnings"] == []
    assert position["source_replay_gap_only"] is True
    assert pma.filter_alerting_copy_trade_findings(records, set()) == []


def test_coverage_note_is_rendered_without_cat_f_marker(capsys):
    pma.print_copy_trade_parity(_build([_source_entry()]))
    out = capsys.readouterr().out

    assert "[B_COPY_TRADE_VARIANCE] sid=561" in out
    assert "coverage_note=[SOURCE REPLAY INCOMPLETE]" in out
    assert "F_COPY_TRADE_PNL_DIVERGENCE" not in out


def test_source_replay_gap_with_real_divergence_stays_cat_f():
    records = _build([_source_entry()], realized_pnl=-46.0)

    assert len(records) == 1
    assert records[0]["kind"] == "F_COPY_TRADE_PNL_DIVERGENCE"
    assert "audit_coverage_note" not in records[0]


def test_unclosed_mirror_quantity_is_never_downgraded_even_at_zero_diff():
    # A scratch trade whose follower never exited: diff is $0 but the mirror
    # may still hold a live position, so the mirror replay warning stays F.
    records = _build(
        [_source_entry(), {**_source_flatten_exit(), "price": 2820.6}],
        mirror_fills=_mirror_fills(include_exit=False),
        realized_pnl=0.0,
    )

    assert len(records) == 1
    assert records[0]["kind"] == "F_COPY_TRADE_PNL_DIVERGENCE"
    assert records[0]["positions"][0]["warnings"] == ["unclosed mirror quantity 2 after replay"]
    assert records[0]["positions"][0]["source_replay_gap_only"] is False
