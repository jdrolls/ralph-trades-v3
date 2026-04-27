'use client';

import { useState } from 'react';
import { PropFarmAccount } from '@/lib/api';

interface AddPayoutModalProps {
  accounts: PropFarmAccount[];
  onClose: () => void;
  onSubmit: (data: {
    account_id: number;
    amount: number;
    payout_date: string;
    processing_days?: number;
    notes?: string;
  }) => Promise<void>;
}

const FIRM_LABEL: Record<string, string> = {
  apex: 'APEX',
  tradeify: 'TRADEIFY',
  mffu: 'MFFU',
  bulenox: 'BULENOX',
  lucid: 'LUCID',
};

function todayISO(): string {
  return new Date().toISOString().slice(0, 10);
}

export default function AddPayoutModal({ accounts, onClose, onSubmit }: AddPayoutModalProps) {
  const [accountId, setAccountId] = useState<number>(accounts[0]?.id || 0);
  const [amount, setAmount] = useState<string>('');
  const [payoutDate, setPayoutDate] = useState<string>(todayISO());
  const [processingDays, setProcessingDays] = useState<string>('');
  const [notes, setNotes] = useState<string>('');
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const amountNum = parseFloat(amount);
  const canSubmit = accountId > 0 && Number.isFinite(amountNum) && amountNum > 0 && payoutDate;

  if (accounts.length === 0) {
    return (
      <div className="fixed inset-0 bg-black/50 flex items-center justify-center z-50">
        <div className="bg-ralph-card border border-ralph-border rounded-lg p-6 max-w-md w-full mx-4">
          <h3 className="text-lg font-semibold text-ralph-text mb-4">No Prop Farm Accounts</h3>
          <p className="text-sm text-ralph-muted mb-4">
            Add a prop farm account before recording a payout.
          </p>
          <div className="flex justify-end">
            <button onClick={onClose} className="px-4 py-2 text-sm text-ralph-muted hover:text-ralph-text">
              Close
            </button>
          </div>
        </div>
      </div>
    );
  }

  async function handleSubmit() {
    if (!canSubmit) return;
    setSubmitting(true);
    setError(null);
    try {
      await onSubmit({
        account_id: accountId,
        amount: amountNum,
        payout_date: payoutDate,
        processing_days: processingDays ? parseInt(processingDays, 10) : undefined,
        notes: notes.trim() || undefined,
      });
      onClose();
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Failed to record payout');
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <div className="fixed inset-0 bg-black/50 flex items-center justify-center z-50">
      <div className="bg-ralph-card border border-ralph-border rounded-lg p-6 max-w-md w-full mx-4">
        <h3 className="text-lg font-semibold text-ralph-text mb-4">Record Payout</h3>

        <div className="space-y-4">
          <div>
            <label className="block text-sm text-ralph-muted mb-1">Account</label>
            <select
              value={accountId}
              onChange={(e) => setAccountId(Number(e.target.value))}
              className="w-full bg-ralph-bg border border-ralph-border rounded px-3 py-2 text-ralph-text"
            >
              {accounts.map((a) => {
                const firmLabel = FIRM_LABEL[a.firm] || a.firm.toUpperCase();
                const label = a.account_name
                  ? `${firmLabel} · ${a.account_name}`
                  : `${firmLabel} · #${a.id}`;
                return (
                  <option key={a.id} value={a.id}>
                    {label} ({a.status})
                  </option>
                );
              })}
            </select>
          </div>

          <div className="grid grid-cols-2 gap-3">
            <div>
              <label className="block text-sm text-ralph-muted mb-1">Amount (USD)</label>
              <input
                type="number"
                value={amount}
                onChange={(e) => setAmount(e.target.value)}
                min="0"
                step="0.01"
                placeholder="e.g. 1500.00"
                className="w-full bg-ralph-bg border border-ralph-border rounded px-3 py-2 text-ralph-text"
              />
            </div>
            <div>
              <label className="block text-sm text-ralph-muted mb-1">Payout Date</label>
              <input
                type="date"
                value={payoutDate}
                onChange={(e) => setPayoutDate(e.target.value)}
                className="w-full bg-ralph-bg border border-ralph-border rounded px-3 py-2 text-ralph-text"
              />
            </div>
          </div>

          <div>
            <label className="block text-sm text-ralph-muted mb-1">Processing Days (optional)</label>
            <input
              type="number"
              value={processingDays}
              onChange={(e) => setProcessingDays(e.target.value)}
              min="0"
              step="1"
              placeholder="e.g. 3"
              className="w-full bg-ralph-bg border border-ralph-border rounded px-3 py-2 text-ralph-text"
            />
          </div>

          <div>
            <label className="block text-sm text-ralph-muted mb-1">Notes (optional)</label>
            <textarea
              value={notes}
              onChange={(e) => setNotes(e.target.value)}
              rows={3}
              placeholder="Cycle number, payout method, anomalies..."
              className="w-full bg-ralph-bg border border-ralph-border rounded px-3 py-2 text-ralph-text"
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
            {submitting ? 'Recording...' : 'Record Payout'}
          </button>
        </div>
      </div>
    </div>
  );
}
