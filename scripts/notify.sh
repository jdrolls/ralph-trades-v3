#!/bin/bash
# Shell Telegram chokepoint. Delivery stays inline so legacy curl stub harnesses
# can observe the exact message argument without requiring Python.
set -u

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
TYPE=""
SUBJECT=""
SEVERITY=""
SOURCE=""
MESSAGE=""
PAYLOAD=""
ENVELOPE=""
# Triage classification stored on the alert_fires row (issue #1781). Default is
# 'actionable' so every existing caller keeps its current R1/R2 semantics.
OUTCOME="actionable"
PARSE_MODE="HTML"
DISABLE_PREVIEW=""
TIMEOUT=15
SILENT_ON_MISSING_CREDS=0
PRINT_HTTP_CODE=0
MESSAGE_SOURCE=""
# Overridable so a caller that already parameterises its curl binary (e.g. a stub
# harness seam) keeps that seam after migrating onto the chokepoint.
CURL_BIN="${RALPH_NOTIFY_CURL:-curl}"

usage() {
    echo "Usage: $0 --type T --subject S --severity SEV --source SRC (--message TEXT | --message-file FILE | --message-stdin) [--outcome actionable|lifecycle_start|lifecycle_progress|lifecycle_success|lifecycle_resolved|expected_suppressed|benign_close_lag] [--parse-mode HTML|Markdown|MarkdownV2|none] [--disable-preview] [--timeout N] [--payload JSON] [--silent-on-missing-creds] [--print-http-code]" >&2
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --type) TYPE="${2:-}"; shift 2 ;;
        --subject) SUBJECT="${2:-}"; shift 2 ;;
        --severity) SEVERITY="${2:-}"; shift 2 ;;
        --source) SOURCE="${2:-}"; shift 2 ;;
        --message)
            [[ -z "$MESSAGE_SOURCE" ]] || { usage; exit 1; }
            MESSAGE="${2:-}"; MESSAGE_SOURCE="message"; shift 2 ;;
        --message-file)
            [[ -z "$MESSAGE_SOURCE" ]] || { usage; exit 1; }
            [[ -n "${2:-}" && -r "$2" ]] || { echo "notify.sh: unreadable message file" >&2; exit 1; }
            MESSAGE="$(cat "$2")"; MESSAGE_SOURCE="file"; shift 2 ;;
        --message-stdin)
            [[ -z "$MESSAGE_SOURCE" ]] || { usage; exit 1; }
            MESSAGE="$(cat)"; MESSAGE_SOURCE="stdin"; shift ;;
        --parse-mode)
            # `Markdown` is Telegram's legacy mode and is NOT interchangeable with
            # MarkdownV2 (different escaping rules) — callers that used it keep it.
            case "${2:-}" in HTML|Markdown|MarkdownV2) PARSE_MODE="$2" ;; none) PARSE_MODE="" ;; *) usage; exit 1 ;; esac
            shift 2 ;;
        --disable-preview) DISABLE_PREVIEW=1; shift ;;
        --timeout)
            [[ "${2:-}" =~ ^[0-9]+$ ]] || { usage; exit 1; }
            TIMEOUT="$2"; shift 2 ;;
        --payload) PAYLOAD="${2:-}"; shift 2 ;;
        --outcome)
            # Fail loud BEFORE delivery: a typo'd outcome would otherwise send
            # the alert but lose its R1/R2 classification in the audit row.
            case "${2:-}" in
                actionable|lifecycle_start|lifecycle_progress|lifecycle_success|lifecycle_resolved|expected_suppressed|benign_close_lag) OUTCOME="$2" ;;
                *) usage; exit 1 ;;
            esac
            shift 2 ;;
        --silent-on-missing-creds) SILENT_ON_MISSING_CREDS=1; shift ;;
        --print-http-code) PRINT_HTTP_CODE=1; shift ;;
        --help|-h) usage; exit 0 ;;
        *) usage; exit 1 ;;
    esac
done

if [[ -z "$TYPE" || -z "$SUBJECT" || -z "$SEVERITY" || -z "$SOURCE" || -z "$MESSAGE_SOURCE" ]]; then
    usage
    exit 1
fi

# Restore the pre-#1310 line-separator semantics (found while shipping #1342).
#
# Every legacy shell caller separates lines with the literal `%0A`, which worked
# because they passed it to `curl -d text=...` UNENCODED and Telegram decoded it.
# #1310 switched delivery to `--data-urlencode`, which correctly encodes the `%`
# itself — `%0A` goes out as `%250A` and Telegram renders the three characters
# "%0A" instead of a newline. Expanding the sequence once here at the chokepoint
# repairs all 8 shell callers (73 occurrences) without touching any of them, and
# `%0A%0A` collapses to a blank line as before. New code should just embed a real
# newline; this exists for the callers written against the old contract.
MESSAGE="${MESSAGE//%0A/$'\n'}"

# Resolve the interpreter used for both envelope construction and the alert_fires
# audit row. The writer imports psycopg2, which lives in the engine virtualenv on
# the VPS boxes; developer machines and stub harnesses fall back to python3.
resolve_notify_python() {
    if [[ -n "${RALPH_NOTIFY_PYTHON:-}" ]]; then
        printf '%s' "$RALPH_NOTIFY_PYTHON"
        return 0
    fi
    local venv_python="$SCRIPT_DIR/../engine/.venv/bin/python"
    if [[ -x "$venv_python" ]]; then
        printf '%s' "$venv_python"
        return 0
    fi
    command -v python3 >/dev/null 2>&1 || return 1
    printf '%s' python3
}

# Build one canonical envelope before delivery. Shell callers historically
# passed arbitrary payload JSON, so it is preserved under `details`; the canonical
# metadata stays outside caller control. The serialized object is handed to the
# alert_fires writer so every row carries one correlation ID.
if envelope_python="$(resolve_notify_python)"; then
    if [[ -n "$PAYLOAD" ]]; then
        ENVELOPE="$("$envelope_python" "$SCRIPT_DIR/alert_envelope.py" \
            --type "$TYPE" --subject "$SUBJECT" --severity "$SEVERITY" --source "$SOURCE" \
            --details "$PAYLOAD" 2>/dev/null)" || ENVELOPE=""
    else
        ENVELOPE="$("$envelope_python" "$SCRIPT_DIR/alert_envelope.py" \
            --type "$TYPE" --subject "$SUBJECT" --severity "$SEVERITY" --source "$SOURCE" \
            2>/dev/null)" || ENVELOPE=""
    fi
    # #1781: the validated outcome rides inside the envelope so the persisted
    # payload carries the same classification as the alert_fires row. The builder
    # script does not take --outcome yet, so this is a best-effort post-stamp;
    # on any failure keep the un-stamped envelope — never empty it.
    if [[ -n "$ENVELOPE" ]]; then
        STAMPED="$(printf '%s' "$ENVELOPE" | "$envelope_python" -c 'import json, sys; envelope = json.load(sys.stdin); envelope["outcome"] = sys.argv[1]; json.dump(envelope, sys.stdout)' "$OUTCOME" 2>/dev/null)" \
            && [[ -n "$STAMPED" ]] && ENVELOPE="$STAMPED" || true
    fi
fi
# Delivery remains fail-open on developer machines and legacy stub harnesses where
# Python is absent or deliberately fails. Production boxes have the engine venv;
# an empty envelope there is surfaced by the alert_fires writer diagnostic below.

# #1370 invariant: an audit-write failure must never suppress a delivery, and
# must never be invisible either. Preserve delivery fail-open while surfacing
# the audit writer's stderr and its non-zero result.
#
# Optional args (defaulted so `set -u` never aborts a legacy one-arg call, gotcha
# #105): $2 = delivery action (default `immediate`), $3 = Telegram-suppression
# reason stamped into the audit payload (default empty = not suppressed).
log_delivery() {
    local delivered="$1"
    local action="${2:-immediate}"
    local suppressed="${3:-}"
    local py rc=0
    if py="$(resolve_notify_python)"; then
        if [[ -n "$ENVELOPE" ]]; then
            printf '%s' "$MESSAGE" | "$py" "$SCRIPT_DIR/notify.py" --log-only --message-stdin \
              --type "$TYPE" --subject "$SUBJECT" --severity "$SEVERITY" --source "$SOURCE" \
              --delivered "$delivered" --delivery-action "$action" \
              --outcome "$OUTCOME" \
              ${suppressed:+--telegram-suppressed "$suppressed"} \
              --envelope "$ENVELOPE" >/dev/null || rc=$?
        else
            printf '%s' "$MESSAGE" | "$py" "$SCRIPT_DIR/notify.py" --log-only --message-stdin \
              --type "$TYPE" --subject "$SUBJECT" --severity "$SEVERITY" --source "$SOURCE" \
              --delivered "$delivered" --delivery-action "$action" \
              --outcome "$OUTCOME" \
              ${suppressed:+--telegram-suppressed "$suppressed"} \
              ${PAYLOAD:+--payload "$PAYLOAD"} >/dev/null || rc=$?
        fi
        if [[ "$rc" -ne 0 ]]; then
            echo "notify.sh: alert_fires audit row NOT written (notify.py --log-only exit $rc) — Telegram delivery unaffected" >&2
        fi
    fi
    return 0
}

# Telegram delivery switch (issue #2104). RALPH_TELEGRAM_MODE = off | critical |
# all; unset, empty, or unrecognized means `off`. Case-insensitive and trimmed.
# Same contract as notify.py's telegram_mode() and the live executor/risk sends.
# A switch-suppressed alert is still audited (delivered=false, action=drop, the
# reason in the payload) and is SUCCESS for the caller: exit 0, no stdout, so
# cron wrappers do not start failing because the owner muted the phone.
# Pure bash on purpose (bash 3.2-safe, no tr/awk): stub harnesses run this with
# a minimal PATH, and a missing external tool must not silently flip the mode.
trim_ws() {
    local v="$1"
    v="${v#"${v%%[![:space:]]*}"}"
    v="${v%"${v##*[![:space:]]}"}"
    printf '%s' "$v"
}
telegram_mode() {
    case "$(trim_ws "${RALPH_TELEGRAM_MODE:-}")" in
        [Aa][Ll][Ll]) printf '%s' all ;;
        [Cc][Rr][Ii][Tt][Ii][Cc][Aa][Ll]) printf '%s' critical ;;
        *) printf '%s' off ;;
    esac
}
TG_MODE="$(telegram_mode)"
TG_ALLOWED=0
case "$TG_MODE" in
    all) TG_ALLOWED=1 ;;
    critical)
        case "$(trim_ws "$SEVERITY")" in
            [Cc][Rr][Ii][Tt][Ii][Cc][Aa][Ll]) TG_ALLOWED=1 ;;
        esac
        ;;
esac
if [[ "$TG_ALLOWED" != 1 ]]; then
    log_delivery false drop "mode=$TG_MODE"
    exit 0
fi

if [[ ! -s "$SCRIPT_DIR/notify.endpoint" ]]; then
    echo "notify.sh: missing or empty notify.endpoint" >&2
    log_delivery false
    exit 1
fi
TG_BASE="$(cat "$SCRIPT_DIR/notify.endpoint")"
if [[ -z "$TG_BASE" ]]; then
    echo "notify.sh: missing or empty notify.endpoint" >&2
    log_delivery false
    exit 1
fi

if [[ -z "${TELEGRAM_BOT_TOKEN:-}" || -z "${TELEGRAM_CHAT_ID:-}" ]]; then
    echo "notify.sh: Telegram credentials missing" >&2
    log_delivery false
    [[ "$SILENT_ON_MISSING_CREDS" == 1 ]] && exit 0
    exit 1
fi

CURL_RC=0
http_code=$("$CURL_BIN" -s -o /dev/null -w '%{http_code}' --max-time "$TIMEOUT" -X POST \
    "${TG_BASE}/bot${TELEGRAM_BOT_TOKEN}/sendMessage" \
    -d chat_id="$TELEGRAM_CHAT_ID" \
    ${PARSE_MODE:+-d parse_mode="$PARSE_MODE"} \
    ${DISABLE_PREVIEW:+-d disable_web_page_preview=true} \
    --data-urlencode "text=${MESSAGE}" 2>/dev/null) || CURL_RC=$?
[[ "$CURL_RC" -ne 0 ]] && http_code="000"

# An EMPTY code means curl produced no output but exited 0 — the shape every stub
# harness in this repo produces. Treat it as delivered; treating it as a failure
# would regress ~15 existing harnesses that assert on the captured argv only.
if [[ -z "$http_code" || "$http_code" == 2* ]]; then
    DELIVERED=true
else
    DELIVERED=false
fi
log_delivery "$DELIVERED"

# Callers with status-aware logging (e.g. distinct lines for 401/429/000) opt in
# here so migrating onto the chokepoint does not flatten their diagnostics.
[[ "$PRINT_HTTP_CODE" == 1 ]] && printf '%s' "$http_code"

[[ "$DELIVERED" == true ]] && exit 0
# Propagate curl's OWN exit status on a transport failure (28 timeout, 6 DNS, ...).
# Pre-#1310 callers captured that number straight off curl and log it by value; a
# flat 1 silently rewrites their diagnostics. An HTTP-level rejection — where curl
# itself succeeded — stays 1, matching the old `curl -s` (no -f) exit-0 behavior.
[[ "$CURL_RC" -ne 0 ]] && exit "$CURL_RC"
exit 1
