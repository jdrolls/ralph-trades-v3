#!/usr/bin/env python3
"""Per-firm / per-account product entitlement (#2200 part b).

The SQL authority is ``firm_permitted_products`` resolved by
``follower_product_permission()`` (scripts/migrate_2026-10-18_2200_permitted_products.sql).
This module mirrors that resolution (same order, including the #1324 ban) for
the off-DB copier reconciler and owns the
off-money-path reject learner:

    python3 scripts/product_permissions.py --learn [--since-hours 72] [--dry-run]

The learner reads authoritative NT reject events (``nt_order_events``), maps the
rejected follower account to its ``prop_farm_accounts`` firm, and records an
account-scoped ``permitted=false`` row (source='observed_reject') for every
Rithmic "Product code not permissioned (<ROOT>)" reject. A NEW denial pages
WARNING naming every enabled live strategy routed to that follower and root.
It never touches order placement and is never called by the executor.

Absent-row policy (owner decision, matches the SQL): unknown -> allowed.

Residual risk (deliberate): the SQL gate covers live_strategies edges (enable,
enabled INSERT, winner/master re-point), the API activation paths, and the API
prop-farm attach paths (POST/PUT /api/prop-farm/accounts check post-write values
in-transaction). Only DIRECT SQL writes to prop_farm_accounts (INSERT,
sim_account_id change, status revival from blown/closed) remain unblocked —
money-path code writes account status there, and a raising trigger on that table
would risk the same continuation-write breakage the #2200 security review caught.
Those are caught by the hourly copier_coverage_reconcile as a CRITICAL
``product_not_permissioned`` finding, and at seat deploy by its --check-* gate.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Collection, Iterator, Optional, Sequence

_REPO_ROOT = Path(__file__).resolve().parents[1]
_ENGINE_DIR = _REPO_ROOT / "engine"
if str(_ENGINE_DIR) not in sys.path:
    sys.path.insert(0, str(_ENGINE_DIR))
_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from src.core.firm_configs import (  # noqa: E402
    RITHMIC_PRODUCT_NOT_PERMISSIONED,
    is_known_rejection_error,
)

SCOPE_ACCOUNT = "account"
SCOPE_FIRM = "firm"
SCOPE_UNKNOWN = "unknown"
SCOPE_FIRM_INSTRUMENT_POLICY = "firm_instrument_policy"

# Anchored to the entitlement fragment: "Order (ES) rejected: Product code not
# permissioned (ZB)" must yield ZB, never the first parenthesized token.
_ROOT_IN_REJECT = re.compile(r"not\s+permissioned\s*\(\s*([A-Z0-9]{1,8})\s*\)", re.IGNORECASE)
_ROOT_SHAPE = re.compile(r"^[A-Z0-9]{1,8}$")


@dataclass(frozen=True)
class ProductPermission:
    firm: str
    account_name: Optional[str]
    product_root: str
    permitted: bool
    source: str


@dataclass(frozen=True)
class ProductPermissions:
    """Loaded entitlement rows. ``available=False`` means the table could not be
    read (e.g. migration not yet applied) — callers must not treat that as clean."""

    available: bool
    rows: tuple[ProductPermission, ...] = ()
    unavailable_reason: str = ""


@dataclass(frozen=True)
class Resolution:
    product_root: str
    permitted: Optional[bool]
    scope: str
    source: Optional[str]

    @property
    def denied(self) -> bool:
        return self.permitted is False


@dataclass(frozen=True)
class LearnedDenial:
    firm: str
    account_name: str
    product_root: str
    native_reason: str
    nt_time: object
    newly_denied: bool
    strategies: tuple[str, ...] = ()


def normalize_firm(value: Optional[str]) -> str:
    return (value or "").strip().lower()


def normalize_account_name(value: Optional[str]) -> str:
    return (value or "").strip().lower()


def product_root(instrument_id: str) -> str:
    """'ZB.v.0' -> 'ZB' (same as SQL ``upper(split_part(btrim(x), '.', 1))``)."""
    return (instrument_id or "").strip().split(".", 1)[0].upper()


def resolve_permission(
    permissions: ProductPermissions, firm: str, account_name: Optional[str], root: str,
    firm_disallowed: Collection[tuple[str, str]] = (),
) -> Resolution:
    """Same order as SQL follower_product_permission():

      1. account-scoped row decides outright (true or false);
      2. firm-scoped row permitted=false -> denied;
      3. #1324 firm_instrument_policy ban (``firm_disallowed`` pairs) -> denied;
      4. firm-scoped row permitted=true -> permitted;
      5. otherwise unknown (permitted None; allowed by policy).
    """
    firm_key = normalize_firm(firm)
    account_key = normalize_account_name(account_name)
    root_key = (root or "").strip().upper()
    firm_row: Optional[ProductPermission] = None
    for row in permissions.rows:
        if normalize_firm(row.firm) != firm_key or row.product_root.strip().upper() != root_key:
            continue
        if row.account_name is None:
            firm_row = row
        elif account_key and normalize_account_name(row.account_name) == account_key:
            return Resolution(root_key, row.permitted, SCOPE_ACCOUNT, row.source)
    if firm_row is not None and firm_row.permitted is False:
        return Resolution(root_key, False, SCOPE_FIRM, firm_row.source)
    banned = {(normalize_firm(f), (sym or "").strip().upper()) for f, sym in firm_disallowed}
    if (firm_key, root_key) in banned:
        return Resolution(root_key, False, SCOPE_FIRM_INSTRUMENT_POLICY, SCOPE_FIRM_INSTRUMENT_POLICY)
    if firm_row is not None:
        return Resolution(root_key, True, SCOPE_FIRM, firm_row.source)
    return Resolution(root_key, None, SCOPE_UNKNOWN, None)


def parse_product_not_permissioned(
    native_reason: Optional[str], firm: Optional[str] = None,
) -> Optional[str]:
    """Return the product root named by a Rithmic RMS entitlement reject, else None.

    Only the known entitlement fragment qualifies (via ``is_known_rejection_error``
    plus the exact fragment), so a liquidation-only or data-entitlement reject is
    never learned as a product denial.
    """
    if not isinstance(native_reason, str) or not native_reason.strip():
        return None
    if RITHMIC_PRODUCT_NOT_PERMISSIONED.lower() not in native_reason.lower():
        return None
    if not is_known_rejection_error(native_reason, firm=firm):
        # The fragment is configured for Rithmic firms; an unknown/other firm is
        # still a product reject by text, so fall back to the firm-agnostic check.
        if not is_known_rejection_error(native_reason):
            return None
    match = _ROOT_IN_REJECT.search(native_reason)
    if not match:
        return None
    root = match.group(1).upper()
    return root if _ROOT_SHAPE.match(root) else None


def _text(sql: str) -> object:
    from sqlalchemy import text
    return text(sql)


def _row_value(row: object, name: str) -> object:
    mapping = getattr(row, "_mapping", None)
    if mapping is None or name not in mapping:
        raise RuntimeError(f"product-permission query returned malformed row: missing {name}")
    return mapping[name]


def load_product_permissions(db: object) -> ProductPermissions:
    """Read every entitlement row; a missing table is reported, never treated as clean."""
    present = db.execute(_text(
        "SELECT to_regclass('firm_permitted_products') IS NOT NULL AS present"
    )).fetchone()
    if present is None or not _row_value(present, "present"):
        return ProductPermissions(False, (), "firm_permitted_products table is missing (#2200 migration not applied)")
    rows = db.execute(_text("""
        SELECT firm, account_name, product_root, permitted, source
          FROM firm_permitted_products
    """)).fetchall()
    parsed = []
    for row in rows:
        permitted = _row_value(row, "permitted")
        if not isinstance(permitted, bool):
            raise RuntimeError("firm_permitted_products.permitted is not boolean")
        account = _row_value(row, "account_name")
        parsed.append(ProductPermission(
            firm=str(_row_value(row, "firm")),
            account_name=account if isinstance(account, str) and account.strip() else None,
            product_root=str(_row_value(row, "product_root")).upper(),
            permitted=permitted,
            source=str(_row_value(row, "source")),
        ))
    return ProductPermissions(True, tuple(parsed))


@contextlib.contextmanager
def db_session() -> Iterator[object]:
    """DATABASE_URL when present (operator CLI), else the engine helper (timers)."""
    database_url = os.environ.get("DATABASE_URL", "").strip()
    if database_url:
        from sqlalchemy import create_engine
        url = ("postgresql://" + database_url[len("postgres://"):]
               if database_url.startswith("postgres://") else database_url)
        engine = create_engine(url, pool_pre_ping=True, connect_args={"connect_timeout": 5})
        try:
            with engine.begin() as connection:
                yield connection
        finally:
            engine.dispose()
    else:
        from src.database.connection import get_db
        with get_db() as session:
            yield session
            commit = getattr(session, "commit", None)
            if callable(commit):
                commit()


_REJECTS_SQL = """
    SELECT e.id, e.account, e.instrument, e.native_reason, e.nt_time,
           UPPER(SPLIT_PART(BTRIM(e.instrument), ' ', 1)) AS instrument_root,
           lower(btrim(pfa.firm)) AS firm, pfa.account_name
      FROM nt_order_events e
      JOIN prop_farm_accounts pfa
        ON lower(btrim(pfa.account_name)) = lower(btrim(e.account))
       AND pfa.status NOT IN ('blown', 'closed')
     WHERE e.order_state IN ('Rejected', 'Reject')
       AND e.nt_time >= NOW() - make_interval(hours => :since_hours)
       AND e.native_reason ILIKE '%product code not permissioned%'
     ORDER BY e.nt_time ASC, e.id ASC
"""

# Account-scoped denial. A newer reject overrides an older permit and refreshes
# observed_at/evidence on an already-denied row; an older reject never overrides
# newer evidence (e.g. a later operator permit). "Newly denied" (insert, or a
# flip from permitted) is computed from the prior row, so a refresh never pages.
_UPSERT_SQL = """
    WITH prior AS (
        SELECT permitted FROM firm_permitted_products
         WHERE firm = :firm AND account_name IS NOT NULL
           AND lower(btrim(account_name)) = lower(btrim(:account_name))
           AND product_root = :product_root
    ), upsert AS (
        INSERT INTO firm_permitted_products
            (firm, account_name, product_root, permitted, source, evidence, observed_at)
        VALUES (:firm, :account_name, :product_root, FALSE, 'observed_reject',
                CAST(:evidence AS jsonb), :observed_at)
        ON CONFLICT (firm, (lower(btrim(account_name))), product_root)
            WHERE account_name IS NOT NULL
        DO UPDATE SET permitted = FALSE, source = 'observed_reject',
                      evidence = EXCLUDED.evidence, observed_at = EXCLUDED.observed_at,
                      updated_at = now()
         WHERE firm_permitted_products.observed_at < EXCLUDED.observed_at
        RETURNING id
    )
    SELECT EXISTS (SELECT 1 FROM upsert) AS written,
           COALESCE((SELECT permitted FROM prior), TRUE) AS was_not_denied
"""

_STRATEGIES_SQL = """
    SELECT ls.id
      FROM live_strategies ls
      JOIN winners w ON w.id = ls.winner_id
      JOIN prop_farm_accounts pfa ON pfa.sim_account_id = ls.sim_account_id
     WHERE ls.is_enabled = TRUE AND ls.role = 'live'
       AND pfa.status NOT IN ('blown', 'closed')
       AND lower(btrim(pfa.firm)) = :firm
       AND lower(btrim(pfa.account_name)) = lower(btrim(:account_name))
       AND upper(split_part(btrim(w.instrument_id), '.', 1)) = :product_root
     ORDER BY ls.id
"""


def learn_from_rejects(db: object, since_hours: int, dry_run: bool) -> list[LearnedDenial]:
    """Record account-scoped denials for product-entitlement rejects in the window."""
    if since_hours <= 0:
        raise ValueError("since_hours must be > 0")
    learned: list[LearnedDenial] = []
    seen: set[tuple[str, str, str]] = set()
    rows = db.execute(_text(_REJECTS_SQL), {"since_hours": since_hours}).fetchall()
    firms_by_event: dict[object, set[str]] = {}
    for row in rows:
        firms_by_event.setdefault(_row_value(row, "id"), set()).add(
            normalize_firm(str(_row_value(row, "firm") or "")))
    for row in rows:
        event_id = _row_value(row, "id")
        firm = normalize_firm(str(_row_value(row, "firm") or ""))
        account = str(_row_value(row, "account_name") or "").strip()
        native = _row_value(row, "native_reason")
        if len(firms_by_event[event_id]) != 1:
            print(f"SKIP: nt_order_event {event_id} account={_row_value(row, 'account')} matches "
                  f"active accounts at several firms {sorted(firms_by_event[event_id])} — ambiguous",
                  file=sys.stderr)
            continue
        root = parse_product_not_permissioned(native if isinstance(native, str) else None, firm)
        if not firm or not account or root is None:
            continue
        instrument_root = str(_row_value(row, "instrument_root") or "").strip().upper()
        if instrument_root != root:
            print(f"SKIP: nt_order_event {event_id} reject names {root} but the order instrument "
                  f"is {instrument_root or '?'} — not learned", file=sys.stderr)
            continue
        key = (firm, account.lower(), root)
        nt_time = _row_value(row, "nt_time")
        evidence = {
            "issue": "#2200", "nt_order_event_id": _row_value(row, "id"),
            "account": _row_value(row, "account"), "instrument": _row_value(row, "instrument"),
            "native_error": native,
            "nt_time": nt_time.isoformat() if isinstance(nt_time, datetime) else str(nt_time),
        }
        newly = False
        if not dry_run:
            result = db.execute(_text(_UPSERT_SQL), {
                "firm": firm, "account_name": account, "product_root": root,
                "evidence": json.dumps(evidence, default=str), "observed_at": nt_time,
            }).fetchone()
            newly = bool(result is not None and _row_value(result, "written")
                         and _row_value(result, "was_not_denied"))
        if key in seen and not newly:
            continue
        seen.add(key)
        strategies = tuple(
            str(_row_value(item, "id")) for item in db.execute(
                _text(_STRATEGIES_SQL), {"firm": firm, "account_name": account, "product_root": root},
            ).fetchall()
        )
        learned.append(LearnedDenial(firm, account, root, str(native), nt_time, newly, strategies))
    return learned


def page_new_denials(learned: Sequence[LearnedDenial]) -> int:
    """WARNING-page each newly recorded denial through the notify chokepoint."""
    sent = 0
    for item in learned:
        if not item.newly_denied:
            continue
        strategies = ",".join(item.strategies) or "none enabled"
        message = (
            f"WARNING: product_not_permissioned — {item.firm}/{item.account_name} rejected "
            f"{item.product_root} at the broker ({item.native_reason}); denial recorded. "
            f"Enabled live strategies on this follower+product: {strategies}"
        )
        try:
            from notify import notify
            notify(
                "product_not_permissioned", f"{item.account_name}:{item.product_root}", "WARNING",
                message, source="product_permissions", dedup_minutes=720,
                payload={"firm": item.firm, "account": item.account_name,
                         "product_root": item.product_root, "strategies": list(item.strategies)},
                first_detection=True,
            )
            sent += 1
        except Exception as exc:  # delivery failure must stay visible, not fatal
            print(f"alert delivery failed: {exc}", file=sys.stderr)
    return sent


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="#2200 product entitlement learner.")
    parser.add_argument("--learn", action="store_true", help="record denials from NT RMS rejects")
    parser.add_argument("--since-hours", type=int, default=72)
    parser.add_argument("--dry-run", action="store_true", help="report only; no writes, no pages")
    args = parser.parse_args(argv)
    if not args.learn:
        parser.error("--learn is required")
    try:
        with db_session() as db:
            permissions = load_product_permissions(db)
            if not permissions.available:
                print(f"🚨 ALARM: product-permissions unavailable — {permissions.unavailable_reason}")
                return 2
            learned = learn_from_rejects(db, args.since_hours, args.dry_run)
    except Exception as exc:
        print(f"🚨 ALARM: product-permissions learner failed (fail-closed): {exc}")
        return 2
    for item in learned:
        tag = "NEW-DENIAL" if item.newly_denied else ("DRY-RUN" if args.dry_run else "known")
        print(f"{tag}: {item.firm}/{item.account_name} {item.product_root} "
              f"strategies={','.join(item.strategies) or 'none'} reason={item.native_reason}")
    paged = 0 if args.dry_run else page_new_denials(learned)
    print(f"SUMMARY: rejects={len(learned)} new_denials={sum(i.newly_denied for i in learned)} paged={paged}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
