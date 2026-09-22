import { expect, test } from 'bun:test';
import { spawnSync } from 'node:child_process';
import { resolve } from 'node:path';

test('CLI retains safe live sizing and immutable retry identities', () => {
  const result = spawnSync(process.execPath, ['-e', String.raw`
import { mock } from 'bun:test';
import assert from 'node:assert/strict';
const root=process.cwd();
const requests:any[]=[];
let enabled: boolean | null=true;
mock.module(root+'/api/src/lib/fast-activation.ts',()=>({activatePropFarm:async(request:any)=>{
 requests.push(request);
 return {outcome:'ack_timeout',committed:true,enabled,assignment_id:1,prop_farm_account_id:3,authorization_revision:1,runtime_state:'not_loaded'};
}}));
const {activateOperator}=await import(root+'/scripts/operator-activate.ts');
const options={strategy:'11111111-1111-4111-8111-111111111111',master:'master',follower:'follower',firm:'apex',authorize:true,replace:false,reason:'reviewed',actor:'tester',timeoutSeconds:1};
let winner:any={id:options.strategy,instrument_id:'CL.v.0',contract_size:5,assignment_id:1,is_enabled:false,assignment_updated_at:'2026-09-22 10:00:00.123456+00'};
let event:any;
const db:any={unsafe:async(query:string)=>{
 if(query.includes('FROM winners')){assert(!query.includes('JOIN runs'));return [winner];}
 if(query.includes('FROM sim_accounts')) return [{id:2,name:'master',broker_account_name:'master'}];
 if(query.includes('FROM prop_farm_accounts')) return [{id:3,account_name:'follower',firm:'apex'}];
 if(query.includes('FROM live_strategy_operator_events')) return event?[event]:[];
 throw Error('unexpected query');
}};
await activateOperator(options,db);
const original=requests[0];
assert.equal(original.config.contract_size,1,'research size must never become the default live size');
winner={...winner,is_enabled:true,daily_loss_limit:1000,max_drawdown:2000};
event={actor:'tester',payload:{request:original}};
await activateOperator(options,db);
assert.deepEqual(requests[1],original,'enabled retry must retain the original request including pre-derivation limits');
winner={...winner,is_enabled:false,assignment_updated_at:'2026-09-22 10:00:00.123457+00'};
await activateOperator(options,db);
assert.notEqual(requests[2].idempotency_key,original.idempotency_key,'disabled generation must use a new key');
const before=requests.length;
winner.is_enabled=true;event.actor='someone-else';
const conflict=await activateOperator(options,db);
assert.equal(conflict.verdict,'input_error');assert.equal(requests.length,before);
event.actor='tester';enabled=false;
const disabled=await activateOperator(options,db);assert.equal(disabled.enabled,false);
enabled=null;
const unknown=await activateOperator(options,db);assert.equal(unknown.enabled,null);
winner={...winner,is_enabled:false,assignment_contract_size:0.5};
await activateOperator(options,db);assert.equal(requests.at(-1).config.contract_size,0.5);
console.log('PASS: CLI original-request replay, microsecond generation identity, actor conflicts, current enabled status, safe live sizing');
`], {
    cwd: resolve(import.meta.dir, '../..'), encoding: 'utf8', timeout: 15000,
  });
  expect({ status: result.status, stderr: result.stderr }).toEqual({ status: 0, stderr: '' });
});
