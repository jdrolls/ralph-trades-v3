#!/bin/bash
# Stub harness: curl must receive the message as an argv value and Python
# logging remains optional even when its executable fails or is absent.
set -u

# Hermetic: keep the Buzz alert sink inert so running tests never publishes
# to the live #ralph-alerts channel. /dev/null is not a regular file, so the
# sink's config check fails and it exits 0 without touching the relay.
export RALPH_BUZZ_ALERT_ENV=/dev/null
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

# Issue #1342: #1310 moved delivery onto `--data-urlencode`, which percent-encodes the
# `%` in the literal `%0A` separator every legacy shell caller uses — Telegram then
# renders the characters "%0A" instead of a newline. The chokepoint expands it, and
# `%0A%0A` must collapse to a blank line, matching the pre-#1310 rendering.
legacy_line_separator_case() {
    local temp telegram bin captured
    temp="$(mktemp -d)"
    telegram="$temp/telegram"
    bin="$temp/bin"
    mkdir -p "$bin"
    cat > "$bin/curl" <<'EOF'
#!/bin/bash
for arg in "$@"; do [[ "$arg" == text=* ]] && printf '%s' "${arg#text=}" > "$TELEGRAM_CAPTURE"; done
EOF
    chmod +x "$bin/curl"
    TELEGRAM_CAPTURE="$telegram" PATH="$bin:$PATH" TELEGRAM_BOT_TOKEN=x TELEGRAM_CHAT_ID=y \
        bash "$ROOT/scripts/notify.sh" --type stub --subject subject --severity WARNING --source test \
        --message 'first%0Asecond%0A%0Afourth' >/dev/null 2>&1
    captured="$(cat "$telegram" 2>/dev/null)"
    if [[ "$captured" == "$(printf 'first\nsecond\n\nfourth')" ]]; then
        ok "legacy %0A separator becomes a real newline (and %0A%0A a blank line)"
    else
        bad "legacy %0A separator not expanded (captured=$(printf '%q' "$captured"))"
    fi
    rm -rf "$temp"
}
legacy_line_separator_case

if [[ "$FAILURES" == 0 ]]; then
    echo "ALL PASSED — notify.sh stub harness"
    exit 0
fi
exit 1
