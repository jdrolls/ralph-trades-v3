#!/bin/bash
# provision_buzz_alert_config.sh — install the host-level Buzz alert sink config (#1539).
#
# WHY THIS EXISTS
#
# scripts/buzz_alert.sh resolved its config from $HOME. ralph-live-heartbeat.service
# runs as User=root (it needs sudo to restart the system-level ralph-live, gotcha
# #8) and /root/.config/ralph/ does not exist on ralph-live, so the sink hit its
# absent-config no-op and silently dropped every alert the money-path watchdog
# fired — 235 in five days, 233 of them CRITICAL.
#
# The per-user config keeps working; this installs a $HOME-independent fallback at
# /etc/ralph/buzz-alerts.env so ANY unit on the box reaches the sink regardless of
# which account it runs as. It closes the class rather than the one unit.
#
# The private key is NOT copied. The generated config points at the existing
# per-user key by ABSOLUTE path: root reads it because root bypasses DAC, and the
# owning user reads it because it is their own 0600 file. One key, one owner, no
# new secret material on disk.
#
# USAGE
#   sudo bash scripts/provision_buzz_alert_config.sh            # apply
#   sudo bash scripts/provision_buzz_alert_config.sh --check    # verify only
#   bash scripts/provision_buzz_alert_config.sh --from <env> --etc-dir <dir>   # tests
set -euo pipefail

MODE=apply
SOURCE_ENV=""
ETC_DIR="${RALPH_BUZZ_ALERT_ETC:-/etc/ralph}"
LOG_DIR="${RALPH_BUZZ_ALERT_LOG_DIR:-/var/log/ralph}"

usage() {
    echo "Usage: $0 [--check] [--from <buzz-alerts.env>] [--etc-dir <dir>] [--log-dir <dir>]" >&2
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --check) MODE=check; shift ;;
        --from) SOURCE_ENV="${2:-}"; shift 2 ;;
        --etc-dir) ETC_DIR="${2:-}"; shift 2 ;;
        --log-dir) LOG_DIR="${2:-}"; shift 2 ;;
        --help|-h) usage; exit 0 ;;
        *) usage; exit 1 ;;
    esac
done

TARGET_ENV="$ETC_DIR/buzz-alerts.env"
FAILURES=0
note() { echo "  $*"; }
bad() { echo "  ✗ $*" >&2; FAILURES=$((FAILURES + 1)); }

# Locate the per-user config that is already known-good on this box. It stays the
# source of truth: the host-level file is derived from it, never invented, so a
# rotated relay/channel/key only has to be updated in one place and re-run here.
find_source_env() {
    local candidate
    for candidate in "$@"; do
        [[ -f "$candidate" ]] && { printf '%s' "$candidate"; return 0; }
    done
    return 1
}

if [[ -z "$SOURCE_ENV" ]]; then
    # Ordered by how the boxes are actually built: ralph-live's services run as
    # ubuntu, ralph-discovery's run as root. A plain glob loop, not a bash-4
    # array reader, because this has to stay runnable under bash 3.2 (macOS).
    home_candidates=()
    for candidate in /home/*/.config/ralph/buzz-alerts.env /root/.config/ralph/buzz-alerts.env; do
        home_candidates+=("$candidate")
    done
    SOURCE_ENV="$(find_source_env "${home_candidates[@]}" || true)"
fi

if [[ -z "$SOURCE_ENV" || ! -f "$SOURCE_ENV" ]]; then
    bad "no per-user buzz-alerts.env found to derive from (looked in /home/*/.config/ralph/ and /root/.config/ralph/); pass --from <path>"
    exit 1
fi

# The per-user file writes ALERT_KEY_FILE as $HOME/... — that indirection is the
# second half of the #1539 bug, because root expands $HOME to /root. Resolve it
# against the OWNING account's home so the emitted host-level path is absolute.
SOURCE_HOME="$(cd "$(dirname "$SOURCE_ENV")/../.." && pwd)"

# Read the RAW assignments instead of sourcing. Sourcing would expand the file's
# literal `$HOME` against the CURRENT process's home — under sudo that is /root,
# which is precisely the wrong answer and the reason #1539 existed. Reading the
# text lets us re-expand it against the owning account's home instead. It also
# keeps a config-file value from being executed as a command substitution.
raw_value() { sed -n "s/^$1=//p" "$SOURCE_ENV" | head -1; }
expand_home() {
    local value="$1"
    value="${value//\$\{HOME\}/$SOURCE_HOME}"
    printf '%s' "${value//\$HOME/$SOURCE_HOME}"
}

ALERT_RELAY_URL="$(raw_value ALERT_RELAY_URL)"
ALERT_CHANNEL="$(raw_value ALERT_CHANNEL)"
RESOLVED_KEY="$(expand_home "$(raw_value ALERT_KEY_FILE)")"

[[ -n "${ALERT_RELAY_URL:-}" ]] || bad "$SOURCE_ENV has no ALERT_RELAY_URL"
[[ -n "${ALERT_CHANNEL:-}" ]] || bad "$SOURCE_ENV has no ALERT_CHANNEL"
[[ -n "$RESOLVED_KEY" && -f "$RESOLVED_KEY" ]] || bad "key file unresolvable from $SOURCE_ENV (got '${RESOLVED_KEY:-}')"
[[ "$FAILURES" -eq 0 ]] || exit 1

# The buzz CLI has the same $HOME problem as the config. Record its absolute path
# in the host-level file so a root-run unit does not look in /root/.local/bin/.
RESOLVED_BUZZ=""
for candidate in "$SOURCE_HOME/.local/bin/buzz" /usr/local/bin/buzz /usr/bin/buzz /opt/buzz/bin/buzz; do
    [[ -x "$candidate" ]] && { RESOLVED_BUZZ="$candidate"; break; }
done

if [[ "$MODE" == check ]]; then
    note "source config: $SOURCE_ENV (home $SOURCE_HOME)"
    [[ -f "$TARGET_ENV" ]] || bad "$TARGET_ENV is absent — root-run units cannot reach the Buzz sink"
    if [[ -f "$TARGET_ENV" ]]; then
        grep -q "^ALERT_KEY_FILE=/" "$TARGET_ENV" || bad "$TARGET_ENV ALERT_KEY_FILE is not an absolute path"
        target_key="$(grep '^ALERT_KEY_FILE=' "$TARGET_ENV" | cut -d= -f2- || true)"
        [[ -n "$target_key" && -f "$target_key" ]] || bad "$TARGET_ENV points at a missing key file: ${target_key:-<unset>}"
        grep -q '\$HOME' "$TARGET_ENV" && bad "$TARGET_ENV still contains \$HOME — the whole point is that it must not"
        note "host-level config present: $TARGET_ENV"
    fi
    [[ -n "$RESOLVED_BUZZ" ]] || bad "no buzz binary found under $SOURCE_HOME/.local/bin or the standard prefixes"
    if [[ "$FAILURES" -eq 0 ]]; then
        echo "OK: host-level Buzz alert config is provisioned ($TARGET_ENV)"
        exit 0
    fi
    exit 1
fi

[[ -n "$RESOLVED_BUZZ" ]] || bad "no buzz binary found; install it before provisioning"
[[ "$FAILURES" -eq 0 ]] || exit 1

mkdir -p "$ETC_DIR"
chmod 755 "$ETC_DIR"
mkdir -p "$LOG_DIR"
# Group-writable so both root-run and user-run callers can append their sink
# diagnostics to the same file instead of scattering them across two $HOMEs.
chmod 1775 "$LOG_DIR" 2>/dev/null || true

tmp_env="$(mktemp "${TMPDIR:-/tmp}/buzz-alerts.env.XXXXXX")"
trap 'rm -f "$tmp_env"' EXIT
cat > "$tmp_env" <<EOF
# Host-level Buzz alert sink config — generated by scripts/provision_buzz_alert_config.sh (#1539).
# Derived from $SOURCE_ENV. Every path here is ABSOLUTE on purpose: this file is
# read by units running as root, whose home directory is /root and has no config
# of its own. A home-relative path here would silently resolve to the wrong
# account — that is the #1539 defect, and --check greps this file to enforce it.
# Contains no secret material; the private key stays at its 0600 per-user path.
ALERT_RELAY_URL=$ALERT_RELAY_URL
ALERT_CHANNEL=$ALERT_CHANNEL
ALERT_KEY_FILE=$RESOLVED_KEY
ALERT_BUZZ_BIN=$RESOLVED_BUZZ
ALERT_LOG_FILE=$LOG_DIR/buzz-alert.log
EOF

install -m 644 "$tmp_env" "$TARGET_ENV"
note "wrote $TARGET_ENV (key $RESOLVED_KEY, buzz $RESOLVED_BUZZ)"
echo "OK: host-level Buzz alert config provisioned"
