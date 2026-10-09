#!/usr/bin/env python3
"""NT tick-heartbeat coverage-parity guard (issue #2156 item 9).

For every root of an enabled ``live_strategies`` row, the contract the executor
would send to NinjaTrader must have a fresh row in ``nt_latest_tick_heartbeats``.
Otherwise the stale-tick entry gate (#1437/#2140) blocks entries on that root, and
nobody finds out until a trade is missed. This guard runs before the earliest
entry window and once mid-session so the gap is seen first.

Each root is classified as:

* ``ok``             - the resolved contract ticked within ``--stale-minutes``.
* ``missing_root``   - no heartbeat row for the root at all.
* ``roll_mismatch``  - rows exist only for other contract months of the root,
                       which means the AddOn and the executor disagree on the
                       roll. The executor's contract is the one that trades.
* ``frozen``         - the resolved contract's row exists but its
                       ``last_tick_utc`` is older than ``--stale-minutes``.
* ``skipped_closed`` - the root's market is closed now or was closed within the
                       last ``--stale-minutes``, so silence is expected.

Contract resolution goes through the production resolver
``src.crosstrade.trading._instrument_for_nt``, never a reimplementation. NT
names are compared through ``stale_tick_detector.canonical_nt_contract``, which
maps the AddOn's ``ES DEC26`` and the executor's ``ES 12-26`` to one key.
Session awareness reuses ``src.live.session.cme_globex_open``, which is the gate
the executor's feed-health alerts use, plus the CBOT grain segment helper.

READ-ONLY against the database. The only write is the local dedup state file.

Exit codes: 0 = every evaluated root ok (or skipped), 1 = findings, 2 = an
operational failure (DB unreachable, resolver error). A DB error is never a pass.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Iterable, Mapping, Optional, Sequence
from zoneinfo import ZoneInfo

_SCRIPTS_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _SCRIPTS_DIR.parent
_ENGINE_DIR = _REPO_ROOT / "engine"
for _path in (str(_ENGINE_DIR), str(_SCRIPTS_DIR)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from src.config import MINI_INSTRUMENT_MAP  # noqa: E402
from src.crosstrade.trading import _instrument_for_nt  # noqa: E402
from src.live.session import (  # noqa: E402
    cme_globex_open,
    grain_session_close,
    is_grain_instrument,
)
from src.live.stale_tick_detector import (  # noqa: E402
    canonical_nt_contract,
    normalize_root,
)
from src.tradovate.instrument_identity import canonical_ibkr_instrument_id  # noqa: E402

ET = ZoneInfo("America/New_York")

# Default staleness threshold. The 2026-10-09 02:30 UTC incident replay has
# ES/HG/CL/SI frozen at 02:24 (six minutes old) and NQ at 02:23. A 10-minute
# default would have called those five roots healthy, so the default is five.
# Override with --stale-minutes or NT_HEARTBEAT_COVERAGE_STALE_MINUTES.
DEFAULT_STALE_MINUTES = 5.0

STATUS_OK = "ok"
STATUS_MISSING_ROOT = "missing_root"
STATUS_ROLL_MISMATCH = "roll_mismatch"
STATUS_FROZEN = "frozen"
STATUS_SKIPPED_CLOSED = "skipped_closed"
# The resolved contract's only rows carry a last_tick_utc further in the future
# than CLOCK_SKEW_TOLERANCE. Pages like the other findings: liveness is unknown.
STATUS_CLOCK_SKEW = "clock_skew"
# An enabled root the guard cannot map to a traded instrument. Reported and
# paged, never omitted: its coverage cannot be proven either way.
STATUS_UNMAPPED = "unmapped"
FINDING_STATUSES = (
    STATUS_MISSING_ROOT, STATUS_ROLL_MISMATCH, STATUS_FROZEN, STATUS_CLOCK_SKEW, STATUS_UNMAPPED,
)
CLOCK_SKEW_TOLERANCE = timedelta(minutes=2)

ALERT_TYPE = "nt_heartbeat_coverage"
ALERT_SOURCE = "scripts/nt_heartbeat_coverage.py"
DEFAULT_STATE_FILE = Path.home() / ".local/state/ralph/nt_heartbeat_coverage_state.json"
STATE_RETENTION_DAYS = 7

REMEDIATION = (
    "Remedy: in NinjaTrader on nt-windows, disconnect and reconnect the IBKR "
    "connection; if the contracts stay frozen, restart NinjaTrader during a safe "
    "window. A roll_mismatch or missing_root means the heartbeat AddOn is not "
    "subscribed to the executor's contract - see docs/NT_ADDON_DEPLOY.md "
    "(Heartbeat exporter, #1977/#2154)."
)


class OperationalError(RuntimeError):
    """The guard could not evaluate coverage. Never treated as a pass."""


@dataclass(frozen=True)
class Heartbeat:
    instrument: str
    last_tick_utc: Optional[datetime]
    received_at: Optional[datetime] = None
    source: Optional[str] = None
    provider: Optional[str] = None


@dataclass(frozen=True)
class RootResult:
    root: str
    instrument_id: str
    resolved_contract: str
    status: str
    detail: str
    last_tick_utc: Optional[str] = None
    age_minutes: Optional[float] = None
    heartbeat_instrument: Optional[str] = None
    provider: Optional[str] = None


# --------------------------------------------------------------------------- #
# Pure helpers
# --------------------------------------------------------------------------- #

def _aware_utc(ts: Optional[datetime]) -> Optional[datetime]:
    if ts is None:
        return None
    if ts.tzinfo is None:
        return ts.replace(tzinfo=timezone.utc)
    return ts.astimezone(timezone.utc)


def effective_instrument(instrument_id: str, contract_size: Optional[float]) -> Optional[str]:
    """The instrument the executor actually sends to NT for one strategy row.

    Mirrors the executor's load path (executor.py, ``_load_strategies``): the
    winner's ID is canonicalized to its IBKR feed key, and a fractional
    ``contract_size`` on a mapped full-size root trades the micro instead
    (V4.0.4). The size uses the executor's exact ``float(contract_size or 1.0)``,
    so None AND 0 both mean one full-size contract. A fractional size that
    rounds to zero micros is skipped by the executor, so it returns None here;
    callers must report that row, never drop it (see ``resolve_coverage``).
    """
    canonical = canonical_ibkr_instrument_id(str(instrument_id or "").strip())
    if not canonical:
        return None
    size = float(contract_size or 1.0)
    if size < 1.0 and canonical in MINI_INSTRUMENT_MAP:
        if int(round(size * 10)) <= 0:
            return None
        return MINI_INSTRUMENT_MAP[canonical]
    return canonical


def resolve_coverage(
    rows: Iterable[tuple[str, Optional[float]]],
    now_utc: datetime,
    resolver: Optional[Callable[..., str]] = None,
) -> tuple[dict[str, tuple[str, str]], dict[str, str]]:
    """Return (targets, unmapped).

    targets:  root -> (effective instrument_id, canonical resolved NT contract).
    unmapped: root -> reason, for every enabled row the guard could not map to a
              traded instrument (blank instrument, or a fractional size the
              executor rounds to zero micros) whose root has no other mapped
              row. These are reported as the ``unmapped`` class, so no enabled
              root is ever dropped silently.

    Raises OperationalError when the production resolver yields a contract the
    canonicalizer cannot parse: an unknown contract is not a healthy one.
    """
    resolver = resolver or _instrument_for_nt
    targets: dict[str, tuple[str, str]] = {}
    unmapped: dict[str, str] = {}
    for instrument_id, contract_size in rows:
        effective = effective_instrument(instrument_id, contract_size)
        if not effective:
            raw_id = str(instrument_id or "").strip()
            root = normalize_root(canonical_ibkr_instrument_id(raw_id)) if raw_id else ""
            root = root or "<blank>"
            unmapped[root] = (
                f"enabled row instrument_id={raw_id or '<blank>'} contract_size={contract_size!r} "
                "maps to no traded instrument (the executor skips it)"
            )
            continue
        raw = resolver(effective, ref_date=now_utc)
        canonical = canonical_nt_contract(raw)
        if not canonical:
            raise OperationalError(
                f"resolver returned an unparseable contract {raw!r} for {effective!r}"
            )
        root = normalize_root(effective)
        previous = targets.get(root)
        if previous is not None and previous[1] != canonical:
            raise OperationalError(
                f"root {root} resolves to two contracts: {previous[1]} and {canonical}"
            )
        targets[root] = (effective, canonical)
    for root in list(unmapped):
        if root in targets:
            del unmapped[root]  # another enabled row covers this root
    return targets, unmapped


def resolve_targets(
    rows: Iterable[tuple[str, Optional[float]]],
    now_utc: datetime,
    resolver: Optional[Callable[..., str]] = None,
) -> dict[str, tuple[str, str]]:
    """Mapped roots only. ``run`` uses ``resolve_coverage`` so unmapped roots are reported."""
    return resolve_coverage(rows, now_utc, resolver)[0]


def market_open(instrument_id: str, at_utc: datetime) -> bool:
    """True when the root's market is open at ``at_utc``.

    Reuses ``cme_globex_open`` (weekends, the Friday close, and the 16:55-18:05
    ET maintenance buffer around the 21:00-22:00 UTC daily break), then narrows
    CBOT grains to their own two segments. A grain-calendar failure leaves the
    root evaluated rather than skipped, the same "err toward open" direction
    ``cme_globex_open`` takes for holidays.
    """
    et = _aware_utc(at_utc).astimezone(ET)
    if not cme_globex_open(et):
        return False
    if is_grain_instrument(instrument_id):
        try:
            return grain_session_close(instrument_id, et) is not None
        except Exception:  # noqa: BLE001 - calendar outage must not hide a root
            return True
    return True


def market_open_through_window(
    instrument_id: str, now_utc: datetime, stale_minutes: float,
    is_open: Callable[[str, datetime], bool] = market_open,
) -> bool:
    """Open now AND at the start of the staleness window.

    Right after a reopen a contract has had no chance to tick, so a stale row
    there is expected. Requiring the market to have been open ``stale_minutes``
    ago keeps the guard quiet through the reopen.
    """
    return is_open(instrument_id, now_utc) and is_open(
        instrument_id, now_utc - timedelta(minutes=stale_minutes)
    )


def classify(
    targets: Mapping[str, tuple[str, str]],
    heartbeats: Sequence[Heartbeat],
    now_utc: datetime,
    stale_minutes: float,
    is_open: Callable[[str, datetime], bool] = market_open,
    unmapped: Optional[Mapping[str, str]] = None,
) -> list[RootResult]:
    now_utc = _aware_utc(now_utc)
    by_root: dict[str, list[Heartbeat]] = {}
    for hb in heartbeats:
        by_root.setdefault(normalize_root(hb.instrument), []).append(hb)

    results: list[RootResult] = [
        RootResult(root, "", "", STATUS_UNMAPPED, reason)
        for root, reason in sorted((unmapped or {}).items())
    ]
    for root in sorted(targets):
        instrument_id, resolved = targets[root]
        if not market_open_through_window(instrument_id, now_utc, stale_minutes, is_open):
            results.append(RootResult(
                root, instrument_id, resolved, STATUS_SKIPPED_CLOSED,
                "market closed now or within the staleness window",
            ))
            continue
        rows = by_root.get(root, [])
        if not rows:
            results.append(RootResult(
                root, instrument_id, resolved, STATUS_MISSING_ROOT,
                f"no heartbeat row for root {root}",
            ))
            continue
        matching = [hb for hb in rows if canonical_nt_contract(hb.instrument) == resolved]
        if not matching:
            others = sorted({hb.instrument for hb in rows})
            results.append(RootResult(
                root, instrument_id, resolved, STATUS_ROLL_MISMATCH,
                f"no row for {resolved}; heartbeats only for {', '.join(others)}",
            ))
            continue
        # A last_tick_utc more than CLOCK_SKEW_TOLERANCE beyond now is not
        # evidence of a live feed (NT/Windows clock drift or a bad export), so
        # such rows never win the freshest-row selection. If they are the only
        # rows for the resolved contract, the root pages as clock_skew.
        horizon = now_utc + CLOCK_SKEW_TOLERANCE
        trusted = [
            hb for hb in matching
            if _aware_utc(hb.last_tick_utc) is None or _aware_utc(hb.last_tick_utc) <= horizon
        ]
        if not trusted:
            skewed = max(matching, key=lambda hb: _aware_utc(hb.last_tick_utc))
            ahead = (_aware_utc(skewed.last_tick_utc) - now_utc).total_seconds() / 60.0
            results.append(RootResult(
                root, instrument_id, resolved, STATUS_CLOCK_SKEW,
                f"{skewed.instrument} last tick is {ahead:.1f} min in the future "
                f"(> {CLOCK_SKEW_TOLERANCE.total_seconds() / 60:g} min tolerance); feed health unknown",
                last_tick_utc=_aware_utc(skewed.last_tick_utc).isoformat(),
                heartbeat_instrument=skewed.instrument, provider=skewed.provider,
            ))
            continue
        freshest = max(
            trusted,
            key=lambda hb: _aware_utc(hb.last_tick_utc) or datetime.min.replace(tzinfo=timezone.utc),
        )
        last_tick = _aware_utc(freshest.last_tick_utc)
        if last_tick is None:
            results.append(RootResult(
                root, instrument_id, resolved, STATUS_FROZEN,
                f"{freshest.instrument} has no last_tick_utc",
                heartbeat_instrument=freshest.instrument, provider=freshest.provider,
            ))
            continue
        # Within the skew tolerance a slightly-future tick counts as age 0.
        age_min = max(0.0, (now_utc - last_tick).total_seconds() / 60.0)
        status = STATUS_FROZEN if age_min > stale_minutes else STATUS_OK
        detail = (
            f"{freshest.instrument} last tick {age_min:.1f} min ago"
            + (f" (> {stale_minutes:g} min)" if status == STATUS_FROZEN else "")
        )
        results.append(RootResult(
            root, instrument_id, resolved, status, detail,
            last_tick_utc=last_tick.isoformat(), age_minutes=round(age_min, 1),
            heartbeat_instrument=freshest.instrument, provider=freshest.provider,
        ))
    return results


def findings_of(results: Sequence[RootResult]) -> list[RootResult]:
    return [r for r in results if r.status in FINDING_STATUSES]


def format_line(result: RootResult) -> str:
    return (
        f"COVERAGE: root={result.root} contract={result.resolved_contract} "
        f"status={result.status} detail={result.detail}"
    )


def format_alert(findings: Sequence[RootResult], new_keys: set[str], now_utc: datetime) -> str:
    lines = [
        "⚠️ <b>NT heartbeat coverage (#2156): "
        f"{len(findings)} root(s) not ticking</b>",
    ]
    for r in findings:
        marker = " (new)" if _dedup_key(r) in new_keys else ""
        lines.append(f"• <b>{r.root}</b> {r.resolved_contract}: {r.status}{marker} - {_html(r.detail)}")
    lines.append("The stale-tick gate will block entries on these roots.")
    lines.append(_html(REMEDIATION))
    lines.append(f"Time: {_aware_utc(now_utc).strftime('%Y-%m-%dT%H:%M:%SZ')}")
    return "\n".join(lines)


def _html(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


# --------------------------------------------------------------------------- #
# Dedup: one page per (root, class) per UTC day
# --------------------------------------------------------------------------- #

def _dedup_key(result: RootResult) -> str:
    return f"{result.root}:{result.status}"


def load_state(path: Path) -> dict[str, list[str]]:
    """Read the dedup state. An unreadable file pages again rather than hides."""
    try:
        raw = json.loads(path.read_text())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        print(f"WARN: dedup state {path} unreadable ({type(exc).__name__}); paging as new", file=sys.stderr)
        return {}
    if not isinstance(raw, dict):
        return {}
    return {str(k): [str(x) for x in v] for k, v in raw.items() if isinstance(v, list)}


def save_state(path: Path, state: Mapping[str, list[str]], now_utc: datetime) -> None:
    cutoff = (_aware_utc(now_utc) - timedelta(days=STATE_RETENTION_DAYS)).date().isoformat()
    kept = {day: sorted(set(keys)) for day, keys in state.items() if day >= cutoff}
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(kept, indent=2, sort_keys=True))
    os.replace(tmp, path)


def new_finding_keys(findings: Sequence[RootResult], state: Mapping[str, list[str]], now_utc: datetime) -> set[str]:
    day = _aware_utc(now_utc).date().isoformat()
    seen = set(state.get(day, []))
    return {_dedup_key(r) for r in findings} - seen


# --------------------------------------------------------------------------- #
# Database (read-only)
# --------------------------------------------------------------------------- #

_TARGETS_SQL = """
    SELECT DISTINCT w.instrument_id, ls.contract_size
    FROM live_strategies ls
    JOIN winners w ON w.id = ls.winner_id
    JOIN sim_accounts sa ON sa.id = ls.sim_account_id
    WHERE ls.is_enabled = TRUE AND sa.is_active = TRUE
"""

_HEARTBEATS_SQL = """
    SELECT instrument, last_tick_utc, received_at, source, provider
    FROM nt_latest_tick_heartbeats
"""


def load_db_state() -> tuple[list[tuple[str, Optional[float]]], list[Heartbeat]]:
    """Read enabled strategy instruments and the latest heartbeat per instrument."""
    from sqlalchemy import text

    from src.database.connection import apply_hot_path_timeouts, get_db

    with get_db() as db:
        db.execute(text("SET TRANSACTION READ ONLY"))
        apply_hot_path_timeouts(db, statement_timeout="15s", lock_timeout="2s")
        target_rows = db.execute(text(_TARGETS_SQL)).fetchall()
        hb_rows = db.execute(text(_HEARTBEATS_SQL)).fetchall()
    targets = [
        # Blank instrument rows are kept so resolve_coverage reports them.
        (str(row.instrument_id or ""), None if row.contract_size is None else float(row.contract_size))
        for row in target_rows
    ]
    heartbeats = [
        Heartbeat(
            instrument=str(row.instrument),
            last_tick_utc=row.last_tick_utc,
            received_at=row.received_at,
            source=row.source,
            provider=row.provider,
        )
        for row in hb_rows
    ]
    return targets, heartbeats


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def _parse_now(raw: Optional[str]) -> datetime:
    if not raw:
        return datetime.now(timezone.utc)
    return _aware_utc(datetime.fromisoformat(raw.replace("Z", "+00:00")))


def _send_alert(message: str, findings: Sequence[RootResult]) -> bool:
    from notify import notify

    # The only DB write this guard makes is the alert_fires audit row that the
    # notify() chokepoint appends, which #1310 requires of every alerting
    # script. The checker's own reads run in a READ ONLY transaction.
    return notify(
        ALERT_TYPE,
        "fleet",
        "WARNING",
        message,
        source=ALERT_SOURCE,
        payload={"findings": [asdict(r) for r in findings]},
    )


def run(
    *,
    now_utc: datetime,
    stale_minutes: float,
    state_file: Path,
    dry_run: bool,
    as_json: bool,
    loader: Optional[Callable[[], tuple[list, list]]] = None,
    sender: Optional[Callable[[str, Sequence[RootResult]], bool]] = None,
    is_open: Callable[[str, datetime], bool] = market_open,
    out=None,
) -> int:
    out = out or sys.stdout
    loader = loader or load_db_state
    sender = sender or _send_alert
    try:
        target_rows, heartbeats = loader()
        targets, unmapped = resolve_coverage(target_rows, now_utc)
    except Exception as exc:  # noqa: BLE001 - every failure here is operational
        print(f"ERROR: coverage could not be evaluated: {type(exc).__name__}: {exc}", file=out)
        print("SUMMARY: status=error evaluated=0 findings=unknown", file=out)
        return 2
    if not targets and not unmapped:
        # Zero enabled roots is a real state only if nothing is enabled; a
        # broken join would look identical, so say it loudly rather than pass.
        print("ERROR: no enabled live_strategies roots found - nothing to evaluate", file=out)
        print("SUMMARY: status=error evaluated=0 findings=unknown", file=out)
        return 2

    try:
        results = classify(targets, heartbeats, now_utc, stale_minutes, is_open, unmapped)
    except Exception as exc:  # noqa: BLE001 - a classification crash is not a finding
        print(f"ERROR: classification failed: {type(exc).__name__}: {exc}", file=out)
        print("SUMMARY: status=error evaluated=0 findings=unknown", file=out)
        return 2
    findings = findings_of(results)
    for r in results:
        print(format_line(r), file=out)

    paged = False
    new_keys: set[str] = set()
    if findings:
        state = load_state(state_file)
        new_keys = new_finding_keys(findings, state, now_utc)
        message = format_alert(findings, new_keys, now_utc)
        if dry_run:
            print("DRY-RUN: would page (WARNING)" if new_keys else "DRY-RUN: deduped, no page", file=out)
            print(message, file=out)
        elif new_keys:
            paged = bool(sender(message, findings))
            if paged:
                day = _aware_utc(now_utc).date().isoformat()
                state.setdefault(day, [])
                state[day] = sorted(set(state[day]) | {_dedup_key(r) for r in findings})
                try:
                    save_state(state_file, state, now_utc)
                except OSError as exc:
                    print(f"WARN: dedup state {state_file} not written ({exc}); next run may re-page", file=out)
            else:
                print("ERROR: notify did not deliver the coverage page; will retry next run", file=out)

    counts = {s: sum(1 for r in results if r.status == s) for s in (STATUS_OK, STATUS_SKIPPED_CLOSED, *FINDING_STATUSES)}
    print(
        "SUMMARY: "
        f"status={'findings' if findings else 'ok'} roots={len(results)} "
        + " ".join(f"{k}={v}" for k, v in counts.items())
        + f" stale_minutes={stale_minutes:g} paged={str(paged).lower()} new={len(new_keys)}"
        + f" now={_aware_utc(now_utc).strftime('%Y-%m-%dT%H:%M:%SZ')}",
        file=out,
    )
    if as_json:
        print(json.dumps({"results": [asdict(r) for r in results], "paged": paged}, default=str), file=out)
    return 1 if findings else 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--stale-minutes", type=float,
        default=float(os.environ.get("NT_HEARTBEAT_COVERAGE_STALE_MINUTES", DEFAULT_STALE_MINUTES)),
        help=f"last_tick_utc older than this is frozen (default {DEFAULT_STALE_MINUTES:g})",
    )
    parser.add_argument(
        "--state-file", type=Path,
        default=Path(os.environ.get("NT_HEARTBEAT_COVERAGE_STATE_FILE", str(DEFAULT_STATE_FILE))),
        help="dedup state (one page per root+class per UTC day)",
    )
    parser.add_argument("--now", help="evaluate as of this ISO-8601 UTC instant (replay/testing)")
    parser.add_argument("--dry-run", action="store_true", help="print the would-be page; no notify, no state write")
    parser.add_argument("--json", action="store_true", help="also print a JSON results line")
    args = parser.parse_args(argv)
    if not math.isfinite(args.stale_minutes) or args.stale_minutes <= 0:
        print(f"ERROR: --stale-minutes must be finite and > 0 (got {args.stale_minutes!r})")
        print("SUMMARY: status=error evaluated=0 findings=unknown")
        return 2
    return run(
        now_utc=_parse_now(args.now),
        stale_minutes=args.stale_minutes,
        state_file=args.state_file,
        dry_run=args.dry_run,
        as_json=args.json,
    )


def safe_main(argv: Optional[Sequence[str]] = None) -> int:
    """Any unexpected exception is an operational failure (exit 2), never exit 1.

    Python's default for an uncaught exception is exit 1, which the wrapper
    would otherwise read as "findings already paged" and stay silent.
    """
    try:
        return main(argv)
    except SystemExit as exc:
        # argparse usage errors exit 2; keep any non-zero code but never 1.
        code = exc.code if isinstance(exc.code, int) else 2
        return 2 if code == 1 else code
    except Exception as exc:  # noqa: BLE001 - every escape is operational
        print(f"ERROR: unhandled {type(exc).__name__}: {exc}")
        print("SUMMARY: status=error evaluated=0 findings=unknown")
        return 2


if __name__ == "__main__":
    sys.exit(safe_main())
