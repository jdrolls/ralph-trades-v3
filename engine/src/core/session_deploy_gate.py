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
    # legality reasons propagate through the deploy gate verbatim
    "unknown_firm",
    "unknown_session",
    "globex_overnight_prohibited",
    "overnight_hold_prohibited",
    "firm_flat_time_unknown",
    "window_crosses_flat_deadline",
]


@runtime_checkable
class SlippageRecord(Protocol):
    """The Gate C (#635) record contract the deploy gate consumes.

    The producer (`scripts/session_slippage_record.py`) measures survivorship-aware,
    ET-hour-stratified per-session slippage and persists a `session_slippage_records`
    row. The ONLY field the gate requires is `passing`; a record exists for a (seat,
    window) only once a terminal PASS/FAIL verdict with >=30 in-window samples is
    measured (n<30 / no data -> no record -> the gate stays fail-closed). The extra
    fields are published so consumers can surface why a record passed/failed.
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


def evaluate_nonrth_deploy_gate(
    best_session: Optional[str],
    firm_name: str,
    *,
    session_edge_validated: bool,
    slippage_record: Optional[SlippageRecord] = None,
    firm_config_lookup: Optional[Callable[[str], Optional[Any]]] = None,
) -> DeployGateResult:
    """Evaluate all currently available non-RTH deploy gates."""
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

    return DeployGateResult(True, "all_gates_pass")
