#!/usr/bin/env bash
# Hermetic tests for scripts/nt_addon_loaded_check.sh (issue #1360).
#
# The SSH/PowerShell transport is bypassed via --from-probe, but every assertion
# below runs the REAL decision logic against a probe payload in the exact wire
# format the live probe emits (case "drift-real" is a byte-for-byte capture taken
# from nt-windows on 2026-08-10). Expected sha256/ADDON_VERSION are read from the
# repo file by the script itself, so the synthetic green fixtures are generated
# from that same file here and cannot drift apart from it.
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
CHECK="$REPO_ROOT/scripts/nt_addon_loaded_check.sh"
REPO_CS="$REPO_ROOT/services/nt-webhook/RalphFillsExporter.cs"

[[ -x "$CHECK" || -r "$CHECK" ]] || { echo "FATAL: $CHECK not found" >&2; exit 2; }
[[ -r "$REPO_CS" ]] || { echo "FATAL: $REPO_CS not found" >&2; exit 2; }

PASS=0; FAIL=0
ok()  { echo "  PASS: $1"; PASS=$((PASS + 1)); }
bad() { echo "  FAIL: $1"; FAIL=$((FAIL + 1)); }

if command -v sha256sum >/dev/null 2>&1; then
  GOOD_SHA="$(sha256sum "$REPO_CS" | awk '{print $1}')"
else
  GOOD_SHA="$(shasum -a 256 "$REPO_CS" | awk '{print $1}')"
fi
GOOD_VER="$(sed -n 's/.*ADDON_VERSION[[:space:]]*=[[:space:]]*"\([^"]*\)".*/\1/p' "$REPO_CS" | head -1)"
STALE_SHA="3df0d1a5d3e8ec69b310dcfb3ccb6130c29a8bc081797f1fd1fdb464d103764e"

T="$(mktemp -d)"
trap 'rm -rf "$T"' EXIT

# Emit a probe payload. $1 cs-sha, $2 dll-mtime, $3 proc-start (or "none"),
# $4.. = markers present in the DLL.
mk_probe() {
  local sha="$1" dllm="$2" proc="$3"; shift 3
  local present=" $* "
  {
    echo "PROBE|v1"
    echo 'CS_PATH|C:\Users\Administrator\Documents\NinjaTrader 8\bin\Custom\AddOns\RalphFillsExporter.cs'
    echo "CS_SHA|$sha"
    echo "CS_SIZE|51693"
    echo "CS_MTIME|$((dllm - 300))"
    echo 'DLL_PATH|C:\Users\Administrator\Documents\NinjaTrader 8\bin\Custom\NinjaTrader.Custom.dll'
    echo "DLL_MTIME|$dllm"
    echo "DLL_SIZE|1431040"
    for n in "$GOOD_VER" FILL_REPLAY_SUPPRESSED FILL_ORDER_UNRESOLVED GRID_EXPORT_DONE; do
      if [[ "$present" == *" $n "* ]]; then echo "DLLSTR|$n|True"; else echo "DLLSTR|$n|False"; fi
    done
    if [[ "$proc" == none ]]; then echo "NTPROC|none"; else echo "NTPROC|896|$proc"; fi
    echo "PROBE_END"
  }
}

ALL_MARKERS=("$GOOD_VER" FILL_REPLAY_SUPPRESSED FILL_ORDER_UNRESOLVED GRID_EXPORT_DONE)

run_case() {           # run_case <name> <fixture> ; sets OUT / RC
  OUT="$(bash "$CHECK" --from-probe "$2" 2>&1)"; RC=$?
}

echo "nt_addon_loaded_check: assertion matrix"

# --- 1. real capture from nt-windows 2026-08-10: nothing deployed at all ------
cat >"$T/drift-real.probe" <<EOF
PROBE|v1
CS_PATH|C:\\Users\\Administrator\\Documents\\NinjaTrader 8\\bin\\Custom\\AddOns\\RalphFillsExporter.cs
CS_SHA|$STALE_SHA
CS_SIZE|29889
CS_MTIME|1786144174
DLL_PATH|C:\\Users\\Administrator\\Documents\\NinjaTrader 8\\bin\\Custom\\NinjaTrader.Custom.dll
DLL_MTIME|1786144434
DLL_SIZE|1431040
DLLSTR|$GOOD_VER|False
DLLSTR|FILL_REPLAY_SUPPRESSED|False
DLLSTR|FILL_ORDER_UNRESOLVED|False
DLLSTR|GRID_EXPORT_DONE|False
NTPROC|896|1786111835
PROBE_END
EOF
run_case real "$T/drift-real.probe"
[[ $RC -eq 1 ]] && ok "real drift capture exits 1" || bad "real drift capture exit $RC (want 1)"
grep -q 'A1 source_current      : fail' <<<"$OUT" && ok "real: A1 fails" || bad "real: A1 should fail"
grep -q 'A2 assembly_compiled   : fail' <<<"$OUT" && ok "real: A2 fails" || bad "real: A2 should fail"
grep -q 'A3 process_loaded      : fail' <<<"$OUT" && ok "real: A3 fails" || bad "real: A3 should fail"
grep -q 'VERDICT                : drift' <<<"$OUT" && ok "real: verdict drift" || bad "real: verdict wrong"

# --- 2. fully deployed: copied, compiled, restarted --------------------------
mk_probe "$GOOD_SHA" 1786200000 1786200600 "${ALL_MARKERS[@]}" >"$T/green.probe"
run_case green "$T/green.probe"
[[ $RC -eq 0 ]] && ok "fully deployed exits 0" || bad "fully deployed exit $RC (want 0); out=$OUT"
grep -q 'VERDICT                : loaded' <<<"$OUT" && ok "green: verdict loaded" || bad "green: verdict wrong"

# --- 3. copied + compiled but NT never restarted -----------------------------
# The single most likely half-deploy: proc predates the DLL it should have loaded.
mk_probe "$GOOD_SHA" 1786200000 1786199000 "${ALL_MARKERS[@]}" >"$T/norestart.probe"
run_case norestart "$T/norestart.probe"
[[ $RC -eq 1 ]] && ok "no-restart exits 1" || bad "no-restart exit $RC (want 1)"
grep -q 'A1 source_current      : pass' <<<"$OUT" && ok "no-restart: A1 passes" || bad "no-restart: A1 should pass"
grep -q 'A2 assembly_compiled   : pass' <<<"$OUT" && ok "no-restart: A2 passes" || bad "no-restart: A2 should pass"
grep -q 'A3 process_loaded      : fail' <<<"$OUT" && ok "no-restart: A3 isolates the failure" || bad "no-restart: A3 should fail"
grep -q 'never restarted' <<<"$OUT" && ok "no-restart: reason names the restart" || bad "no-restart: reason unclear"

# --- 4. copied + restarted but F5 never pressed ------------------------------
mk_probe "$GOOD_SHA" 1786200000 1786200600 >"$T/nocompile.probe"
run_case nocompile "$T/nocompile.probe"
[[ $RC -eq 1 ]] && ok "no-compile exits 1" || bad "no-compile exit $RC (want 1)"
grep -q 'A1 source_current      : pass' <<<"$OUT" && ok "no-compile: A1 passes" || bad "no-compile: A1 should pass"
grep -q 'A2 assembly_compiled   : fail' <<<"$OUT" && ok "no-compile: A2 isolates the failure" || bad "no-compile: A2 should fail"
grep -q 'A3 process_loaded      : pass' <<<"$OUT" && ok "no-compile: A3 passes" || bad "no-compile: A3 should pass"
grep -q 'F5 was never pressed' <<<"$OUT" && ok "no-compile: reason names F5" || bad "no-compile: reason unclear"

# --- 5. version bumped but the behaviour markers are absent ------------------
# Guards the whole premise of issue #1360: the ADDON_VERSION string alone is the
# drift signal that lied for three months. A matching version is NOT sufficient.
mk_probe "$GOOD_SHA" 1786200000 1786200600 "$GOOD_VER" >"$T/veronly.probe"
run_case veronly "$T/veronly.probe"
[[ $RC -eq 1 ]] && ok "version-only exits 1" || bad "version-only exit $RC (want 1)"
grep -q 'A2 assembly_compiled   : fail' <<<"$OUT" && ok "version-only: version alone does not satisfy A2" || bad "version-only: A2 should fail"
grep -q 'FILL_REPLAY_SUPPRESSED' <<<"$OUT" && ok "version-only: names the missing marker" || bad "version-only: marker not named"

# --- 6. NinjaTrader not running ----------------------------------------------
mk_probe "$GOOD_SHA" 1786200000 none "${ALL_MARKERS[@]}" >"$T/noproc.probe"
run_case noproc "$T/noproc.probe"
[[ $RC -eq 1 ]] && ok "NT-not-running exits 1" || bad "NT-not-running exit $RC (want 1)"
grep -q 'no NinjaTrader process is running' <<<"$OUT" && ok "NT-not-running: reason is explicit" || bad "NT-not-running: reason unclear"

# --- 7. truncated payload must be LOUD, never a silent pass ------------------
mk_probe "$GOOD_SHA" 1786200000 1786200600 "${ALL_MARKERS[@]}" | grep -v '^PROBE_END' >"$T/trunc.probe"
run_case trunc "$T/trunc.probe"
[[ $RC -eq 2 ]] && ok "truncated payload exits 2 (not 0)" || bad "truncated payload exit $RC (want 2)"
grep -q 'truncated' <<<"$OUT" && ok "truncated: says truncated" || bad "truncated: message unclear"

# --- 8. plumbing works, payload is garbage ----------------------------------
printf 'The term is not recognized as a cmdlet\n' >"$T/garbage.probe"
run_case garbage "$T/garbage.probe"
[[ $RC -eq 2 ]] && ok "garbage payload exits 2" || bad "garbage payload exit $RC (want 2)"

: >"$T/empty.probe"
run_case empty "$T/empty.probe"
[[ $RC -eq 2 ]] && ok "empty payload exits 2" || bad "empty payload exit $RC (want 2)"

# --- 9. header present but a required field dropped -------------------------
mk_probe "$GOOD_SHA" 1786200000 1786200600 "${ALL_MARKERS[@]}" | grep -v '^NTPROC' >"$T/nontproc.probe"
run_case nontproc "$T/nontproc.probe"
[[ $RC -eq 2 ]] && ok "missing NTPROC exits 2" || bad "missing NTPROC exit $RC (want 2)"

mk_probe "$GOOD_SHA" 1786200000 1786200600 "${ALL_MARKERS[@]}" | sed 's/^NTPROC|896|.*/NTPROC|896/' >"$T/badproc.probe"
run_case badproc "$T/badproc.probe"
[[ $RC -eq 2 ]] && ok "malformed NTPROC row exits 2" || bad "malformed NTPROC row exit $RC (want 2)"

# --- 10. addon source missing entirely --------------------------------------
mk_probe "MISSING" 1786200000 1786200600 "${ALL_MARKERS[@]}" >"$T/nocs.probe"
run_case nocs "$T/nocs.probe"
[[ $RC -eq 1 ]] && ok "absent .cs exits 1" || bad "absent .cs exit $RC (want 1)"
grep -q 'is absent' <<<"$OUT" && ok "absent .cs: reason is explicit" || bad "absent .cs: reason unclear"

# --- 11. CRLF + CLIXML noise survives (real SSH transport shape) ------------
{ printf '#< CLIXML\r\n'; printf '<Objs Version="1.1.0.1">\r\n';
  mk_probe "$GOOD_SHA" 1786200000 1786200600 "${ALL_MARKERS[@]}" | sed 's/$/\r/'; } >"$T/noisy.probe"
run_case noisy "$T/noisy.probe"
[[ $RC -eq 0 ]] && ok "CLIXML/CRLF noise is stripped" || bad "noisy payload exit $RC (want 0); out=$OUT"

# --- 12. JSON mode -----------------------------------------------------------
JOUT="$(bash "$CHECK" --from-probe "$T/drift-real.probe" --json 2>&1)"; JRC=$?
[[ $JRC -eq 1 ]] && ok "--json preserves the exit code" || bad "--json exit $JRC (want 1)"
if command -v jq >/dev/null 2>&1; then
  jq -e '.verdict=="drift" and (.assertions.process_loaded=="fail") and (.reasons|length)==3' >/dev/null 2>&1 <<<"$JOUT" \
    && ok "--json emits a parseable, correct object" || bad "--json object wrong: $JOUT"
else
  grep -q '"verdict":"drift"' <<<"$JOUT" && ok "--json emits verdict (jq absent)" || bad "--json missing verdict"
fi
JOUT2="$(bash "$CHECK" --from-probe "$T/green.probe" --json 2>&1)"; JRC2=$?
[[ $JRC2 -eq 0 ]] && grep -q '"verdict":"loaded"' <<<"$JOUT2" \
  && ok "--json green case" || bad "--json green case wrong (rc=$JRC2): $JOUT2"

# --- 13. usage errors --------------------------------------------------------
bash "$CHECK" --from-probe /nonexistent/probe >/dev/null 2>&1
[[ $? -eq 2 ]] && ok "unreadable probe file exits 2" || bad "unreadable probe file wrong exit"
bash "$CHECK" --bogus-flag >/dev/null 2>&1
[[ $? -eq 2 ]] && ok "unknown flag exits 2" || bad "unknown flag wrong exit"
bash "$CHECK" --from-probe >/dev/null 2>&1
[[ $? -eq 2 ]] && ok "--from-probe without value exits 2" || bad "--from-probe without value wrong exit"

# --- 14. expectations really are derived from the repo file, not hardcoded ---
FAKE="$T/fake.cs"
sed 's/private const string ADDON_VERSION   = "[^"]*"/private const string ADDON_VERSION   = "v9999-99-99-synthetic"/' \
  "$REPO_CS" >"$FAKE"
if command -v sha256sum >/dev/null 2>&1; then
  FAKE_SHA="$(sha256sum "$FAKE" | awk '{print $1}')"
else
  FAKE_SHA="$(shasum -a 256 "$FAKE" | awk '{print $1}')"
fi
{
  echo "PROBE|v1"; echo "CS_SHA|$FAKE_SHA"; echo "DLL_PATH|x"; echo "DLL_MTIME|1786200000"
  echo "DLLSTR|v9999-99-99-synthetic|True"
  echo "DLLSTR|FILL_REPLAY_SUPPRESSED|True"
  echo "DLLSTR|FILL_ORDER_UNRESOLVED|True"
  echo "DLLSTR|GRID_EXPORT_DONE|True"
  echo "NTPROC|896|1786200600"; echo "PROBE_END"
} >"$T/rebased.probe"
NT_ADDON_REPO_CS="$FAKE" bash "$CHECK" --from-probe "$T/rebased.probe" >/dev/null 2>&1
[[ $? -eq 0 ]] && ok "expectations track the repo file (version bump does not stale the check)" \
               || bad "expectations appear hardcoded — a bumped ADDON_VERSION broke the green path"
# ...and the same payload must FAIL against the real repo file.
bash "$CHECK" --from-probe "$T/rebased.probe" >/dev/null 2>&1
[[ $? -eq 1 ]] && ok "a foreign build does not pass against the real repo file" \
               || bad "foreign build wrongly accepted against the real repo file"

# --- 15. probe fields must not reach bash arithmetic unvalidated -------------
# (( x )) recursively evaluates x's VALUE, so an array subscript in a numeric
# field is command execution. --from-probe accepts an arbitrary file, so every
# numeric field is untrusted. Each case must exit 2 AND leave no side effect.
#
# The subscript names PATH deliberately. An unbound name (`a[$(...)]`) is aborted
# by `set -u` before the substitution runs, so it would make this test pass for
# the wrong reason; a BOUND name gets no such protection. Verified against the
# pre-guard build, which both wrote the canary and returned "VERDICT: loaded".
inject_case() {                       # inject_case <name> <sed-expr>
  local name="$1" expr="$2" canary="$T/pwned-$1"
  mk_probe "$GOOD_SHA" 1786200000 1786200600 "${ALL_MARKERS[@]}" \
    | sed "$expr" >"$T/inj-$name.probe"
  bash "$CHECK" --from-probe "$T/inj-$name.probe" >/dev/null 2>&1
  local rc=$?
  [[ $rc -eq 2 ]] && ok "injection via $name exits 2" || bad "injection via $name exit $rc (want 2)"
  [[ ! -e "$canary" ]] && ok "injection via $name executed nothing" || bad "injection via $name EXECUTED — canary written"
}
inject_case NTPROC   "s#^NTPROC|896|.*#NTPROC|896|PATH[\$(touch $T/pwned-NTPROC)]#"
inject_case DLLMTIME "s#^DLL_MTIME|.*#DLL_MTIME|PATH[\$(touch $T/pwned-DLLMTIME)]#"

mk_probe "not-a-sha" 1786200000 1786200600 "${ALL_MARKERS[@]}" >"$T/badsha.probe"
run_case badsha "$T/badsha.probe"
[[ $RC -eq 2 ]] && ok "non-sha256 CS_SHA exits 2" || bad "non-sha256 CS_SHA exit $RC (want 2)"

echo
echo "  passed=$PASS failed=$FAIL"
[[ $FAIL -eq 0 ]] || exit 1
