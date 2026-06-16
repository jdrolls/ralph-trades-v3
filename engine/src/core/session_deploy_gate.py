"""Fail-closed non-RTH deployment gates for issue #599.

This foundation slice keeps the predicates pure and unit-testable. Unknown,
unverified, or missing inputs block with explicit reasons instead of allowing
by default. GLOBEX is non-RTH: it is the 24/5 baseline with full overnight
exposure and must pass firm legality checks before deployment.

Gate C (slippage record producer), Gate D, and Gate E are deferred. In
practice, every non-RTH deploy currently blocks at the slippage-record check
unless a caller supplies a passing record; that is intentional fail-closed
behavior.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import time
from typing import Any, Callable, Literal, Optional, Protocol, runtime_checkable

RTH_BASELINE_SESSIONS = frozenset({"RTH"})

# Published reason vocabularies (#599 type-design carry-over: Optional[Any]/str -> Literal).
LegalityReason = Literal[
    "rth_baseline",
    "legal",
    "unknown_firm",
    "unknown_session",
    "globex_overnight_prohibited",
    "overnight_hold_prohibited",
    "firm_flat_time_unknown",
    "window_crosses_flat_deadline",
]
DeployReason = Literal[
    "rth_only",
    "all_gates_pass",
    "no_session_edge_validated",
    "no_session_slippage_record",
    # Gate D (#636) — window-scoped tight-stop floor.
    "no_tight_stop_stats",
    "tight_stop_below_floor",
    "tight_stop_ok",
    # legality reasons propagate through the deploy gate verbatim
    "unknown_firm",
    "unknown_session",
    "globex_overnight_prohibited",
    "overnight_hold_prohibited",
    "firm_flat_time_unknown",
    "window_crosses_flat_deadline",
]

# Gate D default tight-stop multiplier. The issue (#636, adversarial #13) requires K >= 2:
# a single adverse tick on a 4-8-tick thin-hour stop is ~25% premature-stop probability, so
# the stop must clear at least 2x the adverse-execution proxy. Clamped up at call time so a
# misconfigured caller can never WEAKEN the gate below the K>=2 safety floor.
DEFAULT_TIGHT_STOP_K = 2.0

# Gate C measures cross-broker ENTRY slip (`p95_ticks`) but does NOT measure bid-ask spread
# (verified against scripts/session_slippage_record.py + session_slippage_check.py — there is
# no spread series anywhere). The issue's "+ spread ticks" term is honored with a conservative
# constant: 1 tick is the STRUCTURAL MINIMUM spread (no market is tighter than one tick), so it
# can only ADD to the floor (fail-closed-leaning). If a future Gate C measures per-window spread
# and publishes `spread_ticks` on the record, the gate reads it automatically (getattr below).
DEFAULT_SPREAD_TICKS = 1.0


@runtime_checkable
class SlippageRecord(Protocol):
    """The Gate C (#635) record contract the deploy gate consumes.

    The producer (`scripts/session_slippage_record.py`) measures survivorship-aware,
    ET-hour-stratified per-session slippage and persists a `session_slippage_records`
    row. `passing` is the legality/slippage-record gate's only requirement; a record
    exists for a (seat, window) only once a terminal PASS/FAIL verdict with >=30
    in-window samples is measured (n<30 / no data -> no record -> the gate stays
    fail-closed).

    `passing` is the ONLY structural member (kept minimal so `runtime_checkable`
    isinstance stays a pure `passing` check). Gate D (#636) additionally reads, via
    defensive getattr (never widening the Protocol):

      * `p95_ticks`   — in-window P95 cross-broker ENTRY slip (ticks); the
        adverse-execution proxy Gate D floors a tight stop against. The Gate C
        `SessionSlippageRecord` already publishes it; a passing record always carries
        a non-None value (a PASS needs >=30 pairs, so a P95 exists). Gate D
        fail-closes when it is absent/None.
      * `spread_ticks` — NOT measured by Gate C today (no spread series exists), so it
        is absent on current records; Gate D substitutes a conservative constant. Read
        defensively so a future Gate C spread measurement is consumed without a
        contract change.
    """

    @property
    def passing(self) -> bool: ...


@dataclass(frozen=True)
class LegalityResult:
    """Firm legality result for a candidate deployment session."""

    ok: bool
    # NOTE: unknown_firm / unknown_session carry a ':<value>' suffix at runtime; the
    # Literal names the stable prefix vocabulary, not the formatted string.
    reason: str


@dataclass(frozen=True)
class DeployGateResult:
    """Deployment gate result for a candidate session."""

    allowed: bool
    reason: str


def is_rth_only(best_session: Optional[str]) -> bool:
    """Return True when `best_session` deploys under the existing RTH baseline."""
    if best_session is None:
        return True
    return best_session.strip().upper() in RTH_BASELINE_SESSIONS


def _default_firm_config_lookup(firm_name: str) -> Optional[Any]:
    """Resolve any size config for a firm without importing configs at module load."""
    from src.core.firm_configs import ALL_FIRM_CONFIGS, APEX_ACCOUNTS

    firm_key = firm_name.lower()
    accounts = APEX_ACCOUNTS if firm_key == "apex" else ALL_FIRM_CONFIGS.get(firm_key)
    if not accounts:
        return None
    return next(iter(accounts.values()))


def validate_mandatory_flat_time(value: Optional[str]) -> Optional[time]:
    """Validate a firm's mandatory_flat_time at CONSTRUCTION time (#599 carry-over).

    None is permitted (firm flat time not yet populated -> the gate fail-closes on it).
    A non-None value MUST be well-formed 'HH:MM' (24h) ET — a typo when per-firm values
    are populated raises loudly here instead of silently degrading to a fail-closed
    block at deploy time. FirmConfig construction calls this so a bad literal can't ship.
    """
    if value is None:
        return None
    try:
        hour_text, minute_text = value.split(":")
        hour, minute = int(hour_text), int(minute_text)
    except (AttributeError, TypeError, ValueError):
        raise ValueError(f"mandatory_flat_time must be 'HH:MM' (24h) ET, got {value!r}")
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"mandatory_flat_time out of range: {value!r}")
    return time(hour, minute)


def _parse_flat_time(value: Optional[str]) -> Optional[time]:
    """Lenient gate-time parse: malformed -> None (fail-closed). Strict validation is
    `validate_mandatory_flat_time`, called when per-firm values are populated."""
    try:
        return validate_mandatory_flat_time(value)
    except ValueError:
        return None


def evaluate_legality(
    firm_name: str,
    best_session: Optional[str],
    *,
    firm_config_lookup: Optional[Callable[[str], Optional[Any]]] = None,
) -> LegalityResult:
    """Evaluate whether a firm's rules permit deploying `best_session`."""
    if is_rth_only(best_session):
        return LegalityResult(True, "rth_baseline")

    lookup = firm_config_lookup or _default_firm_config_lookup
    config = lookup(firm_name)
    if config is None:
        return LegalityResult(False, f"unknown_firm:{firm_name}")

    from src.live.session import SESSION_GRID

    session_key = best_session.strip().upper()
    if session_key not in SESSION_GRID:
        return LegalityResult(False, f"unknown_session:{best_session}")

    window = SESSION_GRID.get(session_key)
    overnight_allowed = bool(getattr(config, "overnight_holds_allowed", False))
    flat_time = _parse_flat_time(getattr(config, "mandatory_flat_time", None))
    if window is None:
        # GLOBEX = 24/5, full overnight exposure, NEVER flattens — the most
        # dangerous case. It must clear the SAME flat-time gate every bounded
        # window does (do not assume-safe on missing data). A 24/5 session
        # crosses ANY mandatory flat deadline daily, so:
        #   - overnight prohibited                 -> blocked
        #   - flat time unverified (None)          -> fail-closed blocked
        #   - any flat deadline set                -> GLOBEX crosses it -> blocked
        # Under the current 2-field model there is no way to express a verified
        # "firm allows 24/5 with no flat requirement", so GLOBEX is always
        # blocked here — the correct fail-closed posture until such a signal
        # exists (Gate C / a follow-up adds it before any 24/5 funded deploy).
        if not overnight_allowed:
            return LegalityResult(False, "globex_overnight_prohibited")
        if flat_time is None:
            return LegalityResult(False, "firm_flat_time_unknown")
        return LegalityResult(False, "window_crosses_flat_deadline")

    start_et, end_et = window
    window_wraps = end_et < start_et
    if window_wraps and not overnight_allowed:
        return LegalityResult(False, "overnight_hold_prohibited")

    if flat_time is None:
        return LegalityResult(False, "firm_flat_time_unknown")

    if window_wraps:
        return LegalityResult(False, "window_crosses_flat_deadline")
    if end_et > flat_time:
        return LegalityResult(False, "window_crosses_flat_deadline")
    return LegalityResult(True, "legal")


def _coerce_finite(value: Optional[float]) -> Optional[float]:
    """Return `value` as a FINITE float, else None (absent / non-numeric / NaN / inf).

    A safety gate must never let a NaN/inf flow into a `<=` comparison — `nan <= x` is
    False, which would silently ALLOW a malformed input (HIGH, both verifiers). Anything
    not coercible to a finite float is treated as "no usable value" -> fail-closed.
    """
    if value is None:
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _finite_or(value: float, fallback: float) -> float:
    """Coerce a config scalar to a finite float, falling back when NaN/inf/non-numeric."""
    f = _coerce_finite(value)
    return f if f is not None else fallback


def evaluate_tight_stop_floor(
    slippage_record: Optional[SlippageRecord],
    sl_ticks: Optional[float],
    *,
    tight_stop_k: float = DEFAULT_TIGHT_STOP_K,
    default_spread_ticks: float = DEFAULT_SPREAD_TICKS,
) -> DeployGateResult:
    """Gate D (#636) — window-scoped tight-stop floor.

    Doc-12 slippage floors were calibrated to silver's ~35-tick median, NOT the 4-8-tick
    stops common in thin non-RTH hours where one adverse tick is ~25% premature-stop
    probability. This gate rejects a non-RTH deploy whose stop is too tight to survive the
    window's OWN measured adverse execution:

        reject when  sl_ticks <= K * (in_window_p95_entry_slip + spread_ticks)

    with K >= 2 (clamped up, so a misconfigured caller can never weaken it below the
    safety floor). The P95 entry-slip input is Gate C's per-session, ET-hour-stratified
    measurement (`record.p95_ticks`) — NOT the all-hours silver floor. `spread_ticks` is
    read from the record when a future Gate C measures it, else a conservative 1-tick
    structural-minimum constant (Gate C measures no spread series today).

    Fail-closed (`no_tight_stop_stats`) on any input that cannot back a positive,
    measurement-grounded floor: a missing/non-finite stop width, a missing/non-finite
    in-window P95 slip, OR a P95 slip <= 0 (no positive measured adverse signal — the
    floor would rest on the assumed spread constant, not Gate C's measurement, and a
    negative value would SHRINK it). Pass -> `tight_stop_ok`.
    """
    # K >= 2 is a hard safety floor; a smaller/NaN caller value is clamped UP, never honored.
    k = max(DEFAULT_TIGHT_STOP_K, _finite_or(tight_stop_k, DEFAULT_TIGHT_STOP_K))

    p95_slip = getattr(slippage_record, "p95_ticks", None)
    if sl_ticks is None or p95_slip is None:
        # Fail-closed: cannot certify a tight stop without the window's own P95 slip.
        return DeployGateResult(False, "no_tight_stop_stats")

    sl = _coerce_finite(sl_ticks)
    p95 = _coerce_finite(p95_slip)
    if sl is None or p95 is None:
        # Non-finite (NaN/inf) stop or slip — fail-closed (a NaN would slip past `<=`).
        return DeployGateResult(False, "no_tight_stop_stats")
    if p95 <= 0.0:
        # A measured P95 slip of <= 0 is not a positive adverse signal; the floor must be
        # backed by a measured adverse magnitude, never collapse to the spread constant.
        return DeployGateResult(False, "no_tight_stop_stats")

    # Spread structural minimum (1 tick) is load-bearing: the default is clamped UP so a
    # caller cannot pass a sub-tick default, and a record-published spread can only ADD
    # (max), never shrink, the floor. A non-finite measured spread is ignored.
    spread_floor = max(DEFAULT_SPREAD_TICKS, _finite_or(default_spread_ticks, DEFAULT_SPREAD_TICKS))
    measured_spread = _coerce_finite(getattr(slippage_record, "spread_ticks", None))
    spread = spread_floor if measured_spread is None else max(spread_floor, measured_spread)

    floor = k * (p95 + spread)
    if sl <= floor:
        return DeployGateResult(False, "tight_stop_below_floor")
    return DeployGateResult(True, "tight_stop_ok")


def evaluate_nonrth_deploy_gate(
    best_session: Optional[str],
    firm_name: str,
    *,
    session_edge_validated: bool,
    slippage_record: Optional[SlippageRecord] = None,
    sl_ticks: Optional[float] = None,
    tight_stop_k: float = DEFAULT_TIGHT_STOP_K,
    default_spread_ticks: float = DEFAULT_SPREAD_TICKS,
    firm_config_lookup: Optional[Callable[[str], Optional[Any]]] = None,
) -> DeployGateResult:
    """Evaluate all currently available non-RTH deploy gates.

    Gate order (each fail-closed): RTH short-circuit -> session edge-validated ->
    legality (firm rules) -> slippage record passing (Gate C) -> tight-stop floor
    (Gate D, #636). `all_gates_pass` now also requires a stop that clears the window's
    tight-stop floor, so a non-RTH caller MUST supply `sl_ticks` and a record carrying
    `p95_ticks`; omitting them fail-closes at Gate D (`no_tight_stop_stats`).
    """
    if is_rth_only(best_session):
        return DeployGateResult(True, "rth_only")

    if not session_edge_validated:
        return DeployGateResult(False, "no_session_edge_validated")

    legality = evaluate_legality(
        firm_name,
        best_session,
        firm_config_lookup=firm_config_lookup,
    )
    if not legality.ok:
        return DeployGateResult(False, legality.reason)

    if slippage_record is None or not getattr(slippage_record, "passing", False):
        return DeployGateResult(False, "no_session_slippage_record")

    tight_stop = evaluate_tight_stop_floor(
        slippage_record,
        sl_ticks,
        tight_stop_k=tight_stop_k,
        default_spread_ticks=default_spread_ticks,
    )
    if not tight_stop.allowed:
        return DeployGateResult(False, tight_stop.reason)

    return DeployGateResult(True, "all_gates_pass")
