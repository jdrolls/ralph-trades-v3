"""Fail-closed canonical IBKR entry-health decision logic (issue #1591).

The executor owns I/O and persistence.  This module evaluates already-collected
facts and intentionally treats absence, malformed values, and inconclusive
NinjaTrader heartbeat history as unsafe for a new Ralph entry.

Intentional dependency (#1591 is the canonical-feed CONSUMER/GATE only):
#1592 — explicitly blocked until the #1590 NinjaTrader provider change is
deployed — is the separate authoritative certification PRODUCER.  No
certification writer exists here.  Until #1592 writes fresh exact-contract
'pass' verdicts into canonical_contract_certifications, every normal (non
canary) entry MUST remain blocked on ``exact_contract_certification_unproven``;
that strict missing-certification blocking is deliberate, not a bug.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Iterable, Optional

from src.live.stale_tick_detector import (
    FREEZE_MODE_DELAYED,
    FREEZE_MODE_INTERMITTENT,
    HeartbeatWindow,
    classify_stale_mode,
)

CANONICAL_PROVIDER = "IBKR"
SIM_RALPH_TEST_TAG = "SimRalph-Test"


@dataclass(frozen=True)
class ContractCertification:
    """Certification for the exact contract traded by one enabled seat."""

    live_strategy_id: int
    contract: str
    status: str
    certified_at: Optional[datetime]


@dataclass(frozen=True)
class CanonicalFeedEvidence:
    """Complete evidence required to permit a Ralph new entry.

    ``nt_heartbeat_window`` is deliberately an aggregate of recent exact-contract
    heartbeat rows, not a scalar clock-offset guess.  A current thin contract
    can be intermittent; only the established HeartbeatWindow classifier may
    prove that fact.
    """

    ralph_ibkr_bar_at: Optional[datetime]
    nt_heartbeat_at: Optional[datetime]
    nt_provider: Optional[str]
    nt_last_tick_at: Optional[datetime]
    nt_heartbeat_windows: tuple[tuple[str, HeartbeatWindow], ...]
    enabled_seats: tuple[tuple[int, str], ...]
    certifications: tuple[ContractCertification, ...]


@dataclass(frozen=True)
class CanonicalFeedGateConfig:
    ibkr_reference_max_age_seconds: float = 60.0
    nt_heartbeat_max_age_seconds: float = 60.0
    nt_tick_max_age_seconds: float = 60.0
    certification_max_age_seconds: float = 300.0
    rearm_healthy_cycles: int = 3


@dataclass(frozen=True)
class CanonicalFeedHealthState:
    """Durable state projection stored by the executor's persistence adapter."""

    maintenance_mode: bool = True
    healthy_streak: int = 0


@dataclass(frozen=True)
class CanonicalFeedGateDecision:
    allowed: bool
    maintenance_mode: bool
    healthy_streak: int
    reasons: tuple[str, ...]
    transition: Optional[str] = None  # blocked | recovered


def _utc(ts: Optional[datetime]) -> Optional[datetime]:
    if not isinstance(ts, datetime):
        return None
    return ts.replace(tzinfo=timezone.utc) if ts.tzinfo is None else ts.astimezone(timezone.utc)


def _fresh(now: datetime, timestamp: Optional[datetime], max_age: float) -> bool:
    value = _utc(timestamp)
    if value is None or max_age < 0:
        return False
    return 0 <= (now - value).total_seconds() <= max_age


def _canonical_provider(provider: Optional[str]) -> bool:
    # Exact match is intentional: aliases and generic connection labels are not
    # broker attribution and must never mark the canonical monitor healthy.
    return isinstance(provider, str) and provider == CANONICAL_PROVIDER


def classify_canonical_nt_health(
    window: Optional[HeartbeatWindow], *, stale_threshold_s: float
) -> Optional[str]:
    """Return the only classifier result that proves a non-delayed NT feed.

    ``intermittent`` means the tick clock advanced and recovered to current time
    in its recent window.  Delayed/frozen/unknown are all unsafe.  The return
    value stays explicit so callers can retain it in durable evidence.
    """
    if not isinstance(window, HeartbeatWindow):
        return None
    mode = classify_stale_mode(window, stale_threshold_s=stale_threshold_s)
    return mode if mode == FREEZE_MODE_INTERMITTENT else None


def _window_has_stale_tick_activity(
    window: HeartbeatWindow, *, stale_threshold_s: float
) -> bool:
    """Detect stale replay/provider-transition activity before mode settles.

    NinjaTrader's exporter keeps ``last_tick_utc`` monotonic. If a connection
    switches from current to delayed data, stale Last events continue increasing
    ``tick_count`` while the exported clock remains pinned until delayed time
    catches up. That mixed window classifies as ``frozen``, not ``delayed``. A
    stale latest clock plus positive Last-event activity is nevertheless unsafe
    and must block; a legitimately thin contract has zero recent Last events and
    continues to rely on its exact #1592 bid/ask certification.
    """
    if not isinstance(window, HeartbeatWindow) or window.tick_count <= 0:
        return False
    received = _utc(window.last_received_utc)
    last_tick = _utc(window.last_last_tick_utc)
    if received is None or last_tick is None:
        return False
    return (received - last_tick).total_seconds() > stale_threshold_s


def _certifications_pass(
    now: datetime,
    enabled_seats: Iterable[tuple[int, str]],
    certifications: Iterable[ContractCertification],
    max_age: float,
) -> bool:
    """Require exact fresh certification for every enabled seat's health result.

    Missing, failed, malformed, or stale rows mark the fleet monitor unhealthy.
    Rows are written only by the #1592 certification producer (itself blocked on
    the #1590 deploy), so an empty table correctly remains unproven.
    """
    if not isinstance(enabled_seats, tuple) or not isinstance(certifications, tuple):
        return False
    latest: dict[tuple[int, str], ContractCertification] = {}
    for cert in certifications:
        if not isinstance(cert, ContractCertification):
            return False
        key = (cert.live_strategy_id, cert.contract)
        previous = latest.get(key)
        if previous is None or (_utc(cert.certified_at) or datetime.min.replace(tzinfo=timezone.utc)) > (_utc(previous.certified_at) or datetime.min.replace(tzinfo=timezone.utc)):
            latest[key] = cert
    for seat in enabled_seats:
        if not isinstance(seat, tuple) or len(seat) != 2 or not isinstance(seat[0], int) or not isinstance(seat[1], str) or not seat[1]:
            return False
        cert = latest.get(seat)
        if cert is None or cert.status != "pass" or not _fresh(now, cert.certified_at, max_age):
            return False
    return True


def evaluate_canonical_feed_gate(
    *,
    now_utc: datetime,
    evidence: Optional[CanonicalFeedEvidence],
    state: CanonicalFeedHealthState,
    config: CanonicalFeedGateConfig,
) -> CanonicalFeedGateDecision:
    """Evaluate all mandatory predicates and transition the maintenance latch."""
    now = _utc(now_utc)
    valid_config = isinstance(config, CanonicalFeedGateConfig) and all(
        isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0
        for value in (
            config.ibkr_reference_max_age_seconds,
            config.nt_heartbeat_max_age_seconds,
            config.nt_tick_max_age_seconds,
            config.certification_max_age_seconds,
        )
    ) and isinstance(config.rearm_healthy_cycles, int) and not isinstance(config.rearm_healthy_cycles, bool) and config.rearm_healthy_cycles >= 1
    valid_state = isinstance(state, CanonicalFeedHealthState) and isinstance(state.maintenance_mode, bool) and isinstance(state.healthy_streak, int) and state.healthy_streak >= 0
    if now is None or not isinstance(evidence, CanonicalFeedEvidence) or not valid_config or not valid_state:
        was_healthy = isinstance(state, CanonicalFeedHealthState) and not state.maintenance_mode
        return CanonicalFeedGateDecision(False, True, 0, ("malformed_gate_evidence",), "blocked" if was_healthy else None)

    reasons: list[str] = []
    if not _fresh(now, evidence.ralph_ibkr_bar_at, config.ibkr_reference_max_age_seconds):
        reasons.append("ralph_ibkr_reference_unproven")
    if not _fresh(now, evidence.nt_heartbeat_at, config.nt_heartbeat_max_age_seconds):
        reasons.append("nt_heartbeat_unproven")
    if not _canonical_provider(evidence.nt_provider):
        reasons.append("nt_provider_not_canonical_ibkr")
    if not _fresh(now, evidence.nt_last_tick_at, config.nt_tick_max_age_seconds):
        reasons.append("nt_tick_unproven")
    # Heartbeat windows prove the fleet-wide provider state, not the liquidity
    # of every traded contract. Exact-contract certifications below are the
    # authoritative proof for a thin contract whose Last can legitimately be
    # old. We need one well-formed explicit-IBKR window capable of detecting
    # the fixed-delay signature, and any positively classified delayed window
    # marks the fleet monitor unhealthy.
    windows: dict[str, HeartbeatWindow] = {}
    if not isinstance(evidence.nt_heartbeat_windows, tuple):
        reasons.append("nt_heartbeat_classification_unproven")
    else:
        malformed_window = False
        for item in evidence.nt_heartbeat_windows:
            if (
                not isinstance(item, tuple)
                or len(item) != 2
                or not isinstance(item[0], str)
                or not item[0]
                or not isinstance(item[1], HeartbeatWindow)
                or item[0] in windows
            ):
                malformed_window = True
                break
            windows[item[0]] = item[1]
        if malformed_window or not windows:
            reasons.append("nt_heartbeat_classification_unproven")
        else:
            modes = [
                classify_stale_mode(window, stale_threshold_s=config.nt_tick_max_age_seconds)
                for window in windows.values()
            ]
            if FREEZE_MODE_DELAYED in modes:
                reasons.append("nt_heartbeat_delayed")
            elif any(
                _window_has_stale_tick_activity(
                    window,
                    stale_threshold_s=config.nt_tick_max_age_seconds,
                )
                for window in windows.values()
            ):
                reasons.append("nt_heartbeat_stale_activity")
            # Unknown/frozen windows are not an affirmative global provider
            # proof. At least one current, explicit heartbeat must classify as
            # intermittent (the only mode that demonstrates recovery to now).
            fresh_modes = [
                classify_stale_mode(window, stale_threshold_s=config.nt_tick_max_age_seconds)
                for window in windows.values()
                if _fresh(now, window.last_received_utc, config.nt_heartbeat_max_age_seconds)
            ]
            if FREEZE_MODE_INTERMITTENT not in fresh_modes:
                reasons.append("nt_heartbeat_classification_unproven")
    if not _certifications_pass(now, evidence.enabled_seats, evidence.certifications, config.certification_max_age_seconds):
        reasons.append("exact_contract_certification_unproven")

    if reasons:
        return CanonicalFeedGateDecision(False, True, 0, tuple(reasons), "blocked" if not state.maintenance_mode else None)

    streak = state.healthy_streak + 1 if state.maintenance_mode else max(state.healthy_streak, config.rearm_healthy_cycles)
    if streak < config.rearm_healthy_cycles:
        return CanonicalFeedGateDecision(False, True, streak, ("rearm_healthy_streak_incomplete",))
    return CanonicalFeedGateDecision(True, False, streak, (), "recovered" if state.maintenance_mode else None)


def may_bypass_maintenance_for_canary(account_name: Optional[str]) -> bool:
    """Compatibility predicate for the exact explicit canary account."""
    return account_name == SIM_RALPH_TEST_TAG


def entry_allowed(
    decision: CanonicalFeedGateDecision,
    *,
    account_name: Optional[str] = None,
    canary_tag: Optional[str] = None,
) -> bool:
    """Return the legacy compatibility result after health is evaluated.

    This helper does not make canonical health ordinary Ralph entry admission;
    normal executor entries remain governed by their standard risk controls.
    ``canary_tag`` is retained as a compatibility alias for the first pure slice.
    """
    candidate = account_name if account_name is not None else canary_tag
    return decision.allowed or (decision.maintenance_mode and may_bypass_maintenance_for_canary(candidate))
