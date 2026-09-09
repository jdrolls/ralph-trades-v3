"""Provider-specific dispatch and evidence; synthetic fixtures, no host effects."""
import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from src.live.maintenance_admission import EntryAdmissionGate, EntryKind, EntryProvider
from src.live.tradovate_entry_lifecycle import TradovateAdmissionContext, read_tradovate_lifecycle, verify_tradovate_lifecycle
from src.live.entry_lifecycle import LifecycleUnresolved
from src.tradovate.client import TradovateClient
from src.tradovate.trading import TradovateTrader


def context_payload():
    now = datetime.now(timezone.utc)
    ctx = TradovateAdmissionContext('dispatch','ralph-attempt',12,34,'Buy',2,'single',now-timedelta(seconds=1))
    ts=now.isoformat()
    p=dict(command=dict(id=100,orderId=200,clOrdId=ctx.custom_order_id,commandType='New',timestamp=ts),
           order=dict(id=200,accountId=12,contractId=34,action='Buy',ordStatus='Filled',timestamp=ts),
           version=dict(id=300,orderId=200,orderQty=2),
           reports=[dict(id=400,commandId=100,orderId=200,accountId=12,contractId=34,action='Buy',
                         ordStatus='Filled',cumQty=2,timestamp=ts)])
    return ctx,p,now


@pytest.mark.parametrize('marker',['','a b','a\tb','a\vb','a\fb','a\u00a0b','a;b','a=b'])
def test_invalid_explicit_marker_rejected_before_db(marker):
    gate=EntryAdmissionGate(lambda: pytest.fail('DB must not be called'))
    with pytest.raises(ValueError):
        gate.acquire(account='12',canonical_contract='ES 09-26',requested_action='Buy',requested_quantity=1,custom_order_id=marker)


@pytest.mark.parametrize('defect',['marker','account','contract','command','quantity','partial','pending','tie','old','naive','bracket','strategy_instead_of_order'])
def test_unproved_native_evidence_refused(defect):
    ctx,p,now=context_payload()
    if defect=='marker': p['command']['clOrdId']='other'
    elif defect=='account': p['order']['accountId']=13
    elif defect=='contract': p['order']['contractId']=35
    elif defect=='command': p['reports'][0]['commandId']=101
    elif defect=='quantity': p['version']['orderQty']=1
    elif defect=='partial': p['reports'][0]['cumQty']=1
    elif defect=='pending': p['order']['ordStatus']='PendingCancel'
    elif defect=='tie': p['reports'].append(dict(p['reports'][0]))
    elif defect=='old': p['reports'][0]['timestamp']=(now-timedelta(seconds=5)).isoformat()
    elif defect=='naive': p['command']['timestamp']=now.replace(tzinfo=None).isoformat()
    elif defect=='bracket': ctx=replace(ctx,entry_kind='bracket')
    elif defect=='strategy_instead_of_order': p['order']['id']=199
    with pytest.raises(LifecycleUnresolved): verify_tradovate_lifecycle(ctx,p,now)


def test_native_terminal_subset():
    ctx,p,now=context_payload()
    assert verify_tradovate_lifecycle(ctx,p,now)=='Filled'


@pytest.mark.asyncio
@pytest.mark.parametrize('outcome',[401,429,500,'timeout','connect'])
async def test_entry_http_is_never_retried(outcome):
    sent=[]
    def handler(request):
        sent.append(request)
        if outcome=='timeout': raise httpx.ReadTimeout('ambiguous',request=request)
        if outcome=='connect': raise httpx.ConnectError('ambiguous',request=request)
        return httpx.Response(outcome,json={'failureText':'unknown'})
    auth=SimpleNamespace(base_url='https://demo.invalid/v1',get_token=AsyncMock(return_value='test'))
    client=TradovateClient(auth); client._client=httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client._rate_limit=AsyncMock()
    trader=TradovateTrader(client)
    result=await trader.place_order(12,34,'Buy','Market',2,symbol='ESU6',attempt_marker='attempt')
    assert result.status=='Unknown'
    assert len(sent)==1
    await client.close()


@pytest.mark.asyncio
async def test_markers_and_native_strategy_identity_are_separate_and_exits_unchanged():
    client=SimpleNamespace(post_entry_once=AsyncMock(return_value={'orderStrategy':{'id':91,'status':'ActiveStrategy'}}),
                           post=AsyncMock(return_value={'orderId':92}))
    trader=TradovateTrader(client)
    result=await trader.place_bracket(12,34,'Buy',2,symbol='ESU6',attempt_marker='attempt')
    assert result.entry_order_id==0 and result.native_order_strategy_id==91
    assert client.post_entry_once.call_args.kwargs['json']['uuid']=='attempt'
    await trader.place_order(12,34,'Sell','Market',2,symbol='ESU6')
    client.post.assert_awaited_once()
    assert 'clOrdId' not in client.post.call_args.kwargs['json']


@pytest.mark.asyncio
async def test_reader_uses_fixed_dependencies_and_rejects_duplicate_marker():
    ctx,p,now=context_payload()
    client=SimpleNamespace(get_entry_evidence=AsyncMock(side_effect=[
        [p['command']],[p['version']],p['reports'],p['order']]))
    actual,observed=await read_tradovate_lifecycle(client,ctx)
    assert actual==p
    assert [c.args[0] for c in client.get_entry_evidence.call_args_list]==[
        '/command/list','/orderVersion/deps','/executionReport/deps','/order/item']
    client.get_entry_evidence=AsyncMock(return_value=[p['command'],p['command']])
    with pytest.raises(LifecycleUnresolved): await read_tradovate_lifecycle(client,ctx)
    assert client.get_entry_evidence.await_count==1


@pytest.mark.asyncio
async def test_reader_byte_bound_and_endpoint_allowlist():
    auth=SimpleNamespace(base_url='https://demo.invalid/v1',get_token=AsyncMock(return_value='test'))
    client=TradovateClient(auth)
    client._rate_limit=AsyncMock()
    client._client=httpx.AsyncClient(transport=httpx.MockTransport(lambda _:httpx.Response(200,content=b' '*262145)))
    with pytest.raises(Exception,match='byte bound'): await client.get_entry_evidence('/command/list')
    with pytest.raises(ValueError): await client.get_entry_evidence('/order/cancelorder',id=1)
    await client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('bracket',[False,True])
async def test_full_executor_binds_real_gate_context_then_dispatches_once(bracket):
    from tests.test_1307_transient_quote_retry import _make_executor, _make_strategy, _send
    from src.live.executor import StrategyExecutor
    from unittest.mock import MagicMock
    executor=_make_executor(broker='tradovate')
    strategy=_make_strategy()
    strategy.parameters={'tp_ticks':8 if bracket else 0,'sl_ticks':4 if bracket else 0}
    gate=EntryAdmissionGate()
    calls=[]
    def call(sql,args,expected_type=None):
        calls.append((sql,args))
        return True
    gate._call=call
    executor._entry_admission_gate=gate
    executor._execute_tradovate=StrategyExecutor._execute_tradovate.__get__(executor)
    client=SimpleNamespace(post_entry_once=AsyncMock(side_effect=httpx.ReadTimeout('ambiguous')),post=AsyncMock())
    executor.trader=TradovateTrader(client)
    await _send(executor,strategy)
    assert len(calls)==1
    sql,args=calls[0]
    assert 'nt_acquire_tradovate_entry_admission' in sql
    assert args[3:7]==('12','MNQU6','Buy',1)
    assert args[8:]==(12,34,'bracket' if bracket else 'single')
    sent=client.post_entry_once.call_args.kwargs['json']
    assert sent['uuid' if bracket else 'clOrdId']==args[7]
    assert sent['accountId']==12 and type(sent['accountId']) is int
    assert sent['accountSpec']=='12'
    assert type(strategy.tradovate_account_id) is str
    assert client.post_entry_once.await_count==1
    client.post.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('marker',['','a b','a\tb','a\u00a0b'])
@pytest.mark.parametrize('bracket',[False,True])
async def test_crosstrade_marker_rejected_before_any_dispatch(marker,bracket):
    from src.crosstrade.trading import CrossTradeTrader
    client=SimpleNamespace(auth=SimpleNamespace(secret_key='test'),send_webhook=AsyncMock())
    trader=CrossTradeTrader(client)
    with pytest.raises(ValueError):
        if bracket:
            await trader.place_bracket('Sim','NQ.v.0','Buy',1,order_id=marker)
        else:
            await trader.place_order('Sim','NQ.v.0','Buy','MARKET',1,order_id=marker)
    client.send_webhook.assert_not_awaited()


@pytest.mark.parametrize('value',[True,False,12.0,0,-1,'0','00','012','+12','-12','12.0','12e0',' 12','12 ','１２',None,9223372036854775808,'9223372036854775808'])
@pytest.mark.asyncio
async def test_bad_native_account_never_reaches_admission_or_transport(value):
    from tests.test_1307_transient_quote_retry import _make_executor, _make_strategy, _send
    executor=_make_executor(broker='tradovate')
    strategy=_make_strategy();strategy.tradovate_account_id=value
    await _send(executor,strategy)
    executor._entry_admission_gate.acquire.assert_not_called()
    executor._execute_tradovate.assert_not_awaited()


@pytest.mark.parametrize('value,expected',[('1',1),('12',12),('9223372036854775807',9223372036854775807),(12,12)])
def test_native_account_normalization_is_exact(value,expected):
    from src.live.maintenance_admission import native_account_id
    result=native_account_id(value)
    assert result==expected and type(result) is int
