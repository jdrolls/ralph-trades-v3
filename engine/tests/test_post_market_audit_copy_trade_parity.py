"""Regression tests for post_market_audit copy-trade P&L parity (#938)."""

from __future__ import annotations

import importlib.util
import inspect
from datetime import date, datetime, timedelta, timezone
from pathlib import Path


def load_post_market_audit_module():
    repo_root = Path(__file__).resolve().parents[2]
    script_path = repo_root / "scripts" / "post_market_audit.py"
    spec = importlib.util.spec_from_file_location("post_market_audit", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _utc(*args):
    return datetime(*args, tzinfo=timezone.utc)


SOURCE = "SimCT-Bulenox-1"
MIRROR = "BX103090-08"


def _position(
    position_id: int,
    opened_at: datetime,
    closed_at: datetime,
    realized_pnl: float,
    *,
    entry_suspect: bool = False,
):
    return {
        "live_strategy_id": 228,
        "source_account": SOURCE,
        "mirror_account": MIRROR,
        "instrument_id": "SI.v.0",
        "position_id": position_id,
        "contract_symbol": "SI JUL26",
        "quantity": 1,
        "avg_entry_price": 62.0,
        "opened_at": opened_at,
        "closed_at": closed_at,
        "realized_pnl": realized_pnl,
        "entry_suspect": entry_suspect,
    }


def _fill(
    side: str,
    price: float,
    nt_time: datetime,
    *,
    account: str = MIRROR,
    classification: str = "mirror",
    quantity: float = 1,
    matched_position_id=None,
):
    return {
        "account": account,
        "instrument": "SI JUL26",
        "side": side,
        "quantity": quantity,
        "price": price,
        "nt_time": nt_time,
        "classification": classification,
        "matched_position_id": matched_position_id,
    }


def _mirror_rejection(
    nt_time: datetime,
    *,
    account: str = MIRROR,
    instrument: str = "SI JUL26",
    order_name: str = " Copied",
    order_type: str = "Market",
    order_action: str = "Buy",
    quantity: float = 1,
):
    return {
        "event_id": 9001,
        "order_id": "copied-entry-1",
        "account": account,
        "instrument": instrument,
        "order_name": order_name,
        "order_type": order_type,
        "order_action": order_action,
        "order_state": "Rejected",
        "quantity": quantity,
        "nt_time": nt_time,
        "native_reason": "Access is denied",
    }


def test_reconstruct_copy_trade_mirror_pnl_si_roundtrips():
    audit = load_post_market_audit_module()
    result = audit.reconstruct_copy_trade_mirror_pnl(
        [
            _fill("Long", 62.190, _utc(2026, 7, 6, 14, 0)),
            _fill("Short", 62.170, _utc(2026, 7, 6, 14, 1)),
            _fill("Short", 62.045, _utc(2026, 7, 6, 15, 0)),
            _fill("Long", 62.130, _utc(2026, 7, 6, 15, 1)),
        ],
        "SI",
    )
    assert result["warnings"] == []
    assert round(result["pnl"], 2) == -525.00
    assert [round(rt["pnl"], 2) for rt in result["roundtrips"]] == [-100.00, -425.00]


def _load_apex_instrument_config():
    """Load ApexPhaseSimulator.INSTRUMENT_CONFIG (the single source of truth for
    per-root point values) from the engine, resolving the src.* import path the
    same way the audit script does at runtime."""
    import sys

    repo_root = Path(__file__).resolve().parents[2]
    engine_dir = repo_root / "engine"
    if str(engine_dir) not in sys.path:
        sys.path.insert(0, str(engine_dir))
    from src.core.apex import ApexPhaseSimulator  # noqa: E402

    return ApexPhaseSimulator.INSTRUMENT_CONFIG


def test_copy_trade_point_value_map_matches_apex_instrument_config():
    """#1191 drift guard: COPY_TRADE_POINT_VALUE_BY_ROOT must mirror the engine's
    ApexPhaseSimulator.INSTRUMENT_CONFIG exactly — same roots, same values. This
    is the single-source-of-truth enforcement: a root added to apex, or a value
    drifting between the two maps, fails here loudly rather than silently emitting
    a 'missing point value' warning that force-flags a spurious copy-trade finding."""
    audit = load_post_market_audit_module()
    copy_trade_map = audit.COPY_TRADE_POINT_VALUE_BY_ROOT
    apex_map = {
        root: cfg["point_value"]
        for root, cfg in _load_apex_instrument_config().items()
    }

    missing_from_copy_trade = sorted(set(apex_map) - set(copy_trade_map))
    assert not missing_from_copy_trade, (
        "roots in apex INSTRUMENT_CONFIG but missing from COPY_TRADE_POINT_VALUE_BY_ROOT "
        f"(would emit 'missing point value' warnings): {missing_from_copy_trade}"
    )

    extra_in_copy_trade = sorted(set(copy_trade_map) - set(apex_map))
    assert not extra_in_copy_trade, (
        "roots in COPY_TRADE_POINT_VALUE_BY_ROOT not present in apex INSTRUMENT_CONFIG: "
        f"{extra_in_copy_trade}"
    )

    value_mismatches = {
        root: (copy_trade_map[root], apex_map[root])
        for root in copy_trade_map
        if copy_trade_map[root] != apex_map[root]
    }
    assert not value_mismatches, (
        f"point-value drift between copy-trade map and apex (root: (copy, apex)): {value_mismatches}"
    )


def test_reconstruct_copy_trade_mirror_pnl_zt_rates_no_missing_point_value_warning():
    """#1191 regression: ZT (2-Year T-Note, point_value=2000) must reconstruct a real
    roundtrip P&L with NO 'missing point value' warning. Reproduces strategy 558 pos
    9585 (SimCT-Goat-2): Short 2 @ 102.7890625 -> Long 2 @ 102.78515625 = +$15.62,
    matching the source live_positions.realized_pnl. Before the fix ZT was absent from
    the map, so this returned $0.00 + a warning that force-flagged the finding."""
    audit = load_post_market_audit_module()
    result = audit.reconstruct_copy_trade_mirror_pnl(
        [
            _fill("Short", 102.7890625, _utc(2026, 7, 22, 14, 16), quantity=2),
            _fill("Long", 102.78515625, _utc(2026, 7, 22, 20, 1), quantity=2),
        ],
        "ZT",
    )
    assert result["warnings"] == []
    assert round(result["pnl"], 2) == 15.62
    assert [round(rt["pnl"], 2) for rt in result["roundtrips"]] == [15.62]


def test_alpha_wolf_copy_trade_parity_flags_source_positive_mirror_negative_and_suspect():
    """2026-07-06 issue shape: source +2475, mirror -525, suspect source entry."""
    audit = load_post_market_audit_module()
    positions = [
        _position(7426, _utc(2026, 7, 6, 14, 0), _utc(2026, 7, 6, 14, 1), 2575.0, entry_suspect=True),
        {**_position(7427, _utc(2026, 7, 6, 15, 0), _utc(2026, 7, 6, 15, 1), -100.0), "quantity": -1},
    ]
    mirror_fills = [
        _fill("Long", 62.190, _utc(2026, 7, 6, 14, 0, 5)),
        _fill("Short", 62.170, _utc(2026, 7, 6, 14, 0, 55)),
        _fill("Short", 62.045, _utc(2026, 7, 6, 15, 0, 5)),
        _fill("Long", 62.130, _utc(2026, 7, 6, 15, 0, 55)),
    ]

    findings = audit.build_copy_trade_parity_findings(positions, mirror_fills)

    assert len(findings) == 1
    f = findings[0]
    assert f["kind"] == "F_COPY_TRADE_PNL_DIVERGENCE"
    assert f["live_strategy_id"] == 228
    assert f["source_account"] == SOURCE
    assert f["mirror_account"] == MIRROR
    assert round(f["source_pnl"], 2) == 2475.00
    assert round(f["mirror_pnl"], 2) == -525.00
    assert round(f["diff"], 2) == 3000.00
    assert f["entry_suspect_count"] == 1
    assert f["positions"][0]["position_id"] == 7426
    assert f["positions"][0]["entry_suspect"] is True


def test_clean_copy_trade_day_has_no_findings_when_mirror_fills_match_source_pnl():
    audit = load_post_market_audit_module()
    positions = [
        _position(8001, _utc(2026, 7, 7, 14, 0), _utc(2026, 7, 7, 14, 1), -100.0),
    ]
    mirror_fills = [
        _fill("Long", 62.190, _utc(2026, 7, 7, 14, 0, 5)),
        _fill("Short", 62.170, _utc(2026, 7, 7, 14, 0, 55)),
    ]

    assert audit.build_copy_trade_parity_findings(positions, mirror_fills) == []


def test_missing_expected_entry_surfaces_nearby_fill_on_other_configured_follower(capsys):
    audit = load_post_market_audit_module()
    opened = _utc(2026, 9, 28, 13, 40, 44)
    closed = _utc(2026, 9, 28, 13, 41, 44)
    other_follower = "SIM-FOLLOWER-B"
    expected = {
        **_position(601, opened, closed, 5.0),
        "instrument_id": "M2K.v.0",
        "contract_symbol": "M2K DEC26",
        "quantity": 2,
    }
    expected["realized_pnl"] = 161.0
    # This other position makes the candidate account a configured follower in
    # the audit input without giving it a same-time M2K source position.
    configured_other = {
        **_position(602, _utc(2026, 9, 28, 15, 0), _utc(2026, 9, 28, 15, 1), 0.0),
        "mirror_account": other_follower,
        "instrument_id": "MNQ.v.0",
        "contract_symbol": "MNQ DEC26",
    }
    source_fills = [
        {**_fill("Long", 2000.0, opened, account=SOURCE, classification="matched_order", quantity=2), "instrument": "M2K DEC26"},
        {**_fill("Short", 2016.1, closed, account=SOURCE, classification="matched_position_exit", quantity=2), "instrument": "M2K DEC26"},
    ]
    mirror_fills = [
        {**_fill("Long", 2000.0, opened - timedelta(milliseconds=400), account=other_follower,
                 classification="mirror", quantity=2), "instrument": "M2K DEC26"},
        # The expected follower is active in the session, on MNQ; the M2K
        # source execution was still missing from that exact account.
        {**_fill("Long", 20000.0, opened, account=MIRROR, classification="mirror"),
         "instrument": "MNQ DEC26"},
    ]

    records = audit.build_copy_trade_parity_records(
        [expected, configured_other], mirror_fills, source_fills,
    )
    record = next(r for r in records if r["live_strategy_id"] == expected["live_strategy_id"])
    position = record["positions"][0]

    assert record["kind"] == "F_COPY_TRADE_PNL_DIVERGENCE"
    assert position["position_id"] == 601
    assert position["missing_or_bad_mirror_fills"] is True
    assert position["possible_cross_follower_fills"] == [{
        "account": other_follower,
        "instrument": "M2K DEC26",
        "side": "Long",
        "quantity": 2.0,
        "nt_time": opened - timedelta(milliseconds=400),
        "delta_seconds": 0.4,
    }]
    position["possible_cross_follower_fills"] *= 5
    audit.print_copy_trade_parity(records)
    output = capsys.readouterr().out
    assert "possible_cross_follower_fills=[SIM-FOLLOWER-B Long 2 M2K DEC26" in output
    assert "(+1 more; total=5)" in output
    assert "not proof of route causation" in output


def test_missing_mnq_entry_surfaces_the_reverse_crossed_follower_direction():
    audit = load_post_market_audit_module()
    opened = _utc(2026, 9, 28, 13, 40, 44)
    closed = _utc(2026, 9, 28, 13, 41, 44)
    expected_follower = "SIM-FOLLOWER-B"
    other_follower = MIRROR
    expected = {
        **_position(605, opened, closed, 80.0),
        "live_strategy_id": 562,
        "source_account": "SIM-SOURCE-B",
        "mirror_account": expected_follower,
        "instrument_id": "MNQ.v.0",
        "contract_symbol": "MNQ DEC26",
        "quantity": -2,
    }
    configured_other = {
        **_position(606, _utc(2026, 9, 28, 15, 0), _utc(2026, 9, 28, 15, 1), 0.0),
        "live_strategy_id": 563,
        "mirror_account": other_follower,
        "instrument_id": "M2K.v.0",
        "contract_symbol": "M2K DEC26",
    }
    source_fills = [
        {**_fill("Short", 20000.0, opened, account="SIM-SOURCE-B", classification="matched_order", quantity=2), "instrument": "MNQ DEC26"},
        {**_fill("Long", 20020.0, closed, account="SIM-SOURCE-B", classification="matched_position_exit", quantity=2), "instrument": "MNQ DEC26"},
    ]
    mirror_fills = [
        {**_fill("Short", 20000.0, opened - timedelta(milliseconds=400), account=other_follower,
                 quantity=2), "instrument": "MNQ DEC26"},
        {**_fill("Long", 5000.0, opened, account=expected_follower), "instrument": "M2K DEC26"},
    ]

    records = audit.build_copy_trade_parity_records(
        [expected, configured_other], mirror_fills, source_fills,
    )
    record = next(r for r in records if r["live_strategy_id"] == expected["live_strategy_id"])
    position = record["positions"][0]

    assert position["possible_cross_follower_fills"][0]["account"] == other_follower
    assert position["possible_cross_follower_fills"][0]["side"] == "Short"
    assert position["possible_cross_follower_fills"][0]["quantity"] == 2.0
    assert position["possible_cross_follower_fills"][0]["delta_seconds"] == 0.4


def test_cross_follower_diagnostic_rejects_wrong_contract_and_out_of_window_fill():
    audit = load_post_market_audit_module()
    opened = _utc(2026, 9, 28, 13, 40, 44)
    closed = _utc(2026, 9, 28, 13, 41, 44)
    expected = {
        **_position(601, opened, closed, 161.0),
        "instrument_id": "M2K.v.0",
        "contract_symbol": "M2K DEC26",
        "quantity": 2,
    }
    other_follower = "SIM-FOLLOWER-B"
    configured_other = {
        **_position(602, _utc(2026, 9, 28, 15, 0), _utc(2026, 9, 28, 15, 1), 0.0),
        "mirror_account": other_follower,
        "instrument_id": "MNQ.v.0",
        "contract_symbol": "MNQ DEC26",
    }
    source_fills = [
        {**_fill("Long", 2000.0, opened, account=SOURCE, classification="matched_order", quantity=2), "instrument": "M2K DEC26"},
        {**_fill("Short", 2016.1, closed, account=SOURCE, classification="matched_position_exit", quantity=2), "instrument": "M2K DEC26"},
    ]
    mirror_fills = [
        {**_fill("Long", 2000.0, opened + timedelta(seconds=1), account=other_follower, quantity=2),
         "instrument": "M2K MAR27"},
        {**_fill("Long", 2000.0, opened + timedelta(seconds=121), account=other_follower, quantity=2),
         "instrument": "M2K DEC26"},
        {**_fill("Long", 2000.0, opened + timedelta(seconds=1), account="unconfigured", quantity=2),
         "instrument": "M2K DEC26"},
        {**_fill("Long", 2000.0, None, account=other_follower, quantity=2),
         "instrument": "M2K DEC26"},
        {**_fill("Long", 2000.0, "not-a-timestamp", account=other_follower, quantity=2),
         "instrument": "M2K DEC26"},
        {**_fill("Long", 2000.0, opened + timedelta(seconds=1), account=other_follower, quantity=float("nan")),
         "instrument": "M2K DEC26"},
        {**_fill("Long", 2000.0, opened + timedelta(seconds=1), account=other_follower, quantity=None),
         "instrument": "M2K DEC26"},
        {**_fill("Long", 2000.0, opened + timedelta(seconds=1), account=other_follower, quantity="bad"),
         "instrument": "M2K DEC26"},
    ]

    records = audit.build_copy_trade_parity_records(
        [expected, configured_other], mirror_fills, source_fills,
    )
    record = next(r for r in records if r["live_strategy_id"] == expected["live_strategy_id"])
    position = record["positions"][0]

    assert position["possible_cross_follower_fills"] == []


def test_split_candidate_fills_match_residual_but_bystander_full_size_does_not():
    audit = load_post_market_audit_module()
    opened = _utc(2026, 9, 28, 13, 40, 44)
    closed = _utc(2026, 9, 28, 13, 41, 44)
    other_follower = "SIM-FOLLOWER-B"
    expected = {
        **_position(601, opened, closed, 161.0),
        "instrument_id": "M2K.v.0", "contract_symbol": "M2K DEC26", "quantity": 2,
    }
    configured_other = {
        **_position(602, _utc(2026, 9, 28, 15, 0), _utc(2026, 9, 28, 15, 1), 0.0),
        "mirror_account": other_follower,
        "instrument_id": "MNQ.v.0", "contract_symbol": "MNQ DEC26",
    }
    source_fills = [
        {**_fill("Long", 2000.0, opened, account=SOURCE, classification="matched_order", quantity=2), "instrument": "M2K DEC26"},
        {**_fill("Short", 2016.1, closed, account=SOURCE, classification="matched_position_exit", quantity=2), "instrument": "M2K DEC26"},
    ]
    split_candidates = [
        {**_fill("Long", 2000.0, opened - timedelta(seconds=1), account=other_follower, quantity=1), "instrument": "M2K DEC26"},
        {**_fill("Long", 2000.0, opened + timedelta(seconds=1), account=other_follower, quantity=1), "instrument": "M2K DEC26"},
    ]
    split_records = audit.build_copy_trade_parity_records(
        [expected, configured_other], split_candidates, source_fills,
    )
    split_position = next(
        r for r in split_records if r["live_strategy_id"] == expected["live_strategy_id"]
    )["positions"][0]
    assert sum(item["quantity"] for item in split_position["possible_cross_follower_fills"]) == 2.0

    partial_expected = {**expected, "position_id": 603}
    residual_fills = [
        {**_fill("Long", 2000.0, opened + timedelta(milliseconds=100), account=MIRROR, quantity=1),
         "instrument": "M2K DEC26"},
        {**_fill("Long", 2000.0, opened + timedelta(milliseconds=200), account=other_follower, quantity=2),
         "instrument": "M2K DEC26"},
    ]
    residual_records = audit.build_copy_trade_parity_records(
        [partial_expected, configured_other], residual_fills, source_fills,
    )
    residual_position = next(
        r for r in residual_records if r["live_strategy_id"] == partial_expected["live_strategy_id"]
    )["positions"][0]
    assert residual_position["possible_cross_follower_fills"] == []


def test_candidate_fill_consumed_as_another_positions_expected_entry_is_excluded():
    audit = load_post_market_audit_module()
    opened = _utc(2026, 9, 28, 13, 40, 44)
    closed = _utc(2026, 9, 28, 13, 41, 44)
    other_follower = "SIM-FOLLOWER-B"
    missing = {
        **_position(601, opened, closed, 5.0),
        "instrument_id": "M2K.v.0", "contract_symbol": "M2K DEC26",
    }
    copied_for_other_source = {
        **_position(604, opened, closed, 5.0),
        "source_account": "SimCT-Other-1", "mirror_account": other_follower,
        "instrument_id": "M2K.v.0", "contract_symbol": "M2K DEC26",
    }
    configured_witness = {
        **_position(602, _utc(2026, 9, 28, 15, 0), _utc(2026, 9, 28, 15, 1), 0.0),
        "mirror_account": other_follower,
        "instrument_id": "MNQ.v.0", "contract_symbol": "MNQ DEC26",
    }
    source_fills = [
        {**_fill("Long", 2000.0, opened, account=SOURCE, classification="matched_order"), "instrument": "M2K DEC26"},
        {**_fill("Short", 2001.0, closed, account=SOURCE, classification="matched_position_exit"), "instrument": "M2K DEC26"},
        {**_fill("Long", 2000.0, opened, account="SimCT-Other-1", classification="matched_order"), "instrument": "M2K DEC26"},
        {**_fill("Short", 2001.0, closed, account="SimCT-Other-1", classification="matched_position_exit"), "instrument": "M2K DEC26"},
    ]
    mirror_fills = [
        {**_fill("Long", 2000.0, opened, account=other_follower), "instrument": "M2K DEC26"},
    ]

    records = audit.build_copy_trade_parity_records(
        [missing, copied_for_other_source, configured_witness], mirror_fills, source_fills,
    )
    missing_position = next(
        r for r in records if r["live_strategy_id"] == missing["live_strategy_id"]
    )["positions"][0]

    assert missing_position["possible_cross_follower_fills"] == []


def test_partial_mirror_fills_replay_as_clean_fifo_roundtrip():
    audit = load_post_market_audit_module()
    result = audit.reconstruct_copy_trade_mirror_pnl(
        [
            _fill("Long", 62.190, _utc(2026, 7, 7, 14, 0, 5)),
            _fill("Long", 62.190, _utc(2026, 7, 7, 14, 0, 6)),
            _fill("Short", 62.170, _utc(2026, 7, 7, 14, 0, 55)),
            _fill("Short", 62.170, _utc(2026, 7, 7, 14, 0, 56)),
        ],
        "SI",
    )

    assert result["warnings"] == []
    assert round(result["pnl"], 2) == -200.00
    assert [rt["quantity"] for rt in result["roundtrips"]] == [1.0, 1.0]


def test_adjacent_clean_roundtrips_do_not_double_count_padded_windows():
    audit = load_post_market_audit_module()
    positions = [
        _position(8101, _utc(2026, 7, 7, 14, 0), _utc(2026, 7, 7, 14, 1), -100.0),
        _position(8102, _utc(2026, 7, 7, 14, 2), _utc(2026, 7, 7, 14, 3), -100.0),
    ]
    mirror_fills = [
        _fill("Long", 62.190, _utc(2026, 7, 7, 14, 0, 5)),
        _fill("Short", 62.170, _utc(2026, 7, 7, 14, 0, 55)),
        _fill("Long", 62.190, _utc(2026, 7, 7, 14, 2, 5)),
        _fill("Short", 62.170, _utc(2026, 7, 7, 14, 2, 55)),
    ]

    assert audit.build_copy_trade_parity_findings(positions, mirror_fills) == []


def test_copy_trade_parity_uses_mirror_nt_executions_not_source_live_positions_alone():
    """A positive source live_positions P&L is not enough; mirror fills can prove loss."""
    audit = load_post_market_audit_module()
    positions = [
        _position(8002, _utc(2026, 7, 7, 14, 0), _utc(2026, 7, 7, 14, 1), 100.0),
    ]
    mirror_fills = [
        _fill("Long", 62.190, _utc(2026, 7, 7, 14, 0, 5)),
        _fill("Short", 62.170, _utc(2026, 7, 7, 14, 0, 55)),
    ]

    findings = audit.build_copy_trade_parity_findings(positions, mirror_fills)

    assert len(findings) == 1
    assert round(findings[0]["source_pnl"], 2) == 100.00
    assert round(findings[0]["mirror_pnl"], 2) == -100.00


def test_copy_trade_parity_reports_complete_source_fill_slippage_as_b_context():
    """Same-sign copy slippage: source and mirror both win, but not equally."""
    audit = load_post_market_audit_module()
    positions = [
        _position(8003, _utc(2026, 7, 7, 14, 0), _utc(2026, 7, 7, 14, 1), 100.0),
    ]
    source_fills = [
        _fill("Long", 62.000, _utc(2026, 7, 7, 14, 0, 0), account=SOURCE, classification="matched_order"),
        _fill("Short", 62.020, _utc(2026, 7, 7, 14, 1, 0), account=SOURCE, classification="matched_position_exit"),
    ]
    mirror_fills = [
        _fill("Long", 62.000, _utc(2026, 7, 7, 14, 0, 5)),
        _fill("Short", 62.015, _utc(2026, 7, 7, 14, 0, 55)),
    ]

    records = audit.build_copy_trade_parity_records(positions, mirror_fills, source_fills)

    assert len(records) == 1
    f = records[0]
    assert f["kind"] == "B_COPY_TRADE_VARIANCE"
    assert round(f["source_pnl"], 2) == 100.00
    assert round(f["source_fill_pnl"], 2) == 100.00
    assert round(f["mirror_pnl"], 2) == 75.00
    assert round(f["source_vs_mirror_slippage"], 2) == 25.00
    assert round(f["copy_slippage_pnl"], 2) == 25.00
    assert round(f["positions"][0]["source_fill_pnl"], 2) == 100.00
    assert round(f["positions"][0]["copy_slippage_pnl"], 2) == 25.00
    assert f["positions"][0]["source_fills"] == source_fills
    assert audit.build_copy_trade_parity_findings(positions, mirror_fills, source_fills) == []


def test_copy_trade_parity_reports_source_accounting_drift_as_b_context():
    """Source and mirror fills agree, but live_positions.realized_pnl drifted."""
    audit = load_post_market_audit_module()
    positions = [
        _position(8363, _utc(2026, 7, 9, 14, 0), _utc(2026, 7, 9, 14, 1), 125.0),
    ]
    source_fills = [
        _fill("Long", 62.000, _utc(2026, 7, 9, 14, 0, 0), account=SOURCE, classification="matched_order", quantity=2),
        _fill("Short", 62.010, _utc(2026, 7, 9, 14, 1, 0), account=SOURCE, classification="matched_position_exit", quantity=2),
    ]
    mirror_fills = [
        _fill("Long", 62.000, _utc(2026, 7, 9, 14, 0, 5), quantity=2),
        _fill("Short", 62.010, _utc(2026, 7, 9, 14, 0, 55), quantity=2),
    ]

    records = audit.build_copy_trade_parity_records(positions, mirror_fills, source_fills)

    assert len(records) == 1
    assert records[0]["kind"] == "B_COPY_TRADE_VARIANCE"
    assert round(records[0]["source_pnl"], 2) == 125.00
    assert round(records[0]["source_fill_pnl"], 2) == 100.00
    assert round(records[0]["mirror_pnl"], 2) == 100.00
    assert records[0]["positions"][0]["source_warnings"] == []
    assert records[0]["positions"][0]["warnings"] == []


def test_clean_source_fill_sign_prevents_accounting_drift_from_forcing_f():
    """Clean source/mirror fills agree; live_positions.realized_pnl sign drift is B only."""
    audit = load_post_market_audit_module()
    positions = [
        _position(8365, _utc(2026, 7, 9, 14, 0), _utc(2026, 7, 9, 14, 1), -100.0),
    ]
    source_fills = [
        _fill("Long", 62.000, _utc(2026, 7, 9, 14, 0, 0), account=SOURCE, classification="matched_order"),
        _fill("Short", 62.020, _utc(2026, 7, 9, 14, 1, 0), account=SOURCE, classification="matched_position_exit"),
    ]
    mirror_fills = [
        _fill("Long", 62.000, _utc(2026, 7, 9, 14, 0, 5)),
        _fill("Short", 62.020, _utc(2026, 7, 9, 14, 0, 55)),
    ]

    records = audit.build_copy_trade_parity_records(positions, mirror_fills, source_fills)
    findings = audit.build_copy_trade_parity_findings(positions, mirror_fills, source_fills)

    assert findings == []
    assert len(records) == 1
    assert records[0]["kind"] == "B_COPY_TRADE_VARIANCE"
    assert round(records[0]["source_pnl"], 2) == -100.00
    assert round(records[0]["source_fill_pnl"], 2) == 100.00
    assert round(records[0]["mirror_pnl"], 2) == 100.00
    assert records[0]["positions"][0]["actionable"] is False
    assert records[0]["positions"][0]["variance"] is True


def test_clean_source_fill_sign_flip_against_mirror_remains_f():
    """Authoritative source fills win while mirror fills lose, so this remains actionable."""
    audit = load_post_market_audit_module()
    positions = [
        _position(8366, _utc(2026, 7, 9, 14, 0), _utc(2026, 7, 9, 14, 1), 100.0),
    ]
    source_fills = [
        _fill("Long", 62.000, _utc(2026, 7, 9, 14, 0, 0), account=SOURCE, classification="matched_order"),
        _fill("Short", 62.020, _utc(2026, 7, 9, 14, 1, 0), account=SOURCE, classification="matched_position_exit"),
    ]
    mirror_fills = [
        _fill("Long", 62.020, _utc(2026, 7, 9, 14, 0, 5)),
        _fill("Short", 62.000, _utc(2026, 7, 9, 14, 0, 55)),
    ]

    records = audit.build_copy_trade_parity_records(positions, mirror_fills, source_fills)

    assert len(records) == 1
    assert records[0]["kind"] == "F_COPY_TRADE_PNL_DIVERGENCE"
    assert round(records[0]["source_pnl"], 2) == 100.00
    assert round(records[0]["source_fill_pnl"], 2) == 100.00
    assert round(records[0]["mirror_pnl"], 2) == -100.00
    assert records[0]["positions"][0]["actionable"] is True


def test_copy_trade_parity_ignores_pnl_dust_within_tolerance():
    audit = load_post_market_audit_module()
    positions = [
        _position(8364, _utc(2026, 7, 9, 14, 0), _utc(2026, 7, 9, 14, 1), 100.49),
    ]
    mirror_fills = [
        _fill("Long", 62.000, _utc(2026, 7, 9, 14, 0, 5)),
        _fill("Short", 62.020, _utc(2026, 7, 9, 14, 0, 55)),
    ]

    records = audit.build_copy_trade_parity_records(positions, mirror_fills)

    assert records == []


def test_explicit_missing_source_diagnostics_are_actionable_but_legacy_omission_is_not():
    audit = load_post_market_audit_module()
    positions = [
        _position(8401, _utc(2026, 7, 9, 14, 0), _utc(2026, 7, 9, 14, 1), 100.0),
    ]
    mirror_fills = [
        _fill("Long", 62.000, _utc(2026, 7, 9, 14, 0, 5)),
        _fill("Short", 62.020, _utc(2026, 7, 9, 14, 0, 55)),
    ]

    assert audit.build_copy_trade_parity_records(positions, mirror_fills) == []
    records = audit.build_copy_trade_parity_records(positions, mirror_fills, [])

    assert len(records) == 1
    assert records[0]["kind"] == "F_COPY_TRADE_PNL_DIVERGENCE"
    assert records[0]["positions"][0]["source_missing_diagnostics"] is True
    assert records[0]["positions"][0]["source_fills"] == []


def test_invalid_source_fill_classification_is_reported_as_missing_diagnostics():
    audit = load_post_market_audit_module()
    positions = [
        _position(8402, _utc(2026, 7, 9, 14, 0), _utc(2026, 7, 9, 14, 1), 100.0),
    ]
    source_fills = [
        _fill("Long", 62.000, _utc(2026, 7, 9, 14, 0, 0), account=SOURCE, classification="manual"),
        _fill("Short", 62.020, _utc(2026, 7, 9, 14, 1, 0), account=SOURCE, classification="manual"),
    ]
    mirror_fills = [
        _fill("Long", 62.000, _utc(2026, 7, 9, 14, 0, 5)),
        _fill("Short", 62.020, _utc(2026, 7, 9, 14, 0, 55)),
    ]

    records = audit.build_copy_trade_parity_records(positions, mirror_fills, source_fills)

    assert len(records) == 1
    assert records[0]["kind"] == "F_COPY_TRADE_PNL_DIVERGENCE"
    assert records[0]["positions"][0]["source_missing_diagnostics"] is True


def test_unclosed_source_quantity_with_matched_mirror_is_coverage_note_not_cat_f():
    audit = load_post_market_audit_module()
    positions = [
        _position(8403, _utc(2026, 7, 9, 14, 0), _utc(2026, 7, 9, 14, 1), 100.0),
    ]
    source_fills = [
        _fill("Long", 62.000, _utc(2026, 7, 9, 14, 0, 0), account=SOURCE, classification="matched_order"),
    ]
    mirror_fills = [
        _fill("Long", 62.000, _utc(2026, 7, 9, 14, 0, 5)),
        _fill("Short", 62.020, _utc(2026, 7, 9, 14, 0, 55)),
    ]

    records = audit.build_copy_trade_parity_records(positions, mirror_fills, source_fills)

    assert len(records) == 1
    # #2101: the mirror roundtrip matches the source realized P&L ($100, diff
    # and gross_diff $0), so a source replay warning alone is a visible
    # coverage note — never Category F.
    assert records[0]["kind"] == "B_COPY_TRADE_VARIANCE"
    assert "[SOURCE REPLAY INCOMPLETE]" in records[0]["audit_coverage_note"]
    assert records[0]["positions"][0]["actionable"] is True
    assert records[0]["positions"][0]["source_missing_diagnostics"] is False
    assert records[0]["positions"][0]["source_warnings"] == ["unclosed mirror quantity 1 after replay"]


def test_entry_suspect_remains_actionable_even_when_pnl_matches():
    audit = load_post_market_audit_module()
    positions = [
        _position(8404, _utc(2026, 7, 9, 14, 0), _utc(2026, 7, 9, 14, 1), 100.0, entry_suspect=True),
    ]
    mirror_fills = [
        _fill("Long", 62.000, _utc(2026, 7, 9, 14, 0, 5)),
        _fill("Short", 62.020, _utc(2026, 7, 9, 14, 0, 55)),
    ]

    findings = audit.build_copy_trade_parity_findings(positions, mirror_fills)

    assert len(findings) == 1
    assert findings[0]["entry_suspect_count"] == 1
    assert findings[0]["positions"][0]["entry_suspect"] is True


def test_exact_matched_position_id_takes_precedence_over_nearby_source_fills():
    audit = load_post_market_audit_module()
    positions = [
        _position(8405, _utc(2026, 7, 9, 14, 0), _utc(2026, 7, 9, 14, 1), 100.0, entry_suspect=True),
    ]
    source_fills = [
        _fill("Long", 61.900, _utc(2026, 7, 9, 14, 0, 1), account=SOURCE, classification="matched_order"),
        _fill("Short", 62.100, _utc(2026, 7, 9, 14, 1, 1), account=SOURCE, classification="matched_position_exit"),
        _fill("Long", 62.000, _utc(2026, 7, 9, 13, 55, 0), account=SOURCE, classification="matched_order", matched_position_id=8405),
        _fill("Short", 62.020, _utc(2026, 7, 9, 14, 6, 0), account=SOURCE, classification="matched_position_exit", matched_position_id=8405),
    ]
    mirror_fills = [
        _fill("Long", 62.000, _utc(2026, 7, 9, 14, 0, 5)),
        _fill("Short", 62.020, _utc(2026, 7, 9, 14, 0, 55)),
    ]

    findings = audit.build_copy_trade_parity_findings(positions, mirror_fills, source_fills)

    assert len(findings) == 1
    source_prices = [fill["price"] for fill in findings[0]["positions"][0]["source_fills"]]
    assert source_prices == [62.000, 62.020]
    assert round(findings[0]["positions"][0]["source_fill_pnl"], 2) == 100.00


def test_exact_source_exit_supplements_missing_legacy_unlinked_entry_as_b_variance():
    """#970 production shape: position 7966 had only the exact linked Long exit;
    its Short entry was a nearby legacy source fill with no matched_position_id."""
    audit = load_post_market_audit_module()
    opened = _utc(2026, 7, 9, 14, 0)
    closed = _utc(2026, 7, 9, 14, 1)
    positions = [
        {**_position(7966, opened, closed, 200.0), "live_strategy_id": 364, "quantity": -2},
    ]
    source_fills = [
        _fill(
            "Short",
            62.100,
            _utc(2026, 7, 9, 14, 0, 1),
            account=SOURCE,
            classification="matched_order",
            quantity=2,
        ),
        _fill(
            "Long",
            62.080,
            _utc(2026, 7, 9, 14, 1, 0),
            account=SOURCE,
            classification="matched_position_exit",
            quantity=2,
            matched_position_id=7966,
        ),
    ]
    mirror_fills = [
        _fill("Short", 62.100, _utc(2026, 7, 9, 14, 0, 5), quantity=2),
        _fill("Long", 62.085, _utc(2026, 7, 9, 14, 0, 55), quantity=2),
    ]

    records = audit.build_copy_trade_parity_records(positions, mirror_fills, source_fills)

    assert audit.build_copy_trade_parity_findings(positions, mirror_fills, source_fills) == []
    assert len(records) == 1
    assert records[0]["kind"] == "B_COPY_TRADE_VARIANCE"
    assert records[0]["live_strategy_id"] == 364
    pos = records[0]["positions"][0]
    assert [fill["side"] for fill in pos["source_fills"]] == ["Short", "Long"]
    assert [fill.get("matched_position_id") for fill in pos["source_fills"]] == [None, 7966]
    assert round(pos["source_fill_pnl"], 2) == 200.00
    assert round(pos["mirror_pnl"], 2) == 150.00
    assert pos["source_warnings"] == []
    assert pos["warnings"] == []
    assert pos["source_missing_diagnostics"] is False
    assert pos["actionable"] is False
    assert pos["variance"] is True


def test_copy_trade_source_diagnostics_reusable_across_multiple_mirrors():
    """One source fill stream can diagnose each prop mirror independently."""
    audit = load_post_market_audit_module()
    mirror_2 = "BX-SECOND"
    positions = [
        _position(8004, _utc(2026, 7, 7, 14, 0), _utc(2026, 7, 7, 14, 1), 100.0),
        {**_position(8004, _utc(2026, 7, 7, 14, 0), _utc(2026, 7, 7, 14, 1), 100.0), "mirror_account": mirror_2},
    ]
    source_fills = [
        _fill("Long", 62.000, _utc(2026, 7, 7, 14, 0, 0), account=SOURCE, classification="matched_order"),
        _fill("Short", 62.020, _utc(2026, 7, 7, 14, 1, 0), account=SOURCE, classification="matched_position_exit"),
    ]
    mirror_fills = [
        _fill("Long", 62.000, _utc(2026, 7, 7, 14, 0, 5)),
        _fill("Short", 62.015, _utc(2026, 7, 7, 14, 0, 55)),
        _fill("Long", 62.000, _utc(2026, 7, 7, 14, 0, 6), account=mirror_2),
        _fill("Short", 62.010, _utc(2026, 7, 7, 14, 0, 56), account=mirror_2),
    ]

    records = audit.build_copy_trade_parity_records(positions, mirror_fills, source_fills)

    by_mirror = {f["mirror_account"]: f for f in records}
    assert set(by_mirror) == {MIRROR, mirror_2}
    assert {f["kind"] for f in records} == {"B_COPY_TRADE_VARIANCE"}
    assert round(by_mirror[MIRROR]["source_fill_pnl"], 2) == 100.00
    assert round(by_mirror[mirror_2]["source_fill_pnl"], 2) == 100.00
    assert round(by_mirror[mirror_2]["copy_slippage_pnl"], 2) == 50.00


def test_mirror_exit_recorded_before_source_close_is_not_a_phantom_divergence():
    """#964 (2026-07-08, sid=363/pos=7735) shape: the source's recorded closed_at
    trails the mirror's real exit fill by 201s (source-side reconciliation lag),
    landing just outside the 120s strict window. Before the fix this dropped the
    real exit fill entirely -> "unclosed mirror quantity" warning -> a fabricated
    $100 divergence. The economics are clean (mirror closed at the same price as
    the source), so once the extended-window fallback recovers the real exit fill
    there should be no finding at all."""
    audit = load_post_market_audit_module()
    opened = _utc(2026, 7, 8, 14, 48, 4)
    closed = _utc(2026, 7, 8, 15, 7, 42)
    positions = [
        {**_position(7735, opened, closed, 100.0), "quantity": 2},
    ]
    mirror_fills = [
        _fill("Long", 62.000, _utc(2026, 7, 8, 14, 48, 3), quantity=2),
        # 201s before `closed` -- outside the 120s strict window, inside the 300s fallback.
        _fill("Short", 62.010, _utc(2026, 7, 8, 15, 4, 21), quantity=2),
    ]

    assert audit.build_copy_trade_parity_findings(positions, mirror_fills) == []


def test_mirror_exit_extended_window_match_is_flagged_and_clears_the_unclosed_warning():
    """Same shape as above, but forced visible via entry_suspect so the recovered
    fill's diagnostics can be inspected directly: no unclosed-quantity warning,
    mirror_pnl matches source, and a fill_window_notes entry records the skew."""
    audit = load_post_market_audit_module()
    opened = _utc(2026, 7, 8, 14, 48, 4)
    closed = _utc(2026, 7, 8, 15, 7, 42)
    positions = [
        {**_position(7735, opened, closed, 100.0, entry_suspect=True), "quantity": 2},
    ]
    mirror_fills = [
        _fill("Long", 62.000, _utc(2026, 7, 8, 14, 48, 3), quantity=2),
        _fill("Short", 62.010, _utc(2026, 7, 8, 15, 4, 21), quantity=2),
    ]

    findings = audit.build_copy_trade_parity_findings(positions, mirror_fills)

    assert len(findings) == 1
    pos = findings[0]["positions"][0]
    assert round(pos["mirror_pnl"], 2) == 100.00
    assert pos["warnings"] == []
    assert len(pos["fill_window_notes"]) == 1
    assert "exit leg matched" in pos["fill_window_notes"][0]
    assert "201s" in pos["fill_window_notes"][0]


def test_mirror_exit_before_lagged_source_close_is_not_delayed_lifecycle():
    """A mirror exit can precede a lagged source close by more than 300s without
    becoming an actionable delayed-mirror lifecycle."""
    audit = load_post_market_audit_module()
    opened = _utc(2026, 7, 8, 14, 48, 4)
    closed = _utc(2026, 7, 8, 15, 7, 42)
    positions = [
        {**_position(7736, opened, closed, 100.0), "quantity": 2},
    ]
    mirror_fills = [
        _fill("Long", 62.000, _utc(2026, 7, 8, 14, 48, 3), quantity=2),
        # 522s before `closed` -- beyond even the 300s extended window.
        _fill("Short", 62.010, _utc(2026, 7, 8, 14, 59, 0), quantity=2),
    ]

    records = audit.build_copy_trade_parity_records(positions, mirror_fills)

    assert records == []


def test_actual_source_exit_proves_early_follower_exit_even_if_pnl_matches():
    """#2000: a real source execution an hour later refutes close-recording lag."""
    audit = load_post_market_audit_module()
    opened = _utc(2026, 9, 22, 17, 43, 39)
    source_exit = _utc(2026, 9, 22, 19, 34, 57)
    position = {
        **_position(20423, opened, _utc(2026, 9, 22, 19, 35, 36), 1000.0),
        "quantity": -2,
    }
    source_fills = [
        _fill("Short", 90.86, opened, account=SOURCE,
              classification="matched_position_backfill", quantity=2,
              matched_position_id=20423),
        _fill("Long", 90.76, source_exit, account=SOURCE,
              classification="matched_position", quantity=2,
              matched_position_id=20423),
    ]
    mirror_fills = [
        _fill("Short", 90.86, opened, quantity=2),
        _fill("Long", 90.76, _utc(2026, 9, 22, 18, 35, 39), quantity=2),
    ]

    records = audit.build_copy_trade_parity_records([position], mirror_fills, source_fills)

    assert len(records) == 1
    assert records[0]["kind"] == "F_COPY_TRADE_PNL_DIVERGENCE"
    observed = records[0]["positions"][0]
    assert observed["early_mirror_lifecycle"] is True
    assert observed["delayed_mirror_lifecycle"] is False
    assert observed["warnings"] == []
    assert any("confirmed follower early exit" in note for note in observed["fill_window_notes"])


def test_strategy_228_delayed_mirror_after_source_close_yields_1100_and_remains_f():
    audit = load_post_market_audit_module()
    opened = _utc(2026, 7, 8, 14, 48, 4)
    closed = _utc(2026, 7, 8, 15, 7, 42)
    positions = [
        {**_position(7736, opened, closed, 1100.0), "quantity": 1},
    ]
    mirror_fills = [
        _fill("Long", 60.50, _utc(2026, 7, 8, 14, 48, 5)),
        # 318s after source close: actual mirror lifecycle lag, not source reconciliation lag.
        _fill("Short", 60.72, _utc(2026, 7, 8, 15, 13, 0)),
    ]

    findings = audit.build_copy_trade_parity_findings(positions, mirror_fills)

    assert len(findings) == 1
    assert findings[0]["kind"] == "F_COPY_TRADE_PNL_DIVERGENCE"
    assert findings[0]["live_strategy_id"] == 228
    assert round(findings[0]["mirror_pnl"], 2) == 1100.00
    assert round(findings[0]["diff"], 2) == 0.00
    assert findings[0]["positions"][0]["warnings"] == []
    assert findings[0]["positions"][0]["delayed_mirror_lifecycle"] is True
    assert "after source close" in findings[0]["positions"][0]["fill_window_notes"][0]


def test_adjacent_position_entry_fill_is_not_stolen_as_prior_exit():
    audit = load_post_market_audit_module()
    positions = [
        _position(8501, _utc(2026, 7, 9, 14, 0), _utc(2026, 7, 9, 14, 1), 0.0),
        {**_position(8502, _utc(2026, 7, 9, 14, 2), _utc(2026, 7, 9, 14, 3), -100.0), "quantity": -1},
    ]
    mirror_fills = [
        _fill("Long", 62.000, _utc(2026, 7, 9, 14, 0, 5)),
        # This is position 8502's Short entry, not position 8501's missing Short exit.
        _fill("Short", 62.020, _utc(2026, 7, 9, 14, 2, 5)),
        _fill("Long", 62.040, _utc(2026, 7, 9, 14, 2, 55)),
    ]

    findings = audit.build_copy_trade_parity_findings(positions, mirror_fills)

    assert len(findings) == 1
    by_id = {p["position_id"]: p for p in findings[0]["positions"]}
    assert [fill["price"] for fill in by_id[8501]["fills"]] == [62.000]
    assert by_id[8501]["warnings"] == ["unclosed mirror quantity 1 after replay"]
    assert [fill["price"] for fill in by_id[8502]["fills"]] == [62.020, 62.040]


def test_adjacent_same_direction_position_exit_is_not_stolen_by_prior_unclosed_position():
    audit = load_post_market_audit_module()
    positions = [
        _position(8511, _utc(2026, 7, 9, 14, 0), _utc(2026, 7, 9, 14, 1), 0.0),
        _position(8512, _utc(2026, 7, 9, 14, 2), _utc(2026, 7, 9, 14, 3), -100.0),
    ]
    mirror_fills = [
        _fill("Long", 62.000, _utc(2026, 7, 9, 14, 0, 5)),
        _fill("Long", 62.100, _utc(2026, 7, 9, 14, 2, 5)),
        # This closes position 8512 and must not be allocated to 8511.
        _fill("Short", 62.080, _utc(2026, 7, 9, 14, 2, 55)),
    ]

    findings = audit.build_copy_trade_parity_findings(positions, mirror_fills)

    assert len(findings) == 1
    by_id = {p["position_id"]: p for p in findings[0]["positions"]}
    assert [fill["price"] for fill in by_id[8511]["fills"]] == [62.000]
    assert by_id[8511]["warnings"] == ["unclosed mirror quantity 1 after replay"]
    assert [fill["price"] for fill in by_id[8512]["fills"]] == [62.100, 62.080]
    assert by_id[8512]["warnings"] == []


def test_adjacent_same_direction_unlinked_source_exit_is_not_stolen_by_prior_unclosed_position():
    audit = load_post_market_audit_module()
    positions = [
        _position(8521, _utc(2026, 7, 9, 14, 0), _utc(2026, 7, 9, 14, 1), 0.0),
        _position(8522, _utc(2026, 7, 9, 14, 2), _utc(2026, 7, 9, 14, 3), -100.0),
    ]
    source_fills = [
        _fill("Long", 62.000, _utc(2026, 7, 9, 14, 0, 5), account=SOURCE, classification="matched_order"),
        _fill("Long", 62.100, _utc(2026, 7, 9, 14, 2, 5), account=SOURCE, classification="matched_order"),
        # This closes 8522 and must not be consumed by 8521's source fallback.
        _fill("Short", 62.080, _utc(2026, 7, 9, 14, 2, 55), account=SOURCE, classification="matched_position_exit"),
    ]
    mirror_fills = [
        _fill("Long", 62.000, _utc(2026, 7, 9, 14, 0, 6)),
        _fill("Short", 62.000, _utc(2026, 7, 9, 14, 0, 55)),
        _fill("Long", 62.100, _utc(2026, 7, 9, 14, 2, 6)),
        _fill("Short", 62.080, _utc(2026, 7, 9, 14, 2, 56)),
    ]

    records = audit.build_copy_trade_parity_records(positions, mirror_fills, source_fills)

    assert len(records) == 1
    # #2101: both mirrors match the source realized P&L, so 8521's source
    # replay gap is a coverage note rather than Category F.
    assert records[0]["kind"] == "B_COPY_TRADE_VARIANCE"
    assert "[SOURCE REPLAY INCOMPLETE]" in records[0]["audit_coverage_note"]
    by_id = {p["position_id"]: p for p in records[0]["positions"]}
    assert [fill["price"] for fill in by_id[8521]["source_fills"]] == [62.000]
    assert by_id[8521]["source_warnings"] == ["unclosed mirror quantity 1 after replay"]
    assert by_id[8521]["actionable"] is True
    assert [fill["price"] for fill in by_id[8522]["source_fills"]] == [62.100, 62.080]
    assert by_id[8522]["source_warnings"] == []


def test_adjacent_opposite_direction_mirror_boundary_uses_distinct_same_side_fills():
    audit = load_post_market_audit_module()
    positions = [
        _position(8531, _utc(2026, 7, 9, 14, 0), _utc(2026, 7, 9, 14, 1), 100.0, entry_suspect=True),
        {
            **_position(
                8532,
                _utc(2026, 7, 9, 14, 2),
                _utc(2026, 7, 9, 14, 3),
                100.0,
                entry_suspect=True,
            ),
            "quantity": -1,
        },
    ]
    mirror_fills = [
        _fill("Long", 62.000, _utc(2026, 7, 9, 14, 0, 5)),
        # 8531's Short exit, just before the 8532 entry boundary.
        _fill("Short", 62.020, _utc(2026, 7, 9, 14, 1, 55)),
        # 8532's Short entry. Same side as the prior exit, but distinct.
        _fill("Short", 62.030, _utc(2026, 7, 9, 14, 2, 5)),
        _fill("Long", 62.010, _utc(2026, 7, 9, 14, 2, 55)),
    ]

    findings = audit.build_copy_trade_parity_findings(positions, mirror_fills)

    assert len(findings) == 1
    by_id = {p["position_id"]: p for p in findings[0]["positions"]}
    assert [fill["price"] for fill in by_id[8531]["fills"]] == [62.000, 62.020]
    assert by_id[8531]["warnings"] == []
    assert [fill["price"] for fill in by_id[8532]["fills"]] == [62.030, 62.010]
    assert by_id[8532]["warnings"] == []


def test_shared_mirror_roundtrip_is_not_reused_across_strategy_ids():
    audit = load_post_market_audit_module()
    positions = [
        {**_position(8541, _utc(2026, 7, 9, 14, 0), _utc(2026, 7, 9, 14, 1), 102.0), "live_strategy_id": 901},
        {**_position(8542, _utc(2026, 7, 9, 14, 1, 5), _utc(2026, 7, 9, 14, 2), 100.0), "live_strategy_id": 902},
    ]
    mirror_fills = [
        _fill("Long", 62.000, _utc(2026, 7, 9, 14, 0, 5)),
        _fill("Short", 62.020, _utc(2026, 7, 9, 14, 0, 55)),
    ]

    records = audit.build_copy_trade_parity_records(positions, mirror_fills)

    by_sid = {record["live_strategy_id"]: record for record in records}
    assert set(by_sid) == {901, 902}
    complete_pos = by_sid[901]["positions"][0]
    missing_pos = by_sid[902]["positions"][0]
    assert by_sid[901]["kind"] == "B_COPY_TRADE_VARIANCE"
    assert [fill["price"] for fill in complete_pos["fills"]] == [62.000, 62.020]
    assert complete_pos["warnings"] == []
    assert complete_pos["actionable"] is False
    assert by_sid[902]["kind"] == "F_COPY_TRADE_PNL_DIVERGENCE"
    assert missing_pos["fills"] == []
    assert missing_pos["actionable"] is True


def test_shared_source_roundtrip_is_not_reused_across_strategy_ids():
    audit = load_post_market_audit_module()
    positions = [
        {**_position(8543, _utc(2026, 7, 9, 14, 0), _utc(2026, 7, 9, 14, 1), 100.0), "live_strategy_id": 903},
        {**_position(8544, _utc(2026, 7, 9, 14, 1, 30), _utc(2026, 7, 9, 14, 2, 30), 100.0), "live_strategy_id": 904},
    ]
    source_fills = [
        _fill("Long", 62.000, _utc(2026, 7, 9, 14, 0, 1), account=SOURCE, classification="matched_order"),
        _fill("Short", 62.020, _utc(2026, 7, 9, 14, 0, 59), account=SOURCE, classification="matched_position_exit"),
    ]
    mirror_fills = [
        _fill("Long", 62.000, _utc(2026, 7, 9, 14, 0, 5)),
        _fill("Short", 62.015, _utc(2026, 7, 9, 14, 0, 55)),
        _fill("Long", 62.100, _utc(2026, 7, 9, 14, 1, 35)),
        _fill("Short", 62.120, _utc(2026, 7, 9, 14, 2, 25)),
    ]

    records = audit.build_copy_trade_parity_records(positions, mirror_fills, source_fills)

    by_sid = {record["live_strategy_id"]: record for record in records}
    assert set(by_sid) == {903, 904}
    assert by_sid[903]["kind"] == "B_COPY_TRADE_VARIANCE"
    assert by_sid[904]["kind"] == "F_COPY_TRADE_PNL_DIVERGENCE"
    complete_pos = by_sid[903]["positions"][0]
    missing_pos = by_sid[904]["positions"][0]
    assert [fill["price"] for fill in complete_pos["source_fills"]] == [62.000, 62.020]
    assert complete_pos["source_warnings"] == []
    assert complete_pos["source_missing_diagnostics"] is False
    assert [fill["price"] for fill in missing_pos["fills"]] == [62.100, 62.120]
    assert missing_pos["source_fills"] == []
    assert missing_pos["source_missing_diagnostics"] is True
    assert missing_pos["actionable"] is True


def test_source_split_exit_with_matched_position_and_partial_fill_reconstructs_cleanly():
    audit = load_post_market_audit_module()
    positions = [
        {**_position(8551, _utc(2026, 7, 9, 14, 0), _utc(2026, 7, 9, 14, 1), 100.0), "quantity": 2},
    ]
    source_fills = [
        _fill(
            "Long",
            62.000,
            _utc(2026, 7, 9, 14, 0, 1),
            account=SOURCE,
            classification="matched_order",
            quantity=2,
            matched_position_id=8551,
        ),
        _fill(
            "Short",
            62.010,
            _utc(2026, 7, 9, 14, 0, 59),
            account=SOURCE,
            classification="matched_position_exit",
            quantity=1,
            matched_position_id=8551,
        ),
        _fill(
            "Short",
            62.010,
            _utc(2026, 7, 9, 14, 1),
            account=SOURCE,
            classification="partial_fill",
            quantity=1,
            matched_position_id=8551,
        ),
    ]
    mirror_fills = [
        _fill("Long", 62.000, _utc(2026, 7, 9, 14, 0, 5), quantity=2),
        _fill("Short", 62.009, _utc(2026, 7, 9, 14, 0, 55), quantity=2),
    ]

    records = audit.build_copy_trade_parity_records(positions, mirror_fills, source_fills)
    findings = audit.build_copy_trade_parity_findings(positions, mirror_fills, source_fills)

    assert findings == []
    assert len(records) == 1
    assert records[0]["kind"] == "B_COPY_TRADE_VARIANCE"
    pos = records[0]["positions"][0]
    assert [fill["classification"] for fill in pos["source_fills"]] == [
        "matched_order",
        "matched_position_exit",
        "partial_fill",
    ]
    assert round(pos["source_fill_pnl"], 2) == 100.00
    assert round(pos["mirror_pnl"], 2) == 90.00
    assert pos["source_warnings"] == []
    assert pos["warnings"] == []
    assert pos["actionable"] is False


def test_loader_sql_includes_linked_source_partial_fills():
    audit = load_post_market_audit_module()
    source = inspect.getsource(audit.load_copy_trade_parity_records)

    assert "classification = 'partial_fill'" in source
    assert "matched_position_id IS NOT NULL" in source


def test_loader_sql_includes_persisted_copied_order_rejections():
    audit = load_post_market_audit_module()
    source = inspect.getsource(audit.load_copy_trade_parity_records)

    assert "FROM nt_order_events" in source
    assert "LOWER(BTRIM(order_state)) IN ('reject', 'rejected')" in source
    assert "= 'copied'" in source


def test_loader_sql_requires_unpersisted_entry_order_and_loads_exact_execution_ids():
    audit = load_post_market_audit_module()
    source = inspect.getsource(audit.load_copy_trade_parity_records)

    assert "matched_position_id, order_id" in source
    assert "'copied', 'close copied'" in source
    assert "LOWER(BTRIM(order_type)) = 'market'" in source
    assert "ne.account = nt_order_events.account" in source
    assert "ne.order_id = nt_order_events.order_id" in source
    assert "OR NOT EXISTS" in source


def test_copied_filled_entry_and_linked_exit_without_entry_execution_degrade_telemetry(capsys):
    audit = load_post_market_audit_module()
    opened = _utc(2026, 9, 22, 14, 40, 18, 442403)
    closed = _utc(2026, 9, 22, 14, 41, 15, 400712)
    position = {
        **_position(20325, opened, closed, 20.0), "quantity": -1,
        "instrument_id": "GC.v.0", "contract_symbol": "GC", "avg_entry_price": 4360.6,
    }
    source_fills = [
        {**_fill("Short", 4360.6, _utc(2026, 9, 22, 14, 40, 18, 167544), account=SOURCE, classification="matched_position_backfill", matched_position_id=20325), "instrument": "GC DEC26"},
        {**_fill("Long", 4360.4, _utc(2026, 9, 22, 14, 40, 19, 556649), account=SOURCE, classification="matched_position", matched_position_id=20325), "instrument": "GC DEC26"},
    ]
    exit_fill = {
        **_fill("Long", 4360.6, _utc(2026, 9, 22, 14, 40, 19, 404000)),
        "instrument": "GC DEC26",
        "order_id": "658359850147",
    }
    copied_orders = [
        {
            "order_id": "658359850141", "account": MIRROR, "instrument": "GC DEC26",
            "order_name": " Copied", "order_type": "Market", "order_action": "Sell",
            "order_state": "Filled", "quantity": 1,
            "nt_time": _utc(2026, 9, 22, 14, 40, 17, 626000),
        },
        {
            "order_id": "658359850147", "account": MIRROR, "instrument": "GC DEC26",
            "order_name": "Close Copied", "order_type": "Market", "order_action": "BuyToCover",
            "order_state": "Filled", "quantity": 1, "nt_time": exit_fill["nt_time"],
        },
    ]

    records = audit.build_copy_trade_parity_records(
        [position], [exit_fill], source_fills, copied_filled_orders=copied_orders,
    )

    assert len(records) == 1
    record = records[0]
    assert record["kind"] == "G_DATA_QUALITY_DEGRADED"
    assert record["degraded_cause"] == "mirror_entry_execution_missing"
    pos_record = record["positions"][0]
    assert pos_record["unrecorded_filled_entry_order"]["order_id"] == "658359850141"
    assert pos_record["corroborating_exit_execution"]["order_id"] == "658359850147"
    assert pos_record["mirror_pnl"] == 0.0
    assert audit.build_copy_trade_parity_findings(
        [position], [exit_fill], source_fills, copied_filled_orders=copied_orders,
    ) == []
    audit.print_copy_trade_parity(records)
    output = capsys.readouterr().out
    assert "mirror_pnl=UNATTESTABLE" in output
    assert "entry execution missing; copied order Filled" in output
    assert "exit execution present id=658359850147" in output
    assert "pos=20325 source=$20.00 mirror=UNATTESTABLE" in output


def test_copied_filled_order_with_existing_execution_is_not_telemetry_amnesty():
    audit = load_post_market_audit_module()
    opened = _utc(2026, 9, 18, 14, 40, 18)
    closed = _utc(2026, 9, 18, 14, 40, 20)
    position = {**_position(1999, opened, closed, 50.0), "quantity": -1}
    source_fills = [
        _fill("Short", 62.0, opened, account=SOURCE, classification="matched_order"),
        _fill("Long", 62.01, closed, account=SOURCE, classification="matched_position_exit"),
    ]
    entry_order_id, exit_order_id = "entry-1999", "exit-1999"
    mirror_fills = [
        {**_fill("Short", 62.0, opened), "order_id": entry_order_id},
        {**_fill("Long", 62.02, closed), "order_id": exit_order_id},
    ]
    copied_orders = [
        {"order_id": entry_order_id, "account": MIRROR, "instrument": "SI JUL26",
         "order_name": "Copied", "order_action": "Sell", "order_state": "Filled",
         "quantity": 1, "nt_time": opened},
        {"order_id": exit_order_id, "account": MIRROR, "instrument": "SI JUL26",
         "order_name": "Close Copied", "order_action": "BuyToCover", "order_state": "Filled",
         "quantity": 1, "nt_time": closed},
    ]

    records = audit.build_copy_trade_parity_records(
        [position], mirror_fills, source_fills, copied_filled_orders=copied_orders,
    )

    assert records[0]["kind"] != "G_DATA_QUALITY_DEGRADED"
    assert records[0]["positions"][0]["unrecorded_filled_entry_order"] is None


def test_mirror_entry_with_different_order_id_remains_visible_as_orphaned_f():
    audit = load_post_market_audit_module()
    opened = _utc(2026, 9, 22, 14, 40, 18)
    closed = _utc(2026, 9, 22, 14, 41, 15)
    position = {**_position(20326, opened, closed, 20.0), "quantity": -1}
    source_fills = [
        _fill("Short", 62.0, opened, account=SOURCE, classification="matched_order"),
        _fill("Long", 62.01, closed, account=SOURCE, classification="matched_position_exit"),
    ]
    orders, exit_fill = _issue_1998_copied_evidence(opened, closed)
    entry_execution = {
        **_fill("Short", 62.0, orders[0]["nt_time"]), "order_id": "another-entry-order",
    }
    records = audit.build_copy_trade_parity_records(
        [position], [entry_execution], source_fills,
        copied_filled_orders=orders,
    )

    assert records[0]["kind"] == "F_COPY_TRADE_PNL_DIVERGENCE"
    pos = records[0]["positions"][0]
    assert pos["unrecorded_filled_entry_order"] is None
    assert pos["warnings"] == ["unclosed mirror quantity 1 after replay"]
    assert pos["fills"] == [entry_execution]


def test_exit_corroboration_must_match_source_exit_time_and_price():
    audit = load_post_market_audit_module()
    opened = _utc(2026, 9, 22, 14, 40, 18)
    closed = _utc(2026, 9, 22, 14, 40, 20)
    position = {**_position(20327, opened, closed, 20.0), "quantity": -1}
    source_fills = [
        _fill("Short", 62.0, opened, account=SOURCE, classification="matched_order"),
        _fill("Long", 62.01, closed, account=SOURCE, classification="matched_position_exit"),
    ]
    orders, exit_fill = _issue_1998_copied_evidence(opened, closed)

    late_orders = [dict(order) for order in orders]
    late_fill = dict(exit_fill)
    late_time = closed.replace(second=50)
    late_orders[1]["nt_time"] = late_time
    late_fill["nt_time"] = late_time
    late = audit.build_copy_trade_parity_records(
        [position], [late_fill], source_fills, copied_filled_orders=late_orders,
    )
    assert late[0]["kind"] == "F_COPY_TRADE_PNL_DIVERGENCE"

    expensive_fill = {**exit_fill, "price": 62.20}
    expensive = audit.build_copy_trade_parity_records(
        [position], [expensive_fill], source_fills, copied_filled_orders=orders,
    )
    assert expensive[0]["kind"] == "F_COPY_TRADE_PNL_DIVERGENCE"

    empty_id_orders = [dict(order) for order in orders]
    empty_id_fill = {**exit_fill, "order_id": ""}
    empty_id_orders[1]["order_id"] = ""
    empty_id = audit.build_copy_trade_parity_records(
        [position], [empty_id_fill], source_fills, copied_filled_orders=empty_id_orders,
    )
    assert empty_id[0]["kind"] == "F_COPY_TRADE_PNL_DIVERGENCE"

    empty_entry_id_orders = [dict(order) for order in orders]
    empty_entry_id_orders[0]["order_id"] = ""
    empty_entry_id = audit.build_copy_trade_parity_records(
        [position], [exit_fill], source_fills, copied_filled_orders=empty_entry_id_orders,
    )
    assert empty_entry_id[0]["kind"] == "F_COPY_TRADE_PNL_DIVERGENCE"


def test_exit_corroboration_cannot_cross_next_source_entry_anchor():
    audit = load_post_market_audit_module()
    opened1 = _utc(2026, 9, 22, 14, 40, 18)
    closed1 = _utc(2026, 9, 22, 14, 40, 20)
    opened2 = _utc(2026, 9, 22, 14, 40, 21)
    closed2 = _utc(2026, 9, 22, 14, 40, 24)
    positions = [
        {**_position(20329, opened1, closed1, 20.0), "quantity": -1},
        {**_position(20329, opened2, closed2, 20.0), "quantity": -1},
    ]
    orders, first_exit = _issue_1998_copied_evidence(opened1, closed1)
    late_time = _utc(2026, 9, 22, 14, 40, 22)
    first_exit["nt_time"] = late_time
    orders[1]["nt_time"] = late_time
    orders[1]["order_id"] = first_exit["order_id"]
    source_fills = [
        _fill("Short", 62.0, opened1, account=SOURCE, classification="matched_order"),
        _fill("Long", 62.01, closed1, account=SOURCE, classification="matched_position_exit"),
        _fill("Short", 62.0, opened2, account=SOURCE, classification="matched_order"),
        _fill("Long", 62.01, closed2, account=SOURCE, classification="matched_position_exit"),
    ]
    second_pair = [
        _fill("Short", 62.0, opened2.replace(second=23)),
        _fill("Long", 62.01, closed2),
    ]

    records = audit.build_copy_trade_parity_records(
        positions, [first_exit, *second_pair], source_fills, copied_filled_orders=orders,
    )

    assert records[0]["kind"] == "F_COPY_TRADE_PNL_DIVERGENCE"
    assert all(p["unrecorded_filled_entry_order"] is None for p in records[0]["positions"])


def _issue_1998_copied_evidence(opened, closed, order_suffix="1", *, contract="SI JUL26"):
    entry_id, exit_id = f"entry-{order_suffix}", f"exit-{order_suffix}"
    entry_time = opened.replace(microsecond=626000)
    exit_time = closed.replace(microsecond=404000)
    orders = [
        {"order_id": entry_id, "account": MIRROR, "instrument": contract,
         "order_name": "Copied", "order_type": "Market", "order_action": "Sell",
         "order_state": "Filled", "quantity": 1, "nt_time": entry_time},
        {"order_id": exit_id, "account": MIRROR, "instrument": contract,
         "order_name": "Close Copied", "order_type": "Market", "order_action": "BuyToCover",
         "order_state": "Filled", "quantity": 1, "nt_time": exit_time},
    ]
    exit_fill = {**_fill("Long", 62.02, exit_time), "instrument": contract, "order_id": exit_id}
    return orders, exit_fill


def test_telemetry_gap_does_not_downgrade_a_separate_missing_copy_position():
    audit = load_post_market_audit_module()
    opened1 = _utc(2026, 9, 22, 14, 40, 18)
    closed1 = _utc(2026, 9, 22, 14, 40, 20)
    opened2 = _utc(2026, 9, 22, 15, 0)
    closed2 = _utc(2026, 9, 22, 15, 1)
    first = {**_position(2001, opened1, closed1, 50.0), "quantity": -1}
    second = {**_position(2002, opened2, closed2, 75.0), "quantity": -1}
    first_orders, exit_fill = _issue_1998_copied_evidence(opened1, closed1)
    source_fills = [
        _fill("Short", 62.0, opened1, account=SOURCE, classification="matched_order"),
        _fill("Long", 62.01, closed1, account=SOURCE, classification="matched_position_exit"),
        _fill("Short", 62.0, opened2, account=SOURCE, classification="matched_order"),
        _fill("Long", 62.01, closed2, account=SOURCE, classification="matched_position_exit"),
    ]

    records = audit.build_copy_trade_parity_records(
        [first, second], [exit_fill], source_fills, copied_filled_orders=first_orders,
    )

    assert len(records) == 1
    assert records[0]["kind"] == "F_COPY_TRADE_PNL_DIVERGENCE"
    assert records[0]["unmirrored_position_ids"] == [2002]


def test_telemetry_gap_keeps_complete_sibling_variance_visible(capsys):
    audit = load_post_market_audit_module()
    opened1 = _utc(2026, 9, 22, 14, 40, 18)
    closed1 = _utc(2026, 9, 22, 14, 40, 20)
    opened2 = _utc(2026, 9, 22, 15, 0)
    closed2 = _utc(2026, 9, 22, 15, 1)
    first = {**_position(20328, opened1, closed1, 50.0), "quantity": -1}
    second = {**_position(20329, opened2, closed2, 50.0), "quantity": -1}
    orders, missing_entry_exit = _issue_1998_copied_evidence(opened1, closed1)
    source_fills = [
        _fill("Short", 62.0, opened1, account=SOURCE, classification="matched_order"),
        _fill("Long", 62.01, closed1, account=SOURCE, classification="matched_position_exit"),
        _fill("Short", 62.0, opened2, account=SOURCE, classification="matched_order"),
        _fill("Long", 62.01, closed2, account=SOURCE, classification="matched_position_exit"),
    ]
    complete_sibling_fills = [
        _fill("Short", 62.0, opened2),
        _fill("Long", 62.028, closed2),
    ]

    records = audit.build_copy_trade_parity_records(
        [first, second], [missing_entry_exit, *complete_sibling_fills],
        source_fills, copied_filled_orders=orders,
    )
    telemetry_record = next(record for record in records if record["kind"] == "G_DATA_QUALITY_DEGRADED")
    variance_record = next(record for record in records if record["kind"] == "B_COPY_TRADE_VARIANCE")
    assert telemetry_record["verified_complete_position_count"] == 1
    assert telemetry_record["positions"][0]["position_id"] == first["position_id"]
    assert len(variance_record["positions"]) == 1
    assert variance_record["positions"][0]["position_id"] == second["position_id"]
    assert round(variance_record["source_pnl"], 2) == -50.0
    assert round(variance_record["source_fill_pnl"], 2) == -50.0
    assert round(variance_record["mirror_pnl"], 2) == -140.0
    assert round(variance_record["diff"], 2) == 90.0
    assert round(variance_record["gross_diff"], 2) == 90.0
    assert round(variance_record["positions"][0]["source_pnl"], 2) == -50.0
    assert round(variance_record["positions"][0]["mirror_pnl"], 2) == -140.0
    assert round(variance_record["positions"][0]["diff"], 2) == 90.0
    assert round(variance_record["source_vs_mirror_slippage"], 2) == 90.0
    assert round(variance_record["copy_slippage_pnl"], 2) == 90.0
    assert abs(variance_record["diff"]) > audit.COPY_TRADE_PNL_TOLERANCE_DOLLARS

    audit.print_copy_trade_parity(records)
    out = capsys.readouterr().out
    assert "[G_DATA_QUALITY_DEGRADED]" in out
    assert "[B_COPY_TRADE_VARIANCE]" in out
    assert "complete_positions=1" in out
    assert "verified_gross_diff=$" in out


def test_overlapping_positions_make_filled_order_corroboration_ambiguous():
    audit = load_post_market_audit_module()
    opened = _utc(2026, 9, 22, 14, 40, 18)
    closed = _utc(2026, 9, 22, 14, 40, 20)
    next_open = _utc(2026, 9, 22, 14, 40, 23)
    next_close = _utc(2026, 9, 22, 14, 40, 24)
    positions = [
        {**_position(2011, opened, closed, 50.0), "quantity": -1},
        {**_position(2012, next_open, next_close, 50.0), "quantity": -1},
    ]
    orders, exit_fill = _issue_1998_copied_evidence(opened, closed)
    source_fills = [
        _fill("Short", 62.0, opened.replace(second=17), account=SOURCE, classification="matched_position", matched_position_id=2011),
        _fill("Long", 62.01, closed, account=SOURCE, classification="matched_position", matched_position_id=2011),
        _fill("Short", 62.0, next_open, account=SOURCE, classification="matched_position", matched_position_id=2012),
        _fill("Long", 62.01, next_close, account=SOURCE, classification="matched_position", matched_position_id=2012),
    ]

    records = audit.build_copy_trade_parity_records(
        positions, [exit_fill], source_fills, copied_filled_orders=orders,
    )

    assert len(records) == 1
    assert records[0]["kind"] == "F_COPY_TRADE_PNL_DIVERGENCE"
    assert all(p["unrecorded_filled_entry_order"] is None for p in records[0]["positions"])


def test_rejection_and_wrong_contract_do_not_receive_telemetry_amnesty():
    audit = load_post_market_audit_module()
    opened = _utc(2026, 9, 22, 14, 40, 18)
    closed = _utc(2026, 9, 22, 14, 40, 20)
    position = {**_position(2021, opened, closed, 50.0), "quantity": -1}
    source_fills = [
        _fill("Short", 62.0, opened, account=SOURCE, classification="matched_order"),
        _fill("Long", 62.01, closed, account=SOURCE, classification="matched_position_exit"),
    ]
    wrong_contract_orders, exit_fill = _issue_1998_copied_evidence(
        opened, closed, contract="SI DEC26",
    )
    wrong_contract = audit.build_copy_trade_parity_records(
        [position], [exit_fill], source_fills, copied_filled_orders=wrong_contract_orders,
    )
    assert wrong_contract[0]["kind"] == "F_COPY_TRADE_PNL_DIVERGENCE"

    orders, exit_fill = _issue_1998_copied_evidence(opened, closed)
    rejection = _mirror_rejection(orders[0]["nt_time"], order_action="Sell")
    with_rejection = audit.build_copy_trade_parity_records(
        [position], [exit_fill], source_fills, [rejection], copied_filled_orders=orders,
    )
    assert with_rejection[0]["kind"] == "F_COPY_TRADE_PNL_DIVERGENCE"


def test_entry_corroboration_requires_matching_side_quantity_and_bounded_time():
    audit = load_post_market_audit_module()
    opened = _utc(2026, 9, 22, 14, 40, 18)
    closed = _utc(2026, 9, 22, 14, 40, 20)
    position = {**_position(2022, opened, closed, 50.0), "quantity": -1}
    source_fills = [
        _fill("Short", 62.0, opened, account=SOURCE, classification="matched_order"),
        _fill("Long", 62.01, closed, account=SOURCE, classification="matched_position_exit"),
    ]
    for field, value in (
        ("order_action", "Buy"),
        ("quantity", 2),
        ("nt_time", _utc(2026, 9, 22, 14, 45)),
    ):
        orders, exit_fill = _issue_1998_copied_evidence(opened, closed)
        orders[0][field] = value
        records = audit.build_copy_trade_parity_records(
            [position], [exit_fill], source_fills, copied_filled_orders=orders,
        )
        assert records[0]["kind"] == "F_COPY_TRADE_PNL_DIVERGENCE", field


def test_mirror_entry_tie_break_is_deterministic_when_fills_are_equally_close():
    audit = load_post_market_audit_module()
    positions = [
        _position(8503, _utc(2026, 7, 9, 14, 0), _utc(2026, 7, 9, 14, 1), 100.0, entry_suspect=True),
    ]
    mirror_fills = [
        _fill("Long", 62.010, _utc(2026, 7, 9, 14, 0, 5)),
        _fill("Long", 62.000, _utc(2026, 7, 9, 13, 59, 55)),
        _fill("Short", 62.020, _utc(2026, 7, 9, 14, 0, 55)),
    ]

    findings = audit.build_copy_trade_parity_findings(positions, mirror_fills)

    assert len(findings) == 1
    assert [fill["price"] for fill in findings[0]["positions"][0]["fills"]] == [62.000, 62.020]


def test_partial_extended_match_does_not_overclaim_not_a_real_divergence():
    """The extended window can find MORE quantity than the strict pass without
    finding ENOUGH to close the leg. That must not emit the "not a real
    economic divergence" note (which would contradict the genuine unclosed
    warning sitting right next to it) -- it should be labeled as still short
    and genuinely divergent."""
    audit = load_post_market_audit_module()
    opened = _utc(2026, 7, 8, 14, 48, 4)
    closed = _utc(2026, 7, 8, 15, 7, 42)
    positions = [
        {**_position(7737, opened, closed, 100.0), "quantity": 3},
    ]
    mirror_fills = [
        _fill("Long", 62.000, _utc(2026, 7, 8, 14, 48, 3), quantity=3),
        # In the strict 120s window (delta 42s).
        _fill("Short", 62.010, _utc(2026, 7, 8, 15, 7, 0), quantity=1),
        # Only reachable via the 300s extended window (delta 201s) -- still
        # leaves the leg 1 short of the needed quantity 3.
        _fill("Short", 62.010, _utc(2026, 7, 8, 15, 4, 21), quantity=1),
    ]

    findings = audit.build_copy_trade_parity_findings(positions, mirror_fills)

    assert len(findings) == 1
    pos = findings[0]["positions"][0]
    assert pos["warnings"] == ["unclosed mirror quantity 1 after replay"]
    assert len(pos["fill_window_notes"]) == 1
    note = pos["fill_window_notes"][0]
    assert "partially recovered" in note
    assert "still short" in note
    assert "not a real" not in note


def test_entry_leg_beyond_strict_window_matches_via_extended_fallback():
    """The fallback is symmetric -- it must also recover an ENTRY fill that
    lands outside the strict window relative to opened_at, not just exit
    fills relative to closed_at."""
    audit = load_post_market_audit_module()
    opened = _utc(2026, 7, 8, 14, 48, 4)
    closed = _utc(2026, 7, 8, 15, 7, 42)
    positions = [
        {**_position(7738, opened, closed, 100.0, entry_suspect=True), "quantity": 2},
    ]
    mirror_fills = [
        # 200s before `opened` -- outside the 120s strict window, inside the
        # 300s fallback. No other Long fill exists, so the strict pass finds 0.
        _fill("Long", 62.000, _utc(2026, 7, 8, 14, 44, 44), quantity=2),
        _fill("Short", 62.010, _utc(2026, 7, 8, 15, 7, 40), quantity=2),
    ]

    findings = audit.build_copy_trade_parity_findings(positions, mirror_fills)

    assert len(findings) == 1
    pos = findings[0]["positions"][0]
    assert round(pos["mirror_pnl"], 2) == 100.00
    assert pos["warnings"] == []
    assert len(pos["fill_window_notes"]) == 1
    assert "entry leg matched" in pos["fill_window_notes"][0]
    assert "200s" in pos["fill_window_notes"][0]


def test_source_diagnostics_leg_also_uses_extended_window_fallback():
    """The fallback applies to BOTH call sites of _position_fills -- the mirror
    leg and the source-diagnostics leg used for source_fill_pnl/copy_slippage_pnl.
    Here the MIRROR fills close cleanly inside the strict window; only the
    SOURCE's own exit fill lands outside it (mirroring the real #964 shape,
    where source-side reconciliation lagged the true fill time)."""
    audit = load_post_market_audit_module()
    opened = _utc(2026, 7, 8, 14, 48, 4)
    closed = _utc(2026, 7, 8, 15, 7, 42)
    positions = [
        _position(7739, opened, closed, 100.0),
    ]
    source_fills = [
        _fill("Long", 62.000, _utc(2026, 7, 8, 14, 48, 5), account=SOURCE, classification="matched_order"),
        # 201s before `closed` -- outside the strict window for the source leg too.
        _fill("Short", 62.020, _utc(2026, 7, 8, 15, 4, 21), account=SOURCE, classification="matched_position"),
    ]
    mirror_fills = [
        _fill("Long", 62.000, _utc(2026, 7, 8, 14, 48, 5)),
        _fill("Short", 62.015, _utc(2026, 7, 8, 15, 7, 40)),
    ]

    records = audit.build_copy_trade_parity_records(positions, mirror_fills, source_fills)

    assert len(records) == 1
    assert records[0]["kind"] == "B_COPY_TRADE_VARIANCE"
    pos = records[0]["positions"][0]
    assert round(pos["mirror_pnl"], 2) == 75.00
    assert round(pos["source_fill_pnl"], 2) == 100.00
    assert pos["source_warnings"] == []
    assert pos["warnings"] == []
    assert len(pos["fill_window_notes"]) == 1
    assert "exit leg matched" in pos["fill_window_notes"][0]
    assert "201s" in pos["fill_window_notes"][0]


def test_print_copy_trade_parity_includes_source_warnings_and_missing_diagnostics(capsys):
    audit = load_post_market_audit_module()
    audit.print_copy_trade_parity([
        {
            "kind": "F_COPY_TRADE_PNL_DIVERGENCE",
            "live_strategy_id": 228,
            "source_account": SOURCE,
            "mirror_account": MIRROR,
            "instrument": "SI",
            "source_pnl": 100.0,
            "source_fill_pnl": 0.0,
            "mirror_pnl": 100.0,
            "copy_slippage_pnl": -100.0,
            "diff": 0.0,
            "entry_suspect_count": 0,
            "positions": [
                {
                    "position_id": 8601,
                    "source_pnl": 100.0,
                    "source_fill_pnl": 0.0,
                    "mirror_pnl": 100.0,
                    "copy_slippage_pnl": -100.0,
                    "entry_suspect": False,
                    "fills": [],
                    "warnings": [],
                    "source_warnings": ["unclosed mirror quantity 1 after replay"],
                    "source_missing_diagnostics": True,
                    "fill_window_notes": [],
                }
            ],
        }
    ])

    out = capsys.readouterr().out
    assert "source_warnings=unclosed mirror quantity 1 after replay" in out
    assert "source_missing_diagnostics=true" in out


def test_load_copy_trade_parity_findings_filters_mocked_records_to_actionable_f_only(monkeypatch):
    audit = load_post_market_audit_module()

    def fake_records(db, target_date):
        return [
            {"kind": "B_COPY_TRADE_VARIANCE", "live_strategy_id": 193},
            {"kind": "F_COPY_TRADE_PNL_DIVERGENCE", "live_strategy_id": 228},
            {"kind": "F_BUG_EXTRA_TRADES", "live_strategy_id": 999},
            {"kind": "F_COPY_TRADE_PNL_DIVERGENCE", "live_strategy_id": 278},
        ]

    monkeypatch.setattr(audit, "load_copy_trade_parity_records", fake_records)

    findings = audit.load_copy_trade_parity_findings(object(), date(2026, 7, 9))

    assert [f["live_strategy_id"] for f in findings] == [228, 278]
    assert {f["kind"] for f in findings} == {"F_COPY_TRADE_PNL_DIVERGENCE"}


def test_fully_dark_mirror_downgrades_clean_parity_gap_to_visible_data_degraded():
    audit = load_post_market_audit_module()
    position = _position(8801, _utc(2026, 7, 10, 14, 0), _utc(2026, 7, 10, 14, 1), 100.0)
    source_fills = [
        _fill("Long", 62.000, _utc(2026, 7, 10, 14, 0), account=SOURCE, classification="matched_order"),
        _fill("Short", 62.020, _utc(2026, 7, 10, 14, 1), account=SOURCE, classification="matched_position_exit"),
    ]

    records = audit.build_copy_trade_parity_records([position], [], source_fills)

    assert len(records) == 1
    assert records[0]["kind"] == "G_DATA_QUALITY_DEGRADED"
    assert "[MIRROR TELEMETRY ABSENT]" in records[0]["degraded_reason"]
    assert MIRROR in records[0]["degraded_reason"]


def test_fully_dark_mirror_with_persisted_entry_rejection_is_actionable():
    audit = load_post_market_audit_module()
    position = _position(8807, _utc(2026, 7, 10, 14, 0), _utc(2026, 7, 10, 14, 1), 100.0)
    source_fills = [
        _fill("Long", 62.000, _utc(2026, 7, 10, 14, 0), account=SOURCE, classification="matched_order"),
        _fill("Short", 62.020, _utc(2026, 7, 10, 14, 1), account=SOURCE, classification="matched_position_exit"),
    ]
    rejection = _mirror_rejection(_utc(2026, 7, 10, 14, 0, 1))

    records = audit.build_copy_trade_parity_records(
        [position], [], source_fills, [rejection]
    )

    assert len(records) == 1
    assert records[0]["kind"] == "F_COPY_TRADE_PNL_DIVERGENCE"
    assert records[0]["mirror_rejection_count"] == 1
    assert records[0]["positions"][0]["confirmed_mirror_rejection"] is True
    assert records[0]["positions"][0]["mirror_rejections"] == [rejection]
    assert "degraded_reason" not in records[0]


def test_protective_leg_rejection_does_not_explain_missing_entry_fill():
    audit = load_post_market_audit_module()
    position = _position(8808, _utc(2026, 7, 10, 14, 0), _utc(2026, 7, 10, 14, 1), 100.0)
    source_fills = [
        _fill("Long", 62.000, _utc(2026, 7, 10, 14, 0), account=SOURCE, classification="matched_order"),
        _fill("Short", 62.020, _utc(2026, 7, 10, 14, 1), account=SOURCE, classification="matched_position_exit"),
    ]
    protective_rejection = _mirror_rejection(
        _utc(2026, 7, 10, 14, 0, 1), order_type="StopMarket", order_action="Sell"
    )

    records = audit.build_copy_trade_parity_records(
        [position], [], source_fills, [protective_rejection]
    )

    assert len(records) == 1
    assert records[0]["kind"] == "G_DATA_QUALITY_DEGRADED"
    assert records[0]["mirror_rejection_count"] == 0


def test_stale_entry_rejection_does_not_explain_later_dark_session():
    audit = load_post_market_audit_module()
    position = _position(8809, _utc(2026, 7, 10, 14, 0), _utc(2026, 7, 10, 14, 1), 100.0)
    source_fills = [
        _fill("Long", 62.000, _utc(2026, 7, 10, 14, 0), account=SOURCE, classification="matched_order"),
        _fill("Short", 62.020, _utc(2026, 7, 10, 14, 1), account=SOURCE, classification="matched_position_exit"),
    ]
    stale_rejection = _mirror_rejection(_utc(2026, 7, 10, 13, 54, 59))

    records = audit.build_copy_trade_parity_records(
        [position], [], source_fills, [stale_rejection]
    )

    assert len(records) == 1
    assert records[0]["kind"] == "G_DATA_QUALITY_DEGRADED"
    assert records[0]["mirror_rejection_count"] == 0


def test_wrong_side_entry_rejection_does_not_explain_dark_mirror():
    audit = load_post_market_audit_module()
    position = _position(8814, _utc(2026, 7, 10, 14, 0), _utc(2026, 7, 10, 14, 1), 100.0)
    source_fills = [
        _fill("Long", 62.000, _utc(2026, 7, 10, 14, 0), account=SOURCE, classification="matched_order"),
        _fill("Short", 62.020, _utc(2026, 7, 10, 14, 1), account=SOURCE, classification="matched_position_exit"),
    ]

    records = audit.build_copy_trade_parity_records(
        [position], [], source_fills,
        [_mirror_rejection(_utc(2026, 7, 10, 14, 0, 1), order_action="Sell")],
    )

    assert len(records) == 1
    assert records[0]["kind"] == "G_DATA_QUALITY_DEGRADED"
    assert records[0]["mirror_rejection_count"] == 0


def test_entry_rejection_does_not_turn_complete_mirror_fills_into_finding():
    audit = load_post_market_audit_module()
    position = _position(8810, _utc(2026, 7, 10, 14, 0), _utc(2026, 7, 10, 14, 1), 100.0)
    source_fills = [
        _fill("Long", 62.000, _utc(2026, 7, 10, 14, 0), account=SOURCE, classification="matched_order"),
        _fill("Short", 62.020, _utc(2026, 7, 10, 14, 1), account=SOURCE, classification="matched_position_exit"),
    ]
    mirror_fills = [
        _fill("Long", 62.000, _utc(2026, 7, 10, 14, 0, 1)),
        _fill("Short", 62.020, _utc(2026, 7, 10, 14, 1, 1)),
    ]

    records = audit.build_copy_trade_parity_records(
        [position], mirror_fills, source_fills,
        [_mirror_rejection(_utc(2026, 7, 10, 14, 0, 2))],
    )

    assert records == []


def test_entry_rejection_is_consumed_once_across_adjacent_positions():
    audit = load_post_market_audit_module()
    positions = [
        _position(8811, _utc(2026, 7, 10, 14, 0), _utc(2026, 7, 10, 14, 0, 20), -50.0),
        _position(8812, _utc(2026, 7, 10, 14, 0, 30), _utc(2026, 7, 10, 14, 1), -50.0),
    ]
    source_fills = [
        _fill("Long", 62.000, _utc(2026, 7, 10, 14, 0), account=SOURCE, classification="matched_order", matched_position_id=8811),
        _fill("Short", 61.990, _utc(2026, 7, 10, 14, 0, 20), account=SOURCE, classification="matched_position_exit", matched_position_id=8811),
        _fill("Long", 62.000, _utc(2026, 7, 10, 14, 0, 30), account=SOURCE, classification="matched_order", matched_position_id=8812),
        _fill("Short", 61.990, _utc(2026, 7, 10, 14, 1), account=SOURCE, classification="matched_position_exit", matched_position_id=8812),
    ]

    records = audit.build_copy_trade_parity_records(
        positions, [], source_fills,
        [_mirror_rejection(_utc(2026, 7, 10, 14, 0, 1))],
    )

    assert len(records) == 1
    assert records[0]["mirror_rejection_count"] == 1
    assert [p["confirmed_mirror_rejection"] for p in records[0]["positions"]] == [True, False]


def test_zero_quantity_rejections_are_still_consumed_one_per_position():
    audit = load_post_market_audit_module()
    positions = [
        _position(8815, _utc(2026, 7, 10, 14, 0), _utc(2026, 7, 10, 14, 0, 20), -50.0),
        _position(8816, _utc(2026, 7, 10, 14, 0, 30), _utc(2026, 7, 10, 14, 1), -50.0),
    ]
    source_fills = [
        _fill("Long", 62.000, _utc(2026, 7, 10, 14, 0), account=SOURCE, classification="matched_order", matched_position_id=8815),
        _fill("Short", 61.990, _utc(2026, 7, 10, 14, 0, 20), account=SOURCE, classification="matched_position_exit", matched_position_id=8815),
        _fill("Long", 62.000, _utc(2026, 7, 10, 14, 0, 30), account=SOURCE, classification="matched_order", matched_position_id=8816),
        _fill("Short", 61.990, _utc(2026, 7, 10, 14, 1), account=SOURCE, classification="matched_position_exit", matched_position_id=8816),
    ]
    rejections = [
        {**_mirror_rejection(_utc(2026, 7, 10, 14, 0, 1), quantity=0), "order_id": "reject-1"},
        {**_mirror_rejection(_utc(2026, 7, 10, 14, 0, 31), quantity=0), "order_id": "reject-2"},
    ]

    records = audit.build_copy_trade_parity_records(positions, [], source_fills, rejections)

    assert len(records) == 1
    assert records[0]["mirror_rejection_count"] == 2
    assert [p["mirror_rejections"][0]["order_id"] for p in records[0]["positions"]] == [
        "reject-1", "reject-2",
    ]


def test_noncanonical_copied_substring_does_not_count_as_entry_rejection():
    audit = load_post_market_audit_module()
    position = _position(8817, _utc(2026, 7, 10, 14, 0), _utc(2026, 7, 10, 14, 1), 100.0)
    source_fills = [
        _fill("Long", 62.000, _utc(2026, 7, 10, 14, 0), account=SOURCE, classification="matched_order"),
        _fill("Short", 62.020, _utc(2026, 7, 10, 14, 1), account=SOURCE, classification="matched_position_exit"),
    ]

    records = audit.build_copy_trade_parity_records(
        [position], [], source_fills,
        [_mirror_rejection(_utc(2026, 7, 10, 14, 0, 1), order_name="NotCopied")],
    )

    assert len(records) == 1
    assert records[0]["kind"] == "G_DATA_QUALITY_DEGRADED"
    assert records[0]["mirror_rejection_count"] == 0


def test_terminal_mirror_account_remains_data_quality_even_with_rejection():
    audit = load_post_market_audit_module()
    position = {
        **_position(8813, _utc(2026, 7, 10, 14, 0), _utc(2026, 7, 10, 14, 1), -50.0),
        "mirror_account_status": "closed",
        "mirror_account_blown_date": date(2026, 7, 10),
    }
    source_fills = [
        _fill("Long", 62.000, _utc(2026, 7, 10, 14, 0), account=SOURCE, classification="matched_order"),
        _fill("Short", 61.990, _utc(2026, 7, 10, 14, 1), account=SOURCE, classification="matched_position_exit"),
    ]

    records = audit.build_copy_trade_parity_records(
        [position], [], source_fills,
        [_mirror_rejection(_utc(2026, 7, 10, 14, 0, 1))],
    )

    assert len(records) == 1
    assert records[0]["kind"] == "G_DATA_QUALITY_DEGRADED"
    assert records[0]["degraded_cause"] == "mirror_account_terminal"


def test_mirror_telemetry_on_another_root_keeps_position_gap_actionable_f():
    audit = load_post_market_audit_module()
    position = _position(8802, _utc(2026, 7, 10, 14, 0), _utc(2026, 7, 10, 14, 1), 100.0)
    source_fills = [
        _fill("Long", 62.000, _utc(2026, 7, 10, 14, 0), account=SOURCE, classification="matched_order"),
        _fill("Short", 62.020, _utc(2026, 7, 10, 14, 1), account=SOURCE, classification="matched_position_exit"),
    ]
    mirror_fills = [
        {**_fill("Long", 22000.0, _utc(2026, 7, 10, 16, 0)), "instrument": "NQ SEP26"},
    ]

    records = audit.build_copy_trade_parity_records([position], mirror_fills, source_fills)

    assert len(records) == 1
    assert records[0]["kind"] == "F_COPY_TRADE_PNL_DIVERGENCE"


def test_fully_dark_mirror_with_entry_suspect_stays_actionable_f():
    audit = load_post_market_audit_module()
    position = _position(
        8803, _utc(2026, 7, 10, 14, 0), _utc(2026, 7, 10, 14, 1), 100.0, entry_suspect=True,
    )
    source_fills = [
        _fill("Long", 62.000, _utc(2026, 7, 10, 14, 0), account=SOURCE, classification="matched_order"),
        _fill("Short", 62.020, _utc(2026, 7, 10, 14, 1), account=SOURCE, classification="matched_position_exit"),
    ]

    records = audit.build_copy_trade_parity_records([position], [], source_fills)

    assert len(records) == 1
    assert records[0]["kind"] == "F_COPY_TRADE_PNL_DIVERGENCE"


def test_fully_dark_mirror_with_missing_source_diagnostics_stays_actionable_f():
    audit = load_post_market_audit_module()
    position = _position(8804, _utc(2026, 7, 10, 14, 0), _utc(2026, 7, 10, 14, 1), 100.0)

    records = audit.build_copy_trade_parity_records([position], [], [])

    assert len(records) == 1
    assert records[0]["kind"] == "F_COPY_TRADE_PNL_DIVERGENCE"


def test_degraded_copy_trade_records_are_excluded_from_actionable_autofiler(monkeypatch):
    audit = load_post_market_audit_module()
    position = _position(8805, _utc(2026, 7, 10, 14, 0), _utc(2026, 7, 10, 14, 1), 100.0)
    source_fills = [
        _fill("Long", 62.000, _utc(2026, 7, 10, 14, 0), account=SOURCE, classification="matched_order"),
        _fill("Short", 62.020, _utc(2026, 7, 10, 14, 1), account=SOURCE, classification="matched_position_exit"),
    ]
    degraded_records = audit.build_copy_trade_parity_records([position], [], source_fills)

    assert audit.build_copy_trade_parity_findings([position], [], source_fills) == []
    monkeypatch.setattr(audit, "load_copy_trade_parity_records", lambda _db, _date: degraded_records)
    assert audit.load_copy_trade_parity_findings(object(), date(2026, 7, 10)) == []


def test_print_copy_trade_parity_keeps_degraded_record_visible(capsys):
    audit = load_post_market_audit_module()
    position = _position(8806, _utc(2026, 7, 10, 14, 0), _utc(2026, 7, 10, 14, 1), 100.0)
    source_fills = [
        _fill("Long", 62.000, _utc(2026, 7, 10, 14, 0), account=SOURCE, classification="matched_order"),
        _fill("Short", 62.020, _utc(2026, 7, 10, 14, 1), account=SOURCE, classification="matched_position_exit"),
    ]
    records = audit.build_copy_trade_parity_records([position], [], source_fills)

    audit.print_copy_trade_parity(records)

    out = capsys.readouterr().out
    assert "copy-trade parity unverifiable (mirror telemetry absent)" in out
    assert "⚑ [G_DATA_QUALITY_DEGRADED]" in out
    assert "[MIRROR TELEMETRY ABSENT]" in out


def test_copy_trade_records_never_leak_private_grouping_keys():
    audit = load_post_market_audit_module()
    dark_mirror = "DARK-MIRROR"
    active_mirror = "ACTIVE-MIRROR"
    complete_mirror = "COMPLETE-MIRROR"
    positions = [
        {**_position(8811, _utc(2026, 7, 10, 14, 0), _utc(2026, 7, 10, 14, 1), 100.0), "mirror_account": dark_mirror},
        {**_position(8812, _utc(2026, 7, 10, 15, 0), _utc(2026, 7, 10, 15, 1), 100.0), "mirror_account": active_mirror},
        {**_position(8813, _utc(2026, 7, 10, 16, 0), _utc(2026, 7, 10, 16, 1), 100.0), "mirror_account": complete_mirror},
    ]
    source_fills = [
        fill
        for position_id, hour in [(8811, 14), (8812, 15), (8813, 16)]
        for fill in [
            _fill("Long", 62.000, _utc(2026, 7, 10, hour, 0), account=SOURCE, classification="matched_order", matched_position_id=position_id),
            _fill("Short", 62.020, _utc(2026, 7, 10, hour, 1), account=SOURCE, classification="matched_position_exit", matched_position_id=position_id),
        ]
    ]
    mirror_fills = [
        {**_fill("Long", 22000.0, _utc(2026, 7, 10, 15, 30), account=active_mirror), "instrument": "NQ SEP26"},
        _fill("Long", 62.000, _utc(2026, 7, 10, 16, 0), account=complete_mirror),
        _fill("Short", 62.015, _utc(2026, 7, 10, 16, 1), account=complete_mirror),
    ]

    records = audit.build_copy_trade_parity_records(positions, mirror_fills, source_fills)

    # #2092: a dark follower beside live ones is a replication failure (F_).
    assert {record["kind"] for record in records} == {
        "F_COPY_TRADE_PNL_DIVERGENCE",
        "B_COPY_TRADE_VARIANCE",
    }
    assert all(not key.startswith("_") for record in records for key in record)

    # A feed dark for every follower is the "can't attest" G_ path (#1191).
    all_dark = audit.build_copy_trade_parity_records(positions, [], source_fills)
    assert {record["kind"] for record in all_dark} == {"G_DATA_QUALITY_DEGRADED"}
    assert all(not key.startswith("_") for record in all_dark for key in record)


def test_2026_07_09_copy_trade_fixture_pins_one_f_and_four_b_records():
    audit = load_post_market_audit_module()
    positions = []
    source_fills = []
    mirror_fills = []

    # Strategy 228: delayed mirror lifecycle remains actionable F while preserving
    # the proven +$1,100 mirror P&L recovery.
    positions.append({**_position(8700, _utc(2026, 7, 9, 14, 0), _utc(2026, 7, 9, 14, 5), 1100.0), "live_strategy_id": 228})
    source_fills.extend([
        _fill("Long", 60.50, _utc(2026, 7, 9, 14, 0, 5), account=SOURCE, classification="matched_order", matched_position_id=8700),
        _fill("Short", 60.72, _utc(2026, 7, 9, 14, 5, 0), account=SOURCE, classification="matched_position_exit", matched_position_id=8700),
    ])
    mirror_fills.extend([
        _fill("Long", 60.50, _utc(2026, 7, 9, 14, 0, 6)),
        _fill("Short", 60.72, _utc(2026, 7, 9, 14, 11, 0)),
    ])

    for offset, sid in enumerate([193, 278, 363, 364], start=1):
        position_id = 8700 + offset
        opened = _utc(2026, 7, 9, 15, offset, 0)
        closed = _utc(2026, 7, 9, 15, offset, 50)
        positions.append({
            **_position(position_id, opened, closed, 100.0),
            "live_strategy_id": sid,
        })
        source_fills.extend([
            _fill("Long", 62.000, _utc(2026, 7, 9, 15, offset, 1), account=SOURCE, classification="matched_order", matched_position_id=position_id),
            _fill("Short", 62.020, _utc(2026, 7, 9, 15, offset, 49), account=SOURCE, classification="matched_position_exit", matched_position_id=position_id),
        ])
        mirror_fills.extend([
            _fill("Long", 62.000, _utc(2026, 7, 9, 15, offset, 2)),
            _fill("Short", 62.015, _utc(2026, 7, 9, 15, offset, 48)),
        ])

    records = audit.build_copy_trade_parity_records(positions, mirror_fills, source_fills)
    kind_to_ids = {}
    for record in records:
        kind_to_ids.setdefault(record["kind"], []).append(record["live_strategy_id"])

    assert kind_to_ids == {
        "F_COPY_TRADE_PNL_DIVERGENCE": [228],
        "B_COPY_TRADE_VARIANCE": [193, 278, 363, 364],
    }
    f_record = next(record for record in records if record["live_strategy_id"] == 228)
    assert round(f_record["mirror_pnl"], 2) == 1100.00


# #1283 live 2026-07-29 replay; intentionally separate from the SI fixture helpers above.
def _1283_live_rows():
    source_account = "SimCT-Bulenox-2"
    mirror_account = "BX-M103090050562"

    def position(position_id, quantity, avg_entry_price, opened_at, closed_at, realized_pnl):
        return {
            "live_strategy_id": 596,
            "source_account": source_account,
            "mirror_account": mirror_account,
            "instrument_id": "MNQ.v.0",
            "position_id": position_id,
            "contract_symbol": "MNQ",
            "quantity": quantity,
            "avg_entry_price": avg_entry_price,
            "opened_at": opened_at,
            "closed_at": closed_at,
            "realized_pnl": realized_pnl,
            "entry_suspect": False,
        }

    def fill(account, side, price, nt_time, classification, matched_position_id):
        return {
            "account": account,
            "instrument": "MNQ SEP26",
            "side": side,
            "quantity": 1,
            "price": price,
            "nt_time": nt_time,
            "classification": classification,
            "matched_position_id": matched_position_id,
        }

    positions = [
        position(11155, 1, 27968.0, datetime(2026, 7, 29, 13, 35, 23, 891916), datetime(2026, 7, 29, 13, 36, 38, 853238), -25.0),
        position(11158, -1, 27863.25, datetime(2026, 7, 29, 13, 40, 15, 683038), datetime(2026, 7, 29, 13, 40, 35, 682779), -25.0),
        position(11162, -1, 27882.5, datetime(2026, 7, 29, 13, 42, 23, 272222), datetime(2026, 7, 29, 13, 42, 42, 659213), -25.5),
        position(11353, 1, 27559.75, datetime(2026, 7, 29, 16, 30, 21, 500090), datetime(2026, 7, 29, 16, 32, 33, 431320), -25.0),
    ]
    mirror_fills = [
        fill(mirror_account, "Long", 27973.0, _utc(2026, 7, 29, 13, 35, 19, 76000), "mirror", None),
        fill(mirror_account, "Short", 27955.25, _utc(2026, 7, 29, 13, 36, 9, 260000), "mirror", None),
        fill(mirror_account, "Short", 27858.5, _utc(2026, 7, 29, 13, 40, 12, 399000), "mirror", None),
        fill(mirror_account, "Long", 27876.0, _utc(2026, 7, 29, 13, 40, 16, 857000), "mirror", None),
        fill(mirror_account, "Short", 27877.5, _utc(2026, 7, 29, 13, 42, 18, 470000), "mirror", None),
        fill(mirror_account, "Long", 27895.5, _utc(2026, 7, 29, 13, 42, 34, 96000), "mirror", None),
    ]
    source_fills = [
        fill(source_account, "Long", 27968.0, _utc(2026, 7, 29, 13, 35, 23, 276000), "matched_position_backfill", 11155),
        fill(source_account, "Short", 27955.5, _utc(2026, 7, 29, 13, 36, 10, 522000), "matched_position", 11155),
        fill(source_account, "Short", 27863.25, _utc(2026, 7, 29, 13, 40, 15, 370000), "matched_position_backfill", 11158),
        fill(source_account, "Long", 27875.75, _utc(2026, 7, 29, 13, 40, 18, 264000), "matched_position", 11158),
        fill(source_account, "Short", 27882.5, _utc(2026, 7, 29, 13, 42, 22, 475000), "matched_position_backfill", 11162),
        fill(source_account, "Long", 27895.25, _utc(2026, 7, 29, 13, 42, 35, 672000), "matched_position", 11162),
        fill(source_account, "Long", 27559.75, _utc(2026, 7, 29, 16, 30, 20, 811000), "matched_position_backfill", 11353),
        fill(source_account, "Short", 27547.25, _utc(2026, 7, 29, 16, 32, 16, 470000), "matched_position", 11353),
    ]
    return positions, mirror_fills, source_fills


def test_1283_gross_divergence_does_not_cancel_net_diff():
    audit = load_post_market_audit_module()
    positions, mirror_fills, source_fills = _1283_live_rows()

    records = audit.build_copy_trade_parity_records(positions, mirror_fills, source_fills)

    assert len(records) == 1
    record = records[0]
    assert record["kind"] == "F_COPY_TRADE_PNL_DIVERGENCE"
    assert round(record["source_pnl"], 2) == -100.50
    assert round(record["mirror_pnl"], 2) == -106.50
    assert round(record["diff"], 2) == 6.00
    assert round(record["gross_diff"], 2) == 56.00
    assert record["unmirrored_position_ids"] == [11353]
    # $31.00 excess mirror loss and the $25.00 never-mirrored position have
    # opposite signs, so gross_diff must exceed abs(diff) as they cancel in net.
    assert round(record["gross_diff"], 2) > abs(round(record["diff"], 2))


def test_1283_unmirrored_position_is_the_sole_actionable_trigger():
    audit = load_post_market_audit_module()
    positions, mirror_fills, source_fills = _1283_live_rows()

    records = audit.build_copy_trade_parity_records(positions, mirror_fills, source_fills)

    assert len(records) == 1
    by_position_id = {position["position_id"]: position for position in records[0]["positions"]}
    for position_id in (11155, 11158, 11162):
        position = by_position_id[position_id]
        assert len(position["fills"]) == 2
        assert position["actionable"] is False
        assert position["variance"] is True
    assert by_position_id[11353]["fills"] == []
    assert by_position_id[11353]["actionable"] is True
    assert round(by_position_id[11155]["mirror_pnl"], 2) == -35.50
    assert round(by_position_id[11158]["mirror_pnl"], 2) == -35.00
    assert round(by_position_id[11162]["mirror_pnl"], 2) == -36.00
    assert round(by_position_id[11353]["mirror_pnl"], 2) == 0.00


def test_1283_duplicate_mirror_rows_do_not_change_parity_math():
    audit = load_post_market_audit_module()
    positions, mirror_fills, source_fills = _1283_live_rows()

    single_copy = audit.build_copy_trade_parity_records(positions, mirror_fills, source_fills)
    duplicate_copy = audit.build_copy_trade_parity_records(
        positions, mirror_fills + [dict(fill) for fill in mirror_fills], source_fills,
    )

    assert len(single_copy) == len(duplicate_copy) == 1
    for key in (
        "source_pnl",
        "mirror_pnl",
        "diff",
        "gross_diff",
        "unmirrored_position_ids",
    ):
        assert duplicate_copy[0][key] == single_copy[0][key]
