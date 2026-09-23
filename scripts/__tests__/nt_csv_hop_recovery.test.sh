#!/usr/bin/env bash
# End-to-end stub harness for issue #981.  No network or real host files.

set -uo pipefail

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
PROBE="$ROOT/scripts/nt_csv_hop_status.sh"
RECOVER="$ROOT/scripts/run_nt_csv_recheck.sh"
PASS=0 FAIL=0
ok() { echo "  ✓ $1"; PASS=$((PASS + 1)); }
bad() { echo "  ✗ $1"; FAIL=$((FAIL + 1)); }
expect() { if "$@"; then ok "$1"; else bad "$1"; fi; }

# The CI container mounts /tmp noexec; keep executable stubs beneath the repo.
WORK="$(mktemp -d "$ROOT/.nt-csv-recovery-test.XXXXXX")"
trap 'rm -rf "$WORK"' EXIT
BIN="$WORK/bin"; mkdir -p "$BIN"

cat > "$BIN/ssh" <<'STUB'
#!/usr/bin/env bash
host="$1"; shift
if [[ "$host" == nt-windows ]]; then
  [[ "${WINDOWS_SSH_FAIL:-0}" == 1 ]] && exit 255
  # Windows OpenSSH must receive exactly one raw PowerShell command. This
  # rejects the prior multi-argv `powershell ... -Command & { ... }` form.
  [[ $# -eq 1 ]] || { echo 'expected one raw PowerShell command argument' >&2; exit 64; }
  command="$1"
  [[ "$command" == *'Test-Path -LiteralPath $dir -PathType Container'* && "$command" == *'Get-ChildItem'* && "$command" != *'powershell '* && "$command" != *'-Command'* && "$command" != *'& {'* ]] || {
    echo 'invalid raw PowerShell command shape' >&2
    exit 64
  }
  [[ "$command" == *'Substring($profilePrefix.Length)'* && "$command" != *'Substring(13)'* ]] || {
    echo 'PowerShell USERPROFILE prefix length must be computed' >&2
    exit 64
  }
  [[ -n "${WINDOWS_COMMAND_LOG:-}" ]] && printf '%s\n' "$command" >> "$WINDOWS_COMMAND_LOG"
  case "$command" in
    *"$NT_CSV_WINDOWS_HOP1_DIR"*)
      [[ "${WINDOWS_HOP1_MISSING_DIR:-0}" == 1 ]] || printf '%s\n' "${HOP1_NAMES:-}"
      ;;
    *)
      [[ "${WINDOWS_HOP2_FAIL:-0}" == 1 ]] && { echo 'hop2 transport failed' >&2; exit 255; }
      [[ "${WINDOWS_HOP2_MISSING_DIR:-0}" == 1 ]] || printf '%s\n' "${HOP2_NAMES:-}"
      ;;
  esac
else
  [[ "${RALPH_SSH_FAIL:-0}" == 1 ]] && exit 255
  if [[ $# -eq 5 && "$1" == bash && "$2" == -s && "$3" == -- ]]; then
    # OpenSSH joins argv into a remote shell command. Model the important
    # semantic here: an unsafe ~/ argument would arrive expanded, not literal.
    remote_arg="$4"
    [[ "$remote_arg" == \~/* ]] && remote_arg="/home/ubuntu/${remote_arg#\~/}"
    [[ "$host" == "${REMOTE_RECHECK_EXPECTED_HOST:-ralph-live}" && "$remote_arg" == "${REMOTE_RECHECK_EXPECTED_PATH:-live/ralph-trades-v3/scripts/run_nt_csv_recheck.sh}" && "$5" == "${REMOTE_RECHECK_EXPECTED_DATE:-2026-07-10}" ]] || {
      echo 'unexpected production remote recheck argv' >&2
      exit 66
    }
    remote_script="$(cat)"
    [[ "$remote_script" == *'case "$rel" in'* && "$remote_script" == *'exec bash "$HOME/$rel" "$2"'* ]] || {
      echo 'production remote recheck must validate and HOME-anchor a relative path' >&2
      exit 66
    }
    [[ -n "${REMOTE_RECHECK_LOG_DIR:-}" ]] && {
      printf '%s\n' "$host" > "$REMOTE_RECHECK_LOG_DIR/host"
      printf '%s\n' "$@" > "$REMOTE_RECHECK_LOG_DIR/argv"
      printf '%s\n' "$remote_script" > "$REMOTE_RECHECK_LOG_DIR/stdin"
    }
    echo 'remote recheck diagnostic'
    echo 'AUDIT_CSV_RECHECK=present phantom=0 race=0 collisions=0'
    exit 0
  fi
  # The stdin program must avoid the malformed `find ... -exec ... \\;` form.
  [[ $# -eq 4 && "$1" == bash && "$2" == -s && "$3" == -- ]] || {
    echo 'unexpected ralph-live remote invocation' >&2
    exit 65
  }
  remote_script="$(cat)"
  [[ "$remote_script" == *'set -euo pipefail'* && "$remote_script" != *'-exec'* && "$remote_script" == *' -print'* && "$remote_script" == *'${path##*/}'* ]] || {
    echo 'unsafe ralph-live find program' >&2
    exit 65
  }
  [[ -n "${RALPH_REMOTE_SCRIPT_LOG:-}" ]] && printf '%s\n' "$remote_script" > "$RALPH_REMOTE_SCRIPT_LOG"
  [[ "${RALPH_REMOTE_FIND_FAIL:-0}" == 1 ]] && { echo 'find: remote directory unavailable' >&2; exit 1; }
  printf '%s\n' "${HOP4_NAMES:-}"
fi
STUB
chmod +x "$BIN/ssh"

probe() {
  local hop1="$1" hop2="$2" hop3="$3" hop4="$4" extra="${5:-}"
  local localdir="$WORK/local-$RANDOM"; mkdir -p "$localdir"
  [[ -n "$hop3" ]] && : > "$localdir/$hop3"
  env HOP1_NAMES="$hop1" HOP2_NAMES="$hop2" HOP4_NAMES="$hop4" \
      NT_CSV_LOCAL_DIR="$localdir" NT_CSV_REMOTE_DIR="remote" \
      NT_CSV_WINDOWS_HOP1_DIR="hop1-dir" NT_CSV_WINDOWS_HOP2_DIR="hop2-dir" \
      SSH_BIN="$BIN/ssh" $extra bash "$PROBE" 2026-07-10
}

assert_first_missing() {
  local want="$1"; shift
  local output rc
  output="$(probe "$@" 2>"$WORK/probe.err")"; rc=$?
  [[ $rc -eq 0 ]] && [[ "$(printf '%s' "$output" | jq -r .first_missing)" == "$want" ]]
}

echo "PROBE: first missing hop classification"
assert_first_missing hop1:windows-export '' 'NinjaTrader Grid 2026-07-10 04-05 PM.csv' 'NinjaTrader Grid 2026-07-10 04-05 PM.csv' 'NinjaTrader Grid 2026-07-10 04-05 PM.csv' && ok hop1 || bad hop1
assert_first_missing hop2:windows-copy-task 'NinjaTrader Grid 2026-07-10 04-05 PM.csv' '' 'NinjaTrader Grid 2026-07-10 04-05 PM.csv' 'NinjaTrader Grid 2026-07-10 04-05 PM.csv' && ok hop2 || bad hop2
assert_first_missing hop3:syncthing-mac 'NinjaTrader Grid 2026-07-10 04-05 PM.csv' 'NinjaTrader Grid 2026-07-10 04-05 PM.csv' '' 'NinjaTrader Grid 2026-07-10 04-05 PM.csv' && ok hop3 || bad hop3
assert_first_missing hop4:ralph-live-bridge 'NinjaTrader Grid 2026-07-10 04-05 PM.csv' 'NinjaTrader Grid 2026-07-10 04-05 PM.csv' 'NinjaTrader Grid 2026-07-10 04-05 PM.csv' '' && ok hop4 || bad hop4
assert_first_missing none 'NinjaTrader Grid 2026-07-10 04-05 PM.csv' 'NinjaTrader Grid 2026-07-10 04-05 PM.csv' 'NinjaTrader Grid 2026-07-10 04-05 PM.csv' 'NinjaTrader Grid 2026-07-10 04-05 PM.csv' && ok all-present || bad all-present
assert_first_missing hop1:hop_unreachable '' '' '' '' 'WINDOWS_SSH_FAIL=1' && ok windows-unreachable || bad windows-unreachable
assert_first_missing hop4:hop_unreachable 'NinjaTrader Grid 2026-07-10 04-05 PM.csv' 'NinjaTrader Grid 2026-07-10 04-05 PM.csv' 'NinjaTrader Grid 2026-07-10 04-05 PM.csv' '' 'RALPH_SSH_FAIL=1' && ok ralph-unreachable || bad ralph-unreachable
remote_find_json="$(probe 'NinjaTrader Grid 2026-07-10 04-05 PM.csv' 'NinjaTrader Grid 2026-07-10 04-05 PM.csv' 'NinjaTrader Grid 2026-07-10 04-05 PM.csv' '' 'RALPH_REMOTE_FIND_FAIL=1' 2>"$WORK/remote-find.err")"; remote_find_rc=$?
[[ $remote_find_rc -eq 0 ]] && printf '%s' "$remote_find_json" | jq -e '.hop4 == "hop_unreachable" and .first_missing == "hop4:hop_unreachable"' >/dev/null && grep -Fq 'ralph-live SSH failed' "$WORK/remote-find.err" && ok ralph-find-failure-is-unreachable || bad ralph-find-failure-is-unreachable
assert_first_missing hop1:windows-export '' 'NinjaTrader Grid 2026-07-10 04-05 PM.csv' 'NinjaTrader Grid 2026-07-10 04-05 PM.csv' '' 'RALPH_SSH_FAIL=1' && ok earlier-miss-precedes-later-unreachable || bad earlier-miss-precedes-later-unreachable
hop2_failure_json="$(probe 'NinjaTrader Grid 2026-07-10 04-05 PM.csv' '' '' '' 'WINDOWS_HOP2_FAIL=1' 2>"$WORK/hop2-failure.err")"; hop2_failure_rc=$?
[[ $hop2_failure_rc -eq 0 ]] && printf '%s' "$hop2_failure_json" | jq -e '.hop1_target_present and (.hop1_matching_basenames == ["NinjaTrader Grid 2026-07-10 04-05 PM.csv"]) and .hop2 == "hop_unreachable" and .first_missing == "hop2:hop_unreachable"' >/dev/null && grep -Fq 'Windows probe failed/unreachable' "$WORK/hop2-failure.err" && ok hop2-failure-preserves-hop1-evidence || bad hop2-failure-preserves-hop1-evidence
assert_first_missing hop1:windows-export '' 'NinjaTrader Grid 2026-07-10 04-05 PM.csv' '' '' 'WINDOWS_HOP1_MISSING_DIR=1' && ok windows-missing-dir-is-empty-listing || bad windows-missing-dir-is-empty-listing
missing_local_json="$(env HOP1_NAMES='NinjaTrader Grid 2026-07-10 04-05 PM.csv' HOP2_NAMES='NinjaTrader Grid 2026-07-10 04-05 PM.csv' HOP4_NAMES='NinjaTrader Grid 2026-07-10 04-05 PM.csv' NT_CSV_LOCAL_DIR="$WORK/no-such-mac-dir" NT_CSV_REMOTE_DIR=remote NT_CSV_WINDOWS_HOP1_DIR=hop1-dir NT_CSV_WINDOWS_HOP2_DIR=hop2-dir SSH_BIN="$BIN/ssh" bash "$PROBE" 2026-07-10 2>"$WORK/missing-local.err")"; missing_local_rc=$?
[[ $missing_local_rc -eq 0 ]] && printf '%s' "$missing_local_json" | jq -e '.hop3 == "hop_unreachable" and .first_missing == "hop3:hop_unreachable"' >/dev/null && grep -Fq 'directory unavailable' "$WORK/missing-local.err" && ok missing-mac-dir-is-hop3-unreachable || bad missing-mac-dir-is-hop3-unreachable
unreadable_local="$WORK/unreadable-mac-dir"; mkdir -p "$unreadable_local"; chmod 000 "$unreadable_local"
unreadable_local_json="$(env HOP1_NAMES='NinjaTrader Grid 2026-07-10 04-05 PM.csv' HOP2_NAMES='NinjaTrader Grid 2026-07-10 04-05 PM.csv' HOP4_NAMES='NinjaTrader Grid 2026-07-10 04-05 PM.csv' NT_CSV_LOCAL_DIR="$unreadable_local" NT_CSV_REMOTE_DIR=remote NT_CSV_WINDOWS_HOP1_DIR=hop1-dir NT_CSV_WINDOWS_HOP2_DIR=hop2-dir SSH_BIN="$BIN/ssh" bash "$PROBE" 2026-07-10 2>"$WORK/unreadable-local.err")"; unreadable_local_rc=$?
chmod 700 "$unreadable_local"
[[ $unreadable_local_rc -eq 0 ]] && printf '%s' "$unreadable_local_json" | jq -e '.hop3 == "hop_unreachable" and .first_missing == "hop3:hop_unreachable"' >/dev/null && grep -Fq 'directory unavailable' "$WORK/unreadable-local.err" && ok unreadable-mac-dir-is-hop3-unreachable || bad unreadable-mac-dir-is-hop3-unreachable

echo "PROBE: PowerShell CRLF Windows names retain the target"
windows_crlf_names=$'NinjaTrader Grid 2026-07-09 04-05 PM.csv\r\nNinjaTrader Grid 2026-07-10 04-05 PM.csv\r'
json_crlf="$(probe "$windows_crlf_names" "$windows_crlf_names" 'NinjaTrader Grid 2026-07-10 04-05 PM.csv' 'NinjaTrader Grid 2026-07-10 04-05 PM.csv')"
printf '%s' "$json_crlf" | jq -e '.hop1_target_present and .hop2_target_present and .hop3_target_present and .hop4_target_present and .first_missing == "none"' >/dev/null && ok windows-crlf-target-present-all-hops || bad windows-crlf-target-present-all-hops

echo "PROBE: SSH invocation shapes reject the live-failed forms"
windows_command_log="$WORK/windows-commands"; : > "$windows_command_log"
ralph_remote_script_log="$WORK/ralph-remote-script"; : > "$ralph_remote_script_log"
WINDOWS_COMMAND_LOG="$windows_command_log" RALPH_REMOTE_SCRIPT_LOG="$ralph_remote_script_log" probe 'NinjaTrader Grid 2026-07-10 04-05 PM.csv' 'NinjaTrader Grid 2026-07-10 04-05 PM.csv' 'NinjaTrader Grid 2026-07-10 04-05 PM.csv' 'NinjaTrader Grid 2026-07-10 04-05 PM.csv' >/dev/null 2>&1
[[ "$(wc -l < "$windows_command_log")" -eq 2 ]] && ! grep -Eq 'powershell |-Command|& \{' "$windows_command_log" && ok windows-single-raw-powershell-command || bad windows-single-raw-powershell-command
! grep -Fq -- '-exec' "$ralph_remote_script_log" && grep -Fq -- '-print' "$ralph_remote_script_log" && grep -Fq '${path##*/}' "$ralph_remote_script_log" && ok ralph-find-print-basename-program || bad ralph-find-print-basename-program

echo "PROBE: matching basenames are target-only and recovery chooses the target"
history_names=$'NinjaTrader Grid 2026-07-09 04-05 PM.csv\nNinjaTrader Grid 2026-07-10 04-05 PM.csv\nNinjaTrader Grid 2026-07-11 04-05 PM.csv'
json_history="$(probe "$history_names" "$history_names" '' '')"
[[ "$(printf '%s' "$json_history" | jq -c .hop2_matching_basenames)" == '["NinjaTrader Grid 2026-07-10 04-05 PM.csv"]' ]] && ok target-only-basenames || bad target-only-basenames
same_day_names=$'NinjaTrader Grid 2026-07-10 01-00 PM.csv\nNinjaTrader Grid 2026-07-10 12-00 PM.csv\nNinjaTrader Grid 2026-07-10 11-59 AM.csv\nNinjaTrader Grid 2026-07-10 12-01 AM.csv\nNinjaTrader Grid 2026-07-10 00-30 AM.csv\nNinjaTrader Grid 2026-07-10 13-00 PM.csv\nNinjaTrader Grid 2026-07-10 12-60 PM.csv'
json_same_day="$(probe "$same_day_names" "$same_day_names" '' '')"
[[ "$(printf '%s' "$json_same_day" | jq -c .hop2_matching_basenames)" == '["NinjaTrader Grid 2026-07-10 12-01 AM.csv","NinjaTrader Grid 2026-07-10 11-59 AM.csv","NinjaTrader Grid 2026-07-10 12-00 PM.csv","NinjaTrader Grid 2026-07-10 01-00 PM.csv"]' ]] && ok target-basenames-sorted-chronologically-with-12am-pm || bad target-basenames-sorted-chronologically-with-12am-pm
invalid_remote_out="$(env NT_CSV_REMOTE_DIR='../unsafe path' SSH_BIN="$BIN/ssh" bash "$PROBE" 2026-07-10 2>&1)"; invalid_remote_rc=$?
[[ $invalid_remote_rc -eq 2 && "$invalid_remote_out" == *'safe relative path'* ]] && ok unsafe-remote-dir-rejected || bad unsafe-remote-dir-rejected
invalid_host_out="$(env NT_CSV_WINDOWS_HOST='nt-windows;uname' SSH_BIN="$BIN/ssh" bash "$PROBE" 2026-07-10 2>&1)"; invalid_host_rc=$?
[[ $invalid_host_rc -eq 2 && "$invalid_host_out" == *'safe host aliases'* ]] && ok unsafe-ssh-host-rejected || bad unsafe-ssh-host-rejected

cat > "$BIN/recheck" <<'STUB'
#!/usr/bin/env bash
n=0; [[ -f "$RECHECK_COUNT" ]] && n="$(cat "$RECHECK_COUNT")"
n=$((n + 1)); printf '%s' "$n" > "$RECHECK_COUNT"
[[ "${RECHECK_FAIL:-0}" == 1 ]] && exit 9
if [[ "${RECHECK_FIRST_PRESENT:-0}" == 1 ]]; then
  echo 'AUDIT_CSV_RECHECK=present phantom=0 race=0 collisions=0'
elif [[ "${RECHECK_PERSISTENCE_DEGRADED:-0}" == 1 ]]; then
  echo '  NT persistence reconciliation degraded: one ambiguous CSV execution'
  echo 'AUDIT_NT_PERSISTENCE_DEGRADED=true count=1'
  echo 'AUDIT_CSV_RECHECK=absent'
elif [[ $n -ge 2 && "${RECHECK_SECOND_ABSENT:-0}" != 1 ]]; then
  echo 'AUDIT_CSV_RECHECK=present phantom=0 race=0 collisions=0'
else
  echo 'AUDIT_CSV_RECHECK=absent'
fi
if [[ "${RECHECK_EXTRA_VERDICT:-0}" == 1 ]]; then
  echo 'AUDIT_CSV_RECHECK=unexpected'
fi
STUB
cat > "$BIN/hop-status" <<'STUB'
#!/usr/bin/env bash
printf 'bash-script\n' >> "$CALLS/hop-status"
printf '%s\n' "$HOP_JSON"
STUB
cat > "$BIN/scp" <<'STUB'
#!/usr/bin/env bash
[[ $# -eq 2 ]] || { echo 'scp must receive exactly source and destination argv' >&2; exit 64; }
source="$1"
# This is the known-good OpenSSH SFTP source argv. In particular, it rejects
# the old literal single quotes and unexpanded %USERPROFILE% form.
[[ "$source" == 'nt-windows:C:/backtests/NinjaTrader Grid 2026-07-10 04-05 PM.csv' || "$source" == 'nt-windows:C:/backtests/NinjaTrader Grid 2026-07-10 05-06 PM.csv' || "$source" == 'nt-windows:C:/Users/Administrator/Documents/backtests/NinjaTrader Grid 2026-07-10 04-05 PM.csv' || "$source" == 'nt-windows:C:/Users/Administrator/Documents/backtests/NinjaTrader Grid 2026-07-10 05-06 PM.csv' ]] &&
  [[ "$source" != *\'* && "$source" != *'%USERPROFILE%'* && "$source" != *\\* ]] || {
  echo "invalid SCP source argv: $source" >&2
  exit 64
}
printf '%s\n' "$source" >> "$CALLS/scp"
[[ "${SCP_FAIL:-0}" == 1 ]] && exit 8
: > "$2/${source##*/}"
STUB
cat > "$BIN/ship" <<'STUB'
#!/usr/bin/env bash
echo bash-script >> "$CALLS/ship"
printf 'selected=%s\n' "${NT_CSV_SELECTED_TARGET:-}" >> "$CALLS/ship"
[[ "${SHIP_FAIL:-0}" == 1 ]] && exit 7
exit 0
STUB
cat > "$BIN/notify" <<'STUB'
#!/usr/bin/env bash
[[ $# -eq 0 ]] || exit 9
[[ "${NOTIFY_FAIL:-0}" == 1 ]] && exit 8
cat >> "$CALLS/notify"
STUB
cat > "$BIN/gh" <<'STUB'
#!/usr/bin/env bash
if [[ "$2" == list ]]; then
  [[ "${GH_FAIL:-0}" == 1 ]] && exit 6
  [[ "$*" != *'--search'* && "$*" == *'--label audit-degraded'* && "$*" == *'--state all'* && "$*" == *'--json number,title'* && "$*" == *'--limit 1000'* ]] || {
    echo 'audit-degraded dedup must use bounded label listing without --search' >&2
    exit 64
  }
  printf '%s\n' "$*" >> "$CALLS/gh-list"
  printf '%s\n' "${GH_LIST_JSON:-[]}"
else
  [[ "${GH_FAIL:-0}" == 1 ]] && exit 6
  printf '%s\n' "$*" >> "$CALLS/gh"
  for arg in "$@"; do
    [[ -f "$arg" ]] && cp "$arg" "$CALLS/body"
  done
  echo https://example.test/issues/981
fi
STUB
chmod +x "$BIN/recheck" "$BIN/scp" "$BIN/ship" "$BIN/notify" "$BIN/gh"
# Leave the bash-script hop probe at 0644: recovery must invoke its seam via bash,
# rather than require an executable mode bit.
chmod 644 "$BIN/hop-status"

json_upstream='{"date":"2026-07-10","hop1":"2026-07-10","hop2":"2026-07-10","hop3":null,"hop4":null,"hop1_target_present":true,"hop2_target_present":true,"hop3_target_present":false,"hop4_target_present":false,"hop1_matching_basenames":["NinjaTrader Grid 2026-07-10 04-05 PM.csv"],"hop2_matching_basenames":["NinjaTrader Grid 2026-07-10 04-05 PM.csv"],"hop3_matching_basenames":[],"hop4_matching_basenames":[],"first_missing":"hop3:syncthing-mac"}'
json_hop1_only='{"date":"2026-07-10","hop1":"2026-07-10","hop2":null,"hop3":null,"hop4":null,"hop1_target_present":true,"hop2_target_present":false,"hop3_target_present":false,"hop4_target_present":false,"hop1_matching_basenames":["NinjaTrader Grid 2026-07-10 04-05 PM.csv"],"hop2_matching_basenames":[],"hop3_matching_basenames":[],"hop4_matching_basenames":[],"first_missing":"hop2:windows-copy-task"}'
json_hop2_unreachable_hop1_present='{"date":"2026-07-10","hop1":"2026-07-10","hop2":"hop_unreachable","hop3":null,"hop4":null,"hop1_target_present":true,"hop2_target_present":false,"hop3_target_present":false,"hop4_target_present":false,"hop1_matching_basenames":["NinjaTrader Grid 2026-07-10 04-05 PM.csv"],"hop2_matching_basenames":[],"hop3_matching_basenames":[],"hop4_matching_basenames":[],"first_missing":"hop2:hop_unreachable"}'
json_unreachable_no_source='{"date":"2026-07-10","hop1":"hop_unreachable","hop2":"hop_unreachable","hop3":null,"hop4":null,"hop1_target_present":false,"hop2_target_present":false,"hop3_target_present":false,"hop4_target_present":false,"hop1_matching_basenames":[],"hop2_matching_basenames":[],"hop3_matching_basenames":[],"hop4_matching_basenames":[],"first_missing":"hop1:hop_unreachable"}'
json_upstream_same_day='{"date":"2026-07-10","hop1":"2026-07-10","hop2":"2026-07-10","hop3":null,"hop4":null,"hop1_target_present":true,"hop2_target_present":true,"hop3_target_present":false,"hop4_target_present":false,"hop1_matching_basenames":["NinjaTrader Grid 2026-07-10 04-05 PM.csv","NinjaTrader Grid 2026-07-10 05-06 PM.csv"],"hop2_matching_basenames":["NinjaTrader Grid 2026-07-10 04-05 PM.csv","NinjaTrader Grid 2026-07-10 05-06 PM.csv"],"hop3_matching_basenames":[],"hop4_matching_basenames":[],"first_missing":"hop3:syncthing-mac"}'
json_absent='{"date":"2026-07-10","hop1":null,"hop2":null,"hop3":null,"hop4":null,"hop1_target_present":false,"hop2_target_present":false,"hop3_target_present":false,"hop4_target_present":false,"hop1_matching_basenames":[],"hop2_matching_basenames":[],"hop3_matching_basenames":[],"hop4_matching_basenames":[],"first_missing":"hop1:windows-export"}'

run_recover() {
  local localdir="$1" json="$2"; shift 2
  : > "$WORK/count"; rm -rf "$WORK/calls"; mkdir -p "$WORK/calls"
  env RECHECK_COUNT="$WORK/count" CALLS="$WORK/calls" HOP_JSON="$json" NT_CSV_LOCAL_DIR="$localdir" \
    NT_CSV_REMOTE_RECHECK_BIN="$BIN/recheck" NT_CSV_HOP_STATUS_BIN="$BIN/hop-status" \
    SCP_BIN="$BIN/scp" NT_CSV_SHIP_SCRIPT="$BIN/ship" NT_CSV_NOTIFY_BIN="$BIN/notify" GH_BIN="$BIN/gh" \
    "$@" bash "$RECOVER" --recover 2026-07-10
}

run_recover_production_remote() {
  local localdir="$1" logdir="$2"
  : > "$WORK/count"; rm -rf "$WORK/calls"; mkdir -p "$WORK/calls" "$logdir"
  env -u NT_CSV_REMOTE_RECHECK_BIN \
    RECHECK_COUNT="$WORK/count" CALLS="$WORK/calls" NT_CSV_LOCAL_DIR="$localdir" \
    SSH_BIN="$BIN/ssh" NT_CSV_HOP_STATUS_BIN="$BIN/hop-status" \
    SCP_BIN="$BIN/scp" NT_CSV_SHIP_SCRIPT="$BIN/ship" NT_CSV_NOTIFY_BIN="$BIN/notify" GH_BIN="$BIN/gh" \
    REMOTE_RECHECK_LOG_DIR="$logdir" \
    REMOTE_RECHECK_EXPECTED_HOST=ralph-live \
    REMOTE_RECHECK_EXPECTED_PATH='live/ralph-trades-v3/scripts/run_nt_csv_recheck.sh' \
    REMOTE_RECHECK_EXPECTED_DATE=2026-07-10 \
    bash "$RECOVER" --recover 2026-07-10
}

assert_one_verdict() {
  local output="$1" state="$2"
  [[ "$(grep -Ec '^AUDIT_CSV_RECHECK=(present|absent)([[:space:]]|$)' <<< "$output")" -eq 1 ]] &&
    grep -Eq "^AUDIT_CSV_RECHECK=${state}([[:space:]]|$)" <<< "$output"
}

echo "RECOVERY: production remote-recheck SSH path keeps argv/stdin contract"
localdir="$WORK/production-remote-local"; remote_log="$WORK/production-remote-log"; mkdir -p "$localdir"
out="$(run_recover_production_remote "$localdir" "$remote_log" 2>&1)"; rc=$?
[[ $rc -eq 0 && "$(cat "$remote_log/host")" == ralph-live ]] && ok production-remote-recheck-host || bad production-remote-recheck-host
[[ "$(tr '\n' ' ' < "$remote_log/argv")" == 'bash -s -- live/ralph-trades-v3/scripts/run_nt_csv_recheck.sh 2026-07-10 ' ]] && ok production-remote-recheck-argv-and-date || bad production-remote-recheck-argv-and-date
grep -Fq 'case "$rel" in' "$remote_log/stdin" && grep -Fq 'exec bash "$HOME/$rel" "$2"' "$remote_log/stdin" && ok production-remote-recheck-validates-relative-path || bad production-remote-recheck-validates-relative-path
assert_one_verdict "$out" present && ok production-remote-recheck-one-verdict || bad production-remote-recheck-one-verdict

echo "RECOVERY #2001: persistence degradation does not trigger bridge repair or delivery issue"
localdir="$WORK/persistence-degraded-local"; mkdir -p "$localdir"
out="$(run_recover "$localdir" "$json_absent" RECHECK_PERSISTENCE_DEGRADED=1 2>&1)"; rc=$?
if [[ $rc -eq 0 && "$out" == *'one ambiguous CSV execution'* && \
      "$out" == *'AUDIT_NT_PERSISTENCE_DEGRADED=true count=1'* && \
      "$out" == *'NT_CSV_PULL=skipped_persistence_degraded'* && \
      "$(cat "$WORK/count")" == 1 && ! -e "$WORK/calls/hop-status" && \
      ! -e "$WORK/calls/gh" ]] && assert_one_verdict "$out" absent; then
  ok recovery-persistence-degraded-skips-bridge
else
  bad recovery-persistence-degraded-skips-bridge
fi

echo "RECOVERY: mode-644 bash-script hop probe is invoked through bash"
chmod 644 "$BIN/hop-status"
localdir="$WORK/mode-644-hop-status"; mkdir -p "$localdir"
out="$(run_recover "$localdir" "$json_upstream" 2>&1)"; rc=$?
[[ $rc -eq 0 && "$(cat "$WORK/calls/hop-status")" == bash-script ]] && ok mode-644-hop-probe-via-bash || bad mode-644-hop-probe-via-bash

echo "RECOVERY: upstream present, Mac absent → fetch, ship, heal, notify; no GH"
localdir="$WORK/recovery-local"; mkdir -p "$localdir"
out="$(run_recover "$localdir" "$json_upstream" 2>&1)"; rc=$?
[[ $rc -eq 0 ]] && ok recovery-exit || bad recovery-exit
grep -Fq "NinjaTrader Grid 2026-07-10 04-05 PM.csv" "$WORK/calls/scp" && ok exact-scp-filename || bad exact-scp-filename
[[ "$(cat "$WORK/calls/scp")" == 'nt-windows:C:/Users/Administrator/Documents/backtests/NinjaTrader Grid 2026-07-10 04-05 PM.csv' ]] && ok scp-proven-forward-slash-source-argv || bad scp-proven-forward-slash-source-argv
grep -qx bash-script "$WORK/calls/ship" && ok ship-via-bash || bad ship-via-bash
grep -q 'AUDIT_CSV_SELF_HEALED=true' <<< "$out" && ok self-heal-marker || bad self-heal-marker
grep -Fqx 'NT CSV self-healed for 2026-07-10: recovered bridge input and restored the audit cross-reference.' "$WORK/calls/notify" && ok self-heal-notice-stdin || bad self-heal-notice-stdin
assert_one_verdict "$out" present && ok recovery-one-final-present || bad recovery-one-final-present
[[ ! -e "$WORK/calls/gh" ]] && ok no-gh-on-heal || bad no-gh-on-heal

echo "RECOVERY: hop1 fallback uses its separate forward-slash SCP default"
localdir="$WORK/recovery-hop1"; mkdir -p "$localdir"
out="$(run_recover "$localdir" "$json_hop1_only" 2>&1)"; rc=$?
[[ $rc -eq 0 && "$(cat "$WORK/calls/scp")" == 'nt-windows:C:/backtests/NinjaTrader Grid 2026-07-10 04-05 PM.csv' ]] && ok hop1-scp-forward-slash-source-argv || bad hop1-scp-forward-slash-source-argv

echo "RECOVERY: hop2 probe failure still falls back to preserved hop1 target"
localdir="$WORK/recovery-hop2-unreachable"; mkdir -p "$localdir"
out="$(run_recover "$localdir" "$json_hop2_unreachable_hop1_present" 2>&1)"; rc=$?
[[ $rc -eq 0 && "$(cat "$WORK/calls/scp")" == 'nt-windows:C:/backtests/NinjaTrader Grid 2026-07-10 04-05 PM.csv' ]] && ok hop2-unreachable-recovers-from-hop1 || bad hop2-unreachable-recovers-from-hop1

echo "RECOVERY: unreachable without a recoverable source is loud and never filed as genuine absence"
localdir="$WORK/recovery-unreachable"; mkdir -p "$localdir"
out="$(run_recover "$localdir" "$json_unreachable_no_source" 2>&1)"; rc=$?
[[ $rc -ne 0 && "$out" == *'remains indeterminate'* && ! -e "$WORK/calls/gh" ]] && ! grep -Eq '^AUDIT_CSV_RECHECK=' <<< "$out" && ok unreachable-not-degraded-issue || bad unreachable-not-degraded-issue

echo "RECOVERY: history around target → recovery fetches only the exact target basename"
localdir="$WORK/history-local"; mkdir -p "$localdir"
out="$(run_recover "$localdir" "$json_history" 2>&1)"; rc=$?
[[ $rc -eq 0 ]] && grep -Fq "NinjaTrader Grid 2026-07-10 04-05 PM.csv" "$WORK/calls/scp" && ! grep -Eq '2026-07-09|2026-07-11' "$WORK/calls/scp" && ok recovery-selects-target-amid-history || bad recovery-selects-target-amid-history

echo "RECOVERY: same-date exports → recovery fetches the chronologically latest filename"
localdir="$WORK/same-day-local"; mkdir -p "$localdir"
out="$(run_recover "$localdir" "$json_upstream_same_day" 2>&1)"; rc=$?
[[ $rc -eq 0 && "$(cat "$WORK/calls/scp")" == 'nt-windows:C:/Users/Administrator/Documents/backtests/NinjaTrader Grid 2026-07-10 05-06 PM.csv' ]] && ok recovery-selects-chronological-same-day-filename || bad recovery-selects-chronological-same-day-filename

echo "RECOVERY: Mac-local same-date files select the chronologically latest basename"
localdir="$WORK/local-same-day"; mkdir -p "$localdir"
: > "$localdir/NinjaTrader Grid 2026-07-10 12-01 AM.csv"
: > "$localdir/NinjaTrader Grid 2026-07-10 11-59 AM.csv"
: > "$localdir/NinjaTrader Grid 2026-07-10 12-00 PM.csv"
: > "$localdir/NinjaTrader Grid 2026-07-10 01-00 PM.csv"
out="$(run_recover "$localdir" "$json_absent" 2>&1)"; rc=$?
if [[ $rc -eq 0 && ! -e "$WORK/calls/scp" ]] && grep -qx bash-script "$WORK/calls/ship" && grep -qx 'selected=NinjaTrader Grid 2026-07-10 01-00 PM.csv' "$WORK/calls/ship" && assert_one_verdict "$out" present; then
  ok local-selects-chronological-same-day-filename
else
  bad local-selects-chronological-same-day-filename
fi

echo "RECOVERY: present on first check retains one original present verdict"
localdir="$WORK/present-local"; mkdir -p "$localdir"
out="$(run_recover "$localdir" "$json_absent" RECHECK_FIRST_PRESENT=1 2>&1)"; rc=$?
[[ $rc -eq 0 ]] && assert_one_verdict "$out" present && ! grep -q 'NT_CSV_HOP_STATUS=' <<< "$out" && ok first-present-one-verdict || bad first-present-one-verdict

echo "RECOVERY: true producer miss → one degraded issue whose body has exact JSON"
localdir="$WORK/absent-local"; mkdir -p "$localdir"
out="$(run_recover "$localdir" "$json_absent" 2>&1)"; rc=$?
[[ $rc -eq 0 ]] && ok absent-files-successfully || bad absent-files-successfully
[[ "$(wc -l < "$WORK/calls/gh" 2>/dev/null || echo 0)" -eq 1 ]] && ok issue-created-once || bad issue-created-once
[[ "$(cat "$WORK/calls/gh-list")" != *'--search'* ]] && ok degraded-dedup-does-not-use-gh-search || bad degraded-dedup-does-not-use-gh-search
grep -Fq "$json_absent" "$WORK/calls/body" && ok exact-json-in-body || bad exact-json-in-body
assert_one_verdict "$out" absent && grep -Fq "NT_CSV_HOP_STATUS=$json_absent" <<< "$out" && ok unresolved-one-absent-with-hop-status || bad unresolved-one-absent-with-hop-status

echo "RECOVERY: bounded label list deduplicates only the exact degraded title"
localdir="$WORK/exact-title-local"; mkdir -p "$localdir"
exact_title_json='[{"number":981,"title":"[Audit Degraded 2026-07-10] NT CSV cross-reference skipped"},{"number":982,"title":"[Audit Degraded 2026-07-10] NT CSV cross-reference skipped later"}]'
out="$(run_recover "$localdir" "$json_absent" "GH_LIST_JSON=$exact_title_json" 2>&1)"; rc=$?
[[ $rc -eq 0 && ! -e "$WORK/calls/gh" && "$out" == *'NT_CSV_DEGRADED_ISSUE_DEDUP=#981'* ]] && ok degraded-dedup-exact-title-with-jq || bad degraded-dedup-exact-title-with-jq

echo "RECOVERY: failed second recheck still emits one final absent verdict"
localdir="$WORK/second-absent-local"; mkdir -p "$localdir"
out="$(run_recover "$localdir" "$json_upstream" RECHECK_SECOND_ABSENT=1 2>&1)"; rc=$?
[[ $rc -eq 0 ]] && assert_one_verdict "$out" absent && grep -Fq "NT_CSV_HOP_STATUS=$json_upstream" <<< "$out" && ok second-absent-one-final-verdict || bad second-absent-one-final-verdict

echo "RECOVERY: SCP, ship, recheck, and GH failure variants are loud"
for failure in 'SCP_FAIL=1' 'SHIP_FAIL=1' 'RECHECK_FAIL=1'; do
  localdir="$WORK/fail-${failure%%=*}"; mkdir -p "$localdir"
  out="$(run_recover "$localdir" "$json_upstream" "$failure" 2>&1)"; rc=$?
  if [[ "$failure" == SCP_FAIL=1 ]]; then
    [[ $rc -ne 0 && "$out" == *'NT_CSV_FETCH_FORWARD=hop_unreachable source=hop2'* ]] && ! grep -Eq '^AUDIT_CSV_RECHECK=(present|absent)([[:space:]]|$)' <<< "$out" && ok "$failure-forward-marker-no-audit-verdict" || bad "$failure-forward-marker-no-audit-verdict"
  else
    [[ $rc -ne 0 ]] && ! grep -Eq '^AUDIT_CSV_RECHECK=(present|absent)([[:space:]]|$)' <<< "$out" && ok "$failure-no-audit-verdict" || bad "$failure-no-audit-verdict"
  fi
done
localdir="$WORK/fail-gh"; mkdir -p "$localdir"
out="$(run_recover "$localdir" "$json_absent" GH_FAIL=1 2>&1)"; rc=$?
[[ $rc -ne 0 ]] && ! grep -Eq '^AUDIT_CSV_RECHECK=(present|absent)([[:space:]]|$)' <<< "$out" && ok GH_FAIL-no-audit-verdict || bad GH_FAIL-no-audit-verdict
localdir="$WORK/fail-gh-json"; mkdir -p "$localdir"
out="$(run_recover "$localdir" "$json_absent" 'GH_LIST_JSON=not-json' 2>&1)"; rc=$?
if [[ $rc -ne 0 && "$out" == *'dedup response was invalid JSON'* ]] && ! grep -Eq '^AUDIT_CSV_RECHECK=(present|absent)([[:space:]]|$)' <<< "$out"; then
  ok GH_INVALID_JSON-no-audit-verdict
else
  bad GH_INVALID_JSON-no-audit-verdict
fi
localdir="$WORK/fail-notify"; mkdir -p "$localdir"
out="$(run_recover "$localdir" "$json_upstream" NOTIFY_FAIL=1 2>&1)"; rc=$?
[[ $rc -ne 0 ]] && assert_one_verdict "$out" present && grep -qx 'AUDIT_CSV_SELF_HEALED=true' <<< "$out" && ok NOTIFY_FAIL-preserves-final-heal-verdict || bad NOTIFY_FAIL-preserves-final-heal-verdict

echo "RECOVERY: unsafe SCP paths and target basenames are rejected before fetch"
localdir="$WORK/unsafe-scp-dir"; mkdir -p "$localdir"
out="$(run_recover "$localdir" "$json_upstream" 'NT_CSV_WINDOWS_HOP2_SCP_DIR=%USERPROFILE%/Documents/backtests' 2>&1)"; rc=$?
[[ $rc -eq 2 && "$out" == *'safe absolute forward-slash path'* && ! -e "$WORK/calls/scp" ]] && ok unsafe-scp-dir-rejected || bad unsafe-scp-dir-rejected
localdir="$WORK/unsafe-scp-backslash-dir"; mkdir -p "$localdir"
out="$(run_recover "$localdir" "$json_upstream" 'NT_CSV_WINDOWS_HOP2_SCP_DIR=C:\\backtests' 2>&1)"; rc=$?
[[ $rc -eq 2 && "$out" == *'safe absolute forward-slash path'* && ! -e "$WORK/calls/scp" ]] && ok backslash-scp-dir-rejected || bad backslash-scp-dir-rejected
localdir="$WORK/unsafe-recovery-host"; mkdir -p "$localdir"
out="$(run_recover "$localdir" "$json_upstream" 'NT_CSV_DEST_HOST=ralph-live;uname' 2>&1)"; rc=$?
[[ $rc -eq 2 && "$out" == *'safe host aliases'* && ! -e "$WORK/calls/scp" ]] && ok unsafe-recovery-ssh-host-rejected || bad unsafe-recovery-ssh-host-rejected
json_unsafe_basename='{"date":"2026-07-10","hop1":null,"hop2":"2026-07-10","hop3":null,"hop4":null,"hop1_target_present":false,"hop2_target_present":true,"hop3_target_present":false,"hop4_target_present":false,"hop1_matching_basenames":[],"hop2_matching_basenames":["unsafe/name.csv"],"hop3_matching_basenames":[],"hop4_matching_basenames":[],"first_missing":"hop1:windows-export"}'
localdir="$WORK/unsafe-basename"; mkdir -p "$localdir"
out="$(run_recover "$localdir" "$json_unsafe_basename" 2>&1)"; rc=$?
[[ $rc -eq 2 && "$out" == *'safe NinjaTrader Grid basename'* && ! -e "$WORK/calls/scp" ]] && ok unsafe-target-basename-rejected || bad unsafe-target-basename-rejected
json_wrong_date_basename='{"date":"2026-07-10","hop1":null,"hop2":"2026-07-10","hop3":null,"hop4":null,"hop1_target_present":false,"hop2_target_present":true,"hop3_target_present":false,"hop4_target_present":false,"hop1_matching_basenames":[],"hop2_matching_basenames":["NinjaTrader Grid 2026-07-09 04-05 PM.csv"],"hop3_matching_basenames":[],"hop4_matching_basenames":[],"first_missing":"hop1:windows-export"}'
localdir="$WORK/wrong-date-basename"; mkdir -p "$localdir"
out="$(run_recover "$localdir" "$json_wrong_date_basename" 2>&1)"; rc=$?
[[ $rc -eq 2 && "$out" == *'safe NinjaTrader Grid basename'* && ! -e "$WORK/calls/scp" ]] && ok wrong-date-target-basename-rejected || bad wrong-date-target-basename-rejected
json_invalid_time_basename='{"date":"2026-07-10","hop1":null,"hop2":"2026-07-10","hop3":null,"hop4":null,"hop1_target_present":false,"hop2_target_present":true,"hop3_target_present":false,"hop4_target_present":false,"hop1_matching_basenames":[],"hop2_matching_basenames":["NinjaTrader Grid 2026-07-10 13-00 PM.csv"],"hop3_matching_basenames":[],"hop4_matching_basenames":[],"first_missing":"hop1:windows-export"}'
localdir="$WORK/invalid-time-basename"; mkdir -p "$localdir"
out="$(run_recover "$localdir" "$json_invalid_time_basename" 2>&1)"; rc=$?
[[ $rc -eq 2 && "$out" == *'safe NinjaTrader Grid basename'* && ! -e "$WORK/calls/scp" ]] && ok invalid-time-target-basename-rejected || bad invalid-time-target-basename-rejected
localdir="$WORK/local-older-upstream-newer"; mkdir -p "$localdir"
: > "$localdir/NinjaTrader Grid 2026-07-10 04-05 PM.csv"
out="$(run_recover "$localdir" "$json_upstream_same_day" 2>&1)"; rc=$?
[[ $rc -eq 0 && "$(cat "$WORK/calls/scp")" == 'nt-windows:C:/Users/Administrator/Documents/backtests/NinjaTrader Grid 2026-07-10 05-06 PM.csv' ]] && ok upstream-latest-replaces-older-mac-target || bad upstream-latest-replaces-older-mac-target

echo "RECOVERY: default Bun path remains deterministic when notification seam is unset"
bun_home="$WORK/bun-home"; bun_pai="$WORK/bun-pai"
mkdir -p "$bun_home/.bun/bin" "$bun_pai/Tools"
cat > "$bun_home/.bun/bin/bun" <<'STUB'
#!/usr/bin/env bash
[[ $# -eq 1 && "$1" == "$PAI_DIR/Tools/SendTelegramDM.ts" ]] || exit 9
printf '%s\n' "$0" >> "$CALLS/bun"
cat >> "$CALLS/notify"
STUB
: > "$bun_pai/Tools/SendTelegramDM.ts"
chmod +x "$bun_home/.bun/bin/bun"
localdir="$WORK/default-bun-local"; mkdir -p "$localdir"
out="$(run_recover "$localdir" "$json_upstream" HOME="$bun_home" PAI_DIR="$bun_pai" NT_CSV_NOTIFY_BIN= 2>&1)"; rc=$?
if [[ $rc -eq 0 && "$(cat "$WORK/calls/bun")" == "$bun_home/.bun/bin/bun" ]] && assert_one_verdict "$out" present; then
  ok deterministic-default-bun-path
else
  bad deterministic-default-bun-path
fi

echo "RECOVERY: malformed extra verdict is loud rather than emitting an ambiguous terminal result"
localdir="$WORK/fail-extra-verdict"; mkdir -p "$localdir"
out="$(run_recover "$localdir" "$json_absent" RECHECK_EXTRA_VERDICT=1 2>&1)"; rc=$?
[[ $rc -ne 0 && "$out" == *'exactly one AUDIT_CSV_RECHECK verdict'* ]] && ! grep -Eq '^AUDIT_CSV_RECHECK=' <<< "$out" && ok extra-verdict-rejected || bad extra-verdict-rejected

echo "DEFAULT: non-recovery mode retains the original local execution path"
default_root="$WORK/default"; mkdir -p "$default_root/scripts" "$default_root/engine/.venv/bin"
cp "$RECOVER" "$default_root/scripts/run_nt_csv_recheck.sh"
: > "$default_root/scripts/post_market_audit.py"
cat > "$default_root/engine/.venv/bin/python3" <<'STUB'
#!/usr/bin/env bash
[[ "$1" == */post_market_audit.py && "$2" == --nt-csv-recheck && "$3" == --date && "$4" == 2026-07-10 ]] || exit 9
echo 'AUDIT_CSV_RECHECK=present phantom=0 race=0 collisions=0'
STUB
chmod +x "$default_root/engine/.venv/bin/python3"
out="$(bash "$default_root/scripts/run_nt_csv_recheck.sh" 2026-07-10 2>&1)"; rc=$?
[[ $rc -eq 0 && "$out" == 'AUDIT_CSV_RECHECK=present phantom=0 race=0 collisions=0' ]] && ok default-local-execution || bad default-local-execution

setup_default_path() {
    local name="$1"
    DEFAULT_ROOT="$WORK/$name"
    mkdir -p "$DEFAULT_ROOT/scripts" "$DEFAULT_ROOT/engine/.venv/bin" "$DEFAULT_ROOT/calls"
    cp "$RECOVER" "$DEFAULT_ROOT/scripts/run_nt_csv_recheck.sh"
    : > "$DEFAULT_ROOT/scripts/post_market_audit.py"
    : > "$DEFAULT_ROOT/calls/python"
    : > "$DEFAULT_ROOT/calls/pull"
}

echo "DEFAULT #1711: present first look does not invoke Path A"
setup_default_path present-no-pull
cat > "$DEFAULT_ROOT/engine/.venv/bin/python3" <<STUB
#!/usr/bin/env bash
echo python >> "$DEFAULT_ROOT/calls/python"
echo 'AUDIT_CSV_RECHECK=present phantom=0 race=0 collisions=0'
STUB
chmod +x "$DEFAULT_ROOT/engine/.venv/bin/python3"
cat > "$DEFAULT_ROOT/scripts/pull_nt_csv_from_windows.sh" <<STUB
#!/usr/bin/env bash
echo pull >> "$DEFAULT_ROOT/calls/pull"
echo 'NT_CSV_PULL=pulled date=2026-09-07'
STUB
chmod +x "$DEFAULT_ROOT/scripts/pull_nt_csv_from_windows.sh"
out="$(bash "$DEFAULT_ROOT/scripts/run_nt_csv_recheck.sh" 2026-09-07 2>&1)"; rc=$?
if [[ $rc -eq 0 && "$out" == 'AUDIT_CSV_RECHECK=present phantom=0 race=0 collisions=0' && ! -s "$DEFAULT_ROOT/calls/pull" ]]; then
  ok default-present-skips-path-a
else
  bad default-present-skips-path-a
fi

echo "DEFAULT #1711: absent then Path A pulled upgrades to present (exactly one verdict)"
setup_default_path absent-then-pull
cat > "$DEFAULT_ROOT/engine/.venv/bin/python3" <<STUB
#!/usr/bin/env bash
n=\$(wc -l < "$DEFAULT_ROOT/calls/python" | tr -d ' ')
echo python >> "$DEFAULT_ROOT/calls/python"
[[ "\$1" == */post_market_audit.py && "\$2" == --nt-csv-recheck && "\$3" == --date && "\$4" == 2026-09-07 ]] || exit 9
if [[ "\$n" -eq 0 ]]; then
  echo 'NT CSV RECHECK — 2026-09-07'
  echo '  no CSV for 2026-09-07 found (still absent) — staying PARTIAL'
  echo 'AUDIT_CSV_RECHECK=absent'
else
  echo 'NT CSV RECHECK — 2026-09-07'
  echo '  Source: /home/ubuntu/live/ninjatrader/backtests/NinjaTrader Grid 2026-09-07 04-05 PM.csv'
  echo 'AUDIT_CSV_RECHECK=present phantom=0 race=0 collisions=1'
fi
STUB
chmod +x "$DEFAULT_ROOT/engine/.venv/bin/python3"
cat > "$DEFAULT_ROOT/scripts/pull_nt_csv_from_windows.sh" <<STUB
#!/usr/bin/env bash
printf '%s\n' "\$*" >> "$DEFAULT_ROOT/calls/pull"
echo 'NT_CSV_PULL=pulled date=2026-09-07 file=NinjaTrader Grid 2026-09-07 04-05 PM.csv bytes=1692'
STUB
chmod +x "$DEFAULT_ROOT/scripts/pull_nt_csv_from_windows.sh"
out="$(bash "$DEFAULT_ROOT/scripts/run_nt_csv_recheck.sh" 2026-09-07 2>&1)"; rc=$?
verdict_count="$(printf '%s\n' "$out" | grep -cE '^AUDIT_CSV_RECHECK=' || true)"
if [[ $rc -eq 0 && "$verdict_count" -eq 1 && "$out" == *'NT_CSV_PULL=pulled date=2026-09-07'* && "$out" == *'AUDIT_CSV_RECHECK=present phantom=0 race=0 collisions=1'* && "$(cat "$DEFAULT_ROOT/calls/pull")" == '2026-09-07' ]]; then
  ok default-absent-path-a-self-heal
else
  bad default-absent-path-a-self-heal
fi

echo "DEFAULT #1711: NT_CSV_PULL_BIN seam is used instead of the sibling script"
setup_default_path pull-bin-seam
cat > "$DEFAULT_ROOT/engine/.venv/bin/python3" <<STUB
#!/usr/bin/env bash
n=\$(wc -l < "$DEFAULT_ROOT/calls/python" | tr -d ' ')
echo python >> "$DEFAULT_ROOT/calls/python"
if [[ "\$n" -eq 0 ]]; then
  echo 'AUDIT_CSV_RECHECK=absent'
else
  echo 'AUDIT_CSV_RECHECK=present phantom=0 race=0 collisions=0'
fi
STUB
chmod +x "$DEFAULT_ROOT/engine/.venv/bin/python3"
cat > "$DEFAULT_ROOT/scripts/pull_nt_csv_from_windows.sh" <<STUB
#!/usr/bin/env bash
echo sibling >> "$DEFAULT_ROOT/calls/pull"
echo 'NT_CSV_PULL=pulled'
STUB
chmod +x "$DEFAULT_ROOT/scripts/pull_nt_csv_from_windows.sh"
cat > "$DEFAULT_ROOT/calls/alt-pull.sh" <<STUB
#!/usr/bin/env bash
echo alt >> "$DEFAULT_ROOT/calls/pull"
echo 'NT_CSV_PULL=already-present date=2026-09-07'
STUB
chmod +x "$DEFAULT_ROOT/calls/alt-pull.sh"
out="$(NT_CSV_PULL_BIN="$DEFAULT_ROOT/calls/alt-pull.sh" bash "$DEFAULT_ROOT/scripts/run_nt_csv_recheck.sh" 2026-09-07 2>&1)"; rc=$?
if [[ $rc -eq 0 && "$out" == *'NT_CSV_PULL=already-present'* && "$out" == *'AUDIT_CSV_RECHECK=present'* && "$(cat "$DEFAULT_ROOT/calls/pull")" == 'alt' ]]; then
  ok default-path-a-pull-bin-seam
else
  bad default-path-a-pull-bin-seam
fi

echo "DEFAULT #1711: absent-upstream stays absent (exactly one verdict, exit 0)"
setup_default_path absent-upstream
cat > "$DEFAULT_ROOT/engine/.venv/bin/python3" <<STUB
#!/usr/bin/env bash
echo python >> "$DEFAULT_ROOT/calls/python"
echo 'AUDIT_CSV_RECHECK=absent'
STUB
chmod +x "$DEFAULT_ROOT/engine/.venv/bin/python3"
cat > "$DEFAULT_ROOT/scripts/pull_nt_csv_from_windows.sh" <<STUB
#!/usr/bin/env bash
echo pull >> "$DEFAULT_ROOT/calls/pull"
echo 'NT_CSV_PULL=absent-upstream date=2026-09-07'
STUB
chmod +x "$DEFAULT_ROOT/scripts/pull_nt_csv_from_windows.sh"
out="$(bash "$DEFAULT_ROOT/scripts/run_nt_csv_recheck.sh" 2026-09-07 2>&1)"; rc=$?
verdict_count="$(printf '%s\n' "$out" | grep -cE '^AUDIT_CSV_RECHECK=' || true)"
python_calls="$(wc -l < "$DEFAULT_ROOT/calls/python" | tr -d ' ')"
if [[ $rc -eq 0 && "$verdict_count" -eq 1 && "$python_calls" -eq 1 && "$out" == *'NT_CSV_PULL=absent-upstream'* && "$out" == *'AUDIT_CSV_RECHECK=absent'* ]]; then
  ok default-absent-upstream-stays-partial
else
  bad default-absent-upstream-stays-partial
fi

echo "DEFAULT #2001: persistence degradation preserves diagnostics and skips Path A"
setup_default_path persistence-degraded
cat > "$DEFAULT_ROOT/engine/.venv/bin/python3" <<STUB
#!/usr/bin/env bash
echo python >> "$DEFAULT_ROOT/calls/python"
echo 'NT CSV RECHECK — 2026-09-07'
echo '  nt_executions persistence is degraded; classification remains fail-closed'
echo 'AUDIT_NT_PERSISTENCE_DEGRADED=true count=3'
echo 'AUDIT_CSV_RECHECK=absent'
STUB
chmod +x "$DEFAULT_ROOT/engine/.venv/bin/python3"
cat > "$DEFAULT_ROOT/scripts/pull_nt_csv_from_windows.sh" <<STUB
#!/usr/bin/env bash
echo pull >> "$DEFAULT_ROOT/calls/pull"
echo 'NT_CSV_PULL=pulled'
STUB
chmod +x "$DEFAULT_ROOT/scripts/pull_nt_csv_from_windows.sh"
out="$(bash "$DEFAULT_ROOT/scripts/run_nt_csv_recheck.sh" 2026-09-07 2>&1)"; rc=$?
verdict_count="$(printf '%s\n' "$out" | grep -cE '^AUDIT_CSV_RECHECK=' || true)"
python_calls="$(wc -l < "$DEFAULT_ROOT/calls/python" | tr -d ' ')"
if [[ $rc -eq 0 && "$verdict_count" -eq 1 && "$python_calls" -eq 1 && ! -s "$DEFAULT_ROOT/calls/pull" && \
      "$out" == *'nt_executions persistence is degraded'* && \
      "$out" == *'AUDIT_NT_PERSISTENCE_DEGRADED=true count=3'* && \
      "$out" == *'AUDIT_CSV_RECHECK=absent'* && \
      "$out" == *'NT_CSV_PULL=skipped_persistence_degraded'* ]]; then
  ok default-persistence-degraded-preserves-absent-without-pull
else
  bad default-persistence-degraded-preserves-absent-without-pull
fi

echo "DEFAULT #1711: Path A failure stays PARTIAL (exit 0, original absent)"
setup_default_path pull-fails
cat > "$DEFAULT_ROOT/engine/.venv/bin/python3" <<STUB
#!/usr/bin/env bash
echo python >> "$DEFAULT_ROOT/calls/python"
echo 'AUDIT_CSV_RECHECK=absent'
STUB
chmod +x "$DEFAULT_ROOT/engine/.venv/bin/python3"
cat > "$DEFAULT_ROOT/scripts/pull_nt_csv_from_windows.sh" <<STUB
#!/usr/bin/env bash
echo 'NT_CSV_PULL failed: ssh timeout' >&2
exit 1
STUB
chmod +x "$DEFAULT_ROOT/scripts/pull_nt_csv_from_windows.sh"
out="$(bash "$DEFAULT_ROOT/scripts/run_nt_csv_recheck.sh" 2026-09-07 2>&1)"; rc=$?
verdict_count="$(printf '%s\n' "$out" | grep -cE '^AUDIT_CSV_RECHECK=' || true)"
python_calls="$(wc -l < "$DEFAULT_ROOT/calls/python" | tr -d ' ')"
if [[ $rc -eq 0 && "$verdict_count" -eq 1 && "$python_calls" -eq 1 && "$out" == *'AUDIT_CSV_RECHECK=absent'* ]]; then
  ok default-path-a-failure-stays-partial
else
  bad default-path-a-failure-stays-partial
fi

echo "PASS=$PASS FAIL=$FAIL"
[[ $FAIL -eq 0 ]]
