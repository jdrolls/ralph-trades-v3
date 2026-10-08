#!/usr/bin/env bash
# Stub-harness for pull_nt_csv_from_windows.sh (issue #1560, FixIssue ISC-1).
# Replaces ssh/scp/curl with controlled stubs and asserts the script's control flow:
#   1. upstream present, nothing local        → exit 0, NT_CSV_PULL=pulled, file lands
#   2. size+hash-identical local copy            → already-present, NO scp, no telegram
#   3. same-size corrupted local copy            → re-pulled and repaired
#   4. no export for the date (weekend)          → absent-upstream, exit 0, NO telegram
#   5. hop1 empty, hop2 holds it                 → pulled from the hop2 path
#   6. several same-date exports                 → the chronologically LAST one is chosen
#   7. Windows transport/enumeration failure     → exit 1 + alert, never quiet absent
#   8. failed replacement of known-stale local copy → exit 1 + alert, stale copy removed
#      (scp, size, or SHA-256 mismatch leaves nothing published)
#   9. missing alert credentials                 → explicit TELEGRAM_POST_FAILED marker
#
# No network, no real hosts. Run: bash scripts/__tests__/pull_nt_csv_from_windows.test.sh

set -uo pipefail
# Issue #2104: notify.sh defaults to RALPH_TELEGRAM_MODE=off (no Telegram send);
# this harness asserts on Telegram sends, so it runs in `all` mode.
export RALPH_TELEGRAM_MODE=all

SCRIPT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
TARGET="$SCRIPT_DIR/pull_nt_csv_from_windows.sh"
[ -f "$TARGET" ] || { echo "FAIL: target script not found at $TARGET"; exit 1; }

PASS=0 FAIL=0
ok()  { echo "  ✓ $1"; PASS=$((PASS+1)); }
bad() { echo "  ✗ $1"; FAIL=$((FAIL+1)); }

# The CI container mounts /tmp noexec; keep executable stubs beneath the repo.
WORK="$(mktemp -d "$SCRIPT_DIR/.nt-csv-pull-test.XXXXXX")"
trap 'rm -rf "$WORK"' EXIT

STUBS="$WORK/stubs"
mkdir -p "$STUBS"

# ── ssh stub: answers the PowerShell listing per hop dir ─────────────────────────
# HOP1_LISTING / HOP2_LISTING carry "<size><TAB><sha256><TAB><name>" lines. SSH_RC forces a
# transport failure; SSH_NO_SENTINEL simulates a probe that returns 0 with garbage
# (the fail-open this script must refuse to parse as "no files").
cat > "$STUBS/ssh" <<'STUB'
#!/usr/bin/env bash
[ "${SSH_RC:-0}" -eq 0 ] || exit "$SSH_RC"
cmd="$*"
if [ "${SSH_ENUMERATION_ERROR:-0}" -eq 1 ]; then
  case "$cmd" in
    *"ErrorActionPreference = 'Stop'"*"Get-ChildItem"*"-ErrorAction Stop"*"Get-FileHash"*"-ErrorAction Stop"*)
      echo 'NTPULL_ERROR: Access to the path is denied' >&2
      exit 23
      ;;
    *) echo "NTPULL_OK"; exit 0 ;;
  esac
fi
case "$cmd" in
  *"C:/backtests"*)  printf '%s' "${HOP1_LISTING:-}" ;;
  *"Documents/backtests"*) printf '%s' "${HOP2_LISTING:-}" ;;
esac
[ -n "${HOP1_LISTING:-}${HOP2_LISTING:-}" ] && echo
[ "${SSH_NO_SENTINEL:-0}" -eq 1 ] || echo "NTPULL_OK"
exit 0
STUB

# ── scp stub: copies SCP_FIXTURE to the destination (last argv) ──────────────────
cat > "$STUBS/scp" <<'STUB'
#!/usr/bin/env bash
echo "SCP_CALLED" >> "$CALLS_DIR/scp.calls"
[ "${SCP_RC:-0}" -eq 0 ] || exit "$SCP_RC"
dest="${@: -1}"
cp "$SCP_FIXTURE" "$dest"
STUB

cat > "$STUBS/curl" <<'STUB'
#!/usr/bin/env bash
echo "CURL_CALLED" >> "$CALLS_DIR/curl.calls"
echo "200"
STUB
chmod +x "$STUBS/ssh" "$STUBS/scp" "$STUBS/curl"

ENVF="$WORK/engine.env"
printf 'TELEGRAM_BOT_TOKEN=stubtoken\nTELEGRAM_CHAT_ID=123\n' > "$ENVF"

NAME='NinjaTrader Grid 2026-08-10 04-05 PM.csv'
NAME_LATE='NinjaTrader Grid 2026-08-10 07-11 PM.csv'
NAME_MORNING='NinjaTrader Grid 2026-08-10 11-30 AM.csv'

sha256_file() {
  local file="$1"
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$file" | cut -d ' ' -f1
  elif command -v shasum >/dev/null 2>&1; then
    shasum -a 256 "$file" | cut -d ' ' -f1
  else
    echo "FAIL: neither sha256sum nor shasum is available for SHA-256 assertions" >&2
    return 1
  fi
}

FIXTURE="$WORK/fixture.csv"
printf 'a%.0s' $(seq 1 500) > "$FIXTURE"
FIXTURE_SIZE="$(wc -c < "$FIXTURE" | tr -d ' ')"
FIXTURE_HASH="$(sha256_file "$FIXTURE")" || { echo "FAIL: cannot hash fixture"; exit 1; }
row() { printf '%s\t%s\t%s' "$FIXTURE_SIZE" "$FIXTURE_HASH" "$1"; }

# invoke <destdir> — extra env comes from the caller's exported vars. Sets OUT / RC.
invoke() {
  local dest="$1"; shift
  : > "$WORK/curl.calls"; : > "$WORK/scp.calls"
  OUT="$(env -u TELEGRAM_BOT_TOKEN -u TELEGRAM_CHAT_ID \
         CALLS_DIR="$WORK" \
         SCP_FIXTURE="$FIXTURE" \
         NT_CSV_WINDOWS_HOST="stub-win" \
         NT_CSV_LOCAL_DIR="$dest" \
         NT_CSV_ENV_FILE="$ENVF" \
         SSH_BIN="$STUBS/ssh" SCP_BIN="$STUBS/scp" CURL_BIN="$STUBS/curl" \
         "$@" bash "$TARGET" 2026-08-10 2>&1)"
  RC=$?
}

echo "TEST 1: upstream present, nothing local → pulled, file lands, no telegram"
D="$WORK/d1"; mkdir -p "$D"
invoke "$D" HOP1_LISTING="$(row "$NAME")"
[ "$RC" -eq 0 ] && ok "exit 0" || { bad "exit $RC (want 0)"; echo "$OUT" | sed 's/^/     /'; }
echo "$OUT" | grep -q "^NT_CSV_PULL=pulled " && ok "verdict pulled" || bad "no pulled verdict"
[ -f "$D/$NAME" ] && ok "file landed under its exact basename" || bad "file did not land"
[ "$(wc -c < "$D/$NAME" | tr -d ' ')" = "$FIXTURE_SIZE" ] && ok "landed size matches" || bad "landed size wrong"
[ -s "$WORK/curl.calls" ] && bad "telegram fired on success" || ok "no telegram on success"

echo ""
echo "TEST 2: byte-identical local copy → already-present, no scp, no telegram"
invoke "$D" HOP1_LISTING="$(row "$NAME")"
[ "$RC" -eq 0 ] && ok "exit 0" || bad "exit $RC (want 0)"
echo "$OUT" | grep -q "^NT_CSV_PULL=already-present " && ok "verdict already-present" || bad "no already-present verdict"
[ -s "$WORK/scp.calls" ] && bad "scp ran despite identical local copy" || ok "no scp on already-present"
[ -s "$WORK/curl.calls" ] && bad "telegram fired" || ok "no telegram"

echo ""
echo "TEST 3: same-size corrupted local copy → re-pulled by SHA-256"
printf 'b%.0s' $(seq 1 500) > "$D/$NAME"
invoke "$D" HOP1_LISTING="$(row "$NAME")"
[ "$RC" -eq 0 ] && ok "exit 0" || bad "exit $RC (want 0)"
echo "$OUT" | grep -q "^NT_CSV_PULL=pulled " && ok "corrupt copy re-pulled" || bad "corrupt copy accepted as already-present"
[ -s "$WORK/scp.calls" ] && ok "scp repaired same-size corruption" || bad "scp did not repair same-size corruption"
REPAIRED_HASH="$(sha256_file "$D/$NAME")" && [ "$REPAIRED_HASH" = "$FIXTURE_HASH" ] && ok "repaired content hash matches" || bad "repaired content hash wrong"

echo ""
echo "TEST 4: no export for the date → absent-upstream, exit 0, no telegram"
D3="$WORK/d3"; mkdir -p "$D3"
invoke "$D3" HOP1_LISTING="" HOP2_LISTING=""
[ "$RC" -eq 0 ] && ok "exit 0 (weekend/holiday is not a failure)" || bad "exit $RC (want 0)"
echo "$OUT" | grep -q "^NT_CSV_PULL=absent-upstream " && ok "verdict absent-upstream" || bad "no absent-upstream verdict"
[ -s "$WORK/curl.calls" ] && bad "telegram fired on a quiet day" || ok "no telegram on a quiet day"

echo ""
echo "TEST 5: hop1 empty, hop2 holds it → pulled from the hop2 path"
D4="$WORK/d4"; mkdir -p "$D4"
invoke "$D4" HOP1_LISTING="" HOP2_LISTING="$(row "$NAME")"
[ "$RC" -eq 0 ] && ok "exit 0" || bad "exit $RC (want 0)"
echo "$OUT" | grep -q "source=C:/Users/Administrator/Documents/backtests" && ok "fell back to hop2" || { bad "did not fall back to hop2"; echo "$OUT" | sed 's/^/     /'; }
[ -f "$D4/$NAME" ] && ok "file landed" || bad "file did not land"

echo ""
echo "TEST 6: several same-date exports → chronologically LAST one chosen"
D5="$WORK/d5"; mkdir -p "$D5"
invoke "$D5" HOP1_LISTING="$(row "$NAME_MORNING")
$(row "$NAME_LATE")
$(row "$NAME")"
echo "$OUT" | grep -Fq "file=$NAME_LATE" && ok "picked 07-11 PM over 04-05 PM and 11-30 AM" || { bad "wrong export chosen"; echo "$OUT" | sed 's/^/     /'; }

echo ""
echo "TEST 7: Windows probe unreachable → exit 1 + ERROR + telegram (not absent-upstream)"
D6="$WORK/d6"; mkdir -p "$D6"
invoke "$D6" SSH_RC=255
[ "$RC" -eq 1 ] && ok "exit 1" || bad "exit $RC (want 1)"
echo "$OUT" | grep -q "ERROR:.*unreachable" && ok "names the unreachable probe" || bad "no unreachable ERROR line"
echo "$OUT" | grep -q "NT_CSV_PULL=" && bad "emitted a verdict on a transport failure" || ok "no verdict on transport failure"
grep -q "CURL_CALLED" "$WORK/curl.calls" 2>/dev/null && ok "telegram alert fired" || bad "telegram NOT fired"

echo ""
echo "TEST 7b: probe returns 0 without the sentinel → still loud, never 'absent'"
invoke "$D6" SSH_NO_SENTINEL=1 HOP1_LISTING="" HOP2_LISTING=""
[ "$RC" -eq 1 ] && ok "exit 1" || bad "exit $RC (want 1)"
echo "$OUT" | grep -q "NT_CSV_PULL=absent-upstream" && bad "garbled probe read as a quiet day" || ok "garbled probe not read as a quiet day"

echo ""
echo "TEST 7c: PowerShell enumeration error stops before NTPULL_OK and fails loud"
invoke "$D6" SSH_ENUMERATION_ERROR=1
[ "$RC" -eq 1 ] && ok "enumeration error exits 1" || bad "enumeration error exit $RC (want 1)"
echo "$OUT" | grep -q "NT_CSV_PULL=absent-upstream" && bad "enumeration error read as a quiet day" || ok "enumeration error not read as quiet"
echo "$OUT" | grep -Fq 'NTPULL_ERROR: Access to the path is denied' && ok "PowerShell error context reaches the journal" || bad "PowerShell error context was suppressed"
grep -q "CURL_CALLED" "$WORK/curl.calls" 2>/dev/null && ok "enumeration error alert fired" || bad "enumeration error alert missing"

echo ""
echo "TEST 8: same-size stale local copy + scp failure → exit 1, stale evidence removed"
D7="$WORK/d7"; mkdir -p "$D7"
printf 'b%.0s' $(seq 1 500) > "$D7/$NAME"
invoke "$D7" HOP1_LISTING="$(row "$NAME")" SCP_RC=1
[ "$RC" -eq 1 ] && ok "exit 1" || bad "exit $RC (want 1)"
grep -q "CURL_CALLED" "$WORK/curl.calls" 2>/dev/null && ok "telegram alert fired" || bad "telegram NOT fired"
[ -f "$D7/$NAME" ] && bad "known-stale file remained after scp failure" || ok "stale destination removed before scp"
[ -z "$(ls -A "$D7")" ] && ok "no partial left behind" || { bad "partial left behind"; ls -A "$D7" | sed 's/^/     /'; }

echo ""
echo "TEST 9: remote size disagrees with what landed → exit 1 + telegram, nothing published"
D8="$WORK/d8"; mkdir -p "$D8"
invoke "$D8" HOP1_LISTING="999999	$FIXTURE_HASH	$NAME"
[ "$RC" -eq 1 ] && ok "exit 1" || bad "exit $RC (want 1)"
echo "$OUT" | grep -q "size mismatch" && ok "names the size mismatch" || bad "no size-mismatch error"
grep -q "CURL_CALLED" "$WORK/curl.calls" 2>/dev/null && ok "telegram alert fired" || bad "telegram NOT fired"
[ -f "$D8/$NAME" ] && bad "published a short file" || ok "nothing published"
[ -z "$(ls -A "$D8")" ] && ok "no partial left behind" || bad "partial left behind"

echo ""
echo "TEST 9b: remote SHA-256 disagrees with landed content → exit 1, nothing published"
D9B="$WORK/d9b"; mkdir -p "$D9B"
BAD_HASH="$(printf '0%.0s' $(seq 1 64))"
invoke "$D9B" HOP1_LISTING="$FIXTURE_SIZE	$BAD_HASH	$NAME"
[ "$RC" -eq 1 ] && ok "exit 1" || bad "exit $RC (want 1)"
echo "$OUT" | grep -q "SHA-256 mismatch" && ok "names the SHA-256 mismatch" || bad "no SHA-256 mismatch error"
[ -f "$D9B/$NAME" ] && bad "published hash-mismatched file" || ok "hash-mismatched file not published"
[ -z "$(ls -A "$D9B")" ] && ok "no hash-mismatch partial left behind" || bad "hash-mismatch partial left behind"

echo ""
echo "TEST 10: missing alert credentials are observable, never silently successful"
D10="$WORK/d10"; mkdir -p "$D10"
EMPTY_ENVF="$WORK/empty.env"; : > "$EMPTY_ENVF"
invoke "$D10" SSH_RC=255 NT_CSV_ENV_FILE="$EMPTY_ENVF"
[ "$RC" -eq 1 ] && ok "pull failure remains nonzero" || bad "pull failure exit $RC (want 1)"
echo "$OUT" | grep -q "TELEGRAM_POST_FAILED" && ok "missing alert credentials surfaced" || { bad "missing credentials were silent"; echo "$OUT" | sed 's/^/     /'; }
[ -s "$WORK/curl.calls" ] && bad "curl ran without credentials" || ok "no credentialless Telegram request"

echo ""
echo "─────────────────────────────────────────"
echo "PASS: $PASS   FAIL: $FAIL"
[ "$FAIL" -eq 0 ] || exit 1
