import { describe, expect, test } from 'bun:test';
import { createHmac } from 'node:crypto';
import { Hono } from 'hono';
import { createFindStrategyReadBearerAuth, verifyTrustedOperatorIdentity } from './auth';

const API_SECRET = 'api-secret-that-is-at-least-32-characters';
const OPERATOR_SECRET = 'different-operator-secret-at-least-32-chars';

function signature(secret: string, subject: string, email: string): string {
  return createHmac('sha256', secret).update(`${subject}\n${email}`).digest('hex');
}

describe('FindStrategy scoped read bearer', () => {
  test('accepts only its dedicated bearer and fails closed when unconfigured', async () => {
    const readSecret = 'findstrategy-read-secret-at-least-32-characters';
    const internalSecret = 'internal-secret-at-least-32-characters';
    const app = new Hono();
    app.get('/scoped-read', createFindStrategyReadBearerAuth(() => ({ readSecret, internalSecret })), (c) => c.body(null, 204));

    expect((await app.request('/scoped-read')).status).toBe(401);
    expect((await app.request('/scoped-read', {
      headers: { authorization: `Bearer ${internalSecret}` },
    })).status).toBe(401);
    expect((await app.request('/scoped-read', {
      headers: { authorization: `Bearer ${readSecret}` },
    })).status).toBe(204);

    const colliding = new Hono();
    colliding.get('/scoped-read', createFindStrategyReadBearerAuth(() => ({ readSecret: internalSecret, internalSecret })), (c) => c.body(null, 204));
    expect((await colliding.request('/scoped-read', {
      headers: { authorization: `Bearer ${internalSecret}` },
    })).status).toBe(503);

    const missing = new Hono();
    missing.get('/scoped-read', createFindStrategyReadBearerAuth(() => ({ readSecret: '', internalSecret })), (c) => c.body(null, 204));
    expect((await missing.request('/scoped-read')).status).toBe(503);
  });
});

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
