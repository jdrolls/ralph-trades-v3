"""Regression for #2092: copy-trade parity must see source exits the reconciler left pending.

Since #2049 the live NT reconciler leaves an executor-issued exit (EOD flatten,
market close) unreconciled when it carries a native order ID but no saved
bracket identity. The audit used to load only ``matched_*`` source fills, so
those positions replayed as entry-only, scored ``source_fill_pnl=$0`` and filed
a false F_COPY_TRADE_PNL_DIVERGENCE every session (#2080/#2084/#2086/#2090/#2092
for strategy 561, #2079/#2085 for strategy 1264). Fixtures below are the
production rows for those sessions.
"""

from __future__ import annotations

import importlib.util
import inspect
from datetime import datetime, timezone
from pathlib import Path


def _load():
    repo_root = Path(__file__).resolve().parents[2]
    script_path = repo_root / "scripts" / "post_market_audit.py"
    spec = importlib.util.spec_from_file_location("post_market_audit_2092", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


pma = _load()
UNRECONCILED = pma.COPY_TRADE_UNRECONCILED_SOURCE_CLASSIFICATION


def _utc(*args):
    return datetime(*args, tzinfo=timezone.utc)


def _position(position_id, source, mirror, instrument_id, contract, quantity, opened_at, closed_at, pnl):
    return {
        "live_strategy_id": 561,
        "source_account": source,
        "mirror_account": mirror,
        "instrument_id": instrument_id,
        "position_id": position_id,
        "contract_symbol": contract,
        "quantity": quantity,
        "avg_entry_price": None,
        "opened_at": opened_at,
        "closed_at": closed_at,
        "realized_pnl": pnl,
        "entry_suspect": False,
        "mirror_account_status": "eval",
        "mirror_account_blown_date": None,
    }


def _fill(account, instrument, side, quantity, price, nt_time, classification, matched_position_id=None):
    return {
        "account": account,
        "instrument": instrument,
        "side": side,
        "quantity": quantity,
        "price": price,
        "nt_time": nt_time,
        "classification": classification,
        "matched_position_id": matched_position_id,
    }


def _strategy_561_2026_10_07(exit_classification):
    source, mirror, contract = "SimCT-Tradeify-3", "TDFYSL50948981871", "M2K DEC26"
    positions = [_position(
        22489, source, mirror, "M2K.v.0", "M2K", 2,
        _utc(2026, 10, 7, 13, 35, 32, 274747), _utc(2026, 10, 7, 20, 1, 14, 632131), -96.0,
    )]
    mirror_fills = [
        _fill(mirror, contract, "Long", 2, 2820.6, _utc(2026, 10, 7, 13, 35, 31, 469000), "mirror"),
        _fill(mirror, contract, "Short", 2, 2811.0, _utc(2026, 10, 7, 19, 59, 20, 103000), "mirror"),
    ]
    source_fills = [
        _fill(source, contract, "Long", 2, 2820.6, _utc(2026, 10, 7, 13, 35, 32, 274747), "matched_order"),
        _fill(source, contract, "Short", 2, 2811.0, _utc(2026, 10, 7, 19, 59, 20, 464422), exit_classification),
    ]
    return positions, mirror_fills, source_fills


def _actionable(records):
    return [r for r in records if str(r.get("finding") or r.get("kind") or "").startswith("F_")]


def _source_replay_gaps(records):
    """#2101: an entry-only source replay whose mirror matched the source realized
    P&L (diff and gross_diff within tolerance) is a visible coverage note, not F."""
    gaps = [r for r in records if r.get("audit_coverage_note")]
    assert all(r["kind"] == "B_COPY_TRADE_VARIANCE" for r in gaps), records
    return gaps


def test_2092_unreconciled_eod_exit_reconstructs_source_pnl():
    positions, mirror_fills, source_fills = _strategy_561_2026_10_07(UNRECONCILED)
    records = pma.build_copy_trade_parity_records(positions, mirror_fills, source_fills)

    # A parity-clean position emits no record at all.
    assert records == [], records
    replay = pma.reconstruct_copy_trade_mirror_pnl(source_fills, "M2K")
    assert replay["warnings"] == []
    assert round(replay["pnl"], 2) == -96.0


def test_2092_without_the_exit_leg_the_old_false_divergence_reproduces():
    """Pins the pre-fix behaviour: a NULL-classified exit is invisible to the replay."""
    positions, mirror_fills, source_fills = _strategy_561_2026_10_07(None)
    records = pma.build_copy_trade_parity_records(positions, mirror_fills, source_fills)

    assert _actionable(records) == [], records
    findings = _source_replay_gaps(records)
    assert findings, "an entry-only source replay must still be visible"
    assert findings[0]["source_fill_pnl"] == 0.0


def test_2092_strategy_1264_short_with_pending_exit_is_clean():
    source, mirror, contract = "SimCT-Goat-1", "GFTEEODJONATHAN25354", "MGC DEC26"
    positions = [_position(
        21993, source, mirror, "MGC.v.0", "MGC", -1,
        _utc(2026, 9, 30, 16, 30, 35, 947192), _utc(2026, 9, 30, 20, 2, 43, 540370), 66.0,
    )]
    positions[0]["live_strategy_id"] = 1264
    mirror_fills = [
        _fill(mirror, contract, "Short", 1, 4191.4, _utc(2026, 9, 30, 16, 30, 35, 500000), "mirror"),
        _fill(mirror, contract, "Long", 1, 4184.7, _utc(2026, 9, 30, 20, 2, 37, 0), "mirror"),
    ]
    source_fills = [
        _fill(source, contract, "Short", 1, 4191.4, _utc(2026, 9, 30, 16, 30, 35, 947192), "matched_order"),
        _fill(source, contract, "Long", 1, 4184.8, _utc(2026, 9, 30, 20, 2, 37, 197440), UNRECONCILED),
    ]
    records = pma.build_copy_trade_parity_records(positions, mirror_fills, source_fills)

    assert _actionable(records) == [], records


def test_2092_distant_unreconciled_fill_is_never_bound_as_a_leg():
    """A pre-session test fill on the same account must not stand in for the exit."""
    positions, mirror_fills, source_fills = _strategy_561_2026_10_07(None)
    source_fills = [f for f in source_fills if f["classification"] == "matched_order"]
    source_fills.append(_fill(
        "SimCT-Tradeify-3", "M2K DEC26", "Short", 2, 2900.0,
        _utc(2026, 10, 7, 12, 45, 3), UNRECONCILED,
    ))
    records = pma.build_copy_trade_parity_records(positions, mirror_fills, source_fills)

    findings = _source_replay_gaps(records)
    assert findings and findings[0]["source_fill_pnl"] == 0.0


def test_2092_pending_close_label_cannot_masquerade_as_an_exact_link():
    assert pma._copy_trade_source_fill_classification({"classification": UNRECONCILED})
    assert not pma._copy_trade_source_fill_classification(
        {"classification": UNRECONCILED, "matched_position_id": 22489}
    )
    assert not pma._copy_trade_source_fill_classification({"classification": None})


def test_2092_loader_admits_only_pending_native_close_orders():
    source = inspect.getsource(pma.load_copy_trade_parity_records)
    assert "classification IS NULL" in source
    assert "AND reconciled_at IS NULL" in source
    assert "AND matched_position_id IS NULL" in source
    # Only a Filled NT "Close" order qualifies: it can never open a position,
    # so an unrelated entry on the same account cannot stand in for an exit.
    assert "FROM nt_order_events oe" in source
    assert "oe.order_id = nt_executions.order_id" in source
    assert "LOWER(BTRIM(COALESCE(oe.order_name, ''))) = 'close'" in source
    assert '"unreconciled": COPY_TRADE_UNRECONCILED_SOURCE_CLASSIFICATION' in source


def test_2092_pending_close_fill_is_never_used_as_an_entry_leg():
    """Entry leg missing from the ledger link: a Close fill must not fill the gap."""
    positions, mirror_fills, _ = _strategy_561_2026_10_07(UNRECONCILED)
    source_fills = [
        _fill("SimCT-Tradeify-3", "M2K DEC26", "Long", 2, 2820.6,
              _utc(2026, 10, 7, 13, 35, 32), UNRECONCILED),
        _fill("SimCT-Tradeify-3", "M2K DEC26", "Short", 2, 2811.0,
              _utc(2026, 10, 7, 19, 59, 20), UNRECONCILED),
    ]
    records = pma.build_copy_trade_parity_records(positions, mirror_fills, source_fills)

    findings = _source_replay_gaps(records)
    assert findings, "a source entry proven only by a Close order must stay visible"
    assert findings[0]["source_fill_pnl"] == 0.0


def _ng_dark_follower_case(other_follower_live):
    """2026-10-07 strategy 1326: copier tab bound to expired NG OCT26."""
    source, mirror = "SimCT-Bulenox-4", "BX103090-11"
    positions = [_position(
        22529, source, mirror, "NG.v.0", "NG", -2,
        _utc(2026, 10, 7, 14, 50, 4), _utc(2026, 10, 7, 18, 0, 43), 1060.0,
    )]
    positions[0]["live_strategy_id"] = 1326
    source_fills = [
        _fill(source, "NG NOV26", "Short", 2, 3.500, _utc(2026, 10, 7, 14, 50, 4), "matched_order"),
        _fill(source, "NG NOV26", "Long", 2, 3.447, _utc(2026, 10, 7, 18, 0, 40), UNRECONCILED),
    ]
    mirror_fills = []
    if other_follower_live:
        m2k_positions, m2k_mirror, m2k_source = _strategy_561_2026_10_07(UNRECONCILED)
        positions += m2k_positions
        source_fills += m2k_source
        mirror_fills += m2k_mirror
    return positions, mirror_fills, source_fills


def test_2092_dark_follower_beside_live_followers_stays_actionable():
    positions, mirror_fills, source_fills = _ng_dark_follower_case(other_follower_live=True)
    records = pma.build_copy_trade_parity_records(positions, mirror_fills, source_fills)

    by_strategy = {r["live_strategy_id"]: r["kind"] for r in records}
    assert by_strategy == {1326: "F_COPY_TRADE_PNL_DIVERGENCE"}, records


def test_2092_feed_dark_for_every_follower_is_degraded_not_actionable():
    positions, mirror_fills, source_fills = _ng_dark_follower_case(other_follower_live=False)
    records = pma.build_copy_trade_parity_records(positions, mirror_fills, source_fills)

    assert [(r["kind"], r.get("degraded_cause")) for r in records] == [
        ("G_DATA_QUALITY_DEGRADED", "mirror_telemetry_absent")
    ]
