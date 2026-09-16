'use client';

import { useEffect, useMemo, useState } from 'react';
import { api, ActivationPreview, EligibilityGateCode, LiveStrategyEntry } from '@/lib/api';

const LABELS: Record<string, string> = {
  edge_rejected: 'Research edge is rejected',
  execution_verification_pending: 'Execution verification is pending',
  execution_failed: 'Execution verification failed',
  quarantined: 'Assignment is quarantined',
  inactive_account: 'Account is inactive',
};

export function newIdempotencyKey(): string {
  return globalThis.crypto?.randomUUID?.() ?? `${Date.now()}-${Math.random().toString(16).slice(2)}`;
}

interface Props {
  assignment: LiveStrategyEntry;
  onClose: () => void;
  onActivated: () => Promise<void> | void;
}

export default function AssignmentActivationModal({ assignment, onClose, onActivated }: Props) {
  const [preview, setPreview] = useState<ActivationPreview | null>(null);
  const [selected, setSelected] = useState<EligibilityGateCode[]>([]);
  const [reason, setReason] = useState('');
  const [expiresAt, setExpiresAt] = useState('');
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [requestKey] = useState(newIdempotencyKey);

  useEffect(() => {
    let active = true;
    api.liveActivationPreview(assignment.id)
      .then((value) => {
        if (!active) return;
        setPreview(value);
        setSelected(value.waivable_gate_codes);
      })
      .catch((e) => active && setError(e instanceof Error ? e.message : 'Preview failed'));
    return () => { active = false; };
  }, [assignment.id]);

  const overrideRequired = (preview?.waivable_gate_codes.length ?? 0) > 0;
  const allWaiversSelected = useMemo(
    () => preview?.waivable_gate_codes.every((code) => selected.includes(code)) ?? false,
    [preview, selected],
  );
  const blocked = Boolean(preview?.operational_blockers.length);

  const toggle = (code: EligibilityGateCode) => {
    setSelected((current) => current.includes(code)
      ? current.filter((item) => item !== code)
      : [...current, code]);
  };

  const submit = async () => {
    if (!preview || blocked || submitting) return;
    if (overrideRequired && (!allWaiversSelected || reason.trim().length < 8)) {
      setError('Select every displayed waiver and enter a specific reason (at least 8 characters).');
      return;
    }
    setSubmitting(true);
    setError(null);
    try {
      await api.liveActivateAssignment(assignment.id, {
        mode: overrideRequired ? 'override' : 'normal',
        expected_updated_at: preview.updated_at,
        preview_fingerprint: preview.fingerprint,
        idempotency_key: requestKey,
        ...(overrideRequired ? {
          reason: reason.trim(),
          gate_codes: selected,
          expires_at: expiresAt ? new Date(expiresAt).toISOString() : null,
        } : {}),
      });
      await onActivated();
      onClose();
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Activation failed');
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div className="fixed inset-0 bg-black/60 flex items-center justify-center z-50">
      <div role="dialog" aria-modal="true" aria-labelledby="activation-title" className="bg-ralph-card border border-ralph-border rounded-lg p-6 max-w-xl w-full mx-4 max-h-[90vh] overflow-y-auto">
        <h3 id="activation-title" className="text-lg font-semibold text-ralph-text">Review activation</h3>
        <p className="text-sm text-ralph-muted mt-1">
          {assignment.winner_name} on {assignment.account_name} · assignment {assignment.id}
        </p>

        {!preview && !error && <p className="text-sm text-ralph-muted mt-5">Loading current eligibility…</p>}

        {preview && (
          <div className="space-y-4 mt-5">
            <div className="grid grid-cols-2 gap-3 text-sm">
              <div className="bg-ralph-bg rounded p-3"><span className="text-ralph-muted">Evidence</span><br />{preview.edge_status ?? 'unknown'} / {preview.execution_status ?? 'unknown'}</div>
              <div className="bg-ralph-bg rounded p-3"><span className="text-ralph-muted">Runtime</span><br />{preview.runtime.acknowledged ? 'Loaded exact revision' : 'Awaiting executor acknowledgement'}</div>
            </div>

            <div className="bg-ralph-bg rounded p-3 text-sm text-ralph-muted">
              <div><span className="text-ralph-text">Route:</span> {preview.configuration.master?.broker_account_name ?? preview.configuration.master?.name ?? assignment.account_name}</div>
              <div><span className="text-ralph-text">Followers:</span> {preview.configuration.active_followers?.length
                ? preview.configuration.active_followers.map((follower) => `${follower.account_name ?? follower.id} (${follower.status ?? 'unknown'})`).join(', ')
                : 'none'}</div>
              <div><span className="text-ralph-text">Limits:</span> {preview.configuration.assignment?.contract_size ?? assignment.contract_size} contract(s), {preview.configuration.assignment?.max_positions ?? assignment.max_positions} max position(s), ${preview.configuration.assignment?.daily_loss_limit ?? 'disabled'} daily loss, ${preview.configuration.assignment?.max_drawdown ?? 'disabled'} drawdown</div>
            </div>

            {preview.operational_blockers.length > 0 && (
              <div className="border border-red-500/40 bg-red-500/10 rounded p-3 text-sm text-red-300">
                Activation unavailable: {preview.operational_blockers.map((g) => LABELS[g] ?? g).join('; ')}. These safety gates cannot be waived.
              </div>
            )}

            {overrideRequired && (
              <div className="border border-yellow-500/40 bg-yellow-500/10 rounded p-4 space-y-3">
                <div className="text-sm font-semibold text-yellow-200">Explicit owner override</div>
                <p className="text-xs text-yellow-100/80">The evidence remains unchanged. This authorization applies only to this account and exact configuration.</p>
                {preview.waivable_gate_codes.map((code) => (
                  <label key={code} className="flex gap-2 text-sm text-ralph-text">
                    <input type="checkbox" checked={selected.includes(code)} onChange={() => toggle(code)} disabled={submitting} />
                    I accept: {LABELS[code] ?? code}
                  </label>
                ))}
                <label className="block text-xs text-ralph-muted">Reason
                  <textarea value={reason} onChange={(e) => setReason(e.target.value)} disabled={submitting} className="mt-1 w-full min-h-20 bg-ralph-bg border border-ralph-border rounded p-2 text-sm text-ralph-text" />
                </label>
                <label className="block text-xs text-ralph-muted">Optional expiration
                  <input type="datetime-local" value={expiresAt} onChange={(e) => setExpiresAt(e.target.value)} disabled={submitting} className="mt-1 w-full bg-ralph-bg border border-ralph-border rounded p-2 text-sm text-ralph-text" />
                </label>
              </div>
            )}

            {!overrideRequired && !blocked && (
              <div className="border border-green-500/30 bg-green-500/10 rounded p-3 text-sm text-green-300">All eligibility checks currently pass.</div>
            )}
          </div>
        )}

        {error && <div className="mt-4 border border-red-500/40 bg-red-500/10 rounded p-3 text-sm text-red-300">{error}</div>}

        <div className="flex justify-end gap-3 mt-6">
          <button type="button" onClick={onClose} disabled={submitting} className="px-4 py-2 text-sm text-ralph-muted">Cancel</button>
          <button type="button" onClick={submit} disabled={!preview || blocked || submitting} className="px-4 py-2 text-sm bg-ralph-accent text-white rounded disabled:opacity-40">
            {submitting ? 'Activating…' : overrideRequired ? 'Authorize override and enable' : 'Enable assignment'}
          </button>
        </div>
      </div>
    </div>
  );
}
