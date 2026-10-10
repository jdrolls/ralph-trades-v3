#!/bin/bash
# ib-gateway-guard.sh — IB Gateway build-floor + exposure guard for ralph-live (#2167).
#
# Hourly (ralph-ib-gateway-guard.timer, plus 5 min after boot). Read-only.
# Pages WARNING through scripts/notify.sh (never a fresh api.telegram.org curl;
# gotchas #104-105: INFO/DIGEST batch and never send) when:
#
#   build      installed IB Gateway build is below the 10.50 floor that IB
#              enforces from 2026-12-15 (ibga never upgrades it on its own,
#              gotcha #129) — remedy: scripts/ib-gateway/upgrade-ib-gateway.sh
#   firewall   firewall.sh --check fails: API/VNC ports reachable from outside
#              lo/tailscale0 — remedy: sudo scripts/ib-gateway/firewall.sh
#   config     the container exposes a secret key in `docker inspect`, runs an
#              image other than the pinned digest, or lacks IB_READONLY=yes —
#              remedy: scripts/ib-gateway/run-ib-gateway.sh
#   unknown    any of the above could not be evaluated (never a silent pass)
#
# Each finding pages at most once per UTC day; a condition that clears drops its
# dedup key so a recurrence pages again the same day. The daily stamp is
# written ONLY for a page notify.sh actually delivered: a page suppressed by
# RALPH_TELEGRAM_MODE (gotcha #125 — notify.sh exits 0 and prints nothing) or
# blocked by missing credentials leaves no stamp, so the next hourly run tries
# again once delivery is enabled. The guard's own exit code reflects the
# condition regardless of delivery. Values are never printed — only key names.
#
# This is a new timer rather than a hook in live-trading-check.sh because that
# script is not scheduled on ralph-live (no crontab, no timer — verified for
# #2167), and ralph-live-heartbeat.sh is a 2-minute CRITICAL executor watchdog.
#
# Exit: 0 clean · 1 findings · 2 could not evaluate something
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_DIR="$(cd "$SCRIPT_DIR/../.." && pwd)"
# shellcheck source=scripts/ib-gateway/lib.sh
source "$SCRIPT_DIR/lib.sh"

ENV_FILE="${IBG_GUARD_ENV_FILE:-$REPO_DIR/engine/.env}"
NOTIFY="${IBG_GUARD_NOTIFY:-$REPO_DIR/scripts/notify.sh}"
STATE_DIR="${IBG_GUARD_STATE_DIR:-$HOME/.local/state/ralph/ib-gateway-guard}"
FIREWALL="${IBG_GUARD_FIREWALL:-$IBG_FIREWALL_SCRIPT}"
LOCK_FILE="${IBG_GUARD_LOCK:-/tmp/ralph-ib-gateway-guard.lock}"
TODAY="$(date -u +%F)"

TELEGRAM_BOT_TOKEN=""
TELEGRAM_CHAT_ID=""
# The unit environment wins (that is where gotcha #125 says to set it); the
# engine .env is the fallback, read the same way as the credentials.
TELEGRAM_MODE="${RALPH_TELEGRAM_MODE:-}"
if [[ -f "$ENV_FILE" ]]; then
    TELEGRAM_BOT_TOKEN=$(grep '^TELEGRAM_BOT_TOKEN=' "$ENV_FILE" | cut -d= -f2- || true)
    TELEGRAM_CHAT_ID=$(grep '^TELEGRAM_CHAT_ID=' "$ENV_FILE" | cut -d= -f2- || true)
    if [[ -z "$TELEGRAM_MODE" ]]; then
        TELEGRAM_MODE=$(grep '^RALPH_TELEGRAM_MODE=' "$ENV_FILE" | tail -1 | cut -d= -f2- || true)
    fi
fi

html_escape() { printf '%s' "$1" | sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g'; }

# Gotcha #105: defaults on the helper so no call site aborts under set -u.
# Returns 0 ONLY on a confirmed delivery. notify.sh signals delivery with
# --print-http-code (a 2xx on stdout); a RALPH_TELEGRAM_MODE suppression exits 0
# with EMPTY stdout, and missing credentials exit non-zero (no
# --silent-on-missing-creds here on purpose). Both are "not delivered".
send_page() {
    local key="$1" msg="${2:-}" rc=0 code
    code="$(RALPH_TELEGRAM_MODE="$TELEGRAM_MODE" \
        TELEGRAM_BOT_TOKEN="$TELEGRAM_BOT_TOKEN" TELEGRAM_CHAT_ID="$TELEGRAM_CHAT_ID" \
        "$NOTIFY" --type "ib_gateway_guard_${key}" --subject ib_gateway --severity WARNING \
        --source scripts/ib-gateway/ib-gateway-guard.sh --message "$msg" \
        --parse-mode HTML --timeout 15 --print-http-code 2>/dev/null)" || rc=$?
    if [[ "$rc" -eq 0 && "$code" =~ ^2[0-9][0-9]$ ]]; then
        return 0
    fi
    if [[ "$rc" -eq 0 ]]; then
        echo "  ($key NOT delivered: suppressed by RALPH_TELEGRAM_MODE='${TELEGRAM_MODE}' or no HTTP status — audited by notify.sh; will retry next run)" >&2
    else
        echo "  ($key NOT delivered: notify.sh exit $rc, http '${code}' — will retry next run)" >&2
    fi
    return 1
}

# Page once per condition per UTC day; record only DELIVERED pages.
page_once() {
    local key="$1" msg="$2" stamp
    mkdir -p "$STATE_DIR" 2>/dev/null || true
    stamp="$STATE_DIR/$key"
    if [[ -f "$stamp" && "$(cat "$stamp" 2>/dev/null)" == "$TODAY" ]]; then
        echo "  ($key already paged today)"
        return 0
    fi
    if send_page "$key" "$msg"; then
        printf '%s\n' "$TODAY" > "$stamp" 2>/dev/null || true
    fi
    return 0
}
clear_key() { rm -f "$STATE_DIR/$1" 2>/dev/null || true; }

exec 9>"$LOCK_FILE"
if ! flock -n 9; then
    echo "another ib-gateway-guard run holds $LOCK_FILE — nothing evaluated" >&2
    exit 2
fi

HOST="$(hostname)"
RC=0
note_finding() { [[ "$RC" -lt 1 ]] && RC=1; return 0; }
note_unknown() { RC=2; return 0; }

# ── build floor ──────────────────────────────────────────────────────────────
BUILD="$(ibg_installed_build "$IBG_PROGRAM_DIR")"
DAYS="$(ibg_days_to_desupport)"
floor_rc=0
ibg_build_meets_floor "$BUILD" "$IBG_MIN_BUILD" || floor_rc=$?
case "$floor_rc" in
    0)
        echo "✓ build ${BUILD} >= ${IBG_MIN_BUILD}"
        clear_key build; clear_key build_unknown ;;
    1)
        echo "✗ build ${BUILD} < ${IBG_MIN_BUILD} (${DAYS} days to ${IBG_DESUPPORT_DATE})"
        note_finding
        clear_key build_unknown
        page_once build "⚠️ <b>IB Gateway build below floor (#2167)</b>
Installed <b>${BUILD}</b> on ${HOST}; IB requires ≥ ${IBG_MIN_BUILD} from <b>${IBG_DESUPPORT_DATE}</b> (${DAYS} days). ibga never upgrades an installed gateway on its own.
Fix (market closed): <code>scripts/ib-gateway/upgrade-ib-gateway.sh</code>" ;;
    *)
        echo "? installed build could not be read under $IBG_PROGRAM_DIR"
        note_unknown
        page_once build_unknown "⚠️ <b>IB Gateway build UNKNOWN (#2167)</b>
Could not read the installed build under <code>$(html_escape "$IBG_PROGRAM_DIR")</code> on ${HOST}. The ${IBG_MIN_BUILD} floor (${IBG_DESUPPORT_DATE}) is UNVERIFIED, not proven met." ;;
esac

# ── firewall ─────────────────────────────────────────────────────────────────
FW_OUT="$(bash "$FIREWALL" --check 2>&1)"
fw_rc=$?
case "$fw_rc" in
    0)
        echo "✓ firewall in place"
        clear_key firewall; clear_key firewall_unknown ;;
    1)
        echo "✗ firewall not in place:"; printf '%s\n' "$FW_OUT" | sed 's/^/    /'
        note_finding
        page_once firewall "⚠️ <b>IB Gateway ports EXPOSED (#2167)</b>
The RALPH-IBG firewall is not in place on ${HOST}: API (14001/9000) and VNC (5900/5800) may be reachable from the internet.
<pre>$(html_escape "$FW_OUT")</pre>
Fix: <code>sudo bash scripts/ib-gateway/firewall.sh</code> and check <code>systemctl status ralph-ib-gateway-firewall</code>" ;;
    *)
        echo "? firewall check could not run:"; printf '%s\n' "$FW_OUT" | sed 's/^/    /'
        note_unknown
        page_once firewall_unknown "⚠️ <b>IB Gateway firewall UNKNOWN (#2167)</b>
<code>firewall.sh --check</code> could not run on ${HOST} (exit ${fw_rc}) — port exposure is UNVERIFIED.
<pre>$(html_escape "$FW_OUT")</pre>" ;;
esac

# ── container config ─────────────────────────────────────────────────────────
problems=()
if ! INSPECT="$(docker inspect -f '{{.Config.Image}}{{println}}{{range .Config.Env}}{{println .}}{{end}}' "$IBG_CONTAINER" 2>&1)"; then
    echo "? docker inspect $IBG_CONTAINER failed"
    note_unknown
    page_once config_unknown "⚠️ <b>IB Gateway container UNKNOWN (#2167)</b>
<code>docker inspect ${IBG_CONTAINER}</code> failed on ${HOST}:
<pre>$(html_escape "$(head -c 400 <<< "$INSPECT")")</pre>"
else
    clear_key config_unknown
    image="$(head -1 <<< "$INSPECT")"
    env_lines="$(tail -n +2 <<< "$INSPECT")"
    [[ "$image" == "$IBG_IMAGE" ]] || problems+=("image is '$image', not the pinned digest")
    leaked="$(cut -d= -f1 <<< "$env_lines" | grep -xE "$(IFS='|'; echo "${IBG_REQUIRED_SECRET_KEYS[*]}")" | tr '\n' ' ' || true)"
    [[ -z "$leaked" ]] || problems+=("docker inspect exposes secret key(s): ${leaked% }")
    grep -qxE 'IB_READONLY=(y|yes|true)' <<< "$env_lines" || problems+=("IB_READONLY=yes not set (API is read-write)")
    if [[ "${#problems[@]}" -eq 0 ]]; then
        echo "✓ container config: pinned image, no secret keys in inspect, read-only API"
        clear_key config
    else
        echo "✗ container config:"; printf '    %s\n' "${problems[@]}"
        note_finding
        page_once config "⚠️ <b>IB Gateway container config drift (#2167)</b>
On ${HOST}:
<pre>$(html_escape "$(printf '%s\n' "${problems[@]}")")</pre>
Fix (market closed): <code>scripts/ib-gateway/run-ib-gateway.sh --reapply-options</code>"
    fi
fi

exit "$RC"
