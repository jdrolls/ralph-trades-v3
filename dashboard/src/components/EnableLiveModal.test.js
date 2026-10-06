import React from 'react';
import { describe, expect, test } from 'bun:test';
import { renderToStaticMarkup } from 'react-dom/server';
import EnableLiveModal, {
  buildEnablePayload,
  canSubmit,
  contractSizeInputProps,
  createSubmitGuard,
  enableButtonLabel,
  miniInfoFor,
} from './EnableLiveModal';

const account = {
  id: 7,
  name: 'SimRalph-1',
  tradovate_account_id: '123',
  environment: 'demo',
  is_active: true,
  balance: 50000,
  active_strategies: 0,
  total_pnl: 0,
  created_at: '2026-01-01T00:00:00Z',
};

const renderModal = (winner, accounts = [account]) =>
  renderToStaticMarkup(React.createElement(EnableLiveModal, {
    winner,
    accounts,
    onClose: () => {},
    onEnable: async () => {},
  }));

describe('EnableLiveModal helpers', () => {
  test('buildEnablePayload omits blank limits and never sends null', () => {
    const omitted = buildEnablePayload({
      accountId: 7,
      contractSize: 1,
      maxDrawdown: null,
      dailyLossLimit: null,
      maxPositions: 1,
    });
    expect(omitted).toEqual({
      sim_account_id: 7,
      contract_size: 1,
      max_positions: 1,
    });
    expect(Object.prototype.hasOwnProperty.call(omitted, 'max_drawdown')).toBe(false);
    expect(Object.prototype.hasOwnProperty.call(omitted, 'daily_loss_limit')).toBe(false);
    expect(omitted.max_drawdown).toBeUndefined();
    expect(omitted.daily_loss_limit).toBeUndefined();

    const numeric = buildEnablePayload({
      accountId: 7,
      contractSize: 2,
      maxDrawdown: 2500,
      dailyLossLimit: 1000,
      maxPositions: 3,
    });
    expect(numeric.max_drawdown).toBe(2500);
    expect(numeric.daily_loss_limit).toBe(1000);
    expect(numeric.max_positions).toBe(3);
    expect(numeric.contract_size).toBe(2);
  });

  test('canSubmit blocks in-flight submits and empty account lists', () => {
    expect(canSubmit(false, 1)).toBe(true);
    expect(canSubmit(true, 1)).toBe(false);
    expect(canSubmit(false, 0)).toBe(false);
  });

  test('createSubmitGuard makes a second begin() a no-op until end()', () => {
    const guard = createSubmitGuard();
    expect(guard.begin()).toBe(true);
    expect(guard.begin()).toBe(false);
    guard.end();
    expect(guard.begin()).toBe(true);
  });

  test('SI.v.0 is mini (step 0.1) and 6E.v.0 is integer', () => {
    expect(contractSizeInputProps('SI.v.0')).toEqual({ min: 0.1, step: 0.1 });
    expect(contractSizeInputProps('6E.v.0')).toEqual({ min: 1, step: 1 });
    expect(miniInfoFor('SI.v.0', 0.3)).toEqual({ symbol: 'SIL', quantity: 3 });
    expect(miniInfoFor('6E.v.0', 0.3)).toBeNull();
    expect(miniInfoFor('SI.v.0', 1)).toBeNull();
    expect(miniInfoFor('unknown.v.0', 0.3)).toBeNull();
  });

  test('enable button label shows qty when miniInfo exists', () => {
    expect(enableButtonLabel(false, null)).toBe('Enable Trading');
    expect(enableButtonLabel(false, { symbol: 'MNQ', quantity: 3 })).toBe('Enable 3 MNQ');
    expect(enableButtonLabel(true, { symbol: 'MNQ', quantity: 3 })).toBe('Enabling…');
  });
});

describe('EnableLiveModal markup', () => {
  test('form overlay is a labelled modal dialog with Enable Trading', () => {
    const html = renderModal({
      id: 'w1',
      name: 'orb-NQ',
      contract_size: 1,
      instrument_id: 'NQ.v.0',
    });
    expect(html).toContain('role="dialog"');
    expect(html).toContain('aria-modal="true"');
    expect(html).toContain('aria-labelledby="enable-live-title"');
    expect(html).toContain('id="enable-live-title"');
    expect(html).toContain('Enable Trading');
    expect(html).toContain('type="button"');
  });

  test('risk-limit copy distinguishes blank limits on new and existing assignments', () => {
    const html = renderModal({
      id: 'w-risk',
      name: 'orb-NQ',
      contract_size: 1,
      instrument_id: 'NQ.v.0',
    });
    expect(html).toContain('placeholder="optional — leave unset"');
    expect(html).toContain('On a new assignment, leave a limit blank to keep it absent.');
    expect(html).toContain('Where a reactivation path supports an existing assignment, omitted fields preserve its configured limits.');
    expect(html).toContain('A positive per-seat Daily Loss Limit remains Ralph');
    expect(html).toContain('enforced internal money-path breaker until explicitly changed.');
    expect(html).toContain('Trailing drawdown is stored for reference and telemetry, not an additional firm-floor or Ralph entry veto.');
    expect(html).toContain('Broker and firm restrictions still apply.');
  });

  test('SI.v.0 fractional size uses mini step and shows exact SIL quantity', () => {
    const html = renderModal({
      id: 'w2',
      name: 'orb-SI',
      contract_size: 0.3,
      instrument_id: 'SI.v.0',
    });
    expect(html).toContain('step="0.1"');
    expect(html).toContain('min="0.1"');
    expect(html).toContain('= 3 SIL');
    expect(html).toContain('Enable 3 SIL');
  });

  test('6E.v.0 uses integer contract size inputs', () => {
    const html = renderModal({
      id: 'w3',
      name: 'trend-6E',
      contract_size: 1,
      instrument_id: '6E.v.0',
    });
    expect(html).toContain('step="1"');
    expect(html).toContain('min="1"');
    expect(html).not.toContain('Enable 3');
    expect(html).toContain('Enable Trading');
  });

  test('empty-accounts overlay is also a dialog', () => {
    const html = renderModal({
      id: 'w4',
      name: 'orb-NQ',
      instrument_id: 'NQ.v.0',
    }, []);
    expect(html).toContain('role="dialog"');
    expect(html).toContain('aria-modal="true"');
    expect(html).toContain('No Sim Accounts');
    expect(html).toContain('type="button"');
  });
});
