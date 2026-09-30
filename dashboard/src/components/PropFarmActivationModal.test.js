import React from 'react';
import { describe, expect, test } from 'bun:test';
import { renderToStaticMarkup } from 'react-dom/server';
import PropFarmActivationModal, {
  activationReceiptTone,
  buildFastActivationRequest,
  isPendingActivationReceipt,
  RiskBreakerExplanation,
  validateFastActivationDraft,
} from './PropFarmActivationModal';
import { createSubmitGuard } from './EnableLiveModal';

const baseDraft = {
  accountMode: 'new',
  existingAccountId: 0,
  firm: 'apex',
  accountName: 'PA-123',
  accountSize: 50000,
  drawdownType: 'trailing',
  status: 'eval',
  evalCost: 167.5,
  evalStartDate: '2026-09-30',
  notes: 'Purchased during attended workflow',
  winnerId: '550e8400-e29b-41d4-a716-446655440000',
  masterId: 7,
  contractSize: 1,
  maxPositions: 1,
  dailyLossLimit: null,
  maxDrawdown: null,
  mode: 'normal',
  reason: '',
  directConfirmation: false,
};

describe('PropFarmActivationModal request construction', () => {
  test('normal request uses the strict new-account shape and omits direct-only fields', () => {
    const request = buildFastActivationRequest(baseDraft, 'attempt-1');
    expect(request).toEqual({
      idempotency_key: 'attempt-1',
      winner_id: baseDraft.winnerId,
      sim_account_id: 7,
      account: {
        kind: 'new', firm: 'apex', account_name: 'PA-123', account_size: 50000,
        drawdown_type: 'trailing', status: 'eval', eval_cost: 167.5,
        eval_start_date: '2026-09-30T00:00:00.000Z', notes: 'Purchased during attended workflow',
      },
      config: { contract_size: 1, max_positions: 1 },
      mode: 'normal',
    });
    expect(request).not.toHaveProperty('reason');
    expect(request).not.toHaveProperty('direct_confirmation');
  });

  test('direct validation requires reason and affirmative confirmation, then sends neither gates nor actor inputs', () => {
    const missingReason = { ...baseDraft, mode: 'operator_direct', directConfirmation: true };
    expect(validateFastActivationDraft(missingReason)).toContain('reason');
    const missingConfirmation = { ...baseDraft, mode: 'operator_direct', reason: 'Investigating a deliberately referenced candidate' };
    expect(validateFastActivationDraft(missingConfirmation)).toContain('Confirm');

    const request = buildFastActivationRequest({ ...missingConfirmation, directConfirmation: true }, 'attempt-2');
    expect(request).toMatchObject({ mode: 'operator_direct', reason: missingConfirmation.reason, direct_confirmation: true });
    expect(request).not.toHaveProperty('gate_codes');
    expect(request).not.toHaveProperty('actor');
    expect(request).not.toHaveProperty('route');
  });
});

describe('PropFarmActivationModal receipt and submit guard', () => {
  test('submit guard locks duplicate starts until the in-flight attempt ends', () => {
    const guard = createSubmitGuard();
    expect(guard.begin()).toBe(true);
    expect(guard.begin()).toBe(false);
    guard.end();
    expect(guard.begin()).toBe(true);
  });

  test('only a loaded exact receipt is green; waiting and timeout remain pending amber', () => {
    const base = { committed: true, enabled: true, replayed: false, assignment_id: 9, prop_farm_account_id: 3, authorization_revision: 0, configuration_fingerprint: 'sha256:abc', runtime_state: 'not_loaded' };
    expect(activationReceiptTone({ ...base, outcome: 'loaded', runtime_state: 'loaded' })).toBe('green');
    expect(activationReceiptTone({ ...base, outcome: 'waiting_for_executor' })).toBe('amber');
    expect(activationReceiptTone({ ...base, outcome: 'ack_timeout' })).toBe('amber');
    expect(isPendingActivationReceipt({ ...base, outcome: 'waiting_for_executor' })).toBe(true);
    expect(isPendingActivationReceipt({ ...base, outcome: 'blocked', committed: false })).toBe(false);
    expect(activationReceiptTone({ ...base, outcome: 'conflict', committed: false })).toBe('red');
  });

  test('renders the daily-loss breaker and drawdown-reference distinction', () => {
    const html = renderToStaticMarkup(React.createElement(RiskBreakerExplanation));
    expect(html).toContain('Only a positive Daily Loss Limit configured for this seat is Ralph');
    expect(html).toContain('enforced internal money-path breaker.');
    expect(html).toContain('Max drawdown is stored for reference and telemetry, not an additional firm-floor or Ralph entry veto.');
    expect(html).toContain('Broker and firm restrictions remain separate and authoritative.');
  });

  test('renders a labelled dialog while its attended activation inventory loads', () => {
    const html = renderToStaticMarkup(React.createElement(PropFarmActivationModal, { onClose: () => {}, onCommitted: async () => {} }));
    expect(html).toContain('role="dialog"');
    expect(html).toContain('aria-labelledby="prop-farm-activation-title"');
    expect(html).toContain('Register &amp; activate account');
    expect(html).toContain('Loading available strategies');
  });
});
