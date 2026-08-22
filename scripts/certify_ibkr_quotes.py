#!/usr/bin/env python3
"""Append-only canonical IBKR/NT quote certifications (#1592).

This command is deliberately data-only.  It resolves the exact contract with the
same production resolver used for execution, compares a current IBKR snapshot to
recent NinjaTrader quote snapshots, and writes an observational certification for
each enabled live *and* bench seat.  It never places, modifies, or cancels orders.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import sys
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent
ENGINE_DIR = REPO_ROOT / "engine"

EXIT_OK = 0
EXIT_CERTIFICATION_FAILED = 1
EXIT_OPERATIONAL_ERROR = 2
DEFAULT_CLIENT_ID = 61
IB_HOST = "127.0.0.1"
IB_PORT = 4001
SAMPLE_HISTORY_SECONDS = 900
MIN_RECENT_SAMPLES = 4
IBKR_SNAPSHOT_MAX_AGE_SECONDS = 10.0
# A heartbeat is transport evidence, independent from the quote-event clock.  A
# retained thin-market quote may be old, but the transport carrying it must be
# current before it can be confirmed against a direct snapshot.
NT_HEARTBEAT_MAX_AGE_SECONDS = 5.0
FRESH_SAMPLE_POLL_TIMEOUT_SECONDS = 20.0
FRESH_SAMPLE_POLL_INTERVAL_SECONDS = 1.0
IBKR_CONTRACT_CONCURRENCY = 16


@dataclass(frozen=True)
class ContractPolicy:
    liquidity_class: str
    nt_quote_max_age_seconds: float
    max_spread_ticks: float
    max_basis_ticks: float


# Every currently supported root has an explicit policy.  The raw price limits
# are always calculated from the seat's tick_size; no universal price tolerance
# is permitted.
_LIQUID = ContractPolicy("liquid", 5.0, 4.0, 4.0)
_THIN = ContractPolicy("conservative", 60.0, 8.0, 8.0)
POLICIES: dict[str, ContractPolicy] = {
    "ES": _LIQUID, "MNQ": _LIQUID, "GC": _LIQUID, "MCL": _LIQUID,
    "HG": _THIN, "M2K": _THIN, "MGC": _THIN, "MYM": _THIN,
    "NG": _THIN, "NQ": _THIN, "PL": _THIN, "RTY": _THIN,
    "SI": _THIN, "UB": _THIN, "YM": _THIN, "ZB": _THIN,
}


@dataclass(frozen=True)
class EnabledSeat:
    live_strategy_id: int
    instrument_id: str
    root: str
    tick_size: float


@dataclass(frozen=True)
class QuoteSample:
    contract: str
    provider: str
    received_at: datetime
    bid: Optional[float]
    ask: Optional[float]
    bid_utc: Optional[datetime]
    ask_utc: Optional[datetime]
    quote_count: int
    quote_snapshot_ok: bool


@dataclass(frozen=True)
class IBKRQuote:
    bid: Optional[float]
    ask: Optional[float]
    # Exchange-provided snapshot clock, used to reject an already stale ticker.
    timestamp: Optional[datetime]
    # Local observation clock captured immediately after this contract's direct
    # snapshot returns.  It is deliberately per-contract, not batch-wide.
    observed_at: Optional[datetime] = None


@dataclass(frozen=True)
class ContractResult:
    contract: str
    root: str
    status: str
    evidence: dict[str, Any]


@dataclass(frozen=True)
class SeatResult:
    live_strategy_id: int
    contract: str
    status: str
    evidence: dict[str, Any]


def _utc(value: Any) -> Optional[datetime]:
    if not isinstance(value, datetime):
        return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _parse_utc(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        return _utc(value)
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return _utc(datetime.fromisoformat(value.replace("Z", "+00:00")))
    except ValueError:
        return None


def _finite_positive(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value)) and float(value) > 0


def _root(instrument_id: str) -> str:
    value = instrument_id.strip().upper().removesuffix(".V.0")
    if not value or any(char.isspace() for char in value):
        raise ValueError(f"invalid instrument symbol: {instrument_id!r}")
    return value


def _canonical_contract(value: str) -> str:
    """Canonicalize with production code rather than accepting root-only joins."""
    _ensure_engine_path()
    from src.live.stale_tick_detector import canonical_nt_contract
    return canonical_nt_contract(value)


def _ensure_engine_path() -> None:
    engine_path = str(ENGINE_DIR)
    if engine_path not in sys.path:
        sys.path.insert(0, engine_path)


def _text(sql: str) -> object:
    from sqlalchemy import text
    return text(sql)


def _row_value(row: object, field: str) -> Any:
    mapping = getattr(row, "_mapping", None)
    if mapping is None or field not in mapping:
        raise RuntimeError(f"certification query returned malformed row: missing {field}")
    return mapping[field]


def load_enabled_seats(db: object) -> list[EnabledSeat]:
    """Load every enabled seat, with no role filter that could omit bench seats."""
    rows = db.execute(_text("""
        SELECT ls.id AS live_strategy_id,
               i.symbol AS instrument_id,
               i.symbol AS root,
               i.tick_size AS tick_size
          FROM live_strategies ls
          JOIN winners w ON w.id = ls.winner_id
          JOIN instruments i ON i.id = w.instrument_id
         WHERE ls.is_enabled = TRUE
         ORDER BY ls.id
    """)).fetchall()
    seats: list[EnabledSeat] = []
    seen: set[int] = set()
    for row in rows:
        seat_id = _row_value(row, "live_strategy_id")
        instrument_id = _row_value(row, "instrument_id")
        root = _row_value(row, "root")
        tick_size = _row_value(row, "tick_size")
        if (not isinstance(seat_id, int) or isinstance(seat_id, bool) or seat_id in seen
                or not isinstance(instrument_id, str) or not instrument_id.strip()
                or not isinstance(root, str) or not _finite_positive(tick_size)):
            raise RuntimeError("enabled-seat query returned invalid id, instrument_id, root, or tick_size")
        try:
            validated_root = _root(root)
            if _root(instrument_id) != validated_root:
                raise ValueError("instrument_id and root differ")
        except ValueError as exc:
            raise RuntimeError("enabled-seat query returned invalid instrument_id or root") from exc
        seen.add(seat_id)
        seats.append(EnabledSeat(seat_id, instrument_id.strip(), validated_root, float(tick_size)))
    return seats


def _payload_from_row(row: object) -> Mapping[str, Any]:
    raw = _row_value(row, "raw_json")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise RuntimeError("heartbeat raw_json is not valid JSON") from exc
    if not isinstance(raw, Mapping):
        raise RuntimeError("heartbeat raw_json is not an object")
    return raw


def load_quote_samples(db: object, *, now_utc: datetime) -> list[QuoteSample]:
    """Load the recent raw heartbeat payloads that contain quote telemetry."""
    since = _utc(now_utc) - timedelta(seconds=SAMPLE_HISTORY_SECONDS)
    rows = db.execute(_text("""
        SELECT instrument, provider, received_at, raw_json
          FROM nt_tick_heartbeats
         WHERE received_at >= :since
           AND raw_json ? 'bid'
           AND raw_json ? 'ask'
           AND raw_json ? 'bid_utc'
           AND raw_json ? 'ask_utc'
         ORDER BY received_at ASC
    """), {"since": since}).fetchall()
    samples: list[QuoteSample] = []
    for row in rows:
        try:
            instrument = _row_value(row, "instrument")
            provider = _row_value(row, "provider")
            received_at = _utc(_row_value(row, "received_at"))
            if not isinstance(instrument, str) or received_at is None:
                raise RuntimeError("heartbeat query returned malformed instrument or received_at")
            payload = _payload_from_row(row)
            contract = _canonical_contract(instrument)
            if not contract:
                # Root-only/malformed telemetry cannot prove an exact contract.
                continue
            bid = payload.get("bid")
            ask = payload.get("ask")
            samples.append(QuoteSample(
                contract=contract,
                provider=provider if isinstance(provider, str) else "",
                received_at=received_at,
                bid=float(bid) if _finite_positive(bid) else None,
                ask=float(ask) if _finite_positive(ask) else None,
                bid_utc=_parse_utc(payload.get("bid_utc")),
                ask_utc=_parse_utc(payload.get("ask_utc")),
                quote_count=(int(payload.get("quote_count", 0))
                             if isinstance(payload.get("quote_count", 0), int)
                             and not isinstance(payload.get("quote_count", 0), bool) else 0),
                quote_snapshot_ok=payload.get("quote_snapshot_ok") is True,
            ))
        except Exception:
            # Bad telemetry cannot prove a quote; retain the fleet and fail affected seats closed.
            continue
    return samples


def _has_fresh_liquid_quote(samples: Sequence[QuoteSample], *, now_utc: datetime) -> bool:
    if len(samples) < MIN_RECENT_SAMPLES:
        return False
    latest = samples[-1]
    if (not latest.quote_snapshot_ok or not _finite_positive(latest.bid)
            or not _finite_positive(latest.ask) or latest.bid > latest.ask):
        return False
    age = _quote_age(now_utc, (latest.bid_utc, latest.ask_utc))
    return age is not None and 0 <= age <= _LIQUID.nt_quote_max_age_seconds


async def poll_for_fresh_liquid_samples(
    db: object,
    contracts: Iterable[str],
    *,
    load_samples: Callable[..., list[QuoteSample]] = load_quote_samples,
    clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    sleep: Callable[[float], Any] = asyncio.sleep,
    monotonic: Optional[Callable[[], float]] = None,
    timeout_seconds: float = FRESH_SAMPLE_POLL_TIMEOUT_SECONDS,
    poll_interval_seconds: float = FRESH_SAMPLE_POLL_INTERVAL_SECONDS,
) -> list[QuoteSample]:
    """Wait briefly for the AddOn's next fresh liquid-quote heartbeat window."""
    required = set(contracts)
    if not required:
        return load_samples(db, now_utc=_utc(clock()))
    if timeout_seconds < 0 or poll_interval_seconds <= 0:
        raise ValueError("poll timeout must be non-negative and interval must be positive")
    timer = monotonic or asyncio.get_running_loop().time
    deadline = timer() + timeout_seconds
    latest_samples: list[QuoteSample] = []
    while True:
        now = _utc(clock())
        latest_samples = load_samples(db, now_utc=now)
        by_contract: dict[str, list[QuoteSample]] = {}
        for sample in latest_samples:
            by_contract.setdefault(sample.contract, []).append(sample)
        if all(_has_fresh_liquid_quote(by_contract.get(contract, []), now_utc=now) for contract in required):
            return latest_samples
        remaining = deadline - timer()
        if remaining <= 0:
            return latest_samples
        await sleep(min(poll_interval_seconds, remaining))


def resolve_enabled_contracts(
    seats: Iterable[EnabledSeat], resolver: Callable[[str], str]
) -> tuple[dict[int, str], dict[int, str]]:
    """Resolve each seat through production and retain failures per seat."""
    contracts: dict[int, str] = {}
    failures: dict[int, str] = {}
    for seat in seats:
        try:
            raw = resolver(f"{seat.root}.v.0")
            canonical = _canonical_contract(raw) if isinstance(raw, str) else ""
            if not canonical or _root(canonical.split()[0]) != seat.root:
                raise ValueError(f"production resolver returned invalid contract {raw!r}")
            contracts[seat.live_strategy_id] = canonical
        except Exception as exc:  # resolver is a production boundary; certify fail, do not omit
            failures[seat.live_strategy_id] = f"contract_resolution_failed:{exc}"
    return contracts, failures


def _quote_age(now_utc: datetime, timestamps: Iterable[Optional[datetime]]) -> Optional[float]:
    values = [_utc(value) for value in timestamps]
    valid = [value for value in values if value is not None]
    if len(valid) != len(values) or not valid:
        return None
    # A two-sided quote is only as fresh as its older side.
    return (_utc(now_utc) - min(valid)).total_seconds()


def _clock_classification(samples: Sequence[QuoteSample], *, stale_threshold_s: float) -> str:
    """Classify only the current chronological window, as executor.py does."""
    recent = samples[-MIN_RECENT_SAMPLES:]
    if len(recent) < MIN_RECENT_SAMPLES:
        return "unknown"
    clock = [min(sample.bid_utc, sample.ask_utc) if sample.bid_utc and sample.ask_utc else None for sample in recent]
    if any(value is None for value in clock):
        return "unknown"
    _ensure_engine_path()
    from src.live.stale_tick_detector import HeartbeatWindow, classify_stale_mode
    lags = [(sample.received_at - value).total_seconds() for sample, value in zip(recent, clock) if value]
    # Last-tick-shaped HeartbeatWindow fields intentionally carry the two-sided quote clock/count for fixed-delay classification.
    window = HeartbeatWindow(
        first_received_utc=recent[0].received_at,
        last_received_utc=recent[-1].received_at,
        first_last_tick_utc=clock[0],
        last_last_tick_utc=clock[-1],
        tick_count=sum(max(0, sample.quote_count) for sample in recent),
        samples=len(recent),
        min_lag_s=min(lags) if lags else None,
    )
    return classify_stale_mode(window, stale_threshold_s=stale_threshold_s)


def _failure_evidence(contract: str, root: str, reason: str, *, tick_size: Optional[float] = None) -> ContractResult:
    policy = POLICIES.get(root)
    max_basis = policy.max_basis_ticks if policy else None
    max_spread = policy.max_spread_ticks if policy else None
    evidence: dict[str, Any] = {
        "contract": contract,
        "root": root,
        "provider": None,
        "liquidity_class": policy.liquidity_class if policy else None,
        "tick_size": tick_size,
        "nt_quote_max_age_seconds": policy.nt_quote_max_age_seconds if policy else None,
        "freshness_classification": "unknown",
        "feed_parity_verdict": False,
        "market_quality_classification": "unavailable",
        "temporal_skew_seconds": None,
        "temporal_skew_basis": "unavailable",
        "nt": {
            "bid": None, "ask": None, "bid_utc": None, "ask_utc": None,
            "received_utc": None, "observed_utc": None,
            "quote_age_seconds": None, "heartbeat_transport_age_seconds": None,
            "max_quote_age_seconds": policy.nt_quote_max_age_seconds if policy else None,
            "quote_count": 0, "quote_snapshot_ok": False, "recent_samples": 0,
        },
        "ibkr": {
            "bid": None, "ask": None, "snapshot_utc": None,
            "observed_utc": None, "snapshot_age_seconds": None,
        },
        "parity_ticks": {
            "bid_delta": None, "ask_delta": None, "midpoint_delta": None,
            "spread_delta": None, "max": max_basis,
        },
        "spread_ticks": {"nt": None, "ibkr": None, "max": max_spread},
        "basis_ticks": {"value": None, "max": max_basis},
        "snapshot_verdict": False,
        "fixed_delay_classification": "unknown",
        "failure_reasons": [reason],
    }
    return ContractResult(contract, root, "fail", evidence)


def certify_contract(
    *, contract: str, root: str, tick_size: float, samples: Sequence[QuoteSample],
    ibkr_quote: Optional[IBKRQuote], now_utc: datetime,
    nt_capture_utc: Optional[datetime] = None,
) -> ContractResult:
    """Compare one exact contract at its own direct-IBKR observation time."""
    policy = POLICIES.get(root)
    if policy is None:
        return _failure_evidence(contract, root, "unsupported_root", tick_size=tick_size)
    if not _finite_positive(tick_size):
        return _failure_evidence(contract, root, "invalid_tick_size")

    reasons: list[str] = []
    latest = samples[-1] if samples else None
    ib_bid = ibkr_quote.bid if ibkr_quote else None
    ib_ask = ibkr_quote.ask if ibkr_quote else None
    ib_time = _utc(ibkr_quote.timestamp) if ibkr_quote else None
    # Old callers/tests may not have the local observation field.  The final
    # certification clock is a safe compatibility fallback, never used by live
    # snapshots which always carry their own observation time.
    ib_observed = _utc(ibkr_quote.observed_at) if ibkr_quote else None
    evaluation_utc = ib_observed or _utc(now_utc)
    # NT quote freshness is established at the NT evidence capture boundary.
    # When a direct caller omits that explicit boundary, fall back to the
    # caller's stated clock—not the later per-contract IBKR observation clock.
    nt_capture = _utc(nt_capture_utc) or _utc(now_utc)
    ib_age = (evaluation_utc - ib_time).total_seconds() if ib_time else None

    if len(samples) < MIN_RECENT_SAMPLES:
        reasons.append("insufficient_recent_samples")
    nt_age: Optional[float] = None
    heartbeat_age: Optional[float] = None
    if latest is None:
        reasons.append("missing_nt_quote_snapshot")
    else:
        if latest.provider != "IBKR":
            reasons.append("nt_provider_not_exact_ibkr")
        if not latest.quote_snapshot_ok:
            reasons.append("nt_quote_snapshot_not_ok")
        if not (_finite_positive(latest.bid) and _finite_positive(latest.ask)):
            reasons.append("nt_bid_ask_invalid")
        elif latest.bid > latest.ask:
            reasons.append("nt_bid_ask_crossed")
        nt_age = _quote_age(nt_capture, (latest.bid_utc, latest.ask_utc))
        heartbeat_age = (nt_capture - latest.received_at).total_seconds()
        if heartbeat_age < 0 or heartbeat_age > NT_HEARTBEAT_MAX_AGE_SECONDS:
            reasons.append("nt_heartbeat_transport_stale")

    fixed_delay = _clock_classification(samples, stale_threshold_s=policy.nt_quote_max_age_seconds)
    if fixed_delay == "delayed":
        reasons.append("nt_fixed_delay_detected")
    elif fixed_delay == "unknown":
        reasons.append("nt_fixed_delay_unproven")

    valid_nt = bool(latest and _finite_positive(latest.bid) and _finite_positive(latest.ask)
                    and latest.bid <= latest.ask)
    valid_ib = bool(_finite_positive(ib_bid) and _finite_positive(ib_ask) and ib_bid <= ib_ask)
    if not (_finite_positive(ib_bid) and _finite_positive(ib_ask)):
        reasons.append("ibkr_bid_ask_invalid")
    elif ib_bid > ib_ask:
        reasons.append("ibkr_bid_ask_crossed")
    if ib_age is None or ib_age < 0 or ib_age > IBKR_SNAPSHOT_MAX_AGE_SECONDS:
        reasons.append("ibkr_snapshot_age_exceeds_policy")

    nt_spread_ticks: Optional[float] = None
    ib_spread_ticks: Optional[float] = None
    bid_delta_ticks: Optional[float] = None
    ask_delta_ticks: Optional[float] = None
    midpoint_delta_ticks: Optional[float] = None
    spread_delta_ticks: Optional[float] = None
    if valid_nt:
        nt_spread_ticks = (latest.ask - latest.bid) / tick_size
    if valid_ib:
        ib_spread_ticks = (ib_ask - ib_bid) / tick_size
    if valid_nt and valid_ib:
        bid_delta_ticks = (latest.bid - ib_bid) / tick_size
        ask_delta_ticks = (latest.ask - ib_ask) / tick_size
        midpoint_delta_ticks = (((latest.bid + latest.ask) - (ib_bid + ib_ask)) / 2.0) / tick_size
        spread_delta_ticks = nt_spread_ticks - ib_spread_ticks
        if abs(bid_delta_ticks) > policy.max_basis_ticks:
            reasons.append("bid_parity_exceeds_policy")
        if abs(ask_delta_ticks) > policy.max_basis_ticks:
            reasons.append("ask_parity_exceeds_policy")
        if abs(midpoint_delta_ticks) > policy.max_basis_ticks:
            # Keep the established failure name for operational compatibility.
            reasons.append("midpoint_basis_exceeds_policy")
        if abs(spread_delta_ticks) > policy.max_basis_ticks:
            reasons.append("spread_parity_exceeds_policy")

    feed_parity = valid_nt and valid_ib and not any(reason in {
        "bid_parity_exceeds_policy", "ask_parity_exceeds_policy",
        "midpoint_basis_exceeds_policy", "spread_parity_exceeds_policy",
    } for reason in reasons)
    market_quality = ("unavailable" if nt_spread_ticks is None or ib_spread_ticks is None
                      else "wide" if max(nt_spread_ticks, ib_spread_ticks) > policy.max_spread_ticks
                      else "normal")
    normal_fresh = (nt_age is not None and 0 <= nt_age <= policy.nt_quote_max_age_seconds)
    snapshot_confirmed = (
        policy.liquidity_class != "liquid" and not normal_fresh and valid_nt and valid_ib
        and latest is not None and latest.provider == "IBKR" and latest.quote_snapshot_ok
        and heartbeat_age is not None and 0 <= heartbeat_age <= NT_HEARTBEAT_MAX_AGE_SECONDS
        and ib_age is not None and 0 <= ib_age <= IBKR_SNAPSHOT_MAX_AGE_SECONDS
        and fixed_delay not in {"delayed", "unknown"} and feed_parity
    )
    freshness = (
        "fresh_nt_ibkr_unavailable" if normal_fresh and not valid_ib
        else "fresh" if normal_fresh
        else "unchanged_but_snapshot_confirmed" if snapshot_confirmed
        else "stale"
    )
    if nt_age is not None and not normal_fresh and not snapshot_confirmed:
        reasons.append("nt_quote_age_exceeds_policy")

    nt_observed = (
        min(value for value in (latest.bid_utc, latest.ask_utc) if value is not None)
        if latest is not None and latest.bid_utc is not None and latest.ask_utc is not None
        else None
    )
    if nt_observed is not None and ib_time is not None:
        temporal_skew = abs((nt_observed - ib_time).total_seconds())
        temporal_skew_basis = "exchange_event_timestamps"
    elif latest is not None and ib_observed is not None:
        temporal_skew = abs((latest.received_at - ib_observed).total_seconds())
        temporal_skew_basis = "local_observation_timestamps"
    else:
        temporal_skew = None
        temporal_skew_basis = "unavailable"
    evidence = {
        "contract": contract,
        "root": root,
        "provider": latest.provider if latest else None,
        "liquidity_class": policy.liquidity_class,
        "tick_size": tick_size,
        "nt_quote_max_age_seconds": policy.nt_quote_max_age_seconds,
        "freshness_classification": freshness,
        "feed_parity_verdict": feed_parity,
        "market_quality_classification": market_quality,
        "temporal_skew_seconds": temporal_skew,
        "temporal_skew_basis": temporal_skew_basis,
        "nt": {
            "bid": latest.bid if latest else None,
            "ask": latest.ask if latest else None,
            "bid_utc": latest.bid_utc.isoformat() if latest and latest.bid_utc else None,
            "ask_utc": latest.ask_utc.isoformat() if latest and latest.ask_utc else None,
            "received_utc": latest.received_at.isoformat() if latest else None,
            "observed_utc": nt_observed.isoformat() if nt_observed else None,
            "quote_age_seconds": nt_age,
            "heartbeat_transport_age_seconds": heartbeat_age,
            "max_quote_age_seconds": policy.nt_quote_max_age_seconds,
            "quote_count": latest.quote_count if latest else 0,
            "quote_snapshot_ok": latest.quote_snapshot_ok if latest else False,
            "recent_samples": len(samples),
        },
        "ibkr": {
            "bid": ib_bid,
            "ask": ib_ask,
            "snapshot_utc": ib_time.isoformat() if ib_time else None,
            "observed_utc": ib_observed.isoformat() if ib_observed else None,
            "snapshot_age_seconds": ib_age,
        },
        "parity_ticks": {
            "bid_delta": bid_delta_ticks, "ask_delta": ask_delta_ticks,
            "midpoint_delta": midpoint_delta_ticks, "spread_delta": spread_delta_ticks,
            "max": policy.max_basis_ticks,
        },
        "spread_ticks": {"nt": nt_spread_ticks, "ibkr": ib_spread_ticks, "max": policy.max_spread_ticks},
        "basis_ticks": {"value": abs(midpoint_delta_ticks) if midpoint_delta_ticks is not None else None,
                        "max": policy.max_basis_ticks},
        "fixed_delay_classification": fixed_delay,
        "snapshot_verdict": not reasons,
        "failure_reasons": reasons,
    }
    return ContractResult(contract, root, "pass" if not reasons else "fail", evidence)


def certify_seats(
    *, seats: Sequence[EnabledSeat], resolver: Callable[[str], str],
    quote_samples: Sequence[QuoteSample], ibkr_quotes: Mapping[str, IBKRQuote], now_utc: datetime,
    nt_capture_utc: Optional[datetime] = None,
) -> list[SeatResult]:
    """Produce exactly one appendable result for every enabled seat."""
    resolved, resolve_failures = resolve_enabled_contracts(seats, resolver)
    samples_by_contract: dict[str, list[QuoteSample]] = {}
    for sample in quote_samples:
        samples_by_contract.setdefault(sample.contract, []).append(sample)
    verdicts: dict[str, ContractResult] = {}
    results: list[SeatResult] = []
    for seat in seats:
        contract = resolved.get(seat.live_strategy_id, f"{seat.root} UNRESOLVED")
        if seat.live_strategy_id in resolve_failures:
            verdict = _failure_evidence(contract, seat.root, resolve_failures[seat.live_strategy_id], tick_size=seat.tick_size)
        else:
            verdict = verdicts.get(contract)
            if verdict is None:
                verdict = certify_contract(
                    contract=contract, root=seat.root, tick_size=seat.tick_size,
                    samples=samples_by_contract.get(contract, []),
                    ibkr_quote=ibkr_quotes.get(contract), now_utc=now_utc,
                    nt_capture_utc=nt_capture_utc,
                )
                verdicts[contract] = verdict
        evidence = dict(verdict.evidence)
        evidence["live_strategy_id"] = seat.live_strategy_id
        results.append(SeatResult(seat.live_strategy_id, contract, verdict.status, evidence))
    return results


def _production_resolver(instrument_id: str) -> str:
    _ensure_engine_path()
    from src.crosstrade.trading import _instrument_for_nt
    return _instrument_for_nt(instrument_id)


def _ib_contracts(contracts: Iterable[str]) -> dict[str, object]:
    """Build exact Future objects with exchange metadata from production map."""
    _ensure_engine_path()
    from ib_async import Future
    from src.tradovate.ibkr_feed import INSTRUMENT_MAP
    built: dict[str, object] = {}
    for contract in sorted(set(contracts)):
        parts = contract.split()
        if len(parts) != 2 or "-" not in parts[1]:
            continue
        root, month_year = parts
        try:
            month, year = month_year.split("-", 1)
            expiry = f"20{int(year):02d}{int(month):02d}"
        except ValueError:
            continue
        mapping = INSTRUMENT_MAP.get(f"{root}.v.0")
        if mapping is None:
            continue
        symbol, exchange = mapping
        if root == "SI":
            built[contract] = Future(
                symbol=symbol,
                exchange=exchange,
                lastTradeDateOrContractMonth=expiry,
                multiplier="5000",
                tradingClass="SI",
            )
        else:
            built[contract] = Future(symbol=symbol, exchange=exchange, lastTradeDateOrContractMonth=expiry)
    return built


async def fetch_ibkr_quotes(
    contracts: Iterable[str], *, client_id: int, now_utc: datetime,
    ib_factory: Optional[Callable[[], object]] = None,
    contract_builder: Optional[Callable[[Iterable[str]], dict[str, object]]] = None,
    before_snapshots: Optional[Callable[[], Any]] = None,
    clock: Optional[Callable[[], datetime]] = None,
) -> dict[str, IBKRQuote]:
    """Qualify first, then open the NT evidence window and snapshot per contract."""
    if ib_factory is None:
        from ib_async import IB
        ib_factory = IB
    desired = sorted(set(contracts))
    built = (contract_builder or _ib_contracts)(desired)
    missing = IBKRQuote(None, None, None)
    result: dict[str, IBKRQuote] = {contract: missing for contract in desired}
    qualified_contracts: dict[str, object] = {}
    ib = ib_factory()
    gate = asyncio.Semaphore(IBKR_CONTRACT_CONCURRENCY)
    observed_clock = clock or (lambda: _utc(now_utc))

    async def qualify_one(contract: str) -> None:
        candidate = built.get(contract)
        if candidate is None:
            return
        try:
            async with gate:
                qualified = await ib.qualifyContractsAsync(candidate)
            if qualified and qualified[0] is not None:
                qualified_contracts[contract] = qualified[0]
        except Exception:
            # An unsupported contract remains a missing quote for just that seat.
            result[contract] = missing

    async def snapshot_one(contract: str, qualified: object) -> None:
        try:
            async with gate:
                tickers = await ib.reqTickersAsync(qualified)
                observed_at = _utc(observed_clock())
            ticker = tickers[0] if tickers else None
            result[contract] = IBKRQuote(
                bid=getattr(ticker, "bid", None) if ticker else None,
                ask=getattr(ticker, "ask", None) if ticker else None,
                timestamp=_utc(getattr(ticker, "time", None)) if ticker else None,
                observed_at=observed_at,
            )
        except Exception:
            # Unsupported/unauthorized contracts become missing quotes and are
            # persisted as seat failures; they cannot abandon the batch.
            result[contract] = missing

    try:
        await ib.connectAsync(IB_HOST, IB_PORT, clientId=client_id, readonly=True, timeout=10)
        # Qualification can be materially slower than a liquid quote lifetime.
        # It must finish before the AddOn evidence window begins.
        await asyncio.gather(*(qualify_one(contract) for contract in desired))
        if before_snapshots is not None:
            await before_snapshots()
        await asyncio.gather(*(snapshot_one(contract, qualified)
                               for contract, qualified in qualified_contracts.items()))
    finally:
        if ib.isConnected():
            ib.disconnect()
    return result


def persist_results(db: object, results: Sequence[SeatResult], *, certified_at: datetime) -> None:
    """Append one CHECK-compatible pass/fail row for every enabled seat."""
    certified_at = _utc(certified_at)
    for result in results:
        if result.status not in {"pass", "fail"}:
            raise RuntimeError(f"invalid certification status: {result.status!r}")
        db.execute(_text("""
            INSERT INTO canonical_contract_certifications
                (live_strategy_id, contract_symbol, status, certified_at, evidence)
            VALUES (:live_strategy_id, :contract_symbol, :status, :certified_at,
                    CAST(:evidence AS jsonb))
        """), {
            "live_strategy_id": result.live_strategy_id,
            "contract_symbol": result.contract,
            "status": result.status,
            "certified_at": certified_at,
            "evidence": json.dumps(result.evidence, sort_keys=True, default=str),
        })


def _get_db() -> object:
    _ensure_engine_path()
    from src.database.connection import get_db
    return get_db()


async def run_certification(
    *, dry_run: bool, client_id: int, now_utc: Optional[datetime] = None,
    clock: Optional[Callable[[], datetime]] = None,
) -> list[SeatResult]:
    # now_utc is a deterministic test seam. Production always captures time from
    # the clock after snapshots have returned.
    time_source = clock or ((lambda: _utc(now_utc)) if now_utc is not None else (lambda: datetime.now(timezone.utc)))
    with _get_db() as db:
        seats = load_enabled_seats(db)
        if not seats:
            raise RuntimeError("enabled-seat query returned no enabled seats")
        resolved, _ = resolve_enabled_contracts(seats, _production_resolver)
        seats_by_id = {seat.live_strategy_id: seat for seat in seats}
        liquid_contracts = [
            contract for seat_id, contract in resolved.items()
            if (POLICIES.get(seats_by_id[seat_id].root) is not None
                and POLICIES[seats_by_id[seat_id].root].liquidity_class == "liquid")
        ]
        samples: list[QuoteSample] = []
        nt_capture_utc: Optional[datetime] = None

        async def capture_nt_evidence() -> None:
            nonlocal samples, nt_capture_utc
            samples = await poll_for_fresh_liquid_samples(
                db, liquid_contracts, load_samples=load_quote_samples, clock=time_source
            )
            # The transport-age predicate describes freshness at the NT capture
            # boundary.  Snapshot latency must not turn a fresh heartbeat into a
            # thin-contract transport failure.
            nt_capture_utc = _utc(time_source())

        # Snapshot only known, supported exact contracts.  The fetcher completes
        # qualification before invoking capture_nt_evidence, so setup latency
        # cannot consume the five-second liquid evidence window.
        snapshot_contracts = [
            contract for seat_id, contract in resolved.items()
            if POLICIES.get(seats_by_id[seat_id].root) is not None
        ]
        quotes = await fetch_ibkr_quotes(
            snapshot_contracts, client_id=client_id, now_utc=_utc(time_source()),
            before_snapshots=capture_nt_evidence, clock=time_source,
        )
        # Quotes returned after an earlier clock read must be judged against this
        # post-snapshot capture, and every persisted row shares this exact value.
        certified_at = _utc(time_source())
        results = certify_seats(
            seats=seats, resolver=_production_resolver, quote_samples=samples,
            ibkr_quotes=quotes, now_utc=certified_at, nt_capture_utc=nt_capture_utc,
        )
        if not dry_run:
            persist_results(db, results, certified_at=certified_at)
    return results


def _print_results(results: Sequence[SeatResult], *, as_json: bool) -> None:
    if as_json:
        print(json.dumps([asdict(result) for result in results], sort_keys=True, default=str))
        return
    for result in results:
        print(f"seat={result.live_strategy_id} contract={result.contract} status={result.status} reasons={','.join(result.evidence['failure_reasons']) or '-'}")


def _client_id(raw: Optional[str]) -> int:
    try:
        value = int(raw if raw is not None else os.environ.get("RALPH_IBKR_CERT_CLIENT_ID", str(DEFAULT_CLIENT_ID)))
    except ValueError as exc:
        raise ValueError("client id must be an integer") from exc
    if value < 0:
        raise ValueError("client id must be non-negative")
    return value


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Certify exact NT quotes against readonly IBKR snapshots (#1592).")
    parser.add_argument("--dry-run", action="store_true", help="evaluate but do not insert certification rows")
    parser.add_argument("--json", action="store_true", help="emit machine-readable evidence JSON")
    parser.add_argument("--client-id", help="IB Gateway data-only client id (default: RALPH_IBKR_CERT_CLIENT_ID or 61)")
    args = parser.parse_args(argv)
    try:
        os.chdir(ENGINE_DIR)
        from dotenv import load_dotenv
        load_dotenv(".env")
        results = asyncio.run(run_certification(dry_run=args.dry_run, client_id=_client_id(args.client_id)))
    except KeyboardInterrupt:
        return EXIT_OPERATIONAL_ERROR
    except Exception as exc:
        payload = {"status": "operational_error", "error": str(exc)}
        print(json.dumps(payload, sort_keys=True) if args.json else f"ERROR: {exc}", file=sys.stderr)
        return EXIT_OPERATIONAL_ERROR
    _print_results(results, as_json=args.json)
    return EXIT_CERTIFICATION_FAILED if any(result.status == "fail" for result in results) else EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
