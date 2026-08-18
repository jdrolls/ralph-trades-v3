#!/usr/bin/env python3
"""Fail-closed Apex Copier tab coverage reconciler (#1380).

The pure parser and evaluator are intentionally independent of SSH and Postgres so
that an unreadable NinjaTrader workspace can never look like a clean evaluation.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import xml.etree.ElementTree as ElementTree
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Mapping, Optional, Sequence


_REPO_ROOT = Path(__file__).resolve().parents[1]
_ENGINE_DIR = _REPO_ROOT / "engine"
if str(_ENGINE_DIR) not in sys.path:
    sys.path.insert(0, str(_ENGINE_DIR))

from src.live.stale_tick_detector import canonical_nt_contract


_ACCOUNT_ELEMENT = re.compile(r"^Account\d+$")
_TRUE = "true"


@dataclass(frozen=True)
class CopierFollower:
    account: str
    on: bool


@dataclass(frozen=True)
class CopierTab:
    master: str
    instrument: str
    followers: tuple[CopierFollower, ...]


@dataclass(frozen=True)
class Seat:
    live_strategy_id: str
    master: str
    instrument_id: str
    pfa_id: str
    follower: str
    firm: str
    status: str
    eval_start_date: Optional[object]

    @property
    def instrument_root(self) -> str:
        return symbol_root_from_instrument_id(self.instrument_id)


@dataclass(frozen=True)
class FirmInstrumentPolicy:
    firm: str
    symbol: str
    state: str


@dataclass(frozen=True)
class Finding:
    code: str
    detail: str
    severity: str


@dataclass(frozen=True)
class Evaluation:
    critical: tuple[Finding, ...]
    warning: tuple[Finding, ...]
    seats: int
    tabs: int


def normalize_account(name: str) -> str:
    """Normalize the deliberate NT spelling divergence (e.g. Apex3 vs Apex-3)."""
    return re.sub(r"[-_]", "", name.strip().lower())


def symbol_root_from_instrument_id(value: str) -> str:
    """Return the root before the first DB instrument-id dot."""
    return value.strip().split(".", 1)[0].upper()


def symbol_root_from_copier_instrument(value: str) -> str:
    """Return the first whitespace-delimited token from an NT contract string."""
    parts = value.split()
    return parts[0].upper() if parts else ""


def _is_on(value: Optional[str]) -> bool:
    return isinstance(value, str) and value.strip().lower() == _TRUE


def parse_copier_tabs(xml_text: str) -> list[CopierTab]:
    """Parse copier roots, rejecting malformed or empty workspaces loudly."""
    if not xml_text or not xml_text.strip():
        raise ValueError("copier XML is empty")
    try:
        root = ElementTree.fromstring(xml_text)
    except ElementTree.ParseError as exc:
        raise ValueError(f"copier XML is unparseable: {exc}") from exc

    tabs: list[CopierTab] = []
    for node in root.iter("ApexCopierRootNode"):
        controls = node.find("Controls")
        if controls is None:
            raise ValueError("ApexCopierRootNode missing Controls")
        master = (controls.findtext("account") or "").strip()
        instrument = (controls.findtext("instrument") or "").strip()
        if not master or not instrument or not symbol_root_from_copier_instrument(instrument):
            raise ValueError("ApexCopierRootNode has blank master or instrument")
        followers: list[CopierFollower] = []
        for account_node in node:
            if not _ACCOUNT_ELEMENT.fullmatch(account_node.tag):
                continue
            account = (account_node.findtext("account") or "").strip()
            if not account:
                raise ValueError(f"{account_node.tag} has blank follower account")
            followers.append(CopierFollower(account=account, on=_is_on(account_node.findtext("onoff"))))
        tabs.append(CopierTab(master=master, instrument=instrument, followers=tuple(followers)))
    if not tabs:
        raise ValueError("copier XML contains zero ApexCopierRootNode elements")
    return tabs


def _matching_tabs(seat: Seat, tabs: Sequence[CopierTab]) -> list[CopierTab]:
    master = normalize_account(seat.master)
    root = seat.instrument_root
    return [
        tab for tab in tabs
        if normalize_account(tab.master) == master
        and symbol_root_from_copier_instrument(tab.instrument) == root
    ]


def _same_contract(left: str, right: str) -> bool:
    left_canonical = canonical_nt_contract(left)
    right_canonical = canonical_nt_contract(right)
    return bool(left_canonical) and left_canonical == right_canonical


def evaluate(
    seats: Sequence[Seat],
    tabs: Sequence[CopierTab],
    policy: Sequence[FirmInstrumentPolicy],
    master_recent_instruments: Mapping[str, str],
) -> Evaluation:
    """Evaluate all coverage checks without I/O or wall-clock access."""
    if not tabs:
        raise ValueError("cannot evaluate zero copier tabs")

    critical: list[Finding] = []
    warning: list[Finding] = []
    disallowed = {
        (item.firm.strip().lower(), item.symbol.strip().upper())
        for item in policy
        if item.state.strip().lower() == "disallowed"
    }
    recent_by_master = {
        normalize_account(master): instrument
        for master, instrument in master_recent_instruments.items()
        if isinstance(master, str) and isinstance(instrument, str) and instrument.strip()
    }
    covered: set[tuple[str, str]] = set()

    for seat in seats:
        root = seat.instrument_root
        matches = _matching_tabs(seat, tabs)
        seat_detail = (
            f"pfa_id={seat.pfa_id} follower={seat.follower} firm={seat.firm} "
            f"master={seat.master} instrument={root}"
        )
        if not matches:
            critical.append(Finding("no_copier_tab", seat_detail, "CRITICAL"))
        else:
            covered.add((normalize_account(seat.master), root))
            follower_on = any(
                follower.account == seat.follower and follower.on
                for tab in matches for follower in tab.followers
            )
            if not follower_on:
                critical.append(Finding("follower_off", seat_detail, "CRITICAL"))

            recent = recent_by_master.get(normalize_account(seat.master))
            if recent and any(not _same_contract(tab.instrument, recent) for tab in matches):
                # One master/root pair is expected to have one tab. If a malformed
                # duplicate exists, do not claim drift when any matching tab agrees.
                if not any(_same_contract(tab.instrument, recent) for tab in matches):
                    warning.append(Finding(
                        "contract_month_drift",
                        f"{seat_detail} copier_instrument={matches[0].instrument} recent_instrument={recent}",
                        "WARNING",
                    ))

        if (seat.firm.strip().lower(), root) in disallowed:
            critical.append(Finding("firm_disallowed", seat_detail, "CRITICAL"))
        if seat.status.strip().lower() == "eval" and seat.eval_start_date is None:
            warning.append(Finding("missing_eval_start_date", seat_detail, "WARNING"))

    for tab in tabs:
        if not any(follower.on for follower in tab.followers):
            continue
        key = (normalize_account(tab.master), symbol_root_from_copier_instrument(tab.instrument))
        if key not in covered:
            armed = ",".join(follower.account for follower in tab.followers if follower.on)
            warning.append(Finding(
                "orphan_armed_tab",
                f"master={tab.master} instrument={tab.instrument} followers={armed}",
                "WARNING",
            ))

    return Evaluation(tuple(critical), tuple(warning), len(seats), len(tabs))


def _row_value(row: object, name: str) -> object:
    mapping = getattr(row, "_mapping", None)
    if mapping is None or name not in mapping:
        raise RuntimeError(f"copier coverage query returned malformed row: missing {name}")
    return mapping[name]


def _required_text(row: object, name: str) -> str:
    value = _row_value(row, name)
    if not isinstance(value, str) or not value.strip():
        raise RuntimeError(f"copier coverage query returned blank {name}")
    return value.strip()


def load_db_state() -> tuple[list[Seat], list[FirmInstrumentPolicy], dict[str, str]]:
    """Read only the bounded reconciliation facts through the engine DB mechanism."""
    from sqlalchemy import text
    from src.database.connection import get_db

    seats_sql = text("""
        SELECT ls.id AS ls_id, sa.name AS master, w.instrument_id,
               pfa.id AS pfa_id, pfa.account_name AS follower, pfa.firm,
               pfa.status, pfa.eval_start_date
        FROM live_strategies ls
        JOIN sim_accounts sa ON sa.id = ls.sim_account_id
        JOIN winners w ON w.id = ls.winner_id
        JOIN prop_farm_accounts pfa ON pfa.sim_account_id = sa.id
        WHERE ls.is_enabled
          AND pfa.status IN ('eval', 'eval_passed', 'pa_active', 'funded')
        ORDER BY sa.name
    """)
    policy_sql = text("""
        SELECT firm, symbol, state
        FROM firm_instrument_policy
        WHERE state = 'disallowed'
    """)
    recent_sql = text("""
        SELECT DISTINCT ON (account) account, instrument
        FROM nt_executions
        WHERE nt_time >= NOW() - INTERVAL '30 days'
          AND account IS NOT NULL
          AND instrument IS NOT NULL
        ORDER BY account, nt_time DESC
    """)
    with get_db() as db:
        seat_rows = db.execute(seats_sql).fetchall()
        policy_rows = db.execute(policy_sql).fetchall()
        recent_rows = db.execute(recent_sql).fetchall()

    seats = [Seat(
        live_strategy_id=str(_row_value(row, "ls_id")),
        master=_required_text(row, "master"),
        instrument_id=_required_text(row, "instrument_id"),
        pfa_id=str(_row_value(row, "pfa_id")),
        follower=_required_text(row, "follower"),
        firm=_required_text(row, "firm"),
        status=_required_text(row, "status"),
        eval_start_date=_row_value(row, "eval_start_date"),
    ) for row in seat_rows]
    policies = [FirmInstrumentPolicy(
        firm=_required_text(row, "firm"),
        symbol=_required_text(row, "symbol"),
        state=_required_text(row, "state"),
    ) for row in policy_rows]
    recent: dict[str, str] = {}
    for row in recent_rows:
        account = _required_text(row, "account")
        instrument = _required_text(row, "instrument")
        recent[normalize_account(account)] = instrument
    return seats, policies, recent


def fetch_xml(host: str) -> str:
    command = [
        "ssh", host,
        "Get-Content -Raw 'C:\\Users\\Administrator\\Documents\\NinjaTrader 8\\workspaces\\CopyTrading.xml'",
    ]
    try:
        result = subprocess.run(command, check=True, text=True, capture_output=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"SSH fetch from {host} failed: {exc}") from exc
    if not result.stdout.strip():
        raise RuntimeError(f"SSH fetch from {host} returned empty XML")
    return result.stdout


def _evaluation_json(evaluation: Evaluation) -> dict[str, object]:
    return {
        "seats": evaluation.seats,
        "tabs": evaluation.tabs,
        "critical": [asdict(item) for item in evaluation.critical],
        "warning": [asdict(item) for item in evaluation.warning],
    }


def _print_evaluation(evaluation: Evaluation, dry_run: bool, include_json: bool) -> None:
    for finding in evaluation.critical:
        if dry_run:
            print(f"DRY-RUN CRITICAL: copier-coverage {finding.code} {finding.detail}")
        else:
            print(f"🚨 ALARM: copier-coverage {finding.code} {finding.detail}")
    for finding in evaluation.warning:
        if dry_run:
            print(f"DRY-RUN WARNING: copier-coverage {finding.code} {finding.detail}")
        else:
            print(f"⚠️ WARN: copier-coverage {finding.code} {finding.detail}")
    print(
        f"SUMMARY: seats={evaluation.seats} tabs={evaluation.tabs} "
        f"critical={len(evaluation.critical)} warning={len(evaluation.warning)}"
    )
    if include_json:
        print(json.dumps(_evaluation_json(evaluation), default=str, sort_keys=True))


def _fatal(message: str, include_json: bool) -> int:
    print(f"🚨 ALARM: copier-coverage ERROR (fail-closed): {message}")
    print("SUMMARY: seats=0 tabs=0 critical=1 warning=0")
    if include_json:
        print(json.dumps({"fatal": message, "exit_code": 2}, sort_keys=True))
    return 2


def _gate_evaluation(
    master: str,
    symbol: str,
    seats: Sequence[Seat],
    tabs: Sequence[CopierTab],
    policies: Sequence[FirmInstrumentPolicy],
    follower: Optional[str] = None,
    firm: Optional[str] = None,
) -> Evaluation:
    """Evaluate only C1/C2/C3 for a deploy target, never W1/W2/W3.

    The gate's whole purpose is to run BEFORE a money-path row is enabled, so it
    must not depend on an enabled `live_strategies` row existing. An explicit
    ``--check-follower``/``--check-firm`` pair supplies the (follower, firm) that
    an enabled seat would otherwise have provided. When neither an explicit pair
    nor a matching enabled seat is available, only C1 could be evaluated — the
    gate reports `insufficient_input` and BLOCKS rather than silently passing on
    a check it never actually performed.
    """
    normalized = normalize_account(master)
    root = symbol_root_from_instrument_id(symbol)
    matching = [
        tab for tab in tabs
        if normalize_account(tab.master) == normalized
        and symbol_root_from_copier_instrument(tab.instrument) == root
    ]
    critical: list[Finding] = []
    if not matching:
        critical.append(Finding(
            "no_copier_tab", f"master={master} instrument={root}", "CRITICAL"
        ))
    disallowed = {
        (item.firm.strip().lower(), item.symbol.strip().upper())
        for item in policies if item.state.strip().lower() == "disallowed"
    }

    # (follower, firm, detail) triples to evaluate C2/C3 against.
    targets: list[tuple[str, str, str]] = []
    if follower and firm:
        targets.append((
            follower.strip(), firm.strip(),
            f"follower={follower.strip()} firm={firm.strip()} master={master} instrument={root}",
        ))
    else:
        for seat in seats:
            if normalize_account(seat.master) == normalized and seat.instrument_root == root:
                targets.append((seat.follower, seat.firm, (
                    f"pfa_id={seat.pfa_id} follower={seat.follower} firm={seat.firm} "
                    f"master={seat.master} instrument={root}"
                )))

    if not targets:
        critical.append(Finding(
            "insufficient_input",
            f"master={master} instrument={root} — no enabled money-path seat matched and no "
            f"--check-follower/--check-firm supplied; only C1 could be evaluated. Re-run with "
            f"--check-follower <broker-account> --check-firm <firm>.",
            "CRITICAL",
        ))

    for target_follower, target_firm, detail in targets:
        if matching and not any(
            tab_follower.account == target_follower and tab_follower.on
            for tab in matching for tab_follower in tab.followers
        ):
            critical.append(Finding("follower_off", detail, "CRITICAL"))
        if (target_firm.strip().lower(), root) in disallowed:
            critical.append(Finding("firm_disallowed", detail, "CRITICAL"))
    return Evaluation(tuple(critical), (), len(targets), len(tabs))


def main() -> int:
    parser = argparse.ArgumentParser(description="Reconcile enabled money-path seats against Apex Copier tabs (#1380).")
    parser.add_argument("--xml-file", type=Path)
    parser.add_argument("--nt-host", default="nt-windows")
    parser.add_argument("--check-seat")
    parser.add_argument("--check-instrument")
    parser.add_argument("--check-follower", help="broker follower account for pre-deploy gate mode")
    parser.add_argument("--check-firm", help="prop firm for pre-deploy gate mode")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    if bool(args.check_seat) != bool(args.check_instrument):
        return _fatal("--check-seat and --check-instrument must be supplied together", args.json)
    if bool(args.check_follower) != bool(args.check_firm):
        return _fatal("--check-follower and --check-firm must be supplied together", args.json)
    if (args.check_follower or args.check_firm) and not args.check_seat:
        return _fatal("--check-follower/--check-firm require gate mode (--check-seat/--check-instrument)", args.json)
    try:
        xml_text = args.xml_file.read_text(encoding="utf-8") if args.xml_file else fetch_xml(args.nt_host)
        tabs = parse_copier_tabs(xml_text)
        seats, policies, recent = load_db_state()
        if args.check_seat:
            evaluation = _gate_evaluation(
                args.check_seat, args.check_instrument, seats, tabs, policies,
                follower=args.check_follower, firm=args.check_firm,
            )
            verdict = "mirrorable" if not evaluation.critical else "blocked"
            for finding in evaluation.critical:
                print(f"🚨 GATE-BLOCK: copier-coverage {finding.code} {finding.detail}")
            print(
                f"GATE: copier-coverage {verdict} master={args.check_seat} "
                f"instrument={symbol_root_from_instrument_id(args.check_instrument)} "
                f"checked={evaluation.seats} critical={len(evaluation.critical)}"
            )
            if args.json:
                print(json.dumps(_evaluation_json(evaluation), default=str, sort_keys=True))
            return 0 if not evaluation.critical else 1
        evaluation = evaluate(seats, tabs, policies, recent)
    except Exception as exc:
        return _fatal(str(exc), args.json)

    _print_evaluation(evaluation, args.dry_run, args.json)
    return 1 if evaluation.critical else 0


if __name__ == "__main__":
    raise SystemExit(main())
