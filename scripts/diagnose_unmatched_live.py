#!/usr/bin/env python3
"""Read-only per-session BT-vs-live diff for execution_verify's unmatched_live gate (#1089).

Runs the REAL `execution_verify.compute_seat_verdict` path for the named seats and, by
wrapping `post_market_audit._map_bt_to_live`, records every session's actual pairing
inputs and outputs. Nothing is written to the database (`--dry-run` is forced).

Why a wrapper rather than a re-implementation: the whole point is to observe what the
production matcher really sees. A parallel copy of the assembly logic would drift and
could "diagnose" a code path that is not the one running nightly.

Usage (run on a box with engine bar data + DB access, e.g. ralph-discovery):

    cd ~/live/ralph-trades-v3/engine && source .venv/bin/activate
    python ../scripts/diagnose_unmatched_live.py 255 256 257
"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import date, timedelta

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_ENGINE_DIR = os.path.join(os.path.dirname(_SCRIPT_DIR), "engine")
for _p in (_SCRIPT_DIR, _ENGINE_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import execution_verify as xv  # noqa: E402


def _ts(value):
    try:
        return value.strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return str(value)


def _nearest_bt(live_trade, bt_entries, same_action_only):
    """Smallest raw |live - bt| in seconds, for context on why a live trade did not pair."""
    best = None
    lt = xv._epoch_seconds(live_trade.get("opened_at"))
    if lt is None:
        return None, None
    for entry in bt_entries:
        if same_action_only and entry.get("action") != live_trade.get("action"):
            continue
        bt = xv._epoch_seconds(entry.get("time"))
        if bt is None:
            continue
        delta = lt - bt
        if best is None or abs(delta) < abs(best[0]):
            best = (delta, entry)
    if best is None:
        return None, None
    return best[0], best[1]


def diagnose(seat_id, args, slippage_eta, sample_limit):
    from src.database.connection import SyncSessionLocal

    db = SyncSessionLocal()
    try:
        seat_args = argparse.Namespace(**vars(args))
        seat_args.strategy_id = seat_id
        rows = xv._load_seats(db, seat_args)
        if not rows:
            print(f"seat {seat_id}: NOT FOUND")
            return
        target_date = date.today()
        window_start_base = target_date - timedelta(days=args.match_staleness_days)
        seat = xv._seat_to_dict(rows[0], db, window_start_base, target_date, seat_args)
    finally:
        db.close()

    pma = xv._import_post_market_audit()
    real_map = pma._map_bt_to_live
    calls = []

    def recording_map(bt_entries, live_trades, tol, expected_lag_secs=0.0):
        result = real_map(bt_entries, live_trades, tol, expected_lag_secs=expected_lag_secs)
        calls.append({"bt_entries": list(bt_entries or []),
                      "live_trades": list(live_trades or []),
                      "result": result})
        return result

    ev = xv._import_edge_validate()
    real_bt = ev.run_full_backtest
    captured = {}

    def recording_bt(*a, **kw):
        out = real_bt(*a, **kw)
        captured["bt"] = out
        return out

    pma._map_bt_to_live = recording_map
    ev.run_full_backtest = recording_bt
    try:
        verdict = xv.compute_seat_verdict(seat, seat_args, slippage_eta)
    finally:
        pma._map_bt_to_live = real_map
        ev.run_full_backtest = real_bt

    session_obj = xv._resolve_live_session(seat)
    print("=" * 100)
    print(f"SEAT {seat_id}  winner={seat.get('winner_id')}  {seat.get('strategy_type_id')} "
          f"{seat.get('instrument_id')}  session={seat.get('session_start')}-{seat.get('session_end')}")
    print(f"  window_start={seat.get('window_start')}  live_roundtrips={len(seat.get('live_roundtrips') or [])}")
    print(f"  verdict={verdict.get('status')}  matched={verdict.get('matched')} "
          f"unmatched_bt={verdict.get('unmatched_bt')} unmatched_live={verdict.get('unmatched_live')} "
          f"coverage={verdict.get('coverage')}")
    print(f"  reason: {verdict.get('reason')}")
    print("-" * 100)
    print(f"{'session':<12}{'bt':>5}{'bt_in_sess':>12}{'live':>6}{'paired':>8}"
          f"{'unm_bt':>8}{'unm_bt_in':>10}{'unm_live':>10}")

    tot = {"bt": 0, "bt_in": 0, "live": 0, "paired": 0, "ubt": 0, "ubt_in": 0, "ulive": 0}
    unmatched_samples = []
    for call in calls:
        bt_entries = call["bt_entries"]
        live_trades = call["live_trades"]
        mapped_bt, mapped_live, unmapped_bt, unmapped_live = call["result"]
        sess_date = None
        if live_trades:
            sess_date = live_trades[0].get("session_date")
        elif bt_entries:
            sess_date = xv._epoch_seconds(bt_entries[0]["time"])
            sess_date = _ts(bt_entries[0]["time"])[:10]
        bt_in_sess = sum(1 for e in bt_entries
                         if session_obj is None or xv._entry_in_live_session(e["time"], session_obj))
        ubt_in = sum(1 for i in unmapped_bt
                     if session_obj is None or xv._entry_in_live_session(bt_entries[i]["time"], session_obj))
        print(f"{str(sess_date):<12}{len(bt_entries):>5}{bt_in_sess:>12}{len(live_trades):>6}"
              f"{len(mapped_live):>8}{len(unmapped_bt):>8}{ubt_in:>10}{len(unmapped_live):>10}")
        tot["bt"] += len(bt_entries); tot["bt_in"] += bt_in_sess; tot["live"] += len(live_trades)
        tot["paired"] += len(mapped_live); tot["ubt"] += len(unmapped_bt)
        tot["ubt_in"] += ubt_in; tot["ulive"] += len(unmapped_live)
        for j in sorted(unmapped_live):
            unmatched_samples.append((sess_date, live_trades[j], bt_entries))

    print("-" * 100)
    print(f"{'TOTAL':<12}{tot['bt']:>5}{tot['bt_in']:>12}{tot['live']:>6}{tot['paired']:>8}"
          f"{tot['ubt']:>8}{tot['ubt_in']:>10}{tot['ulive']:>10}")

    # Signed-delta distribution: the pairing window is [-timing_tol, +expected_lag+timing_tol],
    # so the SIGN and spread of (live - nearest same-action BT) says whether the misses are a
    # window-shape problem (deltas hugging one edge) or genuinely extra live trades (no BT nearby).
    lag = xv._expected_entry_lag_secs(seat.get("strategy_type_id"), xv._params_from_seat(seat))
    print(f"\n  expected_lag_secs={lag:.0f}  timing_tol_secs={seat_args.timing_tol_secs}  "
          f"-> pair window (live-bt) = [{-seat_args.timing_tol_secs:.0f}, "
          f"{lag + seat_args.timing_tol_secs:.0f}]")
    buckets = [(-1e9, -900), (-900, -600), (-600, -450), (-450, -300), (-300, -180),
               (-180, 0), (0, 300), (300, 480), (480, 900), (900, 1e9)]
    hist = {b: 0 for b in buckets}
    no_same_action = 0
    for _sd, lt, bt_entries in unmatched_samples:
        d_same, _ = _nearest_bt(lt, bt_entries, True)
        if d_same is None:
            no_same_action += 1
            continue
        for b in buckets:
            if b[0] <= d_same < b[1]:
                hist[b] += 1
                break
    print("\n  UNMATCHED-LIVE: signed delta to NEAREST same-action BT entry (seconds)")
    for b in buckets:
        lo = "-inf" if b[0] < -1e8 else f"{b[0]:.0f}"
        hi = "+inf" if b[1] > 1e8 else f"{b[1]:.0f}"
        bar = "#" * hist[b]
        print(f"    [{lo:>6},{hi:>6}) {hist[b]:>4}  {bar}")
    print(f"    no same-action BT in session: {no_same_action}")

    # OCCUPANCY TEST (#1089): the #590 filter drops OFF-SESSION backtest ENTRIES from the
    # coverage gap, but not their OCCUPANCY. A backtest position opened overnight (a window
    # the RTH-gated live seat structurally cannot trade) is still HELD into the session, so
    # the counterfactual cannot take the in-session entry the live seat does take -> the live
    # trade has no BT counterpart and is booked as unmatched_live (overtrading). Classify each
    # unmatched live trade by whether the backtest was already in a position at that instant,
    # and whether that blocking position was opened off-session.
    bt_obj = captured.get("bt") or {}
    trades_df = bt_obj.get("trades_df")
    occupied = occupied_offsession = free = 0
    if trades_df is not None and not trades_df.empty:
        import pandas as pd  # noqa: F401
        entries = xv._normalize_time_series(trades_df["EntryTime"])
        exits = xv._normalize_time_series(trades_df["ExitTime"])
        intervals = []
        for e, x in zip(entries, exits):
            es, xs = xv._epoch_seconds(e), xv._epoch_seconds(x)
            if es is None or xs is None:
                continue
            off = session_obj is not None and not xv._entry_in_live_session(e, session_obj)
            intervals.append((es, xs, off))
        intervals.sort()
        for _sd, lt, _bt in unmatched_samples:
            t = xv._epoch_seconds(lt.get("opened_at"))
            if t is None:
                continue
            hit = next((iv for iv in intervals if iv[0] <= t <= iv[1]), None)
            if hit is None:
                free += 1
            elif hit[2]:
                occupied_offsession += 1
            else:
                occupied += 1
        total_cls = occupied + occupied_offsession + free
        print(f"\n  UNMATCHED-LIVE OCCUPANCY (n={total_cls}): backtest already IN a position "
              f"at the live entry instant?")
        print(f"    blocked by an OFF-SESSION backtest position : {occupied_offsession}")
        print(f"    blocked by an IN-SESSION backtest position  : {occupied}")
        print(f"    backtest FLAT (genuinely extra live trade)  : {free}")

    print(f"\nUNMATCHED-LIVE SAMPLES (first {sample_limit} of {len(unmatched_samples)}):")
    print(f"  {'session':<12}{'opened_at':<21}{'act':<5}{'qty':>5}"
          f"{'nearest_bt_same_act(s)':>24}{'nearest_bt_any(s)':>20}")
    for sess_date, lt, bt_entries in unmatched_samples[:sample_limit]:
        d_same, _ = _nearest_bt(lt, bt_entries, True)
        d_any, _ = _nearest_bt(lt, bt_entries, False)
        print(f"  {str(sess_date):<12}{_ts(lt.get('opened_at')):<21}{str(lt.get('action')):<5}"
              f"{str(lt.get('size')):>5}"
              f"{('n/a' if d_same is None else f'{d_same:+.0f}'):>24}"
              f"{('n/a' if d_any is None else f'{d_any:+.0f}'):>20}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("seat_ids", nargs="+", type=int)
    parser.add_argument("--samples", type=int, default=25)
    cli = parser.parse_args()

    argv = sys.argv
    sys.argv = ["execution_verify.py", "--dry-run"]
    try:
        args = xv._parse_args()
    finally:
        sys.argv = argv
    args.dry_run = True

    ev = xv._import_edge_validate()
    slippage_eta = ev._conservative_slippage_eta()

    for seat_id in cli.seat_ids:
        diagnose(seat_id, args, slippage_eta, cli.samples)


if __name__ == "__main__":
    main()
