import { describe, expect, test } from 'bun:test';
import {
  applyFailure,
  applySuccess,
  beginAttempt,
  classify,
  initialPanel,
  panelFromQuery,
  withTimeout,
} from './observation-panel';

describe('observation-panel', () => {
  test('initial classify is loading', () => {
    expect(classify(initialPanel())).toBe('loading');
  });

  test('success with an empty list is empty', () => {
    const panel = applySuccess(beginAttempt(initialPanel(), 1), [], 2);
    expect(classify(panel)).toBe('empty');
    expect(panel.items).toEqual([]);
    expect(panel.lastSuccessAt).toBe(2);
    expect(panel.lastError).toBeNull();
  });

  test('success with items is populated', () => {
    const panel = applySuccess(beginAttempt(initialPanel(), 1), [{ id: 1 }], 2);
    expect(classify(panel)).toBe('populated');
    expect(panel.items).toEqual([{ id: 1 }]);
  });

  test('failure from initial is failed and items stay null', () => {
    const panel = applyFailure(beginAttempt(initialPanel(), 1), 'API Error: 500', 2);
    expect(classify(panel)).toBe('failed');
    expect(panel.items).toBeNull();
    expect(panel.lastError).toBe('API Error: 500');
  });

  test('success then failure is stale and items are retained', () => {
    const populated = applySuccess(beginAttempt(initialPanel(), 1), [{ id: 7 }], 2);
    const stale = applyFailure(beginAttempt(populated, 3), 'timeout', 4);
    expect(classify(stale)).toBe('stale');
    expect(stale.items).toEqual([{ id: 7 }]);
    expect(stale.lastSuccessAt).toBe(2);
    expect(stale.lastError).toBe('timeout');
  });

  test('success with items then success empty is confirmed empty', () => {
    const populated = applySuccess(beginAttempt(initialPanel(), 1), [{ id: 7 }], 2);
    const empty = applySuccess(beginAttempt(populated, 3), [], 4);
    expect(classify(empty)).toBe('empty');
    expect(empty.items).toEqual([]);
    expect(empty.lastError).toBeNull();
  });

  test('withTimeout rejects with timeout when the inner promise never settles', async () => {
    const hung = new Promise(() => {});
    await expect(withTimeout(hung, 20, 'timeout')).rejects.toThrow(/timeout/);
  });

  test('two panels apply independently', () => {
    let positions = beginAttempt(initialPanel(), 1);
    let orders = beginAttempt(initialPanel(), 1);
    positions = applySuccess(positions, [{ id: 'pos' }], 2);
    orders = applyFailure(orders, 'API Error: 500', 2);
    expect(classify(positions)).toBe('populated');
    expect(positions.items).toEqual([{ id: 'pos' }]);
    expect(classify(orders)).toBe('failed');
    expect(orders.items).toBeNull();
  });

  test('in-flight retry of a never-observed panel stays loading', () => {
    const failed = applyFailure(beginAttempt(initialPanel(), 1), 'timeout', 2);
    expect(classify(failed)).toBe('failed');
    expect(classify(beginAttempt(failed, 3))).toBe('loading');
  });

  test('applyFailure without beginAttempt still classifies as failed', () => {
    const panel = applyFailure(initialPanel(), 'API Error: 500', 9);
    expect(panel.lastAttemptAt).toBe(9);
    expect(classify(panel)).toBe('failed');
  });

  test('panelFromQuery success replaces items and records lastSuccessAt from dataUpdatedAt', () => {
    const panel = panelFromQuery({
      data: [{ id: 1 }],
      error: null,
      isFetching: false,
      dataUpdatedAt: 42,
      errorUpdatedAt: 0,
    }, 100);
    expect(classify(panel)).toBe('populated');
    expect(panel.items).toEqual([{ id: 1 }]);
    expect(panel.lastSuccessAt).toBe(42);
    expect(panel.lastError).toBeNull();
    expect(panel.inFlight).toBe(false);
  });

  test('panelFromQuery error never clears prior items', () => {
    const panel = panelFromQuery({
      data: [{ id: 7 }],
      error: new Error('API Error: 500'),
      isFetching: false,
      dataUpdatedAt: 2,
      errorUpdatedAt: 4,
    }, 9);
    expect(classify(panel)).toBe('stale');
    expect(panel.items).toEqual([{ id: 7 }]);
    expect(panel.lastSuccessAt).toBe(2);
    expect(panel.lastError).toBe('API Error: 500');
    expect(panel.lastAttemptAt).toBe(4);
  });

  test('panelFromQuery inFlight uses now for lastAttemptAt', () => {
    const panel = panelFromQuery({
      data: [{ id: 1 }],
      error: null,
      isFetching: true,
      dataUpdatedAt: 2,
      errorUpdatedAt: 0,
    }, 99);
    expect(panel.inFlight).toBe(true);
    expect(panel.lastAttemptAt).toBe(99);
    expect(panel.items).toEqual([{ id: 1 }]);
  });
});
