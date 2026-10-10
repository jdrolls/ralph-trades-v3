"""#2180 (#1901 D6): no live entry on a signal whose backtest entry bar is outside the session.

Before the session window opens ``can_enter()`` is False, so ``generate_signal`` never
runs and the bar watermark stays put. On the first in-session tick the widened lookback
(≤30 bars, ≤30 min) used to emit a signal formed BEFORE the session (live 13:30 UTC entry
on a 13:15 UTC signal). The selection backtest masks that signal
(``edge_validate.mask_signals_to_entry_session``: ``can_enter`` at the bar the simulator
ENTERS on), so live must refuse it too.

The rule is pinned against the backtest mask itself (not a restatement of it):
``align_signals_to_1m`` + ``mask_signals_to_entry_session`` decide which signal labels may
become entries, and ``_signal_entry_in_session`` must agree label for label.
"""
from __future__ import annotations

import logging
import re
from datetime import time

import pandas as pd
import pytest

from tests.parity import harness as H
from tests.parity.cases import DONCHIAN_5M, Case, replay

ONE = pd.Timedelta(minutes=1)


def _ex_mod():
    import src.live.executor as ex_mod

    return ex_mod


def _session(start, end, days="Mon,Tue,Wed,Thu,Fri,Sun"):
    from src.live.session import get_session_config

    return get_session_config(start, end, days)


def _mask_kept(session, live_labels, tf_min: int, base_tf: str) -> set:
    """Live (left) labels whose signal survives the backtest's entry-session mask.

    Single-TF HTF frames are RIGHT-labelled in the backtest, so the live bucket
    ``[L, L+tf)`` is the backtest signal at ``L+tf``; native 1m is the label itself.
    """
    import edge_validate as ev
    from src.backtest.signal_align import align_signals_to_1m

    offset = pd.Timedelta(minutes=tf_min if base_tf != "1m" else 0)
    bt_labels = [pd.Timestamp(lbl) + offset for lbl in live_labels]
    lo, hi = min(bt_labels) - 10 * ONE, max(bt_labels) + 10 * ONE
    index_1m = pd.date_range(lo, hi, freq="1min")
    if base_tf == "1m":
        sig = pd.DataFrame(False, index=index_1m, columns=["entry_long", "entry_short"])
    else:
        sig = pd.DataFrame(False, index=pd.DatetimeIndex(sorted(set(bt_labels))),
                           columns=["entry_long", "entry_short"])
    for b in bt_labels:
        sig.loc[b, "entry_long"] = True
    aligned, _ = align_signals_to_1m(sig, index_1m, base_timeframe=base_tf, htf_fix=True)
    masked = ev.mask_signals_to_entry_session(aligned, index_1m, session)
    kept_bt = set(masked.index[masked["entry_long"].to_numpy().astype(bool)])
    return {lbl for lbl, b in zip(live_labels, bt_labels) if b in kept_bt}


def _labels(start_utc: str, end_utc: str, tf_min: int):
    return list(pd.date_range(start_utc, end_utc, freq=f"{tf_min}min"))


# (session_start, session_end, windows to sweep as (start_utc, end_utc))
# 2026-10-07 is a Wednesday; ET = UTC-4 (EDT).
_SESSIONS = [
    pytest.param(None, None, [("2026-10-07 13:00", "2026-10-07 13:45"),      # 09:00-09:45 ET open
                              ("2026-10-07 19:40", "2026-10-07 20:10")],     # 15:40-16:10 ET close
                 id="RTH-default"),
    pytest.param(time(7, 0), time(17, 0), [("2026-10-07 10:30", "2026-10-07 11:15"),
                                           ("2026-10-07 20:40", "2026-10-07 21:10")],
                 id="NY_EXT"),
    pytest.param(time(18, 0), time(17, 0), [("2026-10-07 20:40", "2026-10-07 22:20")],  # 16:40-18:20 ET halt
                 id="GLOBEX-wrap"),
    pytest.param(time(20, 0), time(8, 0), [("2026-10-07 23:30", "2026-10-08 00:15"),  # 19:30-20:15 ET
                                           ("2026-10-08 03:40", "2026-10-08 04:10"),  # 23:40-00:10 ET midnight
                                           ("2026-10-08 11:40", "2026-10-08 12:10")],  # 07:40-08:10 ET end
                 id="overnight-wrap"),
]


def _pma():
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[3] / "scripts" / "post_market_audit.py"
    spec = importlib.util.spec_from_file_location("post_market_audit_2180", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_TF_CASES = [("1m", 1, 0, False), ("2m", 2, 2, False), ("5m", 5, 5, False), ("15m", 15, 15, False),
             # multi-timeframe strategies emit 1m-indexed signals → 1m mask semantics, offset 0
             ("mtf", 1, 0, True)]


@pytest.mark.parametrize("base_tf, tf_min, scan_offset, mtf", _TF_CASES)
@pytest.mark.parametrize("start, end, windows", _SESSIONS)
def test_gate_matches_backtest_entry_session_mask(start, end, windows, base_tf, tf_min, scan_offset, mtf):
    """executor gate == selection mask == PostMarketCheck entryability, label for label."""
    session = _session(start, end)
    ex = _ex_mod()
    pma = _pma()
    pmc_tf = "5m" if mtf else base_tf      # an MTF seat's base_timeframe never shifts its 1m signals
    mask_tf = "1m" if mtf else base_tf
    assert ex._signal_scan_offset_minutes(pmc_tf, multi_timeframe=mtf) == scan_offset
    n_kept = n_masked = 0
    for lo, hi in windows:
        labels = _labels(lo, hi, tf_min)
        kept = _mask_kept(session, labels, tf_min, mask_tf)
        n_kept += len(kept)
        n_masked += len(labels) - len(kept)
        for lbl in labels:
            got = ex._signal_entry_in_session(lbl, session, scan_offset_minutes=scan_offset)
            pmc = pma._signal_is_live_entryable(lbl, session, pmc_tf, multi_timeframe=mtf)
            assert got == (lbl in kept) == pmc, (
                f"{base_tf} label {lbl} (UTC): gate={got} backtest_mask={lbl in kept} pmc={pmc}")
    assert n_kept and n_masked, "sweep must cross a session boundary (both outcomes exercised)"


def test_pre_session_signal_skipped_in_session_signal_kept():
    f = _ex_mod()._signal_entry_in_session
    rth = _session(None, None)
    # 1m: 09:28 ET signal enters 09:29 (pre-open) → refused; 09:29 enters 09:30 → kept.
    assert f(pd.Timestamp("2026-10-07 13:28"), rth, scan_offset_minutes=0) is False
    assert f(pd.Timestamp("2026-10-07 13:29"), rth, scan_offset_minutes=0) is True
    # 5m left label 09:15 ET (the D6 13:15 UTC signal) → refused; 09:25 bucket enters 09:31 → kept.
    assert f(pd.Timestamp("2026-10-07 13:15"), rth, scan_offset_minutes=5) is False
    assert f(pd.Timestamp("2026-10-07 13:20"), rth, scan_offset_minutes=5) is False
    assert f(pd.Timestamp("2026-10-07 13:25"), rth, scan_offset_minutes=5) is True
    # tz-aware labels resolve the same instant.
    assert f(pd.Timestamp("2026-10-07 13:15", tz="UTC"), rth, scan_offset_minutes=5) is False
    assert f(pd.Timestamp("2026-10-07 09:29", tz="America/New_York"), rth, scan_offset_minutes=0) is True


def test_sol_2m_near_cutoff_signal_is_not_a_pmc_expected_entry():
    """Sol review: default RTH, 2m signal at 19:52 UTC (15:52 ET). Its 2m bucket closes 15:54
    (the old PMC probe, entryable) but the backtest enters at 15:55 (cutoff) — all three refuse."""
    rth = _session(None, None)
    lbl = pd.Timestamp("2026-10-07 19:52")
    assert _ex_mod()._signal_entry_in_session(lbl, rth, scan_offset_minutes=2) is False
    assert _mask_kept(rth, [lbl], 2, "2m") == set()
    assert _pma()._signal_is_live_entryable(lbl, rth, "2m") is False


def test_session_end_cutoff_uses_backtest_entry_offset():
    """A 15:54 ET 1m signal passes can_enter at the signal bar but enters at 15:55 (cutoff)."""
    f = _ex_mod()._signal_entry_in_session
    rth = _session(None, None)
    assert rth.can_enter(pd.Timestamp("2026-10-07 19:54", tz="UTC").to_pydatetime()) is True
    assert f(pd.Timestamp("2026-10-07 19:53"), rth, scan_offset_minutes=0) is True
    assert f(pd.Timestamp("2026-10-07 19:54"), rth, scan_offset_minutes=0) is False


def test_missing_session_is_ungated():
    """session=None seats are ungated at the tick gate too; the backtest runs unmasked for them."""
    f = _ex_mod()._signal_entry_in_session
    assert f(pd.Timestamp("2026-10-07 03:00"), None, scan_offset_minutes=0) is True


def test_session_error_fails_closed(caplog):
    class Boom:
        def can_enter(self, dt=None):
            raise RuntimeError("bad session")

    caplog.set_level(logging.WARNING, logger="src.live.executor")
    f = _ex_mod()._signal_entry_in_session
    assert f(pd.Timestamp("2026-10-07 14:00"), Boom(), scan_offset_minutes=0) is False
    assert "signal_session_gate_error" in caplog.text


# ---------------------------------------------------------------------------
# Differential replay (formerly test_divergences_open.py::test_D6_*)
# ---------------------------------------------------------------------------

_SKIP_RE = re.compile(r"signal_pre_session_skip: strategy_id=\d+ bar_time=(\S+ \S+) entry_time=")


@pytest.mark.asyncio
async def test_D6_session_open_catch_up_of_pre_session_signal(monkeypatch, caplog):
    df = H.synthetic_bars(
        "2026-10-05 12:00", "2026-10-09 20:00", seed=11, start_price=20000.0, tick_size=0.25, vol_ticks=6,
        regimes=[("2026-10-05 12:00", 0, 1.0), ("2026-10-06 14:00", 1.2, 1.0), ("2026-10-06 18:00", -1.2, 1.2),
                 ("2026-10-07 15:00", 0, 0.8), ("2026-10-08 14:00", 1.0, 1.0), ("2026-10-09 14:00", -1.0, 1.0)],
    )  # no flat pre-session tape
    # 09:30-17:00 ET: the RTH open (so the pre-session catch-up is exercised) with a 16:59 ET
    # flatten that matches the backtest's session close — the default RTH 15:59 flatten is the
    # separate open divergence D4, which would otherwise mask this test's verdict.
    case = Case("D6", "donchian", "MNQ.v.0", DONCHIAN_5M, df, warmup_bars=900,
                session_start=time(9, 30), session_end=time(17, 0), expected_contract_prefix="MNQ")
    caplog.set_level(logging.INFO, logger="src.live.executor")
    # Stop before Friday's open: the D6 event is 2026-10-08 and the 16:59 ET flatten leaves
    # nothing open overnight; Friday's late entries only hit the fixture's DATA_END edge.
    bt, result, diffs = await replay(case, monkeypatch, end_label=pd.Timestamp("2026-10-09 13:00"))

    # (a) the fixture really contains a pre-session actionable signal inside the catch-up
    # window: the 09:15 ET (13:15 UTC) 5m bucket on 2026-10-08 that used to enter at 09:30.
    skipped = [pd.Timestamp(m) for m in _SKIP_RE.findall(caplog.text)]
    d6 = pd.Timestamp("2026-10-08 13:15")
    assert d6 in skipped, f"fixture must contain the pre-session D6 signal; skipped={skipped}"
    assert skipped.count(d6) == 1, "skip marker must be emitted once per distinct bar (PMC line counts)"
    assert len(skipped) == len(set(skipped))
    assert not any(t.signal_bar is not None and pd.Timestamp(t.signal_bar) == d6 for t in result.trades)
    assert not any(t.entry_bar == pd.Timestamp("2026-10-08 13:30") for t in bt), \
        "the backtest masks the pre-session signal"

    # (b) strict parity.
    assert len(bt) >= 2 and len(result.trades) >= 2
    assert diffs == [], f"{len(diffs)} differences; first 8:\n" + "\n".join(diffs[:8])
