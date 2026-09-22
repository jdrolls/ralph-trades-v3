#!/usr/bin/env node
// Build-time auth-config guard for the Ralph dashboard.
// Refuses to build if production is configured with the legacy default
// password 'ralphrocks', no auth at all, or no API internal secret (#21).

const isProd = process.env.NODE_ENV === 'production'
const cfEnabled = process.env.CF_ACCESS_ENABLED === 'true'
const password = process.env.RALPH_SITE_PASSWORD ?? ''
const apiSecret = process.env.RALPH_API_INTERNAL_SECRET ?? ''
const findStrategyReadSecret = process.env.RALPH_FINDSTRATEGY_READ_SECRET ?? ''
const operatorSecret = process.env.RALPH_OPERATOR_SIGNING_SECRET ?? ''

function fail(msg) {
  console.error(`\n[check-env] ${msg}\n`)
  process.exit(1)
}

// Auth-boundary checks (CF Access JWT or Basic password)
if (cfEnabled) {
  const team = process.env.CF_ACCESS_TEAM ?? ''
  const aud = process.env.CF_ACCESS_AUD ?? ''
  if (!team) fail('CF_ACCESS_ENABLED=true but CF_ACCESS_TEAM is unset.')
  if (!aud) fail('CF_ACCESS_ENABLED=true but CF_ACCESS_AUD is unset.')
} else {
  if (password === 'ralphrocks') {
    fail(
      'RALPH_SITE_PASSWORD is the legacy default ("ralphrocks") — refusing to build.\n' +
        '          Rotate to a long random value, or set CF_ACCESS_ENABLED=true ' +
        '(with CF_ACCESS_TEAM and CF_ACCESS_AUD).',
    )
  }
  if (isProd) {
    if (!password) {
      fail(
        'RALPH_SITE_PASSWORD is unset and CF_ACCESS_ENABLED is not "true".\n' +
          '          Production builds must have one of those configured.',
      )
    }
    if (password.length < 16) {
      fail(
        `RALPH_SITE_PASSWORD is ${password.length} chars — production requires ≥ 16.`,
      )
    }
  }
}

// Issue #21 — prod must inject the API bearer; otherwise mutations 401.
if (isProd) {
  if (!apiSecret) {
    fail(
      'RALPH_API_INTERNAL_SECRET is unset.\n' +
        '          Production builds must set the shared secret used to authenticate to the Hono API.',
    )
  }
  if (apiSecret.length < 32) {
    fail(
      `RALPH_API_INTERNAL_SECRET is ${apiSecret.length} chars — production requires ≥ 32.`,
    )
  }
  if (findStrategyReadSecret.length < 32 || findStrategyReadSecret === apiSecret) {
    fail('RALPH_FINDSTRATEGY_READ_SECRET must be a distinct value of ≥ 32 chars in production.')
  }
  if (cfEnabled && operatorSecret.length < 32) {
    fail(
      `RALPH_OPERATOR_SIGNING_SECRET is ${operatorSecret.length} chars — Cloudflare operator attribution requires ≥ 32.`,
    )
  }
}
