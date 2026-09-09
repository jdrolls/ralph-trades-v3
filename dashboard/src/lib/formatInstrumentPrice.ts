/**
 * formatInstrumentPrice — display instrument prices with tick-appropriate precision.
 *
 * Shared formatter for positions / orders. Never mutates inputs, returns a string.
 */

export const UNKNOWN_PRICE = '—';

/**
 * Smallest d in 0..10 such that tickSize * 10^d is within 1e-8 of an integer.
 * Returns 2 as fallback when tickSize is null/undefined/non-finite/<=0.
 */
export function decimalPlacesFromTickSize(tickSize: number | null | undefined): number {
  if (tickSize == null || !Number.isFinite(tickSize) || tickSize <= 0) return 2;
  for (let d = 0; d <= 10; d++) {
    const product = tickSize * 10 ** d;
    if (Math.abs(product - Math.round(product)) < 1e-8) {
      return d;
    }
  }
  return 8;
}

/**
 * Whether a tick_size + family pair describes a CME 32nds-rates instrument
 * (ZB/UB/ZN/ZF/ZT). Returns true when:
 *   - family is null/undefined/'rates', AND
 *   - 1/tickSize rounds exactly to 32, 64, or 128 (within 1e-6)
 * Returns false for non-rates families (e.g. 'currencies') even if tick matches.
 */
function isRates32nds(tickSize: number, family: string | null | undefined): boolean {
  if (family != null && family !== 'rates') return false;
  const perPoint = 1 / tickSize;
  const rounded = Math.round(perPoint);
  if (![32, 64, 128].includes(rounded)) return false;
  return Math.abs(perPoint - rounded) < 1e-6;
}

/**
 * Format a decimal price as CME 32nds notation (ZB/UB/ZN/ZF/ZT).
 *
 * ZB/UB tick 0.03125 (1/32):   `110'16`
 * ZN    tick 0.015625 (1/64):  `110'005`
 * ZF/ZT tick 0.0078125 (1/128): `110'002`
 */
function formatRates32nds(price: number, tickSize: number): string {
  const ticksPerPoint = Math.round(1 / tickSize);

  // Split into handle and fractional part. Use truncation toward zero.
  const sign = price < 0 ? '-' : '';
  const absPrice = Math.abs(price);
  const handle = Math.floor(absPrice);
  const fraction = absPrice - handle;

  const totalTicks = Math.round(fraction * ticksPerPoint);

  let finalHandle = handle;
  let finalTicks = totalTicks;
  if (finalTicks >= ticksPerPoint) {
    finalHandle += 1;
    finalTicks -= ticksPerPoint;
  }

  if (ticksPerPoint === 32) {
    return `${sign}${finalHandle}'${String(finalTicks).padStart(2, '0')}`;
  }

  // 64 or 128 ticks-per-point → 3-digit 32nds notation.
  const ticksPer32nd = ticksPerPoint / 32;
  const full32nds = Math.floor(finalTicks / ticksPer32nd);
  const remainder = finalTicks % ticksPer32nd;

  let thirdDigit: string;
  if (ticksPerPoint === 64) {
    thirdDigit = remainder === 1 ? '5' : '0';
  } else {
    // 128 ticks-per-point: remainder 0→0, 1→2, 2→5, 3→7
    const map: Record<number, string> = { 0: '0', 1: '2', 2: '5', 3: '7' };
    thirdDigit = map[remainder] ?? '0';
  }

  return `${sign}${finalHandle}'${String(full32nds).padStart(2, '0')}${thirdDigit}`;
}

/**
 * Format an instrument price with tick-aware precision.
 *
 * Rules:
 * - null / undefined / non-finite / NaN / Infinity → UNKNOWN_PRICE ('—')
 * - String inputs parsed: Number('1.07505') before formatting
 * - Valid tickSize: use decimalPlacesFromTickSize() → toFixed(d)
 * - Rates 32nds (family 'rates' + 32/64/128 per point): use formatRates32nds()
 * - Missing tickSize: use number's own fractional digits clamped to [2, 8]
 * - Never mutates the input. Returns a new string.
 */
export function formatInstrumentPrice(
  price: number | string | null | undefined,
  tickSize?: number | string | null,
  family?: string | null,
): string {
  if (price == null) return UNKNOWN_PRICE;

  const numPrice = typeof price === 'string' ? Number(price) : price;
  if (!Number.isFinite(numPrice)) return UNKNOWN_PRICE;

  // Parse tickSize
  let parsedTick: number | null = null;
  if (tickSize != null) {
    const n = typeof tickSize === 'string' ? Number(tickSize) : tickSize;
    if (Number.isFinite(n) && n > 0) {
      parsedTick = n;
    }
  }

  if (parsedTick != null) {
    if (isRates32nds(parsedTick, family)) {
      return formatRates32nds(numPrice, parsedTick);
    }
    const dp = decimalPlacesFromTickSize(parsedTick);
    return numPrice.toFixed(dp);
  }

  // No valid tickSize — use the value's own fraction digits, clamped [2, 8].
  // Scientific notation (1e-7) has no '.', so count from the exponent.
  const str = String(numPrice);
  const sci = str.match(/e([+-]?\d+)$/i);
  if (sci) {
    const exp = Number(sci[1]);
    const mant = str.slice(0, str.length - sci[0].length);
    const mantFrac = mant.includes('.') ? mant.length - mant.indexOf('.') - 1 : 0;
    const digits = exp < 0 ? mantFrac - exp : mantFrac;
    const clamped = Math.min(Math.max(digits, 2), 8);
    return numPrice.toFixed(clamped);
  }
  const dot = str.indexOf('.');
  if (dot === -1) return numPrice.toFixed(2);
  const fractionDigits = str.length - dot - 1;
  const clamped = Math.min(Math.max(fractionDigits, 2), 8);
  return numPrice.toFixed(clamped);
}

/**
 * Format a USD P&L value.
 *
 * Rules:
 * - null / undefined / non-finite → UNKNOWN_PRICE ('—')
 * - sign: 'minus-only' (default) → '$20.50' / '-$5.00' (no leading +)
 * - sign: 'always' → '+$20.50' / '-$5.00'
 * - Always 2 decimal places
 */
export function formatUsdPnl(
  value: number | string | null | undefined,
  options?: { sign?: 'always' | 'minus-only' },
): string {
  if (value == null) return UNKNOWN_PRICE;
  const n = typeof value === 'string' ? Number(value) : value;
  if (!Number.isFinite(n)) return UNKNOWN_PRICE;

  const formatted = Math.abs(n).toFixed(2);
  const signMode = options?.sign ?? 'minus-only';

  if (n >= 0) {
    return signMode === 'always' ? `+$${formatted}` : `$${formatted}`;
  }
  return `-$${formatted}`;
}
