#!/usr/bin/env bash
# Stub-harness for ship_nt_csv_to_ralph_live.sh (issue #824, FixIssue ISC-1).
# Replaces ssh/rsync/curl with controlled stubs and asserts the script's control flow:
#   1. success stubs        → exit 0, "OK:" line, NO telegram
#   2. rsync failure        → exit 1, ERROR + telegram alert fired
#   3. remote-effect empty  → exit 1 (verifies EFFECT, not just rsync rc)
#   4. empty source dir     → exit 1 (loud, not a silent no-op)
#   5. missing telegram creds on failure → still exit 1, no crash
#
# No network, no real hosts. Run: bash scripts/__tests__/ship_nt_csv_to_ralph_live.test.sh

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
TARGET="$SCRIPT_DIR/ship_nt_csv_to_ralph_live.sh"
[ -f "$TARGET" ] || { echo "FAIL: target script not found at $TARGET"; exit 1; }

PASS=0 FAIL=0
ok()  { echo "  ✓ $1"; PASS=$((PASS+1)); }
bad() { echo "  ✗ $1"; FAIL=$((FAIL+1)); }

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

# ── Stub factory: ssh/rsync/curl with env-driven behavior + curl call recorder ──
mk_stubs() {
  local dir="$1" rsync_rc="$2" remote_has_csv="$3"
  mkdir -p "$dir"
  cat > "$dir/ssh" <<STUB
#!/usr/bin/env bash
cmd="\$2"
case "\$cmd" in
  *mkdir*) exit 0 ;;
  *find*NinjaTrader*) [ "$remote_has_csv" = "1" ] && echo "1" || echo "0"; exit 0 ;;
  *) exit 0 ;;
esac
STUB
  cat > "$dir/rsync" <<STUB
#!/usr/bin/env bash
exit $rsync_rc
STUB
  cat > "$dir/curl" <<STUB
#!/usr/bin/env bash
echo "CURL_CALLED" >> "$WORK/curl.calls"
echo "200"
STUB
  chmod +x "$dir/ssh" "$dir/rsync" "$dir/curl"
}

mk_src()   { mkdir -p "$1"; : > "$1/NinjaTrader Grid 2026-07-01 04-05 PM.csv"; }

ENVF="$WORK/dora.env"
printf 'DORA_TELEGRAM_BOT_TOKEN=stubtoken\nTELEGRAM_CHAT_ID=123\n' > "$ENVF"

# invoke <src> <stubdir> <envfile> → sets OUT / RC globals.
# env -u strips ambient TELEGRAM_* so the passed env file is the ONLY creds source
# (the Mac shell exports real TG creds; without this, the creds-missing case is masked).
invoke() {
  : > "$WORK/curl.calls"
  OUT="$(env -u TELEGRAM_BOT_TOKEN -u TELEGRAM_CHAT_ID \
             -u DORA_TELEGRAM_BOT_TOKEN -u DORA_TELEGRAM_CHAT_ID \
         NT_CSV_SRC="$1" NT_CSV_DEST_HOST="stub-host" \
         SSH_BIN="$2/ssh" RSYNC_BIN="$2/rsync" CURL_BIN="$2/curl" \
         DORA_ENV="$3" bash "$TARGET" 2>&1)"
  RC=$?
}

echo "TEST 1: happy path → exit 0, OK:, no telegram"
mk_src "$WORK/src1"; mk_stubs "$WORK/stub1" 0 1
invoke "$WORK/src1" "$WORK/stub1" "$ENVF"
[ "$RC" -eq 0 ] && ok "exit 0" || { bad "exit $RC (want 0)"; echo "$OUT" | sed 's/^/     /'; }
echo "$OUT" | grep -q "OK:" && ok "prints OK:" || bad "no OK: line"
[ -s "$WORK/curl.calls" ] && bad "telegram fired on success" || ok "no telegram on success"

echo ""
echo "TEST 2: rsync fails → exit 1 + ERROR + telegram alert"
mk_src "$WORK/src2"; mk_stubs "$WORK/stub2" 23 1
invoke "$WORK/src2" "$WORK/stub2" "$ENVF"
[ "$RC" -eq 1 ] && ok "exit 1" || bad "exit $RC (want 1)"
echo "$OUT" | grep -q "ERROR:" && ok "prints ERROR:" || bad "no ERROR: line"
grep -q "CURL_CALLED" "$WORK/curl.calls" 2>/dev/null && ok "telegram alert fired" || bad "telegram NOT fired"

echo ""
echo "TEST 3: rsync ok but remote empty → exit 1 (effect check, not rc trust)"
mk_src "$WORK/src3"; mk_stubs "$WORK/stub3" 0 0
invoke "$WORK/src3" "$WORK/stub3" "$ENVF"
[ "$RC" -eq 1 ] && ok "exit 1" || bad "exit $RC (want 1)"
echo "$OUT" | grep -q "post-rsync: no Grid CSVs" && ok "flags empty remote" || bad "did not flag empty remote"

echo ""
echo "TEST 4: empty source dir → exit 1 (loud, not silent no-op)"
mkdir -p "$WORK/src_empty"; mk_stubs "$WORK/stub4" 0 1
invoke "$WORK/src_empty" "$WORK/stub4" "$ENVF"
[ "$RC" -eq 1 ] && ok "exit 1" || bad "exit $RC (want 1)"
echo "$OUT" | grep -q "no 'NinjaTrader Grid" && ok "flags empty source" || bad "did not flag empty source"

echo ""
echo "TEST 5: missing telegram creds on failure → still exit 1, no crash"
mk_src "$WORK/src5"; mk_stubs "$WORK/stub5" 23 1
EMPTYENV="$WORK/empty.env"; : > "$EMPTYENV"
invoke "$WORK/src5" "$WORK/stub5" "$EMPTYENV"
[ "$RC" -eq 1 ] && ok "exit 1" || bad "exit $RC (want 1)"
echo "$OUT" | grep -q "TELEGRAM_CREDS_MISSING" && ok "logs creds-missing" || bad "no creds-missing log"

echo ""
echo "════════════════════════════════"
echo "PASS=$PASS FAIL=$FAIL"
[ "$FAIL" -eq 0 ] || exit 1
