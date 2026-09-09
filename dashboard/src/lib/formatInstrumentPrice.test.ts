import { describe, expect, test } from 'bun:test';
import {
  UNKNOWN_PRICE,
  decimalPlacesFromTickSize,
  formatInstrumentPrice,
  formatUsdPnl,
} from './formatInstrumentPrice';

describe('decimalPlacesFromTickSize', () => {
  test.each([
    [1.0, 0],
    [0.25, 2],
    [0.1, 1],
    [0.01, 2],
    [0.005, 3],
    [0.001, 3],
    [0.0005, 4],
    [0.0001, 4],
    [0.00005, 5],
    [5e-7, 7],
    [0.0000005, 7],
    [0.03125, 5],
    [0.015625, 6],
    [0.0078125, 7],
    [0.0025, 4], // SR3
  ])('tickSize %p → %p', (tick, expected) => {
    expect(decimalPlacesFromTickSize(tick as number)).toBe(expected);
  });

  test('null/undefined/non-finite → 2 (fallback)', () => {
    expect(decimalPlacesFromTickSize(null)).toBe(2);
    expect(decimalPlacesFromTickSize(undefined)).toBe(2);
    expect(decimalPlacesFromTickSize(NaN)).toBe(2);
    expect(decimalPlacesFromTickSize(Infinity)).toBe(2);
    expect(decimalPlacesFromTickSize(-1)).toBe(2);
    expect(decimalPlacesFromTickSize(0)).toBe(2);
  });
});

describe('formatInstrumentPrice — null/undefined/non-finite', () => {
  test.each([null, undefined, NaN, Infinity, -Infinity])('%p → —', (v) => {
    expect(formatInstrumentPrice(v as any)).toBe(UNKNOWN_PRICE);
  });

  test('string that Numbers to NaN → —', () => {
    expect(formatInstrumentPrice('not-a-number', 0.01)).toBe(UNKNOWN_PRICE);
  });
});

describe('formatInstrumentPrice — tick-adjacent distinctness', () => {
  // These prove adjacent ticks remain visually distinct for every family.

  test('ES (indices, tick 0.25): 5120.00 vs 5120.25', () => {
    expect(formatInstrumentPrice(5120.0, 0.25, 'indices')).toBe('5120.00');
    expect(formatInstrumentPrice(5120.25, 0.25, 'indices')).toBe('5120.25');
  });

  test('YM (indices, tick 1.0): 44820 vs 44821', () => {
    expect(formatInstrumentPrice(44820, 1.0, 'indices')).toBe('44820');
    expect(formatInstrumentPrice(44821, 1.0, 'indices')).toBe('44821');
  });

  test('6C/6E (currencies, tick 0.00005): 1.07505 vs 1.07555', () => {
    const a = formatInstrumentPrice(1.07505, 0.00005, 'currencies');
    const b = formatInstrumentPrice(1.07555, 0.00005, 'currencies');
    expect(a).toBe('1.07505');
    expect(b).toBe('1.07555');
    // Must NOT both be "1.08"
    expect(a).not.toBe('1.08');
    expect(b).not.toBe('1.08');
  });

  test('6J (currencies, tick 0.0000005): 0.0067000 vs 0.0067005', () => {
    expect(formatInstrumentPrice(0.0067, 0.0000005, 'currencies')).toBe('0.0067000');
    expect(formatInstrumentPrice(0.0067005, 0.0000005, 'currencies')).toBe('0.0067005');
  });

  test('SI (metals, tick 0.005): 32.500 vs 32.505', () => {
    expect(formatInstrumentPrice(32.5, 0.005, 'metals')).toBe('32.500');
    expect(formatInstrumentPrice(32.505, 0.005, 'metals')).toBe('32.505');
  });

  test('HG (metals, tick 0.0005): 4.5000 vs 4.5005', () => {
    expect(formatInstrumentPrice(4.5, 0.0005, 'metals')).toBe('4.5000');
    expect(formatInstrumentPrice(4.5005, 0.0005, 'metals')).toBe('4.5005');
  });

  test('NG (energy, tick 0.001): 3.000 vs 3.001', () => {
    expect(formatInstrumentPrice(3.0, 0.001, 'energy')).toBe('3.000');
    expect(formatInstrumentPrice(3.001, 0.001, 'energy')).toBe('3.001');
  });

  test('ZN (rates, tick 0.015625): 110\'000 vs 110\'005', () => {
    expect(formatInstrumentPrice(110.0, 0.015625, 'rates')).toBe("110'000");
    expect(formatInstrumentPrice(110.015625, 0.015625, 'rates')).toBe("110'005");
  });

  test('ZF (rates, tick 0.0078125): 110\'000 vs 110\'002', () => {
    expect(formatInstrumentPrice(110.0, 0.0078125, 'rates')).toBe("110'000");
    expect(formatInstrumentPrice(110.0078125, 0.0078125, 'rates')).toBe("110'002");
  });

  test('SR3 (rates, tick 0.0025): decimal 1.0000 vs 1.0025 (NOT 32nds)', () => {
    expect(formatInstrumentPrice(1.0, 0.0025, 'rates')).toBe('1.0000');
    expect(formatInstrumentPrice(1.0025, 0.0025, 'rates')).toBe('1.0025');
  });
});

describe('formatInstrumentPrice — 32nds golden', () => {
  test('ZB/UB: 110.5 + tick 0.03125 + rates → 110\'16', () => {
    expect(formatInstrumentPrice(110.5, 0.03125, 'rates')).toBe("110'16");
  });

  test('ZN: 110.015625 + tick 0.015625 + rates → 110\'005', () => {
    expect(formatInstrumentPrice(110.015625, 0.015625, 'rates')).toBe("110'005");
  });

  test('ZF: 110.0078125 + tick 0.0078125 + rates → 110\'002', () => {
    expect(formatInstrumentPrice(110.0078125, 0.0078125, 'rates')).toBe("110'002");
  });

  test('family "currencies" with 32nd-matching tick stays decimal', () => {
    // Even if tick exactly matches 1/32, non-rates family never uses 32nds.
    const result = formatInstrumentPrice(110.5, 0.03125, 'currencies');
    expect(result).not.toContain("'");
    // 0.03125 → decimalPlacesFromTickSize = 5
    expect(result).toBe('110.50000');
  });

  test('family null with 32nd tick still uses 32nds (defensive)', () => {
    expect(formatInstrumentPrice(110.5, 0.03125, null)).toBe("110'16");
  });

  test('family undefined with 32nd tick still uses 32nds (defensive)', () => {
    expect(formatInstrumentPrice(110.5, 0.03125)).toBe("110'16");
  });
});

describe('formatInstrumentPrice — missing tick_size', () => {
  test('still does not collapse 1.07505 vs 1.07555', () => {
    const a = formatInstrumentPrice(1.07505);
    const b = formatInstrumentPrice(1.07555);
    expect(a).toBe('1.07505');
    expect(b).toBe('1.07555');
    expect(a).not.toBe(b);
  });

  test('null/undefined tickSize → use number own precision', () => {
    expect(formatInstrumentPrice(1.07505, null)).toBe('1.07505');
    expect(formatInstrumentPrice(1.07505, undefined)).toBe('1.07505');
  });

  test('integer → 2 decimal places', () => {
    expect(formatInstrumentPrice(44820, null)).toBe('44820.00');
  });

  test('scientific notation does not collapse to 0.00', () => {
    expect(formatInstrumentPrice(1e-7, null)).toBe('0.0000001');
    expect(formatInstrumentPrice(1.5e-7, null)).toBe('0.00000015');
  });
});

describe('formatInstrumentPrice — string inputs', () => {
  test('string number "1.07505" with tick "0.00005"', () => {
    expect(formatInstrumentPrice('1.07505', '0.00005', 'currencies')).toBe('1.07505');
  });

  test('string number "110.5" with tick "0.03125" rates → 32nds', () => {
    expect(formatInstrumentPrice('110.5', '0.03125', 'rates')).toBe("110'16");
  });
});

describe('formatInstrumentPrice — does not mutate', () => {
  test('does not mutate a passed number variable', () => {
    const price = 1.07505;
    const tickSize = 0.00005;
    const originalPrice = price;
    const originalTick = tickSize;
    formatInstrumentPrice(price, tickSize, 'currencies');
    expect(price).toBe(originalPrice);
    expect(tickSize).toBe(originalTick);
  });

  test('does not mutate the original via string parse', () => {
    const price = '1.07505';
    const result = formatInstrumentPrice(price, 0.00005, 'currencies');
    expect(price).toBe('1.07505');
    expect(result).toBe('1.07505');
  });
});

describe('formatUsdPnl', () => {
  test('null/undefined/non-finite → —', () => {
    expect(formatUsdPnl(null)).toBe(UNKNOWN_PRICE);
    expect(formatUsdPnl(undefined)).toBe(UNKNOWN_PRICE);
    expect(formatUsdPnl(NaN)).toBe(UNKNOWN_PRICE);
    expect(formatUsdPnl(Infinity)).toBe(UNKNOWN_PRICE);
  });

  test('default sign (minus-only): positive → $20.50', () => {
    expect(formatUsdPnl(20.5)).toBe('$20.50');
    expect(formatUsdPnl(0)).toBe('$0.00');
  });

  test('default sign (minus-only): negative → -$5.00', () => {
    expect(formatUsdPnl(-5)).toBe('-$5.00');
  });

  test('sign:always: positive → +$20.50, zero → +$0.00, negative → -$5.00', () => {
    expect(formatUsdPnl(20.5, { sign: 'always' })).toBe('+$20.50');
    expect(formatUsdPnl(0, { sign: 'always' })).toBe('+$0.00');
    expect(formatUsdPnl(-5, { sign: 'always' })).toBe('-$5.00');
  });

  test('PnL: 1.07505 dollars → $1.08 (never 5 decimals)', () => {
    expect(formatUsdPnl(1.07505)).toBe('$1.08');
    expect(formatUsdPnl(-1.07505)).toBe('-$1.08');
  });

  test('PnL with sign:always: 1.07505 → +$1.08', () => {
    expect(formatUsdPnl(1.07505, { sign: 'always' })).toBe('+$1.08');
  });

  test('string inputs', () => {
    expect(formatUsdPnl('20.5')).toBe('$20.50');
    expect(formatUsdPnl('-5', { sign: 'always' })).toBe('-$5.00');
  });
});
