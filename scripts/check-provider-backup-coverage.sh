#!/usr/bin/env bash
# Read-only probe: are provider disk snapshots configured on this box? (#1707)
#
# missing-on-box is the honest verdict when no snapshot API/credentials exist
# here AND archive_mode is off/unknown. Never claims "no snapshots exist at the
# provider" without an API check.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
HOSTNAME_VAL="$(hostname -f 2>/dev/null || hostname)"
SYS_VENDOR=""
[[ -r /sys/class/dmi/id/sys_vendor ]] && SYS_VENDOR="$(tr -d '\0' < /sys/class/dmi/id/sys_vendor | head -1)"
CLOUD_INIT=""
if command -v cloud-init >/dev/null 2>&1; then
    CLOUD_INIT="$(cloud-init query ds 2>/dev/null || cloud-init query v1.datasource 2>/dev/null || echo "")"
fi

ARCHIVE_MODE="skipped"
if [[ "${RALPH_DB_LOCAL:-0}" == "1" ]]; then
    PGHOST="${RALPH_BACKUP_PGHOST:-localhost}"
    PGUSER="${RALPH_BACKUP_PGUSER:-ralph}"
    PGDATABASE="${RALPH_BACKUP_PGDATABASE:-ralph}"
    export PGPASSWORD="${RALPH_BACKUP_PGPASSWORD:-ralph}"
    PSQL_BIN="${RALPH_BACKUP_PSQL:-psql}"
    ARCHIVE_MODE="$($PSQL_BIN -h "$PGHOST" -U "$PGUSER" -d "$PGDATABASE" -tAc 'SHOW archive_mode' 2>/dev/null | tr -d '[:space:]' || true)"
    [[ -n "$ARCHIVE_MODE" ]] || ARCHIVE_MODE="unknown"
fi

OVH_CLI=0
command -v ovh-cli >/dev/null 2>&1 && OVH_CLI=1
command -v ovh >/dev/null 2>&1 && OVH_CLI=1
OPENSTACK_CLI=0
command -v openstack >/dev/null 2>&1 && OPENSTACK_CLI=1

OVH_DOTFILES=0
shopt -s nullglob
for f in "$HOME"/.ovh "$HOME"/.ovh.conf "$HOME"/.ovh-cli "$HOME"/.config/ovh "$HOME"/.config/ovh-cli; do
    [[ -e "$f" ]] && OVH_DOTFILES=1
done
shopt -u nullglob

OVH_ENV_KEYS=()
while IFS= read -r key; do
    [[ -n "$key" ]] && OVH_ENV_KEYS+=("$key")
done < <(env | awk -F= '/^OVH_/ { print $1 }' | sort)

SNAPSHOT_API_OK=0
SNAPSHOT_API_NOTE=""
if [[ "$OVH_CLI" -eq 1 ]]; then
    # A successful snapshot API is the only path to "configured". Do not print secrets.
    if command -v ovh-cli >/dev/null 2>&1 && ovh-cli cloud project snapshot list >/dev/null 2>&1; then
        SNAPSHOT_API_OK=1
        SNAPSHOT_API_NOTE="ovh-cli cloud project snapshot list succeeded"
    elif command -v ovh >/dev/null 2>&1 && ovh cloud project snapshot list >/dev/null 2>&1; then
        SNAPSHOT_API_OK=1
        SNAPSHOT_API_NOTE="ovh cloud project snapshot list succeeded"
    else
        SNAPSHOT_API_NOTE="ovh CLI present but snapshot list did not succeed"
    fi
elif [[ "$OPENSTACK_CLI" -eq 1 ]]; then
    if openstack volume snapshot list >/dev/null 2>&1; then
        SNAPSHOT_API_OK=1
        SNAPSHOT_API_NOTE="openstack volume snapshot list succeeded"
    else
        SNAPSHOT_API_NOTE="openstack CLI present but snapshot list did not succeed"
    fi
fi

HAS_CREDS=0
if [[ "$OVH_CLI" -eq 1 || "$OPENSTACK_CLI" -eq 1 || "$OVH_DOTFILES" -eq 1 || ${#OVH_ENV_KEYS[@]} -gt 0 ]]; then
    HAS_CREDS=1
fi

VERDICT="missing-on-box"
if [[ "$SNAPSHOT_API_OK" -eq 1 ]]; then
    VERDICT="configured"
elif [[ "$HAS_CREDS" -eq 1 ]]; then
    # Credentials exist but no successful API check — do not claim snapshots missing at provider.
    VERDICT="credentials-present-api-unconfirmed"
fi

python3 - "$HOSTNAME_VAL" "$SYS_VENDOR" "$CLOUD_INIT" "$ARCHIVE_MODE" \
    "$OVH_CLI" "$OPENSTACK_CLI" "$OVH_DOTFILES" "$VERDICT" "$SNAPSHOT_API_NOTE" \
    "${OVH_ENV_KEYS[@]+"${OVH_ENV_KEYS[@]}"}" <<'PY'
import json, sys
args = sys.argv[1:]
hostname, sys_vendor, cloud_init, archive_mode, ovh_cli, openstack_cli, ovh_dotfiles, verdict, note = args[:9]
env_keys = args[9:]
doc = {
    "hostname": hostname,
    "sys_vendor": sys_vendor or None,
    "cloud_init": cloud_init or None,
    "archive_mode": archive_mode,
    "ovh_cli": ovh_cli == "1",
    "openstack_cli": openstack_cli == "1",
    "ovh_dotfiles": ovh_dotfiles == "1",
    "ovh_env_keys": env_keys,
    "provider_snapshots": verdict,
    "snapshot_api_note": note or None,
}
print(json.dumps(doc, indent=2))
PY
exit 0
