#!/usr/bin/env bash
# nt_csv_hop_status.sh — locate a NinjaTrader Grid CSV across the four bridge hops.
# Runs on the Mac. stdout is deliberately one JSON object for automation.

set -uo pipefail

DATE="${1:-$(date -u +%Y-%m-%d)}"
if [[ ! "$DATE" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]]; then
  echo "ERROR: date must be YYYY-MM-DD" >&2
  exit 2
fi

SSH="${SSH_BIN:-ssh}"
JQ="${JQ_BIN:-jq}"
WINDOWS_HOST="${NT_CSV_WINDOWS_HOST:-nt-windows}"
WINDOWS_HOP1_DIR="${NT_CSV_WINDOWS_HOP1_DIR:-C:\\backtests}"
WINDOWS_HOP2_DIR="${NT_CSV_WINDOWS_HOP2_DIR:-%USERPROFILE%\\Documents\\backtests}"
LOCAL_DIR="${NT_CSV_LOCAL_DIR:-$HOME/live/ninjatrader/backtests}"
DEST_HOST="${NT_CSV_DEST_HOST:-ralph-live}"
REMOTE_DIR="${NT_CSV_REMOTE_DIR:-live/ninjatrader/backtests}"

command -v "$JQ" >/dev/null 2>&1 || { echo "ERROR: jq is required" >&2; exit 2; }
if [[ ! "$WINDOWS_HOST" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ || ! "$DEST_HOST" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]]; then
  echo "ERROR: NT CSV SSH hosts must be safe host aliases" >&2
  exit 2
fi
if [[ -z "$REMOTE_DIR" || "$REMOTE_DIR" == /* || "$REMOTE_DIR" == *..* || ! "$REMOTE_DIR" =~ ^[A-Za-z0-9._/-]+$ ]]; then
  echo "ERROR: NT_CSV_REMOTE_DIR must be a safe relative path" >&2
  exit 2
fi

SCAN_NEWEST=null
SCAN_TARGET=false
SCAN_BASENAMES='[]'

is_nt_grid_basename() {
  local name="$1"
  [[ "$name" =~ ^NinjaTrader\ Grid\ [0-9]{4}-[0-9]{2}-[0-9]{2}\ (0[1-9]|1[0-2])-[0-5][0-9]\ (AM|PM)\.csv$ ]]
}

time_sort_record() {
  local name="$1" hour minute meridiem hour24
  if [[ ! "$name" =~ ^NinjaTrader\ Grid\ [0-9]{4}-[0-9]{2}-[0-9]{2}\ (0[1-9]|1[0-2])-([0-5][0-9])\ (AM|PM)\.csv$ ]]; then
    return 1
  fi
  hour="${BASH_REMATCH[1]}"
  minute="${BASH_REMATCH[2]}"
  meridiem="${BASH_REMATCH[3]}"
  hour24=$((10#$hour))
  if [[ "$meridiem" == AM && "$hour24" -eq 12 ]]; then
    hour24=0
  elif [[ "$meridiem" == PM && "$hour24" -ne 12 ]]; then
    hour24=$((hour24 + 12))
  fi
  # The numeric 24-hour key makes 12 AM → 00:xx and 12 PM → 12:xx;
  # basename is the stable deterministic tie-breaker.
  printf '%02d%02d\t%s\n' "$hour24" "$((10#$minute))" "$name"
}

scan_names() {
  local names="$1" name embedded newest="" target=false json record
  local -a matches=()
  while IFS= read -r name; do
    # PowerShell 5.1 emits CRLF over SSH. Remove only its terminal CR; leave
    # ordinary Linux/macOS LF input and all other filename bytes unchanged.
    name="${name%$'\r'}"
    is_nt_grid_basename "$name" || continue
    if [[ "$name" =~ ^NinjaTrader\ Grid\ ([0-9]{4}-[0-9]{2}-[0-9]{2})\  ]]; then
      embedded="${BASH_REMATCH[1]}"
      [[ -z "$newest" || "$embedded" > "$newest" ]] && newest="$embedded"
      if [[ "$embedded" == "$DATE" ]]; then
        target=true
        record="$(time_sort_record "$name")" || continue
        matches+=("$record")
      fi
    fi
  done <<< "$names"

  if ((${#matches[@]})); then
    # A Windows directory listing has no ordering contract. Sort by canonical
    # filename time, then basename, so every consumer sees the same order.
    json="$(printf '%s\n' "${matches[@]}" | LC_ALL=C sort -t $'\t' -k1,1n -k2,2 | cut -f2- | "$JQ" -R . | "$JQ" -s .)" || return 1
  else
    json='[]'
  fi
  SCAN_NEWEST="${newest:-null}"
  SCAN_TARGET="$target"
  SCAN_BASENAMES="$json"
}

scan_local_dir() {
  local dir="$1" path names=""
  if [[ ! -d "$dir" || ! -r "$dir" || ! -x "$dir" ]]; then
    echo "nt-csv-hop-status: directory unavailable: $dir" >&2
    return 1
  fi
  for path in "$dir"/NinjaTrader\ Grid\ *.csv; do
    [[ -f "$path" ]] || continue
    names+="${path##*/}"$'\n'
  done
  scan_names "$names"
}

ps_literal() {
  local value="$1"
  value="${value//\'/\'\'}"
  printf '%s' "$value"
}

scan_windows_dir() {
  local path="$1" escaped raw command
  escaped="$(ps_literal "$path")"
  # Windows OpenSSH uses PowerShell 5.1 as its default shell. Send one raw
  # PowerShell command argument: reconstructed multi-argv `powershell ...
  # -Command & { ... }` is rejected because its bare ampersand is invalid.
  command="\$ErrorActionPreference = 'Stop'; \$dir = '$escaped'; \$profilePrefix = '%USERPROFILE%'; if (\$dir.StartsWith(\$profilePrefix)) { \$dir = \$env:USERPROFILE + \$dir.Substring(\$profilePrefix.Length) }; if (Test-Path -LiteralPath \$dir -PathType Container) { Get-ChildItem -LiteralPath \$dir -File -Filter 'NinjaTrader Grid *.csv' | ForEach-Object { \$_.Name } }"
  if ! raw="$("$SSH" "$WINDOWS_HOST" "$command" 2>&1)"; then
    echo "nt-csv-hop-status: Windows probe failed/unreachable for $path: $raw" >&2
    return 1
  fi
  scan_names "$raw"
}

scan_remote_dir() {
  local raw remote_script
  remote_script='set -euo pipefail
dir="$1"
find "$dir" -maxdepth 1 -type f -name "NinjaTrader Grid *.csv" -print |
while IFS= read -r path; do
  printf "%s\n" "${path##*/}"
done'
  if ! raw="$(printf '%s\n' "$remote_script" | "$SSH" "$DEST_HOST" bash -s -- "$REMOTE_DIR" 2>&1)"; then
    echo "nt-csv-hop-status: ralph-live SSH failed: $raw" >&2
    return 1
  fi
  scan_names "$raw"
}

hop1=''
hop2=''
hop3=''
hop4=''
hop1_target=false hop2_target=false hop3_target=false hop4_target=false
hop1_names='[]' hop2_names='[]' hop3_names='[]' hop4_names='[]'

if scan_windows_dir "$WINDOWS_HOP1_DIR"; then
  hop1="$SCAN_NEWEST"; hop1_target="$SCAN_TARGET"; hop1_names="$SCAN_BASENAMES"
  if scan_windows_dir "$WINDOWS_HOP2_DIR"; then
    hop2="$SCAN_NEWEST"; hop2_target="$SCAN_TARGET"; hop2_names="$SCAN_BASENAMES"
  else
    # Hop1 completed successfully; keep that evidence so recovery can fetch it.
    hop2=hop_unreachable; hop2_target=false; hop2_names='[]'
  fi
else
  hop1=hop_unreachable; hop2=hop_unreachable
fi
if scan_local_dir "$LOCAL_DIR"; then
  hop3="$SCAN_NEWEST"; hop3_target="$SCAN_TARGET"; hop3_names="$SCAN_BASENAMES"
else
  hop3=hop_unreachable; hop3_target=false; hop3_names='[]'
fi
if scan_remote_dir; then
  hop4="$SCAN_NEWEST"; hop4_target="$SCAN_TARGET"; hop4_names="$SCAN_BASENAMES"
else
  hop4=hop_unreachable
fi

first_missing=none
if [[ "$hop1" == hop_unreachable ]]; then
  first_missing=hop1:hop_unreachable
elif [[ "$hop1_target" != true ]]; then
  first_missing=hop1:windows-export
elif [[ "$hop2" == hop_unreachable ]]; then
  first_missing=hop2:hop_unreachable
elif [[ "$hop2_target" != true ]]; then
  first_missing=hop2:windows-copy-task
elif [[ "$hop3" == hop_unreachable ]]; then
  first_missing=hop3:hop_unreachable
elif [[ "$hop3_target" != true ]]; then
  first_missing=hop3:syncthing-mac
elif [[ "$hop4" == hop_unreachable ]]; then
  first_missing=hop4:hop_unreachable
elif [[ "$hop4_target" != true ]]; then
  first_missing=hop4:ralph-live-bridge
fi

"$JQ" -cn \
  --arg date "$DATE" \
  --arg hop1 "$hop1" --arg hop2 "$hop2" --arg hop3 "$hop3" --arg hop4 "$hop4" \
  --argjson hop1_target_present "$hop1_target" --argjson hop2_target_present "$hop2_target" \
  --argjson hop3_target_present "$hop3_target" --argjson hop4_target_present "$hop4_target" \
  --argjson hop1_matching_basenames "$hop1_names" --argjson hop2_matching_basenames "$hop2_names" \
  --argjson hop3_matching_basenames "$hop3_names" --argjson hop4_matching_basenames "$hop4_names" \
  --arg first_missing "$first_missing" \
  '{date:$date, hop1:($hop1 | if . == "null" then null else . end), hop2:($hop2 | if . == "null" then null else . end), hop3:($hop3 | if . == "null" then null else . end), hop4:($hop4 | if . == "null" then null else . end), hop1_target_present:$hop1_target_present, hop2_target_present:$hop2_target_present, hop3_target_present:$hop3_target_present, hop4_target_present:$hop4_target_present, hop1_matching_basenames:$hop1_matching_basenames, hop2_matching_basenames:$hop2_matching_basenames, hop3_matching_basenames:$hop3_matching_basenames, hop4_matching_basenames:$hop4_matching_basenames, first_missing:$first_missing}'
