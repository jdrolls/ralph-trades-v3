#!/bin/bash
# upgrade-ib-gateway.sh — upgrade / roll back / report the installed IB Gateway build (#2167).
#
# ibga installs IB Gateway into the program volume only when
# program/Jts/ibgateway/ibgateway is ABSENT and never re-installs on a version
# change (gotcha #129). So an upgrade is: back up the program volume, remove
# Jts/ + the cached installer, and recreate the container so ibga installs
# fresh. IB desupports Build 10.48 on 2026-12-15 (minimum 10.50).
#
# Sibling scripts are always invoked as `bash <path>`, so a lost exec bit
# (checkout mode, copy) cannot break the upgrade halfway through.
#
# Order is chosen so every failure before the stop leaves the running gateway
# untouched:
#   1. preflight (env, secrets, docker) + market-closed gate + disk check
#   2. read the stable channel's version.json; refuse if it is below the floor
#   3. download the stable installer on the HOST with verified TLS (ibga's own
#      download uses `curl -k`) — the old gateway is still serving
#   4. stop the container; `cp -a` the program dir to
#      program.bak-<build>-<UTCts> (sudo, ownership preserved)
#   5. remove Jts/ + ibgateway.sh, drop the new installer in place, remove
#      settings/skip_option_check2 so ibga re-applies options on the fresh
#      install, recreate via run-ib-gateway.sh
#   6. wait (bounded, default 900s) until the installed build is readable AND
#      the IB API handshake on 127.0.0.1:14001 succeeds; verify build >= floor
# A timeout does NOT auto-roll back (an IBKR login outage would fail the old
# build too); it prints the exact --rollback command instead.
#
# Usage:
#   upgrade-ib-gateway.sh [--allow-market-hours] [--timeout SEC] [--force]
#   upgrade-ib-gateway.sh --rollback <backup-dir> [--allow-market-hours] [--timeout SEC]
#   upgrade-ib-gateway.sh --status [--offline]
#
#   --force    upgrade even when the installed build already equals the stable one
#   --offline  (--status) skip the stable-channel lookup
#
# Exit (--status): 0 build >= floor · 1 below floor · 2 build unknown
# Exit (other):    0 ok · 1 failure · 2 usage · 3 refused (market open)
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
# shellcheck source=scripts/ib-gateway/lib.sh
source "$SCRIPT_DIR/lib.sh"

MODE=upgrade
ROLLBACK_DIR=""
ALLOW_MARKET_HOURS=0
TIMEOUT_SEC=900
FORCE=0
OFFLINE=0
# Script-global, NOT function-local: the EXIT trap runs after do_upgrade has
# returned, when a `local` would be unbound under `set -u`.
TMP_INSTALLER=""
trap 'if [[ -n "$TMP_INSTALLER" ]]; then rm -f -- "$TMP_INSTALLER"; fi' EXIT

usage() { sed -n '/^# Usage:/,/^# Exit (other)/p' "$0" | sed 's/^# \{0,1\}//' >&2; }

while [[ $# -gt 0 ]]; do
    case "$1" in
        --status) MODE=status ;;
        --rollback)
            MODE=rollback
            ROLLBACK_DIR="${2:-}"
            [[ -n "$ROLLBACK_DIR" ]] || { usage; exit 2; }
            shift ;;
        --allow-market-hours) ALLOW_MARKET_HOURS=1 ;;
        --timeout)
            [[ "${2:-}" =~ ^[0-9]+$ ]] || { usage; exit 2; }
            TIMEOUT_SEC="$2"
            shift ;;
        --force) FORCE=1 ;;
        --offline) OFFLINE=1 ;;
        -h|--help) usage; exit 0 ;;
        *) usage; exit 2 ;;
    esac
    shift
done

# Stable-channel build from IB's version.json (JSONP: ibgatewaystable_callback({...})).
stable_build() {
    local body
    body="$(curl -fsS --proto '=https' --tlsv1.2 --max-time 20 "$IBG_STABLE_VERSION_URL")" || return 1
    grep -oE '"buildVersion" *: *"[0-9]+\.[0-9]+[.0-9a-z]*"' <<< "$body" | head -1 | grep -oE '[0-9]+\.[0-9]+[.0-9a-z]*'
}

do_status() {
    local build stable="" rc days
    build="$(ibg_installed_build "$IBG_PROGRAM_DIR")"
    days="$(ibg_days_to_desupport)"
    if [[ "$OFFLINE" -eq 0 ]]; then
        stable="$(stable_build 2>/dev/null || true)"
    fi
    rc=0
    ibg_build_meets_floor "$build" "$IBG_MIN_BUILD" || rc=$?
    case "$rc" in
        0) verdict="OK" ;;
        1) verdict="BELOW_FLOOR" ;;
        *) verdict="UNKNOWN"; rc=2 ;;
    esac
    printf 'installed_build=%s\nminimum_build=%s\nstable_build=%s\ndesupport_date=%s\ndays_to_desupport=%s\nverdict=%s\n' \
        "${build:-unknown}" "$IBG_MIN_BUILD" "${stable:-unchecked}" "$IBG_DESUPPORT_DATE" "$days" "$verdict"
    return "$rc"
}

# Poll until the installed build is readable and the API handshake succeeds.
wait_for_gateway() {
    local deadline build server log_build
    deadline=$(( $(date +%s) + TIMEOUT_SEC ))
    while [[ "$(date +%s)" -lt "$deadline" ]]; do
        build="$(ibg_installed_build "$IBG_PROGRAM_DIR")"
        if [[ -n "$build" ]] && server="$(ibg_api_handshake "$IBG_API_HOST" "$IBG_API_PORT" 10 2>/dev/null)"; then
            log_build="$(docker logs "$IBG_CONTAINER" 2>&1 | grep -oE 'Build [0-9]+\.[0-9]+[.0-9a-z]*' | tail -1 || true)"
            # shellcheck disable=SC2016  # the single quotes are literal
            ibg_log "gateway up: installed build $build, API server version $server${log_build:+, log shows '$log_build'}"
            printf '%s\n' "$build"
            return 0
        fi
        sleep 15
    done
    ibg_log "gateway did not come up within ${TIMEOUT_SEC}s (installed build: ${build:-none}); last log lines:"
    docker logs --tail 15 "$IBG_CONTAINER" 2>&1 | sed 's/^/    /' >&2 || true
    return 1
}

stop_container() {
    if docker container inspect "$IBG_CONTAINER" > /dev/null 2>&1; then
        ibg_log "stopping $IBG_CONTAINER (60s grace) ..."
        docker stop -t 60 "$IBG_CONTAINER" > /dev/null
    fi
}

check_disk() {
    local need_kb avail_kb
    need_kb="$("${IBG_SUDO[@]}" du -sk "$IBG_PROGRAM_DIR" | awk '{print $1}')"
    avail_kb="$(df -Pk "$IBG_BASE_DIR" | awk 'NR==2 {print $4}')"
    # backup copy + new installer + fresh install, with headroom
    [[ "$avail_kb" -gt $((need_kb * 3)) ]] \
        || ibg_die "not enough disk under $IBG_BASE_DIR: ${avail_kb}KB free, need > $((need_kb * 3))KB"
}

do_upgrade() {
    local current stable owner ts backup new_build
    bash "$SCRIPT_DIR/run-ib-gateway.sh" --preflight
    ibg_require_market_closed "$ALLOW_MARKET_HOURS"
    check_disk

    current="$(ibg_installed_build "$IBG_PROGRAM_DIR")"
    stable="$(stable_build)" || ibg_die "could not read the stable channel version from $IBG_STABLE_VERSION_URL"
    [[ -n "$stable" ]] || ibg_die "stable channel version.json had no buildVersion"
    ibg_log "installed build: ${current:-none} · stable channel: $stable · floor: $IBG_MIN_BUILD"
    ibg_build_meets_floor "$stable" "$IBG_MIN_BUILD" \
        || ibg_die "stable channel build $stable is below the $IBG_MIN_BUILD floor — refusing"
    if [[ "$current" == "$stable" && "$FORCE" -eq 0 ]]; then
        ibg_log "already on the stable build $stable — nothing to do (use --force to reinstall)"
        return 0
    fi

    # Download BEFORE stopping anything; same filesystem so the final move is cheap.
    TMP_INSTALLER="$(mktemp "$IBG_BASE_DIR/.ibgateway-installer.XXXXXX")"
    ibg_log "downloading stable installer (verified TLS) ..."
    curl -fSL --proto '=https' --tlsv1.2 --retry 3 --max-time 900 -o "$TMP_INSTALLER" \
        "$(ibg_env_value IBG_DOWNLOAD_URL)" \
        || ibg_die "installer download failed — gateway untouched"
    [[ "$(head -c 2 "$TMP_INSTALLER")" == "#!" ]] || ibg_die "downloaded installer is not a shell script — gateway untouched"
    [[ "$(stat -c %s "$TMP_INSTALLER")" -gt 50000000 ]] || ibg_die "downloaded installer is implausibly small — gateway untouched"

    owner="$(stat -c '%u:%g' "$IBG_PROGRAM_DIR")"
    ts="$(date -u +%Y%m%dT%H%M%SZ)"
    backup="$IBG_BASE_DIR/program.bak-${current:-unknown}-$ts"

    stop_container
    ibg_log "backing up $IBG_PROGRAM_DIR -> $backup ..."
    "${IBG_SUDO[@]}" cp -a "$IBG_PROGRAM_DIR" "$backup"
    [[ -x "$backup/Jts/ibgateway/ibgateway" || -z "$current" ]] \
        || ibg_die "backup $backup is incomplete — container left STOPPED; start it with: docker start $IBG_CONTAINER"

    ibg_log "removing old install + cached installer ..."
    # From here the container is stopped: every failure must say how to get back.
    local stopped_hint="container left STOPPED; restore with: bash $0 --rollback $backup"
    "${IBG_SUDO[@]}" rm -rf -- "$IBG_PROGRAM_DIR/Jts" "$IBG_PROGRAM_DIR/ibgateway.sh" \
        || ibg_die "removing the old install failed — $stopped_hint"
    # cp + numeric chown, not `install -o`: the owner is ibga's uid/gid 2000,
    # which has no passwd entry on the host, and GNU install rejects that
    # ("invalid user: '2000'", first live run 2026-10-10).
    # shellcheck disable=SC2015  # die if ANY of the three steps fails
    "${IBG_SUDO[@]}" cp -- "$TMP_INSTALLER" "$IBG_PROGRAM_DIR/ibgateway.sh" \
        && "${IBG_SUDO[@]}" chown -- "$owner" "$IBG_PROGRAM_DIR/ibgateway.sh" \
        && "${IBG_SUDO[@]}" chmod 0755 "$IBG_PROGRAM_DIR/ibgateway.sh" \
        || ibg_die "staging the new installer failed — $stopped_hint"
    rm -f -- "$TMP_INSTALLER"
    TMP_INSTALLER=""

    # --reapply-options: a fresh install starts with IB defaults for the API
    # socket port and Read-Only API, and ibga only fixes them without the marker.
    if ! bash "$SCRIPT_DIR/run-ib-gateway.sh" --reapply-options --allow-market-hours; then
        ibg_die "recreate failed. Roll back with: $0 --rollback $backup"
    fi

    ibg_log "waiting up to ${TIMEOUT_SEC}s for install + login + API ..."
    if ! new_build="$(wait_for_gateway)"; then
        ibg_die "upgrade did not come up. Investigate (docker logs $IBG_CONTAINER, VNC over tailscale :5900) or roll back with: $0 --rollback $backup"
    fi
    if ! ibg_build_meets_floor "$new_build" "$IBG_MIN_BUILD"; then
        ibg_die "installed build $new_build is still below $IBG_MIN_BUILD — roll back with: $0 --rollback $backup"
    fi
    ibg_log "UPGRADED: ${current:-none} -> $new_build (stable $stable). Backup: $backup"
    ibg_log "rollback if needed: $0 --rollback $backup"
}

do_rollback() {
    local dir ts failed build
    dir="$(realpath -e -- "$ROLLBACK_DIR" 2>/dev/null)" || ibg_die "rollback dir not found: $ROLLBACK_DIR" 2
    [[ "$(dirname "$dir")" == "$(realpath -e "$IBG_BASE_DIR")" && "$(basename "$dir")" == program.bak-* ]] \
        || ibg_die "rollback dir must be a $IBG_BASE_DIR/program.bak-* backup, got $dir" 2
    [[ -x "$dir/Jts/ibgateway/ibgateway" ]] || ibg_die "$dir has no installed gateway (Jts/ibgateway/ibgateway)" 2

    bash "$SCRIPT_DIR/run-ib-gateway.sh" --preflight
    ibg_require_market_closed "$ALLOW_MARKET_HOURS"

    ts="$(date -u +%Y%m%dT%H%M%SZ)"
    failed="$IBG_BASE_DIR/program.failed-$ts"
    stop_container
    ibg_log "moving current program dir aside -> $failed"
    "${IBG_SUDO[@]}" mv -- "$IBG_PROGRAM_DIR" "$failed"
    ibg_log "restoring $dir -> $IBG_PROGRAM_DIR (backup kept) ..."
    "${IBG_SUDO[@]}" cp -a -- "$dir" "$IBG_PROGRAM_DIR"

    bash "$SCRIPT_DIR/run-ib-gateway.sh" --reapply-options --allow-market-hours \
        || ibg_die "recreate after rollback failed; restored files are in place at $IBG_PROGRAM_DIR"
    build="$(wait_for_gateway)" || ibg_die "rolled-back gateway did not come up within ${TIMEOUT_SEC}s"
    ibg_log "ROLLED BACK to build $build from $dir (failed install kept at $failed)"
    if ! ibg_build_meets_floor "$build" "$IBG_MIN_BUILD"; then
        ibg_log "WARNING: build $build is below the $IBG_MIN_BUILD floor; IB desupports it on $IBG_DESUPPORT_DATE"
    fi
}

case "$MODE" in
    status) do_status ;;
    upgrade) do_upgrade ;;
    rollback) do_rollback ;;
esac
