#!/usr/bin/env bash
# Self-contained integration harness for deploy_poller.sh. It drives a real
# throwaway Git remote/repository and a stub autodeploy executable.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
POLLER="${SCRIPT_DIR}/deploy_poller.sh"
TEST_ROOT="$(mktemp -d)"
REMOTE="${TEST_ROOT}/remote.git"
REPO="${TEST_ROOT}/repo"
STATE="${TEST_ROOT}/state"
CALLS="${TEST_ROOT}/autodeploy.calls"
ALERTS="${TEST_ROOT}/alerts.log"
STUB="${TEST_ROOT}/autodeploy-stub.sh"
JQ_FAIL_STUB="${TEST_ROOT}/jq-fail-consumed.sh"
REAL_JQ="$(command -v jq)"

cleanup() {
    rm -rf "${TEST_ROOT}"
}
trap cleanup EXIT

fail() {
    printf 'FAIL: %s\n' "$1" >&2
    exit 1
}

assert_jq() {
    local filter="$1" description="$2"
    jq -e "${filter}" "${STATE}/state.json" >/dev/null || fail "${description}"
}

reset_state() {
    local tag
    rm -rf "${STATE}"
    : >"${CALLS}"
    : >"${ALERTS}"
    while IFS= read -r tag; do
        [[ -z "${tag}" ]] && continue
        git -C "${REPO}" tag -d "${tag}" >/dev/null
        git -C "${REPO}" push origin ":refs/tags/${tag}" >/dev/null
    done < <(git -C "${REPO}" tag -l 'deploy/queue/*')
}

setup_repo() {
    git init --bare "${REMOTE}" >/dev/null
    git clone "${REMOTE}" "${REPO}" >/dev/null
    git -C "${REPO}" config user.name test
    git -C "${REPO}" config user.email test@example.invalid
    git -C "${REPO}" checkout -b main >/dev/null
    printf 'initial\n' >"${REPO}/tracked.txt"
    git -C "${REPO}" add tracked.txt
    git -C "${REPO}" commit -m 'initial deploy candidate' >/dev/null
    git -C "${REPO}" push -u origin main >/dev/null
}

create_queue_tag() {
    local id="$1" sha="$2" restart="$3"
    git -C "${REPO}" tag -d "deploy/queue/${id}" >/dev/null 2>&1 || true
    git -C "${REPO}" push origin ":refs/tags/deploy/queue/${id}" >/dev/null 2>&1 || true
    git -C "${REPO}" -c user.name=deploy-promoter -c user.email=deploy-promoter@users.noreply.github.com \
        tag -a "deploy/queue/${id}" -m "sha=${sha} restart=${restart} actor=test note=harness" "${sha}"
    git -C "${REPO}" push origin "deploy/queue/${id}" >/dev/null
}

create_raw_queue_tag() {
    local id="$1" sha="$2" message="$3"
    git -C "${REPO}" -c user.name=deploy-promoter -c user.email=deploy-promoter@users.noreply.github.com \
        tag -a "deploy/queue/${id}" -m "${message}" "${sha}"
    git -C "${REPO}" push origin "deploy/queue/${id}" >/dev/null
}

create_foreign_queue_tag() {
    local id="$1" sha="$2"
    git -C "${REPO}" -c user.name=attacker -c user.email=attacker@example.invalid \
        tag -a "deploy/queue/${id}" -m "sha=${sha} restart=false actor=attacker note=foreign" "${sha}"
    git -C "${REPO}" push origin "deploy/queue/${id}" >/dev/null
}

advance_main() {
    local count="$1" i
    for ((i = 1; i <= count; i++)); do
        printf '%s\n' "${i}" >>"${REPO}/tracked.txt"
        git -C "${REPO}" add tracked.txt
        git -C "${REPO}" commit -m "advance ${i}" >/dev/null
    done
    git -C "${REPO}" push origin main >/dev/null
}

cat >"${STUB}" <<'STUB'
#!/usr/bin/env bash
set -euo pipefail
printf '%s\n' "$*" >>"${STUB_AUTODEPLOY_CALLS}"
exit "${STUB_AUTODEPLOY_EXIT}"
STUB
chmod +x "${STUB}"

cat >"${JQ_FAIL_STUB}" <<'JQ_FAIL_STUB'
#!/usr/bin/env bash
set -euo pipefail
for arg in "$@"; do
    if [[ "${arg}" == *'.consumed[$tag]'* ]]; then
        exit 1
    fi
done
exec "${REAL_JQ}" "$@"
JQ_FAIL_STUB
chmod +x "${JQ_FAIL_STUB}"

setup_repo
export DEPLOY_POLLER_REPO="${REPO}"
export DEPLOY_POLLER_STATE="${STATE}"
export DEPLOY_POLLER_AUTODEPLOY="${STUB}"
export DEPLOY_POLLER_LOG="${TEST_ROOT}/poller.log"
export STUB_AUTODEPLOY_CALLS="${CALLS}"
export TELEGRAM_BOT_TOKEN=""
export TELEGRAM_CHAT_ID=""
export REAL_JQ

# Source guard lets the test replace alert delivery while exercising main().
# shellcheck source=deploy_poller.sh
source "${POLLER}"
send_tg() {
    printf '%s\n' "$1" >>"${ALERTS}"
}

reset_state
head_sha="$(git -C "${REPO}" rev-parse HEAD)"
create_queue_tag exit-zero "${head_sha}" false
export STUB_AUTODEPLOY_EXIT=0
main
assert_jq '.consumed["deploy/queue/exit-zero"].result == "ok"' 'exit 0 must consume as ok'
grep -Eq 'tag=deploy/queue/exit-zero sha=[0-9a-f]{12} subject=.* behind=0 exit=0 result=consumed-ok' "${ALERTS}" || fail 'exit 0 must form complete success alert'

reset_state
create_queue_tag exit-one "${head_sha}" false
export STUB_AUTODEPLOY_EXIT=1
main
assert_jq '.consumed["deploy/queue/exit-one"].result == "rolled-back"' 'exit 1 must consume as rolled-back'
grep -q 'result=consumed-rolled-back' "${ALERTS}" || fail 'exit 1 must form rollback alert'

reset_state
create_foreign_queue_tag foreign-tagger "${head_sha}"
export STUB_AUTODEPLOY_EXIT=0
main
assert_jq '.quarantined["deploy/queue/foreign-tagger"].reason | contains("deploy-promoter identity")' 'foreign tagger must quarantine'
[[ ! -s "${CALLS}" ]] || fail 'foreign tagger must not invoke autodeploy'

reset_state
create_raw_queue_tag malformed "${head_sha}" 'restart=false actor=test'
export STUB_AUTODEPLOY_EXIT=0
main
assert_jq '.quarantined["deploy/queue/malformed"].reason | contains("parseable")' 'malformed tag must quarantine'
[[ ! -s "${CALLS}" ]] || fail 'malformed tag must not invoke autodeploy'

reset_state
git -C "${REPO}" checkout -b harness-side >/dev/null
printf 'side\n' >>"${REPO}/tracked.txt"
git -C "${REPO}" add tracked.txt
git -C "${REPO}" commit -m 'side branch candidate' >/dev/null
side_sha="$(git -C "${REPO}" rev-parse HEAD)"
git -C "${REPO}" checkout main >/dev/null
create_queue_tag ancestry-fails "${side_sha}" false
main
assert_jq '.quarantined["deploy/queue/ancestry-fails"].reason | contains("not an ancestor")' 'non-ancestor tag must quarantine'
[[ ! -s "${CALLS}" ]] || fail 'non-ancestor tag must not invoke autodeploy'

reset_state
create_queue_tag restart-gated "${head_sha}" true
export STUB_AUTODEPLOY_EXIT=42
for ((attempt = 1; attempt <= 11; attempt++)); do
    main
    assert_jq ".retries[\"deploy/queue/restart-gated\"] == ${attempt}" "exit 42 retry ${attempt} must persist"
done
main
assert_jq '.quarantined["deploy/queue/restart-gated"].retries == 12' 'twelfth exit 42 must quarantine'
assert_jq '(.retries | has("deploy/queue/restart-gated") | not)' 'quarantine must clear pending retry count'

reset_state
create_queue_tag state-write-fails "${head_sha}" false
export STUB_AUTODEPLOY_EXIT=0
JQ_BIN="${JQ_FAIL_STUB}"
main
grep -q 'result=state-write-failed' "${ALERTS}" || fail 'state write failure must alert loudly'
assert_jq '(.consumed | has("deploy/queue/state-write-fails") | not)' 'failed state write must not consume tag'
JQ_BIN="${REAL_JQ}"

reset_state
stale_sha="$(git -C "${REPO}" rev-parse HEAD)"
create_queue_tag stale "${stale_sha}" false
advance_main 31
export STUB_AUTODEPLOY_EXIT=0
main
assert_jq '.quarantined["deploy/queue/stale"].reason | contains("commits behind HEAD")' 'stale tag must quarantine'
[[ ! -s "${CALLS}" ]] || fail 'stale tag must not invoke autodeploy'

reset_state
live_sha="$(git -C "${REPO}" rev-parse HEAD)"
create_queue_tag lock-held "${live_sha}" false
mkdir -p "${STATE}/lock"
printf '%s\n' "$$" >"${STATE}/lock/pid"
export STUB_AUTODEPLOY_EXIT=0
main
[[ ! -e "${STATE}/state.json" ]] || fail 'live lock holder must leave state untouched'
[[ ! -s "${CALLS}" ]] || fail 'live lock holder must not invoke autodeploy'
rm -rf "${STATE}/lock"

reset_state
create_queue_tag stale-lock "${live_sha}" false
mkdir -p "${STATE}/lock"
printf '%s\n' '999999' >"${STATE}/lock/pid"
main
assert_jq '.consumed["deploy/queue/stale-lock"].result == "ok"' 'dead lock holder must be reclaimed'
[[ ! -d "${STATE}/lock" ]] || fail 'reclaimed lock must be released after run'

reset_state
create_queue_tag empty-pid-lock "${live_sha}" false
mkdir -p "${STATE}/lock"
: >"${STATE}/lock/pid"
main
assert_jq '.consumed["deploy/queue/empty-pid-lock"].result == "ok"' 'empty lock PID must be reclaimed'
[[ ! -d "${STATE}/lock" ]] || fail 'empty-PID reclaimed lock must be released after run'

reset_state
rm -f /tmp/pwned-deploy-poller-test
injection_message="sha=${live_sha} restart=false actor=test note=\$(touch /tmp/pwned-deploy-poller-test) stray \""
create_raw_queue_tag injection-safe "${live_sha}" "${injection_message}"
export STUB_AUTODEPLOY_EXIT=0
main
assert_jq '.consumed["deploy/queue/injection-safe"].result == "ok"' 'literal tag-message payload must still consume normally'
[[ ! -e /tmp/pwned-deploy-poller-test ]] || fail 'tag message must never execute shell payloads'
rm -f /tmp/pwned-deploy-poller-test

reset_state
main
[[ ! -e "${STATE}/state.json.tmp" ]] || fail 'atomic state write must leave no tmp file'

# No tag branch: a fresh state and all prior tags marked handled must be a no-op.
assert_jq '.consumed | type == "object"' 'missing tag must leave valid state'

printf 'ALL TESTS PASSED\n'
