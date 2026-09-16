'use client';

import { useEffect, useState } from 'react';
import { api, AuthorizationEvent, LiveAuthorization, LiveStrategyEntry } from '@/lib/api';

interface Props {
  assignment: LiveStrategyEntry;
  onClose: () => void;
  onChanged: () => Promise<void> | void;
}

export default function AssignmentHistoryModal({ assignment, onClose, onChanged }: Props) {
  const [authorizations, setAuthorizations] = useState<LiveAuthorization[]>([]);
  const [events, setEvents] = useState<AuthorizationEvent[]>([]);
  const [reason, setReason] = useState('');
  const [loading, setLoading] = useState(true);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const load = async () => {
    setLoading(true);
    try {
      const result = await api.liveAuthorizationHistory(assignment.id);
      setAuthorizations(result.authorizations);
      setEvents(result.events);
      setError(null);
    } catch (e) {
      setError(e instanceof Error ? e.message : 'History failed to load');
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => { void load(); }, [assignment.id]);

  const active = [...authorizations].reverse().find((item) => !item.revoked_at && (!item.expires_at || new Date(item.expires_at) > new Date()));

  const revoke = async () => {
    if (!active || submitting || reason.trim().length < 8) {
      setError('Enter a specific revocation reason (at least 8 characters).');
      return;
    }
    setSubmitting(true);
    setError(null);
    try {
      await api.liveRevokeAuthorization(assignment.id, assignment.updated_at, reason.trim());
      await load();
      await onChanged();
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Revocation failed');
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div className="fixed inset-0 bg-black/60 flex items-center justify-center z-50">
      <div role="dialog" aria-modal="true" aria-labelledby="history-title" className="bg-ralph-card border border-ralph-border rounded-lg p-6 max-w-2xl w-full mx-4 max-h-[90vh] overflow-y-auto">
        <h3 id="history-title" className="text-lg font-semibold text-ralph-text">Assignment authorization history</h3>
        <p className="text-sm text-ralph-muted mt-1">{assignment.winner_name} on {assignment.account_name} · assignment {assignment.id}</p>

        {loading && <p className="mt-5 text-sm text-ralph-muted">Loading history…</p>}
        {!loading && authorizations.length === 0 && <p className="mt-5 text-sm text-ralph-muted">No override has been granted for this assignment.</p>}
        {authorizations.length > 0 && (
          <div className="mt-5 space-y-2">
            {authorizations.map((item) => (
              <div key={item.id} className="bg-ralph-bg rounded p-3 text-sm">
                <div className="flex justify-between gap-3"><span className="text-ralph-text">Revision {item.revision}: {item.gate_codes.join(', ')}</span><span className={item.revoked_at ? 'text-red-300' : 'text-green-300'}>{item.revoked_at ? 'revoked' : 'granted'}</span></div>
                <div className="text-xs text-ralph-muted mt-1">{item.actor} · {new Date(item.created_at).toLocaleString()}</div>
                <div className="text-xs text-ralph-muted mt-1">{item.reason}</div>
              </div>
            ))}
          </div>
        )}

        {events.length > 0 && (
          <div className="mt-5">
            <h4 className="text-sm font-semibold text-ralph-text">Operator events</h4>
            <ul className="mt-2 space-y-1 text-xs text-ralph-muted">
              {events.map((event) => <li key={event.id}>{new Date(event.created_at).toLocaleString()} · {event.event_type} · {event.actor} · {event.reason}</li>)}
            </ul>
          </div>
        )}

        {active && (
          <div className="mt-5 border border-red-500/30 rounded p-3">
            <label className="block text-xs text-ralph-muted">Revocation reason
              <textarea value={reason} onChange={(e) => setReason(e.target.value)} disabled={submitting} className="mt-1 w-full min-h-16 bg-ralph-bg border border-ralph-border rounded p-2 text-sm text-ralph-text" />
            </label>
            <button type="button" onClick={revoke} disabled={submitting} className="mt-2 px-3 py-1.5 text-xs text-red-300 border border-red-400/40 rounded disabled:opacity-40">{submitting ? 'Revoking…' : 'Revoke override'}</button>
          </div>
        )}

        {error && <div className="mt-4 border border-red-500/40 bg-red-500/10 rounded p-3 text-sm text-red-300">{error}</div>}
        <div className="flex justify-end mt-6"><button type="button" onClick={onClose} disabled={submitting} className="px-4 py-2 text-sm text-ralph-muted">Close</button></div>
      </div>
    </div>
  );
}
