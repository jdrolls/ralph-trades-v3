import { describe, expect, test } from 'bun:test';
import { analyzeExactAgreement } from '../audit_sim_account_capacity.ts';

describe('#1101 capacity audit exact agreement', () => {
  const exact = ['SimRalph-53', 'SimRalph-54', 'SimRalph-55', 'SimRalph-56'];

  test('passes only complete, duplicate-free agreement', () => {
    const result = analyzeExactAgreement(53, 56, exact, exact, exact);
    expect(result.verification_scope).toBe('three_way');
    expect(result.provider_db_agreement).toBe(true);
    expect(result.exact_agreement).toBe(true);
    expect(result.nt).toEqual({ count: 4, missing: [], duplicates: [], out_of_scope_count: 0 });
  });

  test('duplicates are visible and block agreement instead of Set-hiding', () => {
    const result = analyzeExactAgreement(53, 56, [...exact, 'SimRalph-54'], exact, exact);
    expect(result.exact_agreement).toBe(false);
    expect(result.nt.duplicates).toEqual(['SimRalph-54']);
    expect(result.nt.count).toBe(5);
  });

  test('missing names block agreement while out-of-scope names remain context', () => {
    const result = analyzeExactAgreement(53, 56, exact, exact.slice(0, 3), [...exact, 'SimRalph-52']);
    expect(result.exact_agreement).toBe(false);
    expect(result.crosstrade.missing).toEqual(['SimRalph-56']);
    expect(result.ralph.out_of_scope_count).toBe(1);
  });

  test('provider-to-Ralph audit is complete, duplicate-free, and never presented as NT evidence', () => {
    const result = analyzeExactAgreement(53, 56, undefined, exact, exact);
    expect(result).toMatchObject({
      verification_scope: 'provider_db',
      provider_db_agreement: true,
      exact_agreement: null,
    });
    expect('nt' in result).toBe(false);
  });

  test('provider-to-Ralph audit fails on either source missing or duplicating a requested name', () => {
    const missing = analyzeExactAgreement(53, 56, undefined, exact.slice(0, 3), exact);
    const duplicate = analyzeExactAgreement(53, 56, undefined, exact, [...exact, 'SimRalph-54']);
    expect(missing.provider_db_agreement).toBe(false);
    expect(duplicate.provider_db_agreement).toBe(false);
    expect(duplicate.ralph.duplicates).toEqual(['SimRalph-54']);
  });
});
