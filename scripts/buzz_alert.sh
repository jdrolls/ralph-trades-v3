#!/bin/sh
# Best-effort Buzz sink for Ralph's alert chokepoints. This intentionally uses
# only system shell utilities: cron and systemd do not have a project runtime.

SOURCE=""
SEVERITY=""
SUBJECT=""
HOME_DIR=${HOME:-}
BUZZ_BIN=${RALPH_BUZZ_BIN:-"$HOME_DIR/.local/bin/buzz"}
ENV_FILE=${RALPH_BUZZ_ALERT_ENV:-"$HOME_DIR/.config/ralph/buzz-alerts.env"}
LOG_FILE=${RALPH_BUZZ_ALERT_LOG:-"$HOME_DIR/logs/ralph-buzz-alert.log"}

log_failure() {
    # Sink errors must be observable without ever becoming cron mail. If Ralph's
    # normal log directory is unavailable (common during early boot), retain the
    # diagnostic in /tmp instead.
    log_dir=$(dirname "$LOG_FILE")
    if ! mkdir -p "$log_dir" >/dev/null 2>&1 || ! printf '%s\n' "$1" >> "$LOG_FILE" 2>/dev/null; then
        printf '%s\n' "$1" >> /tmp/ralph-buzz-alert.log 2>/dev/null || :
    fi
}

fail() {
    log_failure "buzz_alert: $1"
    exit 1
}

# Strip anything credential-shaped before it reaches a chat surface. Alert bodies
# are assembled from raw command output, so config/env dumps land here routinely.
#
# The `I` flag is load-bearing, not cosmetic: environment variables are
# conventionally UPPERCASE, so a case-SENSITIVE alternation silently passed
# `TELEGRAM_BOT_TOKEN=…` and `PGPASSWORD=…` straight through — the two most
# likely secrets in this repo's own output. Verified supported by both BSD sed
# (macOS) and GNU sed (the VPS boxes).
#
# The value side stays `.*` (to end of line) deliberately. Narrowing it to a
# single non-space token leaks `Authorization: Bearer <token>`, because `Bearer`
# would absorb the match and the credential after it would survive. Losing a
# diagnostic tail is the correct trade against leaking the secret.
#
# Reads stdin, writes stdout.
scrub() {
    sed -E \
        -e 's/(authorization|cookie|passwd|password|token|api[_-]?key|apikey|secret|bearer)[[:space:]]*[:=].*/\1=[redacted]/gI' \
        -e 's#://[^[:space:]@/:]+:[^[:space:]@/]+@#://[redacted]@#g' \
        -e 's/[[:xdigit:]]{64}/[redacted-hex]/g' \
        -e 's/bot[0-9]+:[A-Za-z0-9_-]+/[redacted-bot-token]/gI'
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --source)
            [ "$#" -ge 2 ] || fail "--source requires a value"
            SOURCE=$2
            shift 2
            ;;
        --severity)
            [ "$#" -ge 2 ] || fail "--severity requires a value"
            SEVERITY=$2
            shift 2
            ;;
        --subject)
            [ "$#" -ge 2 ] || fail "--subject requires a value"
            SUBJECT=$2
            shift 2
            ;;
        *) fail "unknown argument" ;;
    esac
done

[ -n "$SOURCE" ] || fail "--source is required"

# A missing local configuration is the expected developer/test-machine state.
# Return before reading stdin so the absent optional sink is completely inert.
[ -f "$ENV_FILE" ] || exit 0
# shellcheck disable=SC1090 -- this is the locally provisioned three-variable config.
. "$ENV_FILE" >/dev/null 2>&1 || fail "could not read configuration"
[ -n "${ALERT_KEY_FILE:-}" ] && [ -f "$ALERT_KEY_FILE" ] || exit 0

KEY=$(cat "$ALERT_KEY_FILE" 2>/dev/null) || fail "could not read key file"
[ -n "$KEY" ] || fail "key file was empty"
[ -n "${ALERT_RELAY_URL:-}" ] || fail "ALERT_RELAY_URL is missing"
[ -n "${ALERT_CHANNEL:-}" ] || fail "ALERT_CHANNEL is missing"

case "$SOURCE" in
    live-executor) LABEL="🔴 live executor" ;;
    risk) LABEL="🛡️ risk manager" ;;
    audit|post-market) LABEL="📊 post-market audit" ;;
    forward-test) LABEL="🧪 forward test" ;;
    watchdog) LABEL="🐕 watchdog" ;;
    parity) LABEL="🔁 deploy parity" ;;
    engine) LABEL="⚙️ engine" ;;
    payout) LABEL="💰 payout" ;;
    test) LABEL="🧪 self-test" ;;
    *)
        LABEL="⚙️ $SOURCE"
        # Keep arbitrary caller input out of the log line; the source label is a
        # closed set specifically so callers cannot impersonate trusted systems.
        log_failure "buzz_alert: unknown source label"
        ;;
esac

work_dir=$(mktemp -d "${TMPDIR:-/tmp}/ralph-buzz-alert.XXXXXX" 2>/dev/null) || fail "could not create temporary directory"
raw_file="$work_dir/raw"
clean_file="$work_dir/clean"
message_file="$work_dir/message"
cleanup() { rm -rf "$work_dir" >/dev/null 2>&1 || :; }
trap cleanup 0 HUP INT TERM

# Read the body only from stdin. Files avoid shell command-substitution stripping
# meaningful trailing newlines from command output alerts.
cat > "$raw_file" 2>/dev/null || fail "could not read stdin"

scrub < "$raw_file" > "$clean_file" 2>/dev/null || fail "could not scrub alert body"

{
    printf '**%s** · %s\n\n' "$LABEL" "$(hostname 2>/dev/null || printf unknown-host)"
    if [ -n "$SEVERITY" ] && [ -n "$SUBJECT" ]; then
        printf '**%s** · %s\n' "$SEVERITY" "$SUBJECT"
    elif [ -n "$SEVERITY" ]; then
        printf '**%s**\n' "$SEVERITY"
    elif [ -n "$SUBJECT" ]; then
        printf '%s\n' "$SUBJECT"
    fi
    cat "$clean_file"
} > "$message_file" 2>/dev/null || fail "could not compose message"

# Metadata is caller-provided too, so scrub the complete rendered message rather
# than trusting a subject or an unknown-source fallback to be credential-free.
scrub < "$message_file" > "$message_file.scrubbed" 2>/dev/null || fail "could not scrub message"
mv "$message_file.scrubbed" "$message_file" 2>/dev/null || fail "could not finalize scrubbed message"

# Keep the marker inside Buzz's 3500-character budget. awk's character-aware
# length/substr respects the current locale, unlike byte-oriented head -c.
awk -v limit=3500 -v marker='\n…[truncated]' '{ text = text (NR == 1 ? "" : "\n") $0 } END { if (length(text) > limit) printf "%s", substr(text, 1, limit - length(marker)) marker; else printf "%s", text }' \
    "$message_file" > "$message_file.truncated" 2>/dev/null || fail "could not truncate message"
mv "$message_file.truncated" "$message_file" 2>/dev/null || fail "could not finalize message"

[ -x "$BUZZ_BIN" ] || fail "buzz binary unavailable"

# Resolve `timeout` from FIXED absolute paths — deliberately NOT via PATH lookup.
#
# Two distinct bugs this avoids, both found in review:
#
#  1. Writing `PATH=/usr/local/bin:/usr/bin:/bin timeout ...` inline resolves the
#     binary against that MINIMAL path. GNU coreutils ships timeout in /usr/bin on
#     Linux (inside it) but Homebrew installs it to /opt/homebrew/bin on macOS
#     (outside it), so the publish died with exit 127 on every Mac — and the Mac
#     is what fires the deploy-parity alerts.
#
#  2. Resolving via the caller's PATH picks up TEST STUBS. Several Ralph harnesses
#     (e.g. weekend_winner_refresh.test.sh) install a fake `timeout` on PATH and
#     assert it was never invoked; a PATH-resolved timeout here silently fails
#     those unrelated suites, and in production would run whatever `timeout`
#     happened to be first on PATH.
#
# A missing timeout degrades to an untimed publish, never to a lost alert: the
# buzz CLI has its own network deadline, and dropping a money-path alert is worse
# than a rare long-running send.
TIMEOUT_BIN=""
for candidate in /usr/bin/timeout /bin/timeout /usr/local/bin/timeout \
                 /opt/homebrew/bin/timeout /opt/homebrew/bin/gtimeout \
                 /usr/local/bin/gtimeout; do
    if [ -x "$candidate" ]; then
        TIMEOUT_BIN=$candidate
        break
    fi
done

RC=0
if [ -n "$TIMEOUT_BIN" ]; then
    PATH=/usr/local/bin:/usr/bin:/bin \
        BUZZ_RELAY_URL="$ALERT_RELAY_URL" \
        BUZZ_PRIVATE_KEY="$KEY" \
        "$TIMEOUT_BIN" 20s "$BUZZ_BIN" messages send --channel "$ALERT_CHANNEL" --content - \
        < "$message_file" >/dev/null 2>&1 || RC=$?
else
    log_failure "buzz_alert: timeout unavailable — publishing without a deadline"
    PATH=/usr/local/bin:/usr/bin:/bin \
        BUZZ_RELAY_URL="$ALERT_RELAY_URL" \
        BUZZ_PRIVATE_KEY="$KEY" \
        "$BUZZ_BIN" messages send --channel "$ALERT_CHANNEL" --content - \
        < "$message_file" >/dev/null 2>&1 || RC=$?
fi
[ "$RC" -eq 0 ] || fail "publish failed (exit $RC)"
exit 0
