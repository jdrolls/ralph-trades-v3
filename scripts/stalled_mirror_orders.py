#!/usr/bin/env python3
"""Detect copier mirror orders the broker never acknowledged (#1371).

Every prior monitor on this issue measures the SYMPTOM — mirror *fills* that did
not land (``dark_follower_liveness.py``, #1057/#1409/#1423) — or the saved copier
*config* (``copier_coverage_reconcile.py``, #1380). Both read clean on the exact
sessions the audit flags, because neither can see what actually happens:

    the copier DOES fire on every miss, and the follower's order is silently
    never acknowledged by the broker.

NinjaTrader logs a copied follower order twice under two different ids. The submit
carries NT's internal GUID; once the broker accepts it, every later state carries
the broker's own numeric id::

    Order='1a2415e8…/BX-M1030…' Name=' Copied' New state='Submitted' … Oco='24b042ad…'
    Order='2601080566/BX-M1030…' Name=' Copied' New state='Accepted'  … Oco='24b042ad…'

The ``Oco`` token is the only field stable across that id swap, so it — not the
order id — is the join key. A stalled order is a ``Copied`` ``Submitted`` line
whose OCO token never reappears in any later non-``Submitted`` state: NT asked,
the broker never answered, and nothing anywhere raises.

Read-only. Fetches NinjaTrader's own log over the same SSH transport
``copier_coverage_reconcile.py`` already uses; touches no database.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date as date_cls
from datetime import datetime
from typing import Iterable, Mapping, Sequence


DEFAULT_HOST = "nt-windows"
DEFAULT_LOG_DIR = r"C:\Users\Administrator\Documents\NinjaTrader 8\log"

# NT order-state lines are category 32 and always carry Order=, New state= and Instrument=.
_ORDER_LINE = re.compile(
    r"^(?P<ts>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}):(?P<ms>\d{3})\|"
    r"[^|]*\|[^|]*\|"
    r"Order='(?P<order_id>[^/']*)/(?P<account>[^']*)' "
    r"Name='(?P<name>[^']*)' "
    r"New state='(?P<state>[^']*)'"
)
_FIELD = {
    "instrument": re.compile(r"Instrument='([^']*)'"),
    "action": re.compile(r"Action='([^']*)'"),
    "oco": re.compile(r"Oco='([^']*)'"),
    "order_type": re.compile(r"Type='([^']*)'"),
    "quantity": re.compile(r"Quantity=(\d+)"),
    "limit_price": re.compile(r"Limit price=([-\d.]+)"),
    "stop_price": re.compile(r"Stop price=([-\d.]+)"),
}

SUBMITTED_STATE = "Submitted"
# A copied order the BROKER answered reaches one of these. Defined as "anything that
# is not Submitted" rather than as an allowlist, deliberately: an allowlist of
# acknowledgement states silently turns a newly-introduced NT state into a false
# stall, which is the same shape of bug that #1409 had to fix in the fill denominator.
COPIED_ORDER_MARKER = "Copied"


@dataclass(frozen=True)
class OrderEvent:
    """One NinjaTrader order-state transition line."""

    at: datetime
    account: str
    order_id: str
    state: str
    instrument: str
    action: str
    oco: str
    order_type: str
    quantity: int
    limit_price: str
    stop_price: str
    is_copied: bool

    @property
    def join_key(self) -> tuple[str, ...]:
        """The key that survives NinjaTrader's GUID -> broker-id swap.

        The OCO token when NT issued one. NT submits some protective legs with
        ``Oco=''`` (prod, 2026-07-28 13:35:13), and those are still acknowledged
        under a broker id — matched on the order's own economics, where the price
        is what makes the key discriminating.
        """
        if self.oco:
            return ("oco", self.oco)
        return (
            "economics", self.instrument, self.action, self.order_type,
            self.limit_price, self.stop_price, str(self.quantity),
        )


@dataclass
class StalledOrder:
    """A copied follower order that was submitted and never acknowledged."""

    at: datetime
    account: str
    instrument: str
    action: str
    order_type: str
    quantity: int
    order_id: str
    oco: str

    def as_dict(self) -> dict[str, object]:
        return {
            "at": self.at.isoformat(),
            "account": self.account,
            "instrument": self.instrument,
            "action": self.action,
            "order_type": self.order_type,
            "quantity": self.quantity,
            "order_id": self.order_id,
            "oco": self.oco,
        }


@dataclass
class AccountVerdict:
    """Per-follower rollup for one log day."""

    account: str
    submitted: int = 0
    acknowledged: int = 0
    stalled: list[StalledOrder] = field(default_factory=list)

    @property
    def stalled_count(self) -> int:
        return len(self.stalled)

    @property
    def ack_ratio(self) -> float | None:
        if self.submitted == 0:
            return None
        return self.acknowledged / self.submitted

    def as_dict(self) -> dict[str, object]:
        return {
            "account": self.account,
            "submitted": self.submitted,
            "acknowledged": self.acknowledged,
            "stalled": self.stalled_count,
            "ack_ratio": None if self.ack_ratio is None else round(self.ack_ratio, 4),
            "stalled_orders": [order.as_dict() for order in self.stalled],
        }


def parse_order_events(lines: Iterable[str]) -> list[OrderEvent]:
    """Parse NT log lines into order-state events, ignoring everything else."""
    events: list[OrderEvent] = []
    for line in lines:
        match = _ORDER_LINE.match(line.strip())
        if match is None:
            continue
        try:
            at = datetime.strptime(match.group("ts"), "%Y-%m-%d %H:%M:%S").replace(
                microsecond=int(match.group("ms")) * 1000
            )
        except ValueError:
            continue

        def field_of(name: str, default: str = "") -> str:
            found = _FIELD[name].search(line)
            return found.group(1) if found else default

        quantity_text = field_of("quantity", "0")
        events.append(
            OrderEvent(
                at=at,
                account=match.group("account"),
                order_id=match.group("order_id"),
                state=match.group("state"),
                instrument=field_of("instrument"),
                action=field_of("action"),
                oco=field_of("oco"),
                order_type=field_of("order_type"),
                quantity=int(quantity_text) if quantity_text.isdigit() else 0,
                limit_price=field_of("limit_price", "0"),
                stop_price=field_of("stop_price", "0"),
                # NT writes the copier's marker into Name (' Copied', 'Close Copied', …).
                is_copied=COPIED_ORDER_MARKER in match.group("name"),
            )
        )
    return events


def evaluate(
    events: Sequence[OrderEvent], accounts: Sequence[str] | None = None
) -> dict[str, AccountVerdict]:
    """Return per-account stall verdicts for the copied orders in ``events``.

    Counts *distinct acknowledged orders* per join key, never acknowledgement
    lines: one live order emits Accepted, Working and Filled against the same key,
    so counting lines would mask a genuine stall behind a healthy sibling. When a
    key carries fewer distinct broker ids than submissions, the excess submissions
    — taken latest-first, since the earlier ones are the ones that got through —
    are the orders the broker never answered.
    """
    wanted = {account for account in accounts} if accounts else None

    def in_scope(event: OrderEvent) -> bool:
        return event.is_copied and (wanted is None or event.account in wanted)

    # key -> the distinct broker order ids that ever reported a non-Submitted state
    acknowledged_ids: dict[tuple[str, tuple[str, ...]], set[str]] = defaultdict(set)
    submits: dict[tuple[str, tuple[str, ...]], list[OrderEvent]] = defaultdict(list)

    for event in events:
        if not in_scope(event):
            continue
        key = (event.account, event.join_key)
        if event.state == SUBMITTED_STATE:
            submits[key].append(event)
        else:
            acknowledged_ids[key].add(event.order_id)

    verdicts: dict[str, AccountVerdict] = {}
    for key, submitted_events in submits.items():
        account = key[0]
        verdict = verdicts.setdefault(account, AccountVerdict(account=account))
        verdict.submitted += len(submitted_events)

        answered = min(len(submitted_events), len(acknowledged_ids.get(key, ())))
        verdict.acknowledged += answered

        ordered = sorted(submitted_events, key=lambda event: event.at)
        for event in ordered[answered:]:
            verdict.stalled.append(
                StalledOrder(
                    at=event.at,
                    account=event.account,
                    instrument=event.instrument,
                    action=event.action,
                    order_type=event.order_type,
                    quantity=event.quantity,
                    order_id=event.order_id,
                    oco=event.oco,
                )
            )

    for verdict in verdicts.values():
        verdict.stalled.sort(key=lambda order: order.at)
    return verdicts


def fetch_log_lines(host: str, day: date_cls, log_dir: str = DEFAULT_LOG_DIR) -> list[str]:
    """Fetch every ``Copied`` order line for ``day`` from the NinjaTrader host.

    NT rolls a new log index per process start, so a day with restarts has several
    files; all of them are read. Filtering server-side keeps a ~2MB/day log down to
    the handful of kilobytes that matter.
    """
    pattern = f"log.{day.strftime('%Y%m%d')}.*.txt"
    # LOGS_FOUND is emitted unconditionally so an absent log day is distinguishable
    # from a present log with no copied orders. Without it a missing file reads as a
    # clean bill of health, which is the fail-open shape #1409 had to close in the
    # sibling monitor's denominator.
    powershell = (
        f"$f = @(Get-ChildItem -LiteralPath '{log_dir}' -Filter '{pattern}' "
        "-ErrorAction SilentlyContinue | Where-Object { $_.Name -notlike '*.en.txt' } "
        "| Sort-Object Name); "
        'Write-Output "LOGS_FOUND=$($f.Count)"; '
        "$f | ForEach-Object { Get-Content -LiteralPath $_.FullName } "
        f"| Select-String -SimpleMatch \"{COPIED_ORDER_MARKER}\" "
        "| ForEach-Object { $_.Line }"
    )
    command = ["ssh", host, powershell]
    try:
        result = subprocess.run(command, check=True, text=True, capture_output=True, timeout=180)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"SSH fetch of NinjaTrader log from {host} failed: {exc}") from exc

    lines = result.stdout.splitlines()
    header = next((line for line in lines if line.startswith("LOGS_FOUND=")), None)
    if header is None:
        raise RuntimeError(
            f"SSH fetch of NinjaTrader log from {host} returned no LOGS_FOUND marker "
            "— the remote command did not run to completion"
        )
    if header.strip() == "LOGS_FOUND=0":
        raise RuntimeError(
            f"no NinjaTrader log matching {pattern!r} on {host}:{log_dir} for "
            f"{day.isoformat()} — refusing to report a clean session from a missing log"
        )
    return [line for line in lines if not line.startswith("LOGS_FOUND=")]


def _print_report(day: date_cls, verdicts: Mapping[str, AccountVerdict], show_orders: bool) -> None:
    for account in sorted(verdicts):
        verdict = verdicts[account]
        ratio = "n/a" if verdict.ack_ratio is None else f"{verdict.ack_ratio:.2f}"
        print(
            f"MIRROR_ACK date={day.isoformat()} account={account} "
            f"submitted={verdict.submitted} acknowledged={verdict.acknowledged} "
            f"stalled={verdict.stalled_count} ack_ratio={ratio}"
        )
        if show_orders:
            for order in verdict.stalled:
                print(
                    f"  STALLED at={order.at.isoformat()} instrument={order.instrument} "
                    f"action={order.action} type={order.order_type} qty={order.quantity} "
                    f"order_id={order.order_id} oco={order.oco or '-'}"
                )


def _parse_day(value: str) -> date_cls:
    return datetime.strptime(value, "%Y-%m-%d").date()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--date", type=_parse_day, action="append", dest="dates", required=True,
                        help="log date to inspect (YYYY-MM-DD); repeatable")
    parser.add_argument("--account", action="append", dest="accounts",
                        help="restrict to this follower account; repeatable (default: every copied account)")
    parser.add_argument("--host", default=DEFAULT_HOST, help=f"NinjaTrader ssh host (default {DEFAULT_HOST})")
    parser.add_argument("--log-dir", default=DEFAULT_LOG_DIR, help="NinjaTrader log directory on the host")
    parser.add_argument("--log-file", help="read this local file instead of fetching over SSH (testing)")
    parser.add_argument("--json", action="store_true", help="emit a JSON report on stdout")
    parser.add_argument("--check", action="store_true",
                        help="exit 1 when any stalled order is found (for a pager/timer)")
    parser.add_argument("--quiet-orders", action="store_true", help="suppress the per-order STALLED lines")
    args = parser.parse_args(argv)

    report: dict[str, object] = {"days": [], "stalled_total": 0}
    stalled_total = 0

    for day in args.dates:
        if args.log_file:
            with open(args.log_file, encoding="utf-8", errors="replace") as handle:
                lines = handle.read().splitlines()
        else:
            lines = fetch_log_lines(args.host, day, args.log_dir)

        verdicts = evaluate(parse_order_events(lines), args.accounts)
        day_stalled = sum(verdict.stalled_count for verdict in verdicts.values())
        stalled_total += day_stalled

        if args.json:
            report["days"].append({
                "date": day.isoformat(),
                "accounts": [verdicts[account].as_dict() for account in sorted(verdicts)],
                "stalled": day_stalled,
            })
        else:
            if not verdicts:
                print(f"MIRROR_ACK date={day.isoformat()} no copied orders found")
            _print_report(day, verdicts, show_orders=not args.quiet_orders)

    report["stalled_total"] = stalled_total
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(f"SUMMARY: days={len(args.dates)} stalled_total={stalled_total}")

    if args.check and stalled_total > 0:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
