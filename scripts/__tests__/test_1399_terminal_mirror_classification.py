"""#1399 — terminal prop mirrors must remain visible but never masquerade as Category F.

#1413 refuted #1399's worked example: terminal downgrade is now gated on a real
mirror fill gap, rather than terminal account status alone. Pure-function coverage only.
"""
from datetime import date, datetime
import importlib.util
import inspect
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

_OPENED = datetime(2026, 7, 31, 14, 0)
_CLOSED = datetime(2026, 7, 31, 14, 10)


def _source_position(status="blown", blown_date=date(2026, 7, 31)):
    return {
        "live_strategy_id": 757,
        "source_account": "SimRalph-757",
        "mirror_account": "TDFYSL50459799283",
        "instrument_id": "ES.v.0",
        "position_id": 1,
        "contract_symbol": "ES SEP26",
        "quantity": 1,
        "opened_at": _OPENED,
        "closed_at": _CLOSED,
        "realized_pnl": 50.0,
        "entry_suspect": False,
        "mirror_account_status": status,
        "mirror_account_blown_date": blown_date,
    }


def _negative_mirror_roundtrip():
    return [
        {
            "account": "TDFYSL50459799283",
            "instrument": "ES SEP26",
            "side": "Long",
            "quantity": 1,
            "price": 5000.0,
            "nt_time": _OPENED,
            "classification": "mirror",
        },
        {
            "account": "TDFYSL50459799283",
            "instrument": "ES SEP26",
            "side": "Short",
            "quantity": 1,
            "price": 4999.0,
            "nt_time": _CLOSED,
            "classification": "mirror",
        },
    ]


def test_terminal_mirror_with_missing_fills_downgrades_to_degraded():
    records = pma.build_copy_trade_parity_records(
        [_source_position()], _negative_mirror_roundtrip()[:1]
    )

    assert len(records) == 1
    assert records[0]["kind"] == "G_DATA_QUALITY_DEGRADED"
    assert records[0]["degraded_cause"] == "mirror_account_terminal"
    assert "[MIRROR ACCOUNT TERMINAL]" in records[0]["degraded_reason"]


def test_active_mirror_still_flags_category_f():
    records = pma.build_copy_trade_parity_records(
        [_source_position(status="pa_active", blown_date=None)],
        _negative_mirror_roundtrip(),
    )

    assert len(records) == 1
    assert records[0]["kind"] == "F_COPY_TRADE_PNL_DIVERGENCE"


def test_terminal_precedence_over_telemetry_absent():
    records = pma.build_copy_trade_parity_records([_source_position()], [])

    assert len(records) == 1
    assert records[0]["kind"] == "G_DATA_QUALITY_DEGRADED"
    assert records[0]["degraded_cause"] == "mirror_account_terminal"


def test_build_copy_trade_parity_findings_excludes_terminal():
    findings = pma.build_copy_trade_parity_findings(
        [_source_position()], _negative_mirror_roundtrip()[:1]
    )

    assert findings == []


def test_terminal_mirror_not_counted_as_stale_bar_signal_degradation():
    degradation = pma.compute_audit_degradation(
        {
            "G_DATA_QUALITY_DEGRADED": [
                {"id": 757, "degraded_cause": "mirror_account_terminal"}
            ]
        },
        enabled_strategy_count=1,
        run_backtests=True,
    )

    assert degradation["degraded_signal_count"] == 0
    assert degradation["mirror_account_terminal_count"] == 1
    recommendation = pma.audit_degradation_recommendation(degradation)
    assert "AUDIT-DEGRADED-SIGNAL" not in recommendation
    assert "AUDIT-DEGRADED-COPY-TRADE-TERMINAL" in recommendation


def test_stale_generation_mirror_is_not_admitted_by_sql():
    source = inspect.getsource(pma.load_copy_trade_parity_records)

    assert "blown_date >= :target_date" in source
    assert '"target_date": target_date' in source


def test_j_seat_kind_is_needs_review_not_finding():
    assert "J_SEAT_NO_LIVE_ACCOUNT" in pma.NEEDS_REVIEW_CATS
    assert "J_SEAT_NO_LIVE_ACCOUNT" not in pma.FINDING_CATS
    assert "J_SEAT_NO_LIVE_ACCOUNT" in pma.CATEGORY_ROSTER

    rollup = pma.summarize_category_rollup(
        {"J_SEAT_NO_LIVE_ACCOUNT": [{"id": 757}]}
    )
    assert rollup["needs_review"] == 1
    assert rollup["findings"] == 0


def test_closed_mirror_with_null_blown_date_is_degraded_not_category_f():
    records = pma.build_copy_trade_parity_records(
        [_source_position(status="closed", blown_date=None)], _negative_mirror_roundtrip()[:1]
    )

    assert len(records) == 1
    assert records[0]["kind"] == "G_DATA_QUALITY_DEGRADED"
    assert records[0]["degraded_cause"] == "mirror_account_terminal"
    assert "[MIRROR ACCOUNT TERMINAL]" in records[0]["degraded_reason"]
    assert "as of None" not in records[0]["degraded_reason"]


def test_closed_mirror_null_blown_date_excluded_from_findings():
    findings = pma.build_copy_trade_parity_findings(
        [_source_position(status="closed", blown_date=None)], _negative_mirror_roundtrip()[:1]
    )

    assert findings == []


def test_undated_terminal_admitted_only_for_current_generation_sql():
    source = inspect.getsource(pma.load_copy_trade_parity_records)

    assert "pfa.blown_date IS NULL" in source
    assert "NOT EXISTS" in source
    assert "newer.sim_account_id = pfa.sim_account_id" in source
    assert "pfa.created_at::date <= :target_date" in source
