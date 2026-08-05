#!/bin/bash
# Hermetic regression harness for #1370's wrong-database audit diagnostics.
set -u

# Hermetic: keep the Buzz alert sink inert so running tests never publishes
# to the live #ralph-alerts channel. /dev/null is not a regular file, so the
# sink's config check fails and it exits 0 without touching the relay.
export RALPH_BUZZ_ALERT_ENV=/dev/null
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
FAILURES=0
ok() { echo "  PASS: $1"; }
bad() { echo "  FAIL: $1"; FAILURES=$((FAILURES + 1)); }

temp="$(mktemp -d)"
trap 'rm -rf "$temp"' EXIT
bin="$temp/bin"
fake="$temp/fake"
scripts="$temp/repo/scripts"
telegram="$temp/telegram"
python_bin="$(command -v python3)"
mkdir -p "$bin" "$fake" "$scripts"

cp "$ROOT/scripts/notify.sh" "$ROOT/scripts/notify.py" \
    "$ROOT/scripts/notification_policy.py" "$ROOT/scripts/notify.endpoint" "$scripts/"
chmod +x "$scripts/notify.sh"

cat > "$bin/curl" <<'EOF'
#!/bin/bash
printf '%s\n' "$*" >> "$TELEGRAM_CAPTURE"
EOF
chmod +x "$bin/curl"

cat > "$fake/psycopg2.py" <<'EOF'
import os


class Cursor:
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        return False

    def execute(self, sql, params=None):
        if "INSERT INTO alert_fires" in sql and os.environ["FAKE_PG_MODE"] == "wrong-db":
            raise Exception('relation "alert_fires" does not exist')

    def fetchone(self):
        return ("ralph", 5432, os.environ["FAKE_PG_MODE"] == "healthy")


class Connection:
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        return False

    def cursor(self):
        return Cursor()


def connect(**kwargs):
    return Connection()
EOF

run_log_only() {
    local mode="$1" stderr="$2" rc=0
    PYTHONPATH="$fake" FAKE_PG_MODE="$mode" "$python_bin" "$scripts/notify.py" \
        --log-only --type stub --subject subject --severity CRITICAL --source test \
        --message 'wrong db message' --delivered true --delivery-action immediate \
        >/dev/null 2>"$stderr" || rc=$?
    LOG_ONLY_RC="$rc"
}

run_notify_sh() {
    local mode="$1" stderr="$2" rc=0
    TELEGRAM_CAPTURE="$telegram" PATH="$bin:$PATH" RALPH_NOTIFY_PYTHON="$python_bin" \
        PYTHONPATH="$fake" FAKE_PG_MODE="$mode" TELEGRAM_BOT_TOKEN=x TELEGRAM_CHAT_ID=y \
        bash "$scripts/notify.sh" --type stub --subject subject --severity CRITICAL \
        --source test --message 'wrong db message' >/dev/null 2>"$stderr" || rc=$?
    NOTIFY_SH_RC="$rc"
}

wrong_direct_stderr="$temp/wrong-direct.stderr"
run_log_only wrong-db "$wrong_direct_stderr"
[[ "$LOG_ONLY_RC" -eq 3 ]] && ok "wrong-db log-only exits 3" \
    || bad "wrong-db log-only exited $LOG_ONLY_RC, expected 3"
grep -Fq 'alert_fires_write_failed' "$wrong_direct_stderr" \
    && ok "wrong-db log-only reports the audit-write error" \
    || bad "wrong-db log-only omitted alert_fires_write_failed"
grep -Fq 'alert_fires ABSENT' "$wrong_direct_stderr" \
    && ok "wrong-db log-only identifies the absent alert_fires table" \
    || bad "wrong-db log-only omitted the wrong-database discriminator"

wrong_shell_stderr="$temp/wrong-shell.stderr"
run_notify_sh wrong-db "$wrong_shell_stderr"
[[ "$NOTIFY_SH_RC" -eq 0 ]] && ok "wrong-db notify.sh preserves delivery exit 0" \
    || bad "wrong-db notify.sh exited $NOTIFY_SH_RC"
grep -Fq 'text=wrong db message' "$telegram" \
    && ok "wrong-db notify.sh still delivers the message" \
    || bad "wrong-db notify.sh did not deliver the message"
grep -Fq 'notify.sh: alert_fires audit row NOT written' "$wrong_shell_stderr" \
    && ok "wrong-db notify.sh makes the failed audit visible" \
    || bad "wrong-db notify.sh omitted the failed-audit summary"

healthy_direct_stderr="$temp/healthy-direct.stderr"
run_log_only healthy "$healthy_direct_stderr"
[[ "$LOG_ONLY_RC" -eq 0 ]] && ok "healthy log-only exits 0" \
    || bad "healthy log-only exited $LOG_ONLY_RC"
if ! grep -Fq 'alert_fires_write_failed' "$healthy_direct_stderr"; then
    ok "healthy log-only emits no audit-write error"
else
    bad "healthy log-only emitted alert_fires_write_failed"
fi

: > "$telegram"
healthy_shell_stderr="$temp/healthy-shell.stderr"
run_notify_sh healthy "$healthy_shell_stderr"
[[ "$NOTIFY_SH_RC" -eq 0 ]] && ok "healthy notify.sh exits 0" \
    || bad "healthy notify.sh exited $NOTIFY_SH_RC"
grep -Fq 'text=wrong db message' "$telegram" \
    && ok "healthy notify.sh delivers the message" \
    || bad "healthy notify.sh did not deliver the message"
if ! grep -Fq 'alert_fires audit row NOT written' "$healthy_shell_stderr"; then
    ok "healthy notify.sh emits no failed-audit summary"
else
    bad "healthy notify.sh emitted a failed-audit summary"
fi

if [[ "$FAILURES" == 0 ]]; then
    echo "ALL PASSED — notify.sh wrong-db audit harness"
    exit 0
fi
exit 1
