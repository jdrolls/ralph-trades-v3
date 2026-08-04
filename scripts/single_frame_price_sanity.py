"""Mirror-independent, basis-relative price-frame sanity checks.

All inputs are injected so this module is usable without database, filesystem, or
third-party dependencies.
"""
from __future__ import annotations

from datetime import date, datetime, timezone
from math import isfinite
from statistics import median
import re
from typing import Callable, Mapping

SINGLE_FRAME_MIN_COHORT_FILLS = 8       # below this the basis median is not estimable
SINGLE_FRAME_MAD_K = 6.0                # robust-sigma multiplier (1.4826 * MAD)
SINGLE_FRAME_ABS_FLOOR_USD = 750.0      # dollar floor; never alarm tighter than this
SINGLE_FRAME_BASIS_SHIFT_USD = 400.0    # day-over-day basis move that is itself suspicious
SINGLE_FRAME_BASIS_MIN_SESSIONS = 3     # trailing sessions needed before a shift verdict

_ROOT_RE = re.compile(r"^[A-Za-z0-9]+$")


def instrument_root(instrument: str | None) -> str | None:
    """Return the root from an execution instrument (``GC AUG26`` -> ``GC``)."""
    if not isinstance(instrument, str):
        return None
    token = instrument.strip().split(maxsplit=1)[0] if instrument.strip() else ""
    token = token.split(".", 1)[0]
    if not token or not _ROOT_RE.fullmatch(token):
        return None
    return token.upper()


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
        else:
            record["notes"].append(
                f"basis shift unavailable: {len(prior)}/{basis_min_sessions} trailing sessions"
            )

        assessment["cohorts"].append(record)

    cohorts = assessment["cohorts"]
    assessment["outlier_count"] = sum(len(cohort["outliers"]) for cohort in cohorts)
    assessment["outlier_cohort_count"] = sum(1 for cohort in cohorts if cohort["outliers"])
    assessment["basis_shift_count"] = sum(
        1 for cohort in cohorts if cohort["basis_shift"] and cohort["basis_shift"]["shifted"]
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
            verdict = "⚠ OUTLIERS" if cohort.get("outliers") else "✓ clean"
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
                print(f"    ⚠ basis shift=${shift['delta_usd']:,.2f} from trailing median")
        else:
            notes = "; ".join(cohort.get("notes") or []) or str(cohort.get("status"))
            print(
                f"  ⚑ UNASSESSED {root} {date_label} status={cohort.get('status')} "
                f"fills={cohort.get('fill_count', 0)} — {notes}"
            )
