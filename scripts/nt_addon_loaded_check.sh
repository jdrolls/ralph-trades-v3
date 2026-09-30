#!/usr/bin/env bash
# nt_addon_loaded_check.sh — is the merged NT AddOn actually LOADED
# in the running NinjaTrader on nt-windows? (issue #1360)
#
# WHY THIS EXISTS
# ---------------
# The addon announces itself with
#   Log($"Configure complete version={ADDON_VERSION} ...")
# and Log() is NinjaTrader.Code.Output.Process(..., PrintTo.OutputTab1) — the NT
# Output *window*. It is never written to Documents\NinjaTrader 8\log\*.txt, so
# issue #1360's step "confirm the NT Output window logs version=..." is a human
# eyeballing a GUI tab. That made the deploy unverifiable from anywhere else, and
# it is exactly how the box sat on a hand-patched fork of 5f46c84 since May while
# every remote check looked fine.
#
# This checker replaces the eyeball with three assertions that are all readable
# over SSH. It is READ-ONLY: it copies nothing, compiles nothing, restarts
# nothing. Deploy procedure: docs/NT_ADDON_DEPLOY.md.
#
#   A1 source_current    AddOns\RalphFillsExporter.cs sha256 == the repo file's
#   A2 assembly_compiled NinjaTrader.Custom.dll carries the repo ADDON_VERSION
#                        literal AND the required behaviour markers
#   A3 process_loaded    every running NinjaTrader started AFTER that DLL was
#                        compiled (AddOns load from the DLL at startup only)
#
# A1..A3 are ordered by deploy step, and each catches a distinct half-finished
# deploy: A1 fails if the copy never happened, A2 if F5 was never pressed, A3 if
# NT was never restarted. A3 alone is the state the box has been in since
# 2026-08-07 (DLL compiled 18:13, NT running since 09:10).
#
# Expected values are DERIVED FROM THE REPO FILE, never hardcoded, so bumping
# ADDON_VERSION cannot stale this checker.
#
# Usage:
#   scripts/nt_addon_loaded_check.sh [--addon fills|tick-heartbeat] [--json] [--probe-out FILE]
#   scripts/nt_addon_loaded_check.sh --from-probe FILE [--json]   # offline replay
#
# Env:
#   NT_ADDON_HOST      ssh alias for the Windows box   (default: nt-windows)
#   NT_ADDON_SSH_JUMP  intermediate host to nest through (default: none).
#                      nt-windows has no DNS from some containers but ralph-live
#                      does and holds a working key: NT_ADDON_SSH_JUMP=ralph-live
#   SSH_BIN            ssh binary (default: ssh)
#
# Exit codes:
#   0  loaded    — A1, A2 and A3 all pass
#   1  drift     — probe was well-formed, at least one assertion failed
#   2  error     — usage, unreadable repo file, ssh failure, or a probe payload
#                  that is absent/truncated/unparseable. NEVER silently 0.

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
ADDON="fills"

SSH_BIN="${SSH_BIN:-ssh}"
NT_ADDON_HOST="${NT_ADDON_HOST:-nt-windows}"
NT_ADDON_SSH_JUMP="${NT_ADDON_SSH_JUMP:-}"

# Behaviour markers that MUST be present in the compiled assembly. These are
# string literals the merged fixes emit, so they land in the DLL's user-string
# heap as UTF-16 and are greppable without loading the assembly.
#   FILL_REPLAY_SUPPRESSED / FILL_ORDER_UNRESOLVED  #1354 fill-identity dedupe
#   GRID_EXPORT_DONE                                #281  staleness guard
REQUIRED_MARKERS=(FILL_REPLAY_SUPPRESSED FILL_ORDER_UNRESOLVED GRID_EXPORT_DONE)

JSON=false
FROM_PROBE=""
PROBE_OUT=""

die() { echo "ERROR: $*" >&2; exit 2; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    --addon)      [[ $# -ge 2 ]] || die "--addon needs fills or tick-heartbeat"; ADDON="$2"; shift 2 ;;
    --json)       JSON=true; shift ;;
    --from-probe) [[ $# -ge 2 ]] || die "--from-probe needs a FILE"; FROM_PROBE="$2"; shift 2 ;;
    --probe-out)  [[ $# -ge 2 ]] || die "--probe-out needs a FILE";  PROBE_OUT="$2";  shift 2 ;;
    -h|--help)    sed -n '2,50p' "${BASH_SOURCE[0]}"; exit 0 ;;
    *)            die "unknown argument: $1" ;;
  esac
done

case "$ADDON" in
  fills)
    REPO_CS="${NT_ADDON_REPO_CS:-$REPO_ROOT/services/nt-webhook/RalphFillsExporter.cs}"
    REMOTE_CS_NAME='RalphFillsExporter.cs'
    ;;
  tick-heartbeat)
    REPO_CS="${NT_ADDON_REPO_CS:-$REPO_ROOT/services/nt-webhook/RalphTickHeartbeatExporter.cs}"
    REMOTE_CS_NAME='RalphTickHeartbeatExporter.cs'
    REQUIRED_MARKERS=("HEARTBEAT_TICK_SKIPPED reason=batch_in_flight counters_preserved=true" HEARTBEAT_POSTED RALPH_NT_WEBHOOK_TOKEN)
    ;;
  *) die "invalid --addon '$ADDON' (expected fills or tick-heartbeat)" ;;
esac

# ---------------------------------------------------------------- expectations
[[ -r "$REPO_CS" ]] || die "repo addon source not readable: $REPO_CS"

if command -v sha256sum >/dev/null 2>&1; then
  EXPECT_SHA="$(sha256sum "$REPO_CS" | awk '{print $1}')"
elif command -v shasum >/dev/null 2>&1; then
  EXPECT_SHA="$(shasum -a 256 "$REPO_CS" | awk '{print $1}')"
else
  die "neither sha256sum nor shasum available"
fi
EXPECT_SHA="$(printf '%s' "$EXPECT_SHA" | tr 'A-F' 'a-f')"
[[ "$EXPECT_SHA" =~ ^[0-9a-f]{64}$ ]] || die "could not compute sha256 of $REPO_CS"

EXPECT_VERSION="$(sed -n 's/.*ADDON_VERSION[[:space:]]*=[[:space:]]*"\([^"]*\)".*/\1/p' "$REPO_CS" | head -1)"
[[ -n "$EXPECT_VERSION" ]] || die "no ADDON_VERSION literal found in $REPO_CS"
# Sanitised before it is interpolated into the remote PowerShell source.
[[ "$EXPECT_VERSION" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]] \
  || die "ADDON_VERSION '$EXPECT_VERSION' is not a safe literal ([A-Za-z0-9._-])"

# --------------------------------------------------------------------- probe
build_probe_script() {
  local needles="'$EXPECT_VERSION'"
  local m
  for m in "${REQUIRED_MARKERS[@]}"; do needles="$needles,'$m'"; done
  cat <<PS
\$ErrorActionPreference='Stop'
function Epoch(\$t) { [long][math]::Floor((\$t.ToUniversalTime() - [datetime]'1970-01-01').TotalSeconds) }
\$cs  = Join-Path "\$env:USERPROFILE" 'Documents\NinjaTrader 8\bin\Custom\AddOns\\${REMOTE_CS_NAME}'
\$dll = "\$env:USERPROFILE\Documents\NinjaTrader 8\bin\Custom\NinjaTrader.Custom.dll"
Write-Output "PROBE|v1"
Write-Output ("CS_PATH|" + \$cs)
if (Test-Path \$cs) {
  \$i = Get-Item \$cs
  Write-Output ("CS_SHA|" + (Get-FileHash \$cs -Algorithm SHA256).Hash.ToLower())
  Write-Output ("CS_SIZE|" + \$i.Length)
  Write-Output ("CS_MTIME|" + (Epoch \$i.LastWriteTime))
} else { Write-Output "CS_SHA|MISSING"; Write-Output "CS_MTIME|MISSING" }
Write-Output ("DLL_PATH|" + \$dll)
if (Test-Path \$dll) {
  \$d = Get-Item \$dll
  Write-Output ("DLL_MTIME|" + (Epoch \$d.LastWriteTime))
  Write-Output ("DLL_SIZE|" + \$d.Length)
  # ECMA-335 #US entries are UTF-16, but an entry may begin at either byte
  # parity in the PE file. Decode from both offsets; decoding only from byte 0
  # can produce a false negative for a real compiled marker.
  \$bytes = [System.IO.File]::ReadAllBytes(\$dll)
  \$textEven = [System.Text.Encoding]::Unicode.GetString(\$bytes)
  \$textOdd = if (\$bytes.Length -gt 1) {
    [System.Text.Encoding]::Unicode.GetString(\$bytes, 1, \$bytes.Length - 1)
  } else { '' }
  foreach (\$n in @($needles)) {
    \$found = \$textEven.Contains(\$n) -or \$textOdd.Contains(\$n)
    Write-Output ("DLLSTR|" + \$n + "|" + \$found)
  }
} else { Write-Output "DLL_MTIME|MISSING" }
if ('$ADDON' -eq 'tick-heartbeat') {
  \$authState = 'access_error'
  \$authUsable = \$false
  try {
    \$token = [Environment]::GetEnvironmentVariable('RALPH_NT_WEBHOOK_TOKEN', 'User')
    if (\$null -eq \$token) { \$authState = 'missing' }
    else {
      \$token = \$token.Trim()
      if ([string]::IsNullOrWhiteSpace(\$token)) { \$authState = 'missing' }
      elseif (\$token -ceq 'REPLACE_WITH_RALPH_NT_WEBHOOK_TOKEN' -or
              \$token -ieq 'your-token-here' -or \$token -ieq 'placeholder') { \$authState = 'invalid' }
      elseif ((\$token.ToCharArray() | Where-Object { [char]::IsControl(\$_) }).Count -gt 0) { \$authState = 'invalid' }
      else { \$authState = 'usable'; \$authUsable = \$true }
    }
  } catch { \$authState = 'access_error' }
  Write-Output ("AUTH_CONFIG|" + \$authUsable)
  Write-Output ("AUTH_CONFIG_STATE|" + \$authState)
  try { Write-Output ("AUTH_USER_SID|" + [Security.Principal.WindowsIdentity]::GetCurrent().User.Value) }
  catch { Write-Output "AUTH_USER_SID|ERROR" }
}
\$procs = @(Get-Process NinjaTrader -ErrorAction SilentlyContinue)
if (\$procs.Count -eq 0) { Write-Output "NTPROC|none" }
else {
  foreach (\$p in \$procs) {
    if ('$ADDON' -eq 'tick-heartbeat') {
      \$ownerSid = 'ERROR'
      try {
        \$owner = Invoke-CimMethod -InputObject (Get-CimInstance Win32_Process -Filter ("ProcessId=" + \$p.Id)) -MethodName GetOwnerSid
        if (\$owner.ReturnValue -eq 0 -and \$owner.Sid) { \$ownerSid = \$owner.Sid }
      } catch { }
      \$startUnix = Epoch \$p.StartTime
      Write-Output ("NTPROC|" + \$p.Id + "|" + \$startUnix + "|" + \$ownerSid)
      \$runtimeValid = \$false
      try {
        \$localAppData = [Environment]::GetFolderPath([Environment+SpecialFolder]::LocalApplicationData)
        \$receiptPath = Join-Path \$localAppData ("Ralph\\TickHeartbeat\\heartbeat-config-" + \$p.Id + ".json")
        \$r = Get-Content -Raw -LiteralPath \$receiptPath | ConvertFrom-Json
        \$pidType = \$r.ntPid -is [int] -or \$r.ntPid -is [long]
        \$startType = \$r.ntStartUnixSeconds -is [int] -or \$r.ntStartUnixSeconds -is [long]
        \$configuredType = \$r.configured -is [bool]
        \$runtimeValid = (\$r.addonVersion -is [string] -and \$r.addonVersion -ceq '$EXPECT_VERSION' -and
          \$pidType -and [long]\$r.ntPid -eq [long]\$p.Id -and
          \$startType -and [long]\$r.ntStartUnixSeconds -eq \$startUnix -and
          \$configuredType -and \$r.configured -eq \$true)
      } catch { \$runtimeValid = \$false }
      Write-Output ("AUTH_RUNTIME|" + \$p.Id + "|" + \$runtimeValid)
    } else { Write-Output ("NTPROC|" + \$p.Id + "|" + (Epoch \$p.StartTime)) }
  }
}
Write-Output "PROBE_END"
PS
}

# Validated at top level, NOT inside run_probe: run_probe is invoked in a command
# substitution, where die()'s exit would only kill the subshell and surface as a
# misleading "transport failed".
preflight_probe() {
  local h
  for h in "$NT_ADDON_HOST" ${NT_ADDON_SSH_JUMP:+$NT_ADDON_SSH_JUMP}; do
    [[ "$h" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]] || die "unsafe ssh host alias: $h"
  done
  command -v iconv  >/dev/null 2>&1 || die "iconv is required to encode the remote script"
  command -v base64 >/dev/null 2>&1 || die "base64 is required to encode the remote script"
  command -v "$SSH_BIN" >/dev/null 2>&1 || die "ssh binary not found: $SSH_BIN"
  PROBE_B64="$(build_probe_script | iconv -f UTF-8 -t UTF-16LE | base64 | tr -d '\n\r')"
  [[ -n "$PROBE_B64" ]] || die "failed to encode probe script"
}

run_probe() {
  local inner="powershell -NoProfile -EncodedCommand $PROBE_B64"
  if [[ -n "$NT_ADDON_SSH_JUMP" ]]; then
    "$SSH_BIN" "$NT_ADDON_SSH_JUMP" "$SSH_BIN $NT_ADDON_HOST '$inner'" 2>/dev/null
  else
    "$SSH_BIN" "$NT_ADDON_HOST" "$inner" 2>/dev/null
  fi
}

if [[ -n "$FROM_PROBE" ]]; then
  [[ -r "$FROM_PROBE" ]] || die "probe file not readable: $FROM_PROBE"
  RAW="$(cat "$FROM_PROBE")"
else
  preflight_probe
  RAW="$(run_probe)"
  rc=$?
  [[ $rc -eq 0 ]] || die "probe transport failed (ssh exit $rc) host=$NT_ADDON_HOST jump=${NT_ADDON_SSH_JUMP:-none}"
fi

# PowerShell over SSH prepends CLIXML progress noise and CRLF-terminates lines.
PROBE="$(printf '%s\n' "$RAW" | tr -d '\r' | grep -vE '^(#< CLIXML|<Objs )')"
[[ -n "$PROBE" ]] || die "probe returned no output"

if [[ -n "$PROBE_OUT" ]]; then printf '%s\n' "$PROBE" > "$PROBE_OUT" || die "cannot write $PROBE_OUT"; fi

# A truncated payload must be LOUD. Without the sentinel a half-delivered probe
# would silently drop assertions and could read as "no failures".
grep -qx 'PROBE|v1'  <<<"$PROBE" || die "probe payload missing PROBE|v1 header (transport corrupted?)"
grep -qx 'PROBE_END' <<<"$PROBE" || die "probe payload truncated — no PROBE_END sentinel"

field() { grep -m1 "^$1|" <<<"$PROBE" | cut -d'|' -f2-; }

CS_SHA="$(field CS_SHA)"
CS_MTIME="$(field CS_MTIME)"
DLL_MTIME="$(field DLL_MTIME)"
[[ -n "$CS_SHA"    ]] || die "probe payload missing CS_SHA"
[[ -n "$CS_MTIME" || "$ADDON" == fills ]] || die "probe payload missing CS_MTIME"
[[ -n "$CS_MTIME" ]] || CS_MTIME=MISSING
[[ -n "$DLL_MTIME" ]] || die "probe payload missing DLL_MTIME"
grep -q '^NTPROC|' <<<"$PROBE" || die "probe payload missing NTPROC"

# Timestamps reach (( )) below. Bash arithmetic recursively evaluates the VALUE
# of a variable, so an unvalidated field is command execution — `a[$(...)]` runs.
# The payload is normally our own probe, but --from-probe takes an arbitrary
# file, so treat every numeric field as untrusted and reject it here.
[[ "$CS_SHA" == "MISSING" || "$CS_SHA" =~ ^[0-9a-f]{64}$ ]] \
  || die "probe payload CS_SHA is not a sha256 or MISSING"
[[ "$CS_MTIME" == "MISSING" || "$CS_MTIME" =~ ^[0-9]+$ ]] \
  || die "probe payload CS_MTIME is not an integer or MISSING"
[[ "$DLL_MTIME" == "MISSING" || "$DLL_MTIME" =~ ^[0-9]+$ ]] \
  || die "probe payload DLL_MTIME is not an integer or MISSING"

# ---------------------------------------------------------------- assertions
A1=fail A2=fail A3=fail A4=pass
declare -a REASONS=()

# A1 — the copy step
if [[ "$CS_SHA" == "MISSING" ]]; then
  REASONS+=("A1 source_current: AddOns\\$REMOTE_CS_NAME is absent on $NT_ADDON_HOST")
elif [[ "$CS_SHA" == "$EXPECT_SHA" ]]; then
  A1=pass
else
  REASONS+=("A1 source_current: deployed .cs sha256 ${CS_SHA:0:12}… != repo ${EXPECT_SHA:0:12}… — the copy step never ran (see docs/NT_ADDON_DEPLOY.md)")
fi

# A2 — the F5 step
if [[ "$DLL_MTIME" == "MISSING" ]]; then
  REASONS+=("A2 assembly_compiled: NinjaTrader.Custom.dll is absent")
else
  missing=()
  for n in "$EXPECT_VERSION" "${REQUIRED_MARKERS[@]}"; do
    if [[ "$(grep -m1 -F "DLLSTR|$n|" <<<"$PROBE" | cut -d'|' -f3)" != "True" ]]; then
      missing+=("$n")
    fi
  done
  if [[ ${#missing[@]} -eq 0 && ( "$ADDON" == fills || ( "$CS_MTIME" != MISSING && "$CS_MTIME" -le "$DLL_MTIME" ) ) ]]; then
    A2=pass
  else
    [[ ${#missing[@]} -gt 0 ]] && REASONS+=("A2 assembly_compiled: NinjaTrader.Custom.dll lacks [${missing[*]}] — NinjaScript F5 was never pressed after the copy")
    [[ "$ADDON" == tick-heartbeat && "$CS_MTIME" != MISSING && "$CS_MTIME" -gt "$DLL_MTIME" ]] && \
      REASONS+=("A2 assembly_compiled: heartbeat source is newer than NinjaTrader.Custom.dll — NinjaScript F5 was never pressed after the copy")
    [[ "$ADDON" == tick-heartbeat && "$CS_MTIME" == MISSING ]] && \
      REASONS+=("A2 assembly_compiled: heartbeat source modification time is missing")
  fi
fi

# A3 — the restart step
if [[ "$DLL_MTIME" == "MISSING" ]]; then
  REASONS+=("A3 process_loaded: cannot compare, DLL absent")
elif grep -qx 'NTPROC|none' <<<"$PROBE"; then
  REASONS+=("A3 process_loaded: no NinjaTrader process is running")
else
  stale=()
  while IFS='|' read -r _ pid start _owner_sid; do
    [[ "${start:-}" =~ ^[0-9]+$ ]] || die "malformed NTPROC row for pid ${pid:-?}: start='${start:-}' is not an integer"
    cutoff="$DLL_MTIME"
    [[ "$ADDON" == tick-heartbeat && "$CS_MTIME" != MISSING && "$CS_MTIME" -gt "$cutoff" ]] && cutoff="$CS_MTIME"
    if (( start <= cutoff )); then
      stale+=("pid $pid started before the compiled $ADDON AddOn was current")
    fi
  done < <(grep '^NTPROC|[0-9]' <<<"$PROBE")
  if [[ ${#stale[@]} -eq 0 ]]; then
    A3=pass
  else
    REASONS+=("A3 process_loaded: ${stale[*]} — NinjaTrader was never restarted, so the compiled AddOn is not in the running process")
  fi
fi

# A4 — heartbeat configuration must be available to the same Windows User
# that owns NinjaTrader. The probe never emits the credential itself.
if [[ "$ADDON" == tick-heartbeat ]]; then
  AUTH_CONFIG="$(field AUTH_CONFIG)"
  AUTH_STATE="$(field AUTH_CONFIG_STATE)"
  AUTH_USER_SID="$(field AUTH_USER_SID)"
  [[ -n "$AUTH_CONFIG" ]] || die "probe payload missing AUTH_CONFIG"
  [[ -n "$AUTH_STATE" ]] || die "probe payload missing AUTH_CONFIG_STATE"
  [[ -n "$AUTH_USER_SID" ]] || die "probe payload missing AUTH_USER_SID"
  [[ "$AUTH_CONFIG" == True || "$AUTH_CONFIG" == False ]] || die "probe payload AUTH_CONFIG is not boolean"
  case "$AUTH_STATE" in
    access_error) die "heartbeat auth configuration operational failure: $AUTH_STATE" ;;
    missing|invalid) [[ "$AUTH_CONFIG" == False ]] || die "probe payload AUTH_CONFIG contradicts its state" ;;
    usable) [[ "$AUTH_CONFIG" == True ]] || die "probe payload AUTH_CONFIG contradicts its state" ;;
    *) die "probe payload AUTH_CONFIG_STATE is invalid" ;;
  esac
  [[ "$AUTH_USER_SID" =~ ^S-[0-9-]+$ ]] || die "probe payload AUTH_USER_SID is invalid"
  if [[ "$AUTH_CONFIG" != True ]]; then
    A4=fail
    REASONS+=("A4 configuration_ready: heartbeat token is $AUTH_STATE for the probed Windows User")
  else
    owner_bad=()
    runtime_bad=()
    while IFS='|' read -r _ pid _start owner_sid; do
      [[ -n "${owner_sid:-}" ]] || die "probe payload missing owner SID for pid ${pid:-?}"
      [[ "$owner_sid" =~ ^S-[0-9-]+$ ]] || { owner_bad+=("pid $pid owner SID unavailable"); continue; }
      [[ "$owner_sid" == "$AUTH_USER_SID" ]] || owner_bad+=("pid $pid is owned by a different Windows User")
      runtime_value="$(grep -m1 "^AUTH_RUNTIME|$pid|" <<<"$PROBE" | cut -d'|' -f3)"
      [[ -n "$runtime_value" ]] || die "probe payload missing AUTH_RUNTIME for pid $pid"
      [[ "$runtime_value" == True || "$runtime_value" == False ]] || die "probe payload AUTH_RUNTIME for pid $pid is not boolean"
      [[ "$runtime_value" == True ]] || runtime_bad+=("pid $pid runtime receipt is missing or invalid")
    done < <(grep '^NTPROC|[0-9]' <<<"$PROBE")
    if [[ ${#owner_bad[@]} -gt 0 ]]; then
      A4=fail
      REASONS+=("A4 configuration_ready: ${owner_bad[*]} — User-scoped token cannot be proven to be NinjaTrader's token")
    fi
    if [[ ${#runtime_bad[@]} -gt 0 ]]; then
      A4=fail
      REASONS+=("A4 configuration_ready: ${runtime_bad[*]} — runtime receipt does not prove the running AddOn used this configuration")
    fi
  fi
fi

VERDICT=loaded
[[ "$A1" == pass && "$A2" == pass && "$A3" == pass && "$A4" == pass ]] || VERDICT=drift

# ------------------------------------------------------------------- reporting
if $JSON; then
  esc() { printf '%s' "$1" | sed 's/\\/\\\\/g; s/"/\\"/g'; }
  printf '{"verdict":"%s","addon":"%s","host":"%s","expected_version":"%s","expected_sha256":"%s","deployed_sha256":"%s","assertions":{"source_current":"%s","assembly_compiled":"%s","process_loaded":"%s"' \
    "$VERDICT" "$ADDON" "$(esc "$NT_ADDON_HOST")" "$(esc "$EXPECT_VERSION")" "$EXPECT_SHA" "$(esc "$CS_SHA")" "$A1" "$A2" "$A3"
  [[ "$ADDON" == tick-heartbeat ]] && printf ',"configuration_ready":"%s"' "$A4"
  printf '},"reasons":['
  for i in "${!REASONS[@]}"; do
    [[ $i -gt 0 ]] && printf ','
    printf '"%s"' "$(esc "${REASONS[$i]}")"
  done
  printf ']}\n'
else
  echo "NT addon load check — addon=$ADDON host=$NT_ADDON_HOST"
  echo "  expected ADDON_VERSION : $EXPECT_VERSION"
  echo "  expected .cs sha256    : $EXPECT_SHA"
  echo "  deployed .cs sha256    : $CS_SHA"
  echo "  A1 source_current      : $A1"
  echo "  A2 assembly_compiled   : $A2"
  echo "  A3 process_loaded      : $A3"
  [[ "$ADDON" == tick-heartbeat ]] && echo "  A4 configuration_ready : $A4"
  echo "  VERDICT                : $VERDICT"
  for r in "${REASONS[@]}"; do echo "  ! $r"; done
fi

[[ "$VERDICT" == loaded ]] && exit 0
exit 1
