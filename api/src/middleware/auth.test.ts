import { describe, expect, test } from 'bun:test';
import { createHmac } from 'node:crypto';
import { verifyTrustedOperatorIdentity } from './auth';

const API_SECRET = 'api-secret-that-is-at-least-32-characters';
const OPERATOR_SECRET = 'different-operator-secret-at-least-32-chars';

function signature(secret: string, subject: string, email: string): string {
  return createHmac('sha256', secret).update(`${subject}\n${email}`).digest('hex');
}

describe('trusted operator boundary', () => {
  const subject = 'cf-user-123';
  const email = 'owner@example.com';

  test('the API bearer alone does not create an operator identity', () => {
    expect(verifyTrustedOperatorIdentity(subject, email, '', OPERATOR_SECRET)).toBeNull();
  });

  test('a signature made with the API bearer is rejected', () => {
    expect(verifyTrustedOperatorIdentity(
      subject, email, signature(API_SECRET, subject, email), OPERATOR_SECRET,
    )).toBeNull();
  });

  test('the separate signing credential authenticates the verified identity', () => {
    expect(verifyTrustedOperatorIdentity(
      subject, email, signature(OPERATOR_SECRET, subject, email), OPERATOR_SECRET,
    )).toEqual({ subject, email, source: 'cloudflare_access' });
  });
});
