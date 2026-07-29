#!/bin/bash
# Stub harness: curl must receive the message as an argv value and Python
# logging remains optional even when its executable fails or is absent.
set -u

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
FAILURES=0
ok() { echo "  PASS: $1"; }
bad() { echo "  FAIL: $1"; FAILURES=$((FAILURES + 1)); }

run_case() {
    local python_mode="$1"
    local temp telegram bin script
    temp="$(mktemp -d)"
    telegram="$temp/telegram"
    bin="$temp/bin"
    script="$ROOT/scripts/notify.sh"
    mkdir -p "$bin"
    cat > "$bin/curl" <<'EOF'
#!/bin/bash
echo "$TELEGRAM_CAPTURE" > "${TELEGRAM_CAPTURE}.debug"
echo "$*" >> "$TELEGRAM_CAPTURE"
EOF
    chmod +x "$bin/curl"
    if [[ "$python_mode" == failing ]]; then
        cat > "$bin/python3" <<'EOF'
#!/bin/bash
exit 7
EOF
        chmod +x "$bin/python3"
    fi

    RC=0
    if [[ "$python_mode" == absent ]]; then
        cat > "$bin/dirname" <<'EOF'
#!/bin/bash
printf '%s\n' "${1%/*}"
EOF
        cat > "$bin/cat" <<'EOF'
#!/bin/bash
/bin/cat "$@"
EOF
        chmod +x "$bin/dirname" "$bin/cat"
        TELEGRAM_CAPTURE="$telegram" PATH="$bin" TELEGRAM_BOT_TOKEN=x TELEGRAM_CHAT_ID=y /bin/bash "$script" \
            --type stub --subject subject --severity CRITICAL --source test \
            --message 'stub message & <b>exact</b>' >/dev/null 2>&1 || RC=$?
    else
        TELEGRAM_CAPTURE="$telegram" PATH="$bin:$PATH" TELEGRAM_BOT_TOKEN=x TELEGRAM_CHAT_ID=y bash "$script" \
            --type stub --subject subject --severity CRITICAL --source test \
            --message 'stub message & <b>exact</b>' >/dev/null 2>&1 || RC=$?
    fi

    [[ "$RC" == 0 ]] && ok "$python_mode python does not change curl delivery exit" || bad "$python_mode rc=$RC"
    grep -Fq 'text=stub message & <b>exact</b>' "$telegram" \
        && ok "$python_mode curl argv contains exact message" \
        || bad "$python_mode curl argv omitted message"
    cat "${telegram}.debug" >&2 || true
    rm -rf "$temp"
}

run_case failing
run_case absent

if [[ "$FAILURES" == 0 ]]; then
    echo "ALL PASSED — notify.sh stub harness"
    exit 0
fi
exit 1
