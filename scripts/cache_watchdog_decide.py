#!/usr/bin/env python3
"""Severity-aware alert decision for the active-instrument cache watchdog (issue #1342).

Split out of ``scripts/backfill_silent_watchdog.sh`` so the suppression logic can be
exercised without pandas or a parquet fixture: the shell wrapper measures the caches
(``MEASURE|`` lines on stdin) and this module decides band, severity, fire-vs-suppress,
and the next persisted state.

Pre-#1342 the wrapper hashed a per-symbol boolean (``SYM:thin``), so a symbol degrading
299d -> 27d produced an identical fingerprint and stayed suppressed. State is now a JSON
snapshot of the last ALERTED bands and spans, and a run re-alerts on any of:

* the unhealthy symbol set changing,
* a symbol crossing into a worse band,
* a symbol losing ``--span-drop-days`` of span versus the last alerted snapshot,
* a hard-floor (CRITICAL) breach persisting, re-fired at most every
  ``--critical-refire-hours``,
* the live-seat escalation query being unavailable (never suppress blind),
* a heartbeat after ``--heartbeat-runs`` consecutive suppressed runs.

stdin  : ``MEASURE|<symbol>|<status>|<span_days>|<end_age_days>`` (blank numerics allowed)
         status is ``ok``, ``missing`` or ``unreadable=<ExceptionType>``
stdout : ``VERDICT|``, ``SEVERITY|``, ``REASON|``, ``SUMMARY|``, ``ONELINE|`` lines
exit   : 0 when every symbol is healthy, 1 when at least one is unhealthy,
         2 on malformed input (the wrapper treats that as fatal)
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

BANDS = ["ok", "target", "degraded", "critical"]
CRITICAL = "critical"
UNAVAILABLE = "UNAVAILABLE"


def worse(left: str, right: str) -> str:
    return BANDS[max(BANDS.index(left), BANDS.index(right))]


def parse_args(argv):
    parser = argparse.ArgumentParser(add_help=True)
    parser.add_argument("--target-days", type=float, required=True)
    parser.add_argument("--degraded-days", type=float, required=True)
    parser.add_argument("--hard-floor-days", type=float, required=True)
    parser.add_argument("--max-end-age-days", type=float, required=True)
    parser.add_argument("--span-drop-days", type=float, required=True)
    parser.add_argument("--heartbeat-runs", type=int, required=True)
    parser.add_argument("--critical-refire-hours", type=float, required=True)
    parser.add_argument("--state-in", required=True)
    parser.add_argument("--state-out", required=True)
    parser.add_argument("--detail-out", required=True)
    # ``UNAVAILABLE`` means the seat query FAILED. An empty string means it succeeded and
    # returned no enabled seats — a legitimate, non-blinding result.
    parser.add_argument("--seats", required=True)
    parser.add_argument("--now", default=None, help="ISO8601 override for deterministic tests")
    return parser.parse_args(argv)


def parse_seats(spec):
    if spec == UNAVAILABLE:
        return {}, False
    seats = {}
    for entry in spec.split(";"):
        entry = entry.strip()
        if not entry:
            continue
        parts = [part.strip() for part in entry.split("|")]
        if len(parts) != 4:
            continue
        root, seat_id, account, role = parts
        seats.setdefault(root, []).append("seat {0} {1} {2}".format(seat_id, account, role))
    return seats, True


def parse_measurements(stream):
    measurements = {}
    for raw in stream:
        line = raw.strip()
        if not line:
            continue
        if not line.startswith("MEASURE|"):
            raise ValueError("unrecognised input line: {0!r}".format(line))
        parts = line.split("|")
        if len(parts) != 5:
            raise ValueError("malformed MEASURE line: {0!r}".format(line))
        _, symbol, status, span_raw, end_age_raw = parts
        if not symbol or not status:
            raise ValueError("MEASURE line missing symbol or status: {0!r}".format(line))

        def number(text):
            text = text.strip()
            if not text:
                return None
            value = float(text)
            # `nan`/`inf` would silently disable every comparison below, which is the
            # exact class of silence this watchdog exists to prevent.
            if value != value or value in (float("inf"), float("-inf")):
                raise ValueError("non-finite number in MEASURE line: {0!r}".format(line))
            return value

        measurements[symbol] = {
            "status": status,
            "span_days": number(span_raw),
            "end_age_days": number(end_age_raw),
        }
    return measurements


def classify(measurements, seats, opts):
    """Band every unhealthy symbol, applying the live-seat escalation."""
    current = {}
    for symbol in sorted(measurements):
        entry = measurements[symbol]
        status = entry["status"]
        span_days = entry["span_days"]
        problems = []
        band = "ok"
        if status == "missing":
            problems.append("missing")
            band = CRITICAL
            span_days = None
        elif status.startswith("unreadable"):
            problems.append(status)
            band = CRITICAL
            span_days = None
        elif status != "ok":
            problems.append(status)
            band = CRITICAL
        else:
            if span_days is None:
                problems.append("span-unmeasured")
                band = CRITICAL
            else:
                if span_days < opts.hard_floor_days:
                    problems.append(
                        "span={0:.1f}d<{1:g}d(hard-floor)".format(span_days, opts.hard_floor_days)
                    )
                    band = worse(band, CRITICAL)
                elif span_days < opts.degraded_days:
                    problems.append(
                        "span={0:.1f}d<{1:g}d(degraded)".format(span_days, opts.degraded_days)
                    )
                    band = worse(band, "degraded")
                elif span_days < opts.target_days:
                    problems.append(
                        "span={0:.1f}d<{1:g}d(target)".format(span_days, opts.target_days)
                    )
                    band = worse(band, "target")
            end_age = entry["end_age_days"]
            if end_age is not None and end_age > opts.max_end_age_days:
                problems.append("end_age={0:.1f}d>{1:g}d".format(end_age, opts.max_end_age_days))
                band = worse(band, "degraded")
        if band == "ok":
            continue
        symbol_seats = seats.get(symbol, [])
        escalated = False
        if symbol_seats and band != CRITICAL:
            band = BANDS[min(BANDS.index(band) + 1, len(BANDS) - 1)]
            escalated = True
        current[symbol] = {
            "band": band,
            "span_days": round(span_days, 1) if span_days is not None else None,
            "problems": ",".join(problems),
            "seats": symbol_seats,
            "escalated": escalated,
        }
    return current


def load_prior(path):
    """A legacy bare-sha256 state file fails to parse and is treated as no prior state,
    which makes the next run FIRE — the safe direction across the format change."""
    state_path = Path(path)
    if not state_path.is_file():
        return None
    try:
        parsed = json.loads(state_path.read_text())
    except (OSError, ValueError):
        return None
    if isinstance(parsed, dict) and isinstance(parsed.get("alerted"), dict):
        return parsed
    return None


def decide(current, prior, seat_query_ok, opts, now):
    prior_alerted = prior.get("alerted", {}) if prior else {}
    prior_symbols = prior_alerted.get("symbols") if prior else None
    if not isinstance(prior_symbols, dict):
        prior_symbols = {}
    try:
        suppressed_runs = max(0, int(prior.get("suppressed_runs", 0))) if prior else 0
    except (TypeError, ValueError):
        suppressed_runs = 0

    hours_since_alert = None
    raw_at = prior_alerted.get("at") if prior else None
    if isinstance(raw_at, str):
        try:
            last = datetime.fromisoformat(raw_at.replace("Z", "+00:00"))
        except ValueError:
            last = None
        if last is not None:
            if last.tzinfo is None:
                last = last.replace(tzinfo=timezone.utc)
            hours_since_alert = (now - last).total_seconds() / 3600

    reasons = []
    if prior is None:
        reasons.append("no prior alerted state")
        return reasons, suppressed_runs, prior_alerted

    added = sorted(set(current) - set(prior_symbols))
    removed = sorted(set(prior_symbols) - set(current))
    if added or removed:
        parts = []
        if added:
            parts.append("+" + ",".join(added))
        if removed:
            parts.append("-" + ",".join(removed))
        reasons.append("unhealthy set changed (" + " ".join(parts) + ")")

    for symbol in sorted(current):
        info = current[symbol]
        entry = prior_symbols.get(symbol)
        if not isinstance(entry, dict):
            continue
        was_band = entry.get("band") if entry.get("band") in BANDS else None
        if was_band is not None and BANDS.index(info["band"]) > BANDS.index(was_band):
            reasons.append("{0} worsened {1} -> {2}".format(symbol, was_band, info["band"]))
        was_span = entry.get("span_days")
        now_span = info["span_days"]
        if isinstance(was_span, (int, float)) and isinstance(now_span, (int, float)):
            lost = float(was_span) - float(now_span)
            if lost >= opts.span_drop_days:
                reasons.append(
                    "{0} lost {1:.1f}d of span ({2:.1f}d -> {3:.1f}d)".format(
                        symbol, lost, float(was_span), float(now_span)
                    )
                )

    if reasons:
        return reasons, suppressed_runs, prior_alerted

    max_band = max((info["band"] for info in current.values()), key=BANDS.index)
    refire_due = hours_since_alert is None or hours_since_alert >= opts.critical_refire_hours
    age = "unknown" if hours_since_alert is None else "{0:.1f}h".format(hours_since_alert)
    if max_band == CRITICAL and refire_due:
        reasons.append("hard-floor breach persists and is never suppressed (last alert {0} ago)".format(age))
    elif not seat_query_ok and refire_due:
        reasons.append(
            "live-seat escalation unavailable — refusing to suppress blind (last alert {0} ago)".format(age)
        )
    elif opts.heartbeat_runs > 0 and suppressed_runs + 1 >= opts.heartbeat_runs:
        reasons.append(
            "heartbeat: unhealthy through {0} consecutive suppressed runs".format(suppressed_runs + 1)
        )
    return reasons, suppressed_runs, prior_alerted


def render_detail(current):
    ordered = sorted(current.items(), key=lambda kv: (-BANDS.index(kv[1]["band"]), kv[0]))
    lines = []
    for symbol, info in ordered:
        line = "{0:<8} {1}:{2}".format(info["band"].upper(), symbol, info["problems"])
        if info["seats"]:
            line += " [" + "; ".join(info["seats"]) + "]"
        if info["escalated"]:
            line += " ESCALATED(live seat)"
        lines.append(line)
    return "\n".join(lines)


def render_summary(current, seat_query_ok):
    counts = {}
    for info in current.values():
        counts[info["band"]] = counts.get(info["band"], 0) + 1
    summary = ", ".join(
        "{0} {1}".format(counts[band], band) for band in reversed(BANDS) if counts.get(band)
    )
    seated = sorted(symbol for symbol, info in current.items() if info["seats"])
    if seated:
        summary += "; live-seat symbols: {0}".format(",".join(seated))
    if not seat_query_ok:
        summary += "; live-seat escalation UNAVAILABLE"
    return summary


def main(argv=None):
    opts = parse_args(argv if argv is not None else sys.argv[1:])
    if opts.now:
        now = datetime.fromisoformat(opts.now.replace("Z", "+00:00"))
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
    else:
        now = datetime.now(timezone.utc)

    try:
        measurements = parse_measurements(sys.stdin)
    except ValueError as exc:
        sys.stderr.write("cache_watchdog_decide: {0}\n".format(exc))
        return 2
    if not measurements:
        sys.stderr.write("cache_watchdog_decide: no MEASURE lines on stdin\n")
        return 2

    seats, seat_query_ok = parse_seats(opts.seats)
    current = classify(measurements, seats, opts)
    detail_path = Path(opts.detail_out)

    if not current:
        print("VERDICT|healthy")
        detail_path.write_text("")
        return 0

    reasons, suppressed_runs, prior_alerted = decide(
        current, load_prior(opts.state_in), seat_query_ok, opts, now
    )
    max_band = max((info["band"] for info in current.values()), key=BANDS.index)
    severity = "CRITICAL" if max_band == CRITICAL else "WARNING"
    verdict = "fire" if reasons else "suppress"

    if verdict == "fire":
        new_state = {
            "version": 2,
            "suppressed_runs": 0,
            "alerted": {
                "at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "max_band": max_band,
                "severity": severity,
                "symbols": {
                    symbol: {
                        "band": info["band"],
                        "span_days": info["span_days"],
                        "problems": info["problems"],
                    }
                    for symbol, info in sorted(current.items())
                },
            },
        }
    else:
        # The ALERTED snapshot is deliberately immutable across suppressed runs: it is the
        # baseline the span-drop comparison measures against. Refreshing it every run would
        # let a 1d/day decay never accumulate to the drop threshold.
        new_state = {"version": 2, "suppressed_runs": suppressed_runs + 1, "alerted": prior_alerted}
    Path(opts.state_out).write_text(json.dumps(new_state, sort_keys=True))
    detail_path.write_text(render_detail(current))

    print("VERDICT|{0}".format(verdict))
    print("SEVERITY|{0}".format(severity))
    print("REASON|{0}".format("; ".join(reasons) if reasons else "no severity change"))
    print("SUMMARY|{0}".format(render_summary(current, seat_query_ok)))
    print(
        "ONELINE|"
        + ";".join(
            "{0}:{1}".format(symbol, info["problems"]) for symbol, info in sorted(current.items())
        )
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
