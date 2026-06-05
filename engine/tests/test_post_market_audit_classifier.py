"""Regression tests for post_market_audit.classify_divergence (#308).

The classifier had a known false-positive: any strategy with `live > BT + 2`
was labeled `F_BUG_EXTRA_TRADES` regardless of whether the extras were
actually executor bugs or data-source drift between live IBKR and the BT
parquet cache. Strategy 85 on 2026-05-18 (10 live, 6 BT, 0 dedup skips,
extras distributed across session) was the live-fire incident that drove
#301 → #308.

Each test exercises one limb of the new `B_DATA_SOURCE_DRIFT` branch and
its anti-criteria (clustered extras, dedup misfire, unmapped BT).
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


# namedtuple supports BOTH `.id` attribute AND `[0]` indexing — the same
# duck-typed contract SQLAlchemy Row exposes to `_strategy_id_of()`.
# (SimpleNamespace + monkey-patched __getitem__ would NOT — Python ignores
# instance-attribute dunders during operator dispatch.)
_StrategyRow = namedtuple("_StrategyRow", ["id"])


def _strategy_row(strategy_id: int = 85):
    """Stand-in for a SQLAlchemy Row — supports `.id` AND `row[0]`."""
    return _StrategyRow(id=strategy_id)


# ────────────────────────────────────────────────────────────────────────
# Strategy 85 pattern (the positive case)
# ────────────────────────────────────────────────────────────────────────
#
# 2026-05-18 13:54-19:02 UTC. trend_mtf ES.v.0, base_tf=1m.
# BT entries: 6 (at 13:54, 14:30, 15:15, 16:00, 17:00, 18:45)
# Live trades: 10 (the 6 BT-mapped trades + 4 extras at 14:06, 16:55, 17:39, 17:44)
# All 6 BT entries map to a live trade within tolerance (3 × 60s = 180s).
# The 4 extras are on distinct 1m bars — not clustered.
# 0 dedup skips logged for strategy 85.
#
# Expected: B_DATA_SOURCE_DRIFT (not F_BUG_EXTRA_TRADES).

STRATEGY_85_BT_ENTRIES = [
    {"time": _utc(2026, 5, 18, 13, 54), "action": "Buy"},
    {"time": _utc(2026, 5, 18, 14, 30), "action": "Sell"},
    {"time": _utc(2026, 5, 18, 15, 15), "action": "Buy"},
    {"time": _utc(2026, 5, 18, 16, 0),  "action": "Sell"},
    {"time": _utc(2026, 5, 18, 17, 0),  "action": "Buy"},
    {"time": _utc(2026, 5, 18, 18, 45), "action": "Sell"},
]

# Live trades for strategy 85 — 10 total. First 6 align with BT (within ~30s),
# remaining 4 are extras on distinct 1m bars across the session.
STRATEGY_85_LIVE_TRADES = [
    {"opened_at": _utc(2026, 5, 18, 13, 54, 12), "action": "Buy",  "pnl": 120.50, "duration_secs": 600},
    {"opened_at": _utc(2026, 5, 18, 14, 6,  0),  "action": "Sell", "pnl": -30.00, "duration_secs": 400},  # EXTRA
    {"opened_at": _utc(2026, 5, 18, 14, 30, 8),  "action": "Sell", "pnl":  45.00, "duration_secs": 500},
    {"opened_at": _utc(2026, 5, 18, 15, 15, 15), "action": "Buy",  "pnl":  60.00, "duration_secs": 700},
    {"opened_at": _utc(2026, 5, 18, 16, 0,  3),  "action": "Sell", "pnl":  20.00, "duration_secs": 350},
    {"opened_at": _utc(2026, 5, 18, 16, 55, 0),  "action": "Buy",  "pnl": -15.00, "duration_secs": 200},  # EXTRA
    {"opened_at": _utc(2026, 5, 18, 17, 0,  5),  "action": "Buy",  "pnl":  80.00, "duration_secs": 500},
    {"opened_at": _utc(2026, 5, 18, 17, 39, 0),  "action": "Sell", "pnl":  10.00, "duration_secs": 300},  # EXTRA
    {"opened_at": _utc(2026, 5, 18, 17, 44, 0),  "action": "Buy",  "pnl":  -5.00, "duration_secs": 200},  # EXTRA
    {"opened_at": _utc(2026, 5, 18, 18, 45, 7),  "action": "Sell", "pnl":  90.00, "duration_secs": 800},
]


def test_strategy_85_pattern_classified_as_data_source_drift():
    """The exact 2026-05-18 incident — must be B_DATA_SOURCE_DRIFT, not F_BUG."""
    audit = load_post_market_audit_module()
    log_info = {
        "signal_bar_dedup_skip": 0,
        "dedup_skip_strategy_ids": set(),  # No dedup misfire for strategy 85
    }
    cat, explanation = audit.classify_divergence(
        strategy=_strategy_row(85),
        bt_entries=STRATEGY_85_BT_ENTRIES,
        live_trades=STRATEGY_85_LIVE_TRADES,
        rejections=[],
        tf_minutes_val=1,
        log_info=log_info,
    )
    assert cat == "B_DATA_SOURCE_DRIFT", f"got {cat}: {explanation}"
    assert "all BT entries mapped to live" in explanation


def test_data_source_drift_explanation_names_extra_count():
    """The explanation should help the operator quickly see what drifted."""
    audit = load_post_market_audit_module()
    log_info = {"signal_bar_dedup_skip": 0, "dedup_skip_strategy_ids": set()}
    cat, explanation = audit.classify_divergence(
        _strategy_row(85),
        STRATEGY_85_BT_ENTRIES,
        STRATEGY_85_LIVE_TRADES,
        [],
        1,
        log_info,
    )
    assert "Live=10" in explanation
    assert "BT=6" in explanation
    assert "4 extras" in explanation


# ────────────────────────────────────────────────────────────────────────
# Anti-criterion #1 — clustered extras → still F_BUG_EXTRA_TRADES
# ────────────────────────────────────────────────────────────────────────
#
# All 4 extras share the same bar_time (within 60s of each other on a
# 1m strategy). That's the classic dedup-failure signature (#43 + V4.1.12)
# — must NOT be relabeled as data-source drift.

CLUSTERED_BT_ENTRIES = [
    {"time": _utc(2026, 5, 18, 14, 0), "action": "Buy"},
    {"time": _utc(2026, 5, 18, 15, 0), "action": "Sell"},
    {"time": _utc(2026, 5, 18, 16, 0), "action": "Buy"},
]

# 4 extras all firing on the 14:30 bar within 30s of each other.
CLUSTERED_LIVE_TRADES = [
    {"opened_at": _utc(2026, 5, 18, 14, 0,  5),  "action": "Buy",  "pnl": 50.00, "duration_secs": 100},
    {"opened_at": _utc(2026, 5, 18, 14, 30, 1),  "action": "Buy",  "pnl": -5.00, "duration_secs": 30},   # EXTRA
    {"opened_at": _utc(2026, 5, 18, 14, 30, 12), "action": "Buy",  "pnl": -5.00, "duration_secs": 30},   # EXTRA
    {"opened_at": _utc(2026, 5, 18, 14, 30, 24), "action": "Buy",  "pnl": -5.00, "duration_secs": 30},   # EXTRA
    {"opened_at": _utc(2026, 5, 18, 14, 30, 37), "action": "Buy",  "pnl": -5.00, "duration_secs": 30},   # EXTRA
    {"opened_at": _utc(2026, 5, 18, 15, 0,  3),  "action": "Sell", "pnl": 20.00, "duration_secs": 100},
    {"opened_at": _utc(2026, 5, 18, 16, 0,  8),  "action": "Buy",  "pnl": 30.00, "duration_secs": 100},
]


def test_clustered_extras_remain_classified_as_f_bug_extra_trades():
    """Anti-criterion #1 — extras on a single bar look like dedup failure."""
    audit = load_post_market_audit_module()
    # Even with 0 dedup skips in the log, clustered timing alone is enough
    # to keep F_BUG — the operator should investigate executor logs, not
    # blame the data feed.
    log_info = {"signal_bar_dedup_skip": 0, "dedup_skip_strategy_ids": set()}
    cat, explanation = audit.classify_divergence(
        _strategy_row(42),
        CLUSTERED_BT_ENTRIES,
        CLUSTERED_LIVE_TRADES,
        [],
        1,
        log_info,
    )
    assert cat == "F_BUG_EXTRA_TRADES", f"got {cat}: {explanation}"
    assert "clustered" in explanation


# ────────────────────────────────────────────────────────────────────────
# Anti-criterion #2 — dedup misfired for THIS strategy → F_BUG_EXTRA_TRADES
# ────────────────────────────────────────────────────────────────────────
#
# Even when extras are distributed across the session, if the executor
# actually logged a `signal_bar_dedup_skip: strategy_id=N` line for this
# strategy, the bug signal is loud — classify as F_BUG, not drift.


def test_dedup_misfire_for_this_strategy_remains_f_bug():
    """Anti-criterion #2 — dedup misfired for strategy 85 specifically."""
    audit = load_post_market_audit_module()
    log_info = {
        "signal_bar_dedup_skip": 3,
        "dedup_skip_strategy_ids": {85},  # Strategy 85 had a dedup misfire
    }
    cat, explanation = audit.classify_divergence(
        _strategy_row(85),
        STRATEGY_85_BT_ENTRIES,
        STRATEGY_85_LIVE_TRADES,
        [],
        1,
        log_info,
    )
    assert cat == "F_BUG_EXTRA_TRADES", f"got {cat}: {explanation}"
    assert "dedup misfired this strategy" in explanation


def test_dedup_misfire_for_other_strategy_does_not_block_drift_for_this_one():
    """Dedup misfire for strategy 42 must NOT force strategy 85 into F_BUG.

    Per-strategy precision is the whole point of dedup_skip_strategy_ids
    over the global signal_bar_dedup_skip counter.
    """
    audit = load_post_market_audit_module()
    log_info = {
        "signal_bar_dedup_skip": 1,
        "dedup_skip_strategy_ids": {42},  # Some OTHER strategy misfired
    }
    cat, _ = audit.classify_divergence(
        _strategy_row(85),
        STRATEGY_85_BT_ENTRIES,
        STRATEGY_85_LIVE_TRADES,
        [],
        1,
        log_info,
    )
    assert cat == "B_DATA_SOURCE_DRIFT"


# ────────────────────────────────────────────────────────────────────────
# Anti-criterion #3 — unmapped BT entries → F_BUG_EXTRA_TRADES
# ────────────────────────────────────────────────────────────────────────
#
# If even one BT entry has no matching live trade within tolerance, the
# executor missed a signal AND emitted extras — that's compound badness,
# not pure drift.


def test_unmapped_bt_entries_remain_f_bug():
    """Anti-criterion #3 — live missed a BT signal AND emitted extras."""
    audit = load_post_market_audit_module()
    bt_entries = [
        {"time": _utc(2026, 5, 18, 14, 0),  "action": "Buy"},
        {"time": _utc(2026, 5, 18, 15, 0),  "action": "Sell"},
        {"time": _utc(2026, 5, 18, 19, 0),  "action": "Buy"},  # NO live counterpart
    ]
    live_trades = [
        {"opened_at": _utc(2026, 5, 18, 14, 0, 8),  "action": "Buy",  "pnl": 10.0, "duration_secs": 100},
        {"opened_at": _utc(2026, 5, 18, 15, 0, 5),  "action": "Sell", "pnl": 15.0, "duration_secs": 100},
        {"opened_at": _utc(2026, 5, 18, 14, 30, 0), "action": "Buy",  "pnl": -5.0, "duration_secs": 60},  # EXTRA
        {"opened_at": _utc(2026, 5, 18, 16, 0, 0),  "action": "Sell", "pnl":  5.0, "duration_secs": 60},  # EXTRA
        {"opened_at": _utc(2026, 5, 18, 17, 0, 0),  "action": "Buy",  "pnl": 20.0, "duration_secs": 60},  # EXTRA
        {"opened_at": _utc(2026, 5, 18, 17, 30, 0), "action": "Buy",  "pnl": -3.0, "duration_secs": 60},  # EXTRA
    ]
    log_info = {"signal_bar_dedup_skip": 0, "dedup_skip_strategy_ids": set()}
    cat, explanation = audit.classify_divergence(
        _strategy_row(99),
        bt_entries,
        live_trades,
        [],
        1,
        log_info,
    )
    assert cat == "F_BUG_EXTRA_TRADES", f"got {cat}: {explanation}"
    assert "unmapped BT" in explanation


# ────────────────────────────────────────────────────────────────────────
# Helper-level unit coverage
# ────────────────────────────────────────────────────────────────────────


def test_count_unmatched_bt_entries_basic():
    audit = load_post_market_audit_module()
    bt = [{"time": _utc(2026, 5, 18, 14, 0), "action": "Buy"}]
    # No live trades → BT entry unmapped.
    assert audit.count_unmatched_bt_entries(bt, [], 180) == 1
    # Live trade outside tolerance → still unmapped.
    far_live = [{"opened_at": _utc(2026, 5, 18, 14, 10), "action": "Buy"}]
    assert audit.count_unmatched_bt_entries(bt, far_live, 180) == 1
    # Live trade within tolerance → mapped.
    close_live = [{"opened_at": _utc(2026, 5, 18, 14, 0, 30), "action": "Buy"}]
    assert audit.count_unmatched_bt_entries(bt, close_live, 180) == 0


def test_check_extras_clustered_single_bar_distinguishes_clusters_from_drift():
    audit = load_post_market_audit_module()
    # Two extras on the same 1m bar → clustered.
    bt = [{"time": _utc(2026, 5, 18, 14, 0), "action": "Buy"}]
    clustered_live = [
        {"opened_at": _utc(2026, 5, 18, 14, 0, 5),  "action": "Buy"},   # mapped
        {"opened_at": _utc(2026, 5, 18, 14, 30, 0), "action": "Buy"},   # EXTRA
        {"opened_at": _utc(2026, 5, 18, 14, 30, 30),"action": "Buy"},   # EXTRA same bar
    ]
    assert audit.check_extras_clustered_on_single_bar(clustered_live, bt, 180, 60) is True

    # Extras on different bars → drift, not cluster.
    drift_live = [
        {"opened_at": _utc(2026, 5, 18, 14, 0,  5), "action": "Buy"},   # mapped
        {"opened_at": _utc(2026, 5, 18, 14, 15, 0), "action": "Buy"},   # EXTRA
        {"opened_at": _utc(2026, 5, 18, 15, 30, 0), "action": "Buy"},   # EXTRA different bar
    ]
    assert audit.check_extras_clustered_on_single_bar(drift_live, bt, 180, 60) is False

    # 0 or 1 extras → not classifiable as cluster.
    one_extra = [
        {"opened_at": _utc(2026, 5, 18, 14, 0,  5), "action": "Buy"},   # mapped
        {"opened_at": _utc(2026, 5, 18, 15, 0, 0),  "action": "Buy"},   # single EXTRA
    ]
    assert audit.check_extras_clustered_on_single_bar(one_extra, bt, 180, 60) is False


def test_check_dedup_log_for_strategy_handles_missing_log_info():
    audit = load_post_market_audit_module()
    # No log_info → cannot prove misfire → returns False (don't block drift).
    assert audit.check_dedup_log_for_strategy(85, None) is False
    assert audit.check_dedup_log_for_strategy(85, {}) is False
    # Strategy not in set → False.
    assert audit.check_dedup_log_for_strategy(85, {"dedup_skip_strategy_ids": {42}}) is False
    # Strategy in set → True.
    assert audit.check_dedup_log_for_strategy(85, {"dedup_skip_strategy_ids": {85}}) is True


# ────────────────────────────────────────────────────────────────────────
# _strategy_id_of fallback coverage (pr-test-analyzer top-3)
# ────────────────────────────────────────────────────────────────────────


def test_strategy_id_of_handles_namedtuple_attribute_access():
    """SQLAlchemy-Row-shaped fixture — `.id` succeeds first try."""
    audit = load_post_market_audit_module()
    assert audit._strategy_id_of(_strategy_row(123)) == 123


def test_strategy_id_of_handles_plain_tuple_via_index_fallback():
    """Plain tuple has no `.id` — must fall through to `strategy[0]`.

    Real SQLAlchemy `Row.tuple()` calls return this shape. The pre-fix
    test fixture used SimpleNamespace with a monkey-patched __getitem__,
    which Python silently ignores (instance dunders are not consulted by
    operator dispatch) — the fallback path was never actually exercised.
    """
    audit = load_post_market_audit_module()
    plain_tuple = (456, "trend_mtf", "ES.v.0")
    assert audit._strategy_id_of(plain_tuple) == 456


def test_strategy_id_of_returns_none_on_unparseable_row():
    """Bad metadata → None → caller routes to conservative F_BUG (H-1)."""
    audit = load_post_market_audit_module()
    # Neither `.id` nor `[0]` resolves to an int → None.
    assert audit._strategy_id_of(None) is None
    assert audit._strategy_id_of(()) is None
    assert audit._strategy_id_of(("non-int-string",)) is None


# ────────────────────────────────────────────────────────────────────────
# Conservative F_BUG fallback when strategy_id is unavailable (H-1)
# ────────────────────────────────────────────────────────────────────────


def test_unparseable_strategy_row_routes_to_f_bug_not_drift():
    """Anti-criterion H-1 — silent DRIFT downgrade on metadata failure.

    A row that fails BOTH `.id` and `strategy[0]` (e.g., upstream SQL
    refactor breaks both accessors at once) must not silently relabel a
    bug-eligible diff as drift. Default to the loud verdict.
    """
    audit = load_post_market_audit_module()
    log_info = {"signal_bar_dedup_skip": 0, "dedup_skip_strategy_ids": set()}
    cat, explanation = audit.classify_divergence(
        strategy=("non-int-string",),  # _strategy_id_of returns None
        bt_entries=STRATEGY_85_BT_ENTRIES,
        live_trades=STRATEGY_85_LIVE_TRADES,
        rejections=[],
        tf_minutes_val=1,
        log_info=log_info,
    )
    assert cat == "F_BUG_EXTRA_TRADES", f"got {cat}: {explanation}"
    assert "strategy_id unavailable" in explanation


# ────────────────────────────────────────────────────────────────────────
# Mutual-nearest mapping guards compound F_BUG (H-2)
# ────────────────────────────────────────────────────────────────────────


def test_mutual_nearest_unmasks_compound_f_bug_from_greedy_mismatch():
    """Anti-criterion H-2 — greedy nearest-neighbor can pair a BT with an
    extra, hiding the genuinely-missed signal. Mutual-nearest mapping
    drops the ambiguous pair so unmapped_bt > 0 → F_BUG fires.

    Receipts: BT [A@10:00 Buy, B@10:03 Buy] + Live [X@10:02 Buy (extra),
    Y@10:03 Buy (real B match)]. Greedy maps A→X (dt=120s), B→Y (dt=0s),
    bt_unmatched=0 → false DRIFT. Mutual-nearest: X's closest BT is B
    (dt=60s) not A (dt=120s); drop A→X; mapped={B→Y}; unmapped_bt={A};
    F_BUG fires with `unmapped BT` reason. Real-world cause: executor
    missed signal A AND emitted extra X — compound badness.

    Tolerance: 180s (default for 1m strategy).
    """
    audit = load_post_market_audit_module()
    # live_count must be > bt_count + 2 for this branch to be reached.
    bt_entries = [
        {"time": _utc(2026, 5, 18, 10, 0), "action": "Buy"},
        {"time": _utc(2026, 5, 18, 10, 3), "action": "Buy"},
    ]
    live_trades = [
        {"opened_at": _utc(2026, 5, 18, 10, 2,  0), "action": "Buy",  "pnl": -5.0, "duration_secs": 30},   # EXTRA (X)
        {"opened_at": _utc(2026, 5, 18, 10, 3,  0), "action": "Buy",  "pnl": 50.0, "duration_secs": 100},  # mapped (Y)
        {"opened_at": _utc(2026, 5, 18, 14, 0,  0), "action": "Buy",  "pnl": -5.0, "duration_secs": 30},   # EXTRA (far)
        {"opened_at": _utc(2026, 5, 18, 14, 30, 0), "action": "Buy",  "pnl": -5.0, "duration_secs": 30},   # EXTRA (far)
        {"opened_at": _utc(2026, 5, 18, 15, 0,  0), "action": "Buy",  "pnl":  5.0, "duration_secs": 30},   # EXTRA (far)
    ]
    log_info = {"signal_bar_dedup_skip": 0, "dedup_skip_strategy_ids": set()}
    cat, explanation = audit.classify_divergence(
        _strategy_row(99),
        bt_entries,
        live_trades,
        [],
        1,
        log_info,
    )
    assert cat == "F_BUG_EXTRA_TRADES", f"got {cat}: {explanation}"
    assert "unmapped BT" in explanation


def test_direction_mismatch_in_pairing_blocks_drift():
    """A Buy BT does not pair with a Sell live trade regardless of timing.

    Without the action-direction guard in _map_bt_to_live, a Sell live
    trade adjacent to a Buy BT signal would absorb the mapping and let
    the genuine matched-direction live show up as 'extra' — a different
    flavor of the H-2 silent-DRIFT downgrade.
    """
    audit = load_post_market_audit_module()
    bt_entries = [
        {"time": _utc(2026, 5, 18, 10, 0), "action": "Buy"},
        {"time": _utc(2026, 5, 18, 11, 0), "action": "Buy"},
    ]
    # Adjacent Sell live trade close to bt[0]; real Buy match is farther.
    live_trades = [
        {"opened_at": _utc(2026, 5, 18, 10, 0, 10), "action": "Sell", "pnl": 0.0,  "duration_secs": 60},   # wrong dir, close
        {"opened_at": _utc(2026, 5, 18, 10, 2,  0), "action": "Buy",  "pnl": 50.0, "duration_secs": 60},   # right dir, slower
        {"opened_at": _utc(2026, 5, 18, 11, 0,  5), "action": "Buy",  "pnl": 40.0, "duration_secs": 60},   # mapped
        {"opened_at": _utc(2026, 5, 18, 12, 0,  0), "action": "Buy",  "pnl": -5.0, "duration_secs": 30},   # EXTRA
        {"opened_at": _utc(2026, 5, 18, 13, 0,  0), "action": "Buy",  "pnl": -5.0, "duration_secs": 30},   # EXTRA
        {"opened_at": _utc(2026, 5, 18, 14, 0,  0), "action": "Buy",  "pnl": -5.0, "duration_secs": 30},   # EXTRA
    ]
    log_info = {"signal_bar_dedup_skip": 0, "dedup_skip_strategy_ids": set()}
    _, _, unmapped_bt, _ = audit._map_bt_to_live(bt_entries, live_trades, 180)
    # Both BT entries should map to their direction-correct Buy lives,
    # NOT to the close-but-wrong-direction Sell.
    assert len(unmapped_bt) == 0, (
        "BT entries failed to pair with correct-direction live trades — "
        "action-direction guard regression"
    )


# ────────────────────────────────────────────────────────────────────────
# Back-compat — legacy callers without log_info
# ────────────────────────────────────────────────────────────────────────


def test_legacy_call_without_log_info_routes_drift_pattern_to_drift():
    """When log_info is None (legacy callers, unit tests), absence of dedup
    evidence is treated as 'no dedup misfire' — drift label fires."""
    audit = load_post_market_audit_module()
    cat, _ = audit.classify_divergence(
        _strategy_row(85),
        STRATEGY_85_BT_ENTRIES,
        STRATEGY_85_LIVE_TRADES,
        [],
        1,
        # log_info omitted — legacy 5-arg signature
    )
    assert cat == "B_DATA_SOURCE_DRIFT"


def test_legacy_call_without_log_info_still_catches_clustered_extras():
    """Even without log_info, clustered timing alone keeps F_BUG."""
    audit = load_post_market_audit_module()
    cat, _ = audit.classify_divergence(
        _strategy_row(42),
        CLUSTERED_BT_ENTRIES,
        CLUSTERED_LIVE_TRADES,
        [],
        1,
    )
    assert cat == "F_BUG_EXTRA_TRADES"


# ════════════════════════════════════════════════════════════════════════
# #460 — bar-time direction pairing (not positional list-index compare)
# ════════════════════════════════════════════════════════════════════════
#
# The `abs(bt_count - live_count) <= 2` branch used to compare bt_dirs[i] vs
# live_dirs[i] by list position. One legitimately-skipped BT signal shifts
# every later live entry by one index, so same-bar matches get compared
# against the wrong BT entry and read as a direction flip — 12 false
# F_BUG_DIRECTION_MISMATCH on the 2026-06-04 audit. The fix pairs by
# mutual-nearest bar-time and only counts an OPPOSITE-action coincident pair
# as a real flip. The anti-criterion: a genuine flip must STILL be F_BUG.


def test_index_shift_cascade_not_direction_mismatch():
    """ISC-3 — live skips ONE mid-session BT signal; the index shift must not
    cascade into a false F_BUG_DIRECTION_MISMATCH.

    BT [Buy@14:45, Sell@15:00, Buy@15:15, Sell@15:30]; live skips the 14:45
    Buy (in-position re-entry / data-source miss). Positional compare reads
    live[0]=Sell vs bt[0]=Buy, live[1]=Buy vs bt[1]=Sell, live[2]=Sell vs
    bt[2]=Buy → 3 false mismatches. Bar-time pairing maps all three live
    trades to their same-action BT entries, leaving only the 14:45 Buy
    unmapped (a benign missed signal) → B_DATA_SOURCE, zero flips.
    """
    audit = load_post_market_audit_module()
    bt_entries = [
        {"time": _utc(2026, 6, 4, 14, 45), "action": "Buy"},
        {"time": _utc(2026, 6, 4, 15, 0),  "action": "Sell"},
        {"time": _utc(2026, 6, 4, 15, 15), "action": "Buy"},
        {"time": _utc(2026, 6, 4, 15, 30), "action": "Sell"},
    ]
    live_trades = [
        {"opened_at": _utc(2026, 6, 4, 15, 0,  8),  "action": "Sell", "pnl": 10.0, "duration_secs": 200},
        {"opened_at": _utc(2026, 6, 4, 15, 15, 5),  "action": "Buy",  "pnl": 20.0, "duration_secs": 200},
        {"opened_at": _utc(2026, 6, 4, 15, 30, 6),  "action": "Sell", "pnl": 30.0, "duration_secs": 200},
    ]
    cat, explanation = audit.classify_divergence(
        _strategy_row(229), bt_entries, live_trades, [], 1,
        {"dedup_skip_strategy_ids": set()},
    )
    assert cat != "F_BUG_DIRECTION_MISMATCH", f"got {cat}: {explanation}"
    assert cat == "B_DATA_SOURCE", f"got {cat}: {explanation}"


def test_pl229_skip_middle_reentry_not_direction_mismatch():
    """ISC-1 — PL orb sid=229 (2026-06-04). BT [Sell@13:45, Sell@14:00,
    Buy@16:00]; live took the 13:45 Sell and 16:00 Buy but skipped the 14:00
    Sell (already short — backtest fill-model re-entry live does not take).
    Positional: live[1]=Buy vs bt[1]=Sell → false flip. Bar-time pairing
    leaves the 14:00 Sell as a benign unmapped BT signal → B_DATA_SOURCE.
    """
    audit = load_post_market_audit_module()
    bt_entries = [
        {"time": _utc(2026, 6, 4, 13, 45), "action": "Sell"},
        {"time": _utc(2026, 6, 4, 14, 0),  "action": "Sell"},
        {"time": _utc(2026, 6, 4, 16, 0),  "action": "Buy"},
    ]
    live_trades = [
        {"opened_at": _utc(2026, 6, 4, 13, 45, 8), "action": "Sell", "pnl": 40.0, "duration_secs": 8000},
        {"opened_at": _utc(2026, 6, 4, 16, 0,  6), "action": "Buy",  "pnl": 25.0, "duration_secs": 500},
    ]
    cat, explanation = audit.classify_divergence(
        _strategy_row(229), bt_entries, live_trades, [], 1,
        {"dedup_skip_strategy_ids": set()},
    )
    assert cat == "B_DATA_SOURCE", f"got {cat}: {explanation}"


def test_gc205_missed_session_open_not_direction_mismatch():
    """ISC-5 + ISC-4 — GC donchian sid=205 (2026-06-04). BT [Buy@13:30,
    Sell@14:30, Sell@14:45]; live missed the 13:30 session-open Buy (IBKR
    line starvation, #448) and emitted only the two 14:30/14:45 Sells. The
    session-open exemption must key off the MISSED BT signal's 13:30
    timestamp — NOT live_trades[0]=14:30, which the old code tested and which
    is well past the 30-min open window → would have wrongly stayed F_BUG.
    Bar-time pairing maps both live Sells, leaving the 13:30 Buy unmapped
    with no coincident live flip → B_DATA_SOURCE.
    """
    audit = load_post_market_audit_module()
    bt_entries = [
        {"time": _utc(2026, 6, 4, 13, 30), "action": "Buy"},
        {"time": _utc(2026, 6, 4, 14, 30), "action": "Sell"},
        {"time": _utc(2026, 6, 4, 14, 45), "action": "Sell"},
    ]
    live_trades = [
        {"opened_at": _utc(2026, 6, 4, 14, 30, 8), "action": "Sell", "pnl": 15.0, "duration_secs": 400},
        {"opened_at": _utc(2026, 6, 4, 14, 45, 5), "action": "Sell", "pnl": 20.0, "duration_secs": 400},
    ]
    cat, explanation = audit.classify_divergence(
        _strategy_row(205), bt_entries, live_trades, [], 1,
        {"dedup_skip_strategy_ids": set()},
    )
    assert cat == "B_DATA_SOURCE", f"got {cat}: {explanation}"


def test_genuine_opposite_action_flip_remains_f_bug_mid_session():
    """ISC-2 (anti-criterion) — a REAL mid-session direction flip must STILL
    be F_BUG_DIRECTION_MISMATCH. BT [Buy@15:00] vs live [Sell@15:00:10]: a
    time-coincident opposite-action pair. The fix must not mask this.
    """
    audit = load_post_market_audit_module()
    bt_entries = [{"time": _utc(2026, 6, 4, 15, 0), "action": "Buy"}]
    live_trades = [
        {"opened_at": _utc(2026, 6, 4, 15, 0, 10), "action": "Sell", "pnl": -50.0, "duration_secs": 300},
    ]
    cat, explanation = audit.classify_divergence(
        _strategy_row(700), bt_entries, live_trades, [], 1,
        {"dedup_skip_strategy_ids": set()},
    )
    assert cat == "F_BUG_DIRECTION_MISMATCH", f"got {cat}: {explanation}"
    assert "mid-session" in explanation


def test_genuine_flip_near_session_open_is_data_source():
    """ISC-4 — a real opposite-action flip whose BT signal sits inside the
    30-min session-open window is data-source divergence, not an executor
    bug. BT [Sell@13:35] vs live [Buy@13:35:30] → flip detected, but the BT
    signal is 5 min past the 13:30 open → exempted to B_DATA_SOURCE.
    """
    audit = load_post_market_audit_module()
    bt_entries = [{"time": _utc(2026, 6, 4, 13, 35), "action": "Sell"}]
    live_trades = [
        {"opened_at": _utc(2026, 6, 4, 13, 35, 30), "action": "Buy", "pnl": 5.0, "duration_secs": 300},
    ]
    cat, explanation = audit.classify_divergence(
        _strategy_row(701), bt_entries, live_trades, [], 1,
        {"dedup_skip_strategy_ids": set()},
    )
    assert cat == "B_DATA_SOURCE", f"got {cat}: {explanation}"
    assert "session open" in explanation


def test_detect_direction_flips_helper_returns_unmapped_bt_timestamp():
    """detect_direction_flips reports the UNMAPPED BT signal's timestamp so the
    session-open exemption can key off the diverged signal (#460)."""
    audit = load_post_market_audit_module()
    bt_entries = [{"time": _utc(2026, 6, 4, 15, 0), "action": "Buy"}]
    live_trades = [{"opened_at": _utc(2026, 6, 4, 15, 0, 10), "action": "Sell"}]
    flips = audit.detect_direction_flips(bt_entries, live_trades, 180)
    assert len(flips) == 1
    assert flips[0]["bt_action"] == "Buy"
    assert flips[0]["live_action"] == "Sell"
    assert flips[0]["bt_time"] == _utc(2026, 6, 4, 15, 0).replace(tzinfo=None)


def test_detect_direction_flips_ignores_benign_skip():
    """A same-direction skip (no opposite-action coincidence) yields zero flips."""
    audit = load_post_market_audit_module()
    bt_entries = [
        {"time": _utc(2026, 6, 4, 14, 45), "action": "Buy"},
        {"time": _utc(2026, 6, 4, 15, 0),  "action": "Sell"},
    ]
    live_trades = [{"opened_at": _utc(2026, 6, 4, 15, 0, 8), "action": "Sell"}]
    flips = audit.detect_direction_flips(bt_entries, live_trades, 180)
    assert flips == []


def test_detect_direction_flips_same_action_does_not_shadow_real_flip():
    """Tie-break safety — a same-action unmapped BT at the SAME distance as an
    opposite-action unmapped BT must NOT shadow the real flip (false-negative
    guard, Forge audit on #460/#466).

    BT [Buy@15:00, Buy@15:02, Sell@15:02] vs live [Buy@15:00, Buy@15:01].
    _map_bt_to_live maps Buy@15:00↔live[0]; live[1] (Buy@15:01) is left
    unmapped with BOTH Buy@15:02 (same action, dt=60) and Sell@15:02
    (opposite, dt=60) unmapped and equidistant. An action-BLIND nearest pick
    could land on the Buy@15:02 and silently drop the flip. The
    opposite-action filter selects the Sell@15:02 → 1 genuine flip.
    """
    audit = load_post_market_audit_module()
    bt_entries = [
        {"time": _utc(2026, 6, 4, 15, 0),  "action": "Buy"},
        {"time": _utc(2026, 6, 4, 15, 2),  "action": "Buy"},
        {"time": _utc(2026, 6, 4, 15, 2),  "action": "Sell"},
    ]
    live_trades = [
        {"opened_at": _utc(2026, 6, 4, 15, 0, 0), "action": "Buy"},
        {"opened_at": _utc(2026, 6, 4, 15, 1, 0), "action": "Buy"},
    ]
    flips = audit.detect_direction_flips(bt_entries, live_trades, 180)
    assert len(flips) == 1, f"expected the opposite-action flip, got {flips}"
    assert flips[0]["bt_action"] == "Sell"
    assert flips[0]["live_action"] == "Buy"
