#!/bin/bash
# run-ib-gateway.sh — idempotent (re)create of the ralph-live ib-gateway container (#2167).
#
# The ONE way the container is created. Before #2167 it was an ad-hoc
# `docker run --env-file ~/ib-gateway.env heshiming/ibga` with no script in the
# repo, the IB password and TOTP key visible in `docker inspect`, an unpinned
# image, ibga's beta-adjacent "latest" download channel, and an unauthenticated
# VNC server. This script pins all of it:
#
#   * image pinned by digest (lib.sh IBG_IMAGE)
#   * non-secret env from scripts/ib-gateway/ib-gateway.env (repo-tracked,
#     stable download channel, IB_READONLY=yes)
#   * refuses to run unless firewall.sh --check passes (v4 + v6)
#   * secrets from /etc/ralph/ib-gateway.secrets (root 0400), bind-mounted
#     read-only and loaded INSIDE the container by ibga-entrypoint.sh, so
#     `docker inspect ib-gateway` carries no secret value
#
# Host networking is kept (the executor, portbridge and NinjaTrader tunnel all
# assume 127.0.0.1:14001), which means ibga's listeners (14001, 9000, 5900,
# 5800) bind 0.0.0.0 — scripts/ib-gateway/firewall.sh must be in place.
#
# Usage:
#   run-ib-gateway.sh                     # preflight, stop+remove, recreate, verify
#   run-ib-gateway.sh --dry-run           # print the docker command; touch nothing
#   run-ib-gateway.sh --preflight         # validate env/secrets/volumes only
#   run-ib-gateway.sh --reapply-options   # also delete settings/skip_option_check2 so
#                                         # ibga re-applies IB_READONLY/IB_LOGOFF/port/API-log
#   run-ib-gateway.sh --allow-market-hours  # recreate even while CME Globex is open
#
# The entrypoint is run as `/bin/bash <mounted path>`, so its exec bit is
# irrelevant inside the container.
#
# Exit: 0 ok · 1 failure · 2 usage · 3 refused (market open)
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
# shellcheck source=scripts/ib-gateway/lib.sh
source "$SCRIPT_DIR/lib.sh"

DRY_RUN=0
PREFLIGHT_ONLY=0
REAPPLY_OPTIONS=0
ALLOW_MARKET_HOURS=0

usage() {
    sed -n '/^# Usage:/,/^# Exit:/p' "$0" | sed 's/^# \{0,1\}//' >&2
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --dry-run) DRY_RUN=1 ;;
        --preflight) PREFLIGHT_ONLY=1 ;;
        --reapply-options) REAPPLY_OPTIONS=1 ;;
        --allow-market-hours) ALLOW_MARKET_HOURS=1 ;;
        -h|--help) usage; exit 0 ;;
        *) usage; exit 2 ;;
    esac
    shift
done

DOCKER_CMD=(
    docker run -d
    --name "$IBG_CONTAINER"
    --restart unless-stopped
    --network host
    --env-file "$IBG_ENV_FILE"
    -v "$IBG_PROGRAM_DIR:/home/ibg"
    -v "$IBG_SETTINGS_DIR:/home/ibg_settings"
    -v "$IBG_SECRETS_FILE:$IBG_SECRETS_MOUNT:ro"
    -v "$IBG_ENTRYPOINT_HOST:$IBG_ENTRYPOINT_MOUNT:ro"
    --entrypoint /bin/bash
    "$IBG_IMAGE"
    "$IBG_ENTRYPOINT_MOUNT"
)

# The tracked env file must parse, must not carry a secret, and must pin the
# stable channel and read-only API. Purely local — safe in --dry-run.
check_env_file() {
    local keys key secret
    [[ -f "$IBG_ENV_FILE" ]] || ibg_die "env file missing: $IBG_ENV_FILE"
    keys="$(ibg_env_keys < "$IBG_ENV_FILE")" || ibg_die "env file $IBG_ENV_FILE has malformed lines (see above)"
    for secret in "${IBG_REQUIRED_SECRET_KEYS[@]}"; do
        while IFS= read -r key; do
            [[ "$key" == "$secret" ]] && ibg_die "env file $IBG_ENV_FILE contains secret key $secret — move it to $IBG_SECRETS_FILE"
        done <<< "$keys"
    done
    case "$(ibg_env_value IBG_DOWNLOAD_URL)" in
        https://download2.interactivebrokers.com/installers/ibgateway/stable-standalone/*) ;;
        *) ibg_die "IBG_DOWNLOAD_URL in $IBG_ENV_FILE is not the IB stable-standalone channel" ;;
    esac
    [[ "$(ibg_env_value IB_READONLY)" == "yes" ]] || ibg_die "IB_READONLY in $IBG_ENV_FILE must be 'yes' (no Ralph client places IBKR orders)"
}

# Root-owned, no group/other bits, every required key present and non-empty.
# Only key NAMES ever leave the sudo'd read.
check_secrets_file() {
    local stat_out owner mode present missing=() key
    stat_out="$("${IBG_SUDO[@]}" stat -c '%u %a' "$IBG_SECRETS_FILE" 2>/dev/null)" \
        || ibg_die "secrets file $IBG_SECRETS_FILE is missing or unreadable via sudo — create it (docs/IBKR_DATA_INTEGRATION.md § Secrets)"
    owner="${stat_out%% *}"
    mode="${stat_out##* }"
    [[ "$owner" == "0" ]] || ibg_die "$IBG_SECRETS_FILE must be owned by root (uid 0), found uid $owner"
    if (( (8#$mode & 8#077) != 0 )); then
        ibg_die "$IBG_SECRETS_FILE has mode $mode; must be 0400 (no group/other access)"
    fi
    present="$("${IBG_SUDO[@]}" cat -- "$IBG_SECRETS_FILE" | ibg_env_keys --nonempty)" \
        || ibg_die "$IBG_SECRETS_FILE has malformed lines (see above)"
    for key in "${IBG_REQUIRED_SECRET_KEYS[@]}"; do
        grep -qxF -- "$key" <<< "$present" || missing+=("$key")
    done
    [[ "${#missing[@]}" -eq 0 ]] || ibg_die "$IBG_SECRETS_FILE lacks required non-empty key(s): ${missing[*]}"
}

# Host networking publishes 14001/9000/5900/5800 on 0.0.0.0; never (re)create
# the container unless RALPH-IBG is in place for v4 AND v6. Runs before
# anything is stopped or removed.
check_firewall() {
    local out rc=0
    out="$(bash "$IBG_FIREWALL_SCRIPT" --check 2>&1)" || rc=$?
    if [[ "$rc" -ne 0 ]]; then
        printf '%s\n' "$out" >&2
        ibg_die "RALPH-IBG firewall is not in place (firewall.sh --check exit $rc) — install/start ralph-ib-gateway-firewall.service or run: sudo bash $IBG_FIREWALL_SCRIPT"
    fi
}

check_host() {
    check_firewall
    command -v docker > /dev/null 2>&1 || ibg_die "docker not found"
    docker info > /dev/null 2>&1 || ibg_die "docker daemon unreachable (is $(id -un) in the docker group?)"
    [[ -f "$IBG_ENTRYPOINT_SRC" ]] || ibg_die "entrypoint wrapper missing: $IBG_ENTRYPOINT_SRC"
    [[ -d "$IBG_BASE_DIR" ]] || ibg_die "base dir missing: $IBG_BASE_DIR"
    check_secrets_file
}

if [[ "$DRY_RUN" -eq 1 ]]; then
    check_env_file
    printf '# would remove existing container %s (docker stop -t 60 + docker rm), then:\n' "$IBG_CONTAINER"
    [[ "$REAPPLY_OPTIONS" -eq 1 ]] && printf '# would delete %s so ibga re-applies options\n' "$IBG_SKIP_OPTION_MARKER"
    printf '# would install %s -> %s (0755)\n' "$IBG_ENTRYPOINT_SRC" "$IBG_ENTRYPOINT_HOST"
    printf '%q ' "${DOCKER_CMD[@]}"
    printf '\n'
    exit 0
fi

check_env_file
check_host
if [[ "$PREFLIGHT_ONLY" -eq 1 ]]; then
    ibg_log "preflight OK: firewall, env file, secrets file ($IBG_SECRETS_FILE), docker, volumes"
    exit 0
fi

ibg_require_market_closed "$ALLOW_MARKET_HOURS"

mkdir -p "$IBG_PROGRAM_DIR" "$IBG_SETTINGS_DIR" 2> /dev/null \
    || "${IBG_SUDO[@]}" mkdir -p "$IBG_PROGRAM_DIR" "$IBG_SETTINGS_DIR"
install -m 0755 "$IBG_ENTRYPOINT_SRC" "$IBG_ENTRYPOINT_HOST"

if docker container inspect "$IBG_CONTAINER" > /dev/null 2>&1; then
    ibg_log "stopping existing $IBG_CONTAINER (60s grace) ..."
    docker stop -t 60 "$IBG_CONTAINER" > /dev/null
    docker rm "$IBG_CONTAINER" > /dev/null
fi

if [[ "$REAPPLY_OPTIONS" -eq 1 ]]; then
    "${IBG_SUDO[@]}" rm -f -- "$IBG_SKIP_OPTION_MARKER"
    ibg_log "removed $IBG_SKIP_OPTION_MARKER — ibga will re-apply env-driven options on this start"
fi

ibg_log "creating $IBG_CONTAINER from $IBG_IMAGE ..."
"${DOCKER_CMD[@]}" > /dev/null

# A config failure in the entrypoint exits 78 and the restart policy loops it;
# give it a few seconds and surface that instead of reporting success.
sleep 8
state="$(docker inspect -f '{{.State.Status}} {{.RestartCount}}' "$IBG_CONTAINER" 2>/dev/null || echo "missing 0")"
if docker logs "$IBG_CONTAINER" 2>&1 | grep -q 'ralph-entrypoint: FATAL'; then
    docker logs "$IBG_CONTAINER" 2>&1 | grep 'ralph-entrypoint: FATAL' | tail -3 >&2
    ibg_die "$IBG_CONTAINER entrypoint refused to start (state: $state)"
fi
[[ "$state" == running* ]] || ibg_die "$IBG_CONTAINER is not running after create (state: $state)"

# Prove the point of the exercise: no secret KEY in the container config.
leaked="$(docker inspect -f '{{range .Config.Env}}{{println .}}{{end}}' "$IBG_CONTAINER" \
    | cut -d= -f1 | grep -xE 'IB_USERNAME|IB_PASSWORD|TOTP_KEY|IBGA_VNC_PASSWORD' || true)"
[[ -z "$leaked" ]] || ibg_die "docker inspect $IBG_CONTAINER exposes secret key(s): $(tr '\n' ' ' <<< "$leaked")"

ibg_log "$IBG_CONTAINER running ($state); docker inspect carries no secret keys. Login + API take 1-3 min; check with: $SCRIPT_DIR/upgrade-ib-gateway.sh --status"
