'use client';

import { useState } from 'react';
import { SimAccountEntry, EnableStrategyConfig } from '@/lib/api';

interface EnableLiveModalProps {
  winner: { id: string; name?: string; contract_size?: number };
  accounts: SimAccountEntry[];
  onClose: () => void;
  onEnable: (winnerId: string, config: EnableStrategyConfig) => void;
}

export default function EnableLiveModal({ winner, accounts, onClose, onEnable }: EnableLiveModalProps) {
  const [accountId, setAccountId] = useState(accounts[0]?.id || 0);
  const [contractSize, setContractSize] = useState(winner.contract_size || 1);
  const [maxPositions, setMaxPositions] = useState(1);
  const [dailyLossLimit, setDailyLossLimit] = useState(500);
  const [maxDrawdown, setMaxDrawdown] = useState(2000);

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
              min={0.1}
              step={0.1}
              className="w-full bg-ralph-bg border border-ralph-border rounded px-3 py-2 text-ralph-text"
            />
            {winner.contract_size && (
              <div className="text-xs text-ralph-muted mt-1">From backtest: {winner.contract_size}</div>
            )}
          </div>

          <div className="grid grid-cols-2 gap-4">
            <div>
              <label className="block text-sm text-ralph-muted mb-1">Max Positions</label>
              <input
                type="number"
                value={maxPositions}
                onChange={(e) => setMaxPositions(Number(e.target.value))}
                min={1}
                className="w-full bg-ralph-bg border border-ralph-border rounded px-3 py-2 text-ralph-text"
              />
            </div>
            <div>
              <label className="block text-sm text-ralph-muted mb-1">Daily Loss Limit</label>
              <input
                type="number"
                value={dailyLossLimit}
                onChange={(e) => setDailyLossLimit(Number(e.target.value))}
                min={100}
                step={100}
                className="w-full bg-ralph-bg border border-ralph-border rounded px-3 py-2 text-ralph-text"
              />
            </div>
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
          </div>

          <div className="text-xs text-ralph-muted bg-ralph-bg rounded p-3">
            <strong>Session:</strong> Uses strategy&apos;s backtest session (RTH)
            <br />
            <strong>TP/SL:</strong> Uses strategy&apos;s parameters (no override)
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
              max_positions: maxPositions,
              daily_loss_limit: dailyLossLimit,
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
