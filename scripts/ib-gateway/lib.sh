#!/bin/bash
# lib.sh — shared constants and helpers for the ralph-live IB Gateway scripts (#2167).
#
# Sourced by run-ib-gateway.sh, upgrade-ib-gateway.sh, firewall.sh and
# ib-gateway-guard.sh. Holds the ONE copy of every value two of them need: the
# pinned ibga image, the volume layout, the secrets path, and the build floor.
#
# The gateway is heshiming/ibga on host networking (docs/IBKR_DATA_INTEGRATION.md
# § IB Gateway (ibga) deployment). ibga installs IB Gateway into the program
# volume ONCE and never re-installs on a version change (gotcha #129), so the
# installed build is a host fact we have to read, not something the image
# tag implies.

# Every variable here is consumed by the scripts that source this file.
# shellcheck disable=SC2034
IBG_LIB_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

IBG_CONTAINER="${IBG_CONTAINER:-ib-gateway}"
# Pinned by digest: `heshiming/ibga` (no tag) is what the container ran before
# #2167 and resolves to whatever was last pulled. This is that same image.
IBG_IMAGE="${IBG_IMAGE:-heshiming/ibga@sha256:82bba0d8befb40720b4e70be604ca57cc234cc4930ddbaf5cc45ed6f41e586c9}"

IBG_BASE_DIR="${IBG_BASE_DIR:-/home/ubuntu/ib-gateway}"
IBG_PROGRAM_DIR="$IBG_BASE_DIR/program"
IBG_SETTINGS_DIR="$IBG_BASE_DIR/settings"
# Host copy of the entrypoint wrapper. Copied (not bind-mounted from the
# checkout) so a `git pull` never changes what the running gateway does until
# run-ib-gateway.sh is re-run on purpose.
IBG_ENTRYPOINT_HOST="$IBG_BASE_DIR/ralph-entrypoint.sh"
IBG_ENTRYPOINT_SRC="$IBG_LIB_DIR/ibga-entrypoint.sh"
IBG_ENV_FILE="${IBG_ENV_FILE:-$IBG_LIB_DIR/ib-gateway.env}"
IBG_FIREWALL_SCRIPT="${IBG_FIREWALL_SCRIPT:-$IBG_LIB_DIR/firewall.sh}"

# Secrets live outside the repo, root-owned 0400, docker env-file format.
IBG_SECRETS_FILE="${IBG_SECRETS_FILE:-/etc/ralph/ib-gateway.secrets}"
IBG_SECRETS_MOUNT="/run/secrets/ib-gateway.env"
IBG_ENTRYPOINT_MOUNT="/opt/ralph/entrypoint.sh"
# Every key the secrets file must carry with a non-empty value. IB_USERNAME is
# here rather than in the tracked env file: it is half of the login.
IBG_REQUIRED_SECRET_KEYS=(IB_USERNAME IB_PASSWORD TOTP_KEY IBGA_VNC_PASSWORD)

# ibga's option check (socket port, Read-Only API, logoff time, API log) runs
# only while this marker is ABSENT; it writes the marker after the first pass.
# Removing it makes the next start re-apply the env-driven options.
IBG_SKIP_OPTION_MARKER="$IBG_SETTINGS_DIR/skip_option_check2"

# socat (inside ibga) -> gateway API. The executor reaches it through
# ralph-ibkr-portbridge.service (127.0.0.1:4001 -> 127.0.0.1:14001).
IBG_API_HOST="${IBG_API_HOST:-127.0.0.1}"
IBG_API_PORT="${IBG_API_PORT:-14001}"

# IB desupports Build 10.48 on 2026-12-15; 10.50 is the minimum after that.
IBG_MIN_BUILD="${IBG_MIN_BUILD:-10.50}"
IBG_DESUPPORT_DATE="${IBG_DESUPPORT_DATE:-2026-12-15}"
IBG_STABLE_VERSION_URL="${IBG_STABLE_VERSION_URL:-https://download2.interactivebrokers.com/installers/ibgateway/stable-standalone/version.json}"

# Root-only operations (reading the secrets file, copying uid-2000 volumes,
# iptables) escalate with non-interactive sudo when not already root.
if [[ "${EUID:-$(id -u)}" -eq 0 ]]; then
    IBG_SUDO=()
else
    IBG_SUDO=(sudo -n)
fi

ibg_log() { printf '[%s] %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*" >&2; }
ibg_die() { printf '[%s] ERROR: %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*" >&2; exit "${2:-1}"; }

# Print the KEYS of a docker env-file read on stdin, one per line, using the
# same rules as ibga-entrypoint.sh: blank and `#` lines are skipped, a line
# needs `=`, the key must be a shell identifier, and a key may appear only
# once (the entrypoint refuses duplicates, so the host preflight must too, or a
# recreate would pass preflight and then crash-loop). Values are never printed.
# With --nonempty, only keys whose value is non-empty are printed.
# Returns 1 (after printing what it could) on any malformed line.
ibg_env_keys() {
    local nonempty=0 line key value lineno=0 bad=0
    local -A seen=()
    [[ "${1:-}" == "--nonempty" ]] && nonempty=1
    while IFS= read -r line || [[ -n "$line" ]]; do
        lineno=$((lineno + 1))
        line="${line%$'\r'}"
        line="${line#"${line%%[![:space:]]*}"}"
        [[ -z "$line" || "$line" == \#* ]] && continue
        if [[ "$line" != *=* ]]; then
            printf 'line %d: no "=" — not a KEY=value line\n' "$lineno" >&2
            bad=1
            continue
        fi
        key="${line%%=*}"
        value="${line#*=}"
        if [[ ! "$key" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]]; then
            printf 'line %d: invalid key name\n' "$lineno" >&2
            bad=1
            continue
        fi
        if [[ -n "${seen[$key]:-}" ]]; then
            printf 'line %d: duplicate key %s\n' "$lineno" "$key" >&2
            bad=1
            continue
        fi
        seen[$key]=1
        if [[ "$nonempty" -eq 1 && -z "$value" ]]; then
            continue
        fi
        printf '%s\n' "$key"
    done
    return "$bad"
}

# Value of one NON-SECRET key from the tracked env file (last wins).
ibg_env_value() {
    local want="$1" line key value=""
    while IFS= read -r line || [[ -n "$line" ]]; do
        line="${line%$'\r'}"
        line="${line#"${line%%[![:space:]]*}"}"
        [[ -z "$line" || "$line" == \#* || "$line" != *=* ]] && continue
        key="${line%%=*}"
        [[ "$key" == "$want" ]] && value="${line#*=}"
    done < "$IBG_ENV_FILE"
    printf '%s\n' "$value"
}

# Installed IB Gateway build (e.g. 10.48.1c) from the program volume, or empty.
# Primary source: install4j's i4jparams.conf `buildInfo` variable ("Build
# 10.48.1c Jun 25, 2026 ..."). Fallback: the jts4launch-NNNN.jar name, which
# carries major+minor only (10.48).
ibg_installed_build() {
    local program_dir="${1:-$IBG_PROGRAM_DIR}" params jar build=""
    params="$program_dir/Jts/ibgateway/.install4j/i4jparams.conf"
    if [[ -r "$params" ]]; then
        build="$(grep -oE 'name="buildInfo" value="Build [0-9]+\.[0-9]+[.0-9a-z]*' "$params" 2>/dev/null \
            | head -1 | sed -E 's/.*Build //')"
    fi
    if [[ -z "$build" ]]; then
        jar="$(find "$program_dir/Jts/ibgateway/jars" -maxdepth 1 -name 'jts4launch-*.jar' 2>/dev/null | head -1)"
        if [[ "$jar" =~ jts4launch-([0-9]+)([0-9]{2})\.jar$ ]]; then
            build="${BASH_REMATCH[1]}.${BASH_REMATCH[2]}"
        fi
    fi
    printf '%s\n' "$build"
}

# major*1000+minor for "10.48.1c" / "10.48" (-> 10048); empty on a bad string.
ibg_build_ordinal() {
    if [[ "${1:-}" =~ ^([0-9]+)\.([0-9]+) ]]; then
        printf '%d\n' $((10#${BASH_REMATCH[1]} * 1000 + 10#${BASH_REMATCH[2]}))
    fi
}

# 0 when build >= floor (major.minor), 1 when below, 2 when either is unparseable.
ibg_build_meets_floor() {
    local have want
    have="$(ibg_build_ordinal "${1:-}")"
    want="$(ibg_build_ordinal "${2:-$IBG_MIN_BUILD}")"
    [[ -n "$have" && -n "$want" ]] || return 2
    [[ "$have" -ge "$want" ]] && return 0
    return 1
}

# Whole days from today (UTC) until the desupport date; negative once past.
ibg_days_to_desupport() {
    local now target
    now="$(date -u +%s)"
    target="$(date -u -d "$IBG_DESUPPORT_DATE" +%s 2>/dev/null)" || { echo "?"; return 0; }
    echo $(((target - now) / 86400))
}

# CME Globex open? Same envelope ralph-live-heartbeat.sh uses (America/Chicago):
# Sun from 17:00, Mon-Thu all day except 16:00-17:00, Fri until 16:00, Sat closed.
# A broken clock reads as OPEN here — the safe answer for a gate that refuses
# to take the market-data source down mid-session.
ibg_cme_open() {
    local dow hhmm n
    dow="$(TZ=America/Chicago date +%u 2>/dev/null)" || return 0
    hhmm="$(TZ=America/Chicago date +%H%M 2>/dev/null)" || return 0
    [[ "$dow" =~ ^[1-7]$ && "$hhmm" =~ ^[0-9]{4}$ ]] || return 0
    n=$((10#$hhmm))
    case "$dow" in
        6) return 1 ;;
        7) [[ "$n" -ge 1700 ]] && return 0; return 1 ;;
        5) [[ "$n" -lt 1600 ]] && return 0; return 1 ;;
        *) [[ "$n" -ge 1600 && "$n" -lt 1700 ]] && return 1; return 0 ;;
    esac
}

# Refuse to bounce the gateway while CME is open unless explicitly allowed:
# the live executor's only market-data feed goes dark for the whole restart.
ibg_require_market_closed() {
    local allow="$1"
    if ibg_cme_open; then
        if [[ "$allow" -eq 1 ]]; then
            ibg_log "WARNING: CME Globex is OPEN — proceeding because --allow-market-hours was given; the executor's IBKR feed will drop for the restart"
            return 0
        fi
        ibg_die "CME Globex is OPEN ($(TZ=America/Chicago date '+%a %H:%M CT')). Restarting ib-gateway blinds the live executor; rerun in the weekend gap or the 16:00-17:00 CT break, or pass --allow-market-hours." 3
    fi
}

# IB API handshake against host:port. Prints the server version and returns 0
# only when the gateway answered the v100+ handshake — which it does only once
# it is logged in and its API socket is up (socat alone accepts and drops).
# Sends no startApi and no clientId, so it cannot collide with a real client.
ibg_api_handshake() {
    local host="${1:-$IBG_API_HOST}" port="${2:-$IBG_API_PORT}" timeout="${3:-10}"
    python3 -I - "$host" "$port" "$timeout" <<'PY'
import socket, struct, sys
host, port, timeout = sys.argv[1], int(sys.argv[2]), float(sys.argv[3])
try:
    with socket.create_connection((host, port), timeout=timeout) as s:
        s.settimeout(timeout)
        v = b"v100..187"
        s.sendall(b"API\0" + struct.pack(">I", len(v)) + v)
        def read(n):
            buf = b""
            while len(buf) < n:
                chunk = s.recv(n - len(buf))
                if not chunk:
                    raise ConnectionError("connection closed during handshake")
                buf += chunk
            return buf
        (size,) = struct.unpack(">I", read(4))
        if size <= 0 or size > 4096:
            raise ValueError(f"implausible handshake frame size {size}")
        fields = read(size).split(b"\0")
        server_version = int(fields[0])
except Exception as exc:  # noqa: BLE001 — any failure is "not up"
    print(f"handshake failed: {exc}", file=sys.stderr)
    sys.exit(1)
print(server_version)
PY
}
