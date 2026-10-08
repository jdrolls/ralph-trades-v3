#!/usr/bin/env python3
"""Attended re-POST of NT fills the webhook never stored (issue #2097).

RalphFillsExporter.cs appends every execution to a local audit CSV on the NT host
(``Documents\\NinjaTrader 8\\outputs\\RalphFills-YYYYMMDD.csv``, UTC date of the
write) BEFORE it POSTs. When the POST is lost, that CSV is the durable record.
This tool rebuilds the exact /fills payload the addon would have sent and
re-POSTs it through the webhook, so the fill goes through the same identity,
cross-format and dedupe path as a live one.

CSV row (no header):
    timestamp,account,instrument,side,quantity,price,order_id,execution_id

Safety:
  * Dry-run by default; ``--apply`` is required to POST.
  * ``--apply`` always runs a read-only nt_executions pre-check. A row whose
    identity already exists for the same account (``nt:`` id, bare native id,
    native_execution_id, or raw_json execution_id) is SKIPPED. Out-of-band
    backfills such as #2113 used the bare native id with a millisecond nt_time,
    which the webhook's own cross-format guard would NOT catch -> double count.
  * A physical near-match with NO identity match (same account/order/side/qty
    within 1s) is AMBIGUOUS: it may be a genuine second partial fill. It is
    neither posted nor skipped silently; resolve with ``--accept-ambiguous ID``
    or ``--treat-as-present ID``. Unresolved ambiguity exits 3.

Usage (on ralph-live, from the repo root):
    engine/.venv/bin/python3 scripts/backfill_nt_fills_from_csv.py \\
        --date 20260928 --native-id 19f6037c --native-id 471a99bf
    # review, then repeat with --apply
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib import error as urlerror
from urllib import request as urlrequest

REPO_ROOT = Path(__file__).resolve().parent.parent
WEBHOOK_ENV = REPO_ROOT / "services" / "nt-webhook" / ".env"
DEFAULT_URL = os.environ.get("RALPH_NT_WEBHOOK_URL", "http://100.92.182.40:8900/fills")
DEFAULT_DSN = os.environ.get("RALPH_DB_DSN", "dbname=ralph user=ralph password=ralph host=localhost")
NT_HOST = os.environ.get("RALPH_NT_WINDOWS_HOST", "nt-windows")
SUCCESS_STATUSES = {"stored", "duplicate", "replay_suppressed"}


class SelectionError(ValueError):
    pass


@dataclass(frozen=True)
class CsvFill:
    timestamp: str
    account: str
    instrument: str
    side: str
    quantity: int
    price: float
    order_id: str
    execution_id: str
    line_no: int

    @property
    def native_id(self) -> str | None:
        """NT native ExecutionId from `nt:{len}:{account}:{native}`; None for legacy ids."""
        if not self.execution_id.startswith("nt:"):
            return None
        length_text, remainder = self.execution_id[3:].split(":", 1)
        return remainder[int(length_text) + 1:]


def parse_csv_text(text: str) -> list[CsvFill]:
    fills = []
    for line_no, raw in enumerate(text.lstrip("﻿").splitlines(), start=1):
        line = raw.strip().lstrip("﻿")
        if not line:
            continue
        parts = line.split(",")
        if len(parts) != 8:
            raise ValueError(f"line {line_no}: expected 8 fields, got {len(parts)}: {line!r}")
        ts, account, instrument, side, qty, price, order_id, execution_id = parts
        fills.append(CsvFill(ts, account, instrument, side, int(qty), float(price),
                             order_id, execution_id, line_no))
    return fills


def _parse_utc(timestamp: str) -> datetime:
    """Parse the addon's DateTime.ToString("o") (7 fractional digits, trailing Z)."""
    if not timestamp.endswith("Z"):
        raise ValueError(f"timestamp is not UTC 'Z' form: {timestamp!r}")
    return datetime.fromisoformat(timestamp[:-1] + "+00:00").astimezone(timezone.utc)


def build_fill_payload(fill: CsvFill) -> dict:
    """Byte-for-byte the dictionary OnAccountExecution serializes (same keys, order, types)."""
    event_time = _parse_utc(fill.timestamp)
    # ex.Time:yyyyMMddHHmmssfff — .NET `fff` truncates; server validates via %f[:17].
    legacy_execution_id = f"{fill.account}_{fill.order_id}_{event_time.strftime('%Y%m%d%H%M%S%f')[:17]}"
    native = fill.native_id
    if native is not None:
        if fill.execution_id != f"nt:{len(fill.account)}:{fill.account}:{native}" or not native.strip():
            raise ValueError(f"line {fill.line_no}: malformed native execution id {fill.execution_id!r}")
    elif fill.execution_id != legacy_execution_id:
        raise ValueError(
            f"line {fill.line_no}: legacy execution id {fill.execution_id!r} does not match "
            f"the addon composite {legacy_execution_id!r}"
        )
    return {
        "execution_id": fill.execution_id,
        "legacy_execution_id": legacy_execution_id,
        "order_id": fill.order_id,
        "account": fill.account,
        "instrument": fill.instrument,
        "side": fill.side,
        "price": fill.price,
        "quantity": fill.quantity,
        "timestamp": fill.timestamp,
        # Addon rule: before 14:30 UTC (fixed, not DST-aware) = NT connectivity test.
        "is_pre_session": event_time.hour * 60 + event_time.minute < 14 * 60 + 30,
    }


def select_fills(fills, native_ids=(), order_ids=()):
    """Pick rows by native-id (unique prefix allowed) or exact order id, in CSV order."""
    chosen: dict[int, CsvFill] = {}
    for wanted in native_ids:
        if not wanted:
            raise SelectionError("empty --native-id")
        hits = [f for f in fills if f.native_id and f.native_id.startswith(wanted)]
        if len(hits) != 1:
            raise SelectionError(f"--native-id {wanted!r} matched {len(hits)} rows (need exactly 1)")
        chosen[hits[0].line_no] = hits[0]
    for wanted in order_ids:
        hits = [f for f in fills if wanted and f.order_id == wanted]
        if not hits:
            raise SelectionError(f"--order-id {wanted!r} matched no rows")
        for hit in hits:
            chosen[hit.line_no] = hit
    return [chosen[k] for k in sorted(chosen)]


# EXACT identity, always scoped to the account: the addon's `nt:` id, the bare
# native ExecutionId (how #2113 hand-inserted rows), the indexed
# native_execution_id column, or the id recorded in raw_json. Exact field
# equality only — never a substring match.
EXACT_IDENTITY_SQL = """
SELECT id, execution_id, classification
  FROM nt_executions
 WHERE account = %(account)s
   AND (execution_id = %(execution_id)s
        OR raw_json->>'execution_id' = %(execution_id)s
        OR (%(native)s::text IS NOT NULL
            AND (execution_id = %(native)s::text OR native_execution_id = %(native)s::text)))
"""

# PHYSICAL near-match without identity: same account/order/side/qty within 1s.
# NOT proof of presence — two 1-lot fills of one 2-lot order look exactly like
# this — so it is reported AMBIGUOUS and needs an explicit operator decision.
PHYSICAL_NEAR_SQL = """
SELECT id, execution_id, price, nt_time
  FROM nt_executions
 WHERE account = %(account)s
   AND order_id = %(order_id)s AND %(order_id)s <> ''
   AND side = %(side)s AND quantity = %(quantity)s
   AND nt_time BETWEEN %(ts)s::timestamptz - interval '1 second'
                   AND %(ts)s::timestamptz + interval '1 second'
"""


def _identity_params(fill: CsvFill) -> dict:
    return {
        "execution_id": fill.execution_id, "native": fill.native_id,
        "account": fill.account, "order_id": fill.order_id, "side": fill.side,
        "quantity": fill.quantity, "ts": fill.timestamp,
    }


def query_existing(cur, fill: CsvFill):
    """Return (exact_identity_rows, physical_near_rows) for one CSV fill."""
    params = _identity_params(fill)
    cur.execute(EXACT_IDENTITY_SQL, params)
    exact = cur.fetchall()
    cur.execute(PHYSICAL_NEAR_SQL, params)
    near = cur.fetchall()
    return exact, near


def find_existing(dsn: str, fill: CsvFill):
    """Read-only connection wrapper around query_existing()."""
    import psycopg2  # lazy: dry-run without a DB stays possible

    conn = psycopg2.connect(dsn)
    try:
        conn.set_session(readonly=True)
        with conn.cursor() as cur:
            return query_existing(cur, fill)
    finally:
        conn.close()


def fill_key(fill: CsvFill) -> str:
    """Operator-facing identity for override flags: native id, else the legacy id."""
    return fill.native_id or fill.execution_id


def decide(fill: CsvFill, exact, near, accept_ambiguous=(), treat_as_present=()):
    """Return 'present' | 'post' | 'ambiguous'. Exact identity always wins."""
    if exact:
        return "present"
    if near:
        key = fill_key(fill)
        if key in treat_as_present:
            return "present"
        if key in accept_ambiguous:
            return "post"
        return "ambiguous"
    return "post"


def load_token() -> str:
    token = os.environ.get("RALPH_NT_WEBHOOK_TOKEN")
    if token:
        return token
    if WEBHOOK_ENV.exists():
        for line in WEBHOOK_ENV.read_text().splitlines():
            if line.startswith("RALPH_NT_WEBHOOK_TOKEN="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    raise SystemExit("RALPH_NT_WEBHOOK_TOKEN not set and not found in services/nt-webhook/.env")


def post_fill(url: str, token: str, payload: dict, timeout: int = 10):
    body = json.dumps(payload).encode()
    req = urlrequest.Request(url, data=body, method="POST", headers={
        "Authorization": f"Bearer {token}", "Content-Type": "application/json",
    })
    try:
        with urlrequest.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode() or "{}")
    except urlerror.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read().decode() or "{}")
        except ValueError:
            return exc.code, {}


def fetch_csv(date: str) -> str:
    """Read RalphFills-<date>.csv from the NT host over ssh (PowerShell, read-only)."""
    if not (len(date) == 8 and date.isdigit()):
        raise SystemExit(f"--date must be YYYYMMDD, got {date!r}")
    remote = ('Get-Content -Encoding UTF8 -LiteralPath '
              f'"$env:USERPROFILE\\Documents\\NinjaTrader 8\\outputs\\RalphFills-{date}.csv"')
    out = subprocess.run(["ssh", "-o", "ConnectTimeout=15", NT_HOST, remote],
                         capture_output=True, text=True, timeout=60)
    if out.returncode != 0:
        raise SystemExit(f"ssh {NT_HOST} failed ({out.returncode}): {out.stderr.strip()}")
    return out.stdout


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--csv", help="local copy of RalphFills-YYYYMMDD.csv")
    src.add_argument("--date", help="YYYYMMDD; fetch the CSV from the NT host via ssh")
    ap.add_argument("--native-id", action="append", default=[], help="NT ExecutionId (unique prefix ok); repeatable")
    ap.add_argument("--order-id", action="append", default=[], help="NT OrderId (all its fills); repeatable")
    ap.add_argument("--apply", action="store_true", help="actually POST (default: dry-run)")
    ap.add_argument("--no-db-check", action="store_true", help="dry-run only: skip the nt_executions pre-check")
    ap.add_argument("--accept-ambiguous", action="append", default=[], metavar="NATIVE_ID",
                    help="POST this row even though a same order/side/qty fill exists within 1s "
                         "(e.g. a genuine second partial fill); exact full id")
    ap.add_argument("--treat-as-present", action="append", default=[], metavar="NATIVE_ID",
                    help="SKIP this ambiguous row as already stored; exact full id")
    ap.add_argument("--url", default=DEFAULT_URL)
    ap.add_argument("--dsn", default=DEFAULT_DSN)
    args = ap.parse_args(argv)

    if args.apply and args.no_db_check:
        ap.error("--apply always runs the nt_executions pre-check; drop --no-db-check")
    if not args.native_id and not args.order_id:
        ap.error("select rows with --native-id and/or --order-id")

    text = Path(args.csv).read_text(encoding="utf-8-sig") if args.csv else fetch_csv(args.date)
    try:
        selected = select_fills(parse_csv_text(text), args.native_id, args.order_id)
        payloads = [(fill, build_fill_payload(fill)) for fill in selected]
    except ValueError as exc:
        print(f"ERROR {exc}", file=sys.stderr)
        return 2

    token = load_token() if args.apply else None
    overlap = set(args.accept_ambiguous) & set(args.treat_as_present)
    if overlap:
        ap.error(f"both --accept-ambiguous and --treat-as-present given for {sorted(overlap)}")

    failures = 0
    ambiguous = 0
    for fill, payload in payloads:
        if not args.no_db_check:
            exact, near = find_existing(args.dsn, fill)
            verdict = decide(fill, exact, near, args.accept_ambiguous, args.treat_as_present)
            if verdict == "present":
                print(f"SKIP already present line={fill.line_no} account={fill.account} "
                      f"exec_id={fill.execution_id} existing={exact or near}")
                continue
            if verdict == "ambiguous":
                ambiguous += 1
                print(f"AMBIGUOUS line={fill.line_no} account={fill.account} exec_id={fill.execution_id} "
                      f"— no identity match, but same order/side/qty within 1s: {near}. Not posted. "
                      f"Re-run with --accept-ambiguous {fill_key(fill)} (distinct partial fill) or "
                      f"--treat-as-present {fill_key(fill)} (already stored).")
                continue
        if not args.apply:
            print(f"DRY-RUN would POST {args.url} {json.dumps(payload)}")
            continue
        status, body = post_fill(args.url, token, payload)
        ok = status == 200 and body.get("status") in SUCCESS_STATUSES
        failures += 0 if ok else 1
        print(f"{'POSTED' if ok else 'FAILED'} status={status} body={body} exec_id={fill.execution_id}")
    if ambiguous:
        print(f"UNRESOLVED {ambiguous} ambiguous row(s) — operator decision required", file=sys.stderr)
        return 3
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
