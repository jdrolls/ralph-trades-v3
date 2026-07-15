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

// Issue #21 — when the request is /api/*, swap whatever auth header the user sent
// (CF Access JWT or browser Basic) for the internal bearer the API expects.
// The next.config.js rewrite forwards these headers verbatim to localhost:4000.
function authorize(request: NextRequest): NextResponse {
  const url = new URL(request.url)
  if (url.pathname.startsWith('/api/') && RALPH_API_INTERNAL_SECRET) {
    const headers = new Headers(request.headers)
    headers.set('authorization', `Bearer ${RALPH_API_INTERNAL_SECRET}`)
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
      if (result.ok) return authorize(request)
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
