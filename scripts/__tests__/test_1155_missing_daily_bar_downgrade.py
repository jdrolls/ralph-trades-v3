"""#1155 — a MISSING day-of daily-bar parquet makes the --run-backtests counterfactual invalid
(synthetic BT=0), so a faithful live trade reads as a phantom/extra/direction bug. The downgrade
must (a) neutralize those false bar-derived BUG verdicts when the daily bar is absent, (b) leave a
real bar-derived bug fully visible as F_BUG when the daily bar is present, and (c) never touch
non-bar-derived F_ categories or non-F verdicts. This is the complement to #1156 (which handles
STALE bars); #1155 handles MISSING bars — the hole where load_combined_data()'s stitched-cache
fallback reads 'fresh' so #1156 never fires.

Run under the engine venv (imports src.database via the audit module):
    engine/.venv/bin/python -m pytest scripts/__tests__/test_1155_missing_daily_bar_downgrade.py -q
"""
import datetime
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

# A strategy tuple only needs index [2] (instrument) for the real presence_fn.
STRAT = (372, "stoch_pop", "NQ.v.0", "{}", "SimRalph-1")
DATE = datetime.date(2026, 7, 20)


def _present(_s, _d):
    return True, "ok"


def _missing(_s, _d):
    return False, "no daily-bar export for NQ on 20260720"


# ---- downgrade behavior (fake presence_fn) ----

def test_real_phantom_with_daily_bar_present_stays_fbug():
    # THE anti-masking guarantee: a genuine bar-derived bug with the daily bar PRESENT must survive.
    cat, expl = pma.downgrade_signal_divergence_on_missing_daily_bar(
        "F_BUG_PHANTOM_TRADES", "3 live trades with 0 BT signals", STRAT, DATE, presence_fn=_present
    )
    assert cat == "F_BUG_PHANTOM_TRADES"
    assert expl == "3 live trades with 0 BT signals"


def test_phantom_with_missing_daily_bar_downgraded():
    cat, expl = pma.downgrade_signal_divergence_on_missing_daily_bar(
        "F_BUG_PHANTOM_TRADES", "3 live trades with 0 BT signals", STRAT, DATE, presence_fn=_missing
    )
    assert cat == "G_DATA_QUALITY_DEGRADED"
    assert "DAILY BAR MISSING" in expl and "F_BUG_PHANTOM_TRADES" in expl


def test_extra_and_direction_with_missing_daily_bar_downgraded():
    for f in ("F_BUG_EXTRA_TRADES", "F_BUG_DIRECTION_MISMATCH"):
        cat, _ = pma.downgrade_signal_divergence_on_missing_daily_bar(
            f, "x", STRAT, DATE, presence_fn=_missing
        )
        assert cat == "G_DATA_QUALITY_DEGRADED", f


def test_non_bar_derived_f_not_downgraded_even_when_missing():
    # F_COPY_TRADE_PNL_DIVERGENCE / F_BUG_ACCOUNT_COLLISION / F_BUG_PHANTOM_DB_FILL /
    # F_BUG_RACE_FILL_MISS come from non-bar checks — a missing daily bar must NOT hide them.
    for f in ("F_COPY_TRADE_PNL_DIVERGENCE", "F_BUG_ACCOUNT_COLLISION",
              "F_BUG_PHANTOM_DB_FILL", "F_BUG_RACE_FILL_MISS"):
        cat, expl = pma.downgrade_signal_divergence_on_missing_daily_bar(
            f, "y", STRAT, DATE, presence_fn=_missing
        )
        assert cat == f, f
        assert expl == "y"


def test_non_f_verdicts_untouched_when_missing():
    for c in ("A_MATCH", "B_DATA_SOURCE", "B_DATA_SOURCE_DRIFT", "G_DATA_QUALITY", "C_FLAT_GATE"):
        cat, expl = pma.downgrade_signal_divergence_on_missing_daily_bar(
            c, "z", STRAT, DATE, presence_fn=_missing
        )
        assert cat == c, c
        assert expl == "z"


# ---- real presence_fn against the filesystem (verifier-fidelity: exercise the real consumer path) ----

def test_real_presence_fn_absent_file(tmp_path, monkeypatch):
    # No data/daily_bars/ dir at all -> absent -> phantom downgrades via the REAL presence_fn.
    monkeypatch.chdir(tmp_path)
    present, reason = pma._daily_bar_present_for_strategy(STRAT, DATE)
    assert present is False and "NQ" in reason
    cat, expl = pma.downgrade_signal_divergence_on_missing_daily_bar(
        "F_BUG_PHANTOM_TRADES", "3 live trades with 0 BT signals", STRAT, DATE
    )
    assert cat == "G_DATA_QUALITY_DEGRADED" and "DAILY BAR MISSING" in expl


def test_real_presence_fn_present_file(tmp_path, monkeypatch):
    # Create data/daily_bars/20260720_NQ.parquet -> present -> real phantom stays F_BUG.
    monkeypatch.chdir(tmp_path)
    d = tmp_path / "data" / "daily_bars"
    d.mkdir(parents=True)
    (d / "20260720_NQ.parquet").write_bytes(b"")  # existence is what the presence_fn checks
    present, reason = pma._daily_bar_present_for_strategy(STRAT, DATE)
    assert present is True and reason == "ok"
    cat, expl = pma.downgrade_signal_divergence_on_missing_daily_bar(
        "F_BUG_PHANTOM_TRADES", "3 live trades with 0 BT signals", STRAT, DATE
    )
    assert cat == "F_BUG_PHANTOM_TRADES"


def test_real_presence_fn_wrong_instrument_present_is_absent(tmp_path, monkeypatch):
    # 07-20 signature exactly: MES (micro) present but NQ (the strategy's instrument) absent.
    monkeypatch.chdir(tmp_path)
    d = tmp_path / "data" / "daily_bars"
    d.mkdir(parents=True)
    (d / "20260720_MES.parquet").write_bytes(b"")  # a DIFFERENT instrument is present
    present, _ = pma._daily_bar_present_for_strategy(STRAT, DATE)  # STRAT is NQ.v.0
    assert present is False
