#!/usr/bin/env python3
"""Read-only production preflight for the attended NinjaTrader recovery path.

The command has no action or path dispatch.  It combines the deployed,
read-only Windows AddOn/process probe, strict global CrossTrade state, and the
PostgreSQL exact-contract tick heartbeat.  Missing or malformed sources remain
``unknown`` blockers; no boolean is inferred from an empty or failed read.
"""
from __future__ import annotations

import argparse
import json
import math
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from crosstrade_global_evidence import (
    CrossTradeEvidenceError,
    CrossTradeGlobalEvidenceReader,
    NinjaTraderProcessAbsent,
)

NT_HOST = "nt-windows"
RALPH_LIVE = "ralph-live"
ADDON_CHECK = Path(__file__).resolve().with_name("nt_addon_loaded_check.sh")
# The exporter schedules every ~15 seconds; two cadence intervals (30s) allow
# one delayed POST while keeping preflight evidence bounded.
HEARTBEAT_RECEIVED_WINDOW_SECONDS = 30.0
HEARTBEAT_SOURCE = "nt_marketdata"
HEARTBEAT_PROVIDER = "IBKR"


@dataclass(frozen=True)
class Blocker:
    code: str
    state: str
    detail: str

    def as_dict(self) -> dict[str, str]:
        return {"code": self.code, "state": self.state, "detail": self.detail}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _contract_session_state(contract: str, now: datetime) -> tuple[str, str]:
    """Return exact known session state for products with an approved schedule.

    ZS follows CME's published soybean schedule: Sun-Fri 19:00-07:45 CT and
    Mon-Fri 08:30-13:20 CT. Other products remain unknown here; a global
    maintenance envelope cannot prove their product session state.
    """
    if not contract.startswith("ZS "):
        return "unknown", ""
    try:
        from datetime import time
        from zoneinfo import ZoneInfo
        local = now.astimezone(ZoneInfo("America/Chicago"))
    except (TypeError, ValueError, ModuleNotFoundError):
        return "unknown", ""
    weekday, wall = local.weekday(), local.time()
    overnight = (weekday == 6 and wall >= time(19)) or (0 <= weekday <= 4 and wall < time(7, 45))
    day = weekday <= 4 and time(8, 30) <= wall < time(13, 20)
    if overnight or day:
        return "open", "cme_zs_schedule_v1"
    return "closed", "cme_zs_schedule_v1"


def _addon_probe() -> dict[str, Any]:
    """Run the fixed deployed read-only probe and parse only its JSON object."""
    try:
        completed = subprocess.run(
            ["bash", str(ADDON_CHECK), "--json"],
            cwd=str(ADDON_CHECK.parent.parent),
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {"_error": "Windows AddOn probe unavailable"}
    try:
        payload = json.loads(completed.stdout.strip())
    except (TypeError, ValueError):
        return {"_error": "Windows AddOn probe returned invalid JSON"}
    if type(payload) is not dict:
        return {"_error": "Windows AddOn probe returned a non-object"}
    return payload


def _heartbeat_evidence(connection: Any, *, now: datetime, expected_contracts: tuple[str, ...],
                        max_age_seconds: float) -> tuple[dict[str, Any], ...]:
    """Read exact contract rows; caller owns and closes the connection."""
    if (type(now) is not datetime or now.tzinfo is None
            or not isinstance(max_age_seconds, (int, float))
            or isinstance(max_age_seconds, bool) or not math.isfinite(max_age_seconds)
            or max_age_seconds <= 0):
        raise ValueError("valid heartbeat clock and positive finite freshness bound required")
    sql = """
            SELECT instrument, last_tick_utc, received_at, provider, source
            FROM nt_tick_heartbeats
            WHERE received_at >= NOW() - INTERVAL '30 seconds'
            ORDER BY received_at DESC
            """
    if callable(getattr(connection, "execute", None)):
        from sqlalchemy import text
        rows = connection.execute(text(sql)).fetchall()
    else:
        cursor = connection.cursor()
        try:
            cursor.execute(sql)
            rows = cursor.fetchall()
        finally:
            cursor.close()
    by_contract: dict[str, dict[str, Any]] = {}
    evidence: list[dict[str, Any]] = []
    for row in rows:
        # SQLAlchemy Row is neither tuple nor list. Both supported drivers
        # expose the same five-column iteration contract.
        try:
            instrument, tick_at, received_at, provider, source = row
        except (TypeError, ValueError):
            continue
        try:
            from src.live.stale_tick_detector import canonical_nt_contract
            contract = canonical_nt_contract(instrument)
        except Exception:
            contract = ""
        if (not contract or type(provider) is not str or provider != HEARTBEAT_PROVIDER
                or type(source) is not str or source != HEARTBEAT_SOURCE
                or type(tick_at) is not datetime or tick_at.tzinfo is None
                or type(received_at) is not datetime or received_at.tzinfo is None):
            continue
        age = (now - tick_at).total_seconds()
        received_age = (now - received_at).total_seconds()
        if contract not in expected_contracts or contract in by_contract:
            continue
        state = "fresh" if 0 <= age <= max_age_seconds and 0 <= received_age <= HEARTBEAT_RECEIVED_WINDOW_SECONDS else "stale"
        by_contract[contract] = {"instrument": instrument, "contract": contract, "provider": provider, "source": HEARTBEAT_SOURCE, "state": state,
                         "tick_age_seconds": round(age, 3), "received_age_seconds": round(received_age, 3)}
    for contract in expected_contracts:
        item = by_contract.get(contract, {"contract": contract, "state": "missing"})
        if item["state"] in {"missing", "stale"}:
            session, schedule = _contract_session_state(contract, now)
            if session != "unknown":
                item = dict(item, session_state=session, session_source=schedule)
                if session == "closed":
                    item["state"] = "deferred"
        evidence.append(item)
    return tuple(evidence)


def run_preflight(*, addon: dict[str, Any], broker_reader: Any,
                  heartbeat_rows: tuple[dict[str, Any], ...]) -> dict[str, Any]:
    blockers: list[Blocker] = []
    assertions: dict[str, str] = {}
    if "_error" in addon:
        assertions["addon_loaded"] = "unknown"
        assertions["process_loaded"] = "unknown"
        blockers.append(Blocker("windows_probe_unavailable", "unknown", "read-only Windows probe unavailable"))
    else:
        raw_assertions = addon.get("assertions")
        if type(raw_assertions) is not dict:
            assertions["addon_loaded"] = "unknown"
            assertions["process_loaded"] = "unknown"
            blockers.append(Blocker("windows_probe_malformed", "unknown", "probe assertions missing"))
        else:
            for name in ("source_current", "assembly_compiled", "process_loaded"):
                value = raw_assertions.get(name)
                assertions[name] = value if value in {"pass", "fail"} else "unknown"
                if assertions[name] != "pass":
                    blockers.append(Blocker(f"windows_{name}", "unknown" if assertions[name] == "unknown" else "blocked", f"{name} is {assertions[name]}"))
            assertions["addon_loaded"] = "pass" if all(assertions[name] == "pass" for name in ("source_current", "assembly_compiled", "process_loaded")) else "unknown"
            # The existing deployed probe cannot prove Control Center/UI or
            # account/copier status. Preserve those as explicit unknowns.
            for name in ("control_center_visible", "account_connected", "copier_ready"):
                assertions[name] = "unknown"
                blockers.append(Blocker(f"{name}_unproven", "unknown", "no read-only installed probe contract"))

    try:
        broker = broker_reader.read()
    except NinjaTraderProcessAbsent:
        assertions["broker_state"] = "unknown"
        blockers.append(Blocker("ninjatrader_process_absent", "unknown", "NT process probe reported no process"))
    except CrossTradeEvidenceError as exc:
        assertions["broker_state"] = "unknown"
        blockers.append(Blocker("broker_read_degraded", "unknown", "CrossTrade global read unavailable"))
    except Exception as exc:
        assertions["broker_state"] = "unknown"
        blockers.append(Blocker("broker_read_degraded", "unknown", "CrossTrade global read unavailable"))
    else:
        assertions["broker_state"] = "flat_and_orders_clear" if broker.all_accounts_flat and broker.working_orders_clear else "open_or_working"
        if assertions["broker_state"] != "flat_and_orders_clear":
            blockers.append(Blocker("broker_not_flat", "blocked", "global positions or working orders remain"))

    if not heartbeat_rows:
        assertions["exact_feed_heartbeat"] = "unknown"
        blockers.append(Blocker("heartbeat_missing", "unknown", "no exact-contract heartbeat rows"))
    elif all(row.get("state") == "fresh" for row in heartbeat_rows):
        assertions["exact_feed_heartbeat"] = "pass"
    elif all(row.get("state") in {"fresh", "deferred"} for row in heartbeat_rows):
        assertions["exact_feed_heartbeat"] = "deferred"
        blockers.append(Blocker("heartbeat_deferred", "unknown", "exact product session is closed; feed freshness remains unproven"))
    else:
        assertions["exact_feed_heartbeat"] = "unknown"
        blockers.append(Blocker("heartbeat_unproven", "unknown", "one or more heartbeat rows are stale or malformed"))
    return {"host": RALPH_LIVE, "nt_host": NT_HOST,
            "verdict": "pass" if not blockers else "blocked",
            "assertions": assertions, "heartbeat": list(heartbeat_rows),
            "blockers": [item.as_dict() for item in blockers]}


def main() -> int:
    parser = argparse.ArgumentParser(description="Read-only NinjaTrader recovery preflight")
    parser.add_argument("--json", action="store_true", help="emit JSON (default and only output mode)")
    args = parser.parse_args()
    if not args.json:
        parser.error("--json is required")
    addon = _addon_probe()
    engine_root = str(Path(__file__).resolve().parents[1] / "engine")
    if engine_root not in sys.path:
        sys.path.insert(0, engine_root)
    try:
        from sqlalchemy import text
        from src.config import get_settings
        from src.crosstrade.trading import _get_front_month_mmyy
        from src.database.connection import get_db
        from src.live.stale_tick_detector import canonical_nt_contract
        settings = get_settings()
        with get_db() as db:
            seat_rows = db.execute(text("""
                SELECT DISTINCT i.symbol
                FROM live_strategies ls
                JOIN winners w ON w.id = ls.winner_id
                JOIN sim_accounts sa ON sa.id = ls.sim_account_id
                JOIN instruments i ON i.id = w.instrument_id
                WHERE ls.is_enabled = TRUE AND sa.is_active = TRUE
                  AND (ls.role <> 'live' OR ls.execution_status IN ('execution_verified', 'grandfathered'))
            """)).fetchall()
            expected = tuple(sorted({canonical_nt_contract(f"{row[0]} {_get_front_month_mmyy(row[0])}")
                                     for row in seat_rows if isinstance(row[0], str)} - {""}))
            heartbeat = _heartbeat_evidence(
                db, now=_now(), expected_contracts=expected,
                max_age_seconds=float(settings.ralph_canonical_feed_nt_tick_max_age_seconds),
            )
    except Exception:
        heartbeat = ({"state": "unknown", "detail": "PostgreSQL heartbeat read unavailable"},)
    try:
        from src.crosstrade.auth import CrossTradeAuth
        from src.crosstrade.client import CrossTradeClient
        client = CrossTradeClient(CrossTradeAuth())
        raw_assertions = addon.get("assertions", {})
        raw_reasons = addon.get("reasons", [])
        process_absent = (raw_assertions.get("process_loaded") == "fail"
                          and any("no NinjaTrader process" in str(reason) for reason in raw_reasons))
        reader = CrossTradeGlobalEvidenceReader(client, process_probe=(lambda: False) if process_absent else None)
    except Exception:
        class UnavailableReader:
            def read(self):
                raise CrossTradeEvidenceError("CrossTrade client unavailable")
        reader = UnavailableReader()
    result = run_preflight(addon=addon, broker_reader=reader, heartbeat_rows=heartbeat)
    print(json.dumps(result, sort_keys=True, separators=(",", ":")))
    return 0 if result["verdict"] == "pass" else 1


if __name__ == "__main__":
    raise SystemExit(main())
