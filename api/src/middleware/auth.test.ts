import { describe, expect, test } from 'bun:test';
import { createHmac } from 'node:crypto';
import { requireFindStrategyReadAuth, verifyTrustedOperatorIdentity } from './auth';

const API_SECRET = 'api-secret-that-is-at-least-32-characters';
const FINDSTRATEGY_READ_SECRET = 'findstrategy-read-secret-at-least-32-chars';
const OPERATOR_SECRET = 'different-operator-secret-at-least-32-chars';
process.env.RALPH_API_INTERNAL_SECRET = API_SECRET;
process.env.RALPH_FINDSTRATEGY_READ_SECRET = FINDSTRATEGY_READ_SECRET;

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

describe('FindStrategy scoped read credential', () => {
  function context(method: string, authorization?: string) {
    let identityWasSet = false;
    const c = {
      req: { method, header: (name: string) => name === 'authorization' ? authorization : undefined },
      json: (body: unknown, status: number) => new Response(JSON.stringify(body), { status }),
      set: () => { identityWasSet = true; },
    };
    return { c, identityWasSet: () => identityWasSet };
  }

  test('accepts only the scoped GET credential without assigning operator identity', async () => {
    const request = context('GET', `Bearer ${FINDSTRATEGY_READ_SECRET}`);
    let nextCalled = false;
    await requireFindStrategyReadAuth(request.c as any, async () => { nextCalled = true; });
    expect(nextCalled).toBe(true);
    expect(request.identityWasSet()).toBe(false);
  });

  test('rejects missing, wrong, and non-GET scoped credentials while retaining the internal bearer', async () => {
    for (const authorization of [undefined, 'Bearer wrong-test-token']) {
      const response = await requireFindStrategyReadAuth(context('GET', authorization).c as any, async () => {});
      expect((response as Response).status).toBe(401);
    }
    const mutation = await requireFindStrategyReadAuth(
      context('POST', `Bearer ${FINDSTRATEGY_READ_SECRET}`).c as any,
      async () => {},
    );
    expect((mutation as Response).status).toBe(401);

    const internal = context('GET', `Bearer ${API_SECRET}`);
    let nextCalled = false;
    await requireFindStrategyReadAuth(internal.c as any, async () => { nextCalled = true; });
    expect(nextCalled).toBe(true);
  });
});
