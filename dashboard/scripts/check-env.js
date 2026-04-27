#!/usr/bin/env node
// Build-time auth-config guard for the Ralph dashboard.
// Refuses to build if production is configured with the legacy default
// password 'ralphrocks' or with no password at all (and CF Access is off).

const isProd = process.env.NODE_ENV === 'production'
const cfEnabled = process.env.CF_ACCESS_ENABLED === 'true'
const password = process.env.RALPH_SITE_PASSWORD ?? ''

function fail(msg) {
  console.error(`\n[check-env] ${msg}\n`)
  process.exit(1)
}

if (cfEnabled) {
  const team = process.env.CF_ACCESS_TEAM ?? ''
  const aud = process.env.CF_ACCESS_AUD ?? ''
  if (!team) fail('CF_ACCESS_ENABLED=true but CF_ACCESS_TEAM is unset.')
  if (!aud) fail('CF_ACCESS_ENABLED=true but CF_ACCESS_AUD is unset.')
  process.exit(0)
}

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
