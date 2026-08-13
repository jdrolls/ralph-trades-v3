#!/bin/sh
# Best-effort Buzz sink for Ralph's alert chokepoints. This intentionally uses
# only system shell utilities: cron and systemd do not have a project runtime.

SOURCE=""
SEVERITY=""
SUBJECT=""
ENVELOPE=""
HOME_DIR=${HOME:-}
# Host-level config root. Overridable so the hermetic suites can exercise the
# fallback without writing to a real /etc.
ETC_DIR=${RALPH_BUZZ_ALERT_ETC:-/etc/ralph}

# Config resolution must NOT depend on $HOME alone (issue #1539).
#
# ralph-live-heartbeat.service runs as User=root (it needs sudo to restart the
# system-level ralph-live, gotcha #8). Root's HOME is /root, and /root/.config
# does not exist on ralph-live — the config was provisioned only for `ubuntu`.
# So the sink hit the absent-config no-op below and dropped every alert that the
# money-path watchdog fired: 235 alerts reached Telegram and never reached Buzz
# in the 2026-08-05 → 2026-08-10 window, 233 of them CRITICAL.
#
# The per-user path stays FIRST so the two currently-working callers (ubuntu on
# ralph-live, root on ralph-discovery) are byte-for-byte unaffected; the
# host-level path is a fallback that closes the class for any unit running as a
# user without its own copy.
ENV_FILE=${RALPH_BUZZ_ALERT_ENV:-}
if [ -z "$ENV_FILE" ]; then
    for candidate in "$HOME_DIR/.config/ralph/buzz-alerts.env" "$ETC_DIR/buzz-alerts.env"; do
        if [ -f "$candidate" ]; then
            ENV_FILE=$candidate
            break
        fi
    done
    # Nothing found: keep the per-user path as the reported/checked location so
    # the absent-config diagnostics still name where an operator would provision.
    [ -n "$ENV_FILE" ] || ENV_FILE="$HOME_DIR/.config/ralph/buzz-alerts.env"
fi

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
        --envelope)
            [ "$#" -ge 2 ] || fail "--envelope requires a value"
            ENVELOPE=$2
            shift 2
            ;;
        *) fail "unknown argument" ;;
    esac
done

[ -n "$SOURCE" ] || fail "--source is required"

# Direct sink callers may supply a serialized envelope, so apply the same
# credential-key redaction before either message-composition path can render it.
if [ -n "$ENVELOPE" ]; then
    ENVELOPE=$(printf '%s' "$ENVELOPE" | sed -E \
        -e 's/("?(authorization|cookie|passwd|password|token|api[_-]?key|apikey|secret|bearer)"?[[:space:]]*:[[:space:]]*)"[^"]*"/\1"[redacted]"/gI') \
        || fail "could not scrub alert envelope"
fi

# A test run must never publish to the production channel (issue #1549).
#
# notify() shells out to this sink as a REAL subprocess, so any pytest test that
# reaches the chokepoint publishes a real message to #ralph-alerts on any box
# with a provisioned config. scripts/__tests__/conftest.py points
# RALPH_BUZZ_ALERT_ENV at /dev/null for exactly this reason — but a per-directory
# fixture only covers the directory it lives in. engine/tests/ never had one, so
# fixture-date alerts (CRITICAL · 2026-05-19, DIGEST · 2026-07-08, WARNING · -)
# from test_post_market_audit_signal_parity.py and test_eval_threshold_monitor.py
# reached the human-read channel 38 times in a single 96h window, while their
# alert_fires rows were correctly refused by the #1335 DB guard — which is the
# telegram=0/buzz>0 shape #1549 was filed on.
#
# The refusal lives HERE, at the single point every caller passes through,
# because the conftest fixture is the fix that does not close the class: the next
# test directory reopens it. pytest exports PYTEST_CURRENT_TEST for the duration
# of each test and subprocesses inherit it.
#
# Loud, not silent (#1539's lesson) — but on STDERR, not through log_failure.
# This is a test-time event, so it belongs to whoever ran the tests, not in
# ~/logs/ralph-buzz-alert.log: that file is where an operator looks for dropped
# alerts, and burying a real sink failure under one expected line per test would
# re-create #1539's blindness from the other end. Agents run pytest on
# ralph-discovery, so that log is a live operator surface there. stderr is safe
# here specifically because a pytest run is never a cron job (the reason
# everything else in this sink avoids stderr).
#
# RALPH_BUZZ_ALERT_ALLOW_PYTEST=1 is the escape hatch for a test that
# deliberately exercises the publish path against a stubbed relay client.
if [ -n "${PYTEST_CURRENT_TEST:-}" ] && [ "${RALPH_BUZZ_ALERT_ALLOW_PYTEST:-0}" != 1 ]; then
    printf 'buzz_alert: refusing to publish from a pytest run (source=%s)\n' "$SOURCE" >&2
    exit 0
fi

# A missing local configuration is the expected developer/test-machine state.
# Return before reading stdin so the absent optional sink is completely inert.
#
# That silence is correct for a dev machine and WRONG for a production host: it
# makes a provisioning gap indistinguishable from a deliberately inert sink,
# which is exactly how #1539 stayed invisible for five days. A caller that knows
# it runs in production sets RALPH_BUZZ_ALERT_REQUIRED=1 and the same gap
# becomes a logged failure instead of an exit 0.
if [ ! -f "$ENV_FILE" ]; then
    [ "${RALPH_BUZZ_ALERT_REQUIRED:-0}" = 1 ] \
        && fail "configuration required but absent (looked for \$HOME/.config/ralph/buzz-alerts.env then $ETC_DIR/buzz-alerts.env; HOME=$HOME_DIR)"
    exit 0
fi
# shellcheck disable=SC1090 -- this is the locally provisioned three-variable config.
. "$ENV_FILE" >/dev/null 2>&1 || fail "could not read configuration"

# The config's own log destination wins over the $HOME default once we have it,
# so a root-run unit's sink failures land where an operator actually reads them
# rather than in /root/logs/ (issue #1539). An explicit RALPH_BUZZ_ALERT_LOG
# still outranks it — that is the test seam.
if [ -z "${RALPH_BUZZ_ALERT_LOG:-}" ] && [ -n "${ALERT_LOG_FILE:-}" ]; then
    LOG_FILE=$ALERT_LOG_FILE
fi

# Past this point the operator has declared intent by provisioning a config, so
# every remaining gap is a provisioning defect and must be loud. Previously an
# absent or unreadable key file exited 0 in silence — a second instance of the
# same fail-open-and-fail-silent shape that lost #1539's alerts.
[ -n "${ALERT_KEY_FILE:-}" ] || fail "ALERT_KEY_FILE is missing from $ENV_FILE"
[ -f "$ALERT_KEY_FILE" ] || fail "key file $ALERT_KEY_FILE does not exist (config $ENV_FILE)"

KEY=$(cat "$ALERT_KEY_FILE" 2>/dev/null) || fail "could not read key file"
[ -n "$KEY" ] || fail "key file was empty"
[ -n "${ALERT_RELAY_URL:-}" ] || fail "ALERT_RELAY_URL is missing"
[ -n "${ALERT_CHANNEL:-}" ] || fail "ALERT_CHANNEL is missing"

# Binary resolution has the same $HOME trap as the config did: root on ralph-live
# would look in /root/.local/bin/ while buzz lives in /home/ubuntu/.local/bin/.
# Resolve from FIXED absolute candidates only — never a PATH lookup, for the same
# two reasons documented on TIMEOUT_BIN below (Homebrew layout, and this repo's
# harnesses installing stub binaries on PATH).
BUZZ_BIN=${RALPH_BUZZ_BIN:-}
if [ -z "$BUZZ_BIN" ]; then
    for candidate in "${ALERT_BUZZ_BIN:-}" "$HOME_DIR/.local/bin/buzz" \
                     /usr/local/bin/buzz /usr/bin/buzz /opt/buzz/bin/buzz; do
        if [ -n "$candidate" ] && [ -x "$candidate" ]; then
            BUZZ_BIN=$candidate
            break
        fi
    done
    [ -n "$BUZZ_BIN" ] || BUZZ_BIN="$HOME_DIR/.local/bin/buzz"
fi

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
    if [ -n "$ENVELOPE" ]; then
        printf '\n\n`RALPH_ALERT_ENVELOPE_V1 %s`\n' "$ENVELOPE"
    fi
} > "$message_file" 2>/dev/null || fail "could not compose message"

# Metadata is caller-provided too, so scrub the complete rendered message rather
# than trusting a subject or an unknown-source fallback to be credential-free.
scrub < "$message_file" > "$message_file.scrubbed" 2>/dev/null || fail "could not scrub message"
mv "$message_file.scrubbed" "$message_file" 2>/dev/null || fail "could not finalize scrubbed message"

# Keep the envelope intact inside Buzz's 3500-character budget. Truncate the
# human body before composition rather than slicing the machine-readable suffix.
# An oversized envelope is a caller defect: publishing half an identity is worse
# than failing this best-effort sink loudly.
message_chars=$(wc -m < "$message_file" | tr -d ' ')
if [ "$message_chars" -gt 3500 ] && [ -n "$ENVELOPE" ]; then
    clean_chars=$(wc -m < "$clean_file" | tr -d ' ')
    fixed_chars=$((message_chars - clean_chars))
    body_limit=$((3500 - fixed_chars))
    [ "$body_limit" -gt 100 ] || fail "alert envelope exceeds Buzz message budget"
    awk -v limit="$body_limit" -v marker='\n…[truncated]' '{ text = text (NR == 1 ? "" : "\n") $0 } END { if (length(text) > limit) printf "%s", substr(text, 1, limit - length(marker)) marker; else printf "%s", text }' \
        "$clean_file" > "$clean_file.truncated" 2>/dev/null || fail "could not truncate body"
    mv "$clean_file.truncated" "$clean_file" 2>/dev/null || fail "could not finalize truncated body"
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
        printf '\n\n`RALPH_ALERT_ENVELOPE_V1 %s`\n' "$ENVELOPE"
    } > "$message_file" 2>/dev/null || fail "could not recompose truncated message"
fi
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
