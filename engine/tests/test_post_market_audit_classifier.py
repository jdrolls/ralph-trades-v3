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
import sys
import types
from collections import namedtuple
from datetime import date, datetime, timezone
from pathlib import Path

import pandas as pd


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


# namedtuple supports BOTH `.id`/`.strategy_type_id` attributes AND `[0]`/`[1]`
# indexing — the same duck-typed contract SQLAlchemy Row exposes to
# `_strategy_id_of()` / `_strategy_type_of()`. (SimpleNamespace + monkey-patched
# __getitem__ would NOT — Python ignores instance-attribute dunders during
# operator dispatch.) Index [1] = strategy_type_id mirrors the production row
# `s` (the main loop unpacks `sid, stype, instr = s[0], s[1], s[2]`).
_StrategyRow = namedtuple("_StrategyRow", ["id", "strategy_type_id"])


def _strategy_row(strategy_id: int = 85, strategy_type_id: str | None = None):
    """Stand-in for a SQLAlchemy Row — supports `.id`/`[0]` and `.strategy_type_id`/`[1]`.

    `strategy_type_id` defaults to None (NOT drift-prone) so the compound
    action-guard stays OFF unless a test explicitly types the row as a
    DRIFT_PRONE_STRATEGY_TYPES member (e.g. "trend_mtf").
    """
    return _StrategyRow(id=strategy_id, strategy_type_id=strategy_type_id)



def test_generate_signals_excludes_non_entryable_close_window(monkeypatch):
    """#685/#686 — 15:55-16:00 ET signals are not live-entryable missed trades."""
    audit = load_post_market_audit_module()

    idx = pd.DatetimeIndex([
        _utc(2026, 6, 17, 13, 30),
        _utc(2026, 6, 17, 19, 53),
        _utc(2026, 6, 17, 19, 55),
        _utc(2026, 6, 17, 20, 0),
    ])
    df = pd.DataFrame(
        {
            "Open": [1.0, 1.0, 1.0, 1.0],
            "High": [1.0, 1.0, 1.0, 1.0],
            "Low": [1.0, 1.0, 1.0, 1.0],
            "Close": [1.0, 1.0, 1.0, 1.0],
            "Volume": [1, 1, 1, 1],
        },
        index=idx,
    )

    class CloseBoundaryStrategy:
        def generate_signals(self, data, params):
            return pd.DataFrame(
                {
                    "entry_long": [True, False, False, False],
                    "entry_short": [False, True, True, True],
                },
                index=data.index,
            )

    monkeypatch.setattr(audit, "load_combined_data", lambda _symbol, _target_date: df.copy())
    monkeypatch.setitem(
        sys.modules,
        "src.strategies",
        types.SimpleNamespace(get_strategy=lambda _strategy_type_id: CloseBoundaryStrategy()),
    )

    entries, err = audit.generate_signals_for_strategy(
        "trend_mtf",
        "ES.v.0",
        {"base_timeframe": "1m"},
        date(2026, 6, 17),
    )

    assert err is None
    assert entries == [
        {"time": _utc(2026, 6, 17, 13, 30), "action": "Buy"},
        {"time": _utc(2026, 6, 17, 19, 53), "action": "Sell"},
    ]


def test_signal_entryability_uses_bucket_completion_time():
    """#2180: entryability is the executor's / selection mask's entry probe — the 15m
    bucket's backtest scan bar (label + 15m) + one 1m bar. A bar labelled 15:38 ET is
    probed at 15:54 (entryable); 15:39 at 15:55, the RTH entry cutoff (refused)."""
    audit = load_post_market_audit_module()
    from src.live.session import get_session_config

    session = get_session_config()
    assert audit._signal_is_live_entryable(_utc(2026, 6, 17, 19, 38), session, "15m")
    assert not audit._signal_is_live_entryable(_utc(2026, 6, 17, 19, 39), session, "15m")


def test_session_bounds_support_wrap_sessions():
    """ASIA-style start>end sessions span into the next UTC/ET date instead of emptying."""
    audit = load_post_market_audit_module()
    from datetime import time
    from src.live.session import get_session_config

    session = get_session_config(time(19, 0), time(4, 0))
    start, end = audit._session_bounds_utc(date(2026, 6, 17), session)
    assert start < end
    assert str(start).startswith("2026-06-17")
    assert str(end).startswith("2026-06-18")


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
    assert "data-feed drift" in explanation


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
# Corrected #457 — a signal_bar_dedup_skip log is the dedup WORKING, not a
# misfire, so its mere presence must NOT force F_BUG_EXTRA_TRADES.
# ────────────────────────────────────────────────────────────────────────
#
# Pre-#457 this routed distributed-extras strategies to F_BUG whenever the
# executor logged a `signal_bar_dedup_skip: strategy_id=N` line. But that log
# line proves the dedup CAUGHT and SKIPPED a same-bar re-entry — the dedup
# functioning correctly. A genuine dedup MISFIRE surfaces as CLUSTERED extras
# (see test_clustered_extras_remain_classified_as_f_bug_extra_trades), which is
# checked independently. So a churny-but-faithful strategy that logged a
# dedup_skip, with extras distributed within its live envelope, is data-source
# drift (#457, S75 YM ORB — the live-fire false positive that drove this fix).


def test_dedup_skip_log_alone_does_not_force_f_bug():
    """#457 — dedup_skip for this strategy is the dedup WORKING, not a misfire."""
    audit = load_post_market_audit_module()
    log_info = {
        "signal_bar_dedup_skip": 3,
        "dedup_skip_strategy_ids": {85},  # Strategy 85 logged a dedup SKIP (working)
    }
    cat, explanation = audit.classify_divergence(
        _strategy_row(85),
        STRATEGY_85_BT_ENTRIES,
        STRATEGY_85_LIVE_TRADES,
        [],
        1,
        log_info,
    )
    # Extras distributed within the live envelope, no clustering, no flips, no
    # BT signal outside the envelope → drift, despite the dedup_skip log.
    assert cat == "B_DATA_SOURCE_DRIFT", f"got {cat}: {explanation}"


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
# Anti-criterion #3 — unmapped BT OUTSIDE the live envelope → F_BUG (#308/#457)
# ────────────────────────────────────────────────────────────────────────
#
# A BT entry with no live counterpart is a genuine missed signal ONLY when it
# falls outside live's active trading window — live wasn't trading then. Here
# the 19:00 BT Buy lands well after live's last entry (17:30), so live was idle
# when the signal fired → stays loud. (An unmapped BT WITHIN the envelope is
# bar-drift, not a miss — see test_churn_unmapped_bt_inside_envelope_is_drift.)


def test_unmapped_bt_entries_remain_f_bug():
    """Anti-criterion #3 — live missed a BT signal OUTSIDE its trading envelope."""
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
# #457 — the S75 YM ORB false positive (over-firing tight-SL churner)
# ────────────────────────────────────────────────────────────────────────
#
# 14 live > 10 BT on a tight-SL ORB churner. The 14 live entries are on 14
# distinct bars spread across the session (NOT same-bar re-entries). The 2
# unmapped BT entries land in the gaps between live's (more frequent) entries
# — i.e. WITHIN the live trading envelope — which is data-feed bar-drift, not a
# missed signal. The strategy logged a dedup_skip (the dedup WORKING). Pre-#457
# this was loudly mislabeled "dedup misfired"; it must classify as drift.
#
# Compact reproduction: 5 BT Sells, 8 live Sells (over-firing), one BT Sell at
# 14:20 falling in the 14:15→14:30 live gap (unmapped, inside envelope).

_457_BT_ENTRIES = [
    {"time": _utc(2026, 6, 3, 14, 0),  "action": "Sell"},
    {"time": _utc(2026, 6, 3, 14, 20), "action": "Sell"},  # lands in a live gap → unmapped
    {"time": _utc(2026, 6, 3, 14, 30), "action": "Sell"},
    {"time": _utc(2026, 6, 3, 15, 0),  "action": "Sell"},
    {"time": _utc(2026, 6, 3, 16, 0),  "action": "Sell"},
]
_457_LIVE_TRADES = [
    {"opened_at": _utc(2026, 6, 3, 14, 0,  10), "action": "Sell", "pnl": -25.0, "duration_secs": 0},
    {"opened_at": _utc(2026, 6, 3, 14, 15, 0),  "action": "Sell", "pnl": -30.0, "duration_secs": 7},   # EXTRA
    {"opened_at": _utc(2026, 6, 3, 14, 30, 5),  "action": "Sell", "pnl": -25.0, "duration_secs": 21},
    {"opened_at": _utc(2026, 6, 3, 14, 45, 0),  "action": "Sell", "pnl": -30.0, "duration_secs": 18},  # EXTRA
    {"opened_at": _utc(2026, 6, 3, 15, 0,  8),  "action": "Sell", "pnl": -25.0, "duration_secs": 12},
    {"opened_at": _utc(2026, 6, 3, 15, 15, 0),  "action": "Sell", "pnl": -35.0, "duration_secs": 11},  # EXTRA
    {"opened_at": _utc(2026, 6, 3, 15, 45, 0),  "action": "Sell", "pnl": -25.0, "duration_secs": 11},  # EXTRA
    {"opened_at": _utc(2026, 6, 3, 16, 0,  5),  "action": "Sell", "pnl": -35.0, "duration_secs": 10},
]


def test_churn_unmapped_bt_inside_envelope_is_drift():
    """#457 — over-firing churner with a dedup_skip log → drift, not F_BUG."""
    audit = load_post_market_audit_module()
    log_info = {"signal_bar_dedup_skip": 4, "dedup_skip_strategy_ids": {75}}
    cat, explanation = audit.classify_divergence(
        _strategy_row(75),
        _457_BT_ENTRIES,
        _457_LIVE_TRADES,
        [],
        1,
        log_info,
    )
    assert cat == "B_DATA_SOURCE_DRIFT", f"got {cat}: {explanation}"


def test_same_shape_but_unmapped_bt_outside_envelope_stays_f_bug():
    """Anti-regression — move the unmapped BT past the live envelope → loud again."""
    audit = load_post_market_audit_module()
    bt_outside = [e for e in _457_BT_ENTRIES if e["time"] != _utc(2026, 6, 3, 14, 20)]
    bt_outside = bt_outside + [{"time": _utc(2026, 6, 3, 17, 0), "action": "Sell"}]  # after last live (16:00)
    log_info = {"signal_bar_dedup_skip": 4, "dedup_skip_strategy_ids": {75}}
    cat, explanation = audit.classify_divergence(
        _strategy_row(75),
        bt_outside,
        _457_LIVE_TRADES,
        [],
        1,
        log_info,
    )
    assert cat == "F_BUG_EXTRA_TRADES", f"got {cat}: {explanation}"
    assert "outside live envelope" in explanation


def test_count_unmatched_bt_inside_live_envelope_splits_in_vs_out():
    """Helper unit — inside vs outside split on the #457 fixtures."""
    audit = load_post_market_audit_module()
    # 14:20 BT Sell is unmapped and inside the 14:00→16:00 live envelope.
    inside, outside = audit.count_unmatched_bt_inside_live_envelope(
        _457_BT_ENTRIES, _457_LIVE_TRADES, 180
    )
    assert (inside, outside) == (1, 0), f"got inside={inside} outside={outside}"
    # No live trades → every unmapped BT is "outside" (no envelope to be in).
    inside2, outside2 = audit.count_unmatched_bt_inside_live_envelope(
        _457_BT_ENTRIES, [], 180
    )
    assert (inside2, outside2) == (0, len(_457_BT_ENTRIES))


def test_count_compound_coincident_unmapped_distinguishes_isolated_from_compound():
    """Helper unit — isolated unmapped BT (drift) vs coincident-with-extra (compound)."""
    audit = load_post_market_audit_module()
    # #457 fixture: the unmapped 14:20 BT is isolated (nearest unmapped live 14:15
    # is 300s away, > 180s tolerance) → not compound.
    assert audit.count_compound_coincident_unmapped(_457_BT_ENTRIES, _457_LIVE_TRADES, 180) == 0
    # H-2 shape: a missed BT signal with an unmapped live extra 120s away → compound.
    bt = [
        {"time": _utc(2026, 5, 18, 10, 0), "action": "Buy"},
        {"time": _utc(2026, 5, 18, 10, 3), "action": "Buy"},
    ]
    live = [
        {"opened_at": _utc(2026, 5, 18, 10, 2, 0), "action": "Buy", "pnl": -5.0, "duration_secs": 30},
        {"opened_at": _utc(2026, 5, 18, 10, 3, 0), "action": "Buy", "pnl": 50.0, "duration_secs": 100},
        {"opened_at": _utc(2026, 5, 18, 14, 0, 0), "action": "Buy", "pnl": -5.0, "duration_secs": 30},
    ]
    assert audit.count_compound_coincident_unmapped(bt, live, 180) == 1


# ────────────────────────────────────────────────────────────────────────
# #691/#692/#693 — opposite-action compound coincidence is a DRIFT whipsaw,
# not a compound executor bug.
# ────────────────────────────────────────────────────────────────────────
#
# trend_mtf ES.v.0 (razor-edge 1m EMA crossover + 15m HTF filter, confirmed
# IBKR-vs-parquet data drift in #301/#309) whipsaws near a late-session chop.
# On 2026-06-18 seats 210/220/311 each showed BT Buy@19:32 unmapped and a live
# Sell@19:34 extra unmapped — an OPPOSITE-action pair ≈125s apart. #687 capped
# the compound window at 180s but the pair is within 180s, so it still tripped
# F_BUG_EXTRA_TRADES. `_map_bt_to_live` already refuses to pair Buy↔Sell, so
# the compound counter must inherit that same action guard: opposite-action
# coincidence is a direction divergence (owned by detect_direction_flips), not
# a missed-signal + same-direction-extra double-fire.


def test_opposite_action_compound_is_not_counted():
    """Helper unit — an opposite-action unmapped BT↔live coincidence is NOT compound."""
    audit = load_post_market_audit_module()
    # BT Buy@19:32 unmapped, live Sell@19:34 unmapped extra, 122s apart, OPPOSITE action.
    bt = [
        {"time": _utc(2026, 6, 18, 19, 28), "action": "Sell"},
        {"time": _utc(2026, 6, 18, 19, 32), "action": "Buy"},   # no same-action live near → unmapped
    ]
    live = [
        {"opened_at": _utc(2026, 6, 18, 19, 29, 20), "action": "Sell", "pnl": 200.0, "duration_secs": 60},  # maps BT Sell@19:28
        {"opened_at": _utc(2026, 6, 18, 19, 34, 5),  "action": "Sell", "pnl": -487.5, "duration_secs": 60}, # EXTRA, opposite of BT Buy@19:32
    ]
    # same_action_only=True (drift-prone path): the opposite-action pair is skipped → 0.
    assert audit.count_compound_coincident_unmapped(bt, live, 180, same_action_only=True) == 0
    # Default (same_action_only=False): the opposite-action coincidence STILL counts
    # → 1. This is the #700 masking-hole guard — a non-drift strategy keeps the loud
    # compound signature on an opposite-direction over-fire.
    assert audit.count_compound_coincident_unmapped(bt, live, 180) == 1
    # (Same-action compound still counts in both modes — covered by the H-2 competitor
    # shape in test_count_compound_coincident_unmapped_distinguishes_isolated_from_compound;
    # a bare same-action pair within tolerance maps cleanly and is never compound.)


# Real 2026-06-18 Strategy 210 shape (full BT=8 / live=11, base_tf=15m), pulled
# from the live journal + live_positions + the real generate_signals_for_strategy
# backtest. The ONLY compound pair is the opposite-action BT Buy@19:32 ↔ live
# Sell@19:34 whipsaw; extras are distributed (no cluster) and both unmapped BT
# (14:32, 19:32) sit inside the live envelope → must be B_DATA_SOURCE_DRIFT.
_S210_0618_BT = [
    {"time": _utc(2026, 6, 18, 14, 7),  "action": "Sell"},
    {"time": _utc(2026, 6, 18, 14, 16), "action": "Sell"},
    {"time": _utc(2026, 6, 18, 14, 32), "action": "Buy"},   # unmapped, inside envelope (drift)
    {"time": _utc(2026, 6, 18, 16, 54), "action": "Buy"},
    {"time": _utc(2026, 6, 18, 17, 39), "action": "Buy"},
    {"time": _utc(2026, 6, 18, 18, 49), "action": "Sell"},
    {"time": _utc(2026, 6, 18, 19, 28), "action": "Sell"},
    {"time": _utc(2026, 6, 18, 19, 32), "action": "Buy"},   # unmapped; opposite-action whipsaw vs live Sell@19:34
]
_S210_0618_LIVE = [
    {"opened_at": _utc(2026, 6, 18, 13, 37, 13), "action": "Buy",  "pnl": 200.0,  "duration_secs": 600},  # session-open extra
    {"opened_at": _utc(2026, 6, 18, 14, 8,  13), "action": "Sell", "pnl": 200.0,  "duration_secs": 500},
    {"opened_at": _utc(2026, 6, 18, 14, 17, 34), "action": "Sell", "pnl": -487.5, "duration_secs": 1200},
    {"opened_at": _utc(2026, 6, 18, 14, 37, 12), "action": "Sell", "pnl": -487.5, "duration_secs": 1200},
    {"opened_at": _utc(2026, 6, 18, 15, 17, 17), "action": "Buy",  "pnl": -487.5, "duration_secs": 2000},
    {"opened_at": _utc(2026, 6, 18, 15, 54, 15), "action": "Sell", "pnl": -487.5, "duration_secs": 3600},
    {"opened_at": _utc(2026, 6, 18, 16, 55, 15), "action": "Buy",  "pnl": 200.0,  "duration_secs": 2700},
    {"opened_at": _utc(2026, 6, 18, 17, 40, 5),  "action": "Buy",  "pnl": -487.5, "duration_secs": 4000},
    {"opened_at": _utc(2026, 6, 18, 18, 50, 20), "action": "Sell", "pnl": 200.0,  "duration_secs": 2300},
    {"opened_at": _utc(2026, 6, 18, 19, 29, 20), "action": "Sell", "pnl": 200.0,  "duration_secs": 280},
    {"opened_at": _utc(2026, 6, 18, 19, 34, 5),  "action": "Sell", "pnl": -487.5, "duration_secs": 200},  # opposite-action whipsaw extra
]


def test_strategy_210_0618_opposite_action_whipsaw_is_drift():
    """#691 — the real 2026-06-18 S210 shape must be B_DATA_SOURCE_DRIFT, not F_BUG.

    base_tf=15m → tf_minutes=15. Only compound pair is opposite-action
    (BT Buy@19:32 ↔ live Sell@19:34); post-fix it is not counted, no extras are
    clustered, and no unmapped BT is outside the live envelope → drift.
    """
    audit = load_post_market_audit_module()
    log_info = {"signal_bar_dedup_skip": 0, "dedup_skip_strategy_ids": set()}
    cat, explanation = audit.classify_divergence(
        _strategy_row(210, "trend_mtf"),  # confirmed-drift type → action-guard ON
        _S210_0618_BT,
        _S210_0618_LIVE,
        [],
        15,  # base_tf=15m
        log_info,
    )
    assert cat == "B_DATA_SOURCE_DRIFT", f"got {cat}: {explanation}"


def test_same_0618_shape_on_non_drift_type_stays_f_bug():
    """#700 masking-hole guard — the SAME opposite-action over-fire shape on a
    NON-drift strategy type must STILL surface as F_BUG_EXTRA_TRADES.

    The action-guard is scoped to DRIFT_PRONE_STRATEGY_TYPES; for any other type
    a genuine opposite-direction over-fire (e.g. a stale-signal executor bug)
    must not be silently downgraded to drift. Same fixtures as the trend_mtf
    case above, only the strategy_type differs.
    """
    audit = load_post_market_audit_module()
    log_info = {"signal_bar_dedup_skip": 0, "dedup_skip_strategy_ids": set()}
    cat, explanation = audit.classify_divergence(
        _strategy_row(999, "orb"),  # NOT drift-prone → action-guard OFF
        _S210_0618_BT,
        _S210_0618_LIVE,
        [],
        15,
        log_info,
    )
    assert cat == "F_BUG_EXTRA_TRADES", f"got {cat}: {explanation}"
    assert "coincident live extra" in explanation


def test_cluster_straddles_bar_boundary_is_detected():
    """#457 F-1 — a same-bar re-entry burst that STRADDLES a bar boundary must
    still register as a cluster. The prior floor(ts/bar_seconds) bucketing split
    14:00:59 + 14:01:01 into two buckets and missed it; single-linkage catches
    it (2s gap <= 60s bar)."""
    audit = load_post_market_audit_module()
    bt = [{"time": _utc(2026, 5, 18, 14, 0), "action": "Buy"}]  # maps the 14:00:05 entry
    straddle_live = [
        {"opened_at": _utc(2026, 5, 18, 14, 0,  5),  "action": "Buy"},  # mapped
        {"opened_at": _utc(2026, 5, 18, 14, 0,  59), "action": "Buy"},  # EXTRA — bucket 14:00
        {"opened_at": _utc(2026, 5, 18, 14, 1,  1),  "action": "Buy"},  # EXTRA — bucket 14:01 (straddle)
    ]
    assert audit.check_extras_clustered_on_single_bar(straddle_live, bt, 180, 60) is True


def test_cluster_single_linkage_gap_boundary_is_inclusive():
    """Boundary — consecutive extras exactly `bar_seconds` apart are one cluster
    (inclusive `<=`); one second more breaks the chain. Pins the single-linkage
    threshold against a silent `<=`→`<` tightening."""
    audit = load_post_market_audit_module()
    bt = [{"time": _utc(2026, 5, 18, 14, 0), "action": "Buy"}]  # maps the 14:30:00 entry? no — maps nothing here
    # Two extras exactly 60s apart on a 60s bar → still one burst.
    on_edge = [
        {"opened_at": _utc(2026, 5, 18, 14, 0,  5),  "action": "Buy"},  # mapped to bt 14:00
        {"opened_at": _utc(2026, 5, 18, 14, 30, 0),  "action": "Buy"},  # EXTRA
        {"opened_at": _utc(2026, 5, 18, 14, 31, 0),  "action": "Buy"},  # EXTRA exactly 60s later
    ]
    assert audit.check_extras_clustered_on_single_bar(on_edge, bt, 180, 60) is True
    # 61s apart → chain breaks → not a cluster.
    just_over = [
        {"opened_at": _utc(2026, 5, 18, 14, 0,  5),  "action": "Buy"},  # mapped
        {"opened_at": _utc(2026, 5, 18, 14, 30, 0),  "action": "Buy"},  # EXTRA
        {"opened_at": _utc(2026, 5, 18, 14, 31, 1),  "action": "Buy"},  # EXTRA 61s later
    ]
    assert audit.check_extras_clustered_on_single_bar(just_over, bt, 180, 60) is False


def test_straddle_burst_classifies_as_f_bug_despite_dedup_skip_log():
    """#457 F-1/F-2 — a real dedup misfire that straddles a bar boundary stays
    LOUD even though the strategy ALSO logged a dedup_skip. Proves retiring the
    skip-log gate did not make a boundary-straddling misfire silent."""
    audit = load_post_market_audit_module()
    bt = [{"time": _utc(2026, 5, 18, 14, 0), "action": "Buy"}]
    burst_live = [
        {"opened_at": _utc(2026, 5, 18, 14, 0,  5),  "action": "Buy", "pnl": 50.0, "duration_secs": 100},  # mapped
        {"opened_at": _utc(2026, 5, 18, 14, 0,  58), "action": "Buy", "pnl": -5.0, "duration_secs": 5},    # EXTRA
        {"opened_at": _utc(2026, 5, 18, 14, 1,  1),  "action": "Buy", "pnl": -5.0, "duration_secs": 5},    # EXTRA (straddle)
        {"opened_at": _utc(2026, 5, 18, 14, 1,  3),  "action": "Buy", "pnl": -5.0, "duration_secs": 5},    # EXTRA
    ]
    log_info = {"signal_bar_dedup_skip": 2, "dedup_skip_strategy_ids": {77}}
    cat, explanation = audit.classify_divergence(
        _strategy_row(77), bt, burst_live, [], 1, log_info,
    )
    assert cat == "F_BUG_EXTRA_TRADES", f"got {cat}: {explanation}"
    assert "clustered" in explanation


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
    # Pin the COMPOUND path specifically — "unmapped BT" alone also appears in
    # the outside-envelope reason, so assert the coincident-extra fragment too.
    assert "coincident live extra" in explanation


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


def test_plateau_tiebreak_keeps_temporally_nearest_bt():
    """#719 — one fill inside two same-direction BT windows must map to the
    TEMPORALLY NEAREST bt, not the first-indexed one.

    `_lag_interval_distance` is FLAT (returns 0) across the whole [0, lag]
    plateau, so a single fill landing inside both bt[0]'s and bt[1]'s expected
    fill interval scores dt=0 against BOTH. The pre-#719 strict `<` tie-break
    kept the first-indexed bt (bt[0]); the raw-|delta| secondary key keeps the
    nearer one (bt[1]).

    Setup (expected_lag=300s, tol=60s):
      bt[0] Buy @10:00:00, bt[1] Buy @10:02:00 (120s apart, < lag)
      live  Buy @10:02:30 → +150s from bt[0] (dt=0, raw=150)
                          → +30s  from bt[1] (dt=0, raw=30)  ← nearest
    Expect: mapped_bt={1}, unmapped_bt={0}. Pre-#719 produced the inverse.
    """
    audit = load_post_market_audit_module()
    bt_entries = [
        {"time": _utc(2026, 5, 18, 10, 0, 0), "action": "Buy"},
        {"time": _utc(2026, 5, 18, 10, 2, 0), "action": "Buy"},
    ]
    live_trades = [
        {"opened_at": _utc(2026, 5, 18, 10, 2, 30), "action": "Buy"},
    ]
    mapped_bt, mapped_live, unmapped_bt, _ = audit._map_bt_to_live(
        bt_entries, live_trades, 60, expected_lag_secs=300
    )
    assert mapped_bt == {1}, (
        f"plateau tie-break kept the wrong bt: mapped_bt={mapped_bt} "
        "(expected {1} — the temporally nearest bt)"
    )
    assert unmapped_bt == {0}, f"unmapped_bt={unmapped_bt} (expected {0})"
    assert mapped_live == {0}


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


# ────────────────────────────────────────────────────────────────────────
# #683 — compound-coincidence window must be ABSOLUTE, not 3×base_tf
# ────────────────────────────────────────────────────────────────────────
#
# S210 (trend_mtf ES.v.0, base_tf=15m) over-fired 12 live vs 6 BT on
# 2026-06-17. With tf_minutes_val=15 the mapping/timing tolerance is
# 2700s (45 min); count_compound_coincident_unmapped found 2 unmapped BT
# (the 13:45 Sell and 16:17 Buy) each with an unmapped live extra within
# that 45-min window (804s and 208s away) → F_BUG_EXTRA_TRADES. Those are
# data-feed drift, not compound executor badness: the sibling S311 (SAME
# strategy/instrument, 1m base_tf, MORE extras — 15) correctly read
# B_DATA_SOURCE_DRIFT because its 3-min window did not catch the density.
# execution_verify rated S210 execution_verified (T1_rate=0.957). The
# absolute 180s compound window collapses both density coincidences while
# preserving genuine same-instant compounds (below).
#
# The 6 BT entries are the exact output of generate_signals_for_strategy on
# dora's prod parquet for 2026-06-17 (the 6th is the 17:41 Sell, which maps
# to live 17:42:49 and is NOT a compound). The 12 live rows are the exact
# live_positions for live_strategy_id=210.

_S210_BT_ENTRIES = [
    {"time": _utc(2026, 6, 17, 13, 30), "action": "Buy"},
    {"time": _utc(2026, 6, 17, 13, 45), "action": "Sell"},
    {"time": _utc(2026, 6, 17, 15, 17), "action": "Sell"},
    {"time": _utc(2026, 6, 17, 16, 13), "action": "Buy"},
    {"time": _utc(2026, 6, 17, 16, 17), "action": "Buy"},
    {"time": _utc(2026, 6, 17, 17, 41), "action": "Sell"},
]
_S210_LIVE_TRADES = [
    {"opened_at": _utc(2026, 6, 17, 13, 31, 32), "action": "Buy"},
    {"opened_at": _utc(2026, 6, 17, 13, 58, 24), "action": "Buy"},
    {"opened_at": _utc(2026, 6, 17, 14, 35, 14), "action": "Buy"},
    {"opened_at": _utc(2026, 6, 17, 15, 18, 22), "action": "Sell"},
    {"opened_at": _utc(2026, 6, 17, 16, 14, 13), "action": "Buy"},
    {"opened_at": _utc(2026, 6, 17, 16, 20, 28), "action": "Buy"},
    {"opened_at": _utc(2026, 6, 17, 16, 41, 22), "action": "Buy"},
    {"opened_at": _utc(2026, 6, 17, 17, 42, 49), "action": "Sell"},
    {"opened_at": _utc(2026, 6, 17, 17, 53, 36), "action": "Sell"},
    {"opened_at": _utc(2026, 6, 17, 18, 2, 19),  "action": "Buy"},
    {"opened_at": _utc(2026, 6, 17, 18, 39, 46), "action": "Sell"},
    {"opened_at": _utc(2026, 6, 17, 18, 58, 20), "action": "Buy"},
]


def test_s210_15m_drift_not_compound_f_bug():
    """#683 real-data regression — S210 15m base_tf must classify as DRIFT."""
    audit = load_post_market_audit_module()
    # Pre-cap density evidence: the 45-min mapping window finds 2 compounds…
    # (this test exercises the #687 window-cap mechanism with the default
    # action-unguarded counter — strategy 210 row is untyped, so the #700
    # action-guard stays OFF here; the cap alone collapses both coincidences.)
    assert audit.count_compound_coincident_unmapped(
        _S210_BT_ENTRIES, _S210_LIVE_TRADES, 15 * 60 * 3
    ) == 2
    # …the absolute 180s window collapses both (804s and 208s gaps).
    assert audit.count_compound_coincident_unmapped(
        _S210_BT_ENTRIES, _S210_LIVE_TRADES, 180
    ) == 0
    # End-to-end: classify_divergence at tf=15 now reads benign drift.
    cat, explanation = audit.classify_divergence(
        _strategy_row(210), _S210_BT_ENTRIES, _S210_LIVE_TRADES, [], 15, None
    )
    assert cat == "B_DATA_SOURCE_DRIFT", f"got {cat}: {explanation}"


def test_genuine_tight_compound_on_high_tf_still_f_bug():
    """Anti-regression — a REAL same-instant compound on a 15m strategy stays loud.

    The cap bounds the window, it does not disable the signature. A missed BT
    signal with an unmapped live extra 60s away (well inside the 180s absolute
    window) is genuine compound badness and must still fire F_BUG even on a
    15m base_tf, where the bar-scaled tolerance would otherwise be 2700s.
    """
    audit = load_post_market_audit_module()
    bt_entries = [
        {"time": _utc(2026, 6, 17, 14, 0), "action": "Buy"},   # missed (extra 60s away)
        {"time": _utc(2026, 6, 17, 14, 3), "action": "Buy"},   # real match
    ]
    live_trades = [
        {"opened_at": _utc(2026, 6, 17, 14, 2, 0), "action": "Buy"},   # EXTRA — 60s from missed 14:00
        {"opened_at": _utc(2026, 6, 17, 14, 3, 0), "action": "Buy"},   # mapped to 14:03
        {"opened_at": _utc(2026, 6, 17, 15, 0, 0), "action": "Buy"},   # EXTRA (far)
        {"opened_at": _utc(2026, 6, 17, 16, 0, 0), "action": "Buy"},   # EXTRA (far)
        {"opened_at": _utc(2026, 6, 17, 17, 0, 0), "action": "Buy"},   # EXTRA (far)
    ]
    # Even at 15m base_tf, the 180s-capped window keeps the 60s compound.
    assert audit.count_compound_coincident_unmapped(
        bt_entries, live_trades, 180
    ) == 1
    cat, explanation = audit.classify_divergence(
        _strategy_row(999), bt_entries, live_trades, [], 15, None
    )
    assert cat == "F_BUG_EXTRA_TRADES", f"got {cat}: {explanation}"
    assert "coincident live extra" in explanation


# ---------------------------------------------------------------------------
# #694 — executor direction-fidelity gate. A BT-vs-live direction flip is only
# an executor bug when the actual FILL direction (live_positions.quantity sign)
# differs from the strategy's nearest EMITTED direction (signal_emit log) — two
# INDEPENDENT sources. When every flipped fill matches its nearest emit
# (executor faithful), a mid-session flip is upstream signal/data drift
# (RTY.v.0 orb, the #366 41%-bar-drift class) → B_DATA_SOURCE_DRIFT. Fail LOUD
# on absent emit data, no nearby emit, or any fill whose direction differs from
# its nearest emit (a real executor-side flip; the #700 masking-hole guard).
# NB: emit-vs-fill, NOT signal_emit-vs-executing_signal (both echo the same
# signal dict → a vacuous self-comparison; #694 cross-vendor catch).
# ---------------------------------------------------------------------------

def test_694_drift_flip_with_faithful_executor_is_data_source_drift():
    """#694 — strategy 319 orb RTY.v.0: a mid-session BT-vs-live flip where the
    flipped live FILL (Sell) matches the strategy's nearest emitted direction
    (Sell) is data-source drift (BT computed Buy on drifted bars), not an
    executor bug."""
    audit = load_post_market_audit_module()
    bt_entries = [{"time": _utc(2026, 6, 18, 15, 0), "action": "Buy"}]
    live_trades = [
        {"opened_at": _utc(2026, 6, 18, 15, 0, 10), "action": "Sell", "pnl": -30.0, "duration_secs": 90},
    ]
    # The strategy emitted Sell ~5s before the fill; executor filled Sell.
    log_info = {
        "dedup_skip_strategy_ids": set(),
        "signal_emit_events_by_strategy": {
            319: [(datetime(2026, 6, 18, 15, 0, 5), "Sell")],
        },
    }
    cat, explanation = audit.classify_divergence(
        _strategy_row(319), bt_entries, live_trades, [], 1, log_info,
    )
    assert cat == "B_DATA_SOURCE_DRIFT", f"got {cat}: {explanation}"
    assert "executor faithful" in explanation


def test_694_direction_flip_with_executor_side_flip_stays_f_bug():
    """Masking-hole guard (#700) — the strategy EMITTED Buy but the FILL is Sell
    (executor sent the wrong side). The fill's direction differs from its
    nearest emit → a real executor-side flip → must STAY
    F_BUG_DIRECTION_MISMATCH."""
    audit = load_post_market_audit_module()
    bt_entries = [{"time": _utc(2026, 6, 18, 15, 0), "action": "Buy"}]
    live_trades = [
        {"opened_at": _utc(2026, 6, 18, 15, 0, 10), "action": "Sell", "pnl": -30.0, "duration_secs": 90},
    ]
    # Strategy emitted Buy (matches BT) but the broker fill is Sell → executor flip.
    log_info = {
        "dedup_skip_strategy_ids": set(),
        "signal_emit_events_by_strategy": {
            319: [(datetime(2026, 6, 18, 15, 0, 5), "Buy")],
        },
    }
    cat, explanation = audit.classify_divergence(
        _strategy_row(319), bt_entries, live_trades, [], 1, log_info,
    )
    assert cat == "F_BUG_DIRECTION_MISMATCH", f"got {cat}: {explanation}"
    assert "mid-session" in explanation


def test_694_direction_flip_no_nearby_emit_stays_f_bug():
    """Fail-loud — the flipped fill has NO emit within tolerance to validate
    against (truncated/partial journal) → cannot prove fidelity → keep
    F_BUG_DIRECTION_MISMATCH."""
    audit = load_post_market_audit_module()
    bt_entries = [{"time": _utc(2026, 6, 18, 15, 0), "action": "Buy"}]
    live_trades = [
        {"opened_at": _utc(2026, 6, 18, 15, 0, 10), "action": "Sell", "pnl": -30.0, "duration_secs": 90},
    ]
    # Only emit is hours away — outside the timing tolerance (180s at tf=1).
    log_info = {
        "dedup_skip_strategy_ids": set(),
        "signal_emit_events_by_strategy": {
            319: [(datetime(2026, 6, 18, 19, 0, 0), "Sell")],
        },
    }
    cat, explanation = audit.classify_divergence(
        _strategy_row(319), bt_entries, live_trades, [], 1, log_info,
    )
    assert cat == "F_BUG_DIRECTION_MISMATCH", f"got {cat}: {explanation}"


def test_694_direction_flip_no_log_info_stays_f_bug():
    """Fail-loud — log_info=None (no journal at all) → keep F_BUG."""
    audit = load_post_market_audit_module()
    bt_entries = [{"time": _utc(2026, 6, 18, 15, 0), "action": "Buy"}]
    live_trades = [
        {"opened_at": _utc(2026, 6, 18, 15, 0, 10), "action": "Sell", "pnl": -30.0, "duration_secs": 90},
    ]
    cat, explanation = audit.classify_divergence(
        _strategy_row(319), bt_entries, live_trades, [], 1, None,
    )
    assert cat == "F_BUG_DIRECTION_MISMATCH", f"got {cat}: {explanation}"


def test_694_helper_live_fill_matches_nearest_emit():
    """The fidelity helper picks the NEAREST emit and compares its action to the
    fill — not 'any same-action emit'. A nearer opposite-action emit (the
    producer of an executor flip) must win over a farther same-action emit."""
    audit = load_post_market_audit_module()
    # Faithful: nearest emit (5s) is Sell, fill Sell → True.
    assert audit._live_fill_matches_nearest_emit(
        _utc(2026, 6, 18, 15, 0, 10), "Sell",
        [(datetime(2026, 6, 18, 15, 0, 5), "Sell"),
         (datetime(2026, 6, 18, 14, 30, 0), "Buy")],
        180,
    ) is True
    # Executor flip: nearest emit (5s) is Buy, fill Sell → False even though a
    # farther Sell emit exists.
    assert audit._live_fill_matches_nearest_emit(
        _utc(2026, 6, 18, 15, 0, 10), "Sell",
        [(datetime(2026, 6, 18, 15, 0, 5), "Buy"),
         (datetime(2026, 6, 18, 14, 50, 0), "Sell")],
        180,
    ) is False
    # No emit within tolerance → False (caller fails loud).
    assert audit._live_fill_matches_nearest_emit(
        _utc(2026, 6, 18, 15, 0, 10), "Sell",
        [(datetime(2026, 6, 18, 19, 0, 0), "Sell")],
        180,
    ) is False
