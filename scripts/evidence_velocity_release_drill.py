#!/usr/bin/env python3
"""Owner-operated, one-seat release/restore canary. Never places broker orders.

This proves a non-expanding allocator configuration change, NOT fleet expansion
capacity or the #1100 executor-order canary. Default is read-only preflight.
"""
from __future__ import annotations
import argparse
import asyncio
import copy
import hashlib
import json
import os
import pwd
import re
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'engine'))
import psycopg2
from psycopg2.extras import Json, RealDictCursor

CAPACITY_CHECK = 'configured_capacity_within_measured_safe_ceiling'
CHECKS = {CAPACITY_CHECK, 'daily_producers_and_controller_fresh',
    'allocator_planned_writes_equal_applied_writes', 'nt_crosstrade_ralph_account_namespace_reconciled',
    'canary_expected_commit_and_canary_first_verified', 'daily_digest_delivered_within_26h',
    'certificate_grants_backed_by_current_fingerprint_evidence',
    'activation_transitions_record_required_evidence', 'declared_timers_enabled_on_this_box'}
MODE = 'controller_bounded_write'


def scope_gate(receipt, now):
    if not receipt or receipt['status'] not in ('healthy', 'degraded'):
        raise RuntimeError('missing or malformed reverse-check receipt')
    age = (now - receipt['run_at']).total_seconds() / 3600
    if not -5/60 <= age <= 26:
        raise RuntimeError('stale or future reverse-check receipt')
    checks = receipt['checks']
    if not isinstance(checks, list) or len(checks) != len(CHECKS) or {c.get('id') for c in checks} != CHECKS:
        raise RuntimeError('incomplete or duplicate reverse checks')
    if any(c.get('blocking') is not True or type(c.get('ok')) is not bool for c in checks):
        raise RuntimeError('malformed reverse checks')
    failed = [c['id'] for c in checks if not c['ok']]
    if receipt['status'] != ('degraded' if failed else 'healthy'):
        raise RuntimeError('reverse-check status disagrees with its checks')
    if any(c != CAPACITY_CHECK for c in failed):
        raise RuntimeError(f'non-capacity SLO failures: {failed}')
    return {'available': True, 'source': 'evidence_velocity_campaign_reverse_check_results',
        'receipt_id': receipt['id'], 'run_at': receipt['run_at'].isoformat(), 'age_hours': age,
        'status': receipt['status'], 'failing_checks': failed, 'reason': 'ok'}


def inventory(cur):
    cur.execute("SELECT id,winner_id::text,sim_account_id,role FROM live_strategies WHERE is_enabled ORDER BY id")
    return [dict(r) for r in cur.fetchall()]


def assert_release_capacity(before, after, seat):
    expected = [r for r in before if r['id'] != seat]
    if len(expected) != len(before)-1 or after != expected:
        raise RuntimeError('release changed more than the exact selected seat inventory')


def query(cur, sql, args=()):
    cur.execute(sql, args)
    return cur.fetchone()


def audit(cur):
    row = dict(query(cur, 'SELECT * FROM audit_evidence_velocity_allocator()'))
    if len(row) != 7 or any(v != 0 for v in row.values()):
        raise RuntimeError(f'allocator inverse audit not zero: {row}')
    return row


def journal_witness(text, seat, kind):
    # Demand the completed reload after the exact change, not only its intent log.
    seen = None
    for line in text.splitlines():
        m = re.search(r'strategy_change_detected: added=(none|\[[\d, ]*\]) removed=(none|\[[\d, ]*\])', line)
        if m:
            values = m.group(1 if kind == 'added' else 2)
            seen = line if values != 'none' and seat in json.loads(values) else None
        if seen and 'strategies_reloaded:' in line:
            return [seen, line]
    return None


# A production evaluation cycle took over five minutes on 2026-09-08.
# Observe completion for a bounded ten minutes; never substitute elapsed time
# for the exact-seat change followed by a completed reload witness (#1145).
def wait_reload(seat, kind, since, timeout=600):
    deadline = time.monotonic()+timeout
    while time.monotonic() < deadline:
        subprocess.run(['systemctl','is-active','--quiet','ralph-live.service'], check=True, timeout=10)
        r = subprocess.run(['journalctl','-u','ralph-live.service','--since',since,'-o','cat','--no-pager'],
            check=True, capture_output=True, text=True, timeout=15)
        witness = journal_witness(r.stdout, seat, kind)
        if witness:
            return witness
        time.sleep(5)
    raise RuntimeError(f'executor did not complete {kind} reload for seat {seat}')


async def broker_flat(account, *, preserve_orders=False):
    # Existing client performs strict provider reads; no order/flatten method is used.
    from src.crosstrade.client import CrossTradeClient
    from src.crosstrade.trading import CrossTradeTrader
    trader = CrossTradeTrader(CrossTradeClient())
    try:
        positions, orders = await asyncio.wait_for(asyncio.gather(
            trader.get_positions(account_name=None, raise_on_degraded=True),
            trader.get_orders(account_name=None, raise_on_degraded=True)), timeout=40)
        if not isinstance(positions,list) or not isinstance(orders,list):
            raise RuntimeError('malformed provider inventory')
        for p in positions:
            if not isinstance(getattr(p,'account_name',None),str):
                raise RuntimeError('unattributed broker position')
            if p.account_name == account and p.net_pos != 0:
                raise RuntimeError('selected simulation account has broker exposure')
        for o in orders:
            if not isinstance(o,dict) or not isinstance(o.get('account'),str):
                raise RuntimeError('unattributed broker order')
            if o['account'] == account and not preserve_orders:
                raise RuntimeError('selected simulation account has a working broker order')
        pending = sorted([{'id':o['id'],'instrument':o['instrument'],'state':o['orderState'],'quantity':o['quantity'],'filled':o['filled']} for o in orders if o['account']==account],key=lambda o:o['id'])
        return {'account': account, 'positions': 0, 'working_orders': len(pending), 'pending':pending, 'checked_at': datetime.now(timezone.utc).isoformat()}
    finally:
        await trader.client.close()


def preflight(cur, source_id, seat, expected_hash):
    source = query(cur, 'SELECT * FROM evidence_velocity_plans WHERE id=%s', (source_id,))
    now = query(cur, 'SELECT clock_timestamp() AS now')['now']
    if not source or source['plan_hash'] != expected_hash or source['mode'] != 'observe' or source['applied_at'] is not None:
        raise RuntimeError('source plan identity/mode changed')
    if not 0 <= (now-source['input_as_of']).total_seconds() <= 26*3600 or source['body'].get('freshness') != {'fresh':True,'blockers':[]}:
        raise RuntimeError('source plan is not fresh')
    query(cur, 'SELECT assert_evidence_velocity_plan_body_valid(%s)', (Json(source['body']),))
    selected = [a for a in source['body']['actions'] if a['live_strategy_id']==seat and a['disposition']=='release_certified' and a['classification']=='certified']
    if len(selected) != 1:
        raise RuntimeError('seat is not an exact certified-release proposal')
    row = query(cur, """SELECT ls.*,COALESCE(sa.broker_account_name,sa.name) AS account,sa.is_active
        FROM live_strategies ls JOIN sim_accounts sa ON sa.id=ls.sim_account_id
        WHERE ls.id=%s AND ls.role='bench' AND ls.is_enabled AND sa.role='bench' AND sa.environment='sim'""", (seat,))
    if not row or not row['is_active'] or not re.fullmatch(r'SimRalph-[0-9]+',row['account']):
        raise RuntimeError('seat is not an enabled numbered simulation bench')
    if query(cur, 'SELECT count(*) n FROM prop_farm_accounts WHERE sim_account_id=%s',(row['sim_account_id'],))['n']:
        raise RuntimeError('simulation account has a prop-farm link')
    if query(cur, 'SELECT count(*) n FROM live_positions WHERE live_strategy_id=%s AND closed_at IS NULL',(seat,))['n']:
        raise RuntimeError('seat has an open position')
    cur.execute('SELECT mode,stage,enabled FROM campaign_activation_modes ORDER BY stage')
    modes = [dict(r) for r in cur.fetchall()]
    if len(modes)!=10 or any(r['enabled'] != (r['stage']<=2) for r in modes):
        raise RuntimeError('requires exact observe-only activation baseline')
    receipt = query(cur, 'SELECT id,status,run_at,checks FROM evidence_velocity_campaign_reverse_check_results ORDER BY run_at DESC,id DESC LIMIT 1')
    slo = scope_gate(receipt,now)
    return source,selected[0],row,modes,slo,audit(cur),inventory(cur)


def transition(cur, enabled, actor, states, slo, linked=None):
    reason = 'one-seat non-expanding certified-release configuration canary; broader capacity remains unproven'
    snapshot = {**slo,'acknowledged':{'actor':actor,'reason':reason,'blockers':slo['failing_checks']}}
    evidence = {'captured_at':datetime.now(timezone.utc).isoformat(),'states_before':states,
        'campaign_health':{'scope':'release_restore_one_existing_seat','new_orders':0},'slo_snapshot':snapshot}
    return query(cur, 'SELECT * FROM set_campaign_activation_mode(%s,%s,%s,%s,%s,%s,%s)',
        (MODE,enabled,actor,reason,'rollback_evidence_velocity_action for the exact drill action; activation ends disabled in the same transaction',Json(evidence),linked))


def apply(cur, source_id, seat, expected_hash, actor, run_id):
    # Keep every authority transition transaction-local; concurrent controllers see stage 2.
    cur.execute("SET LOCAL lock_timeout='5s'; SET LOCAL statement_timeout='30s'")
    cur.execute('SELECT pg_advisory_xact_lock(1163218054); SELECT pg_advisory_xact_lock(1163218053)')
    source,action,row,modes,slo,baseline_audit,before = preflight(cur,source_id,seat,expected_hash)
    body = copy.deepcopy(source['body'])
    body['operator_release_drill']={'source_plan_id':source_id,'run_id':run_id,'seat':seat,'actor':actor,'baseline_inventory':before}
    digest=hashlib.sha256(json.dumps(body,sort_keys=True,separators=(',',':')).encode()).hexdigest()
    plan = query(cur, "INSERT INTO evidence_velocity_plans(plan_hash,mode,input_as_of,body) VALUES(%s,'bounded_write',%s,%s) RETURNING id",(digest,source['input_as_of'],Json(body)))['id']
    for a in body['actions']:
        cur.execute('INSERT INTO evidence_velocity_actions(plan_id,action_key,disposition,live_strategy_id,winner_id,fingerprint,payload) VALUES(%s,%s,%s,%s,%s,%s,%s)',
            (plan,a['key'],a['disposition'],a['live_strategy_id'],a['winner_id'],a['fingerprint'],Json(a)))
    pause=query(cur,'SELECT * FROM pause_campaign_activation_controller(%s,%s)',(actor,'one-seat release drill'))['pause_token']
    cur.execute("SELECT set_config('campaign.activation_pause_token',%s,true)",(pause,))
    enable=transition(cur,True,actor,modes,slo)
    cur.execute('SELECT resume_campaign_activation_controller(%s,%s)',(pause,actor))
    lease=str(uuid.uuid4())
    cur.execute('SELECT acquire_campaign_activation_controller_run(%s,%s,%s)',('bounded_write',run_id,lease))
    cur.execute("SELECT set_config('campaign.controller_lease_token',%s,true)",(lease,))
    cur.execute('SELECT bind_campaign_activation_controller_run(%s,%s)',(lease,plan))
    result=query(cur,'SELECT * FROM apply_evidence_velocity_release(%s,%s)',(plan,action['key']))
    if result['applied'] is not True:
        raise RuntimeError(f'release refused: {result["detail"]}')
    after=inventory(cur);assert_release_capacity(before,after,seat);after_audit=audit(cur)
    cur.execute('SELECT release_campaign_activation_controller_run(%s)',(lease,))
    pause=query(cur,'SELECT * FROM pause_campaign_activation_controller(%s,%s)',(actor,'end transaction-local authority'))['pause_token']
    cur.execute("SELECT set_config('campaign.activation_pause_token',%s,true)",(pause,))
    cur.execute('SELECT mode,stage,enabled FROM campaign_activation_modes ORDER BY stage');armed=[dict(r) for r in cur.fetchall()]
    disable=transition(cur,False,actor,armed,slo,enable['transition_id'])
    cur.execute('SELECT resume_campaign_activation_controller(%s,%s)',(pause,actor))
    cur.execute('SELECT mode,stage,enabled FROM campaign_activation_modes ORDER BY stage')
    if [dict(r) for r in cur.fetchall()] != modes:
        raise RuntimeError('activation baseline not restored')
    return {'scope':'one-seat-release-restore','new_orders':0,'plan_id':plan,'source_plan_id':source_id,'seat':seat,'action_key':action['key'],
        'account':row['account'],'run_id':run_id,'baseline_inventory':before,'released_inventory':after,
        'baseline_audit':baseline_audit,'released_audit':after_audit,'enable_transition':dict(enable),'disable_transition':dict(disable)}


def rollback_in_transaction(cur, plan, key):
    cur.execute("SET LOCAL lock_timeout='5s'; SET LOCAL statement_timeout='30s'")
    r=query(cur,'SELECT * FROM rollback_evidence_velocity_action(%s,%s)',(plan,key))
    if r['rolled_back'] is not True and r['detail'] != 'idempotent: already rolled back':
        raise RuntimeError(f'rollback refused: {r["detail"]}')
    return {'result':dict(r),'audit':audit(cur),'inventory':inventory(cur)}


def rollback(conn, plan, key):
    with conn,conn.cursor() as cur:
        return rollback_in_transaction(cur,plan,key)


def recovery_proof(cur, plan):
    # Recovery attests restoration, never a passed canary or a historical broker read.
    row=query(cur,"""SELECT p.body->'operator_release_drill' meta,
        a.old_live_strategy_id seat,a.rolled_back_at,
        COALESCE(sa.broker_account_name,sa.name) account,
        en.id enable_id,de.id disable_id
        FROM evidence_velocity_plans p
        JOIN evidence_velocity_applied_actions a ON a.plan_id=p.id
        JOIN sim_accounts sa ON sa.id=a.old_sim_account_id
        JOIN campaign_activation_transitions en ON en.transitioned_at=p.generated_at
          AND en.actor=p.body->'operator_release_drill'->>'actor'
          AND en.mode='controller_bounded_write' AND en.new_enabled
        JOIN campaign_activation_transitions de ON de.rolled_back_from=en.id
        WHERE p.id=%s AND a.rolled_back_at IS NOT NULL""",(plan,))
    if not row:raise RuntimeError('restored drill/authority pair absent')
    baseline=row['meta']['baseline_inventory']
    restored={'inventory':inventory(cur),'audit':audit(cur)}
    if restored['inventory']!=baseline:raise RuntimeError('recovery inventory differs from baseline')
    return {'scope':'restored-only','outcome':'recovered_not_passed','new_orders':0,
        'plan_id':plan,'seat':row['seat'],'account':row['account'],
        'baseline_inventory':baseline,'released_inventory':[r for r in baseline if r['id']!=row['seat']],
        'released_inventory_basis':'reconstructed from guarded action ledger, not a new observation',
        'restored':restored,'restored_since':row['rolled_back_at'].isoformat(),
        'enable_transition':{'transition_id':row['enable_id']},'disable_transition':{'transition_id':row['disable_id']}}


def connect_owner(args):
    if args.local_owner:
        uid=os.geteuid()
        if uid!=0:raise RuntimeError('--local-owner requires root')
        try:
            os.seteuid(pwd.getpwnam('postgres').pw_uid)
            conn=psycopg2.connect(dbname='ralph',user='postgres',host='/var/run/postgresql',cursor_factory=RealDictCursor)
        finally:os.seteuid(uid)
    else:
        conn=psycopg2.connect(os.environ['DATABASE_URL'],cursor_factory=RealDictCursor)
    try:
        with conn,conn.cursor() as cur:
            identity=query(cur,"SELECT current_database() database,current_user=pg_get_userbyid(datdba) owner,(pg_control_system()).system_identifier::text cluster FROM pg_database WHERE datname=current_database()")
            if not identity['owner'] or identity['cluster']!=args.expected_cluster or identity['database']!=args.expected_database:raise RuntimeError('owner/cluster identity mismatch')
    except BaseException:
        conn.close();raise
    return conn


def verify_shadow(args):
    env=os.environ.copy()
    env['NODE_PATH']=str(ROOT/'api'/'node_modules')
    env.update(DRILL_LOCAL_OWNER='1' if args.local_owner else '0',
        DRILL_EXPECTED_CLUSTER=args.expected_cluster,DRILL_EXPECTED_DATABASE=args.expected_database)
    code="""
      import postgres from './api/node_modules/postgres/src/index.js';
      import {loadPersistedPlans,loadRthSessionDates,evaluateShadowGate} from './scripts/evidence_velocity_shadow_gate.ts';
      const sql=process.env.DRILL_LOCAL_OWNER==='1'
        ? postgres({host:'/var/run/postgresql',username:'postgres',database:'ralph',max:1})
        : postgres(process.env.DATABASE_URL,{max:1});
      try {
        const [identity]=await sql`SELECT current_database() db,(pg_control_system()).system_identifier::text cluster`;
        if(identity.db!==process.env.DRILL_EXPECTED_DATABASE || identity.cluster!==process.env.DRILL_EXPECTED_CLUSTER) throw Error('shadow database identity mismatch');
        const now=new Date().toISOString();
        const gate=evaluateShadowGate(await loadPersistedPlans(sql,now,30),await loadRthSessionDates(sql,now,30),now);
        if(!gate.gate_met) throw Error('shadow gate not met');
        console.log(JSON.stringify({gate_met:gate.gate_met,clean_sessions:gate.clean_sessions,required_sessions:gate.required_sessions}));
      } finally {await sql.end();}
    """
    # Give only this child the checkout group so it can traverse the owner's
    # private home; PostgreSQL peer authentication still uses the postgres UID.
    kwargs={'user':'postgres','group':os.stat(ROOT).st_gid,'extra_groups':[]} if args.local_owner else {}
    r=subprocess.run([os.environ.get('BUN_BIN','bun'),'-e',code],cwd=ROOT,env=env,
        check=True,capture_output=True,text=True,timeout=60,**kwargs)
    return json.loads(r.stdout)


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--source-plan',type=int,required=True);p.add_argument('--seat',type=int,required=True)
    p.add_argument('--source-hash',required=True);p.add_argument('--expected-cluster',required=True)
    p.add_argument('--expected-database',default='ralph');p.add_argument('--actor',required=True);p.add_argument('--execute',action='store_true')
    p.add_argument('--finalize-restored',action='store_true');p.add_argument('--transaction-only',action='store_true');p.add_argument('--local-owner',action='store_true');p.add_argument('--recover-plan',type=int)
    args=p.parse_args()
    if not args.actor.strip():raise RuntimeError('actor required')
    if args.finalize_restored and not args.recover_plan:raise RuntimeError('--finalize-restored requires --recover-plan')
    conn=connect_owner(args)
    try:
        with conn,conn.cursor() as cur:
            if args.recover_plan:
                recovered=query(cur,"""SELECT a.action_key FROM evidence_velocity_plans p
                    JOIN evidence_velocity_plans s ON s.id=(p.body->'operator_release_drill'->>'source_plan_id')::bigint
                    JOIN evidence_velocity_applied_actions l ON l.plan_id=p.id
                    JOIN evidence_velocity_actions a ON a.id=l.action_id
                    WHERE p.id=%s AND s.id=%s AND s.plan_hash=%s AND l.old_live_strategy_id=%s
                    AND l.action_kind='release_certified'""",(args.recover_plan,args.source_plan,args.source_hash,args.seat))
                if not recovered:raise RuntimeError('recovery identity mismatch')
            else:source,action,row,*_=preflight(cur,args.source_plan,args.seat,args.source_hash)
        if args.recover_plan:
            restoration=rollback(conn,args.recover_plan,recovered['action_key'])
            if not args.finalize_restored:
                print(json.dumps(restoration,default=str));return
            from dotenv import load_dotenv
            load_dotenv(ROOT/'engine'/'.env')
            with conn,conn.cursor() as cur:
                proof=recovery_proof(cur,args.recover_plan)
            proof['executor_restored']=wait_reload(args.seat,'added',proof.pop('restored_since'),timeout=600)
            proof['broker_restored']=asyncio.run(broker_flat(proof['account']))
            with conn,conn.cursor() as cur:
                cur.execute('INSERT INTO evidence_velocity_release_drill_receipts(plan_id,evidence) VALUES(%s,%s)',(args.recover_plan,Json(proof)))
            print(json.dumps({'outcome':'recovered_not_passed','proof':proof},default=str));return
        from dotenv import load_dotenv
        load_dotenv(ROOT/'engine'/'.env')
        flat=asyncio.run(broker_flat(row['account'],preserve_orders=args.transaction_only))
        # Existing deterministic shadow evaluator; a live run requires its real evidence.
        shadow=verify_shadow(args)
        if not args.execute:
            print(json.dumps({'preflight':'passed','seat':args.seat,'broker':flat,'scope':'one-seat release/restore; zero new orders'}));return
        if args.transaction_only:
            # The real release and guarded rollback COMMIT together. No other
            # session can ever observe the disabled seat or elevated authority.
            with conn,conn.cursor() as cur:
                proof=apply(cur,args.source_plan,args.seat,args.source_hash,args.actor,str(uuid.uuid4()))
                proof['restored']=rollback_in_transaction(cur,proof['plan_id'],proof['action_key'])
                if proof['restored']['inventory']!=proof['baseline_inventory']:
                    raise RuntimeError('transactional inventory restoration mismatch')
            final=asyncio.run(broker_flat(row['account'],preserve_orders=True))
            if final['pending']!=flat['pending']:raise RuntimeError('broker pending inventory changed during transactional canary')
            proof.update(scope='transactional-release-restore',shadow=shadow,broker_before=flat,broker_restored=final,
                executor_observation='no committed configuration transition',exposed_inventory_delta=0)
            with conn,conn.cursor() as cur:
                cur.execute('INSERT INTO evidence_velocity_release_drill_receipts(plan_id,evidence) VALUES(%s,%s)',(proof['plan_id'],Json(proof)))
            print(json.dumps({'outcome':'passed','proof':proof},default=str),flush=True)
            return
        run_id=str(uuid.uuid4());proof=None;error=None
        since=datetime.now(timezone.utc).isoformat()
        try:
            with conn,conn.cursor() as cur:proof=apply(cur,args.source_plan,args.seat,args.source_hash,args.actor,run_id)
            print(json.dumps({'released':proof},default=str),flush=True)
            proof['executor_removed']=wait_reload(args.seat,'removed',since)
            proof['broker_after_release']=asyncio.run(broker_flat(row['account']))
        except BaseException as exc:error=exc
        finally:
            # Resolve even an ambiguous COMMIT acknowledgement by its unique run ID.
            try:conn.rollback()
            except psycopg2.Error:
                conn.close();conn=connect_owner(args)
            with conn,conn.cursor() as cur:
                actual=query(cur,"SELECT id FROM evidence_velocity_plans WHERE body->'operator_release_drill'->>'run_id'=%s",(run_id,))
            if actual:
                restored_since=datetime.now(timezone.utc).isoformat()
                restoration=rollback(conn,actual['id'],action['key'])
                print(json.dumps({'rollback':restoration,'plan_id':actual['id']},default=str),flush=True)
                restored=wait_reload(args.seat,'added',restored_since)
                if proof:
                    proof['restored']=restoration;proof['executor_restored']=restored
        if error:raise error
        if not proof or proof['restored']['inventory']!=proof['baseline_inventory']:raise RuntimeError('inventory restoration mismatch')
        proof['shadow']=shadow
        proof['broker_restored']=asyncio.run(broker_flat(row['account']))
        with conn,conn.cursor() as cur:
            cur.execute('INSERT INTO evidence_velocity_release_drill_receipts(plan_id,evidence) VALUES(%s,%s)',(proof['plan_id'],Json(proof)))
        print(json.dumps({'outcome':'passed','proof':proof},default=str),flush=True)
    finally:conn.close()

if __name__=='__main__':
    main()
