'use client';

import { useState } from 'react';

interface AddDecisionModalProps {
  onClose: () => void;
  onSubmit: (data: {
    decision_date: string;
    accounts_purchased: number;
    total_spent: number;
    strategies_selected: unknown;
    rationale?: string;
    portfolio_status: unknown;
  }) => Promise<void>;
}

function todayISO(): string {
  return new Date().toISOString().slice(0, 10);
}

function tryParseJSON(input: string): { ok: true; value: unknown } | { ok: false; error: string } {
  const trimmed = input.trim();
  if (!trimmed) return { ok: true, value: null };
  try {
    return { ok: true, value: JSON.parse(trimmed) };
  } catch (e) {
    return { ok: false, error: e instanceof Error ? e.message : 'Invalid JSON' };
  }
}

export default function AddDecisionModal({ onClose, onSubmit }: AddDecisionModalProps) {
  const [decisionDate, setDecisionDate] = useState<string>(todayISO());
  const [accountsPurchased, setAccountsPurchased] = useState<string>('0');
  const [totalSpent, setTotalSpent] = useState<string>('0');
  const [rationale, setRationale] = useState<string>('');
  const [strategiesSelected, setStrategiesSelected] = useState<string>('');
  const [portfolioStatus, setPortfolioStatus] = useState<string>('');
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const accountsNum = parseInt(accountsPurchased || '0', 10);
  const spentNum = parseFloat(totalSpent || '0');
  const canSubmit = !!decisionDate && Number.isFinite(accountsNum) && Number.isFinite(spentNum);

  async function handleSubmit() {
    if (!canSubmit) return;

    const strategiesParsed = tryParseJSON(strategiesSelected);
    if (!strategiesParsed.ok) {
      setError(`strategies_selected: ${strategiesParsed.error}`);
      return;
    }
    const portfolioParsed = tryParseJSON(portfolioStatus);
    if (!portfolioParsed.ok) {
      setError(`portfolio_status: ${portfolioParsed.error}`);
      return;
    }

    setSubmitting(true);
    setError(null);
    try {
      await onSubmit({
        decision_date: decisionDate,
        accounts_purchased: accountsNum,
        total_spent: spentNum,
        strategies_selected: strategiesParsed.value,
        rationale: rationale.trim() || undefined,
        portfolio_status: portfolioParsed.value,
      });
      onClose();
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Failed to log decision');
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <div className="fixed inset-0 bg-black/50 flex items-center justify-center z-50">
      <div className="bg-ralph-card border border-ralph-border rounded-lg p-6 max-w-lg w-full mx-4 max-h-[90vh] overflow-y-auto">
        <h3 className="text-lg font-semibold text-ralph-text mb-4">Log Weekly Decision</h3>

        <div className="space-y-4">
          <div className="grid grid-cols-3 gap-3">
            <div>
              <label className="block text-sm text-ralph-muted mb-1">Decision Date</label>
              <input
                type="date"
                value={decisionDate}
                onChange={(e) => setDecisionDate(e.target.value)}
                className="w-full bg-ralph-bg border border-ralph-border rounded px-3 py-2 text-ralph-text"
              />
            </div>
            <div>
              <label className="block text-sm text-ralph-muted mb-1">Accounts Purchased</label>
              <input
                type="number"
                value={accountsPurchased}
                onChange={(e) => setAccountsPurchased(e.target.value)}
                min="0"
                step="1"
                className="w-full bg-ralph-bg border border-ralph-border rounded px-3 py-2 text-ralph-text"
              />
            </div>
            <div>
              <label className="block text-sm text-ralph-muted mb-1">Total Spent (USD)</label>
              <input
                type="number"
                value={totalSpent}
                onChange={(e) => setTotalSpent(e.target.value)}
                min="0"
                step="0.01"
                className="w-full bg-ralph-bg border border-ralph-border rounded px-3 py-2 text-ralph-text"
              />
            </div>
          </div>

          <div>
            <label className="block text-sm text-ralph-muted mb-1">Rationale</label>
            <textarea
              value={rationale}
              onChange={(e) => setRationale(e.target.value)}
              rows={3}
              placeholder="Why these strategies/firms this week..."
              className="w-full bg-ralph-bg border border-ralph-border rounded px-3 py-2 text-ralph-text"
            />
          </div>

          <div>
            <label className="block text-sm text-ralph-muted mb-1">
              Strategies Selected (JSON, optional)
            </label>
            <textarea
              value={strategiesSelected}
              onChange={(e) => setStrategiesSelected(e.target.value)}
              rows={3}
              placeholder={'e.g. [{"winner_id": "abc", "firm": "tradeify"}]'}
              className="w-full bg-ralph-bg border border-ralph-border rounded px-3 py-2 text-ralph-text font-mono text-xs"
            />
          </div>

          <div>
            <label className="block text-sm text-ralph-muted mb-1">
              Portfolio Status (JSON, optional)
            </label>
            <textarea
              value={portfolioStatus}
              onChange={(e) => setPortfolioStatus(e.target.value)}
              rows={3}
              placeholder={'e.g. {"funded": 2, "eval": 5, "blown": 1}'}
              className="w-full bg-ralph-bg border border-ralph-border rounded px-3 py-2 text-ralph-text font-mono text-xs"
            />
          </div>

          {error && (
            <div className="text-sm text-red-400 bg-red-500/10 border border-red-500/30 rounded px-3 py-2">
              {error}
            </div>
          )}
        </div>

        <div className="flex justify-end gap-3 mt-6">
          <button
            onClick={onClose}
            disabled={submitting}
            className="px-4 py-2 text-sm text-ralph-muted hover:text-ralph-text disabled:opacity-50"
          >
            Cancel
          </button>
          <button
            onClick={handleSubmit}
            disabled={!canSubmit || submitting}
            className="px-4 py-2 text-sm bg-ralph-accent text-white rounded hover:bg-ralph-accent/80 disabled:opacity-50 disabled:cursor-not-allowed"
          >
            {submitting ? 'Logging...' : 'Log Decision'}
          </button>
        </div>
      </div>
    </div>
  );
}
