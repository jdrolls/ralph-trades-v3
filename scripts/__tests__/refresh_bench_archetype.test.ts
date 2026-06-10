import { describe, expect, test } from 'bun:test';
import { deriveArchetypeKey } from '../refresh_bench.ts';

describe('deriveArchetypeKey — entry mechanic', () => {
  test('aggressive strategy types shadow limit_revert as limit_scalp', () => {
    for (const strategyTypeId of ['bb_fade', 'grid_scalp', 'micro_scalp', 'vwap_bands', 'rsi_bounce']) {
      expect(deriveArchetypeKey('ES.v.0', 1, strategyTypeId, 20)).toBe(`ES|standard|limit_scalp|mid`);
    }
  });

  test('breakout strategy types map to stop_breakout', () => {
    expect(deriveArchetypeKey('ES.v.0', 1, 'donchian', 20)).toBe('ES|standard|stop_breakout|mid');
    expect(deriveArchetypeKey('ES.v.0', 1, 'orb', 20)).toBe('ES|standard|stop_breakout|mid');
  });

  test('remaining revert strategy types map to limit_revert', () => {
    expect(deriveArchetypeKey('ES.v.0', 1, 'bb_squeeze', 20)).toBe('ES|standard|limit_revert|mid');
    expect(deriveArchetypeKey('ES.v.0', 1, 'condor', 20)).toBe('ES|standard|limit_revert|mid');
  });

  test('unknown strategy types preserve type name or unknown', () => {
    expect(deriveArchetypeKey('ES.v.0', 1, 'foo', 20)).toBe('ES|standard|type:foo|mid');
    expect(deriveArchetypeKey('ES.v.0', 1, '', 20)).toBe('ES|standard|type:unknown|mid');
    expect(deriveArchetypeKey('ES.v.0', 1, null, 20)).toBe('ES|standard|type:unknown|mid');
  });
});

describe('deriveArchetypeKey — bracket band', () => {
  test('sl_ticks null and NaN map to unknown', () => {
    expect(deriveArchetypeKey('ES.v.0', 1, 'orb', null)).toBe('ES|standard|stop_breakout|unknown');
    expect(deriveArchetypeKey('ES.v.0', 1, 'orb', Number.NaN)).toBe('ES|standard|stop_breakout|unknown');
  });

  test('sl_ticks boundaries map to tight, mid, and wide', () => {
    expect(deriveArchetypeKey('ES.v.0', 1, 'orb', 10)).toBe('ES|standard|stop_breakout|tight');
    expect(deriveArchetypeKey('ES.v.0', 1, 'orb', 16)).toBe('ES|standard|stop_breakout|tight');
    expect(deriveArchetypeKey('ES.v.0', 1, 'orb', 17)).toBe('ES|standard|stop_breakout|mid');
    expect(deriveArchetypeKey('ES.v.0', 1, 'orb', 40)).toBe('ES|standard|stop_breakout|mid');
    expect(deriveArchetypeKey('ES.v.0', 1, 'orb', 41)).toBe('ES|standard|stop_breakout|wide');
  });
});

describe('deriveArchetypeKey — instrument and contract scale', () => {
  test('contract_size maps micro below 1 and standard otherwise', () => {
    expect(deriveArchetypeKey('ES.v.0', 0.5, 'orb', 20)).toBe('ES|micro|stop_breakout|mid');
    expect(deriveArchetypeKey('ES.v.0', 1, 'orb', 20)).toBe('ES|standard|stop_breakout|mid');
    expect(deriveArchetypeKey('ES.v.0', null, 'orb', 20)).toBe('ES|standard|stop_breakout|mid');
    expect(deriveArchetypeKey('ES.v.0', Number.NaN, 'orb', 20)).toBe('ES|standard|stop_breakout|mid');
  });

  test('instrument root handles null, empty, suffix, and lowercase', () => {
    expect(deriveArchetypeKey(null, 1, 'orb', 20)).toBe('UNKNOWN|standard|stop_breakout|mid');
    expect(deriveArchetypeKey('', 1, 'orb', 20)).toBe('UNKNOWN|standard|stop_breakout|mid');
    expect(deriveArchetypeKey('MNQ.v.0', 1, 'orb', 20)).toBe('MNQ|standard|stop_breakout|mid');
    expect(deriveArchetypeKey('mnq.v.0', 1, 'orb', 20)).toBe('MNQ|standard|stop_breakout|mid');
  });

  test('assembles the full key', () => {
    expect(deriveArchetypeKey('GC.v.0', 1, 'donchian', 20)).toBe('GC|standard|stop_breakout|mid');
  });
});
