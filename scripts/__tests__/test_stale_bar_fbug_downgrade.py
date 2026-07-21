"""#1156 — the stale-bar F_ downgrade must (a) neutralize false bar-derived BUG verdicts on
stale bars, (b) leave a real bar-derived bug on FRESH bars fully visible as F_BUG, and (c) never
touch non-bar-derived F_ categories or non-F verdicts. This is the money-path anti-masking fixture.

Run under the engine venv (imports src.database via the audit module):
    engine/.venv/bin/python -m pytest scripts/__tests__/test_stale_bar_fbug_downgrade.py -q
"""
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

# A strategy tuple only needs index [2] (instrument) for the real freshness_fn; the fake
# freshness_fn ignores it entirely. Use a minimal stand-in.
STRAT = (123, "orb", "GC.FUT", "{}", "SimRalph-1")
DATE = None  # unused by the fake freshness_fn


def _fresh(_s, _d):
    return "fresh", "ok"


def _stale(_s, _d):
    return "stale", "DEGRADED:prior-session bars"


def _unknown(_s, _d):
    return "unknown", "data_load_failed:OSError"


def test_real_phantom_on_fresh_bars_stays_fbug():
    # THE anti-masking guarantee: a genuine bar-derived bug on FRESH bars must survive.
    cat, expl = pma.downgrade_signal_divergence_on_stale_bars(
        "F_BUG_PHANTOM_TRADES", "3 live trades with 0 BT signals", STRAT, DATE, freshness_fn=_fresh
    )
    assert cat == "F_BUG_PHANTOM_TRADES"
    assert expl == "3 live trades with 0 BT signals"


def test_phantom_on_stale_bars_downgraded():
    cat, expl = pma.downgrade_signal_divergence_on_stale_bars(
        "F_BUG_PHANTOM_TRADES", "3 live trades with 0 BT signals", STRAT, DATE, freshness_fn=_stale
    )
    assert cat == "G_DATA_QUALITY_DEGRADED"
    assert "BARS STALE" in expl and "F_BUG_PHANTOM_TRADES" in expl


def test_extra_and_direction_on_stale_bars_downgraded():
    for f in ("F_BUG_EXTRA_TRADES", "F_BUG_DIRECTION_MISMATCH"):
        cat, _ = pma.downgrade_signal_divergence_on_stale_bars(f, "x", STRAT, DATE, freshness_fn=_stale)
        assert cat == "G_DATA_QUALITY_DEGRADED", f"{f} should downgrade on stale bars"


def test_unknown_freshness_not_downgraded():
    # Unreadable parquet must stay visible as the original verdict, not be silently degraded.
    cat, _ = pma.downgrade_signal_divergence_on_stale_bars(
        "F_BUG_PHANTOM_TRADES", "x", STRAT, DATE, freshness_fn=_unknown
    )
    assert cat == "F_BUG_PHANTOM_TRADES"


def test_non_bar_derived_fbug_never_downgraded_even_on_stale():
    # These come from non-bar checks (copy-trade P&L, account routing, DB fills, races) — stale
    # IBKR bars are irrelevant to them, so they must NOT be downgraded.
    for f in (
        "F_COPY_TRADE_PNL_DIVERGENCE",
        "F_BUG_ACCOUNT_COLLISION",
        "F_BUG_PHANTOM_DB_FILL",
        "F_BUG_RACE_FILL_MISS",
    ):
        cat, _ = pma.downgrade_signal_divergence_on_stale_bars(f, "x", STRAT, DATE, freshness_fn=_stale)
        assert cat == f, f"{f} is not bar-derived and must not be downgraded"


def test_non_f_categories_untouched():
    for c in ("A_MATCH", "B_DATA_SOURCE", "D_RISK_GATE", "G_DATA_QUALITY_DEGRADED"):
        cat, expl = pma.downgrade_signal_divergence_on_stale_bars(c, "note", STRAT, DATE, freshness_fn=_stale)
        assert cat == c and expl == "note"
