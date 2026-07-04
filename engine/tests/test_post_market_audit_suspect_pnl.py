"""Regression tests for the #571 stale-fill audit surfacing (Asks #3a/#3b).

Background: the #564/#570 observe-only detector sets
``live_positions.entry_suspect`` on a frozen-NT-feed phantom round-trip (entry
booked at a stale price, deep-ITM ~1s bracket exit). Such a fill ENTERS on the
correct strategy signal, so BT-vs-live count + direction MATCH — meaning
``classify_divergence`` would return ``A_MATCH`` and the phantom P&L (the
2026-06-10 GC day reported +$9,724 while the real Apex follower LOST ~$920)
would be laundered as legit profit. #571 threads the ``entry_suspect`` join key
into the audit so:

  - #3a: any entry_suspect fill classifies as ``B_DATA_SOURCE`` — the gate MUST
    precede the A_MATCH / LIVE_NO_BT returns.
  - #3b: the daily SESSION SUMMARY breaks out suspect P&L separately.
"""

from __future__ import annotations

import importlib.util
from collections import namedtuple
from datetime import datetime, timezone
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


_StrategyRow = namedtuple("_StrategyRow", ["id", "strategy_type_id"])


def _strategy_row(strategy_id: int = 243, strategy_type_id: str | None = None):
    return _StrategyRow(id=strategy_id, strategy_type_id=strategy_type_id)


def _trade(action="Buy", pnl=0.0, entry_suspect=False, opened=None, dur=1.0):
    return {
        "action": action,
        "quantity": 1 if action == "Buy" else -1,
        "entry_price": 4169.6,
        "pnl": pnl,
        "opened_at": opened or _utc(2026, 6, 10, 15, 1, 0),
        "closed_at": _utc(2026, 6, 10, 15, 1, 1),
        "duration_secs": dur,
        "entry_suspect": entry_suspect,
    }


# ---------------------------------------------------------------------------
# #3a — classify_divergence: entry_suspect gate fires BEFORE A_MATCH.
# ---------------------------------------------------------------------------

def test_classify_divergence_suspect_beats_a_match():
    """The load-bearing test: count+direction MATCH (would be A_MATCH), but the
    single live fill is entry_suspect → must return B_DATA_SOURCE, not A_MATCH."""
    audit = load_post_market_audit_module()
    bt_entries = [{"action": "Buy", "time": _utc(2026, 6, 10, 15, 1)}]
    live_trades = [_trade(action="Buy", pnl=4550.0, entry_suspect=True)]
    cat, expl = audit.classify_divergence(
        _strategy_row(), bt_entries, live_trades, [], 1, None
    )
    assert cat == "B_DATA_SOURCE", f"expected B_DATA_SOURCE, got {cat}: {expl}"
    assert "entry_suspect" in expl and "1" in expl


def test_classify_divergence_clean_still_a_match():
    """Byte-identical baseline: same match with entry_suspect=False stays A_MATCH."""
    audit = load_post_market_audit_module()
    bt_entries = [{"action": "Buy", "time": _utc(2026, 6, 10, 15, 1)}]
    live_trades = [_trade(action="Buy", pnl=120.0, entry_suspect=False)]
    cat, _ = audit.classify_divergence(
        _strategy_row(), bt_entries, live_trades, [], 1, None
    )
    assert cat == "A_MATCH"


def test_classify_divergence_missing_key_treated_not_suspect():
    """Legacy dicts without the entry_suspect key must not crash and must not
    trip the gate (defaults to not-suspect)."""
    audit = load_post_market_audit_module()
    bt_entries = [{"action": "Buy", "time": _utc(2026, 6, 10, 15, 1)}]
    legacy = _trade(action="Buy", pnl=120.0)
    legacy.pop("entry_suspect")
    cat, _ = audit.classify_divergence(_strategy_row(), bt_entries, legacy_list := [legacy], [], 1, None)
    assert cat == "A_MATCH"


def test_classify_divergence_counts_multiple_suspects():
    audit = load_post_market_audit_module()
    bt_entries = [
        {"action": "Buy", "time": _utc(2026, 6, 10, 15, 1)},
        {"action": "Sell", "time": _utc(2026, 6, 10, 15, 2)},
    ]
    live_trades = [
        _trade(action="Buy", pnl=4550.0, entry_suspect=True),
        _trade(action="Sell", pnl=1200.0, entry_suspect=True),
    ]
    cat, expl = audit.classify_divergence(
        _strategy_row(), bt_entries, live_trades, [], 1, None
    )
    assert cat == "B_DATA_SOURCE"
    assert "2 entry_suspect" in expl


# ---------------------------------------------------------------------------
# #3a — classify_strategy_log_based: same gate on the log-based path.
# ---------------------------------------------------------------------------

def test_log_based_suspect_beats_live_no_bt():
    audit = load_post_market_audit_module()
    live_trades = [_trade(action="Buy", pnl=4550.0, entry_suspect=True)]
    cat, expl = audit.classify_strategy_log_based(
        243, None, "GC.v.0", live_trades, [], {"emergency_disabled_strategy_ids": set()}
    )
    assert cat == "B_DATA_SOURCE", f"got {cat}: {expl}"
    assert "entry_suspect" in expl


def test_log_based_clean_still_live_no_bt():
    audit = load_post_market_audit_module()
    live_trades = [_trade(action="Buy", pnl=120.0, entry_suspect=False)]
    cat, _ = audit.classify_strategy_log_based(
        243, None, "GC.v.0", live_trades, [], {"emergency_disabled_strategy_ids": set()}
    )
    assert cat == "LIVE_NO_BT"


# ---------------------------------------------------------------------------
# #3b — build_suspect_pnl_line: separate suspect P&L from legit P&L.
# ---------------------------------------------------------------------------

def test_suspect_pnl_line_none_on_clean_day():
    audit = load_post_market_audit_module()
    pos_map = {243: [_trade(pnl=120.0), _trade(pnl=-40.0)]}
    assert audit.build_suspect_pnl_line(pos_map) is None


def test_suspect_pnl_line_splits_phantom_from_legit():
    """2026-06-10 shape: phantom +$9,724 must be broken out and EXCLUDED, so the
    clean remainder is what actually happened."""
    audit = load_post_market_audit_module()
    pos_map = {
        243: [_trade(pnl=9724.0, entry_suspect=True)],
        251: [_trade(pnl=-120.0, entry_suspect=False)],
    }
    line = audit.build_suspect_pnl_line(pos_map)
    assert line is not None
    assert "9,724.00" in line          # suspect P&L broken out
    assert "1 position" in line
    assert "-120.00" in line           # clean P&L = total(9604) - suspect(9724) = -120
    assert "EXCLUDE" in line


def test_suspect_pnl_line_sums_across_strategies():
    audit = load_post_market_audit_module()
    pos_map = {
        243: [_trade(pnl=4550.0, entry_suspect=True)],
        259: [_trade(pnl=3000.0, entry_suspect=True), _trade(pnl=100.0, entry_suspect=False)],
    }
    line = audit.build_suspect_pnl_line(pos_map)
    assert "7,550.00" in line          # 4550 + 3000
    assert "2 position(s)" in line
    assert "100.00" in line            # clean remainder


def test_suspect_pnl_line_empty_posmap():
    """An empty pos_map (no positions at all) → None, output unchanged."""
    audit = load_post_market_audit_module()
    assert audit.build_suspect_pnl_line({}) is None


# ---------------------------------------------------------------------------
# Masking guard (PR #894 Forge HIGH / Engineer MED): the suspect downgrade is
# SCOPED to the A_MATCH / LIVE_NO_BT paths — a co-occurring real executor bug
# must STILL surface as F_BUG / D_RISK_GATE, never be masked into the acceptable-
# variance B_DATA_SOURCE bucket (#700 doctrine). These lock the fix.
# ---------------------------------------------------------------------------

def test_classify_divergence_suspect_does_not_mask_phantom_bug():
    """A strategy with a suspect fill AND a genuine phantom (bt=0, live>0) must
    stay F_BUG_PHANTOM_TRADES — the suspect gate only guards the A_MATCH path."""
    audit = load_post_market_audit_module()
    live_trades = [
        _trade(action="Buy", pnl=4550.0, entry_suspect=True),
        _trade(action="Buy", pnl=200.0, entry_suspect=False),
    ]
    cat, _ = audit.classify_divergence(_strategy_row(), [], live_trades, [], 1, None)
    assert cat == "F_BUG_PHANTOM_TRADES", (
        f"co-occurring F_BUG must NOT be masked to B_DATA_SOURCE; got {cat}"
    )


def test_log_based_suspect_does_not_mask_risk_gate():
    """A suspect fill on an emergency-disabled strategy must stay D_RISK_GATE —
    the log-based suspect gate only guards the LIVE_NO_BT path."""
    audit = load_post_market_audit_module()
    live_trades = [_trade(action="Buy", pnl=4550.0, entry_suspect=True)]
    cat, _ = audit.classify_strategy_log_based(
        243, None, "GC.v.0", live_trades, [],
        {"emergency_disabled_strategy_ids": {243}},
    )
    assert cat == "D_RISK_GATE", f"emergency-disable must NOT be masked; got {cat}"
