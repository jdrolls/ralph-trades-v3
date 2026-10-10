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


def _trade(opened_at, suspect=False, pnl=50.0, position_id=7):
    return {"opened_at": opened_at, "entry_suspect": suspect, "pnl": pnl, "position_id": position_id}


def _raw(*times):
    return lambda: pd.DatetimeIndex([pd.Timestamp(t) for t in times])


def _raw_none():
    return None


def _boom():  # a fetcher that must never be invoked when the cheap gates fail
    raise AssertionError("raw_signal_fetcher must not be called when cheap gates fail")


# #2180: live's own signal bar comes ONLY through durable linkage (position -> entry fills ->
# live_orders.decision_fingerprint -> live_signal_decisions). Default: a resolved chain whose
# receipt is the in-session 13:25 bucket (entry probe 13:31).
def _chain(candidate_time="2026-07-21 13:25:00", action="Buy", status="resolved"):
    return {"status": status, "candidate_time": pd.Timestamp(candidate_time) if candidate_time else None,
            "action": action}


def _resolver(chain_by_pid=None):
    return lambda pids: {pid: (chain_by_pid or {}).get(pid, _chain()) for pid in pids}


_DEFAULT = object()


def _call(cat, expl, trades, fetcher, resolver=_DEFAULT, mtf=False):
    resolver = _resolver() if resolver is _DEFAULT else resolver
    return pma.reclassify_nearopen_datasource_phantom(
        cat, expl, trades, STRAT_RTH, DATE, BASE_TF, fetcher,
        live_entry_chain_resolver=resolver, multi_timeframe=mtf)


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
# #2180 (Sol r2/r3): live's OWN signal bar, by durable linkage, must be entryable.
# ---------------------------------------------------------------------------


def test_linked_pre_session_receipt_stays_fbug():
    """Live's entry order is linked to the masked 13:20 receipt (the catch-up came back): a
    nearby raw 13:20 signal must not excuse it."""
    from src.live.session import get_session_config

    assert not pma._signal_is_live_entryable(pd.Timestamp("2026-07-21 13:20"), get_session_config(), "5m")
    cat, expl = _call("F_BUG_PHANTOM_TRADES", "phantom", [_trade("2026-07-21 13:30:21")],
                      _raw("2026-07-21 13:20:00"), resolver=_resolver({7: _chain("2026-07-21 13:20:00")}))
    assert cat == "F_BUG_PHANTOM_TRADES" and expl == "phantom"


def test_unresolved_or_ambiguous_chain_stays_fbug():
    for status in ("unresolved", "ambiguous"):
        cat, _ = _call("F_BUG_PHANTOM_TRADES", "x", [_trade("2026-07-21 13:30:21")], _boom,
                       resolver=_resolver({7: _chain(status=status)}))
        assert cat == "F_BUG_PHANTOM_TRADES"


def test_missing_linkage_inputs_stay_fbug():
    trade = [_trade("2026-07-21 13:30:21")]
    for resolver in (None, lambda pids: None, lambda pids: {}, lambda pids: 1 / 0):
        cat, _ = _call("F_BUG_PHANTOM_TRADES", "x", trade, _boom, resolver=resolver)
        assert cat == "F_BUG_PHANTOM_TRADES"
    cat, _ = _call("F_BUG_PHANTOM_TRADES", "x", [_trade("2026-07-21 13:30:21", position_id=None)], _boom)
    assert cat == "F_BUG_PHANTOM_TRADES"
    cat, _ = _call("F_BUG_PHANTOM_TRADES", "x", trade, _boom, mtf=None)
    assert cat == "F_BUG_PHANTOM_TRADES"


def test_sol_r4_grain_session_gate_applies_to_live_signal_bar():
    """Sol r4: ZC.v.0, 09:00-16:00 ET session, 5m receipt at 08:55 ET, fill 09:00:21 ET, nearby
    raw 08:55 signal. The grain-aware entryability is False, so the reclassifier must keep F_BUG.
    (With the instrument supplied, this 09:00 ET window spans the grain closure before the 09:30 ET
    open, so the session itself is unauditable and the reclassifier fails loud before excusing.)"""
    from src.live.session import get_session_config
    from datetime import time

    zc = (900, "bb_squeeze", "ZC.v.0", "{}", "SimRalph-33", 1.0, 500.0, 2500.0,
          time(9, 0), time(16, 0), None)
    session = get_session_config(time(9, 0), time(16, 0), None, instrument="ZC.v.0")
    receipt = pd.Timestamp("2026-07-21 12:55:00")  # 08:55 ET
    assert not pma._signal_is_live_entryable(receipt, session, "5m")
    cat, _ = pma.reclassify_nearopen_datasource_phantom(
        "F_BUG_PHANTOM_TRADES", "x", [_trade("2026-07-21 13:00:21")], zc, DATE, "5m",
        _raw("2026-07-21 12:55:00"),
        live_entry_chain_resolver=_resolver({7: _chain("2026-07-21 12:55:00")}), multi_timeframe=False)
    assert cat == "F_BUG_PHANTOM_TRADES"


def test_linked_receipt_action_mismatch_stays_fbug():
    trade = dict(_trade("2026-07-21 13:30:21"), action="Buy")
    cat, _ = _call("F_BUG_PHANTOM_TRADES", "x", [trade], _boom,
                   resolver=_resolver({7: _chain(action="Sell")}))
    assert cat == "F_BUG_PHANTOM_TRADES"


# ---- loader: real SQL through SQLAlchemy (in-memory SQLite, same expanding-IN statements) ----


def _db(fills, orders, decisions, positions=((7, 431, 1),)):
    from sqlalchemy import create_engine, text
    from sqlalchemy.orm import sessionmaker

    eng = create_engine("sqlite://")
    with eng.begin() as c:
        c.execute(text("CREATE TABLE live_positions (id INTEGER, live_strategy_id INTEGER, quantity INTEGER)"))
        c.execute(text("CREATE TABLE nt_executions (id INTEGER, matched_position_id INTEGER, side TEXT, "
                       "matched_order_id INTEGER, classification TEXT, nt_time TEXT)"))
        c.execute(text("CREATE TABLE live_orders (id INTEGER, live_strategy_id INTEGER, created_at TEXT, "
                       "decision_fingerprint TEXT)"))
        c.execute(text("CREATE TABLE live_signal_decisions (id INTEGER, live_strategy_id INTEGER, "
                       "decision_fingerprint TEXT, candidate_time TEXT, action TEXT)"))
        for r in positions:
            c.execute(text("INSERT INTO live_positions VALUES (:a,:b,:c)"), dict(zip("abc", r)))
        for n, r in enumerate(fills):
            c.execute(text("INSERT INTO nt_executions VALUES (:i,:a,:b,:c,:d,:e)"),
                      dict(i=n, **dict(zip("abcde", r))))
        for r in orders:
            c.execute(text("INSERT INTO live_orders VALUES (:a,:b,:c,:d)"), dict(zip("abcd", r)))
        for n, r in enumerate(decisions):
            c.execute(text("INSERT INTO live_signal_decisions VALUES (:i,:a,:b,:c,:d)"),
                      dict(i=n, **dict(zip("abcd", r))))
    return sessionmaker(bind=eng)()


_FILL = (7, "long", 101, None, "2026-07-21 13:30:21")
_ORDER = (101, 431, "2026-07-21 13:30:20", "fp-1320")
_LINKED_1320 = (431, "fp-1320", "2026-07-21 13:20:00", "Buy")
_UNRELATED_1325 = (431, "fp-1325", "2026-07-21 13:25:00", "Buy")


def _with_loader(db):
    return lambda pids: pma.load_entry_signal_chains(db, 431, pids)


def test_sol_r3_unrelated_later_receipt_cannot_excuse_linked_masked_receipt():
    """Sol r3: linked receipt 13:20 (non-entryable) + an unrelated same-action 13:25 receipt with a
    different fingerprint + raw 13:20 → F_BUG (selection is by fingerprint, never by time)."""
    db = _db([_FILL], [_ORDER], [_LINKED_1320, _UNRELATED_1325])
    chains = pma.load_entry_signal_chains(db, 431, [7])
    assert chains[7]["status"] == "resolved" and chains[7]["decision_fingerprint"] == "fp-1320"
    cat, _ = _call("F_BUG_PHANTOM_TRADES", "x", [dict(_trade("2026-07-21 13:30:21"), action="Buy")],
                   _raw("2026-07-21 13:20:00"), resolver=_with_loader(db))
    assert cat == "F_BUG_PHANTOM_TRADES"


def test_linked_in_session_receipt_reclassifies():
    order = (101, 431, "2026-07-21 13:30:20", "fp-1325")
    db = _db([_FILL], [order], [_LINKED_1320, _UNRELATED_1325])
    cat, _ = _call("F_BUG_PHANTOM_TRADES", "x", [dict(_trade("2026-07-21 13:30:21"), action="Buy")],
                   _raw("2026-07-21 13:20:00"), resolver=_with_loader(db))
    assert cat == "B_DATA_SOURCE"


def test_loader_fail_closed_shapes():
    cases = {
        "null fingerprint": _db([_FILL], [(101, 431, "2026-07-21 13:30:20", None)], [_UNRELATED_1325]),
        "missing receipt": _db([_FILL], [_ORDER], [_UNRELATED_1325]),
        "no linked fill": _db([], [_ORDER], [_LINKED_1320]),
        "fill without order link": _db([(7, "long", None, None, "2026-07-21 13:30:21")], [_ORDER], [_LINKED_1320]),
        "foreign-strategy order": _db([_FILL], [(101, 999, "2026-07-21 13:30:20", "fp-1320")], [_LINKED_1320]),
        "foreign-strategy receipt": _db([_FILL], [_ORDER], [(999, "fp-1320", "2026-07-21 13:25:00", "Buy")]),
        "ambiguous fingerprints": _db([_FILL, (7, "long", 102, None, "2026-07-21 13:30:22")],
                                      [_ORDER, (102, 431, "2026-07-21 13:30:20", "fp-1325")],
                                      [_LINKED_1320, _UNRELATED_1325]),
        "position of another strategy": _db([_FILL], [_ORDER], [_LINKED_1320], positions=((7, 999, 1),)),
    }
    for name, db in cases.items():
        chain = pma.load_entry_signal_chains(db, 431, [7])[7]
        assert chain["status"] != "resolved", name
        cat, _ = _call("F_BUG_PHANTOM_TRADES", "x", [_trade("2026-07-21 13:30:21")],
                       _raw("2026-07-21 13:25:00"), resolver=_with_loader(db))
        assert cat == "F_BUG_PHANTOM_TRADES", name
