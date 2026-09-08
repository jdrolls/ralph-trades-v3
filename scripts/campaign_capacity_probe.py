#!/usr/bin/env python3
"""Manual, bounded MES bracket traffic on isolated numbered simulation accounts.

Default is read-only planning. Execution requires installed assignment guards,
exact cohort/provider/copier agreement, and an empty MES book on every target.
No live_strategies, account, or execution classification is written. Only bounded
ownership leases and a local run report are written by this operator tool.
"""
from __future__ import annotations
import argparse
import asyncio
import hashlib
import json
import math
import re
import subprocess
import sys
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime, timezone, timedelta
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'engine'), str(ROOT / 'scripts')]
from src.live.stale_tick_detector import canonical_nt_contract
ACCOUNT = re.compile(r'SimRalph-[1-9][0-9]*\Z')
SYMBOL = 'MES'
FAMILY = {'ES', 'MES'}
MAX_SIZE = 100
MAX_DISPATCH_SECONDS = 90
MAX_FILL_SECONDS = 2.0
LOCK_NAMESPACE, LOCK_KEY = 1100, 20260908

class Refusal(RuntimeError):
    pass

def now():
    return datetime.now(timezone.utc)

def require(condition, message):
    if not condition:
        raise Refusal(message)

def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), default=str)

def fingerprint(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()

def broker_scope(rows, accounts, contract):
    require(isinstance(rows, list), 'unreadable broker book')
    selected = []
    for row in rows:
        require(isinstance(row, dict) and isinstance(row.get('account'), str)
                and isinstance(row.get('instrument'), str), 'malformed broker book row')
        if row['account'] in accounts:
            require(bool(canonical_nt_contract(row['instrument'])), 'unparseable contract in cohort broker book')
        if row['account'] in accounts and canonical_nt_contract(row['instrument']) == contract:
            selected.append(row)
    return selected

def assert_copier_isolation(xml, accounts):
    from copier_coverage_reconcile import parse_copier_tabs, normalize_account
    tabs = parse_copier_tabs(xml)
    names = {normalize_account(a) for a in accounts}
    for tab in tabs:
        require(normalize_account(tab.master) not in names, 'probe account is a copier master')
        require(not any(f.on and normalize_account(f.account) in names for f in tab.followers),
                'probe account is an enabled copier follower')
    # A numbered account may occur in an explicitly OFF follower slot. Unknown
    # wrappers/attributes containing it are not accepted as proof of isolation.
    root = ET.fromstring(xml)
    parents = {c: p for p in root.iter() for c in p}
    for node in root.iter():
        for value in node.attrib.values():
            require(normalize_account(value) not in names, 'unknown copier account attribute')
        if not isinstance(node.text, str) or normalize_account(node.text) not in names:
            continue
        parent = parents.get(node)
        grandparent = parents.get(parent)
        require(node.tag == 'account' and parent is not None and re.fullmatch(r'Account\d+', parent.tag)
                and grandparent is not None and grandparent.tag == 'ApexCopierRootNode'
                and (parent.findtext('onoff') or '').strip().lower() == 'false',
                'probe account occurs outside an explicitly disabled copier follower slot')
    return fingerprint(xml)

def choose_cohort(roster, provider, size):
    require(type(size) is int and 1 <= size <= MAX_SIZE, 'probe size out of bounds')
    require(isinstance(provider, list) and provider, 'provider inventory unavailable')
    names = [r.get('name') for r in provider if isinstance(r, dict)]
    require(len(names) == len(provider) and all(isinstance(n, str) and n for n in names)
            and len(set(names)) == len(names), 'malformed or duplicate provider inventory')
    enabled = {r['name'] for r in provider if r.get('status') == 'Enabled'}
    selected = []
    for row in roster:
        if (row['role'] == 'bench' and row['is_active'] is True and ACCOUNT.fullmatch(row['account'])
                and row['account'] in enabled and all(isinstance(v,str) and v for v in row['symbols'])
                and not FAMILY.intersection(row['symbols'])
                and not row['has_non_bench_actor'] and not row['has_canary_actor']):
            selected.append(row)
    selected.sort(key=lambda r: (bool(r['symbols']), r['id']))
    require(len(selected) >= size, f'only {len(selected)} isolated eligible accounts for requested {size}')
    result = selected[:size]
    require(len({r['account'] for r in result}) == size, 'duplicate database broker account identity')
    return result

def entry_evidence(account, dispatch, contract, events, fills):
    # This installed NT/CrossTrade build does not preserve webhook order_id in
    # Order.Name/UserData. Identity comes from exclusive account+contract ownership,
    # pre-dispatch native watermarks, a bounded dispatch interval, and exactly one
    # matching native entry. A second entry is ambiguity, never silently ignored.
    started, completed = dispatch['started_at'], dispatch['completed_at']
    require(isinstance(started,datetime) and isinstance(completed,datetime)
            and started <= completed, 'invalid dispatch interval')
    accepted = [e for e in events if e['account'] == account and canonical_nt_contract(e['instrument']) == contract
                and e['order_state'] == 'Accepted'
                and e['order_action'] == 'Buy' and e['order_type'] == 'Market' and e['quantity'] == 1]
    ids = {e['order_id'] for e in accepted}
    require(len(ids) == 1 and all(ids), 'missing or ambiguous native entry acceptance')
    entry = min(accepted, key=lambda e: e['nt_time'])
    require(started <= entry['nt_time'] <= completed + timedelta(seconds=2), 'native acceptance outside dispatch interval')
    filled_events = [e for e in events if e['account'] == account
                     and canonical_nt_contract(e['instrument']) == contract
                     and e['order_id'] == entry['order_id'] and e['order_state'] == 'Filled']
    require(bool(filled_events) and all(e['quantity'] == 1 and e['order_action'] == 'Buy'
            and e['order_type'] == 'Market' for e in filled_events), 'missing or malformed native Filled order event')
    order_filled_at = min(e['nt_time'] for e in filled_events)
    require(order_filled_at >= entry['nt_time'], 'native Filled order event precedes acceptance')
    native = [f for f in fills if f['account'] == account and canonical_nt_contract(f['instrument']) == contract
              and f['order_id'] == entry['order_id']]
    require(len(native) == 1 and native[0]['quantity'] == 1 and native[0]['side'] == 'Long',
            'missing, partial, or ambiguous native entry fill')
    latency = (native[0]['nt_time'] - entry['nt_time']).total_seconds()
    require(0 <= latency <= MAX_FILL_SECONDS, 'native acceptance-to-fill latency exceeds two seconds')
    price = native[0].get('price')
    require(isinstance(price, (int, float, Decimal)) and not isinstance(price, bool) and math.isfinite(price) and price > 0, 'invalid native entry price')
    return {'account': account, 'identity_basis':'exclusive_account_contract_native_dispatch_window', 'price': float(price), 'order_id': entry['order_id'], 'execution_id': native[0]['execution_id'],
            'execution_row_id': native[0]['id'], 'filled_at': native[0]['nt_time'], 'order_filled_at': order_filled_at, 'fill_latency_ms': latency * 1000}

def protective_evidence(entry, contract, events):
    relevant = [e for e in events if e['account'] == entry['account'] and canonical_nt_contract(e['instrument']) == contract]
    require(not any(e['order_state'] == 'Rejected' for e in relevant), 'native order rejection')
    children = [e for e in relevant if e['order_action'] == 'Sell']
    # Compare OrderUpdate chronology within that stream. The separately exported
    # execution timestamp may follow protective initialization despite the native
    # order already being Filled; do not confuse callback timestamps with causality.
    require(all(e['quantity'] == 1 and e.get('order_id') and e.get('oco_id')
                and e['nt_time'] >= entry['order_filled_at'] for e in children), 'malformed protective child')
    ids = {e['order_id'] for e in children}
    require(len(ids) == 2, 'expected exactly two native protective orders')
    accepted = []
    for order_id in ids:
        rows = [e for e in children if e['order_id'] == order_id]
        require(len({(e['order_type'],e['oco_id']) for e in rows}) == 1, 'protective identity changed')
        live = [e for e in rows if e['order_state'] in {'Accepted','Working'}]
        require(bool(live), 'protective order was never accepted or working')
        accepted.append(max(live,key=lambda e:e['id']))
    require(len({e['oco_id'] for e in accepted}) == 1, 'protective OCO mismatch')
    limits = [e for e in accepted if e['order_type'] == 'Limit']
    stops = [e for e in accepted if e['order_type'] == 'StopMarket']
    require(len(limits) == len(stops) == 1, 'expected one limit and one stop market')
    tp, sl = entry['price'] + 2.5, entry['price'] - 2.5  # MES: ten quarter-point ticks.
    require(limits[0].get('limit_price') == tp and stops[0].get('stop_price') == sl,
            'protective prices differ from requested ten-tick bracket')
    return {'account':entry['account'],'oco_id':accepted[0]['oco_id'],
            'tp_order_id':limits[0]['order_id'],'sl_order_id':stops[0]['order_id'],
            'tp_price':tp,'sl_price':sl}

def read_copier():
    result = subprocess.run(['ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=10', 'nt-windows',
        "Get-Content -Raw 'C:\\Users\\Administrator\\Documents\\NinjaTrader 8\\workspaces\\CopyTrading.xml'"],
        capture_output=True, text=True, check=True, timeout=30)
    return result.stdout

def query(conn, sql, params=None):
    from sqlalchemy import text
    result = conn.execute(text(sql), params or {})
    return list(result.mappings()) if result.returns_rows else []

def read_roster(conn):
    return [dict(r) for r in query(conn, """
      SELECT sa.id,COALESCE(sa.broker_account_name,sa.name) AS account,sa.role,sa.is_active,
        COALESCE(array_agg(DISTINCT i.symbol) FILTER (WHERE ls.is_enabled),ARRAY[]::text[]) AS symbols,
        COALESCE(bool_or(ls.role <> 'bench') FILTER (WHERE ls.is_enabled),false) AS has_non_bench_actor,
        COALESCE(bool_or(COALESCE(ls.executor_revision,'unknown') <> 'stable') FILTER (WHERE ls.is_enabled),false) AS has_canary_actor
      FROM sim_accounts sa LEFT JOIN live_strategies ls ON ls.sim_account_id=sa.id
      LEFT JOIN winners w ON w.id=ls.winner_id LEFT JOIN instruments i ON i.id=w.instrument_id
      GROUP BY sa.id ORDER BY sa.id
    """)]

def persist_report(path, report):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(report, indent=2, default=str) + '\n')
    temporary.replace(path)

async def exercise(conn, client, trader, cohort, contract, report, output):
    accounts = [r['account'] for r in cohort]
    require(all(ACCOUNT.fullmatch(a) for a in accounts), 'non-simulation account')
    copier_hash = assert_copier_isolation(await asyncio.to_thread(read_copier), accounts)
    async def snapshot():
        p, o = await asyncio.gather(
            asyncio.wait_for(client.get_positions(raise_on_degraded=True), 15),
            asyncio.wait_for(client.get_orders(raise_on_degraded=True), 15))
        return broker_scope(p, accounts, contract), broker_scope(o, accounts, contract)
    positions, orders = await snapshot()
    require(not positions and not orders, 'probe contract is not flat with zero working orders')
    conn.commit()
    guards = query(conn, "SELECT tgname FROM pg_trigger WHERE ((tgname='campaign_capacity_probe_assignment_guard' AND tgrelid='public.live_strategies'::regclass AND tgfoid='public.guard_campaign_capacity_probe_assignment()'::regprocedure) OR (tgname='campaign_capacity_probe_account_guard' AND tgrelid='public.sim_accounts'::regclass AND tgfoid='public.guard_campaign_capacity_probe_account()'::regprocedure)) AND tgenabled='O' AND NOT tgisinternal")
    require(len(guards) == 2, 'reviewed database probe guards are not installed')
    # Parent locks serialize with both assignment guards. No row locks span broker I/O.
    query(conn, 'SELECT id FROM sim_accounts WHERE id=ANY(:ids) ORDER BY id FOR UPDATE', {'ids': [r['id'] for r in cohort]})
    refreshed = {r['id']: r for r in read_roster(conn)}
    require(all(refreshed.get(r['id']) == r for r in cohort), 'cohort changed during acquisition')
    outstanding = query(conn, 'SELECT run_id FROM copy_path_canary_leases WHERE account=ANY(:accounts) AND released_at IS NULL AND expires_at>clock_timestamp()', {'accounts': accounts})
    require(not outstanding, 'account already has canary ownership')
    run_prefix = 'capacity-probe:' + report['run_id'] + ':'
    for account in accounts:
        query(conn, """INSERT INTO copy_path_canary_leases(run_id,account,symbol_root,expires_at)
            VALUES(:run,:account,'MES',NOW()+interval '10 minutes') RETURNING run_id""",
            {'run': run_prefix + account, 'account': account})
    conn.commit()
    watermark = query(conn, 'SELECT (SELECT COALESCE(max(id),0) FROM nt_order_events) AS event_id,(SELECT COALESCE(max(id),0) FROM nt_executions) AS fill_id')[0]
    report['watermarks'] = dict(watermark)
    report['copier_sha256'] = copier_hash
    report['dispatches'] = []
    report['cleanup'] = 'pending'
    persist_report(output, report)
    semaphore = asyncio.Semaphore(4)
    failed = asyncio.Event()
    async def dispatch(account):
        async with semaphore:
            if failed.is_set():
                return
            marker = 'capacity-probe-' + report['run_id'] + '-' + account
            record = {'account': account, 'marker': marker, 'started_at': now()}
            report['dispatches'].append(record)
            persist_report(output, report)  # Crash recovery knows every possibly sent account.
            try:
                result = await asyncio.wait_for(trader.place_bracket(account_name=account,
                    instrument_id='MES.v.0', action='Buy', quantity=1, tp_ticks=10, sl_ticks=10, order_id=marker), 15)
                record['status'] = result.status
                record['completed_at'] = now()
                require(not result.error and result.status in {'Sent','Working','Filled'}, 'bracket rejected or outcome unknown')
            except BaseException:
                failed.set()
                raise
    try:
        # Wait for ALL in-flight requests even after one fails; cleanup must never
        # race an entry task that can still submit another order.
        tasks = [asyncio.create_task(dispatch(a)) for a in accounts]
        try:
            results = await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), MAX_DISPATCH_SECONDS)
        finally:
            for task in tasks:
                if not task.done(): task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        require(not any(isinstance(r, BaseException) for r in results), 'one or more bracket outcomes failed; no retry')
        require(len(report['dispatches']) == len(accounts), 'incomplete dispatch cohort')
        deadline = asyncio.get_running_loop().time() + 20
        last_error = None
        while asyncio.get_running_loop().time() < deadline:
            events = query(conn, 'SELECT * FROM nt_order_events WHERE id>:id AND account=ANY(:accounts)',
                           {'id': watermark['event_id'], 'accounts': accounts, 'contract': contract})
            fills = query(conn, 'SELECT * FROM nt_executions WHERE id>:id AND account=ANY(:accounts)',
                          {'id': watermark['fill_id'], 'accounts': accounts, 'contract': contract})
            try:
                report['entries'] = [entry_evidence(d['account'],d,contract,events,fills) for d in report['dispatches']]
                report['protective_orders'] = [protective_evidence(e,contract,events) for e in report['entries']]
                break
            except Refusal as error:
                last_error = error
                await asyncio.sleep(.5)
        require(len(report.get('entries', [])) == len(accounts), str(last_error or 'entry evidence unavailable'))
        require(len(report.get('protective_orders', [])) == len(accounts), str(last_error or 'protective evidence unavailable'))
        require(assert_copier_isolation(await asyncio.to_thread(read_copier), accounts) == copier_hash, 'copier changed during probe')
        refreshed = {r['id']: r for r in read_roster(conn)}
        require(all(refreshed.get(r['id']) == r for r in cohort), 'account roster changed during probe')
    finally:
        cleanup_errors = []
        sent = [d['account'] for d in report['dispatches']]
        async def close(account):
            async with semaphore:
                # Exact instrument only; never flatten_account or any copier master.
                try:
                    require(await asyncio.wait_for(trader.flatten_position(account,'MES.v.0'),15), 'position close rejected')
                    # Do not cancel after closeposition: that cancels the closing
                    # market order itself. Native OCO teardown + the strict empty
                    # book check must finish before success; leftovers fail loud.
                except Exception as error:
                    cleanup_errors.append({'account': account, 'error': str(error)})
        cleanup_tasks = [asyncio.create_task(close(a)) for a in sent]
        try:
            await asyncio.wait_for(asyncio.gather(*cleanup_tasks), 90)
        except Exception as error:
            cleanup_errors.append({'error': str(error) or 'cleanup deadline exceeded'})
        finally:
            for task in cleanup_tasks:
                if not task.done(): task.cancel()
            await asyncio.gather(*cleanup_tasks, return_exceptions=True)
        try:
            for _ in range(20):
                positions, orders = await snapshot()
                if not positions and not orders:
                    await asyncio.sleep(2)
                    positions, orders = await snapshot()
                    if not positions and not orders: break
                await asyncio.sleep(.5)
            require(not positions and not orders, 'probe book remains non-flat or has working orders')
            require(not cleanup_errors, 'cleanup calls failed')
            inventory = await asyncio.wait_for(client.get_accounts(),15)
            require(isinstance(inventory,list) and all(
                sum(isinstance(row,dict) and row.get('name')==a and row.get('status')=='Enabled'
                    for row in inventory)==1 for a in accounts), 'cohort account vanished or became unavailable')
            report['cleanup'] = 'flat_zero_orders_confirmed_twice'
        except Exception as error:
            report['cleanup'] = 'failed'
            report['cleanup_error'] = str(error)
        report['cleanup_errors'] = cleanup_errors
        # Guard expiry is bounded; release our exact leases only after confirmed flat.
        settled = len(report.get('entries', [])) == len(report['dispatches'])
        report['entry_settlement_proven'] = settled
        if report['cleanup'] == 'flat_zero_orders_confirmed_twice' and settled:
            query(conn, "UPDATE copy_path_canary_leases SET released_at=clock_timestamp(),release_note='capacity probe flat and zero orders' WHERE run_id=ANY(:runs) RETURNING run_id", {'runs':[run_prefix+a for a in accounts]})
            conn.commit()
        persist_report(output, report)
        require(report['cleanup'] == 'flat_zero_orders_confirmed_twice', 'probe cleanup is not proven; inspect report')
    require(report['entry_settlement_proven'], 'native entry settlement is not proven; leases remain bounded until expiry')
    deadline = asyncio.get_running_loop().time() + 20
    while True:
        fills = query(conn, 'SELECT * FROM nt_executions WHERE id>:id AND account=ANY(:accounts)',
                      {'id': watermark['fill_id'], 'accounts': accounts, 'contract': contract})
        round_trips = []
        for account in accounts:
            native = [f for f in fills if f['account']==account and canonical_nt_contract(f['instrument'])==contract]
            longs = [f for f in native if f['side']=='Long' and f['quantity']==1]
            shorts = [f for f in native if f['side']=='Short' and f['quantity']==1]
            if len(native)==2 and len(longs)==len(shorts)==1 and shorts[0]['nt_time']>=longs[0]['nt_time']:
                round_trips.append({'account':account,'entry_id':longs[0]['id'],'exit_id':shorts[0]['id']})
        if len(round_trips)==len(accounts):
            report['round_trips']=round_trips
            break
        require(asyncio.get_running_loop().time()<deadline, 'native round-trip evidence is incomplete or ambiguous')
        await asyncio.sleep(.5)
    report['result'] = 'pass'

async def run(size, execute, output):
    from src.database.connection import sync_engine
    from src.crosstrade.client import CrossTradeClient
    from src.crosstrade.trading import CrossTradeTrader, _instrument_for_nt
    source = subprocess.check_output(['git','-C',str(ROOT),'rev-parse','HEAD'],text=True).strip()
    require(not subprocess.check_output(['git','-C',str(ROOT),'status','--porcelain','--untracked-files=no'],text=True), 'tracked source must be clean')
    report = {'schema':'campaign-capacity-probe/v1','run_id':uuid.uuid4().hex,'source_commit':source,
              'started_at':now(),'size':size,'execute':execute,'contract':_instrument_for_nt('MES.v.0'),'result':'pending'}
    client = CrossTradeClient()
    try:
        with sync_engine.connect() as conn:
            query(conn, "SET statement_timeout='10s'")
            query(conn, "SET lock_timeout='3s'")
            require(query(conn,'SELECT pg_try_advisory_lock(:n,:k) AS acquired',{'n':LOCK_NAMESPACE,'k':LOCK_KEY})[0]['acquired'], 'another capacity probe is running')
            try:
                cohort = choose_cohort(read_roster(conn), await asyncio.wait_for(client.get_accounts(),15), size)
                report['cohort'] = cohort
                report['copier_sha256'] = assert_copier_isolation(await asyncio.to_thread(read_copier),[r['account'] for r in cohort])
                if execute:
                    await exercise(conn,client,CrossTradeTrader(client),cohort,report['contract'],report,output)
                else:
                    report['result'] = 'plan_only'
            finally:
                conn.rollback()
                require(query(conn,'SELECT pg_advisory_unlock(:n,:k) AS released',{'n':LOCK_NAMESPACE,'k':LOCK_KEY})[0]['released'], 'probe ownership unlock was not acknowledged')
                conn.commit()
    except Exception as error:
        report['result']='failed'
        report['error']=str(error)
    finally:
        await client.close()
        report['finished_at']=now()
        persist_report(output,report)
    print(canonical(report),flush=True)
    return 0 if report['result'] in {'pass','plan_only'} else 1

if __name__ == '__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--size',type=int,required=True)
    parser.add_argument('--execute',action='store_true')
    parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args()
    raise SystemExit(asyncio.run(run(args.size,args.execute,args.output)))
