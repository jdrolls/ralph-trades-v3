#!/usr/bin/env bash
# Hermetic contract test for install-findstrategy-read-secret.sh. The ssh seam
# executes the actual remote body against a fake HOME; no live host is contacted.

set -uo pipefail
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
SCRIPT="$REPO_ROOT/scripts/install-findstrategy-read-secret.sh"
PASS=0
ok() { printf '  ✓ %s\n' "$1"; PASS=$((PASS + 1)); }
die() { printf '✗ FAIL: %s\n' "$1" >&2; exit 1; }
[ -f "$SCRIPT" ] || die "installer not found: $SCRIPT"

WORK="$(mktemp -d "$REPO_ROOT/.findstrategy-read-secret-test.XXXXXX")"
trap 'rm -rf "$WORK"' EXIT
SECRET='0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef'
WEAK_SECRET='deadbeef'

STUB_BIN="$WORK/bin"
mkdir -p "$STUB_BIN"
SSH_LOG="$WORK/ssh.log"
SYSTEMCTL_LOG="$WORK/systemctl.log"
DASHBOARD_DEPLOY_LOG="$WORK/dashboard-deploy.log"
: > "$SSH_LOG"
: > "$SYSTEMCTL_LOG"
: > "$DASHBOARD_DEPLOY_LOG"

# Capture only ssh argv, then execute the real remote bootstrap with its stdin.
cat > "$STUB_BIN/ssh-stub" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
printf '<%s>\n' "$@" >> "$SSH_LOG"
exec env HOME="$FAKE_HOME" PATH="$STUB_BIN:$PATH" bash -c "$2"
EOF
cat > "$STUB_BIN/systemctl" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
printf '%s\n' "$*" >> "$SYSTEMCTL_LOG"
case "$*" in
  '--user daemon-reload'|'--user restart ralph-api.service') exit 0 ;;
  *) printf 'unexpected systemctl invocation: %s\n' "$*" >&2; exit 99 ;;
esac
EOF
cat > "$STUB_BIN/ssh" <<'EOF'
#!/usr/bin/env bash
printf 'LIVE-SSH ESCAPE: %s\n' "$*" >&2
exit 97
EOF
chmod +x "$STUB_BIN/ssh-stub" "$STUB_BIN/systemctl" "$STUB_BIN/ssh"

export RALPH_FINDSTRATEGY_READ_SECRET_SSH="$STUB_BIN/ssh-stub"
export RALPH_LIVE_SSH_HOST='fake-ralph-live'
export SSH_LOG SYSTEMCTL_LOG DASHBOARD_DEPLOY_LOG STUB_BIN
# A real ssh invocation is structurally rejected.
export PATH="$STUB_BIN:$PATH"

new_fake_home() {
  FAKE_HOME="$WORK/home-$1"
  API_UNIT="$FAKE_HOME/.config/systemd/user/ralph-api.service"
  DASH_UNIT="$FAKE_HOME/.config/systemd/user/ralph-dashboard.service"
  ENGINE_ENV="$FAKE_HOME/live/ralph-trades-v3/engine/.env"
  mkdir -p "$(dirname "$API_UNIT")" "$(dirname "$ENGINE_ENV")"
  cat > "$API_UNIT" <<'EOF'
[Unit]
Description=API
[Service]
Environment=NODE_ENV=production
Environment=OTHER_API_VALUE=preserve
ExecStart=/bin/true
EOF
  cat > "$DASH_UNIT" <<'EOF'
[Service]
Environment=RALPH_API_INTERNAL_SECRET=dashboard-only-value
ExecStart=/bin/true
EOF
  cat > "$ENGINE_ENV" <<'EOF'
DATABENTO_API_KEY=engine-only-value
RALPH_API_INTERNAL_SECRET=engine-only-value
EOF
  cat > "$FAKE_HOME/live/ralph-trades-v3/deploy-dashboard.sh" <<'EOF'
#!/usr/bin/env bash
printf 'dashboard rebuild\n' >> "$DASHBOARD_DEPLOY_LOG"
EOF
  chmod +x "$FAKE_HOME/live/ralph-trades-v3/deploy-dashboard.sh"
  chmod 600 "$API_UNIT" "$DASH_UNIT" "$ENGINE_ENV"
  cp "$DASH_UNIT" "$WORK/dashboard-before-$1"
  cp "$ENGINE_ENV" "$WORK/engine-before-$1"
  export FAKE_HOME
}

run_installer() {
  OUT="$(printf '%s\n' "$1" | bash "$SCRIPT" "${2:-}" 2>&1)"
  RC=$?
}

printf '═══ FindStrategy read-secret installer hermetic test ═══\n'

# Missing and weak input fail before contacting the remote host.
new_fake_home missing
: > "$SSH_LOG"
run_installer ''
[ "$RC" -ne 0 ] || die 'missing stdin must fail'
grep -Fq 'protected stdin' <<<"$OUT" || die "missing stdin error was not explicit: $OUT"
[ ! -s "$SSH_LOG" ] || die 'missing stdin contacted ssh'
ok 'missing protected-stdin secret is rejected before ssh'

new_fake_home weak
: > "$SSH_LOG"
run_installer "$WEAK_SECRET"
[ "$RC" -ne 0 ] || die 'weak stdin must fail'
grep -Fq '32+ hexadecimal' <<<"$OUT" || die "weak input error was not explicit: $OUT"
[ ! -s "$SSH_LOG" ] || die 'weak stdin contacted ssh'
ok 'weak protected-stdin secret is rejected before ssh'

# --check detects drift and has no mutation or systemctl side effects.
new_fake_home check
: > "$SYSTEMCTL_LOG"
run_installer "$SECRET" --check
[ "$RC" -eq 1 ] || die "--check drift must exit 1, got $RC: $OUT"
grep -Fq 'DRIFT:' <<<"$OUT" || die "--check did not report drift: $OUT"
[ ! -s "$SYSTEMCTL_LOG" ] || die '--check invoked systemctl'
[ ! -e "$API_UNIT.tmp" ] || die '--check left an API temporary file'
ok '--check reports API-unit drift without side effects'

# Update touches precisely the API/dashboard units and restarts only their services.
new_fake_home update
: > "$SYSTEMCTL_LOG"
: > "$DASHBOARD_DEPLOY_LOG"
: > "$SSH_LOG"
run_installer "$SECRET"
[ "$RC" -eq 0 ] || die "installer update failed ($RC): $OUT"
for unit in "$API_UNIT" "$DASH_UNIT"; do
  grep -Fxq "Environment=RALPH_FINDSTRATEGY_READ_SECRET=$SECRET" "$unit" \
    || die "unit did not receive the scoped secret: $unit"
  [ "$(grep -c '^Environment=RALPH_FINDSTRATEGY_READ_SECRET=' "$unit")" = 1 ] \
    || die "unit does not have exactly one scoped-secret line: $unit"
done
cmp -s "$ENGINE_ENV" "$WORK/engine-before-update" || die 'engine .env changed'
[ "$(cat "$SYSTEMCTL_LOG")" = $'--user daemon-reload\n--user restart ralph-api.service' ] \
  || die "wrong systemctl sequence: $(cat "$SYSTEMCTL_LOG")"
[ "$(cat "$DASHBOARD_DEPLOY_LOG")" = 'dashboard rebuild' ] \
  || die 'installer did not rebuild the dashboard after secret rotation'
if grep -Fq "$SECRET" <<<"$OUT" || grep -Fq "$SECRET" "$SSH_LOG"; then
  die 'secret leaked in installer output or ssh command arguments'
fi
if grep -Eq 'ralph-engine|engine/\.env' "$SYSTEMCTL_LOG"; then
  die "non-API service appeared in systemctl log: $(cat "$SYSTEMCTL_LOG")"
fi
ok 'update reaches only API/dashboard units, rebuilds the dashboard, and redacts the secret'

# A matching re-run is a no-op: no temporary replacement and no extra restart.
cp "$API_UNIT" "$WORK/api-before-idempotent"
run_installer "$SECRET"
[ "$RC" -eq 0 ] || die "idempotent re-run failed ($RC): $OUT"
grep -Fq 'already in sync' <<<"$OUT" || die "idempotent result was not explicit: $OUT"
cmp -s "$API_UNIT" "$WORK/api-before-idempotent" || die 'idempotent re-run changed API unit'
[ "$(wc -l < "$SYSTEMCTL_LOG" | tr -d ' ')" = 2 ] || die 'idempotent re-run restarted API'
[ ! -s <(grep -F "$SECRET" "$SSH_LOG") ] || die 'secret appeared in ssh argv after re-run'
ok 'matching re-run is idempotent and leaves all service operations unchanged'

# In-sync --check is a clean no-op too.
run_installer "$SECRET" --check
[ "$RC" -eq 0 ] || die "in-sync --check failed ($RC): $OUT"
grep -Fq 'already in sync' <<<"$OUT" || die "in-sync --check did not say in sync: $OUT"
[ "$(wc -l < "$SYSTEMCTL_LOG" | tr -d ' ')" = 2 ] || die 'in-sync --check invoked systemctl'
ok 'in-sync --check exits cleanly without a restart'

printf '═══ %s/6 passed ═══\n' "$PASS"
[ "$PASS" -eq 6 ] || die "expected 6 passing checks, got $PASS"
