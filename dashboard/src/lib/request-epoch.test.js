import { describe, expect, test } from 'bun:test';
import { RequestEpoch } from './request-epoch';

describe('RequestEpoch', () => {
  test('a later firm/filter request invalidates an older in-flight response', () => {
    const requests = new RequestEpoch();
    const apex = requests.begin();
    const tradeify = requests.begin();

    expect(requests.isCurrent(apex)).toBe(false);
    expect(requests.isCurrent(tradeify)).toBe(true);
  });
});
