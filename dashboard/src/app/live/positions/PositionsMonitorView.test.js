import React from 'react';
import { describe, expect, test } from 'bun:test';
import { renderToStaticMarkup } from 'react-dom/server';
import { PositionsMonitorView } from './PositionsMonitorView';
import {
  applyFailure,
  applySuccess,
  beginAttempt,
  initialPanel,
} from '@/lib/observation-panel';

const position = {
  id: 11,
  live_strategy_id: 3,
  contract_symbol: 'MNQ',
  quantity: 1,
  avg_entry_price: 21000.25,
  current_price: 21010.5,
  unrealized_pnl: 20.5,
  winner_name: 'orb-mnq-rth',
  strategy_type_id: 'orb',
  opened_at: '2026-09-09T14:00:00Z',
  tick_size: 0.25,
  instrument_family: 'indices',
};

const order = {
  id: 21,
  live_strategy_id: 3,
  tradovate_order_id: 99,
  contract_symbol: 'MNQ',
  action: 'Buy',
  order_type: 'Market',
  quantity: 1,
  price: null,
  status: 'Filled',
  filled_quantity: 1,
  avg_fill_price: 21000.25,
  signal_reason: null,
  trade_pnl: 20.5,
  exit_price: 21010.5,
  tp_ticks: '20',
  sl_ticks: '10',
  winner_name: 'orb-mnq-rth',
  strategy_type_id: 'orb',
  created_at: '2026-09-09T14:00:00Z',
  filled_at: '2026-09-09T14:00:01Z',
  tick_size: 0.25,
  instrument_family: 'indices',
};

const render = (positions, orders) =>
  renderToStaticMarkup(React.createElement(PositionsMonitorView, { positions, orders }));

const loading = initialPanel();
const emptyPositions = applySuccess(beginAttempt(initialPanel(), 1), [], 2);
const populatedPositions = applySuccess(beginAttempt(initialPanel(), 1), [position], 2);
const failedPositions = applyFailure(beginAttempt(initialPanel(), 1), 'API Error: 500', 2);
const timeoutPositions = applyFailure(beginAttempt(initialPanel(), 1), 'timeout', 2);
const stalePositions = applyFailure(beginAttempt(populatedPositions, 3), 'API Error: 500', 4);
const emptyOrders = applySuccess(beginAttempt(initialPanel(), 1), [], 2);
const failedOrders = applyFailure(beginAttempt(initialPanel(), 1), 'API Error: 500', 2);
const populatedOrders = applySuccess(beginAttempt(initialPanel(), 1), [order], 2);

describe('PositionsMonitorView observation states', () => {
  test('initial loading does not say No open positions', () => {
    const html = render(loading, loading);
    expect(html).toContain('Loading positions...');
    expect(html).not.toContain('No open positions');
  });

  test('failed never-observed shows Positions unavailable and not No open positions', () => {
    const html = render(failedPositions, emptyOrders);
    expect(html).toContain('Positions unavailable');
    expect(html).not.toContain('No open positions');
    expect(html).toContain('Last observation');
    expect(html).toContain('Last poll attempt');
  });

  test('valid empty shows No open positions and not unavailable', () => {
    const html = render(emptyPositions, emptyOrders);
    expect(html).toContain('No open positions');
    expect(html).not.toContain('Positions unavailable');
    expect(html).toContain('Last observation');
    expect(html).toContain('Last poll attempt');
  });

  test('populated shows strategy name and qty, not the empty copy', () => {
    const html = render(populatedPositions, populatedOrders);
    expect(html).toContain('orb-mnq-rth');
    expect(html).toContain('+1');
    expect(html).not.toContain('No open positions');
  });

  test('orders failure cannot discard a successful positions read', () => {
    const html = render(populatedPositions, failedOrders);
    expect(html).toContain('orb-mnq-rth');
    expect(html).toContain('Orders unavailable');
    expect(html).not.toContain('No orders yet');
  });

  test('subsequent outage retains the last row and marks it stale/unavailable', () => {
    const html = render(stalePositions, emptyOrders);
    expect(html).toContain('orb-mnq-rth');
    expect(html.toLowerCase()).toMatch(/stale|unavailable/);
    expect(html).toContain('Last observation');
    expect(html).toContain('showing last observation');
  });

  test('timeout-shaped initial failure is unavailable, not empty', () => {
    const html = render(timeoutPositions, emptyOrders);
    expect(html).toContain('Positions unavailable');
    expect(html).not.toContain('No open positions');
  });

  test('HTTP 500-shaped initial failure is unavailable, not empty', () => {
    const html = render(failedPositions, emptyOrders);
    expect(html).toContain('Positions unavailable');
    expect(html).not.toContain('No open positions');
  });
});

// ── #1701 Price formatting ────────────────────────────────────────────────

const currencyPos = {
  ...position,
  contract_symbol: '6E',
  avg_entry_price: 1.07505,
  current_price: 1.07555,
  tick_size: 0.00005,
  instrument_family: 'currencies',
  unrealized_pnl: 20.5,
};

const nullPricePos = {
  ...position,
  contract_symbol: '6E',
  avg_entry_price: 1.07505,
  current_price: null,
  tick_size: 0.00005,
  instrument_family: 'currencies',
  unrealized_pnl: 20.5,
};

const ratesPos = {
  ...position,
  contract_symbol: 'ZN',
  avg_entry_price: 110.0,
  current_price: 110.015625,
  tick_size: 0.015625,
  instrument_family: 'rates',
  unrealized_pnl: 20.5,
};

describe('PositionsMonitorView #1701 price formatting', () => {
  test('currency position shows tick-distinct prices and 2-dec PnL', () => {
    const panel = applySuccess(beginAttempt(initialPanel(), 1), [currencyPos], 2);
    const html = render(panel, emptyOrders);
    // 1.07505 and 1.07555 both appear — collapsed to "1.08" would fail
    expect(html).toContain('1.07505');
    expect(html).toContain('1.07555');
    // Unrealized PnL stays 2-decimal dollars
    expect(html).toContain('$20.50');
    // Not a single "1.08" for both
    expect(html.match(/1\.08/g)?.length ?? 0).toBeLessThanOrEqual(1);
  });

  test('null current_price renders em dash', () => {
    const panel = applySuccess(beginAttempt(initialPanel(), 1), [nullPricePos], 2);
    const html = render(panel, emptyOrders);
    expect(html).toContain('1.07505');
    expect(html).toContain('—');
    // Should not render 0 for null price
    expect(html).not.toContain('$0.00');
  });

  test('rates position renders 32nds apostrophe form, not toFixed(2)', () => {
    const panel = applySuccess(beginAttempt(initialPanel(), 1), [ratesPos], 2);
    const html = render(panel, emptyOrders);
    // 32nds notation has apostrophe (React SSR escapes ' as &#x27;)
    expect(html).toMatch(/110(?:'|&#x27;)000/);
    expect(html).toMatch(/110(?:'|&#x27;)005/);
    // Not vanilla toFixed(2)
    expect(html).not.toContain('110.00');
  });

  test('existing MNQ populated test still passes with tick metadata', () => {
    const panel = applySuccess(beginAttempt(initialPanel(), 1), [position], 2);
    const html = render(panel, populatedOrders);
    expect(html).toContain('orb-mnq-rth');
    expect(html).toContain('+1');
    // Tick 0.25 → 2 dp prices
    expect(html).toContain('21000.25');
    expect(html).toContain('21010.50');
  });
});
