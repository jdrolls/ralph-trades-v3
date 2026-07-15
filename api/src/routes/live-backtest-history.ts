export type BacktestHistoryRow = {
  fresh_winner_id?: string | null;
  fresh_trades?: unknown;
  fresh_computed_at?: string | Date | null;
  fresh_score_at?: string | Date | null;
  fresh_data_start?: string | Date | null;
  fresh_backtest_end?: string | Date | null;
  fresh_window_days?: number | string | null;
  discovery_trades?: unknown;
  discovery_backtest_end?: string | Date | null;
};

export type BacktestSynchronizationStatus = 'current' | 'missing' | 'mismatched' | 'empty';

export type ExplorerBacktestTrade = {
  id: number;
  direction: 'Long' | 'Short';
  entry_price: number;
  exit_price: number;
  pnl: number;
  result: 'win' | 'loss';
  exit_reason: string | null;
  entry_time: string | null;
  exit_time: string | null;
  trading_day: string | null;
};

const TIMEZONE = 'America/New_York' as const;

function timestampMs(value: string | Date | null | undefined): number | null {
  if (value == null) return null;
  const ms = value instanceof Date ? value.getTime() : parseTimestamp(value);
  return Number.isFinite(ms) ? ms : null;
}

/** VectorizedBacktester stores naive timestamps as UTC instants. */
function parseTimestamp(value: string): number {
  const naive = value.match(/^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2}):(\d{2})(?:\.(\d{1,6}))?$/);
  if (!naive) return Date.parse(value);
  return Date.UTC(
    Number(naive[1]), Number(naive[2]) - 1, Number(naive[3]),
    Number(naive[4]), Number(naive[5]), Number(naive[6]),
    Number((naive[7] ?? '').slice(0, 3).padEnd(3, '0')) || 0,
  );
}

export function toUtcIso(value: string | Date | null | undefined): string | null {
  const ms = timestampMs(value);
  return ms == null ? null : new Date(ms).toISOString();
}

/** Format an instant as an offset-bearing ISO timestamp in America/New_York. */
export function toNewYorkIso(value: unknown): string | null {
  if (typeof value !== 'string' && !(value instanceof Date)) return null;
  const ms = timestampMs(value);
  if (ms == null) return null;

  const parts = new Intl.DateTimeFormat('en-US', {
    timeZone: TIMEZONE,
    year: 'numeric', month: '2-digit', day: '2-digit',
    hour: '2-digit', minute: '2-digit', second: '2-digit',
    hourCycle: 'h23', timeZoneName: 'longOffset',
  }).formatToParts(new Date(ms));
  const get = (type: Intl.DateTimeFormatPartTypes) => parts.find((p) => p.type === type)?.value;
  const offset = (get('timeZoneName') ?? 'GMT+00:00').replace('GMT', '');
  return `${get('year')}-${get('month')}-${get('day')}T${get('hour')}:${get('minute')}:${get('second')}${offset}`;
}

function finiteNumber(value: unknown, fallback = 0): number {
  const n = Number(value);
  return Number.isFinite(n) ? n : fallback;
}

function requiredFiniteNumber(value: unknown): number | null {
  if (value === null || value === undefined || value === '') return null;
  const n = Number(value);
  return Number.isFinite(n) ? n : null;
}

function rawValue(row: Record<string, unknown>, ...keys: string[]): unknown {
  for (const key of keys) {
    if (row[key] !== undefined && row[key] !== null) return row[key];
  }
  return null;
}

function normalizeTrades(raw: unknown): ExplorerBacktestTrade[] | null {
  if (!Array.isArray(raw)) return null;
  const trades: ExplorerBacktestTrade[] = [];
  for (const [id, item] of raw.entries()) {
    if (!item || typeof item !== 'object') return null;
    const row = item as Record<string, unknown>;
    const entryTime = toNewYorkIso(rawValue(row, 'EntryTime', 'entry_time'));
    const exitTime = toNewYorkIso(rawValue(row, 'ExitTime', 'CloseTime', 'exit_time', 'close_time'));
    const entryPrice = requiredFiniteNumber(rawValue(row, 'EntryPrice', 'entry_price'));
    const exitPrice = requiredFiniteNumber(rawValue(row, 'ExitPrice', 'exit_price'));
    const pnl = requiredFiniteNumber(rawValue(row, 'Profit', 'pnl'));
    const rawDirection = String(rawValue(row, 'Direction', 'direction') ?? '').toLowerCase();
    if (!entryTime || !exitTime || entryPrice == null || exitPrice == null || pnl == null
      || (rawDirection !== 'long' && rawDirection !== 'short')) return null;
    const direction = rawDirection === 'short' ? 'Short' as const : 'Long' as const;
    trades.push({
      id,
      direction,
      entry_price: entryPrice,
      exit_price: exitPrice,
      pnl,
      result: pnl > 0 ? 'win' as const : 'loss' as const,
      exit_reason: (() => {
        const reason = rawValue(row, 'ExitReason', 'exit_reason');
        return reason == null ? null : String(reason);
      })(),
      entry_time: entryTime,
      exit_time: exitTime,
      trading_day: (exitTime ?? entryTime)?.slice(0, 10) ?? null,
    });
  }
  return trades.sort((a, b) => (b.exit_time ?? b.entry_time ?? '').localeCompare(a.exit_time ?? a.entry_time ?? ''));
}

export function calculateBacktestAggregates(trades: ExplorerBacktestTrade[]) {
  const chronological = [...trades].sort(
    (a, b) => (a.exit_time ?? a.entry_time ?? '').localeCompare(b.exit_time ?? b.entry_time ?? ''),
  );
  let equity = 0;
  let peak = 0;
  let maxDrawdown = 0;
  let grossProfit = 0;
  let grossLoss = 0;
  let wins = 0;

  for (const trade of chronological) {
    equity += trade.pnl;
    peak = Math.max(peak, equity);
    maxDrawdown = Math.max(maxDrawdown, peak - equity);
    if (trade.pnl > 0) {
      wins += 1;
      grossProfit += trade.pnl;
    } else {
      grossLoss += Math.abs(trade.pnl);
    }
  }

  return {
    net_pnl: equity,
    profit_factor: grossLoss > 0 ? grossProfit / grossLoss : null,
    wins,
    losses: trades.length - wins,
    max_drawdown: maxDrawdown,
    total_trades: trades.length,
  };
}

function synchronized(scoreAt: BacktestHistoryRow['fresh_score_at'], payloadAt: BacktestHistoryRow['fresh_computed_at']) {
  const scoreMs = timestampMs(scoreAt);
  const payloadMs = timestampMs(payloadAt);
  return scoreMs != null && payloadMs != null && Math.abs(scoreMs - payloadMs) <= 1_000;
}

/**
 * Strict Explorer history contract. Discovery trades are deliberately ignored:
 * a missing/mismatched fresh payload must never be displayed beneath a fresh score.
 */
export function buildWinnerBacktestHistory(row: BacktestHistoryRow | undefined, winnerId: string) {
  const hasFreshRow = row?.fresh_winner_id != null;
  const scoreAt = toUtcIso(row?.fresh_score_at);
  const payloadAt = toUtcIso(row?.fresh_computed_at);
  let status: BacktestSynchronizationStatus;
  let reason: string | null = null;
  let trades: ExplorerBacktestTrade[] = [];

  if (!hasFreshRow) {
    status = 'missing';
    reason = 'No current fresh trade payload is stored for this winner.';
  } else if (!synchronized(row?.fresh_score_at, row?.fresh_computed_at)) {
    status = 'mismatched';
    reason = 'The fresh score and trade payload were computed at different times; old trades are suppressed.';
  } else {
    const normalized = normalizeTrades(row?.fresh_trades);
    if (normalized == null) {
      status = 'mismatched';
      reason = 'The synchronized fresh trade payload is malformed; all trades are suppressed.';
    } else {
      trades = normalized;
      status = trades.length === 0 ? 'empty' : 'current';
      if (status === 'empty') reason = 'The synchronized fresh window produced zero trades.';
    }
  }

  return {
    winner_id: winnerId,
    synchronization: {
      status,
      score_computed_at: scoreAt,
      payload_computed_at: payloadAt,
      reason,
    },
    window: {
      days: Math.max(1, Math.trunc(finiteNumber(row?.fresh_window_days, 30))),
      start: toUtcIso(row?.fresh_data_start),
      end: toUtcIso(row?.fresh_backtest_end),
      data_through: toUtcIso(row?.fresh_backtest_end),
      computed_at: payloadAt,
    },
    timezone: TIMEZONE,
    scale: { contracts: 1 as const, label: 'Per 1 contract' as const },
    aggregates: calculateBacktestAggregates(trades),
    trades,
  };
}

/**
 * Legacy live-strategy selection. Preserve discovery fallback only when no fresh
 * row exists. A present-but-empty fresh row is authoritative and stays empty.
 */
export function selectBacktestHistory(row: BacktestHistoryRow | undefined) {
  const useFresh = row?.fresh_winner_id != null && Array.isArray(row.fresh_trades);
  return {
    source: useFresh ? 'fresh' as const : 'discovery' as const,
    computed_at: useFresh ? row?.fresh_computed_at ?? null : null,
    backtest_end: useFresh ? row?.fresh_backtest_end ?? null : row?.discovery_backtest_end ?? null,
    trades: useFresh ? row?.fresh_trades : row?.discovery_trades,
  };
}
