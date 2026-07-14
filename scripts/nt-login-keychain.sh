#!/bin/zsh
set -euo pipefail

# NinjaTrader desktop login credential stored in the macOS login Keychain.
# The password is never printed. `copy` puts it on the clipboard temporarily;
# always run `clear` immediately after pasting it into Windows App.
readonly ACCOUNT="jdrolls2"
readonly SERVICE="ralph-ninjatrader-login"

usage() {
    echo "Usage: $0 {status|copy|clear}" >&2
    exit 2
}

case "${1:-}" in
    status)
        if /usr/bin/security find-generic-password \
            -a "$ACCOUNT" -s "$SERVICE" >/dev/null 2>&1; then
            echo "NinjaTrader Keychain credential is available."
        else
            echo "NinjaTrader Keychain credential is missing." >&2
            exit 1
        fi
        ;;
    copy)
        /usr/bin/security find-generic-password -w \
            -a "$ACCOUNT" -s "$SERVICE" | /usr/bin/pbcopy
        echo "NinjaTrader password copied. Paste it, then run: $0 clear"
        ;;
    clear)
        /usr/bin/pbcopy </dev/null
        echo "Clipboard cleared."
        ;;
    *)
        usage
        ;;
esac
