#!/bin/bash
# Regression harness for the alert_fires audit-row interpreter (#1310 follow-up).
#
# psycopg2 lives ONLY in engine/.venv on both VPS boxes. notify.sh's log_delivery
# discards its own output and is `|| true`-guarded, so picking the wrong
# interpreter fails 100% silently: the Telegram alert still sends, but the
# alert_fires ledger stays empty forever and #1311/#1312 starve.
#
# These cases pin the resolution order: RALPH_NOTIFY_PYTHON > engine/.venv > python3.
set -u

# Hermetic: keep the Buzz alert sink inert so running tests never publishes
# to the live #ralph-alerts channel. /dev/null is not a regular file, so the
# sink's config check fails and it exits 0 without touching the relay.
export RALPH_BUZZ_ALERT_ENV=/dev/null
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
FAILURES=0
ok() { echo "  PASS: $1"; }
bad() { echo "  FAIL: $1"; FAILURES=$((FAILURES + 1)); }

# Build a temp repo with scripts/ + engine/.venv/bin/python, each interpreter
# candidate stubbed to record that IT was the one invoked.
# Args: <make_venv:yes|no> [override_path]
run_case() {
    local make_venv="$1" override="${2:-}"
    local temp bin scripts venvbin marker telegram
    temp="$(mktemp -d)"
    bin="$temp/bin"; scripts="$temp/repo/scripts"; venvbin="$temp/repo/engine/.venv/bin"
    marker="$temp/which-python"; telegram="$temp/telegram"
    mkdir -p "$bin" "$scripts" "$venvbin"

    cp "$ROOT/scripts/notify.sh" "$ROOT/scripts/notify.py" "$ROOT/scripts/notify.endpoint" "$scripts/"
    chmod +x "$scripts/notify.sh"

    cat > "$bin/curl" <<'EOF'
#!/bin/bash
echo "$*" >> "$TELEGRAM_CAPTURE"
EOF
    chmod +x "$bin/curl"

    # system python3 on $PATH
    cat > "$bin/python3" <<EOF
#!/bin/bash
echo "system" > "$marker"
exit 0
EOF
    chmod +x "$bin/python3"

    if [[ "$make_venv" == yes ]]; then
        cat > "$venvbin/python" <<EOF
#!/bin/bash
echo "venv" > "$marker"
exit 0
EOF
        chmod +x "$venvbin/python"
    fi

    if [[ -n "$override" ]]; then
        cat > "$temp/override-python" <<EOF
#!/bin/bash
echo "override" > "$marker"
exit 0
EOF
        chmod +x "$temp/override-python"
    fi

    local rc=0
    if [[ -n "$override" ]]; then
        TELEGRAM_CAPTURE="$telegram" PATH="$bin:/usr/bin:/bin" \
            RALPH_NOTIFY_PYTHON="$temp/override-python" \
            TELEGRAM_BOT_TOKEN=x TELEGRAM_CHAT_ID=y \
            /bin/bash "$scripts/notify.sh" --type t --subject s --severity CRITICAL \
            --source test --message "hello" >/dev/null 2>&1 || rc=$?
    else
        TELEGRAM_CAPTURE="$telegram" PATH="$bin:/usr/bin:/bin" \
            TELEGRAM_BOT_TOKEN=x TELEGRAM_CHAT_ID=y \
            /bin/bash "$scripts/notify.sh" --type t --subject s --severity CRITICAL \
            --source test --message "hello" >/dev/null 2>&1 || rc=$?
    fi

    CASE_INTERPRETER="$(cat "$marker" 2>/dev/null || echo none)"
    CASE_DELIVERED="no"; [[ -s "$telegram" ]] && CASE_DELIVERED="yes"
    CASE_RC="$rc"
    rm -rf "$temp"
}

echo "T1: engine/.venv present -> venv interpreter wins over system python3"
run_case yes
[[ "$CASE_INTERPRETER" == venv ]] && ok "venv interpreter used" \
    || bad "expected venv, got '$CASE_INTERPRETER' (psycopg2 would be missing -> silent empty ledger)"
[[ "$CASE_DELIVERED" == yes ]] && ok "delivery still happened" || bad "delivery lost"

echo "T2: no engine/.venv -> falls back to system python3"
run_case no
[[ "$CASE_INTERPRETER" == system ]] && ok "fell back to python3" \
    || bad "expected system, got '$CASE_INTERPRETER'"
[[ "$CASE_DELIVERED" == yes ]] && ok "delivery still happened" || bad "delivery lost"

echo "T3: RALPH_NOTIFY_PYTHON overrides the venv"
run_case yes override
[[ "$CASE_INTERPRETER" == override ]] && ok "override honored" \
    || bad "expected override, got '$CASE_INTERPRETER'"

echo "T4: audit-row interpreter failure never breaks delivery (fail-OPEN)"
# A venv python that exits non-zero must not change notify.sh's outcome.
temp="$(mktemp -d)"
mkdir -p "$temp/bin" "$temp/repo/scripts" "$temp/repo/engine/.venv/bin"
cp "$ROOT/scripts/notify.sh" "$ROOT/scripts/notify.py" "$ROOT/scripts/notify.endpoint" "$temp/repo/scripts/"
chmod +x "$temp/repo/scripts/notify.sh"
printf '#!/bin/bash\necho "$*" >> "$TELEGRAM_CAPTURE"\n' > "$temp/bin/curl"
printf '#!/bin/bash\nexit 9\n' > "$temp/repo/engine/.venv/bin/python"
chmod +x "$temp/bin/curl" "$temp/repo/engine/.venv/bin/python"
rc=0
TELEGRAM_CAPTURE="$temp/telegram" PATH="$temp/bin:/usr/bin:/bin" \
    TELEGRAM_BOT_TOKEN=x TELEGRAM_CHAT_ID=y \
    /bin/bash "$temp/repo/scripts/notify.sh" --type t --subject s --severity CRITICAL \
    --source test --message "hello" >/dev/null 2>&1 || rc=$?
[[ -s "$temp/telegram" ]] && ok "delivered despite failing audit interpreter" \
    || bad "a failing audit-row interpreter suppressed the delivery — fail-OPEN broken"
[[ "$rc" -eq 0 ]] && ok "exit 0 preserved" || bad "exit code changed to $rc"
rm -rf "$temp"

echo
if [[ "$FAILURES" -eq 0 ]]; then echo "ALL PASSED"; exit 0; fi
echo "$FAILURES FAILURE(S)"; exit 1
