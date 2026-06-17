/**
 * #656: Pure transform for the strategy-detail "recent backtest trades" table.
 *
 * Takes the raw `runs.raw_results->'trades'` array (discovery backtest, records
 * shaped by the vectorized backtester), keeps the last `windowDays` of the
 * backtest's OWN window (anchored to the latest backtest exit, NOT clock-now,
 * so it tracks the data window even when discovery is stale), scales the
 * per-1-contract dollar `Profit` to the live seat's contract size, and
 * normalizes Direction/prices into the wire shape the dashboard renders.
 *
 * Extracted so the window/scaling/normalization logic is unit-testable without
 * a database (api/src/lib/backtest-window.test.ts) — the contract-scaling and
 * window-anchor branches are the silent-wrong-number surface on a money view.
 */

export interface RawBacktestTrade {
  EntryTime?: string | null;
  ExitTime?: string | null;
  CloseTime?: string | null;
  Direction?: string | null;
  EntryPrice?: number | null;
  ExitPrice?: number | null;
  ExitReason?: string | null;
  Profit?: number | null;
}

export interface NormalizedBacktestTrade {
  id: number;
  direction: 'Long' | 'Short';
  entry_price: number;
  exit_price: number;
  pnl: number;
  exit_reason: string | null;
  entry_time: string | null;
  exit_time: string | null;
}

export interface BacktestWindowResult {
  trades: NormalizedBacktestTrade[];
  /** ISO timestamp of the latest backtest exit shown — the window anchor. Null if no parseable trades. */
  latest_trade_at: string | null;
  /** Count of all raw backtest trades (the denominator), before windowing. */
  total_backtest_trades: number;
}

const DAY_MS = 86_400_000;

/** Exit instant for a trade in epoch ms, falling back ExitTime → CloseTime → EntryTime. NaN if none parse. */
function exitMs(t: RawBacktestTrade): number {
  const v = t.ExitTime ?? t.CloseTime ?? t.EntryTime;
  const ms = v ? Date.parse(v) : NaN;
  return Number.isFinite(ms) ? ms : NaN;
}

/**
 * @param rawTrades        the raw_results->'trades' value (any shape; non-arrays yield an empty result)
 * @param windowDays       how many days back from the latest exit to keep
 * @param contractMultiplier  positive multiplier applied to per-1-contract Profit (caller passes 1 when the
 *                            seat's contract size is unknown — see scaled_to_contracts handling in the route)
 */
export function filterBacktestWindow(
  rawTrades: unknown,
  windowDays: number,
  contractMultiplier: number,
): BacktestWindowResult {
  const raw: RawBacktestTrade[] = Array.isArray(rawTrades) ? (rawTrades as RawBacktestTrade[]) : [];
  // Guard the multiplier itself — a non-positive/NaN value would silently zero or NaN every pnl.
  const mult = Number.isFinite(contractMultiplier) && contractMultiplier > 0 ? contractMultiplier : 1;

  // NOTE: seed is NaN and `ms > NaN` is always false, so a naive reduce never updates the max —
  // guard the seed explicitly (this exact bug silently disabled the whole 14-day window).
  let latestExitMs = NaN;
  for (const t of raw) {
    const ms = exitMs(t);
    if (Number.isFinite(ms) && (!Number.isFinite(latestExitMs) || ms > latestExitMs)) {
      latestExitMs = ms;
    }
  }
  // When NO trade has a parseable date, windowFloor is NaN and the filter keeps everything
  // (better to show the unfiltered backtest than to silently render an empty table).
  const windowFloorMs = Number.isFinite(latestExitMs) ? latestExitMs - windowDays * DAY_MS : NaN;

  const trades = raw
    .filter((t) => {
      const ms = exitMs(t);
      if (Number.isFinite(windowFloorMs)) {
        return Number.isFinite(ms) && ms >= windowFloorMs;
      }
      return true; // no usable anchor → keep all
    })
    .sort((a, b) => {
      const am = exitMs(a);
      const bm = exitMs(b);
      // Push unparseable-date rows to the end rather than letting NaN scramble the sort.
      if (!Number.isFinite(am) && !Number.isFinite(bm)) return 0;
      if (!Number.isFinite(am)) return 1;
      if (!Number.isFinite(bm)) return -1;
      return bm - am;
    })
    .map((t, i) => ({
      id: i,
      direction: (t.Direction === 'Short' ? 'Short' : 'Long') as 'Long' | 'Short',
      entry_price: Number(t.EntryPrice) || 0,
      exit_price: Number(t.ExitPrice) || 0,
      pnl: (Number(t.Profit) || 0) * mult,
      exit_reason: t.ExitReason ?? null,
      entry_time: t.EntryTime ?? null,
      exit_time: t.ExitTime ?? t.CloseTime ?? null,
    }));

  return {
    trades,
    latest_trade_at: Number.isFinite(latestExitMs) ? new Date(latestExitMs).toISOString() : null,
    total_backtest_trades: raw.length,
  };
}
