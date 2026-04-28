'use client';

import { useState, useMemo } from 'react';
import { SimAccountEntry, EnableStrategyConfig } from '@/lib/api';
import DiversificationCheck from './DiversificationCheck';

// V4.0.4: Instrument contract size categories
const HAS_MINI_INSTRUMENTS = new Set([
  'ES.v.0', 'NQ.v.0', 'YM.v.0', 'RTY.v.0', 'GC.v.0', 'CL.v.0', 'NG.v.0',
]);

const MINI_INSTRUMENT_MAP: Record<string, string> = {
  'ES.v.0': 'MES', 'NQ.v.0': 'MNQ', 'YM.v.0': 'MYM', 'RTY.v.0': 'M2K',
  'GC.v.0': 'MGC', 'CL.v.0': 'MCL', 'NG.v.0': 'MNG',
};

// V4.0.6: Apex account risk limits by account size
// These match the Apex simulator in engine/src/core/apex.py APEX_V4_ACCOUNTS
const APEX_ACCOUNT_LIMITS: Record<number, { trailing_drawdown: number; daily_loss_limit: number }> = {
  25000:  { trailing_drawdown: 1000, daily_loss_limit: 500 },
  50000:  { trailing_drawdown: 2000, daily_loss_limit: 1000 },
  100000: { trailing_drawdown: 3000, daily_loss_limit: 1500 },
  150000: { trailing_drawdown: 4000, daily_loss_limit: 2000 },
};

// Default to 50K account limits (most common)
const DEFAULT_APEX_LIMITS = APEX_ACCOUNT_LIMITS[50000];

interface EnableLiveModalProps {
  winner: { id: string; name?: string; contract_size?: number; instrument_id?: string; max_drawdown?: number | null };
  accounts: SimAccountEntry[];
  onClose: () => void;
  onEnable: (winnerId: string, config: EnableStrategyConfig) => void;
  defaultAccountId?: number | null;
}

export default function EnableLiveModal({ winner, accounts, onClose, onEnable, defaultAccountId }: EnableLiveModalProps) {
  const instrumentId = winner.instrument_id || '';
  const hasMini = HAS_MINI_INSTRUMENTS.has(instrumentId);
  const requiresInteger = !hasMini; // no-mini and is-mini instruments need integer sizes

  const initialAccountId = defaultAccountId && accounts.some((a) => a.id === defaultAccountId)
    ? defaultAccountId
    : accounts[0]?.id || 0;
  const [accountId, setAccountId] = useState(initialAccountId);
  const [contractSize, setContractSize] = useState(() => {
    const backtest = winner.contract_size || 1;
    // If instrument requires integer and backtest was fractional, default to 1
    if (requiresInteger && backtest < 1) return 1;
    return backtest;
  });
  // V4.0.6: Auto-populate from Apex 50K account rules (not backtest max_drawdown)
  const [maxDrawdown, setMaxDrawdown] = useState(DEFAULT_APEX_LIMITS.trailing_drawdown);
  const [dailyLossLimit, setDailyLossLimit] = useState(DEFAULT_APEX_LIMITS.daily_loss_limit);
  const [maxPositions, setMaxPositions] = useState(1);

  // V4.0.4: Compute mini translation info
  const miniInfo = useMemo(() => {
    if (!hasMini || contractSize >= 1.0) return null;
    const miniSymbol = MINI_INSTRUMENT_MAP[instrumentId];
    if (!miniSymbol) return null;
    const miniQty = Math.round(contractSize * 10);
    if (miniQty <= 0) return null;
    return { symbol: miniSymbol, quantity: miniQty };
  }, [hasMini, contractSize, instrumentId]);

  if (accounts.length === 0) {
    return (
      <div className="fixed inset-0 bg-black/50 flex items-center justify-center z-50">
        <div className="bg-ralph-card border border-ralph-border rounded-lg p-6 max-w-md w-full mx-4">
          <h3 className="text-lg font-semibold text-ralph-text mb-4">No Sim Accounts</h3>
          <p className="text-sm text-ralph-muted mb-4">
            You need to set up a sim account before enabling live trading.
          </p>
          <div className="flex justify-end gap-3">
            <button onClick={onClose} className="px-4 py-2 text-sm text-ralph-muted hover:text-ralph-text">
              Cancel
            </button>
            <a
              href="/live/accounts"
              className="px-4 py-2 text-sm bg-ralph-accent text-white rounded hover:bg-ralph-accent/80"
            >
              Set Up Account
            </a>
          </div>
        </div>
      </div>
    );
  }

  return (
    <div className="fixed inset-0 bg-black/50 flex items-center justify-center z-50">
      <div className="bg-ralph-card border border-ralph-border rounded-lg p-6 max-w-lg w-full mx-4 max-h-[90vh] overflow-y-auto">
        <h3 className="text-lg font-semibold text-ralph-text mb-4">
          Enable &quot;{winner.name || 'Strategy'}&quot; for Live Trading
        </h3>

        <div className="space-y-4">
          <div>
            <label className="block text-sm text-ralph-muted mb-1">Sim Account</label>
            <select
              value={accountId}
              onChange={(e) => setAccountId(Number(e.target.value))}
              className="w-full bg-ralph-bg border border-ralph-border rounded px-3 py-2 text-ralph-text"
            >
              {accounts.map((a) => (
                <option key={a.id} value={a.id}>{a.name} ({a.environment})</option>
              ))}
            </select>
          </div>

          {accountId > 0 && winner.id && (
            <DiversificationCheck winnerId={winner.id} accountId={accountId} />
          )}

          <div>
            <label className="block text-sm text-ralph-muted mb-1">Contract Size</label>
            <input
              type="number"
              value={contractSize}
              onChange={(e) => setContractSize(Number(e.target.value))}
              min={requiresInteger ? 1 : 0.1}
              step={requiresInteger ? 1 : 0.1}
              className="w-full bg-ralph-bg border border-ralph-border rounded px-3 py-2 text-ralph-text"
            />
            {winner.contract_size && winner.contract_size < 1 && requiresInteger && (
              <div className="text-xs text-yellow-400 mt-1">
                Backtest used {winner.contract_size} contracts, but {instrumentId.replace('.v.0', '')} has no mini equivalent. Minimum is 1.
              </div>
            )}
            {winner.contract_size && !requiresInteger && (
              <div className="text-xs text-ralph-muted mt-1">From backtest: {winner.contract_size}</div>
            )}
            {miniInfo && (
              <div className="text-xs text-blue-400 mt-1">
                = {miniInfo.quantity} {miniInfo.symbol} contract{miniInfo.quantity > 1 ? 's' : ''}
              </div>
            )}
          </div>

          <div className="text-xs font-semibold text-ralph-muted uppercase tracking-wide pt-2">
            Apex Risk Limits (50K Account)
          </div>

          <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
            <div>
              <label className="block text-xs text-ralph-muted mb-1">Trailing Drawdown</label>
              <input
                type="number"
                value={maxDrawdown}
                onChange={(e) => setMaxDrawdown(Number(e.target.value))}
                min={500}
                step={500}
                className="w-full bg-ralph-bg border border-ralph-border rounded px-3 py-2 text-ralph-text text-sm"
              />
            </div>
            <div>
              <label className="block text-xs text-ralph-muted mb-1">Daily Loss Limit</label>
              <input
                type="number"
                value={dailyLossLimit}
                onChange={(e) => setDailyLossLimit(Number(e.target.value))}
                min={100}
                step={100}
                className="w-full bg-ralph-bg border border-ralph-border rounded px-3 py-2 text-ralph-text text-sm"
              />
            </div>
            <div>
              <label className="block text-xs text-ralph-muted mb-1">Max Positions</label>
              <input
                type="number"
                value={maxPositions}
                onChange={(e) => setMaxPositions(Number(e.target.value))}
                min={1}
                max={10}
                step={1}
                className="w-full bg-ralph-bg border border-ralph-border rounded px-3 py-2 text-ralph-text text-sm"
              />
            </div>
          </div>
          <div className="text-xs text-ralph-muted">
            Auto-populated from Apex 50K rules. Executor enforces these per-day to match backtested Apex simulation.
          </div>
        </div>

        <div className="flex justify-end gap-3 mt-6">
          <button onClick={onClose} className="px-4 py-2 text-sm text-ralph-muted hover:text-ralph-text">
            Cancel
          </button>
          <button
            onClick={() => onEnable(winner.id, {
              sim_account_id: accountId,
              contract_size: contractSize,
              max_drawdown: maxDrawdown,
              daily_loss_limit: dailyLossLimit,
              max_positions: maxPositions,
            })}
            className="px-4 py-2 text-sm bg-ralph-accent text-white rounded hover:bg-ralph-accent/80"
          >
            Enable Trading
          </button>
        </div>
      </div>
    </div>
  );
}
