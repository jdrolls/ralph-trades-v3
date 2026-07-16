import { describe, expect, test } from 'bun:test';
import { buildPlan, classifySeat, type Seat } from '../evidence_velocity_allocator.ts';
const base: Seat = { id: 7, winner_id: '00000000-0000-0000-0000-000000000007', archetype_key: 'NQ|standard|stop_breakout|mid', fingerprint: 'sha256:x', matched_trades: 4, t0_count: 0, execution_status: 'verifying', fail_reason: null, enrolled_at: '2026-07-01T00:00:00Z', has_open_position: false, certificate_status: null, certificate_lifecycle: null };
describe('#1099 evidence velocity planner', () => {
 test('does not call a no-signal seat healthy', () => expect(classifySeat({...base, matched_trades: 0}, new Date('2026-07-10T00:00:00Z'))).toMatchObject({disposition:'blocked'}));
 test('prioritizes a current certificate for release', () => expect(classifySeat({...base, certificate_status:'archetype_verified', certificate_lifecycle:'certified'})).toMatchObject({disposition:'release_certified'}));
 test('open positions always block a write', () => expect(classifySeat({...base, has_open_position:true, t0_count:3})).toMatchObject({disposition:'blocked',reason:'open_position'}));
 test('caps all planned seat changes', () => expect(buildPlan(Array.from({length: 11}, (_, i) => ({...base,id:i+1,winner_id:`00000000-0000-0000-0000-${String(i+1).padStart(12,'0')}`,certificate_status:'archetype_verified',certificate_lifecycle:'certified'})), new Date(), 10).summary).toMatchObject({release_certified:10,blocked:1}));
});
