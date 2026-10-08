#!/usr/bin/env bash
# Stub harness for archive-telemetry-wrapper.sh. No database, no live notify.
set -uo pipefail
# Issue #2104: notify.sh defaults to RALPH_TELEGRAM_MODE=off (no Telegram send);
# this harness asserts on Telegram sends, so it runs in `all` mode.
export RALPH_TELEGRAM_MODE=all
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
WRAPPER="$ROOT/scripts/archive-telemetry-wrapper.sh"
PASS=0
ok() { echo "  ✓ $*"; PASS=$((PASS + 1)); }
die() { echo "✗ FAIL: $*" >&2; exit 1; }
[[ -f "$WRAPPER" ]] || die "wrapper not found"

grep -q 'EXIT_CODE=0' "$WRAPPER" && grep -q '|| EXIT_CODE=$?' "$WRAPPER" \
  || die "wrapper missing gotcha #81 EXIT_CODE=0; cmd || EXIT_CODE=\$? pattern"
! grep -E 'timeout .*; EXIT_CODE=\$\?' "$WRAPPER" >/dev/null \
  || die "wrapper captures EXIT_CODE after a failing command (gotcha #81 trap)"
ok "gotcha #81 EXIT_CODE capture"

grep -q 'notify.sh' "$WRAPPER" || die "wrapper does not use notify.sh chokepoint"
ok "notify.sh chokepoint"

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
PROJECT="$WORK/project"
STUB="$WORK/stubbin"
mkdir -p "$PROJECT/scripts" "$PROJECT/engine/.venv/bin" "$STUB"
cp "$WRAPPER" "$PROJECT/scripts/archive-telemetry-wrapper.sh"
cp "$ROOT/scripts/notify.sh" "$ROOT/scripts/notify.endpoint" "$PROJECT/scripts/"
chmod +x "$PROJECT/scripts/archive-telemetry-wrapper.sh" "$PROJECT/scripts/notify.sh"
printf 'TELEGRAM_BOT_TOKEN=x\nTELEGRAM_CHAT_ID=y\n' > "$PROJECT/engine/.env"

cat > "$STUB/timeout" <<'EOF'
#!/usr/bin/env bash
# drop the duration arg, run the rest
shift
exec "$@"
EOF
chmod +x "$STUB/timeout"

cat > "$PROJECT/engine/.venv/bin/python3" <<'EOF'
#!/usr/bin/env bash
echo "SUMMARY: table=nt_account_snapshots mode=apply candidates=1 copied=1 deleted=1 status=ok"
exit "${PYTHON_RC:-0}"
EOF
chmod +x "$PROJECT/engine/.venv/bin/python3"
cat > "$PROJECT/engine/.venv/bin/activate" <<EOF
export PATH="$PROJECT/engine/.venv/bin:\$PATH"
EOF
ln -s python3 "$PROJECT/engine/.venv/bin/python"

export PATH="$STUB:$PATH"
export TELEMETRY_ARCHIVE_LOG="$WORK/archive.log"
export TELEMETRY_ARCHIVE_APPLY=1
export TELEMETRY_ARCHIVE_ENABLED=1
export RALPH_NOTIFY_CURL="$STUB/curl"
export TELEGRAM_BOT_TOKEN=x
export TELEGRAM_CHAT_ID=y
cat > "$STUB/curl" <<'EOF'
#!/usr/bin/env bash
echo "$*" >> "${NOTIFY_LOG:-/dev/null}"
exit 0
EOF
chmod +x "$STUB/curl"

NOTIFY_LOG="$WORK/notify.log"
export NOTIFY_LOG

set +e
( cd "$PROJECT" && bash scripts/archive-telemetry-wrapper.sh )
RC=$?
set -e
[[ "$RC" -eq 0 ]] || die "success stub exited $RC"
ok "success stub exits 0"
[[ ! -s "$NOTIFY_LOG" ]] || die "success path notified Telegram: $(cat "$NOTIFY_LOG")"
ok "success path is journal-only"

PYTHON_RC=1
export PYTHON_RC
NOTIFY_LOG="$WORK/notify-fail.log"
export NOTIFY_LOG
set +e
( cd "$PROJECT" && bash scripts/archive-telemetry-wrapper.sh )
RC=$?
set -e
[[ "$RC" -eq 1 ]] || die "failure stub exited $RC want 1"
ok "failure stub exits non-zero"
[[ -s "$NOTIFY_LOG" ]] || die "failure path did not invoke notify/curl"
ok "failure path notifies"

unset PYTHON_RC
export TELEMETRY_ARCHIVE_ENABLED=0
NOTIFY_LOG="$WORK/notify-skip.log"
export NOTIFY_LOG
set +e
( cd "$PROJECT" && bash scripts/archive-telemetry-wrapper.sh )
RC=$?
set -e
[[ "$RC" -eq 0 ]] || die "kill switch exited $RC"
grep -q 'TELEMETRY_ARCHIVE_ENABLED=0' "$TELEMETRY_ARCHIVE_LOG" || die "kill switch did not log skip"
ok "kill switch skips python"

echo "PASS ($PASS assertions) archive_telemetry_wrapper"
