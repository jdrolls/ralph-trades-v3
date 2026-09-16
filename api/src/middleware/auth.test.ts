import { beforeAll, describe, expect, test } from 'bun:test';
import { createHmac } from 'node:crypto';
import { Hono } from 'hono';

const API_SECRET = 'api-secret-that-is-at-least-32-characters';
const OPERATOR_SECRET = 'different-operator-secret-at-least-32-chars';

let app: Hono;

beforeAll(async () => {
  process.env.RALPH_API_INTERNAL_SECRET = API_SECRET;
  process.env.RALPH_OPERATOR_SIGNING_SECRET = OPERATOR_SECRET;
  const { getTrustedOperator, requireBearerAuth } = await import('./auth');
  app = new Hono();
  app.use('*', requireBearerAuth);
  app.get('/whoami', (c) => c.json({ operator: getTrustedOperator(c) }));
});

function signature(secret: string, subject: string, email: string): string {
  return createHmac('sha256', secret).update(`${subject}\n${email}`).digest('hex');
}

describe('trusted operator boundary', () => {
  test('the API bearer alone does not create an operator identity', async () => {
    const response = await app.request('/whoami', {
      headers: { authorization: `Bearer ${API_SECRET}` },
    });
    expect(response.status).toBe(200);
    expect(await response.json()).toEqual({ operator: null });
  });

  test('a signature made with the API bearer is rejected', async () => {
    const subject = 'cf-user-123';
    const email = 'owner@example.com';
    const response = await app.request('/whoami', { headers: {
      authorization: `Bearer ${API_SECRET}`,
      'x-ralph-operator-subject': subject,
      'x-ralph-operator-email': email,
      'x-ralph-operator-signature': signature(API_SECRET, subject, email),
    } });
    expect((await response.json()).operator).toBeNull();
  });

  test('the separate signing credential authenticates the verified identity', async () => {
    const subject = 'cf-user-123';
    const email = 'owner@example.com';
    const response = await app.request('/whoami', { headers: {
      authorization: `Bearer ${API_SECRET}`,
      'x-ralph-operator-subject': subject,
      'x-ralph-operator-email': email,
      'x-ralph-operator-signature': signature(OPERATOR_SECRET, subject, email),
    } });
    expect(await response.json()).toEqual({ operator: { subject, email, source: 'cloudflare_access' } });
  });
});
