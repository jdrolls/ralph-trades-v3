/**
 * Issue #21 — bearer auth on mutating routes
 *
 * Defense-in-depth. Even if port 4000 leaks (UFW slip, SSRF, localhost compromise),
 * callers without the shared secret can't enable strategies, mutate prop-farm
 * accounting, or stop the engine. Read-only routes stay open — they're already
 * fronted by the dashboard's CF Access boundary, and the blast radius of a leaked
 * GET is bounded.
 *
 * Issue #30 refactor — middleware extracted from index.ts. Attached per-router so
 * mutating routers (engine, winners, live, prop-farm, health) carry it explicitly
 * and read-only routers (leaderboard, learning, risk, scaling) opt out by omission.
 */

import type { Context, Next } from 'hono';
import { createHmac, timingSafeEqual } from 'node:crypto';

const STARTUP_INTERNAL_SECRET = process.env.RALPH_API_INTERNAL_SECRET ?? '';
const STARTUP_FINDSTRATEGY_READ_SECRET = process.env.RALPH_FINDSTRATEGY_READ_SECRET ?? '';
const STARTUP_OPERATOR_SECRET = process.env.RALPH_OPERATOR_SIGNING_SECRET ?? '';
const IS_PROD = process.env.NODE_ENV === 'production';

if (IS_PROD && STARTUP_INTERNAL_SECRET.length < 32) {
  console.error(
    '[ralph-api] FATAL: RALPH_API_INTERNAL_SECRET must be set to a value of >= 32 chars in production. Refusing to start.',
  );
  process.exit(1);
}
if (IS_PROD && STARTUP_FINDSTRATEGY_READ_SECRET.length < 32) {
  console.error(
    '[ralph-api] FATAL: RALPH_FINDSTRATEGY_READ_SECRET must be set to a value of >= 32 chars in production. Refusing to start.',
  );
  process.exit(1);
}
if (IS_PROD && STARTUP_FINDSTRATEGY_READ_SECRET === STARTUP_INTERNAL_SECRET) {
  console.error(
    '[ralph-api] FATAL: RALPH_FINDSTRATEGY_READ_SECRET must differ from RALPH_API_INTERNAL_SECRET. Refusing to start.',
  );
  process.exit(1);
}
if (IS_PROD && STARTUP_OPERATOR_SECRET.length < 32) {
  throw new Error(
    '[ralph-api] FATAL: RALPH_OPERATOR_SIGNING_SECRET must be set to a value of >= 32 chars in production. Refusing to start.',
  );
}

export const AUTH_EXEMPT_PATHS = new Set(['/health', '/api/health']);
export const MUTATING_METHODS = new Set(['POST', 'PUT', 'PATCH', 'DELETE']);
export const OPERATOR_SUBJECT_HEADER = 'x-ralph-operator-subject';
export const OPERATOR_EMAIL_HEADER = 'x-ralph-operator-email';
export const OPERATOR_SIGNATURE_HEADER = 'x-ralph-operator-signature';

export type TrustedOperator = {
  subject: string;
  email: string | null;
  source: 'cloudflare_access';
};

function timingSafeEqualStr(a: string, b: string): boolean {
  if (a.length !== b.length) return false;
  let diff = 0;
  for (let i = 0; i < a.length; i++) diff |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return diff === 0;
}

/**
 * The dashboard signs the identity it learned from a verified Cloudflare
 * Access JWT before forwarding the request.  The API refuses plain inbound
 * actor headers: this keeps a caller from selecting an operator by JSON or a
 * forged header while preserving the existing bearer boundary.
 */
function trustedOperatorFromRequest(c: Context): TrustedOperator | null {
  const subject = c.req.header(OPERATOR_SUBJECT_HEADER)?.trim() ?? '';
  const emailRaw = c.req.header(OPERATOR_EMAIL_HEADER)?.trim().toLowerCase() ?? '';
  const signature = c.req.header(OPERATOR_SIGNATURE_HEADER)?.trim() ?? '';
  return verifyTrustedOperatorIdentity(subject, emailRaw, signature, process.env.RALPH_OPERATOR_SIGNING_SECRET ?? '');
}

export function verifyTrustedOperatorIdentity(
  subject: string,
  email: string,
  signature: string,
  signingSecret: string,
): TrustedOperator | null {
  const emailRaw = email.trim().toLowerCase();
  subject = subject.trim();
  signature = signature.trim();
  if (signingSecret.length < 32 || !subject || !signature || subject.length > 256 || emailRaw.length > 320) return null;

  const identity = `${subject}\n${emailRaw}`;
  const expected = createHmac('sha256', signingSecret)
    .update(identity)
    .digest('hex');
  if (signature.length !== expected.length) return null;
  if (!timingSafeEqual(Buffer.from(signature), Buffer.from(expected))) return null;
  return { subject, email: emailRaw || null, source: 'cloudflare_access' };
}

export function getTrustedOperator(c: Context): TrustedOperator | null {
  return c.get('trustedOperator' as never) as TrustedOperator | null;
}

export async function requireBearerAuth(c: Context, next: Next) {
  const internalSecret = process.env.RALPH_API_INTERNAL_SECRET ?? '';
  if (!internalSecret) {
    // Reachable in dev only (prod bails above). Loud-fail so devs notice.
    return c.json({ error: 'api-auth-not-configured' }, 503);
  }

  const header = c.req.header('authorization') ?? '';
  const expected = `Bearer ${internalSecret}`;
  if (!timingSafeEqualStr(header, expected)) {
    return c.json({ error: 'unauthorized' }, 401);
  }
  // Several isolated route tests use the historical minimal Context mock. Real
  // Hono contexts always expose set(); keeping those mocks compatible does not
  // create an identity because assignment handlers still require c.get().
  if (typeof (c as any).set === 'function') {
    c.set('trustedOperator' as never, trustedOperatorFromRequest(c) as never);
  }
  return next();
}

/**
 * Authenticates the two FindStrategy canonical read handlers only when attached
 * directly to those handlers. It deliberately has no shared-secret fallback:
 * accepting RALPH_API_INTERNAL_SECRET here would turn a read credential into a
 * mutation credential by equivalence.
 */
type FindStrategyReadSecrets = { readSecret: string; internalSecret: string };

/** Testable factory; production reads the process environment at request time. */
export function createFindStrategyReadBearerAuth(
  readSecrets: () => FindStrategyReadSecrets = () => ({
    readSecret: process.env.RALPH_FINDSTRATEGY_READ_SECRET ?? '',
    internalSecret: process.env.RALPH_API_INTERNAL_SECRET ?? '',
  }),
) {
  return async function requireFindStrategyReadBearerAuth(c: Context, next: Next) {
    const { readSecret, internalSecret } = readSecrets();
    // A duplicate credential would make the internal bearer valid on this
    // boundary. Fail closed even outside production, where startup validation is
    // intentionally less strict for local development.
    if (!readSecret || (internalSecret && readSecret === internalSecret)) {
      return c.json({ error: 'service_unavailable' }, 503);
    }

    const header = c.req.header('authorization') ?? '';
    if (!timingSafeEqualStr(header, `Bearer ${readSecret}`)) {
      return c.json({ error: 'unauthorized' }, 401);
    }
    return next();
  };
}

export const requireFindStrategyReadBearerAuth = createFindStrategyReadBearerAuth();

export async function authMiddleware(c: Context, next: Next) {
  if (!MUTATING_METHODS.has(c.req.method)) return next();
  const path = new URL(c.req.url).pathname;
  if (AUTH_EXEMPT_PATHS.has(path)) return next();
  return requireBearerAuth(c, next);
}
