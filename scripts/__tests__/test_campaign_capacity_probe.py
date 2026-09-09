from datetime import datetime, timedelta, timezone
import importlib.util
from pathlib import Path
import sys
import pytest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import campaign_capacity_probe as probe


def roster(account='SimRalph-2', **extra):
    return dict(id=2,account=account,role='bench',is_active=True,symbols=[],has_non_bench_actor=False,has_canary_actor=False,**extra)


def test_numbered_simulation_only_and_no_probe_instrument_actor():
    base=roster()
    provider=[dict(name='SimRalph-2',status='Enabled')]
    assert probe.choose_cohort([base],provider,1)==[base]
    for field,value in [('account','SimCT-master'),('account','SimRalph-Test'),('role','live'),('is_active',False),
                        ('symbols',['ES']),('symbols',['MES']),('symbols',[None]),('has_non_bench_actor',True),('has_canary_actor',True)]:
        row={**base,field:value}
        with pytest.raises(probe.Refusal): probe.choose_cohort([row],[dict(name=row['account'],status='Enabled')],1)


@pytest.mark.parametrize('size',[0,-1,101,True,1.5])
def test_cohort_limits(size):
    with pytest.raises(probe.Refusal): probe.choose_cohort([],[],size)


def test_duplicate_or_disabled_provider_is_not_capacity():
    p=dict(name='SimRalph-2',status='Enabled')
    for rows in [[p,p],[{**p,'status':'Disabled'}],[],[{}]]:
        with pytest.raises(probe.Refusal): probe.choose_cohort([roster()],rows,1)


def xml(master='SimCT-Master',on='false',nested=''):
    return f'<Workspace><ApexCopierRootNode><Controls><account>{master}</account><instrument>GC 12-26</instrument></Controls><Account1><account>SimRalph-2</account><onoff>{on}</onoff></Account1></ApexCopierRootNode>{nested}</Workspace>'


def test_copier_allows_only_explicitly_disabled_follower_slots():
    assert probe.assert_copier_isolation(xml(),['SimRalph-2'])
    for value in [xml(master='SimRalph-2'),xml(on='true'),xml(on=''),xml(on='garbage'),
                  xml(nested='<Unknown><account>SimRalph-2</account></Unknown>'),
                  xml(nested='<Unknown account="SimRalph-2"/>'),'bad']:
        with pytest.raises((probe.Refusal,ValueError)): probe.assert_copier_isolation(value,['SimRalph-2'])


def events_and_fills():
    stamp=datetime(2026,9,8,16,tzinfo=timezone.utc)
    event=dict(account='SimRalph-2',instrument='MES 09-26',order_name='marker',order_state='Accepted',
               order_action='Buy',order_type='Market',quantity=1,order_id='native',nt_time=stamp)
    fill=dict(id=10,account='SimRalph-2',instrument='MES 09-26',side='Long',quantity=1,
              order_id='native',execution_id='fill',price=6500.0,nt_time=stamp+timedelta(milliseconds=50))
    return event,fill


def with_filled(events):
    return [*events,*[{**e,'order_state':'Filled','nt_time':e['nt_time']+timedelta(milliseconds=10)}
                      for e in events if e['order_state']=='Accepted']]

def dispatch_window():
    stamp=datetime(2026,9,8,16,tzinfo=timezone.utc)
    return dict(started_at=stamp-timedelta(seconds=1),completed_at=stamp+timedelta(seconds=1))

def test_capacity_requires_native_correlated_entry_not_webhook_ack():
    event,fill=events_and_fills()
    assert probe.entry_evidence('SimRalph-2',dispatch_window(),'MES 09-26',with_filled([event]),[fill])['fill_latency_ms']==50
    for ev,fs in [([],[]),([event],[]),([event],[fill,fill]),([{**event,'nt_time':event['nt_time']-timedelta(seconds=3)}],[fill]),
                  ([event],[{**fill,'account':'SimCT-Master'}]),([event],[{**fill,'quantity':2}]),
                  ([event],[{**fill,'nt_time':event['nt_time']+timedelta(seconds=3)}]),
                  ([event],[{**fill,'nt_time':event['nt_time']-timedelta(seconds=1)}])]:
        with pytest.raises(probe.Refusal): probe.entry_evidence('SimRalph-2',dispatch_window(),'MES 09-26',with_filled(ev),fs)


def test_scope_does_not_include_other_account_or_instrument():
    rows=[dict(account='SimRalph-2',instrument='MES 09-26'),dict(account='SimRalph-2',instrument='GC 12-26'),
          dict(account='SimCT-Master',instrument='MES 09-26')]
    assert probe.broker_scope(rows,{'SimRalph-2'},'MES 09-26')==rows[:1]
    with pytest.raises(probe.Refusal): probe.broker_scope([{}],{'SimRalph-2'},'MES 09-26')


def test_native_protective_oco_and_prices_are_required():
    event,fill=events_and_fills()
    entry=probe.entry_evidence('SimRalph-2',dispatch_window(),'MES 09-26',with_filled([event]),[fill])
    child={**event,'order_action':'Sell','quantity':1,'nt_time':fill['nt_time'], 'oco_id':'oco'}
    tp={**child,'id':2,'order_id':'tp','order_type':'Limit','limit_price':6502.5}
    sl={**child,'id':3,'order_id':'sl','order_type':'StopMarket','stop_price':6497.5}
    assert probe.protective_evidence(entry,'MES 09-26',[tp,sl])['oco_id']=='oco'
    for rows in [[tp], [tp,{**sl,'oco_id':'other'}], [tp,{**sl,'stop_price':6490}],
                 [tp,{**sl,'order_state':'Rejected'}], [tp,{**sl,'order_state':'Submitted'}],
                 [tp,{**sl,'quantity':2}], [tp,sl,{**sl,'id':4,'order_id':'extra'}]]:
        with pytest.raises(probe.Refusal): probe.protective_evidence(entry,'MES 09-26',rows)
    assert probe.protective_evidence(entry,'MES 09-26',[tp,sl,{**tp,'id':4,'order_state':'Filled'}])


@pytest.mark.parametrize('fault',[None,'reject','missing_native','cleanup','lingering_position','lingering_orders'])
def test_exercise_faults_are_bounded_and_cannot_claim_success(monkeypatch,tmp_path,fault):
    import asyncio
    from types import SimpleNamespace
    cohort=[{**roster(), 'id':i, 'account':f'SimRalph-{i}'} for i in range(1,7)]
    provider=[dict(name=r['account'],status='Enabled') for r in cohort]
    events=[]; fills=[]; submitted=[]; closed=[]; cancelled=[]; writes=[]; inflight=set()
    real_sleep=asyncio.sleep
    async def quick_sleep(seconds):
        await real_sleep(0)
    monkeypatch.setattr(probe.asyncio,'sleep',quick_sleep)
    monkeypatch.setattr(probe,'read_copier',lambda:xml())
    monkeypatch.setattr(probe,'read_roster',lambda c:cohort)
    monkeypatch.setattr(probe,'now',lambda:dispatch_window()['started_at'])
    class Conn:
        def commit(self): pass
    def query(c,sql,params=None):
        if 'FROM pg_trigger' in sql:return [{},{}]
        if 'AS event_id' in sql:return [dict(event_id=0,fill_id=0)]
        if 'FROM nt_order_events' in sql:return list(events)
        if 'FROM nt_executions' in sql:return list(fills)
        if sql.startswith(('INSERT','UPDATE')): writes.append((sql,params))
        return []
    monkeypatch.setattr(probe,'query',query)
    # Advance only loop-clock reads, without waiting twenty wall-clock seconds for
    # the missing-evidence fixture. asyncio scheduling itself uses the real clock.
    class Clock:
        n=0
        def time(self): self.n+=1; return self.n
    clock=Clock()
    monkeypatch.setattr(probe.asyncio,'get_running_loop',lambda:clock)
    class Client:
        async def get_positions(self,**kw):
            if fault=='lingering_position' and submitted:return [dict(account='SimRalph-1',instrument='MES SEP26',quantity=1)]
            return [dict(account='SimCT-Master',instrument='MES 09-26')]
        async def get_orders(self,**kw):
            if fault=='lingering_orders' and submitted:return [dict(account='SimRalph-1',instrument='MES SEP26',quantity=1)]
            return [dict(account='SimRalph-1',instrument='GC 12-26')]
        async def get_accounts(self): return provider
    class Trader:
        async def place_bracket(self,**kw):
            a=kw['account_name'];submitted.append(a);inflight.add(a)
            try:
                await real_sleep(0)
                if fault=='reject' and a=='SimRalph-1': return SimpleNamespace(status='Rejected',error='fixture')
                if fault!='missing_native':
                    event,fill=events_and_fills();event.update(account=a,order_name=kw['order_id'],order_id=a,id=len(events)+1)
                    fill.update(account=a,order_id=a,id=len(fills)+1)
                    events.extend(with_filled([event]));fills.append(fill)
                    for typ,price in [('Limit',6502.5),('StopMarket',6497.5)]:
                        events.append({**event,'id':len(events)+1,'order_id':a+typ,'order_action':'Sell',
                                       'order_type':typ,'oco_id':a+'oco','nt_time':fill['nt_time'],
                                       'limit_price':price if typ=='Limit' else None,'stop_price':price if typ=='StopMarket' else None})
                return SimpleNamespace(status='Sent',error=None)
            finally: inflight.remove(a)
        async def flatten_position(self,a,instrument):
            assert not inflight
            assert instrument=='MES.v.0';closed.append(a)
            longs=[f for f in fills if f['account']==a and f['side']=='Long']
            if longs: fills.append({**longs[0],'id':len(fills)+1,'side':'Short','nt_time':longs[0]['nt_time']+timedelta(seconds=1)})
            return fault!='cleanup'
    report=dict(run_id='fixture',result='pending')
    async def task():
        await probe.exercise(Conn(),Client(),Trader(),cohort,'MES 09-26',report,tmp_path/'result.json')
    if fault:
        with pytest.raises(probe.Refusal):asyncio.run(task())
        assert report['result']!='pass'
    else:
        asyncio.run(task());assert report['result']=='pass'
        assert len(report['round_trips'])==len(cohort)
    assert set(closed)==set(submitted)
    assert all(probe.ACCOUNT.fullmatch(a) for a in closed)
    released=[p for sql,p in writes if sql.startswith('UPDATE')]
    if fault in {'reject','missing_native','cleanup','lingering_position','lingering_orders'}:assert not released
    else:assert len(released)==1 and len(released[0]['runs'])==len(cohort)
    if fault=='reject':assert len(submitted)<=4


def test_postgres_numeric_entry_price_is_supported_and_nonfinite_is_rejected():
    from decimal import Decimal
    event,fill=events_and_fills()
    assert probe.entry_evidence('SimRalph-2',dispatch_window(),'MES 09-26',with_filled([event]),[{**fill,'price':Decimal('6500.25')}])['price']==6500.25
    for price in [True,'6500',None,Decimal('NaN'),float('inf'),-1]:
        with pytest.raises(probe.Refusal): probe.entry_evidence('SimRalph-2',dispatch_window(),'MES 09-26',with_filled([event]),[{**fill,'price':price}])


def test_actual_trader_sends_scoped_bracket_and_close(monkeypatch):
    import asyncio
    from types import ModuleType,SimpleNamespace
    # Exercise actual trader signal construction with only its network dependency
    # replaced; a misleading broad helper cannot hide behind a mock method name.
    dependency=ModuleType('src.crosstrade.client')
    dependency.CrossTradeClient=object
    dependency.CrossTradeTimeoutError=type('CrossTradeTimeoutError',(Exception,),{})
    monkeypatch.setitem(sys.modules,'src.crosstrade.client',dependency)
    source=Path(__file__).resolve().parents[2]/'engine/src/crosstrade/trading.py'
    spec=importlib.util.spec_from_file_location('capacity_fixture_actual_trading',source)
    module=importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules,spec.name,module);spec.loader.exec_module(module)
    class Client:
        auth=SimpleNamespace(secret_key='fixture-noncredential')
        def __init__(self):self.payloads=[]
        async def send_webhook(self,payload,**kw):self.payloads.append(payload);return {'success':True}
    client=Client()
    class AdmittingGate:
        def acquire(self, **kw):
            return SimpleNamespace(dispatch_id='fixture-dispatch')
        def finish(self, admission, outcome):
            return True
    # Isolated webhook-shape probe: inject a typed admitting double. The
    # production constructor still builds EntryAdmissionGate() and fails closed
    # without NT_ENTRY_PRODUCER_DATABASE_URL; this test must not skip that path
    # by constructing the trader with the default sentinel.
    trader=module.CrossTradeTrader(client, AdmittingGate())
    contract=module._instrument_for_nt('MES.v.0')
    async def run():
        await trader.place_bracket('SimRalph-2','MES.v.0','Buy',1,tp_ticks=10,sl_ticks=10,order_id='fixture-marker')
        await trader.flatten_position('SimRalph-2','MES.v.0')
    asyncio.run(run())
    payloads=[dict(kv.split('=',1) for kv in raw.rstrip(';').split(';')) for raw in client.payloads]
    assert [p['command'] for p in payloads]==['place','closeposition']
    assert all(p['account']=='SimRalph-2' and p['instrument']==contract for p in payloads)
    assert payloads[0]['qty']=='1' and payloads[0]['take_profit']==payloads[0]['stop_loss']=='10ticks'
    assert payloads[0]['order_id']=='fixture-marker'


def test_named_contract_and_empty_order_name_still_require_one_native_entry():
    event,fill=events_and_fills()
    event={**event,'order_name':''}
    fill={**fill,'instrument':'MES SEP26'}
    entry=probe.entry_evidence('SimRalph-2',dispatch_window(),'MES 09-26',with_filled([event]),[fill])
    assert entry['execution_row_id']==10
    assert entry['identity_basis']=='exclusive_account_contract_native_dispatch_window'
    assert probe.broker_scope([dict(account='SimRalph-2',instrument='MES SEP26')],{'SimRalph-2'},'MES 09-26')
    with pytest.raises(probe.Refusal):probe.entry_evidence('SimRalph-2',dispatch_window(),'MES 09-26',with_filled([event,{**event,'order_id':'other'}]),[fill])
    with pytest.raises(probe.Refusal):probe.broker_scope([dict(account='SimRalph-2',instrument='MES')],{'SimRalph-2'},'MES 09-26')
    with pytest.raises(probe.Refusal):probe.entry_evidence('SimRalph-2',dispatch_window(),'MES 09-26',with_filled([event]),[{**fill,'instrument':'MES DEC26'}])


def test_protective_chronology_uses_native_order_filled_event():
    event,fill=events_and_fills()
    entry=probe.entry_evidence('SimRalph-2',dispatch_window(),'MES 09-26',with_filled([event]),[fill])
    # Order filled at +10ms, protective initialization +30ms, execution callback
    # timestamp +50ms. The real probe observed the same callback ordering.
    child={**event,'order_action':'Sell','quantity':1,'nt_time':event['nt_time']+timedelta(milliseconds=30),'oco_id':'oco'}
    tp={**child,'id':2,'order_id':'tp','order_type':'Limit','limit_price':6502.5}
    sl={**child,'id':3,'order_id':'sl','order_type':'StopMarket','stop_price':6497.5}
    assert probe.protective_evidence(entry,'MES 09-26',[tp,sl])
    with pytest.raises(probe.Refusal):probe.protective_evidence(entry,'MES 09-26',[{**tp,'nt_time':event['nt_time']},sl])
    with pytest.raises(probe.Refusal):probe.entry_evidence('SimRalph-2',dispatch_window(),'MES 09-26',[event],[fill])
    bad=[event,{**event,'order_state':'Filled','nt_time':event['nt_time']-timedelta(milliseconds=1)}]
    with pytest.raises(probe.Refusal):probe.entry_evidence('SimRalph-2',dispatch_window(),'MES 09-26',bad,[fill])
