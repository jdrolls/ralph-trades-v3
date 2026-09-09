/**
 * Shared runtime schema for live strategy enable + PATCH (#1697).
 *
 * Parse functions never throw — bad input returns
 * `{ ok: false, status, error, code }` so handlers can map to 422/400
 * instead of leaking a 500. Zod is the type gate; semantic rules
 * (presence, mini qty, real-seat breakers) sit on top.
 */

import { z } from 'zod';

export const HAS_MINI_INSTRUMENTS = new Set([
  'ES.v.0', 'NQ.v.0', 'YM.v.0', 'RTY.v.0', 'CL.v.0', 'NG.v.0', 'GC.v.0', 'SI.v.0',
]);

export const WINNER_UUID_RE =
  /^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$/;

export const PG_CHECK_VIOLATION = '23514';

const MAX_CONTRACT_SIZE = 50;
const MAX_LIMIT = 1_000_000;
const TENTHS_EPS = 1e-8;

export type ParseOk<T> = { ok: true; value: T };
export type ParseErr = { ok: false; status: 422 | 400; error: string; code: string };
export type ParseResult<T> = ParseOk<T> | ParseErr;

export type EnableConfig = {
  sim_account_id: number;
  contract_size: number;
  max_positions: number | null;
  daily_loss_limit: number | null;
  max_drawdown: number | null;
  hasDailyLossLimit: boolean;
  hasMaxDrawdown: boolean;
};

export type PatchConfig = {
  contract_size?: number;
  max_positions?: number | null;
  daily_loss_limit?: number | null;
  max_drawdown?: number | null;
  expected_updated_at?: Date;
  expected_updated_at_param?: string | Date;
  hasContractSize: boolean;
  hasMaxPositions: boolean;
  hasDailyLossLimit: boolean;
  hasMaxDrawdown: boolean;
};

function fail(status: 422 | 400, error: string, code: string): ParseErr {
  return { ok: false, status, error, code };
}

function ok<T>(value: T): ParseOk<T> {
  return { ok: true, value };
}

export function isWinnerUuid(id: string): boolean {
  return WINNER_UUID_RE.test(id);
}

export function isPgCheckViolation(err: unknown): err is { code: string; message: string } {
  return typeof err === 'object' && err !== null
    && (err as { code?: string }).code === PG_CHECK_VIOLATION;
}

export function pgCheckViolationMessage(err: unknown): string | null {
  if (!isPgCheckViolation(err)) return null;
  return typeof err.message === 'string' && err.message.length > 0
    ? err.message
    : 'check_violation';
}

const jsonObjectSchema = z.object({}).passthrough();

function asObject(body: unknown): ParseResult<Record<string, unknown>> {
  if (body === null || typeof body !== 'object' || Array.isArray(body)) {
    return fail(422, 'Body must be a JSON object', 'invalid_type');
  }
  const parsed = jsonObjectSchema.safeParse(body);
  if (!parsed.success) {
    return fail(422, 'Body must be a JSON object', 'invalid_type');
  }
  return ok(parsed.data as Record<string, unknown>);
}

const finiteNumberSchema = z.number().finite();

function parseFiniteNumber(value: unknown, field: string): ParseResult<number> {
  const parsed = finiteNumberSchema.safeParse(value);
  if (!parsed.success) {
    return fail(422, `${field} must be a finite number`, 'invalid_type');
  }
  return ok(parsed.data);
}

function tenthsQty(size: number): number | null {
  const scaled = size * 10;
  const qty = Math.round(scaled);
  if (Math.abs(scaled - qty) > TENTHS_EPS) return null;
  return qty;
}

function parseContractSizeNumber(value: unknown): ParseResult<number> {
  const n = parseFiniteNumber(value, 'contract_size');
  if (!n.ok) return n;
  if (n.value <= 0 || n.value > MAX_CONTRACT_SIZE) {
    return fail(422, `contract_size must be > 0 and <= ${MAX_CONTRACT_SIZE}`, 'invalid_contract_size');
  }
  return n;
}

function parseMaxPositions(value: unknown): ParseResult<number | null> {
  if (value === null) return ok(null);
  const n = parseFiniteNumber(value, 'max_positions');
  if (!n.ok) return n;
  if (!Number.isInteger(n.value)) {
    return fail(422, 'max_positions must be an integer', 'invalid_type');
  }
  if (n.value < 1 || n.value > 10) {
    return fail(422, 'max_positions must be an integer 1–10 or null', 'invalid_max_positions');
  }
  return ok(n.value);
}

function parseLimitField(
  obj: Record<string, unknown>,
  key: 'daily_loss_limit' | 'max_drawdown',
): ParseResult<{ present: boolean; value: number | null }> {
  if (!(key in obj)) return ok({ present: false, value: null });
  const raw = obj[key];
  if (raw === null) return ok({ present: true, value: null });
  const n = parseFiniteNumber(raw, key);
  if (!n.ok) return n;
  if (n.value <= 0) {
    return fail(422, `${key} must be > 0`, 'nonpositive_limit');
  }
  if (n.value > MAX_LIMIT) {
    return fail(422, `${key} must be <= ${MAX_LIMIT}`, 'invalid_type');
  }
  return ok({ present: true, value: n.value });
}

function parseSimAccountId(value: unknown): ParseResult<number> {
  if (value === undefined) {
    return fail(422, 'sim_account_id is required', 'invalid_type');
  }
  const n = parseFiniteNumber(value, 'sim_account_id');
  if (!n.ok) return n;
  if (!Number.isInteger(n.value) || n.value <= 0) {
    return fail(422, 'sim_account_id must be a finite positive integer', 'invalid_type');
  }
  return ok(n.value);
}

function parseExpectedUpdatedAt(value: unknown): ParseResult<{ date: Date; raw: string | Date } | undefined> {
  if (value === undefined) return ok(undefined);
  if (typeof value !== 'string' && !(value instanceof Date) && typeof value !== 'number') {
    return fail(422, 'expected_updated_at must be an ISO timestamp', 'invalid_type');
  }
  const date = value instanceof Date ? value : new Date(value);
  if (Number.isNaN(date.getTime())) {
    return fail(422, 'expected_updated_at must be an ISO timestamp', 'invalid_type');
  }
  const raw = typeof value === 'string' || value instanceof Date ? value : date;
  return ok({ date, raw });
}

export function parseEnableBody(body: unknown): ParseResult<EnableConfig> {
  const obj = asObject(body);
  if (!obj.ok) return obj;

  const sim = parseSimAccountId(obj.value.sim_account_id);
  if (!sim.ok) return sim;

  let contract_size = 1;
  if ('contract_size' in obj.value) {
    const cs = parseContractSizeNumber(obj.value.contract_size);
    if (!cs.ok) return cs;
    contract_size = cs.value;
  }

  let max_positions: number | null = 1;
  if ('max_positions' in obj.value) {
    const mp = parseMaxPositions(obj.value.max_positions);
    if (!mp.ok) return mp;
    max_positions = mp.value;
  }

  const dll = parseLimitField(obj.value, 'daily_loss_limit');
  if (!dll.ok) return dll;
  const mdd = parseLimitField(obj.value, 'max_drawdown');
  if (!mdd.ok) return mdd;

  return ok({
    sim_account_id: sim.value,
    contract_size,
    max_positions,
    daily_loss_limit: dll.value.value,
    max_drawdown: mdd.value.value,
    hasDailyLossLimit: dll.value.present,
    hasMaxDrawdown: mdd.value.present,
  });
}

export function parsePatchBody(body: unknown): ParseResult<PatchConfig> {
  const obj = asObject(body);
  if (!obj.ok) return obj;

  const hasContractSize = 'contract_size' in obj.value;
  const hasMaxPositions = 'max_positions' in obj.value;
  const hasDailyLossLimit = 'daily_loss_limit' in obj.value;
  const hasMaxDrawdown = 'max_drawdown' in obj.value;

  let contract_size: number | undefined;
  if (hasContractSize) {
    const cs = parseContractSizeNumber(obj.value.contract_size);
    if (!cs.ok) return cs;
    contract_size = cs.value;
  }

  let max_positions: number | null | undefined;
  if (hasMaxPositions) {
    const mp = parseMaxPositions(obj.value.max_positions);
    if (!mp.ok) return mp;
    max_positions = mp.value;
  }

  const dll = parseLimitField(obj.value, 'daily_loss_limit');
  if (!dll.ok) return dll;
  const mdd = parseLimitField(obj.value, 'max_drawdown');
  if (!mdd.ok) return mdd;

  const expected = parseExpectedUpdatedAt(obj.value.expected_updated_at);
  if (!expected.ok) return expected;

  const hasConfig = hasContractSize || hasMaxPositions || dll.value.present || mdd.value.present;
  if (!hasConfig) {
    return fail(400, 'No fields to update', 'no_fields');
  }

  return ok({
    contract_size,
    max_positions,
    daily_loss_limit: dll.value.present ? dll.value.value : undefined,
    max_drawdown: mdd.value.present ? mdd.value.value : undefined,
    expected_updated_at: expected.value?.date,
    expected_updated_at_param: expected.value?.raw,
    hasContractSize,
    hasMaxPositions,
    hasDailyLossLimit: dll.value.present,
    hasMaxDrawdown: mdd.value.present,
  });
}

export function validateContractSize(
  instrumentId: string,
  contractSize: number,
): ParseResult<number> {
  const n = parseContractSizeNumber(contractSize);
  if (!n.ok) return n;

  const size = n.value;
  const isMini = HAS_MINI_INSTRUMENTS.has(instrumentId);
  if (isMini) {
    const qty = tenthsQty(size);
    if (qty === null || qty < 1) {
      return fail(
        422,
        `Contract size ${contractSize} is not an exact 0.1 mini multiple (qty=${contractSize * 10}).`,
        'invalid_contract_size',
      );
    }
    if (size >= 1 && !Number.isInteger(size)) {
      return fail(
        422,
        `${instrumentId.replace('.v.0', '')} contract size >= 1 must be an integer (got ${contractSize}).`,
        'invalid_contract_size',
      );
    }
    return ok(size);
  }

  if (!Number.isInteger(size) || size < 1) {
    return fail(
      422,
      `${instrumentId.replace('.v.0', '')} does not have a mini equivalent. Contract size must be an integer >= 1.`,
      'invalid_contract_size',
    );
  }
  return ok(size);
}

export function assertRealSeatLimits(args: {
  isRealSeat: boolean;
  isEnabled: boolean;
  dailyLossLimit: number | null;
  maxDrawdown: number | null;
}): ParseResult<true> {
  if (!args.isRealSeat || !args.isEnabled) return ok(true);
  const dllOk = args.dailyLossLimit != null && args.dailyLossLimit > 0;
  const mddOk = args.maxDrawdown != null && args.maxDrawdown > 0;
  if (dllOk && mddOk) return ok(true);
  return fail(
    422,
    'Real seats require daily_loss_limit and max_drawdown both set and > 0',
    'real_seat_breaker_required',
  );
}

/**
 * Value that will actually land in live_strategies for a limit column.
 * Enable ON CONFLICT preserves the existing row when the body omits the field
 * (#565 M3) — assertion must use that landing value, not the unused derivation.
 */
export function resolveLandingLimit(opts: {
  bodyHasField: boolean;
  bodyValue: number | null;
  hasExistingRow: boolean;
  existingValue: number | null;
  derivedValue: number | null;
}): number | null {
  if (opts.bodyHasField) return opts.bodyValue;
  if (opts.hasExistingRow) return opts.existingValue;
  return opts.derivedValue;
}
