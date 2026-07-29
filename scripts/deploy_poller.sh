#!/usr/bin/env bash
# =============================================================================
# deploy_poller.sh -- Mac launchd consumer for approved deploy/queue/* tags.
#
# This runs on the Mac launchd host, never on a VPS. GitHub can only create an
# approved tag; this poller invokes the existing autodeploy.sh for real deploys.
#
# Gotcha #81: with set -e, capture command failures as
# `EXIT_CODE=0; command || EXIT_CODE=$?`, never `command; EXIT_CODE=$?`.
#
# macOS does not provide flock, so the portable lock is an atomic mkdir. A dead
# PID holder is reclaimed; a live holder makes this launchd fire a silent no-op.
# =============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

REPO_DIR="${DEPLOY_POLLER_REPO:-$HOME/live/ralph-trades-v3}"
STATE_DIR="${DEPLOY_POLLER_STATE:-$HOME/.ralph/deploy-poller}"
AUTODEPLOY_BIN="${DEPLOY_POLLER_AUTODEPLOY:-$REPO_DIR/scripts/autodeploy.sh}"
GIT_BIN="${DEPLOY_POLLER_GIT:-git}"
CURL="${DEPLOY_POLLER_CURL:-curl}"
JQ_BIN="${DEPLOY_POLLER_JQ:-jq}"
LOG_FILE="${DEPLOY_POLLER_LOG:-$HOME/Library/Logs/ralph-deploy-poller.log}"
EXPECTED_TAGGER_EMAIL="${DEPLOY_POLLER_EXPECTED_TAGGER:-<deploy-promoter@users.noreply.github.com>}"

STATE_FILE=""
LOCK_DIR=""
LOCK_ACQUIRED=0
TELEGRAM_BOT_TOKEN="${TELEGRAM_BOT_TOKEN:-}"
TELEGRAM_CHAT_ID="${TELEGRAM_CHAT_ID:-}"
TAG_SHA=""
TAG_RESTART=""
TAG_BEHIND=""
TAG_SUBJECT=""

configure_paths() {
    STATE_FILE="${STATE_DIR}/state.json"
    LOCK_DIR="${STATE_DIR}/lock"
}

log() {
    local timestamp line
    timestamp="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
    line="[${timestamp}] $*"
    printf '%s\n' "${line}" | tee -a "${LOG_FILE}" || true
}

load_telegram_credentials() {
    local env_file
    env_file="${REPO_DIR}/.env"
    if [[ -f "${env_file}" ]] && { [[ -z "${TELEGRAM_BOT_TOKEN}" ]] || [[ -z "${TELEGRAM_CHAT_ID}" ]]; }; then
        if [[ -z "${TELEGRAM_BOT_TOKEN}" ]]; then
            TELEGRAM_BOT_TOKEN="$(grep '^TELEGRAM_BOT_TOKEN=' "${env_file}" 2>/dev/null | cut -d= -f2- || true)"
        fi
        if [[ -z "${TELEGRAM_CHAT_ID}" ]]; then
            TELEGRAM_CHAT_ID="$(grep '^TELEGRAM_CHAT_ID=' "${env_file}" 2>/dev/null | cut -d= -f2- || true)"
        fi
    fi
}

# send_tg is intentionally a function seam: the stub harness replaces it after
# sourcing this file, while production retains HTTP-status-aware Telegram sends.
send_tg() {
    local http_status
    load_telegram_credentials
    if [[ -z "${TELEGRAM_BOT_TOKEN}" ]] || [[ "${TELEGRAM_BOT_TOKEN}" == "your_bot_token_here" ]]; then
        log "WARN: TELEGRAM_BOT_TOKEN empty or placeholder -- Telegram silenced"
        return 0
    fi
    if [[ -z "${TELEGRAM_CHAT_ID}" ]] || [[ "${TELEGRAM_CHAT_ID}" == "your_chat_id_here" ]]; then
        log "WARN: TELEGRAM_CHAT_ID empty or placeholder -- Telegram silenced"
        return 0
    fi

    # #1310: delivery goes through the single chokepoint, which also appends the
    # alert_fires audit row. --print-http-code keeps this caller's status-aware
    # diagnostics; RALPH_NOTIFY_CURL preserves the ${CURL} stub seam.
    http_status="$(RALPH_NOTIFY_CURL="${CURL}" \
        TELEGRAM_BOT_TOKEN="${TELEGRAM_BOT_TOKEN}" TELEGRAM_CHAT_ID="${TELEGRAM_CHAT_ID}" \
        "${SCRIPT_DIR}/notify.sh" \
        --type deploy_poller_status --subject "-" --severity WARNING \
        --source scripts/deploy_poller.sh --message "$1" \
        --parse-mode none --print-http-code || true)"
    [[ -n "${http_status}" ]] || http_status="000"
    case "${http_status}" in
        2*) log "Telegram POST succeeded (HTTP ${http_status})" ;;
        000) log "ERROR: Telegram POST network failure (curl exit non-zero)" ;;
        401|403) log "ERROR: Telegram POST ${http_status} -- credential rejected" ;;
        429) log "ERROR: Telegram POST 429 -- rate limited" ;;
        *) log "ERROR: Telegram POST status ${http_status}" ;;
    esac
}

release_lock() {
    if [[ "${LOCK_ACQUIRED}" -eq 1 ]]; then
        rm -rf -- "${LOCK_DIR}"
        LOCK_ACQUIRED=0
    fi
}

cleanup_run() {
    rm -f -- "${STATE_FILE}.tmp"
    release_lock
}

acquire_lock() {
    local holder_pid
    mkdir -p "${STATE_DIR}"
    if mkdir "${LOCK_DIR}" 2>/dev/null; then
        printf '%s\n' "$$" >"${LOCK_DIR}/pid"
        LOCK_ACQUIRED=1
        return 0
    fi

    holder_pid="$(cat "${LOCK_DIR}/pid" 2>/dev/null || true)"
    if ! [[ "${holder_pid}" =~ ^[0-9]+$ ]] || ! kill -0 "${holder_pid}" 2>/dev/null; then
        rm -rf -- "${LOCK_DIR}"
        if mkdir "${LOCK_DIR}" 2>/dev/null; then
            printf '%s\n' "$$" >"${LOCK_DIR}/pid"
            LOCK_ACQUIRED=1
            log "Reclaimed stale deploy-poller lock from PID ${holder_pid:-missing-or-invalid}"
            return 0
        fi
    fi
    return 1
}

initialize_state() {
    local tmp_file
    if ! command -v "${JQ_BIN}" >/dev/null 2>&1; then
        log "ERROR: jq is required for deploy-poller state"
        send_tg "DEPLOY POLLER tag=n/a sha=n/a subject=n/a behind=n/a exit=1 result=jq-missing"
        return 1
    fi
    if [[ -f "${STATE_FILE}" ]]; then
        if ! "${JQ_BIN}" -e '(.consumed | type == "object") and (.quarantined | type == "object") and (.retries | type == "object")' "${STATE_FILE}" >/dev/null; then
            log "ERROR: invalid state file ${STATE_FILE}"
            send_tg "DEPLOY POLLER tag=n/a sha=n/a subject=n/a behind=n/a exit=1 result=invalid-state"
            return 1
        fi
        return 0
    fi

    tmp_file="${STATE_FILE}.tmp"
    printf '%s\n' '{"consumed":{},"quarantined":{},"retries":{}}' >"${tmp_file}"
    mv "${tmp_file}" "${STATE_FILE}"
}

write_jq_update() {
    local filter tmp_file
    filter="$1"
    shift
    tmp_file="${STATE_FILE}.tmp"
    rm -f -- "${tmp_file}"
    if ! "${JQ_BIN}" "$@" "${filter}" "${STATE_FILE}" >"${tmp_file}"; then
        rm -f -- "${tmp_file}"
        log "ERROR: state write failed for filter: ${filter}"
        send_tg "DEPLOY POLLER tag=n/a sha=n/a subject=n/a behind=n/a exit=1 result=state-write-failed"
        return 1
    fi
    if ! mv "${tmp_file}" "${STATE_FILE}"; then
        rm -f -- "${tmp_file}"
        log "ERROR: state write failed for filter: ${filter}"
        send_tg "DEPLOY POLLER tag=n/a sha=n/a subject=n/a behind=n/a exit=1 result=state-write-failed"
        return 1
    fi
}

is_handled_tag() {
    local tag="$1"
    # shellcheck disable=SC2016 # jq needs literal $tag for its own variable interpolation.
    "${JQ_BIN}" -e --arg tag "${tag}" '(.consumed | has($tag)) or (.quarantined | has($tag))' "${STATE_FILE}" >/dev/null
}

select_oldest_tag() {
    local refs ref_exit tag
    ref_exit=0
    refs="$("${GIT_BIN}" for-each-ref --sort=creatordate --format='%(refname:short)' refs/tags/deploy/queue)" || ref_exit=$?
    if [[ "${ref_exit}" -ne 0 ]]; then
        log "ERROR: unable to list deploy queue tags (exit=${ref_exit})"
        send_tg "DEPLOY POLLER tag=n/a sha=n/a subject=n/a behind=n/a exit=${ref_exit} result=tag-list-failed"
        return "${ref_exit}"
    fi
    while IFS= read -r tag; do
        [[ -z "${tag}" ]] && continue
        if ! is_handled_tag "${tag}"; then
            printf '%s\n' "${tag}"
            return 0
        fi
    done <<<"${refs}"
    return 0
}

mark_consumed() {
    local tag="$1" sha="$2" result="$3" timestamp
    timestamp="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
    # shellcheck disable=SC2016 # jq needs literal $ variables for its own interpolation.
    write_jq_update '.consumed[$tag] = {sha: $sha, result: $result, ts: $ts} | del(.retries[$tag])' \
        --arg tag "${tag}" --arg sha "${sha}" --arg result "${result}" --arg ts "${timestamp}"
}

retry_count() {
    local tag="$1"
    # shellcheck disable=SC2016 # jq needs literal $tag for its own variable interpolation.
    "${JQ_BIN}" -r --arg tag "${tag}" '.retries[$tag] // 0' "${STATE_FILE}"
}

record_retry() {
    local tag="$1" retries="$2"
    # shellcheck disable=SC2016 # jq needs literal $ variables for its own interpolation.
    write_jq_update '.retries[$tag] = $retries' --arg tag "${tag}" --argjson retries "${retries}"
}

quarantine_tag() {
    local tag="$1" retries="$2" reason="$3"
    # shellcheck disable=SC2016 # jq needs literal $ variables for its own interpolation.
    write_jq_update '.quarantined[$tag] = {retries: $retries, reason: $reason} | del(.retries[$tag])' \
        --arg tag "${tag}" --argjson retries "${retries}" --arg reason "${reason}"
}

send_tag_result() {
    local tag="$1" sha="$2" subject="$3" behind="$4" exit_code="$5" result="$6"
    local short_sha="n/a"
    if [[ "${sha}" =~ ^[0-9a-fA-F]{7,}$ ]]; then
        short_sha="${sha:0:12}"
    fi
    send_tg "DEPLOY POLLER tag=${tag} sha=${short_sha} subject=${subject} behind=${behind} exit=${exit_code} result=${result}"
}

validate_tag() {
    local tag="$1" tag_type tagger_email message ancestry_exit behind_exit subject_exit state_exit
    TAG_SHA=""
    TAG_RESTART=""
    TAG_BEHIND="n/a"
    TAG_SUBJECT="n/a"

    if ! tag_type="$("${GIT_BIN}" cat-file -t "${tag}" 2>/dev/null)" || [[ "${tag_type}" != "tag" ]]; then
        state_exit=0; quarantine_tag "${tag}" 0 "tag missing or not annotated" || state_exit=$?
        if [[ "${state_exit}" -eq 0 ]]; then
            send_tag_result "${tag}" "" "n/a" "n/a" 1 "quarantined-malformed-tag"
        fi
        return 1
    fi
    if ! tagger_email="$("${GIT_BIN}" for-each-ref --format='%(taggeremail)' "refs/tags/${tag}")" || [[ "${tagger_email}" != "${EXPECTED_TAGGER_EMAIL}" ]]; then
        state_exit=0; quarantine_tag "${tag}" 0 "tag not created by deploy-promoter identity" || state_exit=$?
        if [[ "${state_exit}" -eq 0 ]]; then
            send_tag_result "${tag}" "" "n/a" "n/a" 1 "quarantined-tagger-identity"
        fi
        return 1
    fi
    if ! message="$("${GIT_BIN}" for-each-ref --format='%(contents)' "refs/tags/${tag}")"; then
        state_exit=0; quarantine_tag "${tag}" 0 "unable to read tag message" || state_exit=$?
        if [[ "${state_exit}" -eq 0 ]]; then
            send_tag_result "${tag}" "" "n/a" "n/a" 1 "quarantined-malformed-tag"
        fi
        return 1
    fi
    if [[ "${message}" =~ sha=([0-9a-fA-F]{40}) ]]; then
        TAG_SHA="${BASH_REMATCH[1]}"
    fi
    if [[ "${message}" =~ restart=(true|false) ]]; then
        TAG_RESTART="${BASH_REMATCH[1]}"
    fi
    if [[ -z "${TAG_SHA}" ]] || [[ -z "${TAG_RESTART}" ]]; then
        state_exit=0; quarantine_tag "${tag}" 0 "tag message lacks parseable sha= or restart=" || state_exit=$?
        if [[ "${state_exit}" -eq 0 ]]; then
            send_tag_result "${tag}" "${TAG_SHA}" "n/a" "n/a" 1 "quarantined-malformed-tag"
        fi
        return 1
    fi

    ancestry_exit=0
    "${GIT_BIN}" merge-base --is-ancestor "${TAG_SHA}" origin/main || ancestry_exit=$?
    if [[ "${ancestry_exit}" -ne 0 ]]; then
        state_exit=0; quarantine_tag "${tag}" 0 "SHA is not an ancestor of fetched origin/main" || state_exit=$?
        if [[ "${state_exit}" -eq 0 ]]; then
            send_tag_result "${tag}" "${TAG_SHA}" "n/a" "n/a" "${ancestry_exit}" "quarantined-ancestry"
        fi
        return 1
    fi
    behind_exit=0
    TAG_BEHIND="$("${GIT_BIN}" rev-list --count "${TAG_SHA}..origin/main")" || behind_exit=$?
    if [[ "${behind_exit}" -ne 0 ]] || [[ ! "${TAG_BEHIND}" =~ ^[0-9]+$ ]]; then
        state_exit=0; quarantine_tag "${tag}" 0 "unable to count commits behind fetched origin/main" || state_exit=$?
        if [[ "${state_exit}" -eq 0 ]]; then
            send_tag_result "${tag}" "${TAG_SHA}" "n/a" "n/a" 1 "quarantined-validation"
        fi
        return 1
    fi
    subject_exit=0
    TAG_SUBJECT="$("${GIT_BIN}" log -1 --format=%s "${TAG_SHA}")" || subject_exit=$?
    if [[ "${subject_exit}" -ne 0 ]]; then
        state_exit=0; quarantine_tag "${tag}" 0 "unable to read commit subject" || state_exit=$?
        if [[ "${state_exit}" -eq 0 ]]; then
            send_tag_result "${tag}" "${TAG_SHA}" "n/a" "${TAG_BEHIND}" "${subject_exit}" "quarantined-validation"
        fi
        return 1
    fi
    if (( TAG_BEHIND > 30 )); then
        state_exit=0; quarantine_tag "${tag}" 0 "SHA is ${TAG_BEHIND} commits behind HEAD -- confirm intentional, re-promote with note=confirmed-old-sha" || state_exit=$?
        if [[ "${state_exit}" -eq 0 ]]; then
            send_tag_result "${tag}" "${TAG_SHA}" "${TAG_SUBJECT}" "${TAG_BEHIND}" 1 "quarantined-stale"
        fi
        return 1
    fi
    return 0
}

process_tag() {
    local tag="$1" restart_flag="" exit_code retries retry_value state_exit
    if ! validate_tag "${tag}"; then
        return 0
    fi
    if [[ "${TAG_RESTART}" == "true" ]]; then
        restart_flag="--allow-restart"
    fi

    # shellcheck disable=SC2086 # restart_flag is validated and intentionally empty or one argument.
    exit_code=0; "${AUTODEPLOY_BIN}" "${TAG_SHA}" ${restart_flag} || exit_code=$?
    case "${exit_code}" in
        0)
            state_exit=0; mark_consumed "${tag}" "${TAG_SHA}" "ok" || state_exit=$?
            if [[ "${state_exit}" -eq 0 ]]; then
                send_tag_result "${tag}" "${TAG_SHA}" "${TAG_SUBJECT}" "${TAG_BEHIND}" 0 "consumed-ok"
            fi
            ;;
        1)
            state_exit=0; mark_consumed "${tag}" "${TAG_SHA}" "rolled-back" || state_exit=$?
            if [[ "${state_exit}" -eq 0 ]]; then
                send_tag_result "${tag}" "${TAG_SHA}" "${TAG_SUBJECT}" "${TAG_BEHIND}" 1 "consumed-rolled-back"
            fi
            ;;
        42)
            if [[ "${TAG_RESTART}" != "true" ]]; then
                state_exit=0; mark_consumed "${tag}" "${TAG_SHA}" "rolled-back" || state_exit=$?
                if [[ "${state_exit}" -eq 0 ]]; then
                    send_tag_result "${tag}" "${TAG_SHA}" "${TAG_SUBJECT}" "${TAG_BEHIND}" 42 "consumed-unexpected-restart-gate"
                fi
                return 0
            fi
            retry_value="$(retry_count "${tag}" 2>/dev/null || true)"
            if [[ ! "${retry_value}" =~ ^[0-9]+$ ]]; then
                log "WARN: invalid retry count for ${tag}; defaulting to 0"
                retry_value=0
            fi
            retries="$(( retry_value + 1 ))"
            if (( retries < 12 )); then
                state_exit=0; record_retry "${tag}" "${retries}" || state_exit=$?
                if [[ "${state_exit}" -eq 0 ]]; then
                    send_tag_result "${tag}" "${TAG_SHA}" "${TAG_SUBJECT}" "${TAG_BEHIND}" 42 "restart-gated-retry-${retries}-of-12"
                fi
            else
                state_exit=0; quarantine_tag "${tag}" "${retries}" "restart window never opened -- manual intervention; queue unblocked" || state_exit=$?
                if [[ "${state_exit}" -eq 0 ]]; then
                    send_tag_result "${tag}" "${TAG_SHA}" "${TAG_SUBJECT}" "${TAG_BEHIND}" 42 "quarantined-restart-window-never-opened"
                fi
            fi
            ;;
        *)
            state_exit=0; mark_consumed "${tag}" "${TAG_SHA}" "rolled-back" || state_exit=$?
            if [[ "${state_exit}" -eq 0 ]]; then
                send_tag_result "${tag}" "${TAG_SHA}" "${TAG_SUBJECT}" "${TAG_BEHIND}" "${exit_code}" "consumed-unexpected-autodeploy-exit"
            fi
            ;;
    esac
}

main() {
    local fetch_exit select_exit tag
    configure_paths
    mkdir -p "$(dirname "${LOG_FILE}")"
    if ! cd "${REPO_DIR}"; then
        log "ERROR: cannot cd to ${REPO_DIR}"
        send_tg "DEPLOY POLLER tag=n/a sha=n/a subject=n/a behind=n/a exit=1 result=cd-failed"
        return 1
    fi
    if ! acquire_lock; then
        return 0
    fi
    trap cleanup_run EXIT

    if ! initialize_state; then
        cleanup_run
        trap - EXIT
        return 1
    fi
    fetch_exit=0
    "${GIT_BIN}" fetch origin main 'refs/tags/deploy/queue/*:refs/tags/deploy/queue/*' || fetch_exit=$?
    if [[ "${fetch_exit}" -ne 0 ]]; then
        log "ERROR: git fetch origin main deploy queue tags failed (exit=${fetch_exit})"
        send_tg "DEPLOY POLLER tag=n/a sha=n/a subject=n/a behind=n/a exit=${fetch_exit} result=fetch-failed"
        cleanup_run
        trap - EXIT
        return "${fetch_exit}"
    fi
    select_exit=0
    tag="$(select_oldest_tag)" || select_exit=$?
    if [[ "${select_exit}" -ne 0 ]]; then
        cleanup_run
        trap - EXIT
        return "${select_exit}"
    fi
    if [[ -z "${tag}" ]]; then
        log "No unhandled deploy queue tags"
    else
        process_tag "${tag}"
    fi
    cleanup_run
    trap - EXIT
}

if [[ "${BASH_SOURCE[0]}" == "${0}" ]]; then
    main "$@"
fi
