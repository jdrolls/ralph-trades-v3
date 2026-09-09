import { describe, expect, test } from 'bun:test';
import { parseApiError } from './api-error';

describe('parseApiError', () => {
  test('422 body with error string surfaces that string', () => {
    const body = { error: 'Contract size 0.25 is not a supported quantity increment' };
    expect(parseApiError(422, body)).toBe(
      'Contract size 0.25 is not a supported quantity increment',
    );
    expect(parseApiError(422, JSON.stringify(body))).toBe(
      'Contract size 0.25 is not a supported quantity increment',
    );
  });

  test('409 instrument conflict surfaces the server error, not the status', () => {
    const body = {
      error: 'Conflict: orb-NQ is already trading NQ.v.0 on this account',
      code: 'instrument_conflict',
    };
    expect(parseApiError(409, body)).toBe(
      'Conflict: orb-NQ is already trading NQ.v.0 on this account',
    );
    expect(parseApiError(409, JSON.stringify(body))).toBe(
      'Conflict: orb-NQ is already trading NQ.v.0 on this account',
    );
  });

  test('empty or non-json bodies fall back to API Error: status', () => {
    expect(parseApiError(500, '')).toBe('API Error: 500');
    expect(parseApiError(500, '   ')).toBe('API Error: 500');
    expect(parseApiError(500, 'not-json')).toBe('API Error: 500');
    expect(parseApiError(500, '<html>nope</html>')).toBe('API Error: 500');
  });

  test('missing, empty, or non-string error fields fall back', () => {
    expect(parseApiError(422, {})).toBe('API Error: 422');
    expect(parseApiError(422, { error: '' })).toBe('API Error: 422');
    expect(parseApiError(422, { error: '   ' })).toBe('API Error: 422');
    expect(parseApiError(422, { error: 123 })).toBe('API Error: 422');
    expect(parseApiError(422, { code: 'only_code' })).toBe('API Error: 422');
  });
});
