'use client';

import { useEffect, useMemo, useRef, useState } from 'react';
import { SimAccountEntry, EnableStrategyConfig } from '@/lib/api';
import DiversificationCheck from './DiversificationCheck';

// Align with api/src/routes/live.ts HAS_MINI_INSTRUMENTS (includes SI/GC/NG).
const HAS_MINI_INSTRUMENTS = new Set([
  'ES.v.0', 'NQ.v.0', 'YM.v.0', 'RTY.v.0', 'CL.v.0', 'NG.v.0', 'GC.v.0', 'SI.v.0',
]);

const MINI_INSTRUMENT_MAP: Record<string, string> = {
  'ES.v.0': 'MES', 'NQ.v.0': 'MNQ', 'YM.v.0': 'MYM', 'RTY.v.0': 'M2K',
  'GC.v.0': 'MGC', 'CL.v.0': 'MCL', 'NG.v.0': 'MNG', 'SI.v.0': 'SIL',
};

const TITLE_ID = 'enable-live-title';
const FOCUSABLE =
  'button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled])';

// Blank limits are sent as absent fields. On a new assignment they remain
// absent; reactivation paths that support existing assignments preserve omitted
// configured limits. Broker and firm restrictions remain independently authoritative.

export function buildEnablePayload(opts: {
  accountId: number;
  contractSize: number;
  maxDrawdown: number | null;
  dailyLossLimit: number | null;
  maxPositions: number;
}): EnableStrategyConfig {
  return {
    sim_account_id: opts.accountId,
    contract_size: opts.contractSize,
    ...(opts.maxDrawdown !== null ? { max_drawdown: opts.maxDrawdown } : {}),
    ...(opts.dailyLossLimit !== null ? { daily_loss_limit: opts.dailyLossLimit } : {}),
    max_positions: opts.maxPositions,
  };
}

export function canSubmit(submitting: boolean, accountsLength: number): boolean {
  return !submitting && accountsLength > 0;
}

export function createSubmitGuard() {
  let locked = false;
  return {
    begin(): boolean {
      if (locked) return false;
      locked = true;
      return true;
    },
    end() {
      locked = false;
    },
  };
}

export function contractSizeInputProps(instrumentId: string): { min: number; step: number } {
  const hasMini = HAS_MINI_INSTRUMENTS.has(instrumentId);
  return hasMini ? { min: 0.1, step: 0.1 } : { min: 1, step: 1 };
}

export function miniInfoFor(
  instrumentId: string,
  contractSize: number,
): { symbol: string; quantity: number } | null {
  if (!HAS_MINI_INSTRUMENTS.has(instrumentId) || contractSize >= 1.0) return null;
  const symbol = MINI_INSTRUMENT_MAP[instrumentId];
  if (!symbol) return null;
  const quantity = Math.round(contractSize * 10);
  if (quantity <= 0) return null;
  return { symbol, quantity };
}

export function enableButtonLabel(
  submitting: boolean,
  miniInfo: { symbol: string; quantity: number } | null,
): string {
  if (submitting) return 'Enabling…';
  if (miniInfo) return `Enable ${miniInfo.quantity} ${miniInfo.symbol}`;
  return 'Enable Trading';
}

interface EnableLiveModalProps {
  winner: { id: string; name?: string; contract_size?: number; instrument_id?: string; max_drawdown?: number | null };
  accounts: SimAccountEntry[];
  onClose: () => void;
  onEnable: (winnerId: string, config: EnableStrategyConfig) => Promise<void>;
  onSaveDisabled?: (winnerId: string, config: EnableStrategyConfig) => Promise<void>;
  defaultAccountId?: number | null;
}

export default function EnableLiveModal({ winner, accounts, onClose, onEnable, onSaveDisabled, defaultAccountId }: EnableLiveModalProps) {
  const instrumentId = winner.instrument_id || '';
  const hasMini = HAS_MINI_INSTRUMENTS.has(instrumentId);
  const requiresInteger = !hasMini;
  const sizeProps = contractSizeInputProps(instrumentId);

  const initialAccountId = defaultAccountId && accounts.some((a) => a.id === defaultAccountId)
    ? defaultAccountId
    : accounts[0]?.id || 0;
  const [accountId, setAccountId] = useState(initialAccountId);
  const [contractSize, setContractSize] = useState(() => {
    const backtest = winner.contract_size || 1;
    if (requiresInteger && backtest < 1) return 1;
    return backtest;
  });
  // null omits the field from the POST. A configured Daily Loss Limit is an
  // internal breaker; max drawdown is stored as reference and telemetry.
  const [maxDrawdown, setMaxDrawdown] = useState<number | null>(null);
  const [dailyLossLimit, setDailyLossLimit] = useState<number | null>(null);
  const [maxPositions, setMaxPositions] = useState(1);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const panelRef = useRef<HTMLDivElement>(null);
  const submitGuardRef = useRef(createSubmitGuard());

  const miniInfo = useMemo(
    () => miniInfoFor(instrumentId, contractSize),
    [instrumentId, contractSize],
  );

  useEffect(() => {
    const previouslyFocused = document.activeElement instanceof HTMLElement
      ? document.activeElement
      : null;
    const first = panelRef.current?.querySelector<HTMLElement>(FOCUSABLE);
    first?.focus();
    return () => {
      previouslyFocused?.focus?.();
    };
  }, []);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== 'Escape') return;
      if (submitting) {
        e.preventDefault();
        return;
      }
      e.preventDefault();
      onClose();
    };
    document.addEventListener('keydown', onKey);
    return () => document.removeEventListener('keydown', onKey);
  }, [submitting, onClose]);

  async function handleSubmit() {
    if (submitting || !canSubmit(false, accounts.length)) return;
    if (!submitGuardRef.current.begin()) return;

    const payload = buildEnablePayload({
      accountId,
      contractSize,
      maxDrawdown,
      dailyLossLimit,
      maxPositions,
    });

    setSubmitting(true);
    setError(null);
    try {
      await onEnable(winner.id, payload);
      onClose();
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Failed to enable strategy');
    } finally {
      setSubmitting(false);
      submitGuardRef.current.end();
    }
  }

  async function handleSaveDisabled() {
    if (submitting || !onSaveDisabled || !canSubmit(false, accounts.length)) return;
    if (!submitGuardRef.current.begin()) return;
    setSubmitting(true);
    setError(null);
    try {
      await onSaveDisabled(winner.id, buildEnablePayload({
        accountId, contractSize, maxDrawdown, dailyLossLimit, maxPositions,
      }));
      onClose();
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Failed to save assignment');
    } finally {
      setSubmitting(false);
      submitGuardRef.current.end();
    }
  }

  if (accounts.length === 0) {
    return (
      <div className="fixed inset-0 bg-black/50 flex items-center justify-center z-50">
        <div
          ref={panelRef}
          role="dialog"
          aria-modal="true"
          aria-labelledby={TITLE_ID}
          className="bg-ralph-card border border-ralph-border rounded-lg p-6 max-w-md w-full mx-4"
        >
          <h3 id={TITLE_ID} className="text-lg font-semibold text-ralph-text mb-4">No Sim Accounts</h3>
          <p className="text-sm text-ralph-muted mb-4">
            You need to set up a sim account before enabling live trading.
          </p>
          <div className="flex justify-end gap-3">
            <button type="button" onClick={onClose} className="px-4 py-2 text-sm text-ralph-muted hover:text-ralph-text">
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

  const inputDisabled = submitting;

  return (
    <div className="fixed inset-0 bg-black/50 flex items-center justify-center z-50">
      <div
        ref={panelRef}
        role="dialog"
        aria-modal="true"
        aria-labelledby={TITLE_ID}
        className="bg-ralph-card border border-ralph-border rounded-lg p-6 max-w-lg w-full mx-4 max-h-[90vh] overflow-y-auto"
      >
        <h3 id={TITLE_ID} className="text-lg font-semibold text-ralph-text mb-4">
          Enable &quot;{winner.name || 'Strategy'}&quot; for Live Trading
        </h3>

        <div className="space-y-4">
          <div>
            <label className="block text-sm text-ralph-muted mb-1">Sim Account</label>
            <select
              value={accountId}
              onChange={(e) => setAccountId(Number(e.target.value))}
              disabled={inputDisabled}
              className="w-full bg-ralph-bg border border-ralph-border rounded px-3 py-2 text-ralph-text disabled:opacity-50"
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
              min={sizeProps.min}
              step={sizeProps.step}
              disabled={inputDisabled}
              className="w-full bg-ralph-bg border border-ralph-border rounded px-3 py-2 text-ralph-text disabled:opacity-50"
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
            Risk Limits
          </div>

          <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
            <div>
              <label className="block text-xs text-ralph-muted mb-1">Trailing Drawdown</label>
              <input
                type="number"
                value={maxDrawdown ?? ''}
                placeholder="optional — leave unset"
                onChange={(e) => setMaxDrawdown(e.target.value === '' ? null : Number(e.target.value))}
                min={500}
                step={500}
                disabled={inputDisabled}
                className="w-full bg-ralph-bg border border-ralph-border rounded px-3 py-2 text-ralph-text text-sm disabled:opacity-50"
              />
            </div>
            <div>
              <label className="block text-xs text-ralph-muted mb-1">Daily Loss Limit</label>
              <input
                type="number"
                value={dailyLossLimit ?? ''}
                placeholder="optional — leave unset"
                onChange={(e) => setDailyLossLimit(e.target.value === '' ? null : Number(e.target.value))}
                min={100}
                step={100}
                disabled={inputDisabled}
                className="w-full bg-ralph-bg border border-ralph-border rounded px-3 py-2 text-ralph-text text-sm disabled:opacity-50"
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
                disabled={inputDisabled}
                className="w-full bg-ralph-bg border border-ralph-border rounded px-3 py-2 text-ralph-text text-sm disabled:opacity-50"
              />
            </div>
          </div>
          <div className="text-xs text-ralph-muted">
            On a new assignment, leave a limit blank to keep it absent. Where a reactivation path supports an existing assignment, omitted fields preserve its configured limits. A positive per-seat Daily Loss Limit remains Ralph&apos;s enforced internal money-path breaker until explicitly changed. Trailing drawdown is stored for reference and telemetry, not an additional firm-floor or Ralph entry veto. Broker and firm restrictions still apply.
          </div>

          {error && (
            <div className="text-sm text-red-400 bg-red-500/10 border border-red-500/30 rounded px-3 py-2">
              {error}
            </div>
          )}
        </div>

        <div className="flex justify-end gap-3 mt-6">
          <button
            type="button"
            onClick={onClose}
            disabled={submitting}
            className="px-4 py-2 text-sm text-ralph-muted hover:text-ralph-text disabled:opacity-50"
          >
            Cancel
          </button>
          {onSaveDisabled && (
            <button
              type="button"
              onClick={handleSaveDisabled}
              disabled={submitting}
              className="px-4 py-2 text-sm border border-ralph-border text-ralph-text rounded hover:bg-ralph-bg disabled:opacity-50"
            >
              Save disabled
            </button>
          )}
          <button
            type="button"
            onClick={handleSubmit}
            disabled={submitting}
            className="px-4 py-2 text-sm bg-ralph-accent text-white rounded hover:bg-ralph-accent/80 disabled:opacity-50 disabled:cursor-not-allowed"
          >
            {enableButtonLabel(submitting, miniInfo)}
          </button>
        </div>
      </div>
    </div>
  );
}
