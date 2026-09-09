/**
 * Finite query-parameter parsers for public list/aggregation endpoints (#1702).
 * Enums reject unknown values (never coerce). Pagination clamps to documented bounds.
 */

export const PERIODS = ['7d', '30d', '90d', 'all'] as const;
export const MODES = ['eval', 'pa'] as const;
export const ORDERS = ['asc', 'desc'] as const;
export const PROFIT_PERIODS = ['30', '90', '365'] as const;

export type Period = (typeof PERIODS)[number];
export type Mode = (typeof MODES)[number];
export type Order = (typeof ORDERS)[number];
export type ProfitPeriod = (typeof PROFIT_PERIODS)[number];

export const DEFAULT_PAGE = { min: 1, max: 100, default: 25 } as const;
export const DEFAULT_OFFSET_MAX = 10_000;
export const CANDIDATE_PAGE_MAX = 200;

export type ParseOk<T> = { ok: true; value: T };
export type ParseErr = { ok: false; error: string; status: 400 };

function formatAllowed(allowed: readonly string[]): string {
  if (allowed.length === 1) return allowed[0];
  if (allowed.length === 2) return `${allowed[0]} or ${allowed[1]}`;
  return `${allowed.slice(0, -1).join(', ')}, or ${allowed[allowed.length - 1]}`;
}

export function parseEnum<T extends string>(
  raw: string | undefined,
  allowed: readonly T[],
  opts?: { default?: T; required?: boolean; name?: string },
): ParseOk<T> | ParseErr {
  const name = opts?.name ?? 'value';
  const error = `${name} must be ${formatAllowed(allowed)}`;
  if (raw === undefined || raw === '') {
    if (opts?.default !== undefined) return { ok: true, value: opts.default };
    return { ok: false, error, status: 400 };
  }
  if ((allowed as readonly string[]).includes(raw)) {
    return { ok: true, value: raw as T };
  }
  return { ok: false, error, status: 400 };
}

export function parseBoundedInt(
  raw: string | undefined,
  opts: { default: number; min: number; max: number },
): number {
  if (raw === undefined || raw === '') return opts.default;
  const parsed = Number(raw);
  if (!Number.isInteger(parsed)) return opts.default;
  return Math.min(Math.max(parsed, opts.min), opts.max);
}
