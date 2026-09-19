"""Mirror-independent, basis-relative price-frame sanity checks.

All inputs are injected so this module is usable without database, filesystem, or
third-party dependencies.
"""
from __future__ import annotations

from bisect import bisect_right
from datetime import date, datetime, timedelta, timezone
from math import isfinite
from statistics import median
import re
from typing import Callable, Mapping

SINGLE_FRAME_MIN_COHORT_FILLS = 8       # below this the basis median is not estimable
SINGLE_FRAME_MAD_K = 6.0                # robust-sigma multiplier (1.4826 * MAD)
SINGLE_FRAME_ABS_FLOOR_USD = 750.0      # dollar floor; never alarm tighter than this
SINGLE_FRAME_BASIS_SHIFT_USD = 400.0    # day-over-day basis move that is itself suspicious
SINGLE_FRAME_BASIS_MIN_SESSIONS = 3     # trailing sessions needed before a shift verdict
FROZEN_TICK_STALE_THRESHOLD_S = 300.0    # NT tick clock older than this at fill time => frozen frame
FROZEN_TICK_COVERAGE_MAX_GAP_S = 300.0   # heartbeat must have been RECEIVED within this of the fill

_ROOT_RE = re.compile(r"^[A-Za-z0-9]+$")
_NUMERIC_CONTRACT_RE = re.compile(r"^(\d{2})-(\d{2})$")
_NAMED_CONTRACT_RE = re.compile(r"^([A-Z]{3})(\d{2}|\d{4})$")
_MONTH_NUMBER = {
    "JAN": 1, "FEB": 2, "MAR": 3, "APR": 4, "MAY": 5, "JUN": 6,
    "JUL": 7, "AUG": 8, "SEP": 9, "OCT": 10, "NOV": 11, "DEC": 12,
}


def instrument_root(instrument: str | None) -> str | None:
    """Return the root from an execution instrument (``GC AUG26`` -> ``GC``)."""
    if not isinstance(instrument, str):
        return None
    token = instrument.strip().split(maxsplit=1)[0] if instrument.strip() else ""
    token = token.split(".", 1)[0]
    if not token or not _ROOT_RE.fullmatch(token):
        return None
    return token.upper()


def contract_key(instrument: str | None) -> str | None:
    """Return an exact, whitespace-normalized NinjaTrader contract key."""
    if not isinstance(instrument, str):
        return None
    normalized = " ".join(instrument.split())
    return normalized.upper() if normalized else None


def contract_month_key(instrument: str | None) -> str | None:
    """Return ``ROOT YYYY-MM`` for common NT contract spellings.

    Execution receipts use names such as ``MCL OCT26`` while the production
    resolver emits ``MCL 10-26``.  Roll-boundary classification must compare
    their contract identity rather than their presentation.
    """
    exact = contract_key(instrument)
    if exact is None:
        return None
    parts = exact.split()
    if len(parts) != 2:
        return None
    root, token = parts
    numeric = _NUMERIC_CONTRACT_RE.fullmatch(token)
    if numeric:
        month, year = int(numeric.group(1)), 2000 + int(numeric.group(2))
    else:
        named = _NAMED_CONTRACT_RE.fullmatch(token)
        if not named:
            return None
        month = _MONTH_NUMBER.get(named.group(1))
        year_token = named.group(2)
        year = int(year_token) + (2000 if len(year_token) == 2 else 0)
    if month is None or not 1 <= month <= 12 or not 2000 <= year <= 2199:
        return None
    return f"{root} {year:04d}-{month:02d}"


def _naive_utc(value) -> datetime | None:
    """Normalise a datetime to naive UTC; naive inputs are assumed UTC."""
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def _floor_minute_utc(value) -> datetime | None:
    """Normalise a datetime to a naive UTC, minute-floored timestamp."""
    value = _naive_utc(value)
    return value.replace(second=0, microsecond=0) if value is not None else None


def _finite_float(value) -> float | None:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if isfinite(out) else None


def _empty_assessment() -> dict:
    return {
        "cohorts": [],
        "outlier_count": 0,
        "outlier_cohort_count": 0,
        "basis_shift_count": 0,
        "roll_transition_unassessed_count": 0,
        "unassessed_cohort_count": 0,
        "unmatched_fill_count": 0,
        "assessed_cohort_count": 0,
        "sensitivity_usd_by_root": {},
    }


def assess_single_frame_prices(
    fills: list[dict],
    bar_lookup: Callable[[str, date], Mapping[datetime, tuple[float, float]] | None],
    point_value_by_root: dict[str, float],
    trailing_basis: dict[str, list[float]] | None = None,
    mad_k: float = SINGLE_FRAME_MAD_K,
    abs_floor_usd: float = SINGLE_FRAME_ABS_FLOOR_USD,
    min_cohort_fills: int = SINGLE_FRAME_MIN_COHORT_FILLS,
    basis_shift_usd: float = SINGLE_FRAME_BASIS_SHIFT_USD,
    basis_min_sessions: int = SINGLE_FRAME_BASIS_MIN_SESSIONS,
    contract_resolver: Callable[[str, date], str | None] | None = None,
) -> dict:
    """Assess injected fills against minute bars using a per-root/day basis.

    Invalid fills that cannot form a root/date cohort are ignored because they
    cannot be attributed to a reference series. Within a cohort, invalid or
    uncovered fills are explicitly counted as unmatched rather than clean.
    """
    grouped: dict[tuple[str, date], list[dict]] = {}
    for fill in fills or []:
        if not isinstance(fill, dict):
            continue
        root = instrument_root(fill.get("instrument"))
        minute = _floor_minute_utc(fill.get("nt_time"))
        if root is None or minute is None:
            continue
        grouped.setdefault((root, minute.date()), []).append(fill)

    assessment = _empty_assessment()
    trailing_basis = trailing_basis or {}
    try:
        mad_k_value = float(mad_k)
        floor_usd_value = float(abs_floor_usd)
        shift_usd_value = float(basis_shift_usd)
    except (TypeError, ValueError) as exc:
        raise ValueError("sanity thresholds must be numeric") from exc
    if not all(isfinite(value) and value >= 0 for value in (mad_k_value, floor_usd_value, shift_usd_value)):
        raise ValueError("sanity thresholds must be finite and non-negative")
    if min_cohort_fills < 1 or basis_min_sessions < 1:
        raise ValueError("minimum fill/session counts must be positive")

    for (root, session_date), cohort_fills in sorted(grouped.items(), key=lambda item: item[0]):
        record = {
            "root": root,
            "session_date": session_date,
            "status": None,
            "fill_count": len(cohort_fills),
            "assessed_count": 0,
            "unmatched_fill_count": 0,
            "basis_points": None,
            "basis_usd": None,
            "threshold_points": None,
            "sensitivity_usd": None,
            "outliers": [],
            "basis_shift": None,
            "roll_transition": None,
            "notes": [],
        }
        point_value = _finite_float(point_value_by_root.get(root))
        if point_value is None or point_value <= 0:
            record["status"] = "no_point_value"
            record["notes"].append(f"no usable point value for root {root}")
            assessment["cohorts"].append(record)
            continue

        try:
            bars = bar_lookup(root, session_date)
        except Exception as exc:  # injected source failure is an unavailable reference, never a clean pass
            bars = None
            record["notes"].append(f"bar lookup failed: {type(exc).__name__}")
        if not bars:
            record["status"] = "no_reference"
            record["unmatched_fill_count"] = len(cohort_fills)
            record["notes"].append("no bar reference available")
            assessment["cohorts"].append(record)
            continue

        normalized_bars = {}
        try:
            bar_items = bars.items()
        except AttributeError:
            bar_items = []
            record["notes"].append("bar reference is not a mapping")
        for timestamp, bar in bar_items:
            key = _floor_minute_utc(timestamp)
            if key is not None:
                normalized_bars[key] = bar

        assessed = []
        for fill in cohort_fills:
            fill_minute = _floor_minute_utc(fill.get("nt_time"))
            bar = normalized_bars.get(fill_minute)
            price = _finite_float(fill.get("price"))
            if bar is None or price is None:
                record["unmatched_fill_count"] += 1
                continue
            try:
                high, low = bar
            except (TypeError, ValueError):
                record["unmatched_fill_count"] += 1
                continue
            high_value, low_value = _finite_float(high), _finite_float(low)
            if high_value is None or low_value is None:
                record["unmatched_fill_count"] += 1
                continue
            bar_mid = (high_value + low_value) / 2.0
            assessed.append({
                "fill": fill,
                "minute": fill_minute,
                "price": price,
                "bar_mid": bar_mid,
                "dev": price - bar_mid,
            })

        record["assessed_count"] = len(assessed)
        if assessed:
            basis_points = float(median(item["dev"] for item in assessed))
            record["basis_points"] = basis_points
            record["basis_usd"] = basis_points * point_value

        if len(assessed) < min_cohort_fills:
            record["status"] = "insufficient_cohort"
            record["notes"].append(
                f"only {len(assessed)} assessed fill(s); need {min_cohort_fills} for an outlier verdict"
            )
            assessment["cohorts"].append(record)
            continue

        basis_points = record["basis_points"]
        mad = float(median(abs(item["dev"] - basis_points) for item in assessed))
        sigma = 1.4826 * mad
        threshold_points = max(mad_k_value * sigma, floor_usd_value / point_value)
        record["status"] = "assessed"
        record["threshold_points"] = threshold_points
        record["sensitivity_usd"] = threshold_points * point_value

        for item in assessed:
            residual_points = item["dev"] - basis_points
            if abs(residual_points) > threshold_points:
                fill = item["fill"]
                record["outliers"].append({
                    "account": fill.get("account"),
                    "live_strategy_id": fill.get("live_strategy_id"),
                    "nt_time": fill.get("nt_time"),
                    "price": item["price"],
                    "bar_mid": item["bar_mid"],
                    "residual_points": residual_points,
                    "residual_usd": residual_points * point_value,
                    "_sort_time": _naive_utc(fill.get("nt_time")) or item["minute"],
                })
        record["outliers"].sort(key=lambda item: (item["_sort_time"], str(item.get("account") or "")))
        for outlier in record["outliers"]:
            outlier.pop("_sort_time", None)

        prior = [value for value in trailing_basis.get(root, []) if _finite_float(value) is not None]
        prior = [_finite_float(value) for value in prior]
        if len(prior) >= basis_min_sessions:
            trailing = float(median(prior))
            delta_points = basis_points - trailing
            delta_usd = abs(delta_points) * point_value
            record["basis_shift"] = {
                "trailing_basis_points": trailing,
                "delta_points": delta_points,
                "delta_usd": delta_usd,
                "shifted": delta_usd > shift_usd_value,
            }
            if record["basis_shift"]["shifted"] and contract_resolver is not None:
                # A root-only bar series can switch to the incoming contract before
                # CrossTrade rolls the exact NT contract.  The resulting calendar
                # spread is a plausible explanation, but schedule metadata alone
                # cannot prove that the source frame was sound.  Mark the missing
                # exact-contract coverage while retaining the H basis-shift signal;
                # per-leg outlier detection remains active above as well.
                try:
                    parsed_source_contracts = [
                        contract_month_key(fill.get("instrument"))
                        for fill in cohort_fills
                    ]
                    source_contracts = sorted({
                        key for key in parsed_source_contracts if key is not None
                    })
                    expected_contract = contract_month_key(
                        contract_resolver(root, session_date)
                    )
                    next_contract = contract_month_key(
                        contract_resolver(root, session_date + timedelta(days=1))
                    )
                except Exception as exc:
                    record["notes"].append(
                        f"contract roll lookup failed: {type(exc).__name__}"
                    )
                else:
                    if (
                        expected_contract is not None
                        and next_contract is not None
                        and expected_contract != next_contract
                        and all(key is not None for key in parsed_source_contracts)
                        and source_contracts == [expected_contract]
                    ):
                        record["roll_transition"] = {
                            "source_contract": expected_contract,
                            "next_contract": next_contract,
                            "status": "exact_contract_reference_required",
                        }
                        record["notes"].append(
                            "whole-root basis shift overlaps the scheduled contract roll; "
                            "exact-contract reference required"
                        )
        else:
            record["notes"].append(
                f"basis shift unavailable: {len(prior)}/{basis_min_sessions} trailing sessions"
            )

        assessment["cohorts"].append(record)

    cohorts = assessment["cohorts"]
    assessment["outlier_count"] = sum(len(cohort["outliers"]) for cohort in cohorts)
    assessment["outlier_cohort_count"] = sum(1 for cohort in cohorts if cohort["outliers"])
    assessment["basis_shift_count"] = sum(
        1 for cohort in cohorts
        if cohort["basis_shift"] and cohort["basis_shift"]["shifted"]
    )
    assessment["roll_transition_unassessed_count"] = sum(
        1 for cohort in cohorts if cohort.get("roll_transition")
    )
    assessment["unassessed_cohort_count"] = sum(
        1 for cohort in cohorts if cohort["status"] != "assessed"
    )
    assessment["unmatched_fill_count"] = sum(cohort["unmatched_fill_count"] for cohort in cohorts)
    assessment["assessed_cohort_count"] = sum(
        1 for cohort in cohorts if cohort["status"] == "assessed"
    )
    for cohort in cohorts:
        sensitivity = cohort["sensitivity_usd"]
        root = cohort["root"]
        if sensitivity is not None:
            assessment["sensitivity_usd_by_root"][root] = max(
                sensitivity, assessment["sensitivity_usd_by_root"].get(root, sensitivity)
            )
    return assessment


def build_single_frame_findings(assessment: dict) -> list[dict]:
    """Build H/G sanity findings without ever contributing Category-F findings."""
    findings = []
    cohorts = assessment.get("cohorts", []) if isinstance(assessment, dict) else []
    for cohort in cohorts:
        root = cohort.get("root")
        session_date = cohort.get("session_date")
        date_label = session_date.isoformat() if hasattr(session_date, "isoformat") else str(session_date)
        outliers = cohort.get("outliers") or []
        if outliers:
            accounts = sorted({str(outlier.get("account")) for outlier in outliers if outlier.get("account") is not None})
            max_residual = max(abs(float(outlier["residual_usd"])) for outlier in outliers)
            findings.append({
                "kind": "H_SINGLE_FRAME_PRICE_OUTLIER",
                "root": root,
                "session_date": session_date,
                "sensitivity_usd": cohort.get("sensitivity_usd"),
                "outlier_count": len(outliers),
                "max_residual_usd": max_residual,
                "accounts": accounts,
                "detail": (
                    f"{root} {date_label}: {len(outliers)} basis-relative price-frame outlier(s) "
                    f"at a minimum detectable per-leg frame error of ${cohort.get('sensitivity_usd', 0):,.2f}."
                ),
            })
    for cohort in cohorts:
        shift = cohort.get("basis_shift")
        if shift and shift.get("shifted"):
            root = cohort.get("root")
            session_date = cohort.get("session_date")
            date_label = session_date.isoformat() if hasattr(session_date, "isoformat") else str(session_date)
            roll_transition = cohort.get("roll_transition")
            if roll_transition:
                findings.append({
                    "kind": "G_SINGLE_FRAME_ROLL_TRANSITION_UNASSESSED",
                    "root": root,
                    "session_date": session_date,
                    "delta_usd": shift["delta_usd"],
                    "source_contract": roll_transition["source_contract"],
                    "next_contract": roll_transition["next_contract"],
                    "detail": (
                        f"{root} {date_label}: ${shift['delta_usd']:,.2f} whole-root basis move "
                        f"over scheduled roll {roll_transition['source_contract']} -> "
                        f"{roll_transition['next_contract']}; exact-contract reference required."
                    ),
                })
            findings.append({
                "kind": "H_SINGLE_FRAME_BASIS_SHIFT",
                "root": root,
                "session_date": session_date,
                "delta_usd": shift["delta_usd"],
                "trailing_basis_points": shift["trailing_basis_points"],
                "basis_points": cohort.get("basis_points"),
                "detail": (
                    f"{root} {date_label}: basis moved ${shift['delta_usd']:,.2f} from the trailing "
                    "median; the whole-root price frame is in question."
                ),
            })
    for cohort in cohorts:
        if cohort.get("status") == "assessed":
            continue
        root = cohort.get("root")
        session_date = cohort.get("session_date")
        date_label = session_date.isoformat() if hasattr(session_date, "isoformat") else str(session_date)
        status = cohort.get("status")
        findings.append({
            "kind": "G_SINGLE_FRAME_UNASSESSED",
            "root": root,
            "session_date": session_date,
            "status": status,
            "fill_count": cohort.get("fill_count", 0),
            "detail": f"{root} {date_label}: single-frame sanity unassessed ({status}).",
        })
    return findings


def format_single_frame_alert_cohort(
    finding: dict, sensitivity_by_root: Mapping[str, float]
) -> str:
    """Render the detector leg that actually caused an H finding.

    A basis-shift alert is governed by its measured shift threshold, not by the
    independent per-leg outlier floor.  Keeping this distinction here prevents
    operator recommendations from turning a whole-root signal into a fictitious
    ``$750 per-leg`` finding.
    """
    root = finding.get("root", "?")
    if finding.get("kind") == "H_SINGLE_FRAME_BASIS_SHIFT":
        return f"{root} (whole-root basis shift ${finding.get('delta_usd', 0.0):,.2f})"
    sensitivity = finding.get(
        "sensitivity_usd", sensitivity_by_root.get(root, 0.0)
    )
    return f"{root} (minimum detectable per-leg frame error ${sensitivity:,.2f})"


def print_single_frame_sanity(assessment: dict) -> None:
    """Print the compact operator-facing single-frame sanity section."""
    cohorts = assessment.get("cohorts", []) if isinstance(assessment, dict) else []
    print("\nSINGLE-FRAME PRICE SANITY — basis-relative source fills (no mirror required)")
    if not cohorts:
        print("  · No source-fill cohorts available")
        return
    for cohort in cohorts:
        root = cohort.get("root", "?")
        session_date = cohort.get("session_date")
        date_label = session_date.isoformat() if hasattr(session_date, "isoformat") else str(session_date)
        if cohort.get("status") == "assessed":
            sensitivity = cohort.get("sensitivity_usd", 0.0)
            if cohort.get("outliers"):
                verdict = "⚠ OUTLIERS"
            elif cohort.get("roll_transition"):
                verdict = "⚠ ALERT + COVERAGE-LIMITED"
            else:
                verdict = "✓ clean"
            print(
                f"  {verdict} {root} {date_label} fills={cohort.get('assessed_count', 0)}/"
                f"{cohort.get('fill_count', 0)} minimum detectable per-leg frame error=${sensitivity:,.2f}"
            )
            for outlier in cohort.get("outliers") or []:
                print(
                    f"    ⚠ {outlier.get('account') or '?'} {outlier.get('nt_time')} "
                    f"price={outlier.get('price')} bar_mid={outlier.get('bar_mid'):,.4f} "
                    f"residual=${outlier.get('residual_usd', 0.0):,.2f}"
                )
            shift = cohort.get("basis_shift")
            if shift is None:
                notes = [note for note in cohort.get("notes", []) if "basis shift unavailable" in note]
                if notes:
                    print(f"    · {notes[0]}")
            elif shift.get("shifted"):
                roll_transition = cohort.get("roll_transition")
                if roll_transition:
                    print(
                        f"    ⚠ basis shift=${shift['delta_usd']:,.2f} from trailing median\n"
                        f"    ⚑ ROLL-TRANSITION UNASSESSED; "
                        f"{roll_transition['source_contract']} -> {roll_transition['next_contract']} "
                        "requires an exact-contract reference before clearing the alert"
                    )
                else:
                    print(f"    ⚠ basis shift=${shift['delta_usd']:,.2f} from trailing median")
        else:
            notes = "; ".join(cohort.get("notes") or []) or str(cohort.get("status"))
            print(
                f"  ⚑ UNASSESSED {root} {date_label} status={cohort.get('status')} "
                f"fills={cohort.get('fill_count', 0)} — {notes}"
            )


def _empty_frozen_tick_assessment() -> dict:
    return {
        "cohorts": [],
        "frozen_fill_count": 0,
        "frozen_cohort_count": 0,
        "unassessed_cohort_count": 0,
        "uncovered_fill_count": 0,
        "assessed_cohort_count": 0,
        "max_frozen_age_s": None,
    }


def assess_frozen_tick_frames(
    fills: list[dict],
    heartbeats: list[dict],
    stale_threshold_s: float = FROZEN_TICK_STALE_THRESHOLD_S,
    coverage_max_gap_s: float = FROZEN_TICK_COVERAGE_MAX_GAP_S,
) -> dict:
    """Assess whether source fills used an NT tick clock frozen at fill time.

    Heartbeats are matched by their exact contract, not their root: a fresh
    back-month heartbeat must never hide a frozen traded/front-month contract.
    Invalid or uncovered fills remain visible as unassessed rather than clean.
    """
    stale_threshold = _finite_float(stale_threshold_s)
    coverage_max_gap = _finite_float(coverage_max_gap_s)
    if (
        stale_threshold is None
        or coverage_max_gap is None
        or stale_threshold < 0
        or coverage_max_gap < 0
    ):
        raise ValueError("frozen-tick thresholds must be finite and non-negative")

    grouped: dict[tuple[str, date], list[dict]] = {}
    for fill in fills or []:
        if not isinstance(fill, dict):
            continue
        root = instrument_root(fill.get("instrument"))
        fill_time = _naive_utc(fill.get("nt_time"))
        if root is None or fill_time is None:
            continue
        grouped.setdefault((root, fill_time.date()), []).append(fill)

    # Keep a known-contract entry even when its timestamp is malformed, so it
    # reports as coverage unavailable rather than as a misleading absent series.
    heartbeat_rows: dict[str, list[tuple[datetime | None, datetime | None, dict]]] = {}
    for heartbeat in heartbeats or []:
        if not isinstance(heartbeat, dict):
            continue
        key = contract_key(heartbeat.get("instrument"))
        if key is None:
            continue
        heartbeat_rows.setdefault(key, []).append((
            _naive_utc(heartbeat.get("received_at")),
            _naive_utc(heartbeat.get("last_tick_utc")),
            heartbeat,
        ))

    heartbeat_index: dict[str, tuple[list[datetime], list[tuple[datetime, datetime | None, dict]]]] = {}
    for key, rows in heartbeat_rows.items():
        valid_received = [row for row in rows if row[0] is not None]
        valid_received.sort(key=lambda row: row[0])
        heartbeat_index[key] = (
            [row[0] for row in valid_received],
            [(row[0], row[1], row[2]) for row in valid_received],
        )

    assessment = _empty_frozen_tick_assessment()
    for (root, session_date), cohort_fills in sorted(grouped.items(), key=lambda item: item[0]):
        record = {
            "root": root,
            "session_date": session_date,
            "status": "unassessed",
            "fill_count": len(cohort_fills),
            "assessed_count": 0,
            "frozen_count": 0,
            "uncovered_count": 0,
            "max_frozen_age_s": None,
            "contracts": sorted({
                key for key in (contract_key(fill.get("instrument")) for fill in cohort_fills)
                if key is not None
            }),
            "frozen_fills": [],
            "notes": [],
        }
        for fill in cohort_fills:
            key = contract_key(fill.get("instrument"))
            fill_time = _naive_utc(fill.get("nt_time"))
            if key is None or fill_time is None:
                # ``fill_time`` is known valid from cohort formation, but retain this
                # branch so malformed injected input never becomes a clean verdict.
                record["uncovered_count"] += 1
                if "fill has no usable contract key" not in record["notes"]:
                    record["notes"].append("fill has no usable contract key")
                continue
            if key not in heartbeat_rows:
                record["uncovered_count"] += 1
                if "no heartbeat series for one or more contracts" not in record["notes"]:
                    record["notes"].append("no heartbeat series for one or more contracts")
                continue

            received_times, series = heartbeat_index[key]
            index = bisect_right(received_times, fill_time) - 1
            if index < 0:
                record["uncovered_count"] += 1
                if "no heartbeat at or before one or more fills" not in record["notes"]:
                    record["notes"].append("no heartbeat at or before one or more fills")
                continue
            received_at, last_tick_utc, heartbeat = series[index]
            coverage_age_s = (fill_time - received_at).total_seconds()
            if coverage_age_s > coverage_max_gap or last_tick_utc is None:
                record["uncovered_count"] += 1
                note = (
                    "heartbeat coverage gap for one or more fills"
                    if coverage_age_s > coverage_max_gap
                    else "heartbeat missing usable last_tick_utc"
                )
                if note not in record["notes"]:
                    record["notes"].append(note)
                continue

            frozen_age_s = (fill_time - last_tick_utc).total_seconds()
            record["assessed_count"] += 1
            if frozen_age_s > stale_threshold:
                record["frozen_count"] += 1
                record["max_frozen_age_s"] = max(
                    frozen_age_s,
                    record["max_frozen_age_s"] if record["max_frozen_age_s"] is not None else frozen_age_s,
                )
                record["frozen_fills"].append({
                    "account": fill.get("account"),
                    "contract": key,
                    "nt_time": fill.get("nt_time"),
                    "price": _finite_float(fill.get("price")),
                    "frozen_age_s": frozen_age_s,
                    "heartbeat_age_s": coverage_age_s,
                    "last_tick_utc": heartbeat.get("last_tick_utc"),
                    "heartbeat_received_at": heartbeat.get("received_at"),
                    "source": heartbeat.get("source"),
                    "provider": heartbeat.get("provider"),
                    "quote_snapshot_ok": heartbeat.get("quote_snapshot_ok"),
                    "_sort_time": fill_time,
                })

        record["status"] = "assessed" if record["assessed_count"] else "unassessed"
        record["frozen_fills"].sort(
            key=lambda item: (item["_sort_time"], str(item.get("account") or ""))
        )
        for frozen_fill in record["frozen_fills"]:
            frozen_fill.pop("_sort_time", None)
        assessment["cohorts"].append(record)

    cohorts = assessment["cohorts"]
    assessment["frozen_fill_count"] = sum(cohort["frozen_count"] for cohort in cohorts)
    assessment["frozen_cohort_count"] = sum(1 for cohort in cohorts if cohort["frozen_count"])
    assessment["unassessed_cohort_count"] = sum(
        1 for cohort in cohorts if cohort["status"] != "assessed"
    )
    assessment["uncovered_fill_count"] = sum(cohort["uncovered_count"] for cohort in cohorts)
    assessment["assessed_cohort_count"] = sum(
        1 for cohort in cohorts if cohort["status"] == "assessed"
    )
    ages = [cohort["max_frozen_age_s"] for cohort in cohorts if cohort["max_frozen_age_s"] is not None]
    assessment["max_frozen_age_s"] = max(ages) if ages else None
    return assessment


def build_frozen_tick_findings(assessment: dict) -> list[dict]:
    """Build H/G frozen-tick findings without Category-F leakage."""
    findings = []
    cohorts = assessment.get("cohorts", []) if isinstance(assessment, dict) else []
    for cohort in cohorts:
        root = cohort.get("root")
        session_date = cohort.get("session_date")
        date_label = session_date.isoformat() if hasattr(session_date, "isoformat") else str(session_date)
        frozen_fills = cohort.get("frozen_fills") or []
        if cohort.get("frozen_count", 0) > 0:
            max_age_s = cohort.get("max_frozen_age_s")
            max_age_minutes = (float(max_age_s) / 60.0) if max_age_s is not None else 0.0
            findings.append({
                "kind": "H_FROZEN_TICK_FRAME",
                "root": root,
                "session_date": session_date,
                "frozen_count": cohort.get("frozen_count", 0),
                "max_frozen_age_s": max_age_s,
                "accounts": sorted({
                    str(fill.get("account")) for fill in frozen_fills
                    if fill.get("account") is not None
                }),
                "contracts": cohort.get("contracts") or [],
                "sources": sorted({
                    str(fill.get("source")) for fill in frozen_fills if fill.get("source")
                }),
                "providers": sorted({
                    str(fill.get("provider")) for fill in frozen_fills if fill.get("provider")
                }),
                "detail": (
                    f"{root} {date_label}: {cohort.get('frozen_count', 0)} fill(s) used an NT tick "
                    f"frame frozen up to {max_age_minutes:.1f} minutes; "
                    f"source={','.join(sorted({str(fill.get('source')) for fill in frozen_fills if fill.get('source')})) or 'unknown'} "
                    f"provider={','.join(sorted({str(fill.get('provider')) for fill in frozen_fills if fill.get('provider')})) or 'unknown'}."
                ),
            })
        # PARTIAL coverage must publish itself too. A cohort that assessed SOME
        # fills is "assessed", but its uncovered legs are exactly the ones a
        # frozen clock could be hiding behind — folding them into a clean verdict
        # is the fail-open this layer exists to prevent (#1413).
        if cohort.get("status") != "assessed" or cohort.get("uncovered_count", 0) > 0:
            findings.append({
                "kind": "G_FROZEN_TICK_UNASSESSED",
                "root": root,
                "session_date": session_date,
                "status": cohort.get("status"),
                "uncovered_count": cohort.get("uncovered_count", 0),
                "fill_count": cohort.get("fill_count", 0),
                "detail": (
                    f"{root} {date_label}: frozen-tick frame "
                    f"{'partially ' if cohort.get('status') == 'assessed' else ''}unassessed; "
                    f"{cohort.get('uncovered_count', 0)}/{cohort.get('fill_count', 0)} fill(s) uncovered."
                ),
            })
    return findings


def print_frozen_tick_frames(assessment: dict) -> None:
    """Print the compact operator-facing frozen NT tick-frame section."""
    cohorts = assessment.get("cohorts", []) if isinstance(assessment, dict) else []
    print("\nFROZEN NT TICK FRAME — sim-master tick-clock liveness at fill time (no mirror required)")
    if not cohorts:
        print("  · No source-fill cohorts available")
        return
    for cohort in cohorts:
        root = cohort.get("root", "?")
        session_date = cohort.get("session_date")
        date_label = session_date.isoformat() if hasattr(session_date, "isoformat") else str(session_date)
        if cohort.get("status") == "assessed":
            verdict = "⚠ FROZEN" if cohort.get("frozen_count") else "✓ clean"
            uncovered = cohort.get("uncovered_count", 0)
            partial = f" ⚑ {uncovered} uncovered leg(s)" if uncovered else ""
            print(
                f"  {verdict} {root} {date_label} fills={cohort.get('assessed_count', 0)}/"
                f"{cohort.get('fill_count', 0)}{partial}"
            )
            for frozen_fill in cohort.get("frozen_fills") or []:
                print(
                    f"    ⚠ {frozen_fill.get('account') or '?'} {frozen_fill.get('contract') or '?'} "
                    f"{frozen_fill.get('nt_time')} price={frozen_fill.get('price')} "
                    f"frozen_age={frozen_fill.get('frozen_age_s', 0.0) / 60.0:.1f}m "
                    f"heartbeat_age={frozen_fill.get('heartbeat_age_s', 0.0):.1f}s "
                    f"source={frozen_fill.get('source') or 'unknown'} "
                    f"provider={frozen_fill.get('provider') or 'unknown'} "
                    f"quotes={'live' if frozen_fill.get('quote_snapshot_ok') is True else 'unknown'}"
                )
        else:
            notes = "; ".join(cohort.get("notes") or []) or "no heartbeat coverage"
            print(
                f"  ⚑ UNASSESSED {root} {date_label} fills={cohort.get('fill_count', 0)} "
                f"uncovered={cohort.get('uncovered_count', 0)} — {notes}"
            )
