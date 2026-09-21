'use client';

import { useEffect, useMemo, useRef, useState } from 'react';
import {
  api,
  AvailableWinner,
  FastActivationRequest,
  FastActivationResponse,
  PropFarmAccount,
  SimAccountEntry,
} from '@/lib/api';
import { contractSizeInputProps, createSubmitGuard, miniInfoFor } from './EnableLiveModal';

const TITLE_ID = 'prop-farm-activation-title';
const FOCUSABLE = 'button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled])';
const NONTERMINAL_STATUSES = ['eval', 'eval_passed', 'pa_pending', 'pa_active', 'funded', 'payout_received'] as const;
const FIRMS = ['apex', 'tradeify', 'mffu', 'bulenox', 'lucid', 'blusky', 'goat', 'tradeday', 'blueguardian'];

type AccountMode = 'new' | 'existing';
type ActivationMode = 'normal' | 'operator_direct';
type NonterminalStatus = typeof NONTERMINAL_STATUSES[number];

export interface FastActivationDraft {
  accountMode: AccountMode;
  existingAccountId: number;
  firm: string;
  accountName: string;
  accountSize: number;
  drawdownType: string;
  status: NonterminalStatus;
  evalCost: number | null;
  evalStartDate: string;
  notes: string;
  winnerId: string;
  masterId: number;
  contractSize: number;
  maxPositions: number;
  dailyLossLimit: number | null;
  maxDrawdown: number | null;
  mode: ActivationMode;
  reason: string;
  directConfirmation: boolean;
}

export function newFastActivationKey(): string {
  return globalThis.crypto?.randomUUID?.() ?? `${Date.now()}-${Math.random().toString(16).slice(2)}`;
}

function dateAtUtcMidnight(value: string): string | undefined {
  return value ? new Date(`${value}T00:00:00.000Z`).toISOString() : undefined;
}

function isUuid(value: string): boolean {
  return /^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i.test(value);
}

/** Client validation only prevents malformed requests; the server owns every safety gate. */
export function validateFastActivationDraft(draft: FastActivationDraft): string | null {
  if (!isUuid(draft.winnerId.trim())) return 'Choose an available strategy or enter a valid winner UUID for operator-direct activation.';
  if (!Number.isInteger(draft.masterId) || draft.masterId <= 0) return 'Choose an active copy-master account.';
  if (!Number.isFinite(draft.contractSize) || draft.contractSize <= 0) return 'Contract size must be positive.';
  if (!Number.isInteger(draft.maxPositions) || draft.maxPositions < 1 || draft.maxPositions > 10) return 'Max positions must be an integer from 1 to 10.';
  if (draft.dailyLossLimit !== null && (!Number.isFinite(draft.dailyLossLimit) || draft.dailyLossLimit <= 0)) return 'Internal daily breaker must be positive when supplied.';
  if (draft.maxDrawdown !== null && (!Number.isFinite(draft.maxDrawdown) || draft.maxDrawdown <= 0)) return 'Internal max drawdown must be positive when supplied.';
  if (draft.accountMode === 'existing' && (!Number.isInteger(draft.existingAccountId) || draft.existingAccountId <= 0)) return 'Choose an active prop-farm account.';
  if (draft.accountMode === 'new') {
    if (!draft.firm.trim()) return 'Firm is required.';
    if (!draft.accountName.trim()) return 'Exact broker account name is required.';
    if (!Number.isFinite(draft.accountSize) || draft.accountSize <= 0) return 'Account size must be positive.';
    if (!draft.drawdownType.trim()) return 'Drawdown type is required.';
    if (draft.evalCost !== null && (!Number.isFinite(draft.evalCost) || draft.evalCost < 0)) return 'Evaluation price cannot be negative.';
  }
  if (draft.mode === 'operator_direct') {
    if (draft.reason.trim().length === 0) return 'Operator-direct activation requires a reason.';
    if (!draft.directConfirmation) return 'Confirm the operator-direct activation.';
  }
  return null;
}

export function buildFastActivationRequest(draft: FastActivationDraft, idempotencyKey: string): FastActivationRequest {
  const base = {
    idempotency_key: idempotencyKey,
    winner_id: draft.winnerId.trim(),
    sim_account_id: draft.masterId,
    account: draft.accountMode === 'existing'
      ? { kind: 'existing' as const, prop_farm_account_id: draft.existingAccountId }
      : {
        kind: 'new' as const,
        firm: draft.firm.trim(),
        account_name: draft.accountName.trim(),
        account_size: draft.accountSize,
        drawdown_type: draft.drawdownType.trim(),
        status: draft.status,
        ...(draft.evalCost !== null ? { eval_cost: draft.evalCost } : {}),
        ...(dateAtUtcMidnight(draft.evalStartDate) ? { eval_start_date: dateAtUtcMidnight(draft.evalStartDate) } : {}),
        ...(draft.notes.trim() ? { notes: draft.notes.trim() } : {}),
      },
    config: {
      contract_size: draft.contractSize,
      max_positions: draft.maxPositions,
      ...(draft.dailyLossLimit !== null ? { daily_loss_limit: draft.dailyLossLimit } : {}),
      ...(draft.maxDrawdown !== null ? { max_drawdown: draft.maxDrawdown } : {}),
    },
  };
  return draft.mode === 'operator_direct'
    ? { ...base, mode: 'operator_direct', reason: draft.reason.trim(), direct_confirmation: true }
    : { ...base, mode: 'normal' };
}

export function isPendingActivationReceipt(receipt: FastActivationResponse | null): boolean {
  return Boolean(receipt?.committed && (receipt.outcome === 'waiting_for_executor' || receipt.outcome === 'ack_timeout'));
}

export function activationReceiptTone(receipt: FastActivationResponse): 'green' | 'amber' | 'red' {
  if (receipt.outcome === 'loaded') return 'green';
  if (receipt.outcome === 'waiting_for_executor' || receipt.outcome === 'ack_timeout') return 'amber';
  return 'red';
}

interface Props {
  onClose: () => void;
  onCommitted: () => Promise<void> | void;
}

export default function PropFarmActivationModal({ onClose, onCommitted }: Props) {
  const [winners, setWinners] = useState<AvailableWinner[]>([]);
  const [masters, setMasters] = useState<SimAccountEntry[]>([]);
  const [accounts, setAccounts] = useState<PropFarmAccount[]>([]);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [accountMode, setAccountMode] = useState<AccountMode>('new');
  const [activationMode, setActivationMode] = useState<ActivationMode>('normal');
  const [existingAccountId, setExistingAccountId] = useState(0);
  const [firm, setFirm] = useState('apex');
  const [accountName, setAccountName] = useState('');
  const [accountSize, setAccountSize] = useState(50_000);
  const [drawdownType, setDrawdownType] = useState('trailing');
  const [status, setStatus] = useState<NonterminalStatus>('eval');
  const [evalCost, setEvalCost] = useState<number | null>(null);
  const [evalStartDate, setEvalStartDate] = useState('');
  const [notes, setNotes] = useState('');
  const [winnerId, setWinnerId] = useState('');
  const [masterId, setMasterId] = useState(0);
  const [contractSize, setContractSize] = useState(1);
  const [maxPositions, setMaxPositions] = useState(1);
  const [dailyLossLimit, setDailyLossLimit] = useState<number | null>(null);
  const [maxDrawdown, setMaxDrawdown] = useState<number | null>(null);
  const [reason, setReason] = useState('');
  const [directConfirmation, setDirectConfirmation] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [polling, setPolling] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [receipt, setReceipt] = useState<FastActivationResponse | null>(null);
  const [submittedRequest, setSubmittedRequest] = useState<FastActivationRequest | null>(null);

  const panelRef = useRef<HTMLDivElement>(null);
  const submitGuardRef = useRef(createSubmitGuard());

  useEffect(() => {
    let active = true;
    Promise.all([api.liveWinnersAvailable(), api.liveAccounts(), api.propFarmAccounts()])
      .then(([availableWinners, simAccounts, propFarmAccounts]) => {
        if (!active) return;
        setWinners(availableWinners);
        setMasters(simAccounts);
        setAccounts(propFarmAccounts);
      })
      .catch((e) => active && setLoadError(e instanceof Error ? e.message : 'Failed to load activation inventory.'))
      .finally(() => active && setLoading(false));
    return () => { active = false; };
  }, []);

  const activeMasters = useMemo(
    () => masters.filter((account) => account.is_active && (account.role === undefined || account.role === null || account.role === 'copy_master')),
    [masters],
  );
  const activeAccounts = useMemo(
    () => accounts.filter((account) => NONTERMINAL_STATUSES.includes(account.status as NonterminalStatus)),
    [accounts],
  );
  const selectedWinner = useMemo(() => winners.find((winner) => winner.id === winnerId) ?? null, [winnerId, winners]);
  const instrumentId = selectedWinner?.instrument_id ?? '';
  const sizeProps = contractSizeInputProps(instrumentId);
  const miniInfo = miniInfoFor(instrumentId, contractSize);

  useEffect(() => {
    if (!winnerId && winners[0]) setWinnerId(winners[0].id);
  }, [winnerId, winners]);
  useEffect(() => {
    if (!masterId && activeMasters[0]) setMasterId(activeMasters[0].id);
  }, [masterId, activeMasters]);
  useEffect(() => {
    if (!existingAccountId && activeAccounts[0]) setExistingAccountId(activeAccounts[0].id);
  }, [existingAccountId, activeAccounts]);
  useEffect(() => {
    if (selectedWinner?.contract_size && selectedWinner.contract_size > 0) setContractSize(selectedWinner.contract_size);
  }, [selectedWinner?.id, selectedWinner?.contract_size]);

  useEffect(() => {
    const previouslyFocused = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    panelRef.current?.querySelector<HTMLElement>(FOCUSABLE)?.focus();
    return () => previouslyFocused?.focus?.();
  }, []);
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.key !== 'Escape') return;
      event.preventDefault();
      if (!submitting && !polling) onClose();
    };
    document.addEventListener('keydown', onKey);
    return () => document.removeEventListener('keydown', onKey);
  }, [onClose, polling, submitting]);

  // A committed receipt is only "loaded" after the exact assignment preview
  // acknowledges this revision/fingerprint. Database enablement alone is not a runtime receipt.
  const shouldPoll = isPendingActivationReceipt(receipt) && receipt?.assignment_id !== null && receipt?.configuration_fingerprint !== null;
  useEffect(() => {
    if (!shouldPoll || !receipt?.assignment_id || !receipt.configuration_fingerprint) return;
    let cancelled = false;
    const assignmentId = receipt.assignment_id;
    const fingerprint = receipt.configuration_fingerprint;
    const poll = async () => {
      setPolling(true);
      for (let attempt = 0; attempt < 10 && !cancelled; attempt += 1) {
        await new Promise<void>((resolve) => setTimeout(resolve, 1000));
        if (cancelled) break;
        try {
          const preview = await api.liveActivationPreview(assignmentId);
          if (cancelled) break;
          if (preview.runtime.acknowledged && preview.runtime.loaded_fingerprint === fingerprint) {
            setReceipt((current) => current && current.assignment_id === assignmentId
              ? { ...current, outcome: 'loaded', runtime_state: 'loaded', detail: 'Executor acknowledged the exact authorization revision and configuration fingerprint.' }
              : current);
            break;
          }
          setReceipt((current) => current && current.assignment_id === assignmentId
            ? { ...current, runtime_state: preview.runtime.acknowledged ? 'acknowledged_different_revision' : 'not_loaded' }
            : current);
        } catch (e) {
          if (!cancelled) setError(e instanceof Error ? `Receipt poll failed: ${e.message}` : 'Receipt poll failed.');
        }
      }
      if (!cancelled) setPolling(false);
    };
    void poll();
    return () => { cancelled = true; };
  }, [receipt?.assignment_id, receipt?.configuration_fingerprint, shouldPoll]);

  const draft = (): FastActivationDraft => ({
    accountMode, existingAccountId, firm, accountName, accountSize, drawdownType, status, evalCost, evalStartDate, notes,
    winnerId, masterId, contractSize, maxPositions, dailyLossLimit, maxDrawdown,
    mode: activationMode, reason, directConfirmation,
  });

  const execute = async (request: FastActivationRequest) => {
    if (submitting || polling || !submitGuardRef.current.begin()) return;
    setSubmitting(true);
    setError(null);
    try {
      const result = await api.livePropFarmActivate(request);
      setReceipt(result);
      if (result.committed) {
        try {
          await onCommitted();
        } catch (e) {
          setError(e instanceof Error ? `Activation committed, but dashboard refresh failed: ${e.message}` : 'Activation committed, but dashboard refresh failed.');
        }
      }
    } catch (e) {
      // Transport failures have no trustworthy commit classification. Keep the
      // immutable request/key and only offer a semantic replay, never a new mutation.
      setError(e instanceof Error ? `${e.message} The commit outcome is unknown; replay this exact request to obtain its receipt.` : 'Commit outcome is unknown; replay this exact request to obtain its receipt.');
    } finally {
      setSubmitting(false);
      submitGuardRef.current.end();
    }
  };

  const submit = () => {
    if (submittedRequest || submitting || polling) return;
    const currentDraft = draft();
    const validation = validateFastActivationDraft(currentDraft);
    if (validation) { setError(validation); return; }
    const request = buildFastActivationRequest(currentDraft, newFastActivationKey());
    setSubmittedRequest(request);
    void execute(request);
  };

  const startNewAttempt = () => {
    if (!receipt || receipt.committed || submitting || polling) return;
    setReceipt(null);
    setSubmittedRequest(null);
    setError(null);
  };

  const inputDisabled = submitting || polling || Boolean(submittedRequest);
  const receiptClasses = receipt ? {
    green: 'border-green-500/40 bg-green-500/10 text-green-200',
    amber: 'border-amber-500/40 bg-amber-500/10 text-amber-100',
    red: 'border-red-500/40 bg-red-500/10 text-red-200',
  }[activationReceiptTone(receipt)] : '';

  return (
    <div className="fixed inset-0 bg-black/60 flex items-center justify-center z-50 p-4">
      <div ref={panelRef} role="dialog" aria-modal="true" aria-labelledby={TITLE_ID} className="bg-ralph-card border border-ralph-border rounded-lg p-6 max-w-2xl w-full max-h-[90vh] overflow-y-auto">
        <h3 id={TITLE_ID} className="text-lg font-semibold text-ralph-text">Register &amp; activate account</h3>
        <p className="text-sm text-ralph-muted mt-1">One attended request registers or links the prop-farm account and asks the server to activate it. Server-side Copier, risk, slot, and eligibility checks remain authoritative.</p>

        {loading && <p className="mt-5 text-sm text-ralph-muted">Loading available strategies, copy masters, and active prop-farm accounts…</p>}
        {loadError && <div className="mt-5 border border-red-500/40 bg-red-500/10 rounded p-3 text-sm text-red-200">{loadError}</div>}

        {!loading && !loadError && (
          <div className="space-y-5 mt-5">
            <fieldset disabled={inputDisabled} className="space-y-3 disabled:opacity-60">
              <legend className="text-sm font-semibold text-ralph-text">Prop-farm account</legend>
              <div className="flex gap-4 text-sm text-ralph-text">
                <label className="flex items-center gap-2"><input type="radio" name="pfa-mode" checked={accountMode === 'new'} onChange={() => setAccountMode('new')} /> Register new purchased account</label>
                <label className="flex items-center gap-2"><input type="radio" name="pfa-mode" checked={accountMode === 'existing'} onChange={() => setAccountMode('existing')} /> Select active account</label>
              </div>
              {accountMode === 'existing' ? (
                <label className="block text-sm text-ralph-muted">Active prop-farm account
                  <select value={existingAccountId} onChange={(e) => setExistingAccountId(Number(e.target.value))} className="mt-1 w-full bg-ralph-bg border border-ralph-border rounded px-3 py-2 text-ralph-text">
                    {activeAccounts.length === 0 && <option value={0}>No active accounts available</option>}
                    {activeAccounts.map((account) => <option key={account.id} value={account.id}>{account.firm.toUpperCase()} · {account.account_name ?? `#${account.id}`} · ${Number(account.account_size).toLocaleString()} · {account.status}</option>)}
                  </select>
                </label>
              ) : (
                <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                  <label className="block text-sm text-ralph-muted">Firm
                    <select value={firm} onChange={(e) => setFirm(e.target.value)} className="mt-1 w-full bg-ralph-bg border border-ralph-border rounded px-3 py-2 text-ralph-text">{FIRMS.map((value) => <option key={value} value={value}>{value.toUpperCase()}</option>)}</select>
                  </label>
                  <label className="block text-sm text-ralph-muted">Exact broker account name
                    <input value={accountName} onChange={(e) => setAccountName(e.target.value)} maxLength={160} className="mt-1 w-full bg-ralph-bg border border-ralph-border rounded px-3 py-2 text-ralph-text" placeholder="As configured at the prop firm" />
                  </label>
                  <label className="block text-sm text-ralph-muted">Allowed account size
                    <input type="number" value={accountSize} onChange={(e) => setAccountSize(Number(e.target.value))} min={1} step={1000} className="mt-1 w-full bg-ralph-bg border border-ralph-border rounded px-3 py-2 text-ralph-text" />
                  </label>
                  <label className="block text-sm text-ralph-muted">Drawdown type
                    <select value={drawdownType} onChange={(e) => setDrawdownType(e.target.value)} className="mt-1 w-full bg-ralph-bg border border-ralph-border rounded px-3 py-2 text-ralph-text"><option value="trailing">Trailing</option><option value="eod">End of day</option></select>
                  </label>
                  <label className="block text-sm text-ralph-muted">Lifecycle
                    <select value={status} onChange={(e) => setStatus(e.target.value as NonterminalStatus)} className="mt-1 w-full bg-ralph-bg border border-ralph-border rounded px-3 py-2 text-ralph-text">{NONTERMINAL_STATUSES.map((value) => <option key={value} value={value}>{value.replaceAll('_', ' ')}</option>)}</select>
                  </label>
                  <label className="block text-sm text-ralph-muted">Evaluation price
                    <input type="number" value={evalCost ?? ''} onChange={(e) => setEvalCost(e.target.value === '' ? null : Number(e.target.value))} min={0} step={0.01} className="mt-1 w-full bg-ralph-bg border border-ralph-border rounded px-3 py-2 text-ralph-text" />
                  </label>
                  <label className="block text-sm text-ralph-muted">Evaluation date
                    <input type="date" value={evalStartDate} onChange={(e) => setEvalStartDate(e.target.value)} className="mt-1 w-full bg-ralph-bg border border-ralph-border rounded px-3 py-2 text-ralph-text" />
                  </label>
                  <label className="block text-sm text-ralph-muted sm:col-span-2">Notes
                    <textarea value={notes} onChange={(e) => setNotes(e.target.value)} maxLength={2000} className="mt-1 min-h-20 w-full bg-ralph-bg border border-ralph-border rounded px-3 py-2 text-ralph-text" />
                  </label>
                </div>
              )}
            </fieldset>

            <fieldset disabled={inputDisabled} className="space-y-3 disabled:opacity-60">
              <legend className="text-sm font-semibold text-ralph-text">Strategy and copy master</legend>
              <label className="block text-sm text-ralph-muted">Available strategy
                {activationMode === 'normal' ? (
                  <select value={winnerId} onChange={(e) => setWinnerId(e.target.value)} className="mt-1 w-full bg-ralph-bg border border-ralph-border rounded px-3 py-2 text-ralph-text">
                    {winners.length === 0 && <option value="">No available strategies</option>}
                    {winners.map((winner) => <option key={winner.id} value={winner.id}>{winner.name} · {winner.instrument_id} · default {winner.contract_size} contract{winner.contract_size === 1 ? '' : 's'}</option>)}
                  </select>
                ) : (
                  <div className="space-y-2">
                    <select value={selectedWinner ? winnerId : ''} onChange={(e) => setWinnerId(e.target.value)} className="w-full bg-ralph-bg border border-ralph-border rounded px-3 py-2 text-ralph-text">
                      <option value="">Choose listed strategy or enter UUID below</option>
                      {winners.map((winner) => <option key={winner.id} value={winner.id}>{winner.name} · {winner.instrument_id} · default {winner.contract_size} contract{winner.contract_size === 1 ? '' : 's'}</option>)}
                    </select>
                    <input value={winnerId} onChange={(e) => setWinnerId(e.target.value)} placeholder="Eligible-but-not-listed winner UUID" className="w-full bg-ralph-bg border border-amber-500/40 rounded px-3 py-2 text-ralph-text font-mono text-sm" />
                  </div>
                )}
              </label>
              <label className="block text-sm text-ralph-muted">Active SimCT copy master
                <select value={masterId} onChange={(e) => setMasterId(Number(e.target.value))} className="mt-1 w-full bg-ralph-bg border border-ralph-border rounded px-3 py-2 text-ralph-text">
                  {activeMasters.length === 0 && <option value={0}>No active copy masters available</option>}
                  {activeMasters.map((master) => <option key={master.id} value={master.id}>{master.name}{master.broker_account_name ? ` · Copier: ${master.broker_account_name}` : ''}</option>)}
                </select>
              </label>
              {masters.some((master) => master.role === undefined || master.role === null) && <p className="text-xs text-amber-300">This inventory does not expose a role for every account. Only active inventory entries are shown; the server still verifies the actual Copier route.</p>}
              <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
                <label className="block text-sm text-ralph-muted">Contract size
                  <input type="number" value={contractSize} onChange={(e) => setContractSize(Number(e.target.value))} min={sizeProps.min} step={sizeProps.step} className="mt-1 w-full bg-ralph-bg border border-ralph-border rounded px-3 py-2 text-ralph-text" />
                  {selectedWinner && <span className="mt-1 block text-xs">Backtest default: {selectedWinner.contract_size}</span>}
                  {miniInfo && <span className="mt-1 block text-xs text-blue-300">= {miniInfo.quantity} {miniInfo.symbol}</span>}
                </label>
                <label className="block text-sm text-ralph-muted">Max positions
                  <input type="number" value={maxPositions} onChange={(e) => setMaxPositions(Number(e.target.value))} min={1} max={10} step={1} className="mt-1 w-full bg-ralph-bg border border-ralph-border rounded px-3 py-2 text-ralph-text" />
                </label>
                <div className="text-xs text-ralph-muted pt-6">Defaults to 1. The server validates instrument sizing and seat limits.</div>
              </div>
            </fieldset>

            <fieldset disabled={inputDisabled} className="space-y-3 disabled:opacity-60">
              <legend className="text-sm font-semibold text-ralph-text">Risk breakers</legend>
              <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                <label className="block text-sm text-ralph-muted">Internal daily breaker (optional)
                  <input type="number" value={dailyLossLimit ?? ''} onChange={(e) => setDailyLossLimit(e.target.value === '' ? null : Number(e.target.value))} min={1} step={100} className="mt-1 w-full bg-ralph-bg border border-ralph-border rounded px-3 py-2 text-ralph-text" />
                </label>
                <label className="block text-sm text-ralph-muted">Internal max drawdown (optional)
                  <input type="number" value={maxDrawdown ?? ''} onChange={(e) => setMaxDrawdown(e.target.value === '' ? null : Number(e.target.value))} min={1} step={100} className="mt-1 w-full bg-ralph-bg border border-ralph-border rounded px-3 py-2 text-ralph-text" />
                </label>
              </div>
              <p className="text-xs text-amber-300">Do not assume a generic derived limit. If any real follower lacks a firm-modeled daily breaker (or drawdown), the server requires a positive internal breaker before it can commit.</p>
            </fieldset>

            <div className={activationMode === 'operator_direct' ? 'border border-amber-500/50 bg-amber-500/10 rounded p-4 space-y-3' : 'border border-ralph-border rounded p-4'}>
              <label className="flex items-center gap-2 text-sm text-ralph-text"><input type="checkbox" checked={activationMode === 'operator_direct'} disabled={inputDisabled} onChange={(e) => setActivationMode(e.target.checked ? 'operator_direct' : 'normal')} /> Operator-direct activation</label>
              {activationMode === 'normal' ? <p className="text-xs text-ralph-muted">Normal is the default. The server permits activation only when its strict normal eligibility checks pass.</p> : <>
                <p className="text-sm text-amber-100">Direct operator activation deliberately references a listed or typed winner UUID. It does not send gates, actor identity, or Copier route inputs; the server remains the authority for direct gate taxonomy.</p>
                <label className="block text-sm text-amber-100">Reason
                  <textarea value={reason} onChange={(e) => setReason(e.target.value)} disabled={inputDisabled} maxLength={2000} className="mt-1 min-h-20 w-full bg-ralph-bg border border-amber-500/40 rounded px-3 py-2 text-ralph-text" />
                </label>
                <label className="flex items-start gap-2 text-sm text-amber-100"><input type="checkbox" checked={directConfirmation} onChange={(e) => setDirectConfirmation(e.target.checked)} disabled={inputDisabled} /> <span>I understand this is an attended, operator-direct request and may be blocked by server policy.</span></label>
              </>}
            </div>
          </div>
        )}

        {receipt && <div className={`mt-5 border rounded p-4 text-sm ${receiptClasses}`}>
          <div className="font-semibold">{receipt.outcome === 'loaded' ? 'Loaded exact executor receipt' : isPendingActivationReceipt(receipt) ? 'Pending executor receipt' : 'Activation receipt'}</div>
          <div className="mt-2 grid grid-cols-1 sm:grid-cols-2 gap-x-4 gap-y-1 font-mono text-xs">
            <div>PFA: {receipt.prop_farm_account_id ?? '—'}</div><div>Assignment: {receipt.assignment_id ?? '—'}</div>
            <div>Authorization revision: {receipt.authorization_revision}</div><div>Runtime: {receipt.runtime_state}</div>
            <div className="sm:col-span-2 break-all">Config fingerprint: {receipt.configuration_fingerprint ?? '—'}</div>
            <div>Committed: {receipt.committed ? 'yes' : 'no'}</div><div>Replayed: {receipt.replayed ? 'yes' : 'no'}</div>
          </div>
          {submittedRequest && <p className="mt-2">Reason: {submittedRequest.mode === 'operator_direct' ? submittedRequest.reason : 'Normal eligibility path (no operator-direct reason)'}</p>}
          {receipt.detail && <p className="mt-2">Detail: {receipt.detail}</p>}
          {polling && <p className="mt-2 text-xs">Polling this exact assignment receipt once per second (up to 10 seconds)…</p>}
          {submittedRequest && <p className="mt-2 text-xs break-all">Idempotency key: {submittedRequest.idempotency_key}</p>}
        </div>}
        {error && <div className="mt-4 border border-red-500/40 bg-red-500/10 rounded p-3 text-sm text-red-200">{error}</div>}

        <div className="flex justify-end gap-3 mt-6">
          <button type="button" onClick={onClose} disabled={submitting || polling} className="px-4 py-2 text-sm text-ralph-muted hover:text-ralph-text disabled:opacity-50">Close</button>
          {receipt && !receipt.committed && <button type="button" onClick={startNewAttempt} disabled={submitting || polling} className="px-4 py-2 text-sm border border-ralph-border text-ralph-text rounded hover:bg-ralph-bg disabled:opacity-50">Start a new attempt</button>}
          {submittedRequest && !receipt && <button type="button" onClick={() => void execute(submittedRequest)} disabled={submitting || polling} className="px-4 py-2 text-sm border border-amber-500/50 text-amber-100 rounded hover:bg-amber-500/10 disabled:opacity-50">Replay exact request</button>}
          {receipt?.committed && !polling && <button type="button" onClick={() => submittedRequest && void execute(submittedRequest)} disabled={submitting} className="px-4 py-2 text-sm border border-ralph-accent/50 text-ralph-accent rounded hover:bg-ralph-accent/10 disabled:opacity-50">Replay receipt</button>}
          {!submittedRequest && !loading && !loadError && <button type="button" onClick={submit} className="px-4 py-2 text-sm bg-ralph-accent text-white rounded hover:bg-ralph-accent/80 disabled:opacity-50" disabled={submitting || polling}>{submitting ? 'Registering & activating…' : activationMode === 'operator_direct' ? 'Register & activate directly' : 'Register & activate'}</button>}
        </div>
      </div>
    </div>
  );
}
