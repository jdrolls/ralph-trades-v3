#!/usr/bin/env python3
"""Reconcile one open #1616 admission from CrossTrade's lifecycle API.

The only operator input is the durable dispatch id.  Lifecycle JSON is fetched
directly from CrossTrade and verified locally before the typed receipt function
is called; callers cannot provide an evidence string or substitute a payload.
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys

import psycopg2
from psycopg2.extras import Json

from src.crosstrade.auth import CrossTradeAuth
from src.crosstrade.client import CrossTradeClient
from src.live.entry_lifecycle import AdmissionContext, verify_lifecycle


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("dispatch_id")
    args = parser.parse_args()
    dsn = os.environ.get("NT_EVIDENCE_RECONCILER_DATABASE_URL", "").strip()
    if not dsn:
        raise SystemExit("NT_EVIDENCE_RECONCILER_DATABASE_URL is required")
    with psycopg2.connect(dsn, connect_timeout=5) as db:
        with db.cursor() as cur:
            cur.execute(
                """SELECT dispatch_id, account, canonical_contract, requested_action,
                          requested_quantity, custom_order_id, admitted_at
                     FROM public.nt_entry_admissions
                    WHERE dispatch_id = %s AND state = 'open'""", (args.dispatch_id,)
            )
            row = cur.fetchone()
    if row is None:
        raise SystemExit("open admission not found")
    context = AdmissionContext(*row)

    async def read() -> dict:
        client = CrossTradeClient(CrossTradeAuth())
        try:
            return await client.get_order_lifecycle(
                context.account, context.custom_order_id, include_fills=False, limit=200,
            )
        finally:
            await client.close()

    payload = asyncio.run(read())
    receipt = verify_lifecycle(context, payload)
    with psycopg2.connect(dsn, connect_timeout=5) as db:
        with db.cursor() as cur:
            cur.execute(
                """SELECT public.nt_record_entry_lifecycle_receipt(
                    %s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                (receipt.dispatch_id, receipt.account, receipt.custom_order_id,
                 receipt.native_order_id, receipt.canonical_contract, receipt.action,
                 receipt.quantity, receipt.terminal_state, receipt.observed_at,
                 Json(payload)),
            )
            receipt_id = cur.fetchone()[0]
        db.commit()
    print(f"reconciled dispatch={receipt.dispatch_id} receipt={receipt_id} state={receipt.terminal_state}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
