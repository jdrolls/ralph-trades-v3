#!/usr/bin/env bash
# pull_nt_csv_from_windows.sh — pull the day's NinjaTrader Grid CSV DIRECTLY from the
# Windows NT host onto the audit host (ralph-live).  Issue #1560.
#
# WHY THIS EXISTS
#   The post-market audit's NT CSV cross-reference reads ~/live/ninjatrader/backtests/
#   ON THE AUDIT HOST (ralph-live).  Until now the only delivery path was:
#
#       nt-windows  --Syncthing-->  Mac laptop  --rsync (launchd)-->  ralph-live
#
#   That routes a money-path attestation layer through a laptop, and every hop in it
#   has failed in production at least once: the launchd bridge rsync'd to a stale path
#   (#824), was invoked non-executably (#932), slept through its calendar window
#   (#1433), and on 2026-08-10 (#1560) Syncthing itself stalled — the Windows→Mac link
#   was CONNECTED but stuck at needItems=2 / needBytes=224267 two hours after the
#   export, so the Mac never received the CSV and the bridge correctly shipped a set
#   that did not contain it.  Seven "[Audit Degraded] NT CSV cross-reference skipped"
#   issues in ten weeks (#824 #861 #887 #932 #976 #1433 #1560) all trace to hop3/hop4.
#
#   ralph-live already has direct SSH to nt-windows (the same access the copier
#   coverage reconciler uses to read CopyTrading.xml).  This script uses it to fetch
#   the CSV straight from the exporter's own output folder, so the audit no longer
#   depends on Syncthing or on the Mac being awake.  It does NOT replace the Mac
#   bridge — it is an independent second path to the same destination, and both are
#   idempotent.
#
# WHAT IT DOES
#   For a target date (default: today on the NT host's clock, America/Chicago):
#     1. Lists `NinjaTrader Grid <DATE> HH-MM (AM|PM).csv` on nt-windows — hop1
#        (C:/backtests, the exporter's own output) first, hop2 (the Syncthing-watched
#        Documents copy) as fallback.
#     2. Picks the chronologically latest matching export for that date.
#     3. Copies it into ~/live/ninjatrader/backtests/ unless its size AND SHA-256
#        match the authoritative Windows export.
#     4. Verifies the landed size and SHA-256 before publishing it.
#
#   Exactly one machine verdict line is printed:
#       NT_CSV_PULL=pulled|already-present|absent-upstream
#
#   FAILS LOUD (non-zero exit + a CRITICAL Telegram alert through the notify
#   chokepoint) on an unreachable/garbled Windows probe, a failed copy, or a size/hash
#   mismatch.  An upstream export that simply does not exist yet (weekend, holiday,
#   NT down) is NOT a failure: it exits 0 with `absent-upstream`, because the
#   post-market audit already files its own audit-degraded issue for a genuine miss
#   and a second alert would only duplicate it.
#
# USAGE
#   bash ~/live/ralph-trades-v3/scripts/pull_nt_csv_from_windows.sh [YYYY-MM-DD]
#
# Runs ON ralph-live, scheduled by scripts/systemd/ralph-nt-csv-pull.{service,timer}.

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# The NT export is named for the Windows host's local (Central) date, so default the
# target to Central "today" rather than UTC today — otherwise an evening re-run after
# 18:00 CT would ask for tomorrow's file.
AUDIT_DATE="${1:-$(TZ=America/Chicago date +%F)}"

SSH="${SSH_BIN:-ssh}"
SCP="${SCP_BIN:-scp}"
CURL="${CURL_BIN:-curl}"
WINDOWS_HOST="${NT_CSV_WINDOWS_HOST:-nt-windows}"
# SFTP-literal Windows paths (forward slashes, no %USERPROFILE%, no shell quoting) —
# the same contract as run_nt_csv_recheck.sh's recovery paths.
HOP1_DIR="${NT_CSV_WINDOWS_HOP1_SCP_DIR:-C:/backtests}"
HOP2_DIR="${NT_CSV_WINDOWS_HOP2_SCP_DIR:-C:/Users/Administrator/Documents/backtests}"
LOCAL_DIR="${NT_CSV_LOCAL_DIR:-$HOME/live/ninjatrader/backtests}"

log() { printf '%s [nt-csv-pull] %s\n' "$(date -u +%FT%TZ)" "$*"; }

# ── Telegram (ralph-live convention: engine/.env, also injected by the unit) ──────
ENV_FILE="${NT_CSV_ENV_FILE:-$SCRIPT_DIR/../engine/.env}"
if [ -z "${TELEGRAM_BOT_TOKEN:-}" ] && [ -f "$ENV_FILE" ]; then
  # shellcheck disable=SC1090
  . "$ENV_FILE" 2>/dev/null || true
fi

TG_TOKEN="${TELEGRAM_BOT_TOKEN:-${DORA_TELEGRAM_BOT_TOKEN:-}}"
TG_CHAT="${TELEGRAM_CHAT_ID:-${DORA_TELEGRAM_CHAT_ID:-}}"

send_telegram() {
  local text="$1"
  # The creds must be passed EXPLICITLY: sourcing the env file binds them in this
  # shell without exporting them, so notify.sh (a child process) would otherwise see
  # nothing. Missing credentials remain a loud notifier failure below.
  # Severity is load-bearing: INFO/DIGEST map to BATCH and there is no batch drain
  # (gotchas #104-105), so a failure alert must be WARNING or above to reach a phone.
  if ! TELEGRAM_BOT_TOKEN="$TG_TOKEN" TELEGRAM_CHAT_ID="$TG_CHAT" \
    RALPH_NOTIFY_CURL="$CURL" "$SCRIPT_DIR/notify.sh" \
    --type nt_csv_pull_failed --subject nt_csv_pull --severity CRITICAL \
    --source scripts/pull_nt_csv_from_windows.sh --message "$text" \
    --parse-mode none --timeout 10; then
    # Missing credentials/configuration are themselves an alert-path failure. Never
    # use --silent-on-missing-creds here: the journal marker is how the unit makes a
    # pull failure with a dark notification channel observable.
    log "TELEGRAM_POST_FAILED"
  fi
}

fail() {
  log "ERROR: $*"
  send_telegram "🚨 [nt-csv-pull] direct nt-windows→ralph-live NT Grid CSV pull FAILED for ${AUDIT_DATE}: $* — the post-market audit NT CSV cross-reference will stay degraded (issue #1560)."
  exit 1
}

[[ "$AUDIT_DATE" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]] || { echo "ERROR: date must be YYYY-MM-DD" >&2; exit 2; }
[[ "$WINDOWS_HOST" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]] || { echo "ERROR: NT CSV SSH host must be a safe host alias" >&2; exit 2; }
# The pattern must live in a variable: it contains a space, and an inline [[ =~ ]]
# operand is word-split before the regex engine ever sees it.
WIN_PATH_RE='^[A-Za-z]:/[A-Za-z0-9._/ -]*$'
for dir in "$HOP1_DIR" "$HOP2_DIR"; do
  [[ "$dir" =~ $WIN_PATH_RE && "$dir" != *..* ]] || { echo "ERROR: unsafe Windows path: $dir" >&2; exit 2; }
done
[ -n "$LOCAL_DIR" ] || { echo "ERROR: NT_CSV_LOCAL_DIR must not be empty" >&2; exit 2; }

mkdir -p "$LOCAL_DIR" || fail "cannot create local dir $LOCAL_DIR"

# ── Windows listing ──────────────────────────────────────────────────────────────
# Emits "<size><TAB><sha256><TAB><basename>" per Grid CSV, then the NTPULL_OK
# sentinel. A missing directory is an ordinary empty listing (it identifies the hop,
# not a transport failure). Enumeration/provider/ACL/hash failures terminate the
# PowerShell probe before the sentinel, so they can never masquerade as a quiet day.
ps_literal() { printf '%s' "${1//\'/\'\'}"; }

list_windows_dir() {
  local dir="$1" raw command
  # [char]9 rather than a backtick-t escape: the command crosses bash quoting, ssh's
  # argv join, and PowerShell parsing, and a literal backtick survives none of those
  # reliably. ErrorActionPreference=Stop is load-bearing: NTPULL_OK is emitted only
  # after Test-Path, enumeration, and every Get-FileHash operation complete.
  command="\$ErrorActionPreference = 'Stop'; \$dir = '$(ps_literal "$dir")'; try { if (Test-Path -LiteralPath \$dir -PathType Container -ErrorAction Stop) { Get-ChildItem -LiteralPath \$dir -File -Filter 'NinjaTrader Grid *.csv' -ErrorAction Stop | ForEach-Object { \$hash = (Get-FileHash -LiteralPath \$_.FullName -Algorithm SHA256 -ErrorAction Stop).Hash.ToLowerInvariant(); \$_.Length.ToString() + [char]9 + \$hash + [char]9 + \$_.Name } }; 'NTPULL_OK' } catch { [Console]::Error.WriteLine('NTPULL_ERROR: ' + \$_.Exception.Message); exit 23 }"
  # Preserve PowerShell/SSH stderr in the unit journal. The catch block names the
  # actual provider, ACL, enumeration, or hash failure; suppressing it would collapse
  # every probe defect into the generic caller error below.
  raw="$("$SSH" "$WINDOWS_HOST" "$command")" || return 1
  printf '%s\n' "$raw" | tr -d '\r' | grep -q '^NTPULL_OK$' || return 1
  printf '%s\n' "$raw" | tr -d '\r' | grep -v '^NTPULL_OK$'
  return 0
}

# "<size><TAB><sha256><TAB><name>" →
# "<HHMM24><TAB><size><TAB><sha256><TAB><name>" for canonical exports on AUDIT_DATE.
select_for_date() {
  local line size remainder remote_hash name hour minute meridiem hour24
  while IFS= read -r line; do
    size="${line%%$'\t'*}"
    remainder="${line#*$'\t'}"
    remote_hash="${remainder%%$'\t'*}"
    name="${remainder#*$'\t'}"
    [[ "$size" =~ ^[0-9]+$ ]] || continue
    [[ "$remote_hash" =~ ^[a-fA-F0-9]{64}$ ]] || continue
    remote_hash="$(printf '%s' "$remote_hash" | tr '[:upper:]' '[:lower:]')"
    [[ "$name" =~ ^NinjaTrader\ Grid\ ([0-9]{4}-[0-9]{2}-[0-9]{2})\ (0[1-9]|1[0-2])-([0-5][0-9])\ (AM|PM)\.csv$ ]] || continue
    [ "${BASH_REMATCH[1]}" = "$AUDIT_DATE" ] || continue
    hour="${BASH_REMATCH[2]}"; minute="${BASH_REMATCH[3]}"; meridiem="${BASH_REMATCH[4]}"
    hour24=$((10#$hour))
    if [[ "$meridiem" == AM && "$hour24" -eq 12 ]]; then
      hour24=0
    elif [[ "$meridiem" == PM && "$hour24" -ne 12 ]]; then
      hour24=$((hour24 + 12))
    fi
    printf '%02d%02d\t%s\t%s\t%s\n' "$hour24" "$((10#$minute))" "$size" "$remote_hash" "$name"
  done
}

sha256_file() {
  local file="$1"
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$file" | cut -d ' ' -f1
  elif command -v shasum >/dev/null 2>&1; then
    shasum -a 256 "$file" | cut -d ' ' -f1
  else
    return 1
  fi
}

CHOSEN_NAME=""
CHOSEN_SIZE=""
CHOSEN_HASH=""
SOURCE_DIR=""
for dir in "$HOP1_DIR" "$HOP2_DIR"; do
  listing="$(list_windows_dir "$dir")" || fail "Windows probe failed/unreachable for $WINDOWS_HOST:$dir"
  # Rows are time, size, hash, name. The latest export wins; malformed duplicate
  # timestamps resolve deterministically by size, hash, then name.
  match="$(printf '%s\n' "$listing" | select_for_date | LC_ALL=C sort -t $'\t' -k1,1n -k2,2n -k3,3 -k4,4 | tail -1)"
  if [ -n "$match" ]; then
    CHOSEN_SIZE="$(printf '%s' "$match" | cut -f2)"
    CHOSEN_HASH="$(printf '%s' "$match" | cut -f3)"
    CHOSEN_NAME="$(printf '%s' "$match" | cut -f4-)"
    SOURCE_DIR="$dir"
    break
  fi
done

if [ -z "$CHOSEN_NAME" ]; then
  log "no 'NinjaTrader Grid $AUDIT_DATE …' export on $WINDOWS_HOST (checked $HOP1_DIR, $HOP2_DIR) — nothing to pull"
  echo "NT_CSV_PULL=absent-upstream date=$AUDIT_DATE"
  exit 0
fi

DEST="$LOCAL_DIR/$CHOSEN_NAME"
if [ -f "$DEST" ]; then
  local_size="$(wc -c < "$DEST" | tr -d ' ')"
  local_hash="$(sha256_file "$DEST")" || fail "cannot compute SHA-256 for local copy $DEST"
  if [ "$local_size" = "$CHOSEN_SIZE" ] && [ "$local_hash" = "$CHOSEN_HASH" ]; then
    log "already present: $CHOSEN_NAME ($CHOSEN_SIZE bytes, sha256=$CHOSEN_HASH) from $SOURCE_DIR"
    echo "NT_CSV_PULL=already-present date=$AUDIT_DATE file=$CHOSEN_NAME bytes=$CHOSEN_SIZE sha256=$CHOSEN_HASH"
    exit 0
  fi
  log "local copy mismatch for $CHOSEN_NAME (local bytes=$local_size sha256=$local_hash; remote bytes=$CHOSEN_SIZE sha256=$CHOSEN_HASH) — removing before re-pull"
  # A mismatch against the authoritative Windows metadata means this is known-bad
  # audit evidence. Remove it before SCP so a failed replacement cannot leave it
  # available to a post-market audit.
  rm -f -- "$DEST" || fail "cannot remove stale local copy $DEST"
  [ ! -e "$DEST" ] || fail "stale local copy remains after removal: $DEST"
fi

# Land in a temp file first so a partial transfer can never be consumed as the day's
# CSV by an audit that races this pull.
TMP="$LOCAL_DIR/.nt-csv-pull.$$.part"
rm -f "$TMP"
"$SCP" -q -o BatchMode=yes "${WINDOWS_HOST}:${SOURCE_DIR}/${CHOSEN_NAME}" "$TMP" \
  || { rm -f "$TMP"; fail "scp failed for ${WINDOWS_HOST}:${SOURCE_DIR}/${CHOSEN_NAME}"; }

pulled_size="$(wc -c < "$TMP" | tr -d ' ')"
if [ "$pulled_size" != "$CHOSEN_SIZE" ]; then
  rm -f "$TMP"
  fail "size mismatch for $CHOSEN_NAME: pulled $pulled_size bytes, remote reported $CHOSEN_SIZE"
fi
pulled_hash="$(sha256_file "$TMP")" || { rm -f "$TMP"; fail "cannot compute SHA-256 for pulled $CHOSEN_NAME"; }
if [ "$pulled_hash" != "$CHOSEN_HASH" ]; then
  rm -f "$TMP"
  fail "SHA-256 mismatch for $CHOSEN_NAME: pulled $pulled_hash, remote reported $CHOSEN_HASH"
fi

# scp carries the Windows ACL-derived mode across (observed: rw----r-x), which does
# not match the 0644 the Mac bridge leaves. Normalise before publishing so the two
# delivery paths are indistinguishable to any later reader.
chmod 644 "$TMP" || log "WARN: could not chmod 644 $TMP"
mv -f "$TMP" "$DEST" || { rm -f "$TMP"; fail "cannot publish $DEST"; }

log "OK: pulled $CHOSEN_NAME ($CHOSEN_SIZE bytes, sha256=$CHOSEN_HASH) from ${WINDOWS_HOST}:${SOURCE_DIR} → $LOCAL_DIR"
echo "NT_CSV_PULL=pulled date=$AUDIT_DATE file=$CHOSEN_NAME bytes=$CHOSEN_SIZE sha256=$CHOSEN_HASH source=$SOURCE_DIR"
exit 0
