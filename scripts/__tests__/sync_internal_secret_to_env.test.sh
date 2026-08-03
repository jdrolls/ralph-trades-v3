#!/usr/bin/env bash
# scripts/__tests__/sync_internal_secret_to_env.test.sh
#
# #1100 — mandatory stub-harness (FixIssue #52 ISC) for
# scripts/sync-internal-secret-to-env.sh. Proves the whole provisioning path with
# NO live box: the loud-abort branches, first-time append, idempotence, rotation
# replacement, --check drift detection, exactly-one-key invariant, 0600 perms,
# and the never-print-the-secret property.
#
# The seam is RALPH_SECRET_SYNC_SSH: the stub runs the remote body locally under
# `bash -s` with HOME pointed at a temp tree, so the real remote script text is
# what gets exercised — not a paraphrase of it.
#   Run: bash scripts/__tests__/sync_internal_secret_to_env.test.sh
#
# NOTE: the script under test uses `set -uo pipefail` (deliberately not -e, per
# gotcha #81), so this harness captures exit codes with `; RC=$?` and must not
# itself run under -e.

set -uo pipefail
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
SCRIPT="$REPO_ROOT/scripts/sync-internal-secret-to-env.sh"
PASS=0
ok()  { echo "  ✓ $*"; PASS=$((PASS+1)); }
die() { echo "✗ FAIL: $*" >&2; exit 1; }
[ -f "$SCRIPT" ] || die "script not found: $SCRIPT"

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

SECRET_A="0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
SECRET_B="fedcba9876543210fedcba9876543210fedcba9876543210fedcba9876543210"
SHORT_SECRET="deadbeef"

# ── stub ssh: run the piped remote body locally against a fake HOME ────────────
STUB_BIN="$WORK/bin"
mkdir -p "$STUB_BIN"
cat > "$STUB_BIN/ssh-stub" <<'EOF'
#!/usr/bin/env bash
# argv: <host> <command-string>; the remote body arrives on stdin.
exec env HOME="$FAKE_HOME" bash -c "$2"
EOF
chmod +x "$STUB_BIN/ssh-stub"
export RALPH_SECRET_SYNC_SSH="$STUB_BIN/ssh-stub"
export RALPH_LIVE_SSH_HOST="stub-host"
export RALPH_LIVE_REPO_DIR="live/ralph-trades-v3"

# A real `ssh` in this suite would mean the no-live-box claim is aspirational.
GUARD_BIN="$WORK/guardbin"
mkdir -p "$GUARD_BIN"
cat > "$GUARD_BIN/ssh" <<'EOF'
#!/usr/bin/env bash
echo "LIVE-SSH ESCAPE: ssh $*" >&2
exit 97
EOF
chmod +x "$GUARD_BIN/ssh"
export PATH="$GUARD_BIN:$PATH"

# ── fixture builders ──────────────────────────────────────────────────────────
CASE_N=0
new_home() {   # new_home <unit-secret|""> <env-secret|"NONE"> ; sets FAKE_HOME/UNIT/ENV_FILE
  CASE_N=$((CASE_N+1))
  FAKE_HOME="$WORK/home$CASE_N"
  UNIT="$FAKE_HOME/.config/systemd/user/ralph-api.service"
  ENV_FILE="$FAKE_HOME/live/ralph-trades-v3/engine/.env"
  mkdir -p "$(dirname "$UNIT")" "$(dirname "$ENV_FILE")"
  {
    echo "[Service]"
    echo "Environment=NODE_ENV=production"
    [ -n "${1:-}" ] && echo "Environment=RALPH_API_INTERNAL_SECRET=$1"
    echo "ExecStart=/bin/true"
  } > "$UNIT"
  {
    echo "POSTGRES_USER=ralph"
    echo "CROSSTRADE_SECRET_KEY=xt-not-the-one-under-test"
    [ "${2:-NONE}" != "NONE" ] && echo "RALPH_API_INTERNAL_SECRET=$2"
  } > "$ENV_FILE"
  chmod 600 "$ENV_FILE"
  export FAKE_HOME
}
run_sync() { OUT="$("$SCRIPT" "$@" 2>&1)"; RC=$?; }
env_value() { grep -oE '^RALPH_API_INTERNAL_SECRET=.*' "$ENV_FILE" | head -1 | cut -d= -f2-; }
env_key_count() { grep -cE '^RALPH_API_INTERNAL_SECRET=' "$ENV_FILE"; }

echo "═══ #1100 sync-internal-secret-to-env stub-harness ═══"

# ── 1. missing unit aborts loudly ─────────────────────────────────────────────
new_home "$SECRET_A" NONE
rm -f "$UNIT"
run_sync
[ "$RC" -ne 0 ] || die "case 1: missing unit must fail"
grep -q "FATAL: .*ralph-api.service not found" <<<"$OUT" || die "case 1: no loud message: $OUT"
ok "missing ralph-api unit aborts loudly"

# ── 2. missing env file aborts (never creates a bare one) ─────────────────────
new_home "$SECRET_A" NONE
rm -f "$ENV_FILE"
run_sync
[ "$RC" -ne 0 ] || die "case 2: missing env file must fail"
[ ! -f "$ENV_FILE" ] || die "case 2: must not create engine/.env"
grep -q "refusing to create a bare env file" <<<"$OUT" || die "case 2: no loud message: $OUT"
ok "missing engine/.env aborts without creating one"

# ── 3. unit carries no secret ────────────────────────────────────────────────
new_home "" NONE
run_sync
[ "$RC" -ne 0 ] || die "case 3: absent unit secret must fail"
grep -q "carries no RALPH_API_INTERNAL_SECRET" <<<"$OUT" || die "case 3: no loud message: $OUT"
[ "$(env_key_count)" = "0" ] || die "case 3: must not write on abort"
ok "unit without the secret aborts and writes nothing"

# ── 4. weak secret is refused (mirrors the API's own >=32 startup floor) ──────
new_home "$SHORT_SECRET" NONE
run_sync
[ "$RC" -ne 0 ] || die "case 4: short secret must fail"
grep -q "shorter than 32 chars" <<<"$OUT" || die "case 4: no loud message: $OUT"
[ "$(env_key_count)" = "0" ] || die "case 4: must not mirror a weak secret"
ok "sub-32-char secret is refused, nothing written"

# ── 5. first-time append (the production gap this script closes) ─────────────
new_home "$SECRET_A" NONE
run_sync
[ "$RC" -eq 0 ] || die "case 5: expected success, got $RC: $OUT"
[ "$(env_value)" = "$SECRET_A" ] || die "case 5: value not mirrored"
[ "$(env_key_count)" = "1" ] || die "case 5: expected exactly one key line"
grep -q "^POSTGRES_USER=ralph$" "$ENV_FILE" || die "case 5: clobbered unrelated env lines"
grep -q "^CROSSTRADE_SECRET_KEY=" "$ENV_FILE" || die "case 5: clobbered sibling secret"
[ "$(stat -f '%Lp' "$ENV_FILE" 2>/dev/null || stat -c '%a' "$ENV_FILE")" = "600" ] || die "case 5: perms not 0600"
ok "first-time append mirrors the secret, preserves siblings, keeps 0600"

# ── 6. the secret is never echoed ────────────────────────────────────────────
grep -q "$SECRET_A" <<<"$OUT" && die "case 6: SECRET LEAKED to stdout: $OUT"
grep -q "len=64" <<<"$OUT" || die "case 6: expected a redacted fingerprint: $OUT"
ok "output carries a redacted fingerprint, never the secret"

# ── 7. idempotent re-run ─────────────────────────────────────────────────────
run_sync
[ "$RC" -eq 0 ] || die "case 7: re-run must succeed"
grep -q "in-sync" <<<"$OUT" || die "case 7: expected in-sync short-circuit: $OUT"
[ "$(env_key_count)" = "1" ] || die "case 7: re-run duplicated the key"
ok "re-run is a no-op short-circuit, never duplicates the key"

# ── 8. rotation replaces a stale value in place ──────────────────────────────
new_home "$SECRET_B" "$SECRET_A"
run_sync
[ "$RC" -eq 0 ] || die "case 8: rotation must succeed: $OUT"
[ "$(env_value)" = "$SECRET_B" ] || die "case 8: stale value survived rotation"
[ "$(env_key_count)" = "1" ] || die "case 8: rotation left more than one key line"
ls "$(dirname "$ENV_FILE")"/.env.bak-1100-* >/dev/null 2>&1 || die "case 8: no backup written"
ok "rotation replaces the stale value in place and backs the file up"

# ── 9. duplicate pre-existing key lines collapse to exactly one ──────────────
new_home "$SECRET_B" "$SECRET_A"
echo "RALPH_API_INTERNAL_SECRET=$SECRET_A" >> "$ENV_FILE"
[ "$(env_key_count)" = "2" ] || die "case 9: fixture setup failed"
run_sync
[ "$RC" -eq 0 ] || die "case 9: expected success: $OUT"
[ "$(env_key_count)" = "1" ] || die "case 9: duplicates did not collapse"
[ "$(env_value)" = "$SECRET_B" ] || die "case 9: wrong surviving value"
ok "pre-existing duplicate key lines collapse to exactly one"

# ── 10. --check reports drift and writes nothing ─────────────────────────────
new_home "$SECRET_B" NONE
run_sync --check
[ "$RC" -eq 1 ] || die "case 10: --check drift must exit 1, got $RC"
grep -q "DRIFT:" <<<"$OUT" || die "case 10: expected DRIFT line: $OUT"
[ "$(env_key_count)" = "0" ] || die "case 10: --check must not write"
ok "--check reports missing-key drift and writes nothing"

# ── 11. --check on a rotated (stale) value also drifts ───────────────────────
new_home "$SECRET_B" "$SECRET_A"
run_sync --check
[ "$RC" -eq 1 ] || die "case 11: stale --check must exit 1"
grep -q "stale" <<<"$OUT" || die "case 11: expected stale drift wording: $OUT"
[ "$(env_value)" = "$SECRET_A" ] || die "case 11: --check mutated the file"
ok "--check flags a stale rotation without mutating the file"

# ── 12. --check on an in-sync box is a clean exit 0 ──────────────────────────
new_home "$SECRET_A" "$SECRET_A"
run_sync --check
[ "$RC" -eq 0 ] || die "case 12: in-sync --check must exit 0: $OUT"
grep -q "in-sync" <<<"$OUT" || die "case 12: expected in-sync line: $OUT"
ok "--check exits 0 when the env file already matches the unit"

# ── 13. unknown argument is a loud usage error, not a silent upsert ──────────
new_home "$SECRET_A" NONE
run_sync --wat
[ "$RC" -eq 64 ] || die "case 13: expected exit 64, got $RC"
[ "$(env_key_count)" = "0" ] || die "case 13: unknown arg must not write"
ok "unknown argument exits 64 without touching the box"

echo "═══ $PASS/13 passed ═══"
[ "$PASS" -eq 13 ] || die "expected 13 passing cases, got $PASS"
