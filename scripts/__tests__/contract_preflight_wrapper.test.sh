#!/bin/bash
# contract_preflight_wrapper.test.sh — stub harness for contract-preflight-wrapper.sh (#2099).
#
# The 12:45 UTC contract preflight (#1455) must also run the Apex Copier
# coverage reconcile so a stale-contract money tab pages before the open. The
# reconcile wrapper pages on its own; its exit code must never mask or alter the
# preflight's verdict. Runs the real wrapper against stubbed python3 and a
# stubbed reconcile wrapper in a scratch tree and asserts:
#   1. preflight 0 + reconcile 0 -> exit 0, reconcile ran once, args forwarded
#   2. preflight 0 + reconcile 1 -> exit 0 (reconcile paged itself)
#   3. preflight 3 -> exit 3 captured under set -e (gotcha #81), reconcile still ran
#   4. preflight 2 + reconcile 1 -> exit 2 (preflight verdict wins)
set -uo pipefail

WRAPPER="$(cd "$(dirname "$0")/.." && pwd)/contract-preflight-wrapper.sh"
PASS=0
FAIL=0

pass() { echo "  ✓ $1"; PASS=$((PASS + 1)); }
fail() { echo "  ✗ $1"; FAIL=$((FAIL + 1)); }

make_tree() {
    local root="$1" py_exit="$2" reconcile_exit="$3"
    mkdir -p "$root/scripts" "$root/engine/.venv/bin" "$root/stubs"
    cp "$WRAPPER" "$root/scripts/contract-preflight-wrapper.sh"
    printf '#!/bin/bash\nexport PATH="%s/stubs:$PATH"\n' "$root" > "$root/engine/.venv/bin/activate"
    cat > "$root/stubs/python3" <<STUB
#!/bin/bash
echo "PREFLIGHT \$*" >> "$root/calls.log"
exit ${py_exit}
STUB
    cat > "$root/scripts/copier-coverage-reconcile-wrapper.sh" <<STUB
#!/bin/bash
echo "RECONCILE \$*" >> "$root/calls.log"
exit ${reconcile_exit}
STUB
    chmod +x "$root/stubs/python3" "$root/scripts/copier-coverage-reconcile-wrapper.sh"
}

run_case() {
    local name="$1" py_exit="$2" reconcile_exit="$3" want_rc="$4"
    local root
    root="$(mktemp -d)"
    make_tree "$root" "$py_exit" "$reconcile_exit"
    local rc=0
    bash "$root/scripts/contract-preflight-wrapper.sh" --probe-mode test > "$root/out.log" 2>&1 || rc=$?
    echo "case: $name"
    if [[ "$rc" -eq "$want_rc" ]]; then pass "exit $rc"; else fail "exit $rc (want $want_rc)"; fi
    if grep -q "^PREFLIGHT -u $root/scripts/contract_preflight.py --probe-mode test$" "$root/calls.log"; then
        pass "preflight ran with forwarded args"
    else
        fail "preflight call missing/mangled: $(cat "$root/calls.log" 2>/dev/null)"
    fi
    if [[ "$(grep -c '^RECONCILE' "$root/calls.log")" -eq 1 ]]; then
        pass "copier coverage reconcile ran exactly once"
    else
        fail "reconcile ran $(grep -c '^RECONCILE' "$root/calls.log") times"
    fi
    if [[ "$(head -n1 "$root/calls.log")" == PREFLIGHT* ]]; then
        pass "preflight ran before the reconcile"
    else
        fail "order wrong: $(cat "$root/calls.log")"
    fi
    rm -rf "$root"
}

run_case "both clean" 0 0 0
run_case "reconcile alarm does not fail the preflight" 0 1 0
run_case "preflight failure captured, reconcile still runs" 3 0 3
run_case "preflight verdict wins over reconcile" 2 1 2

echo
echo "contract_preflight_wrapper: $PASS passed, $FAIL failed"
[[ "$FAIL" -eq 0 ]]
