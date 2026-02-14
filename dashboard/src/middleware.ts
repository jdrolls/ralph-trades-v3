import { NextResponse } from 'next/server'
import type { NextRequest } from 'next/server'

const PASSWORD = process.env.RALPH_SITE_PASSWORD || 'ralphrocks'

export function middleware(request: NextRequest) {
  const authHeader = request.headers.get('authorization')

  if (authHeader) {
    const base64 = authHeader.split(' ')[1]
    if (base64) {
      const decoded = Buffer.from(base64, 'base64').toString()
      const password = decoded.includes(':') ? decoded.split(':').slice(1).join(':') : decoded
      if (password === PASSWORD) {
        return NextResponse.next()
      }
    }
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
