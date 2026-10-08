#!/bin/bash
# Stub harness: curl must receive the message as an argv value and Python
# logging remains optional even when its executable fails or is absent.
set -u

# Issue #2104: notify.sh defaults to RALPH_TELEGRAM_MODE=off (no Telegram send);
# this harness asserts on Telegram sends, so it runs in `all` mode.
export RALPH_TELEGRAM_MODE=all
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

# Issue #2104: RALPH_TELEGRAM_MODE gates the curl. Unset/empty/garbage = off;
# critical sends only CRITICAL; all sends everything. A suppressed alert must
# still produce the audit row (delivered=false, action=drop, reason) and exit 0.
# $1 = mode ("<unset>" to unset), $2 = severity, $3 = expect "send" | "drop".
telegram_mode_case() {
    local mode="$1" severity="$2" expect="$3"
    local temp bin rc=0 label expected_mode
    label="mode='$mode' severity=$severity"
    temp="$(mktemp -d)"
    bin="$temp/bin"
    mkdir -p "$bin"
    cat > "$bin/curl" <<'EOF'
#!/bin/bash
echo "$*" >> "$TELEGRAM_CAPTURE"
EOF
    # Audit-writer stub: records the notify.py --log-only argv; the envelope
    # builder call (alert_envelope.py) prints nothing, so notify.sh takes its
    # payload branch.
    cat > "$bin/notify-py" <<'EOF'
#!/bin/bash
cat >/dev/null
[[ "$1" == *notify.py ]] && echo "$*" >> "$AUDIT_CAPTURE"
exit 0
EOF
    chmod +x "$bin/curl" "$bin/notify-py"
    if [[ "$mode" == "<unset>" ]]; then
        ( unset RALPH_TELEGRAM_MODE
          TELEGRAM_CAPTURE="$temp/telegram" AUDIT_CAPTURE="$temp/audit" PATH="$bin:$PATH" \
          RALPH_NOTIFY_PYTHON="$bin/notify-py" TELEGRAM_BOT_TOKEN=x TELEGRAM_CHAT_ID=y \
          bash "$ROOT/scripts/notify.sh" --type stub --subject subject --severity "$severity" \
              --source test --message m >/dev/null 2>&1 ) || rc=$?
    else
        TELEGRAM_CAPTURE="$temp/telegram" AUDIT_CAPTURE="$temp/audit" PATH="$bin:$PATH" \
        RALPH_NOTIFY_PYTHON="$bin/notify-py" TELEGRAM_BOT_TOKEN=x TELEGRAM_CHAT_ID=y \
        RALPH_TELEGRAM_MODE="$mode" \
        bash "$ROOT/scripts/notify.sh" --type stub --subject subject --severity "$severity" \
            --source test --message m >/dev/null 2>&1 || rc=$?
    fi
    [[ "$rc" == 0 ]] && ok "$label exits 0" || bad "$label rc=$rc"
    if [[ "$expect" == send ]]; then
        [[ -s "$temp/telegram" ]] && ok "$label sends" || bad "$label did not call curl"
        grep -q -- '--delivered true --delivery-action immediate' "$temp/audit" 2>/dev/null \
            && ok "$label audits delivered immediate" \
            || bad "$label audit row wrong: $(cat "$temp/audit" 2>/dev/null)"
    else
        [[ ! -e "$temp/telegram" ]] && ok "$label does not call curl" || bad "$label called curl"
        case "$mode" in *[Cc][Rr][Ii][Tt][Ii][Cc][Aa][Ll]*) expected_mode=critical ;; *) expected_mode=off ;; esac
        grep -q -- "--delivered false --delivery-action drop .*--telegram-suppressed mode=$expected_mode" "$temp/audit" 2>/dev/null \
            && ok "$label audits delivered=false drop mode=$expected_mode" \
            || bad "$label audit row wrong: $(cat "$temp/audit" 2>/dev/null)"
    fi
    rm -r -f -- "$temp"
}
telegram_mode_case "<unset>" CRITICAL drop
telegram_mode_case "" CRITICAL drop
telegram_mode_case "loud-please" CRITICAL drop
telegram_mode_case " critical " CRITICAL send
telegram_mode_case critical WARNING drop
telegram_mode_case ALL WARNING send
telegram_mode_case all INFO send

if [[ "$FAILURES" == 0 ]]; then
    echo "ALL PASSED — notify.sh stub harness"
    exit 0
fi
exit 1
