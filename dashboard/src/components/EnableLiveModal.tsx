'use client';

import { useState, useMemo } from 'react';
import { SimAccountEntry, EnableStrategyConfig } from '@/lib/api';

// V4.0.4: Instrument contract size categories
const HAS_MINI_INSTRUMENTS = new Set([
  'ES.v.0', 'NQ.v.0', 'YM.v.0', 'RTY.v.0', 'GC.v.0', 'CL.v.0', 'NG.v.0',
]);

const MINI_INSTRUMENT_MAP: Record<string, string> = {
  'ES.v.0': 'MES', 'NQ.v.0': 'MNQ', 'YM.v.0': 'MYM', 'RTY.v.0': 'M2K',
  'GC.v.0': 'MGC', 'CL.v.0': 'MCL', 'NG.v.0': 'MNG',
};

interface EnableLiveModalProps {
  winner: { id: string; name?: string; contract_size?: number; instrument_id?: string; max_drawdown?: number | null };
  accounts: SimAccountEntry[];
  onClose: () => void;
  onEnable: (winnerId: string, config: EnableStrategyConfig) => void;
}

export default function EnableLiveModal({ winner, accounts, onClose, onEnable }: EnableLiveModalProps) {
  const instrumentId = winner.instrument_id || '';
  const hasMini = HAS_MINI_INSTRUMENTS.has(instrumentId);
  const requiresInteger = !hasMini; // no-mini and is-mini instruments need integer sizes

  const [accountId, setAccountId] = useState(accounts[0]?.id || 0);
  const [contractSize, setContractSize] = useState(() => {
    const backtest = winner.contract_size || 1;
    // If instrument requires integer and backtest was fractional, default to 1
    if (requiresInteger && backtest < 1) return 1;
    return backtest;
  });
  const [maxDrawdown, setMaxDrawdown] = useState(() => {
    if (winner.max_drawdown && Math.abs(winner.max_drawdown) > 0) {
      // Use backtest max drawdown (absolute value, rounded up to nearest 100)
      return Math.ceil(Math.abs(winner.max_drawdown) / 100) * 100;
    }
    return 2000;
  });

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
      <div className="bg-ralph-card border border-ralph-border rounded-lg p-6 max-w-md w-full mx-4">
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

          <div>
            <label className="block text-sm text-ralph-muted mb-1">Max Drawdown (emergency shutoff)</label>
            <input
              type="number"
              value={maxDrawdown}
              onChange={(e) => setMaxDrawdown(Number(e.target.value))}
              min={500}
              step={500}
              className="w-full bg-ralph-bg border border-ralph-border rounded px-3 py-2 text-ralph-text"
            />
            {winner.max_drawdown && (
              <div className="text-xs text-ralph-muted mt-1">From backtest: ${Math.abs(winner.max_drawdown).toLocaleString()}</div>
            )}
          </div>

          <div className="text-xs text-ralph-muted bg-ralph-bg rounded p-3">
            Runs exactly as backtested — same session, TP/SL, and parameters. No additional risk limits imposed.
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
