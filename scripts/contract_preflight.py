#!/usr/bin/env python3
"""Validate production-resolved futures contracts against NinjaTrader (#1455).

The resolver is imported from ``src.crosstrade.trading`` rather than copied here:
the value checked is exactly the one the executor will send.  Broker probing is
restricted to the isolated SimRalph-Test account and never uses cancel-all.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional, Sequence

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))
from simralph_test_ownership import (
    OwnershipError,
    SimRalphTestOwnership,
    acquire_simralph_test_ownership,
)

REPO_ROOT = SCRIPT_DIR.parent
ENGINE_DIR = REPO_ROOT / "engine"
TEST_ACCOUNT = "SimRalph-Test"
VALIDATION_MAX_AGE = timedelta(days=7)
PROBE_DELAY_SECONDS = 2
BROKER_TIMEOUT_SECONDS = 30
FLAT_TIMEOUT_SECONDS = 30
POLL_SECONDS = 1
# Bound the remaining path from a pre-buy safety check through the latest
# bounded order/fill-confirmation attempt at which cleanup may be dispatched.
# Include the final loop ownership query, cleanup ownership query, and gate
# evaluation budget. The production gate itself keeps an additional 20-second
# send buffer.
PROBE_CLEANUP_WINDOW_SECONDS = 3 * BROKER_TIMEOUT_SECONDS + POLL_SECONDS
OWNERSHIP_QUERY_TIMEOUT_SECONDS = 1
GATE_EVALUATION_BUDGET_SECONDS = 2

EXIT_OK = 0
EXIT_ASSERTION_FAILED = 1
EXIT_OPERATIONAL_ERROR = 2
EXIT_FLAT_UNVERIFIED = 3

# These products can enter a delivery period, unlike cash-settled index/rate/FX
# futures. Keep this explicit: an unknown product is not silently classified as
# physical merely because its monthly listing cycle resembles one.
PHYSICALLY_DELIVERED = frozenset({
    "GC", "MGC", "SI", "SIL", "HG", "MHG", "PL", "PA",
    "CL", "MCL", "NG", "HE", "LE", "GF", "ZS",
})


@dataclass(frozen=True)
class ValidationRecord:
    instrument: str
    resolved_contract: str
    validated_at: datetime


@dataclass
class PreflightResult:
    instrument: str
    resolved_contract: str
    status: str
    assertion: Optional[str] = None
    detail: str = ""
    probed: bool = False
    flat_verified: Optional[bool] = None


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def base_symbol(instrument: str) -> str:
    """Normalize DB/Ralph IDs (``GC.v.0``) to a broker root (``GC``)."""
    value = instrument.strip().upper().removesuffix(".V.0")
    if not value or any(char.isspace() for char in value):
        raise ValueError(f"invalid instrument symbol: {instrument!r}")
    return value


def delivery_month_is_safe(symbol: str, resolved_contract: str, now: datetime) -> bool:
    """Physical products must resolve strictly after the current UTC month."""
    if base_symbol(symbol) not in PHYSICALLY_DELIVERED:
        return True
    parts = resolved_contract.split()
    if len(parts) != 2:
        raise ValueError(f"malformed resolved contract: {resolved_contract!r}")
    try:
        month_text, year_text = parts[1].split("-", 1)
        delivery = (2000 + int(year_text), int(month_text))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"malformed resolved contract: {resolved_contract!r}") from exc
    if not 1 <= delivery[1] <= 12:
        raise ValueError(f"malformed resolved contract: {resolved_contract!r}")
    current = _utc(now)
    return delivery > (current.year, current.month)


def should_probe(
    record: Optional[ValidationRecord], resolved_contract: str, now: datetime,
    *, force: bool = False,
) -> bool:
    """Probe changed contracts and validations older than seven days."""
    if force or record is None or record.resolved_contract != resolved_contract:
        return True
    return _utc(now) - _utc(record.validated_at) >= VALIDATION_MAX_AGE


def exit_code_for(results: Sequence[PreflightResult]) -> int:
    """Map results to stable, documented CLI exit codes."""
    if any(result.assertion == "flat_verification" for result in results):
        return EXIT_FLAT_UNVERIFIED
    if any(result.status == "failed" and result.assertion in {
        "delivery_month", "broker_acceptance",
    } for result in results):
        return EXIT_ASSERTION_FAILED
    if any(result.status == "failed" for result in results):
        return EXIT_OPERATIONAL_ERROR
    return EXIT_OK


# Database layer is lazy so pure tests and --help never load config/credentials.
def _text(sql: str) -> object:
    from sqlalchemy import text
    return text(sql)


def _get_db() -> object:
    engine_path = str(ENGINE_DIR)
    if engine_path not in sys.path:
        sys.path.insert(0, engine_path)
    from src.database.connection import get_db
    return get_db()


def _get_ownership_db() -> object:
    """Use a dedicated owner session with bounded lock/statement waits."""
    engine_path = str(ENGINE_DIR)
    if engine_path not in sys.path:
        sys.path.insert(0, engine_path)
    from src.database.connection import get_db_bounded
    context = get_db_bounded(
        statement_timeout=f"{OWNERSHIP_QUERY_TIMEOUT_SECONDS}s",
        lock_timeout="250ms",
    )
    return _BoundedOwnershipContext(context)


class _BoundedOwnershipSession:
    """Pin the lease backend and make any failed assertion permanently sticky.

    Never recover a failed ownership query for later probes or cleanup: that
    could reconnect to a different backend after the session advisory lock was
    lost. The only permitted next operation is release; an ambiguous acquire or
    failed unlock invalidates the connection so PostgreSQL releases its lock.
    """
    def __init__(self, session: object) -> None:
        self._session = session
        self._backend_pid: int | None = None
        self._failed = False
        self._lock_acquired = False
        self._unlocked = False
        self._invalidated = False

    @staticmethod
    def _sql(statement: object) -> str:
        return str(getattr(statement, "text", statement)).casefold()

    @staticmethod
    def _row_value(row: object, field: str) -> object:
        mapping = getattr(row, "_mapping", None)
        if mapping is not None and field in mapping:
            return mapping[field]
        return row[0]

    def _invalidate(self) -> None:
        if not self._invalidated:
            self._invalidated = True
            self._session.invalidate()

    def execute(self, statement: object, parameters: dict[str, object] | None = None) -> object:
        sql = self._sql(statement)
        is_acquire = "pg_try_advisory_lock" in sql
        is_unlock = "pg_advisory_unlock" in sql
        is_backend = "pg_backend_pid" in sql
        if self._failed and not is_unlock:
            raise OwnershipError("SimRalph-Test ownership session was already lost")
        try:
            result = self._session.execute(statement, parameters)
            if is_acquire or is_unlock or is_backend:
                row = result.fetchone()
                field = ("acquired" if is_acquire else "released" if is_unlock else "backend_pid")
                value = self._row_value(row, field)
                if is_acquire:
                    self._lock_acquired = value is True
                elif is_unlock:
                    self._unlocked = value is True
                else:
                    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
                        raise OwnershipError("ownership backend pid was malformed")
                    if self._backend_pid is None:
                        self._backend_pid = value
                    elif value != self._backend_pid:
                        self._failed = True
                        self._invalidate()
                        raise OwnershipError("ownership session reconnected to a different PostgreSQL backend")
                return _BufferedRow(value_row=row)
            return result
        except Exception:
            self._failed = True
            if is_acquire or is_unlock:
                self._invalidate()
            raise

    def close(self) -> object:
        return self._session.close()


class _BufferedRow:
    def __init__(self, value_row: object) -> None:
        self._row = value_row
        self._used = False

    def fetchone(self) -> object:
        if self._used:
            return None
        self._used = True
        return self._row



class _BoundedOwnershipContext:
    def __init__(self, context: object) -> None:
        self._context = context
        self._wrapped: _BoundedOwnershipSession | None = None

    def __enter__(self) -> _BoundedOwnershipSession:
        session = self._context.__enter__()
        self._wrapped = _BoundedOwnershipSession(session)
        return self._wrapped

    def __exit__(self, exc_type: object, exc: object, tb: object) -> object:
        if self._wrapped is not None and self._wrapped._lock_acquired and not self._wrapped._unlocked:
            # Covers acquire-success followed by an assertion failure before
            # SimRalphTestOwnership could return a lease object to its caller.
            self._wrapped._invalidate()
        return self._context.__exit__(exc_type, exc, tb)


def _row_value(row: object, field: str) -> object:
    mapping = getattr(row, "_mapping", None)
    if mapping is None or field not in mapping:
        raise RuntimeError(f"contract preflight query returned malformed row: missing {field}")
    return mapping[field]


def load_enabled_instruments(db: object) -> list[str]:
    rows = db.execute(_text("""
        SELECT DISTINCT i.symbol AS instrument
          FROM live_strategies ls
          JOIN winners w ON w.id = ls.winner_id
          JOIN instruments i ON i.id = w.instrument_id
         WHERE ls.is_enabled = TRUE
         ORDER BY i.symbol
    """)).fetchall()
    instruments: list[str] = []
    for row in rows:
        value = _row_value(row, "instrument")
        if not isinstance(value, str) or not value.strip():
            raise RuntimeError("contract preflight read a blank enabled instrument")
        instruments.append(base_symbol(value))
    return sorted(set(instruments))


def load_validation(db: object, instrument: str) -> Optional[ValidationRecord]:
    row = db.execute(_text("""
        SELECT instrument, resolved_contract, validated_at
          FROM contract_preflight_validations
         WHERE instrument = :instrument
    """), {"instrument": instrument}).fetchone()
    if row is None:
        return None
    stored_instrument = _row_value(row, "instrument")
    resolved = _row_value(row, "resolved_contract")
    validated_at = _row_value(row, "validated_at")
    if (not isinstance(stored_instrument, str) or not isinstance(resolved, str)
            or not isinstance(validated_at, datetime)):
        raise RuntimeError("contract preflight validation row is malformed")
    return ValidationRecord(stored_instrument, resolved, _utc(validated_at))


def record_validation(db: object, instrument: str, resolved_contract: str) -> None:
    db.execute(_text("""
        INSERT INTO contract_preflight_validations
            (instrument, resolved_contract, validated_at)
        VALUES (:instrument, :resolved_contract, NOW())
        ON CONFLICT (instrument) DO UPDATE
          SET resolved_contract = EXCLUDED.resolved_contract,
              validated_at = EXCLUDED.validated_at
    """), {"instrument": instrument, "resolved_contract": resolved_contract})
    # Persist each successful probe before moving to the next contract, so a
    # later broker failure cannot erase durable success from an earlier probe.
    db.commit()


def _position_root(position: object) -> str:
    instrument = getattr(position, "instrument", None)
    if not isinstance(instrument, str) or not instrument.strip():
        raise RuntimeError("broker returned a position with no instrument")
    return instrument.split(None, 1)[0].upper()


def _exit_send_is_safe(instrument: str, now: datetime) -> bool:
    """Use the production closeposition gate before opening a probe position.

    A probe is not safe to start unless the exact same safety policy used by
    ``CrossTradeTrader.flatten_position`` permits its cleanup at dispatch time.
    This check deliberately does not weaken or bypass the executor's OCO guard.
    """
    engine_path = str(ENGINE_DIR)
    if engine_path not in sys.path:
        sys.path.insert(0, engine_path)
    from src.live.session import cme_exit_send_safe

    return cme_exit_send_safe(f"{instrument}.v.0", now)


def _probe_cleanup_window_safe(
    gate: Callable[[str, datetime], bool], instrument: str, now: datetime,
) -> bool:
    """Require cleanup to remain permitted through the bounded probe window."""
    started = time.monotonic()
    if not gate(instrument, now):
        return False
    if time.monotonic() - started > GATE_EVALUATION_BUDGET_SECONDS:
        return False
    latest_cleanup_dispatch = now + timedelta(seconds=(
        PROBE_CLEANUP_WINDOW_SECONDS + 2 * OWNERSHIP_QUERY_TIMEOUT_SECONDS
        + GATE_EVALUATION_BUDGET_SECONDS
    ))
    if not gate(instrument, latest_cleanup_dispatch):
        return False
    return time.monotonic() - started <= GATE_EVALUATION_BUDGET_SECONDS


async def _bounded(awaitable: object, timeout: int) -> object:
    return await asyncio.wait_for(awaitable, timeout=timeout)  # type: ignore[arg-type]


async def _open_positions(trader: object) -> list[object]:
    positions = await _bounded(
        trader.get_positions(account_name=TEST_ACCOUNT, raise_on_degraded=True),
        BROKER_TIMEOUT_SECONDS,
    )
    if not isinstance(positions, list):
        raise RuntimeError("broker returned malformed positions response")
    return [position for position in positions if getattr(position, "net_pos", 0) != 0]


async def _flatten_and_verify(
    trader: object, instrument: str, *, ownership_checker: Callable[[], None] | None = None,
) -> tuple[bool, str]:
    """Flatten this probe's instrument, then prove the entire account is flat."""
    notes: list[str] = []

    def assert_ownership() -> None:
        if ownership_checker is not None:
            ownership_checker()

    # This probe only ever creates one current-instrument position. Do not sweep
    # unrelated Test-account exposure, and never send a cleanup mutation after
    # the shared ownership lease has been lost.
    try:
        assert_ownership()
        flattened = await _bounded(
            trader.flatten_position(TEST_ACCOUNT, f"{instrument}.v.0"), BROKER_TIMEOUT_SECONDS,
        )
        if flattened is not True:
            notes.append(f"flatten returned {flattened!r}")
    except OwnershipError as exc:
        return False, "; ".join(notes + [f"cleanup skipped after ownership loss: {exc}"])
    except Exception as exc:
        notes.append(f"flatten raised: {exc}")

    deadline = asyncio.get_running_loop().time() + FLAT_TIMEOUT_SECONDS
    while True:
        try:
            assert_ownership()
            positions = await _open_positions(trader)
        except OwnershipError as exc:
            return False, "; ".join(notes + [f"flat verification unavailable after ownership loss: {exc}"])
        except Exception as exc:
            return False, "; ".join(notes + [f"flat verification read failed: {exc}"])
        if not positions:
            return True, "; ".join(notes)
        if asyncio.get_running_loop().time() >= deadline:
            names = sorted({_position_root(position) for position in positions})
            return False, "; ".join(notes + [f"positions remain open: {names}"])
        await asyncio.sleep(POLL_SECONDS)


async def probe_contract(
    trader: object, instrument: str, resolved_contract: str,
    *, ownership_checker: Callable[[], None] | None = None,
    exit_send_safety: Callable[[str, datetime], bool] | None = None,
) -> PreflightResult:
    """Round-trip one contract while retaining exclusive Test-account ownership."""
    failure: Optional[str] = None
    ownership_failure: OwnershipError | None = None
    dispatched = False
    cleanup_gate_refused = False
    initial_flat: bool | None = None
    flat: bool = False
    cleanup_note = ""

    def assert_ownership() -> None:
        if ownership_checker is not None:
            ownership_checker()

    try:
        assert_ownership()
        initial = await _open_positions(trader)
        if initial:
            names = sorted({_position_root(position) for position in initial})
            failure = f"{TEST_ACCOUNT} was not flat before probe: {names}"
            initial_flat = False
        else:
            initial_flat = True
            assert_ownership()
            gate = exit_send_safety or _exit_send_is_safe
            try:
                cleanup_safe = _probe_cleanup_window_safe(
                    gate, instrument, datetime.now(timezone.utc),
                )
            except Exception as exc:  # noqa: BLE001 — unknown gate state must not create exposure
                cleanup_safe = False
                failure = (
                    f"CME exit-send safety gate unavailable ({type(exc).__name__}); "
                    "probe order was not sent"
                )
            if not cleanup_safe:
                # Do not create exposure during a session window in which the
                # production cleanup path could refuse to send closeposition.
                cleanup_gate_refused = True
                if not failure:
                    failure = (
                        "CME exit-send safety gate does not cover the bounded probe-to-cleanup window; "
                        "probe order was not sent"
                    )
            else:
                # Mark dispatched before awaiting the broker: a timeout can
                # have reached CrossTrade and must be cleaned up if ownership
                # remains.
                dispatched = True
                placed = await _bounded(trader.place_order(
                    account_name=TEST_ACCOUNT,
                    instrument_id=f"{instrument}.v.0",
                    action="Buy",
                    order_type="MARKET",
                    quantity=1,
                ), BROKER_TIMEOUT_SECONDS)
                error = getattr(placed, "error", None)
                status = getattr(placed, "status", None)
                if error or status not in {"Sent", "Working", "Filled"}:
                    failure = f"order rejected or outcome unknown: status={status!r} error={error!r}"
                else:
                    deadline = asyncio.get_running_loop().time() + BROKER_TIMEOUT_SECONDS
                    confirmed = False
                    while asyncio.get_running_loop().time() < deadline:
                        assert_ownership()
                        positions = await _open_positions(trader)
                        if any(_position_root(position) == instrument for position in positions):
                            confirmed = True
                            break
                        await asyncio.sleep(POLL_SECONDS)
                    if not confirmed:
                        failure = "market order was sent but no broker position was confirmed"
    except OwnershipError as exc:
        ownership_failure = exc
        failure = str(exc)
    except Exception as exc:
        failure = f"broker probe error: {exc}"
    finally:
        if dispatched:
            flat, cleanup_note = await _flatten_and_verify(
                trader, instrument, ownership_checker=ownership_checker,
            )
        elif initial_flat is True:
            # A pre-placement ownership failure follows a confirmed flat read;
            # no broker operation was issued and therefore no cleanup is safe or needed.
            flat, cleanup_note = True, "no cleanup: probe was not dispatched"
        else:
            flat, cleanup_note = False, "no cleanup: account flatness was not established"

    detail = "; ".join(part for part in (failure, cleanup_note) if part)
    # A flatness failure is CRITICAL even when losing ownership was its cause.
    if not flat:
        return PreflightResult(instrument, resolved_contract, "failed", "flat_verification", detail, True, False)
    if ownership_failure is not None:
        return PreflightResult(instrument, resolved_contract, "failed", "ownership", detail, True, True)
    if cleanup_gate_refused:
        return PreflightResult(instrument, resolved_contract, "failed", "cleanup_safety", detail, False, True)
    if failure:
        return PreflightResult(instrument, resolved_contract, "failed", "broker_acceptance", failure, True, True)
    return PreflightResult(instrument, resolved_contract, "passed", probed=True, flat_verified=True)


def _resolve_contract(symbol: str) -> str:
    engine_path = str(ENGINE_DIR)
    if engine_path not in sys.path:
        sys.path.insert(0, engine_path)
    # Import the execution functions, never a local roll-rule copy.
    from src.crosstrade.trading import _get_front_month_mmyy, _instrument_for_nt

    instrument_id = f"{symbol}.v.0"
    resolved = _instrument_for_nt(instrument_id)
    # Exercise both production helpers and fail closed if their contract changes.
    if not resolved.endswith(f" {_get_front_month_mmyy(symbol)}"):
        raise RuntimeError(f"production contract resolver disagreed for {symbol}: {resolved}")
    return resolved


async def _probe_all(
    db: object, pending: Sequence[PreflightResult], ownership: SimRalphTestOwnership,
    *, delay_seconds: int = PROBE_DELAY_SECONDS,
) -> list[PreflightResult]:
    from src.crosstrade.client import CrossTradeClient
    from src.crosstrade.trading import CrossTradeTrader

    trader = CrossTradeTrader(CrossTradeClient())
    results: list[PreflightResult] = []
    try:
        for index, result in enumerate(pending):
            outcome = await probe_contract(
                trader, result.instrument, result.resolved_contract,
                ownership_checker=ownership.assert_held,
            )
            results.append(outcome)
            if outcome.assertion in {"ownership", "flat_verification"}:
                # Lost ownership or an unprovably flat account ends this shared
                # account lifecycle. Do not start another broker probe.
                results.extend(PreflightResult(
                    item.instrument, item.resolved_contract, "failed", outcome.assertion,
                    outcome.detail, False, False if outcome.assertion == "flat_verification" else None,
                ) for item in pending[index + 1:])
                break
            if outcome.status == "passed" and outcome.flat_verified:
                record_validation(db, outcome.instrument, outcome.resolved_contract)
            if index < len(pending) - 1:
                await asyncio.sleep(delay_seconds)
    finally:
        await _bounded(trader.client.close(), BROKER_TIMEOUT_SECONDS)
    return results


def run_preflight(
    *, instrument: Optional[str], dry_run: bool, force_probe: bool,
    now: Optional[datetime] = None,
) -> list[PreflightResult]:
    """Resolve every enabled contract, assert delivery safety, then probe as needed."""
    current = _utc(now or datetime.now(timezone.utc))
    with _get_db() as db:
        enabled = load_enabled_instruments(db)
        if instrument:
            wanted = base_symbol(instrument)
            enabled = [value for value in enabled if value == wanted]
            if not enabled:
                raise ValueError(f"no enabled live_strategies row for instrument {wanted}")

        results: list[PreflightResult] = []
        pending: list[PreflightResult] = []
        for symbol in enabled:
            resolved = _resolve_contract(symbol)
            if not delivery_month_is_safe(symbol, resolved, current):
                results.append(PreflightResult(
                    symbol, resolved, "failed", "delivery_month",
                    "physically-delivered symbol resolved to its current delivery month",
                ))
                continue
            record = load_validation(db, symbol)
            if should_probe(record, resolved, current, force=force_probe):
                planned = PreflightResult(symbol, resolved, "would_probe" if dry_run else "pending")
                if dry_run:
                    results.append(planned)
                else:
                    pending.append(planned)
            else:
                results.append(PreflightResult(
                    symbol, resolved, "skipped", detail="unchanged successful validation is under 7 days old",
                ))
        if pending:
            # Use the same session advisory-lock boundary as the bracket canary.
            # Contention is an explicit failed probe and deliberately constructs
            # no CrossTrade client, hence makes zero broker order calls.
            try:
                ownership = acquire_simralph_test_ownership(_get_ownership_db)
            except Exception as exc:
                results.extend(PreflightResult(
                    item.instrument, item.resolved_contract, "failed", "ownership",
                    f"SimRalph-Test ownership acquisition failed ({type(exc).__name__})",
                    False, None,
                ) for item in pending)
            else:
                try:
                    results.extend(asyncio.run(_probe_all(db, pending, ownership)))
                finally:
                    try:
                        ownership.release()
                    except Exception as exc:
                        # Keep the probe's critical flat-verification result if
                        # the lease transaction timed out and explicit unlock
                        # cannot run. The bounded session invalidates itself on
                        # an ambiguous unlock, releasing the session lock.
                        results.extend(PreflightResult(
                            item.instrument, item.resolved_contract, "failed",
                            "ownership_release",
                            f"SimRalph-Test ownership release failed ({type(exc).__name__})",
                            False, None,
                        ) for item in pending)
    return sorted(results, key=lambda result: result.instrument)


def _alert(result: PreflightResult) -> None:
    severity = "CRITICAL" if result.assertion == "flat_verification" else "WARNING"
    message = (
        f"{severity}: contract preflight {result.assertion or 'failure'} — "
        f"instrument={result.instrument} resolved_contract={result.resolved_contract}; {result.detail}"
    )
    try:
        if str(SCRIPT_DIR) not in sys.path:
            sys.path.insert(0, str(SCRIPT_DIR))
        from notify import notify
        notify(
            "contract_preflight_failure", result.instrument, severity, message,
            source="contract_preflight", dedup_minutes=30,
            payload={"instrument": result.instrument, "resolved_contract": result.resolved_contract,
                     "assertion": result.assertion, "detail": result.detail},
            first_detection=True,
        )
    except Exception as exc:
        print(f"alert delivery failed: {exc}", file=sys.stderr)


def _print_results(results: Sequence[PreflightResult], as_json: bool) -> None:
    if as_json:
        print(json.dumps([asdict(result) for result in results], default=str, sort_keys=True))
        return
    for result in results:
        print(
            f"instrument={result.instrument} resolved_contract={result.resolved_contract} "
            f"status={result.status} assertion={result.assertion or '-'} "
            f"probed={result.probed} flat_verified={result.flat_verified} detail={result.detail}"
        )


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Validate production-resolved contracts against NinjaTrader (#1455).",
        epilog=("Exit codes: 0=success; 1=delivery-month or broker-acceptance assertion failed; "
                "2=operational/configuration failure; 3=SimRalph-Test could not be verified flat."),
    )
    parser.add_argument("--instrument", metavar="SYMBOL", help="check one enabled instrument")
    parser.add_argument("--dry-run", action="store_true", help="resolve/assert and print probes without placing orders")
    parser.add_argument("--force-probe", action="store_true", help="probe every enabled instrument")
    parser.add_argument("--json", action="store_true", help="emit machine-readable result JSON")
    args = parser.parse_args(argv)

    try:
        # Systemd runs from engine/, and ad-hoc invocations use that exact
        # directory too before production imports construct settings.
        os.chdir(ENGINE_DIR)
        from dotenv import load_dotenv
        load_dotenv(".env")
        results = run_preflight(
            instrument=args.instrument, dry_run=args.dry_run, force_probe=args.force_probe,
        )
    except KeyboardInterrupt:
        print("contract preflight interrupted; cleanup was attempted before exit", file=sys.stderr)
        return 130
    except ValueError as exc:
        parser.error(str(exc))
    except Exception as exc:
        failed = PreflightResult("unknown", "unknown", "failed", "operational", str(exc))
        _alert(failed)
        _print_results([failed], args.json)
        return EXIT_OPERATIONAL_ERROR

    for result in results:
        if result.status == "failed":
            _alert(result)
    _print_results(results, args.json)
    return exit_code_for(results)


if __name__ == "__main__":
    raise SystemExit(main())
