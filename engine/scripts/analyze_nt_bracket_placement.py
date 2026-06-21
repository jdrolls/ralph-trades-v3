#!/usr/bin/env python3
"""Analyze NinjaTrader / Rithmic order-routing trace logs for bracket timing (issue #661, AC-5).

Parent: #654 (event-driven fill detection). Sibling of executor._measure_bracket_atomicity
(PR #659), which probes the stop-EXECUTION gap for FAST trades (close within 10 s). This tool
covers SLOW trades by parsing the broker order-routing trace.

────────────────────────────────────────────────────────────────────────────────────────────
WHAT AC-5 ASKED FOR vs WHAT THE LOGS ACTUALLY CONTAIN  (read this before trusting a number)
────────────────────────────────────────────────────────────────────────────────────────────
AC-5 wants the gap between (1) the entry FILL and (2) the bracket stop/TP order SUBMISSION —
the window in which the position is "unprotected."

Ground truth from nt-windows (2026-06-21):
  • Ralph submits the bracket atomically — one CrossTrade webhook carries the entry plus
    `take_profit=Nticks; stop_loss=Nticks`. CrossTrade materializes a NinjaTrader-side bracket.
  • The NT stop/TP are LOCAL orders. They are transmitted to the broker only when TRIGGERED,
    so the broker order-routing trace (the `Rithmic.*` files) NEVER contains a stop/TP
    PLACEMENT event — only the entry submit/fill and, later, the triggered exit. (Confirmed:
    a held position shows entry→fill then only PnL updates, no second order, zero OCO/cancel
    events.)
  • NinjaTrader's own Order/ATM trace is DISABLED (the `trace.*.txt` files have zero order
    events), so the NT-local placement timestamp is recorded nowhere today.

Therefore the literal "entry-fill → stop-PLACEMENT gap" is NOT observable from existing logs.
To capture it you must EITHER enable NinjaTrader's Order trace (Tools ▸ Options ▸ General ▸
Trace ▸ Order) OR extend RalphFillsExporter.cs to subscribe to Account.OrderUpdate (today it
subscribes only to ExecutionUpdate). Both are forward-looking — see the report footer.

What this tool MEASURES from the existing trace (all wire-observable, all useful):
  • entry submit → ack  (sendOrderList → first StatusReport)
  • entry submit → fill (sendOrderList → FillReport)  — the entry round-trip
  • entry fill → exit submit (FillReport(entry) → sendOrderList(exit))  — the wire-level
    "managed window": how long the position runs before an exit order is transmitted. For SLOW
    trades this is dominated by holding time, NOT placement latency — but it is the closest
    wire-observable proxy and bounds the broker-side unprotected window from above.
  • entry fill → exit fill (round-trip duration)

────────────────────────────────────────────────────────────────────────────────────────────
FETCHING A TRACE  (the files live on nt-windows; this script runs anywhere with Python 3.11+)
────────────────────────────────────────────────────────────────────────────────────────────
  scp "nt-windows:C:/Users/Administrator/Documents/NinjaTrader 8/trace/Rithmic.* - Rithmic.*" .
  python3 analyze_nt_bracket_placement.py "Rithmic.Bulenox - Rithmic.20260617.000"

Line format parsed (Rithmic API+.NET log):
  1781700378.152104 [8948] [138] :  R | API+.NET 13.4.0.0 : REngine::sendOrderList() : in
  1781700378.178188 [8948] [57]  :  R | API+.NET 13.4.0.0 : RCallbacks::StatusReport() : in (2562631811)
  1781700378.411657 [8948] [57]  :  R | API+.NET 13.4.0.0 : RCallbacks::FillReport()   : in (2562631811)
  1781700378.113671 [8948] [114] :  R | API+.NET 13.4.0.0 : RCallbacks::PnlUpdate(<ts>,<acct>,<instr>,<netpos>|U)

Read-only: this script only reads trace files. It never writes to NT, never touches the DB,
never places an order.
"""
from __future__ import annotations

import argparse
import json
import re
import statistics
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional

# ── line / payload patterns ─────────────────────────────────────────────────────────────────
# <epoch>.<micros> [pid] [tid] :  R | API+.NET <ver> : <payload>
_LINE_RE = re.compile(
    r"^(?P<epoch>\d+\.\d+)\s+\[\d+\]\s+\[\d+\]\s+:\s+R\s+\|\s+API\+\.NET\s+[\d.]+\s+:\s+(?P<payload>.*)$"
)
# RCallbacks::<Method>() : in (<order_id>)
_CALLBACK_RE = re.compile(r"^RCallbacks::(?P<method>\w+)\(\)\s+:\s+in\s+\((?P<oid>\d+)\)\s*$")
# REngine::sendOrderList() : in   (no order id on the submit line)
_SEND_RE = re.compile(r"^REngine::sendOrderList\(\)\s+:\s+in\s*$")
# RCallbacks::PnlUpdate(<ts>,<acct>[,<instr>],<netpos>|<U/R>)
_PNL_RE = re.compile(r"^RCallbacks::PnlUpdate\((?P<body>[^)]*)\)\s*$")
# an instrument token looks like SYMBOL.EXCHANGE, e.g. MNQU6.CME, SIN6.COMEX
_INSTR_RE = re.compile(r"^[A-Z0-9]+\.[A-Z]+$")
# a net-position token looks like  <int>|<U|R>, e.g. 1|U, -2|U, 0|U
_NETPOS_RE = re.compile(r"^(?P<pos>-?\d+)\|[A-Z]$")

# association window: a sendOrderList must precede its order's first StatusReport by no more
# than this many seconds to be considered that order's submit event.
_SUBMIT_ASSOC_MAX_S = 30.0


def _epoch_to_dt(epoch: float) -> datetime:
    return datetime.fromtimestamp(epoch, tz=timezone.utc)


@dataclass
class OrderEvents:
    order_id: str
    submit_ts: Optional[float] = None   # sendOrderList epoch (NT → broker)
    status_ts: Optional[float] = None   # first StatusReport epoch (working/accepted)
    fill_ts: Optional[float] = None     # first FillReport epoch
    instrument: Optional[str] = None    # best-effort, from nearest PnlUpdate at fill
    last_event_ts: Optional[float] = None


@dataclass
class PnlSample:
    ts: float
    instrument: Optional[str]
    net_pos: int


@dataclass
class RoundTrip:
    instrument: Optional[str]
    entry: OrderEvents
    exit: OrderEvents

    @property
    def entry_fill_to_exit_submit_s(self) -> Optional[float]:
        if self.entry.fill_ts is None or self.exit.submit_ts is None:
            return None
        return self.exit.submit_ts - self.entry.fill_ts

    @property
    def entry_fill_to_exit_fill_s(self) -> Optional[float]:
        if self.entry.fill_ts is None or self.exit.fill_ts is None:
            return None
        return self.exit.fill_ts - self.entry.fill_ts


def _parse_pnl_body(body: str) -> Optional[PnlSample]:
    """PnlUpdate body = `<ts>,<acct>[,<instr>],<netpos>|U`. ts/acct always present;
    instrument optional (account-level rollups omit it); last field is net position.

    The instrument, when present, is the SINGLE field immediately before the net-position
    field — not "any middle token shaped like SYMBOL.EXCH". Scanning all middle tokens
    would misread a comma-bearing account token of that shape as an instrument (Forge L1)."""
    parts = [p.strip() for p in body.split(",")]
    if len(parts) < 3:
        return None
    try:
        ts = float(parts[0])
    except ValueError:
        return None
    net_m = _NETPOS_RE.match(parts[-1])
    if not net_m:
        return None
    net_pos = int(net_m.group("pos"))
    instrument = parts[-2] if _INSTR_RE.match(parts[-2]) else None
    return PnlSample(ts=ts, instrument=instrument, net_pos=net_pos)


def parse_trace(lines: list[str]) -> tuple[dict[str, OrderEvents], list[PnlSample], dict]:
    """Parse trace lines into per-order event records and a per-instrument PnL/position timeline.

    sendOrderList lines carry no order id, so a submit is associated to the FIRST StatusReport
    that follows it. A single scalar "most recent submit" mis-associates interleaved sends
    (send A, send B, status A → A wrongly gets B's submit; B gets none) — Forge H1. Instead we
    keep a FIFO queue of pending submit timestamps, expire entries older than the association
    window, and bind each first StatusReport to the OLDEST in-window pending submit. Submits
    that never get a status (queue residue + expired) are reported so a dropped n is visible.

    Returns (orders, pnl_samples, {"unmatched_submits": int}).
    """
    orders: dict[str, OrderEvents] = {}
    pnl_samples: list[PnlSample] = []
    pending_submits: list[float] = []  # FIFO of sendOrderList epochs awaiting a StatusReport
    unmatched_submits = 0

    for raw in lines:
        m = _LINE_RE.match(raw.rstrip("\n"))
        if not m:
            continue
        epoch = float(m.group("epoch"))
        payload = m.group("payload").strip()

        if _SEND_RE.match(payload):
            pending_submits.append(epoch)
            continue

        pnl_m = _PNL_RE.match(payload)
        if pnl_m:
            sample = _parse_pnl_body(pnl_m.group("body"))
            if sample is not None:
                pnl_samples.append(sample)
            continue

        cb = _CALLBACK_RE.match(payload)
        if not cb:
            continue
        method = cb.group("method")
        oid = cb.group("oid")
        order = orders.get(oid)
        if order is None:
            order = OrderEvents(order_id=oid)
            orders[oid] = order
        order.last_event_ts = epoch

        if method == "StatusReport":
            if order.status_ts is None:
                order.status_ts = epoch
                # drop submits too old to belong to this (or any later) status
                while pending_submits and epoch - pending_submits[0] > _SUBMIT_ASSOC_MAX_S:
                    pending_submits.pop(0)
                    unmatched_submits += 1
                # bind the oldest in-window submit (FIFO: first sent → first working)
                if pending_submits and 0 <= epoch - pending_submits[0] <= _SUBMIT_ASSOC_MAX_S:
                    order.submit_ts = pending_submits.pop(0)
        elif method == "FillReport":
            if order.fill_ts is None:
                order.fill_ts = epoch

    unmatched_submits += len(pending_submits)  # submits that never matched a status
    return orders, pnl_samples, {"unmatched_submits": unmatched_submits}


def _position_transitions(pnl_samples: list[PnlSample],
                          instrument: str) -> list[tuple[float, int, int]]:
    """Per-instrument net-position step function → list of (ts, from_pos, to_pos) transitions.

    Uses the embedded PnL event ts (the true position-change time), which precedes the
    matching FillReport line ts by a few hundred ms.
    """
    pts = sorted((s.ts, s.net_pos) for s in pnl_samples if s.instrument == instrument)
    out: list[tuple[float, int, int]] = []
    prev: Optional[int] = None
    for ts, pos in pts:
        if prev is None:
            prev = pos
            continue
        if pos != prev:
            out.append((ts, prev, pos))
            prev = pos
    return out


# A fill is matched to the position transition it caused. The transition ts (embedded PnL
# event time) precedes the FillReport line ts by a few hundred ms, so the window is mostly
# backward-looking; the forward slack is kept SMALL so a SUBSEQUENT order's transition can't
# be claimed by this fill (Forge H3).
_FILL_TRANSITION_TOL_S = 5.0     # transition may precede the fill by up to this
_FILL_TRANSITION_SLACK_S = 0.5   # …and at most this far after (clock skew only)


def classify_and_pair(
    orders: dict[str, OrderEvents],
    pnl_samples: list[PnlSample],
    allow_fallback: bool = False,
) -> tuple[list[OrderEvents], list[RoundTrip], dict]:
    """Reconstruct position cycles and pair the opening order with the flattening order.

    Each filled order is matched to the net-position transition it caused, consuming each
    transition AT MOST ONCE (monotonic 1:1 per instrument — Forge H3) and binding to the
    EARLIEST unconsumed in-window transition, so a rapid scale-in can't pull the opening fill
    onto the scale transition:
      • from_pos 0 → ±N            opens a position (entry).
      • ±N → 0                     flattens it (exit/close) → one round-trip.
      • ±N → ∓M (opposite sign)    a DIRECT long↔short flip: closes the old cycle AND opens the
                                   opposite-side position with the SAME order (Forge H2).
      • ±N → ±M (same sign)        scales in/out WITHIN the open cycle — not a boundary.
    A scaled position (entry + adds + close) yields ONE round-trip.

    Instrument is attributed from the matched transition's instrument (Forge H4) — never a
    global nearest-PnL guess. A fill with in-window candidates on ≥2 instruments is ambiguous
    and counted, not guessed. A fill with NO matching transition is left unclassified unless
    `allow_fallback` opts into strict entry/exit alternation (Forge M1). All three coverage
    gaps (unclassified, ambiguous, fallback) are returned in `stats` so a dropped n is visible.

    Returns (entries, round_trips, stats).
    """
    filled = sorted(
        (o for o in orders.values() if o.fill_ts is not None),
        key=lambda o: o.fill_ts,  # type: ignore[arg-type,return-value]
    )

    instruments = sorted({s.instrument for s in pnl_samples if s.instrument is not None})
    transitions = {instr: _position_transitions(pnl_samples, instr) for instr in instruments}
    consumed = {instr: [False] * len(transitions[instr]) for instr in instruments}

    entries: list[OrderEvents] = []
    round_trips: list[RoundTrip] = []
    open_entry: dict[str, Optional[OrderEvents]] = {instr: None for instr in instruments}
    unclassified = 0
    ambiguous_instrument = 0
    no_position: list[OrderEvents] = []

    for o in filled:
        fill_ts: float = o.fill_ts  # type: ignore[assignment]
        # earliest unconsumed in-window transition per instrument
        cands: list[tuple[str, int, int, int]] = []  # (instr, idx, from_pos, to_pos)
        for instr in instruments:
            tl = transitions[instr]
            cm = consumed[instr]
            for i, (ts, fp, tp) in enumerate(tl):
                if cm[i]:
                    continue
                delta = fill_ts - ts
                if delta < -_FILL_TRANSITION_SLACK_S:
                    break  # transition is in the future beyond slack; later ones too
                if delta <= _FILL_TRANSITION_TOL_S:
                    cands.append((instr, i, fp, tp))
                    break  # earliest unconsumed in-window for this instrument
                # else delta > TOL: stale/too-old transition for this fill — skip
        if not cands:
            no_position.append(o)
            continue
        if len({c[0] for c in cands}) > 1:
            ambiguous_instrument += 1  # ≥2 instruments in window → unsafe to attribute
            continue

        instr, idx, from_pos, to_pos = cands[0]
        consumed[instr][idx] = True
        o.instrument = instr
        oe = open_entry[instr]

        if from_pos == 0 and to_pos != 0:
            entries.append(o)
            open_entry[instr] = o                        # position opened
        elif to_pos == 0 and from_pos != 0:
            if oe is not None:                           # flattened → close the cycle
                round_trips.append(RoundTrip(instrument=instr, entry=oe, exit=o))
                open_entry[instr] = None
            else:
                unclassified += 1                        # close with no open (shouldn't happen)
        elif (from_pos > 0) != (to_pos > 0):
            # direct long↔short flip: close the old cycle AND open the opposite side
            if oe is not None:
                round_trips.append(RoundTrip(instrument=instr, entry=oe, exit=o))
            entries.append(o)
            open_entry[instr] = o
        # else: same-sign scale in/out within the cycle — not a round-trip boundary

    fallback_fills = 0
    if no_position:
        if allow_fallback:
            # OPT-IN ONLY: no position data → strict entry/exit alternation (entry first).
            oe2: Optional[OrderEvents] = None
            expect_entry = True
            for o in sorted(no_position, key=lambda o: o.fill_ts):  # type: ignore[arg-type,return-value]
                if expect_entry:
                    entries.append(o)
                    oe2 = o
                elif oe2 is not None:
                    round_trips.append(RoundTrip(instrument=None, entry=oe2, exit=o))
                    oe2 = None
                expect_entry = not expect_entry
            fallback_fills = len(no_position)
        else:
            unclassified += len(no_position)  # surfaced, never silently fabricated

    stats = {
        "unclassified_fills": unclassified,
        "ambiguous_instrument_fills": ambiguous_instrument,
        "fallback_fills": fallback_fills,
    }
    return entries, round_trips, stats


def _pctile(vals: list[float], q: float) -> Optional[float]:
    if not vals:
        return None
    s = sorted(vals)
    if len(s) == 1:
        return s[0]
    idx = q * (len(s) - 1)
    lo, hi = int(idx), min(int(idx) + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (idx - lo)


def _summ(vals: list[float], unit: str) -> str:
    if not vals:
        return "  (no data)"
    return (
        f"  n={len(vals)}  "
        f"p50={_pctile(vals, 0.5):.1f}{unit}  "
        f"p90={_pctile(vals, 0.9):.1f}{unit}  "
        f"max={max(vals):.1f}{unit}  "
        f"mean={statistics.mean(vals):.1f}{unit}"
    )


def build_report(entries: list[OrderEvents], round_trips: list[RoundTrip],
                 slow_threshold_s: float, coverage: Optional[dict] = None) -> dict:
    coverage = coverage or {}
    submit_ack_ms = [
        (o.status_ts - o.submit_ts) * 1000
        for o in entries if o.submit_ts and o.status_ts
    ]
    submit_fill_ms = [
        (o.fill_ts - o.submit_ts) * 1000
        for o in entries if o.submit_ts and o.fill_ts
    ]
    managed_window_s = [
        rt.entry_fill_to_exit_submit_s for rt in round_trips
        if rt.entry_fill_to_exit_submit_s is not None
    ]
    rt_duration_s = [
        rt.entry_fill_to_exit_fill_s for rt in round_trips
        if rt.entry_fill_to_exit_fill_s is not None
    ]
    slow = [s for s in rt_duration_s if s > slow_threshold_s]
    fast = [s for s in rt_duration_s if s <= slow_threshold_s]
    slow_windows = [
        rt.entry_fill_to_exit_submit_s for rt in round_trips
        if rt.entry_fill_to_exit_fill_s is not None
        and rt.entry_fill_to_exit_fill_s > slow_threshold_s
        and rt.entry_fill_to_exit_submit_s is not None
    ]
    return {
        "entries_filled": len(entries),
        "round_trips": len(round_trips),
        "slow_threshold_s": slow_threshold_s,
        "fast_trades": len(fast),
        "slow_trades": len(slow),
        "entry_submit_to_ack_ms": submit_ack_ms,
        "entry_submit_to_fill_ms": submit_fill_ms,
        "managed_window_s": managed_window_s,
        "slow_managed_window_s": slow_windows,
        "round_trip_duration_s": rt_duration_s,
        # coverage — non-zero values mean some fills/submits were NOT counted above
        "unmatched_submits": coverage.get("unmatched_submits", 0),
        "unclassified_fills": coverage.get("unclassified_fills", 0),
        "ambiguous_instrument_fills": coverage.get("ambiguous_instrument_fills", 0),
        "fallback_fills": coverage.get("fallback_fills", 0),
    }


def render_text(report: dict, round_trips: list[RoundTrip]) -> str:
    out: list[str] = []
    out.append("═" * 92)
    out.append("NT / Rithmic order-routing timing analysis  (issue #661 AC-5)")
    out.append("═" * 92)
    out.append(f"Entries filled : {report['entries_filled']}")
    out.append(f"Round-trips    : {report['round_trips']}  "
               f"(fast ≤{report['slow_threshold_s']:.0f}s: {report['fast_trades']}, "
               f"slow >{report['slow_threshold_s']:.0f}s: {report['slow_trades']})")
    cov = (report.get("unmatched_submits", 0) + report.get("unclassified_fills", 0)
           + report.get("ambiguous_instrument_fills", 0) + report.get("fallback_fills", 0))
    if cov:
        out.append("")
        out.append("⚠ COVERAGE GAP — some events were NOT counted in the metrics above:")
        out.append(f"    unmatched_submits         : {report.get('unmatched_submits', 0)}  "
                   "(sendOrderList with no following StatusReport in window)")
        out.append(f"    unclassified_fills        : {report.get('unclassified_fills', 0)}  "
                   "(filled order with no matching position transition)")
        out.append(f"    ambiguous_instrument_fills: {report.get('ambiguous_instrument_fills', 0)}  "
                   "(in-window transitions on ≥2 instruments — not guessed)")
        out.append(f"    fallback_fills            : {report.get('fallback_fills', 0)}  "
                   "(paired by alternation, no position data — opt-in)")
    out.append("")
    out.append("Entry order round-trip (wire-observable):")
    out.append("  submit → ack :" + _summ(report["entry_submit_to_ack_ms"], "ms"))
    out.append("  submit → fill:" + _summ(report["entry_submit_to_fill_ms"], "ms"))
    out.append("")
    out.append("Managed window — entry fill → exit order SUBMIT (broker-side unprotected upper bound):")
    out.append("  all round-trips :" + _summ(report["managed_window_s"], "s"))
    out.append("  slow trades only:" + _summ(report["slow_managed_window_s"], "s"))
    out.append("  round-trip dur  :" + _summ(report["round_trip_duration_s"], "s"))
    if round_trips:
        out.append("")
        out.append("Per round-trip:")
        out.append(f"  {'instrument':<14}{'entry_fill (UTC)':<24}{'managed_window_s':>18}{'rt_dur_s':>12}")
        for rt in sorted(round_trips, key=lambda r: r.entry.fill_ts or 0):
            ef = _epoch_to_dt(rt.entry.fill_ts).isoformat(timespec="milliseconds") if rt.entry.fill_ts else "—"
            mw = rt.entry_fill_to_exit_submit_s
            rd = rt.entry_fill_to_exit_fill_s
            out.append(
                f"  {(rt.instrument or '?'):<14}{ef:<24}"
                f"{(f'{mw:.1f}' if mw is not None else '—'):>18}"
                f"{(f'{rd:.1f}' if rd is not None else '—'):>12}"
            )
    out.append("")
    out.append("─" * 92)
    out.append("LIMITATION — why this is NOT the literal stop-PLACEMENT gap AC-5 asked for:")
    out.append("  Ralph brackets are atomic (one CrossTrade webhook: entry + TP + SL). The NT stop/TP")
    out.append("  are LOCAL orders, transmitted to the broker only when TRIGGERED — so the broker")
    out.append("  order-routing trace never shows a stop/TP PLACEMENT event (no OCO, no cancel). NT's")
    out.append("  own Order/ATM trace is disabled, so the local placement timestamp is recorded nowhere.")
    out.append("  The numbers above are the wire-observable latencies; the managed window upper-bounds")
    out.append("  the broker-side unprotected interval but is dominated by holding time for slow trades.")
    out.append("")
    out.append("  To capture the TRUE entry-fill → stop-placement gap, do ONE of:")
    out.append("   • Enable NinjaTrader Order trace: Tools ▸ Options ▸ General ▸ Trace ▸ Order. Those")
    out.append("     lines use a different format than this Rithmic API trace and would need a parser")
    out.append("     branch added here (not yet implemented — the NT Order trace doesn't exist today).")
    out.append("   • Extend RalphFillsExporter.cs to subscribe to Account.OrderUpdate (today: only")
    out.append("     ExecutionUpdate) and emit OrderState.Submitted timestamps to the DB. ← recommended")
    out.append("─" * 92)
    return "\n".join(out)


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Analyze NT/Rithmic trace for bracket/order timing (#661).")
    ap.add_argument("trace_files", nargs="+", help="Rithmic order-routing trace file(s).")
    ap.add_argument("--slow-threshold", type=float, default=10.0,
                    help="Round-trip seconds above which a trade is 'slow' (default 10).")
    ap.add_argument("--json", action="store_true", help="Emit JSON instead of the text report.")
    ap.add_argument("--allow-no-position-fallback", action="store_true",
                    help="Opt in to pairing fills by strict entry/exit alternation when an "
                         "instrument has NO position data. Off by default — fabricates cycles.")
    args = ap.parse_args(argv)

    all_lines: list[str] = []
    for path in args.trace_files:
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                all_lines.extend(fh.readlines())
        except OSError as e:
            print(f"error: cannot read {path}: {e}", file=sys.stderr)
            return 2

    orders, pnl_samples, parse_stats = parse_trace(all_lines)
    entries, round_trips, classify_stats = classify_and_pair(
        orders, pnl_samples, allow_fallback=args.allow_no_position_fallback,
    )
    report = build_report(entries, round_trips, args.slow_threshold,
                          coverage={**parse_stats, **classify_stats})

    if args.json:
        print(json.dumps(report, indent=2, default=str))
    else:
        print(render_text(report, round_trips))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
