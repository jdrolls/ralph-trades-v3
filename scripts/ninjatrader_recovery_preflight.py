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
import os
import re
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
ADDON_CHECK = Path("/home/ralph/live/ralph-trades-v3/scripts/nt_addon_loaded_check.sh")
HEARTBEAT_MAX_AGE_SECONDS = 10.0
_EXACT_CONTRACT = re.compile(r"^[A-Z0-9][A-Z0-9._-]{0,19} [0-9]{2}-[0-9]{2}$")


@dataclass(frozen=True)
class Blocker:
    code: str
    state: str
    detail: str

    def as_dict(self) -> dict[str, str]:
        return {"code": self.code, "state": self.state, "detail": self.detail}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _safe_detail(value: Any) -> str:
    text = str(value).replace("\r", " ").replace("\n", " ")
    return text[:240]


def _addon_probe() -> dict[str, Any]:
    """Run the fixed deployed read-only probe and parse only its JSON object."""
    try:
        completed = subprocess.run(
            ["bash", str(ADDON_CHECK), "--json"],
            cwd="/home/ralph/live/ralph-trades-v3",
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {"_error": _safe_detail(exc)}
    try:
        payload = json.loads(completed.stdout.strip())
    except (TypeError, ValueError):
        return {"_error": "Windows AddOn probe returned invalid JSON"}
    if type(payload) is not dict:
        return {"_error": "Windows AddOn probe returned a non-object"}
    return payload


def _heartbeat_evidence(connection: Any, *, now: datetime) -> tuple[dict[str, Any], ...]:
    """Read exact contract rows; caller owns and closes the connection."""
    cursor = connection.cursor()
    try:
        cursor.execute(
            """
            SELECT instrument, last_tick_utc, received_at, provider
            FROM nt_tick_heartbeats
            WHERE received_at >= NOW() - INTERVAL '30 seconds'
            ORDER BY received_at DESC
            """
        )
        rows = cursor.fetchall()
    finally:
        cursor.close()
    evidence: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, (tuple, list)) or len(row) != 4:
            evidence.append({"state": "unknown", "detail": "malformed heartbeat row"})
            continue
        instrument, tick_at, received_at, provider = row
        if (type(instrument) is not str or _EXACT_CONTRACT.fullmatch(instrument) is None
                or type(provider) is not str or not provider.strip()
                or type(tick_at) is not datetime or tick_at.tzinfo is None
                or type(received_at) is not datetime or received_at.tzinfo is None):
            evidence.append({"state": "unknown", "detail": "heartbeat lacks exact contract fields"})
            continue
        age = (now - tick_at).total_seconds()
        received_age = (now - received_at).total_seconds()
        state = "fresh" if 0 <= age <= HEARTBEAT_MAX_AGE_SECONDS and 0 <= received_age <= HEARTBEAT_MAX_AGE_SECONDS else "stale"
        evidence.append({"instrument": instrument, "provider": provider, "state": state,
                         "tick_age_seconds": round(age, 3), "received_age_seconds": round(received_age, 3)})
    return tuple(evidence)


def run_preflight(*, addon: dict[str, Any], broker_reader: Any,
                  heartbeat_rows: tuple[dict[str, Any], ...]) -> dict[str, Any]:
    blockers: list[Blocker] = []
    assertions: dict[str, str] = {}
    if "_error" in addon:
        assertions["addon_loaded"] = "unknown"
        assertions["process_loaded"] = "unknown"
        blockers.append(Blocker("windows_probe_unavailable", "unknown", _safe_detail(addon["_error"])))
    else:
        raw_assertions = addon.get("assertions")
        if type(raw_assertions) is not dict:
            assertions["addon_loaded"] = "unknown"
            assertions["process_loaded"] = "unknown"
            blockers.append(Blocker("windows_probe_malformed", "unknown", "probe assertions missing"))
        else:
            for name in ("assembly_compiled", "process_loaded"):
                value = raw_assertions.get(name)
                assertions[name] = value if value in {"pass", "fail"} else "unknown"
                if assertions[name] != "pass":
                    blockers.append(Blocker(f"windows_{name}", "unknown" if assertions[name] == "unknown" else "blocked", f"{name} is {assertions[name]}"))
            assertions["addon_loaded"] = assertions["assembly_compiled"]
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
        blockers.append(Blocker("broker_read_degraded", "unknown", _safe_detail(exc)))
    except Exception as exc:
        assertions["broker_state"] = "unknown"
        blockers.append(Blocker("broker_read_degraded", "unknown", _safe_detail(exc)))
    else:
        assertions["broker_state"] = "flat_and_orders_clear" if broker.all_accounts_flat and broker.working_orders_clear else "open_or_working"
        if assertions["broker_state"] != "flat_and_orders_clear":
            blockers.append(Blocker("broker_not_flat", "blocked", "global positions or working orders remain"))

    if not heartbeat_rows:
        assertions["exact_feed_heartbeat"] = "unknown"
        blockers.append(Blocker("heartbeat_missing", "unknown", "no exact-contract heartbeat rows"))
    elif all(row.get("state") == "fresh" for row in heartbeat_rows):
        assertions["exact_feed_heartbeat"] = "pass"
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
    connection = None
    try:
        import psycopg2  # type: ignore
        connection = psycopg2.connect(
            host="127.0.0.1", port=5432,
            dbname=os.environ.get("POSTGRES_DB", "ralph"),
            user=os.environ.get("POSTGRES_USER", "ralph"),
            password=os.environ.get("POSTGRES_PASSWORD"),
            connect_timeout=5,
        )
        heartbeat = _heartbeat_evidence(connection, now=_now())
    except Exception as exc:
        heartbeat = ({"state": "unknown", "detail": _safe_detail(exc)},)
    finally:
        if connection is not None:
            connection.close()
    try:
        engine_root = "/home/ralph/live/ralph-trades-v3/engine"
        if engine_root not in sys.path:
            sys.path.insert(0, engine_root)
        from src.crosstrade.auth import CrossTradeAuth
        from src.crosstrade.client import CrossTradeClient
        client = CrossTradeClient(CrossTradeAuth())
        raw_assertions = addon.get("assertions", {})
        raw_reasons = addon.get("reasons", [])
        process_absent = (raw_assertions.get("process_loaded") == "fail"
                          and any("no NinjaTrader process" in str(reason) for reason in raw_reasons))
        process_probe = (lambda: False) if process_absent else None
        reader = CrossTradeGlobalEvidenceReader(client, process_probe=process_probe)
    except Exception as exc:
        error_detail = _safe_detail(exc)
        class UnavailableReader:
            def read(self):
                raise CrossTradeEvidenceError(error_detail)
        reader = UnavailableReader()
    result = run_preflight(addon=addon, broker_reader=reader, heartbeat_rows=heartbeat)
    print(json.dumps(result, sort_keys=True, separators=(",", ":")))
    return 0 if result["verdict"] == "pass" else 1


if __name__ == "__main__":
    raise SystemExit(main())
