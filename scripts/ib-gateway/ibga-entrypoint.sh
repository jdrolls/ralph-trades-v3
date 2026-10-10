#!/bin/bash
# ibga-entrypoint.sh — secrets-loading entrypoint for the ib-gateway container (#2167).
#
# Runs INSIDE heshiming/ibga as user ibg (uid 2000, passwordless sudo). The
# secrets file is bind-mounted read-only from /etc/ralph/ib-gateway.secrets
# (root:root 0400), so it is read with `sudo cat`, parsed as a docker
# env-file, exported into THIS process, and then ibga's own manager.sh is
# exec'd. Passing the secrets with `-e`/`--env-file` instead would put every
# value in `docker inspect` — which is what this wrapper exists to avoid.
#
# Fails CLOSED (exit 78, EX_CONFIG) on a missing/unreadable file, loose
# permissions, a malformed line, a duplicate key, or a missing required key.
# Error messages name keys and line numbers only — never a value.
#
# Parsing rules (docker env-file semantics, stricter where docker is lax):
#   * leading whitespace is ignored; blank lines and `#` lines are skipped
#   * KEY=value splits on the FIRST `=`; the value is literal (spaces, `=`,
#     quotes and `#` all kept); a trailing CR is stripped
#   * KEY must be a shell identifier; a line without `=` is an error (docker
#     would silently import the host variable of that name)
#   * a repeated KEY is an error rather than last-wins
#
# Test seams (never set by run-ib-gateway.sh): RALPH_IBG_SECRETS_FILE,
# RALPH_IBG_MANAGER, RALPH_IBG_SECRETS_OWNER_UID.
set -euo pipefail

SECRETS_FILE="${RALPH_IBG_SECRETS_FILE:-/run/secrets/ib-gateway.env}"
MANAGER="${RALPH_IBG_MANAGER:-/opt/ibga/manager.sh}"
EXPECTED_OWNER_UID="${RALPH_IBG_SECRETS_OWNER_UID:-0}"
REQUIRED_KEYS=(IB_USERNAME IB_PASSWORD TOTP_KEY IBGA_VNC_PASSWORD)

fatal() {
    printf 'ralph-entrypoint: FATAL: %s\n' "$*" >&2
    exit 78
}

[[ -e "$SECRETS_FILE" ]] || fatal "secrets file $SECRETS_FILE is not mounted (expected bind mount of /etc/ralph/ib-gateway.secrets)"

# Owner and mode as seen through the bind mount (mounts keep host uid/mode).
stat_out="$(stat -c '%u %a' "$SECRETS_FILE" 2>/dev/null)" || fatal "cannot stat $SECRETS_FILE"
owner_uid="${stat_out%% *}"
mode="${stat_out##* }"
[[ "$owner_uid" == "$EXPECTED_OWNER_UID" ]] || fatal "$SECRETS_FILE is owned by uid $owner_uid, expected $EXPECTED_OWNER_UID"
# No group/other permission bits at all (0400 or 0600).
if (( (8#$mode & 8#077) != 0 )); then
    fatal "$SECRETS_FILE has mode $mode; it must not be group/other accessible (use 0400)"
fi

if [[ -r "$SECRETS_FILE" ]]; then
    content="$(cat -- "$SECRETS_FILE")" || fatal "cannot read $SECRETS_FILE"
else
    content="$(sudo -n cat -- "$SECRETS_FILE")" || fatal "cannot read $SECRETS_FILE (sudo cat failed)"
fi

declare -A seen=()
lineno=0
while IFS= read -r line || [[ -n "$line" ]]; do
    lineno=$((lineno + 1))
    line="${line%$'\r'}"
    line="${line#"${line%%[![:space:]]*}"}"
    [[ -z "$line" || "$line" == \#* ]] && continue
    [[ "$line" == *=* ]] || fatal "$SECRETS_FILE line $lineno: no '=' (expected KEY=value)"
    key="${line%%=*}"
    value="${line#*=}"
    [[ "$key" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] || fatal "$SECRETS_FILE line $lineno: invalid key name"
    [[ -z "${seen[$key]:-}" ]] || fatal "$SECRETS_FILE line $lineno: duplicate key $key"
    seen[$key]=1
    export "$key=$value"
done <<< "$content"
unset content line value

missing=()
for key in "${REQUIRED_KEYS[@]}"; do
    [[ -n "${!key:-}" ]] || missing+=("$key")
done
[[ "${#missing[@]}" -eq 0 ]] || fatal "$SECRETS_FILE is missing required non-empty key(s): ${missing[*]}"

printf 'ralph-entrypoint: loaded %d secret key(s) from %s; starting %s\n' "${#seen[@]}" "$SECRETS_FILE" "$MANAGER" >&2
exec "$MANAGER"
