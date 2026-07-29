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
PARSE_MODE="HTML"
DISABLE_PREVIEW=""
TIMEOUT=15
SILENT_ON_MISSING_CREDS=0
MESSAGE_SOURCE=""

usage() {
    echo "Usage: $0 --type T --subject S --severity SEV --source SRC (--message TEXT | --message-file FILE | --message-stdin) [--parse-mode HTML|MarkdownV2|none] [--disable-preview] [--timeout N] [--payload JSON] [--silent-on-missing-creds]" >&2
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
            case "${2:-}" in HTML|MarkdownV2) PARSE_MODE="$2" ;; none) PARSE_MODE="" ;; *) usage; exit 1 ;; esac
            shift 2 ;;
        --disable-preview) DISABLE_PREVIEW=1; shift ;;
        --timeout)
            [[ "${2:-}" =~ ^[0-9]+$ ]] || { usage; exit 1; }
            TIMEOUT="$2"; shift 2 ;;
        --payload) PAYLOAD="${2:-}"; shift 2 ;;
        --silent-on-missing-creds) SILENT_ON_MISSING_CREDS=1; shift ;;
        --help|-h) usage; exit 0 ;;
        *) usage; exit 1 ;;
    esac
done

if [[ -z "$TYPE" || -z "$SUBJECT" || -z "$SEVERITY" || -z "$SOURCE" || -z "$MESSAGE_SOURCE" ]]; then
    usage
    exit 1
fi

log_delivery() {
    local delivered="$1"
    if command -v python3 >/dev/null 2>&1; then
        printf '%s' "$MESSAGE" | python3 "$SCRIPT_DIR/notify.py" --log-only --message-stdin \
          --type "$TYPE" --subject "$SUBJECT" --severity "$SEVERITY" --source "$SOURCE" \
          --delivered "$delivered" --delivery-action immediate \
          ${PAYLOAD:+--payload "$PAYLOAD"} >/dev/null 2>&1 || true
    fi
}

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

http_code=$(curl -s -o /dev/null -w '%{http_code}' --max-time "$TIMEOUT" -X POST \
    "${TG_BASE}/bot${TELEGRAM_BOT_TOKEN}/sendMessage" \
    -d chat_id="$TELEGRAM_CHAT_ID" \
    ${PARSE_MODE:+-d parse_mode="$PARSE_MODE"} \
    ${DISABLE_PREVIEW:+-d disable_web_page_preview=true} \
    --data-urlencode "text=${MESSAGE}" 2>/dev/null) || http_code=""

if [[ -z "$http_code" || "$http_code" == 2* ]]; then
    DELIVERED=true
else
    DELIVERED=false
fi
log_delivery "$DELIVERED"
[[ "$DELIVERED" == true ]]
