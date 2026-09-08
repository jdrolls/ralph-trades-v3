#!/usr/bin/env python3
"""Read-only native provider fetch, then one authenticated typed DB receipt.

Requires PYTHONPATH=engine, configured Tradovate auth and the independent
NT_EVIDENCE_RECONCILER_DATABASE_URL. No payload or terminal flag CLI argument.
"""
import argparse
import asyncio
import os

import psycopg2
from psycopg2.extras import Json

from src.live.tradovate_entry_lifecycle import TradovateAdmissionContext, read_tradovate_lifecycle
from src.tradovate.client import TradovateClient


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('dispatch_id')
    args = parser.parse_args()
    dsn = os.environ.get('NT_EVIDENCE_RECONCILER_DATABASE_URL', '').strip()
    if not dsn:
        raise SystemExit('NT_EVIDENCE_RECONCILER_DATABASE_URL is required')
    db = psycopg2.connect(dsn, connect_timeout=5)
    try:
        with db.cursor() as cur:
            cur.execute('''SELECT dispatch_id,custom_order_id,native_account_id,native_contract_id,
                       requested_action,requested_quantity,entry_kind,admitted_at
                    FROM public.nt_entry_admissions WHERE dispatch_id=%s AND state='open' AND provider='tradovate' ''', (args.dispatch_id,))
            row = cur.fetchone()
        db.commit()
        if row is None:
            raise SystemExit('open Tradovate admission not found')
        context = TradovateAdmissionContext(*row)

        async def read():
            client = TradovateClient()
            try:
                return await read_tradovate_lifecycle(client, context)
            finally:
                await client.close()

        payload, observed = asyncio.run(read())
        with db.cursor() as cur:
            cur.execute('SELECT public.nt_record_tradovate_entry_receipt(%s,%s,%s)',
                        (context.dispatch_id, observed, Json(payload)))
            receipt = cur.fetchone()[0]
        db.commit()
    except BaseException:
        db.rollback()
        raise
    finally:
        db.close()
    print(f'reconciled dispatch={context.dispatch_id} receipt={receipt}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
