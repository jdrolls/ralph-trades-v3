"""#1170 — the near-open data-source-phase reclassifier must (a) reclassify a first-bucket
F_BUG_PHANTOM_TRADES to B_DATA_SOURCE ONLY when the backtest's raw pre-filter signals carried an
actionable entry within ±1 base_tf bucket of the live entry (POSITIVE evidence of a live-vs-audit
bar-source phase shift), and (b) keep EVERY other case fully visible as F_BUG: a genuine phantom
with no nearby raw signal, an intraday entry, a mixed set, an entry_suspect fill, an
uncomputable raw signal (fetcher None), and any non-phantom category. This is the money-path
anti-masking fixture — reclassification requires evidence, never timing alone (Cato REQUEST_CHANGES
on the prior timing-only revision, PR #1172).

Run under the engine venv (imports src.live.session via the audit module):
    engine/.venv/bin/python -m pytest scripts/__tests__/test_1170_nearopen_datasource_reclassify.py -q
"""
import importlib.util
import os
import sys
from datetime import date

import pandas as pd

_HERE = os.path.dirname(__file__)
_SCRIPTS = os.path.abspath(os.path.join(_HERE, ".."))
sys.path.insert(0, _SCRIPTS)
sys.path.insert(0, os.path.abspath(os.path.join(_SCRIPTS, "..", "engine")))

_spec = importlib.util.spec_from_file_location("pma", os.path.join(_SCRIPTS, "post_market_audit.py"))
pma = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pma)

# strategy tuple indices used: [8]=session_start, [9]=session_end, [10]=trading_days.
# None session_start → 09:30 ET default = 13:30 UTC on 2026-07-21 (EDT). base_tf 5m → first
# bucket [13:30, 13:35). A signal_close entry at 13:30:21 → signal bar label 13:25; ±1 bucket
# nearby window = [13:20, 13:30].
STRAT_RTH = (431, "bb_squeeze", "MYM.v.0", "{}", "SimRalph-33", 2.0, 500.0, 2500.0, None, None, None)
DATE = date(2026, 7, 21)
BASE_TF = "5m"


def _trade(opened_at, suspect=False, pnl=50.0):
    return {"opened_at": opened_at, "entry_suspect": suspect, "pnl": pnl}


def _raw(*times):
    return lambda: pd.DatetimeIndex([pd.Timestamp(t) for t in times])


def _raw_none():
    return None


def _boom():  # a fetcher that must never be invoked when the cheap gates fail
    raise AssertionError("raw_signal_fetcher must not be called when cheap gates fail")


# #2180: live's own signal bar comes from its live_signal_decisions receipt (candidate_time =
# the executor's emitted _bar_time). Default: the in-session 13:25 bucket (entry probe 13:31).
_LIVE_1325 = [{"candidate_time": pd.Timestamp("2026-07-21 13:25:00"), "action": "Buy"}]
_DEFAULT = object()


def _call(cat, expl, trades, fetcher, receipts=_DEFAULT, mtf=False):
    receipts = _LIVE_1325 if receipts is _DEFAULT else receipts
    return pma.reclassify_nearopen_datasource_phantom(
        cat, expl, trades, STRAT_RTH, DATE, BASE_TF, fetcher,
        live_signal_receipts=receipts, multi_timeframe=mtf)


def test_nearopen_with_nearby_raw_reclassified():
    # The #1170 receipt: raw backtest signal one bucket early (13:20), live entered 13:30 bucket.
    cat, expl = _call("F_BUG_PHANTOM_TRADES", "1 live trades with 0 BT signals",
                      [_trade("2026-07-21 13:30:21.669276")], _raw("2026-07-21 13:20:00"))
    assert cat == "B_DATA_SOURCE"
    assert "#1170" in expl and "F_BUG_PHANTOM_TRADES" in expl


def test_raw_one_bucket_late_still_nearby():
    # Raw signal at 13:30 vs signal bar label 13:25 = 1 bucket → still within tolerance.
    cat, _ = _call("F_BUG_PHANTOM_TRADES", "x", [_trade("2026-07-21 13:30:21.669276")],
                   _raw("2026-07-21 13:30:00"))
    assert cat == "B_DATA_SOURCE"


def test_raw_two_buckets_away_stays_fbug():
    # Raw at 13:15 vs label 13:25 = 10min > 1 bucket → NOT nearby → genuine phantom stays loud.
    cat, expl = _call("F_BUG_PHANTOM_TRADES", "y", [_trade("2026-07-21 13:30:21.669276")],
                      _raw("2026-07-21 13:15:00"))
    assert cat == "F_BUG_PHANTOM_TRADES" and expl == "y"


def test_nearopen_no_raw_signal_stays_fbug():
    # A genuine phantom: no backtest signal anywhere near → must stay F_BUG.
    cat, _ = _call("F_BUG_PHANTOM_TRADES", "z", [_trade("2026-07-21 13:30:21.669276")],
                   _raw("2026-07-21 11:00:00"))
    assert cat == "F_BUG_PHANTOM_TRADES"


def test_fetcher_none_stays_fbug():
    # Cannot recompute raw signals (MTF / data error) → fail loud, keep F_BUG.
    cat, _ = _call("F_BUG_PHANTOM_TRADES", "z", [_trade("2026-07-21 13:30:21.669276")], _raw_none)
    assert cat == "F_BUG_PHANTOM_TRADES"


def test_fetcher_empty_stays_fbug():
    cat, _ = _call("F_BUG_PHANTOM_TRADES", "z", [_trade("2026-07-21 13:30:21.669276")], _raw())
    assert cat == "F_BUG_PHANTOM_TRADES"


def test_intraday_stays_fbug_and_fetcher_not_called():
    # Entry past the first bucket → gate (d) fails BEFORE the recompute; _boom proves laziness.
    cat, expl = _call("F_BUG_PHANTOM_TRADES", "intraday", [_trade("2026-07-21 14:16:54.757081")], _boom)
    assert cat == "F_BUG_PHANTOM_TRADES" and expl == "intraday"


def test_mixed_open_and_intraday_stays_fbug():
    cat, _ = _call("F_BUG_PHANTOM_TRADES", "x",
                   [_trade("2026-07-21 13:30:21.669276"), _trade("2026-07-21 14:16:54.757081")], _boom)
    assert cat == "F_BUG_PHANTOM_TRADES"


def test_entry_suspect_stays_fbug_and_fetcher_not_called():
    cat, _ = _call("F_BUG_PHANTOM_TRADES", "x",
                   [_trade("2026-07-21 13:30:21.669276", suspect=True)], _boom)
    assert cat == "F_BUG_PHANTOM_TRADES"


def test_exactly_at_open_with_nearby_raw_reclassified():
    # Fill stamped exactly at the open (13:30:00) → label 13:25; raw at 13:25 = on-time.
    cat, _ = _call("F_BUG_PHANTOM_TRADES", "x", [_trade("2026-07-21 13:30:00.000000")],
                   _raw("2026-07-21 13:25:00"))
    assert cat == "B_DATA_SOURCE"


def test_bucket_upper_bound_exclusive_stays_fbug():
    # Entry at exactly session_start + base_tf (13:35) is the NEXT bucket → gate (d) fails.
    cat, _ = _call("F_BUG_PHANTOM_TRADES", "x", [_trade("2026-07-21 13:35:00.000000")], _boom)
    assert cat == "F_BUG_PHANTOM_TRADES"


def test_non_phantom_category_untouched():
    for c in ("F_BUG_EXTRA_TRADES", "F_BUG_DIRECTION_MISMATCH", "A_MATCH", "B_DATA_SOURCE"):
        cat, expl = _call(c, "note", [_trade("2026-07-21 13:30:21.669276")], _boom)
        assert cat == c and expl == "note", f"{c} must not be touched"


def test_empty_live_trades_untouched():
    cat, expl = _call("F_BUG_PHANTOM_TRADES", "note", [], _boom)
    assert cat == "F_BUG_PHANTOM_TRADES" and expl == "note"


# ---------------------------------------------------------------------------
# #2180 (Sol r2): live's OWN signal bar must be entryable; unknown → fail loud.
# ---------------------------------------------------------------------------


def test_sol_live_entered_masked_pre_session_bar_stays_fbug():
    """Live entered ON the pre-session 13:20 bar (the catch-up came back): a nearby raw 13:20
    signal must not excuse it."""
    from src.live.session import get_session_config

    assert not pma._signal_is_live_entryable(pd.Timestamp("2026-07-21 13:20"), get_session_config(), "5m")
    cat, expl = _call("F_BUG_PHANTOM_TRADES", "phantom", [_trade("2026-07-21 13:30:21")],
                      _raw("2026-07-21 13:20:00"),
                      receipts=[{"candidate_time": pd.Timestamp("2026-07-21 13:20:00"), "action": "Buy"}])
    assert cat == "F_BUG_PHANTOM_TRADES" and expl == "phantom"


def test_no_receipt_stays_fbug():
    for receipts in (None, []):
        cat, _ = _call("F_BUG_PHANTOM_TRADES", "x", [_trade("2026-07-21 13:30:21")], _boom, receipts=receipts)
        assert cat == "F_BUG_PHANTOM_TRADES"


def test_unknown_multi_timeframe_stays_fbug():
    cat, _ = _call("F_BUG_PHANTOM_TRADES", "x", [_trade("2026-07-21 13:30:21")], _boom, mtf=None)
    assert cat == "F_BUG_PHANTOM_TRADES"


def test_receipt_after_fill_or_too_old_is_not_live_evidence():
    late = [{"candidate_time": pd.Timestamp("2026-07-21 13:31:00"), "action": "Buy"}]
    old = [{"candidate_time": pd.Timestamp("2026-07-21 12:40:00"), "action": "Buy"}]
    for receipts in (late, old):
        cat, _ = _call("F_BUG_PHANTOM_TRADES", "x", [_trade("2026-07-21 13:30:21")], _boom, receipts=receipts)
        assert cat == "F_BUG_PHANTOM_TRADES"


def test_latest_matching_receipt_is_the_live_signal_bar():
    """The latest same-action receipt at/before the fill wins: an older masked receipt does not
    taint an in-session one, and an opposite-action in-session receipt is not evidence."""
    trade = dict(_trade("2026-07-21 13:30:21"), action="Buy")
    mixed = [{"candidate_time": pd.Timestamp("2026-07-21 13:20:00"), "action": "Buy"},
             {"candidate_time": pd.Timestamp("2026-07-21 13:25:00"), "action": "Buy"}]
    cat, _ = _call("F_BUG_PHANTOM_TRADES", "x", [trade], _raw("2026-07-21 13:20:00"), receipts=mixed)
    assert cat == "B_DATA_SOURCE"
    wrong_side = [{"candidate_time": pd.Timestamp("2026-07-21 13:20:00"), "action": "Buy"},
                  {"candidate_time": pd.Timestamp("2026-07-21 13:25:00"), "action": "Sell"}]
    cat, _ = _call("F_BUG_PHANTOM_TRADES", "x", [trade], _boom, receipts=wrong_side)
    assert cat == "F_BUG_PHANTOM_TRADES"
