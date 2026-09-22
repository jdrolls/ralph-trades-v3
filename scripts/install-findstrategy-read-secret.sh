#!/usr/bin/env bash
# Install the scoped FindStrategy read bearer into the API and dashboard user units.
# The secret is read from stdin so it never appears in command-line arguments.
#
# Usage:
#   openssl rand -hex 32 | ./scripts/install-findstrategy-read-secret.sh
#   openssl rand -hex 32 | ./scripts/install-findstrategy-read-secret.sh --check

set -euo pipefail

usage() {
  printf 'Usage: %s [--check] < secret-on-stdin\n' "${0##*/}" >&2
}

check_mode=0
case "${1:-}" in
  '') ;;
  --check) check_mode=1 ;;
  *)
    usage
    exit 64
    ;;
esac

if ! IFS= read -r secret || [[ -z "$secret" ]]; then
  printf 'FATAL: read RALPH_FINDSTRATEGY_READ_SECRET from protected stdin.\n' >&2
  exit 1
fi
if [[ ! "$secret" =~ ^[[:xdigit:]]{32,}$ ]]; then
  printf 'FATAL: RALPH_FINDSTRATEGY_READ_SECRET must be 32+ hexadecimal characters.\n' >&2
  exit 1
fi

ssh_command="${RALPH_FINDSTRATEGY_READ_SECRET_SSH:-ssh}"
ssh_host="${RALPH_LIVE_SSH_HOST:-ralph-live}"

# The first stdin line is consumed on the remote side before the remote script
# starts. The secret is then inherited only as a process environment variable;
# it is never interpolated into the SSH command or emitted by this script.
{
  printf '%s\n' "$secret"
  cat <<'REMOTE'
set -euo pipefail

secret="${SECRET:?secret was not received over protected stdin}"
api_unit="$HOME/.config/systemd/user/ralph-api.service"
dashboard_unit="$HOME/.config/systemd/user/ralph-dashboard.service"
check_mode="${CHECK_MODE:?missing check mode}"
units=("$api_unit" "$dashboard_unit")

for unit in "${units[@]}"; do
  if [[ ! -f "$unit" ]]; then
    printf 'FATAL: required user unit not found: %s\n' "$unit" >&2
    exit 1
  fi
  service_sections="$(awk '$0 == "[Service]" { count++ } END { print count + 0 }' "$unit")"
  if [[ "$service_sections" != '1' ]]; then
    printf 'FATAL: user unit must contain exactly one [Service] section: %s\n' "$unit" >&2
    exit 1
  fi
done

# Return success only when the unit has exactly one matching directive. awk
# reads the protected secret from its environment rather than an argv value.
unit_is_in_sync() {
  local unit="$1"
  awk '
    BEGIN { target = "Environment=RALPH_FINDSTRATEGY_READ_SECRET=" ENVIRON["SECRET"]; count = 0; matches = 0 }
    /^Environment=RALPH_FINDSTRATEGY_READ_SECRET=/ { count++; if ($0 == target) matches++ }
    END { exit !(count == 1 && matches == 1) }
  ' "$unit"
}

if unit_is_in_sync "$api_unit" && unit_is_in_sync "$dashboard_unit"; then
  printf 'FindStrategy read secret is already in sync across API and dashboard units.\n'
  exit 0
fi

if [[ "$check_mode" == '1' ]]; then
  printf 'DRIFT: FindStrategy read secret is missing, stale, or duplicated in an API/dashboard unit.\n' >&2
  exit 1
fi

# Make replacements beside their units so mv is atomic. The restrictive umask
# and cleanup trap prevent secret-bearing temporary files from persisting.
umask 077
tmp_units=()
cleanup() { rm -f -- "${tmp_units[@]}"; }
trap cleanup EXIT HUP INT TERM
for unit in "${units[@]}"; do
  tmp_unit="$(mktemp "${unit}.tmp.XXXXXX")"
  tmp_units+=("$tmp_unit")
  chmod --reference="$unit" "$tmp_unit"
  if ! awk '
    BEGIN { inserted = 0; service = 0; directive = "Environment=RALPH_FINDSTRATEGY_READ_SECRET=" ENVIRON["SECRET"] }
    /^\[Service\]$/ { service = 1; print; print directive; inserted = 1; next }
    /^Environment=RALPH_FINDSTRATEGY_READ_SECRET=/ { next }
    { print }
    END { exit !(service && inserted) }
  ' "$unit" > "$tmp_unit"; then
    printf 'FATAL: could not render replacement user unit.\n' >&2
    exit 1
  fi
done
for index in "${!units[@]}"; do mv -f -- "${tmp_units[$index]}" "${units[$index]}"; done
trap - EXIT HUP INT TERM
systemctl --user daemon-reload
systemctl --user restart ralph-api.service
# Next middleware inlines server environment at build time. Rebuild through the
# canonical deploy script so a rotation cannot leave dashboard proxy requests
# carrying the prior scoped bearer.
bash "$HOME/live/ralph-trades-v3/deploy-dashboard.sh"
printf 'Updated RALPH_FINDSTRATEGY_READ_SECRET in API and dashboard units, restarted the API, and rebuilt the dashboard.\n'
REMOTE
} | "$ssh_command" "$ssh_host" "bash -c 'IFS= read -r SECRET; export SECRET; export CHECK_MODE=$check_mode; exec bash -s'"
