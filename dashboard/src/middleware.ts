import { NextResponse } from 'next/server'
import type { NextRequest } from 'next/server'
import { createRemoteJWKSet, jwtVerify, type JWTPayload } from 'jose'

const CF_ACCESS_ENABLED = process.env.CF_ACCESS_ENABLED === 'true'
const CF_ACCESS_TEAM = process.env.CF_ACCESS_TEAM ?? ''
const CF_ACCESS_AUD = process.env.CF_ACCESS_AUD ?? ''
const CF_ACCESS_ALLOWED_EMAILS = (process.env.CF_ACCESS_ALLOWED_EMAILS ?? '')
  .split(',')
  .map((s) => s.trim().toLowerCase())
  .filter(Boolean)
const RALPH_SITE_PASSWORD = process.env.RALPH_SITE_PASSWORD ?? ''
const RALPH_API_INTERNAL_SECRET = process.env.RALPH_API_INTERNAL_SECRET ?? ''
const RALPH_FINDSTRATEGY_READ_SECRET = process.env.RALPH_FINDSTRATEGY_READ_SECRET ?? ''
const RALPH_OPERATOR_SIGNING_SECRET = process.env.RALPH_OPERATOR_SIGNING_SECRET ?? ''

const teamIssuer =
  CF_ACCESS_ENABLED && CF_ACCESS_TEAM ? `https://${CF_ACCESS_TEAM}.cloudflareaccess.com` : ''

const jwks =
  CF_ACCESS_ENABLED && CF_ACCESS_TEAM
    ? createRemoteJWKSet(new URL(`${teamIssuer}/cdn-cgi/access/certs`))
    : null

type VerifyResult = { ok: true; payload: JWTPayload } | { ok: false; reason: string }

async function verifyCfAccess(token: string): Promise<VerifyResult> {
  if (!jwks || !CF_ACCESS_AUD) {
    return { ok: false, reason: 'cf-access-misconfigured' }
  }
  try {
    const { payload } = await jwtVerify(token, jwks, {
      issuer: teamIssuer,
      audience: CF_ACCESS_AUD,
    })
    if (CF_ACCESS_ALLOWED_EMAILS.length > 0) {
      const email = typeof payload.email === 'string' ? payload.email.toLowerCase() : ''
      if (!CF_ACCESS_ALLOWED_EMAILS.includes(email)) {
        return { ok: false, reason: 'email-not-in-allowlist' }
      }
    }
    return { ok: true, payload }
  } catch {
    return { ok: false, reason: 'jwt-verify-failed' }
  }
}

function basicAuthOk(authHeader: string | null): boolean {
  // Defense in depth: even with the build-time guard, refuse the legacy default at runtime.
  if (!RALPH_SITE_PASSWORD || RALPH_SITE_PASSWORD === 'ralphrocks') return false
  if (!authHeader) return false
  const parts = authHeader.split(' ')
  if (parts.length !== 2 || parts[0].toLowerCase() !== 'basic') return false
  let decoded: string
  try {
    decoded = atob(parts[1])
  } catch {
    return false
  }
  const idx = decoded.indexOf(':')
  const password = idx === -1 ? decoded : decoded.slice(idx + 1)
  return password === RALPH_SITE_PASSWORD
}

const OPERATOR_SUBJECT_HEADER = 'x-ralph-operator-subject'
const OPERATOR_EMAIL_HEADER = 'x-ralph-operator-email'
const OPERATOR_SIGNATURE_HEADER = 'x-ralph-operator-signature'

async function signOperator(subject: string, email: string): Promise<string> {
  const key = await crypto.subtle.importKey(
    'raw',
    new TextEncoder().encode(RALPH_OPERATOR_SIGNING_SECRET),
    { name: 'HMAC', hash: 'SHA-256' },
    false,
    ['sign'],
  )
  const bytes = await crypto.subtle.sign(
    'HMAC',
    key,
    new TextEncoder().encode(`${subject}\n${email}`),
  )
  return Array.from(new Uint8Array(bytes), (byte) => byte.toString(16).padStart(2, '0')).join('')
}

// Issue #21 — when the request is /api/*, swap whatever auth header the user sent
// (CF Access JWT or browser Basic) for the internal bearer the API expects.
// The next.config.js rewrite forwards these headers verbatim to localhost:4000.
// The operator headers are deleted before this trust boundary and, when CF
// Access supplied a verified identity, replaced with an HMAC-authenticated
// identity that the API can attribute to the exact request.
async function authorize(request: NextRequest, operator?: { subject: string; email: string }): Promise<NextResponse> {
  const url = new URL(request.url)
  if (url.pathname.startsWith('/api/')) {
    const headers = new Headers(request.headers)
    headers.delete(OPERATOR_SUBJECT_HEADER)
    headers.delete(OPERATOR_EMAIL_HEADER)
    headers.delete(OPERATOR_SIGNATURE_HEADER)
    headers.delete('x-ralph-operator')
    headers.delete('x-ralph-actor')
    headers.delete('x-ralph-approved-by')
    const scopedFindStrategyPath = request.method === 'GET'
      && (url.pathname === '/api/discovery/shortlist' || url.pathname === '/api/opportunities')
    const apiSecret = scopedFindStrategyPath ? RALPH_FINDSTRATEGY_READ_SECRET : RALPH_API_INTERNAL_SECRET
    if (apiSecret) {
      if (operator && RALPH_OPERATOR_SIGNING_SECRET.length >= 32) {
        headers.set(OPERATOR_SUBJECT_HEADER, operator.subject)
        headers.set(OPERATOR_EMAIL_HEADER, operator.email)
        headers.set(OPERATOR_SIGNATURE_HEADER, await signOperator(operator.subject, operator.email))
      }
      // The bearer is always server-derived. The two scoped read routes receive
      // their read capability; every other route retains the internal bearer.
      headers.set('authorization', `Bearer ${apiSecret}`)
    } else {
      headers.delete('authorization')
    }
    return NextResponse.next({ request: { headers } })
  }
  return NextResponse.next()
}

export async function middleware(request: NextRequest) {
  // Deliberate exact-match deploy probe. Do not broaden this bypass: every
  // other dashboard route remains behind Cloudflare Access / Basic auth.
  if (request.nextUrl.pathname === '/deploy-health') {
    return NextResponse.next()
  }

  if (CF_ACCESS_ENABLED) {
    const token = request.headers.get('cf-access-jwt-assertion')
    if (token) {
      const result = await verifyCfAccess(token)
      if (result.ok) {
        const subject = typeof result.payload.sub === 'string' ? result.payload.sub.trim() : ''
        const email = typeof result.payload.email === 'string' ? result.payload.email.trim().toLowerCase() : ''
        return authorize(request, subject ? { subject, email } : undefined)
      }
    }
    return new NextResponse('Cloudflare Access required', { status: 401 })
  }

  if (basicAuthOk(request.headers.get('authorization'))) {
    return authorize(request)
  }
  return new NextResponse('Authentication required', {
    status: 401,
    headers: {
      'WWW-Authenticate': 'Basic realm="Ralph Trades"',
    },
  })
}

export const config = {
  matcher: ['/((?!_next/static|_next/image|favicon.ico).*)'],
}
