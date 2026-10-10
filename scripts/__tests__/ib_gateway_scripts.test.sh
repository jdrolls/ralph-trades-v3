#!/usr/bin/env bash
# ib_gateway_scripts.test.sh — hermetic harness for scripts/ib-gateway/ (#2167).
#
# Never touches docker, iptables, sudo, or the network. Runs the REAL scripts
# against stubs and fixtures:
#   1. ibga-entrypoint.sh parses docker env-file lines exactly (spaces, '=' in
#      values, comments, blanks, CRLF, leading whitespace) and execs the manager
#   2. it fails CLOSED (exit 78) on a missing file, loose mode, wrong owner, a
#      malformed line, a duplicate key, or a missing required key — without
#      printing any secret value
#   3. run-ib-gateway.sh --dry-run prints a docker command with no secret value,
#      the stable download channel and the pinned digest; a secret key in the
#      tracked env file is refused
#   4. build parsing + floor comparison (i4jparams.conf and jar-name fallback)
#   5. firewall.sh applies the RALPH-IBG rules idempotently against a stub
#      iptables, tolerates a leading ts-input jump, and --check fails on drift
#   6. ib-gateway-guard.sh pages once per condition per day through notify.sh
#   7. units: manifest rows, system-unit absolute paths, smoke-audit SAFE on live
set -uo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
IBG="$REPO_ROOT/scripts/ib-gateway"
PASS=0
FAIL=0
pass() { echo "  ✓ $1"; PASS=$((PASS + 1)); }
fail() { echo "  ✗ $1"; FAIL=$((FAIL + 1)); }
check() { if eval "$2"; then pass "$1"; else fail "$1"; fi; }

SCRATCH="$(mktemp -d)"
trap 'rm -rf "$SCRATCH"' EXIT
MY_UID="$(id -u)"

echo "── 1. entrypoint parsing"
cat > "$SCRATCH/manager" <<'EOF'
#!/bin/bash
for k in IB_USERNAME IB_PASSWORD TOTP_KEY IBGA_VNC_PASSWORD WITH_HASH; do printf '%s=[%s]\n' "$k" "${!k-UNSET}"; done
EOF
chmod +x "$SCRATCH/manager"
SECRETS="$SCRATCH/secrets"
printf '# comment line\n\n   \nIB_USERNAME=some user\n  IB_PASSWORD=pa=ss word==\nTOTP_KEY=ABC DEF\r\n\t# indented comment\nIBGA_VNC_PASSWORD=v\nWITH_HASH=a # not a comment\n' > "$SECRETS"
chmod 0400 "$SECRETS"
run_ep() {
    RALPH_IBG_SECRETS_FILE="$1" RALPH_IBG_MANAGER="$SCRATCH/manager" RALPH_IBG_SECRETS_OWNER_UID="${2:-$MY_UID}" \
        bash "$IBG/ibga-entrypoint.sh" > "$SCRATCH/ep.out" 2> "$SCRATCH/ep.err"
}
run_ep "$SECRETS"; rc=$?
check "valid file exits 0 via exec'd manager" '[[ $rc -eq 0 ]]'
check "value with spaces kept" 'grep -qxF "IB_USERNAME=[some user]" "$SCRATCH/ep.out"'
check "'=' inside value kept (split on first =)" 'grep -qxF "IB_PASSWORD=[pa=ss word==]" "$SCRATCH/ep.out"'
check "trailing CR stripped" 'grep -qxF "TOTP_KEY=[ABC DEF]" "$SCRATCH/ep.out"'
check "inline # is literal value" 'grep -qxF "WITH_HASH=[a # not a comment]" "$SCRATCH/ep.out"'
check "stderr names count, not values" '! grep -qE "pa=ss|some user|ABC DEF" "$SCRATCH/ep.err" && grep -q "loaded 5 secret key" "$SCRATCH/ep.err"'

echo "── 2. entrypoint fails closed"
expect_78() {  # label file [owner]
    run_ep "$2" "${3:-$MY_UID}"; local r=$?
    if [[ $r -eq 78 ]] && grep -q 'FATAL' "$SCRATCH/ep.err" && ! grep -qE 'TOPSECRET' "$SCRATCH/ep.err" "$SCRATCH/ep.out"; then
        pass "$1"; else fail "$1 (rc=$r: $(cat "$SCRATCH/ep.err"))"; fi
}
mk() { printf "$2" > "$SCRATCH/$1"; chmod "${3:-0400}" "$SCRATCH/$1"; echo "$SCRATCH/$1"; }
BASEOK='IB_USERNAME=u\nIB_PASSWORD=TOPSECRET\nTOTP_KEY=t\nIBGA_VNC_PASSWORD=v\n'
expect_78 "missing file" "$SCRATCH/nope"
expect_78 "mode 0644 refused" "$(mk loose "$BASEOK" 0644)"
expect_78 "mode 0440 refused" "$(mk grp "$BASEOK" 0440)"
expect_78 "wrong owner refused" "$(mk owner "$BASEOK")" 4242
expect_78 "line without '=' refused" "$(mk noeq "${BASEOK}TOPSECRET\n")"
expect_78 "invalid key refused" "$(mk badkey "${BASEOK}BAD KEY=TOPSECRET\n")"
expect_78 "duplicate key refused" "$(mk dup "${BASEOK}IB_PASSWORD=TOPSECRET2\n")"
expect_78 "missing IBGA_VNC_PASSWORD refused" "$(mk miss 'IB_USERNAME=u\nIB_PASSWORD=TOPSECRET\nTOTP_KEY=t\n')"
expect_78 "empty TOTP_KEY refused" "$(mk empty 'IB_USERNAME=u\nIB_PASSWORD=TOPSECRET\nTOTP_KEY=\nIBGA_VNC_PASSWORD=v\n')"
check "manager not exec'd on failure" '[[ ! -s "$SCRATCH/ep.out" ]]'

echo "── 3. run-ib-gateway.sh --dry-run"
DRY="$(IBG_SECRETS_FILE="$SECRETS" bash "$IBG/run-ib-gateway.sh" --dry-run --reapply-options 2>&1)"; rc=$?
check "dry-run exits 0" '[[ $rc -eq 0 ]]'
check "no secret value in dry-run output" '! grep -qE "some user|pa=ss|ABC DEF" <<< "$DRY"'
check "secrets bind-mounted read-only, not passed as env" 'grep -q -- "$SECRETS:/run/secrets/ib-gateway.env:ro" <<< "$DRY" && ! grep -qE -- "-e (IB_PASSWORD|TOTP_KEY)" <<< "$DRY"'
check "image pinned by digest" 'grep -q "heshiming/ibga@sha256:82bba0d8befb40720b4e70be604ca57cc234cc4930ddbaf5cc45ed6f41e586c9" <<< "$DRY"'
check "--reapply-options announces marker removal" 'grep -q "skip_option_check2" <<< "$DRY"'
check "tracked env pins stable channel" 'grep -qx "IBG_DOWNLOAD_URL=https://download2.interactivebrokers.com/installers/ibgateway/stable-standalone/ibgateway-stable-standalone-linux-x64.sh" "$IBG/ib-gateway.env"'
check "tracked env sets IB_READONLY=yes" 'grep -qx "IB_READONLY=yes" "$IBG/ib-gateway.env"'
check "tracked env carries no secret key" '! grep -qE "^[[:space:]]*(IB_USERNAME|IB_PASSWORD|TOTP_KEY|IBGA_VNC_PASSWORD)=" "$IBG/ib-gateway.env"'
{ cat "$IBG/ib-gateway.env"; echo "IB_PASSWORD=x"; } > "$SCRATCH/leaky.env"
IBG_ENV_FILE="$SCRATCH/leaky.env" bash "$IBG/run-ib-gateway.sh" --dry-run > "$SCRATCH/leak.out" 2>&1; rc=$?
check "secret key in tracked env refused" '[[ $rc -ne 0 ]] && grep -q "contains secret key IB_PASSWORD" "$SCRATCH/leak.out"'
sed 's/^IB_READONLY=yes/IB_READONLY=no/' "$IBG/ib-gateway.env" > "$SCRATCH/rw.env"
IBG_ENV_FILE="$SCRATCH/rw.env" bash "$IBG/run-ib-gateway.sh" --dry-run > /dev/null 2>&1; rc=$?
check "IB_READONLY other than yes refused" '[[ $rc -ne 0 ]]'

echo "── 4. build parsing"
# shellcheck source=scripts/ib-gateway/lib.sh
source "$IBG/lib.sh"
P="$SCRATCH/prog"; mkdir -p "$P/Jts/ibgateway/.install4j" "$P/Jts/ibgateway/jars"
echo '  <variable name="buildInfo" value="Build 10.48.1c Jun 25, 2026 5:02:00 PM" />' > "$P/Jts/ibgateway/.install4j/i4jparams.conf"
touch "$P/Jts/ibgateway/jars/jts4launch-1048.jar"
check "i4jparams buildInfo parsed" '[[ "$(ibg_installed_build "$P")" == 10.48.1c ]]'
rm "$P/Jts/ibgateway/.install4j/i4jparams.conf"
check "jar-name fallback parsed" '[[ "$(ibg_installed_build "$P")" == 10.48 ]]'
check "missing install reads empty" '[[ -z "$(ibg_installed_build "$SCRATCH/none")" ]]'
ibg_build_meets_floor 10.48.1c 10.50; r1=$?; ibg_build_meets_floor 10.50.1f 10.50; r2=$?
ibg_build_meets_floor 10.51.1b 10.50; r3=$?; ibg_build_meets_floor 11.1 10.50; r4=$?; ibg_build_meets_floor "" 10.50; r5=$?
check "floor compare 10.48<10.50, 10.50/10.51/11.1 ok, empty unknown" '[[ "$r1$r2$r3$r4$r5" == 10002 ]]'
check "env key lister rejects malformed line" '! printf "A=1\nnoeq\n" | ibg_env_keys >/dev/null 2>&1'
check "env key lister --nonempty skips empty values" '[[ "$(printf "A=1\nB=\n#C=1\n" | ibg_env_keys --nonempty)" == A ]]'

echo "── 5. firewall.sh against stub iptables"
cat > "$SCRATCH/ipt.py" <<'EOF'
import json, os, sys
state = os.environ["IPT_STATE"]
st = json.load(open(state)) if os.path.exists(state) else {"order": ["INPUT"], "rules": {"INPUT": []}}
a = [x for x in sys.argv[1:] if x != "-w"]
op, chain, rest = a[0], (a[1] if len(a) > 1 else None), a[2:]
R = st["rules"]
def save(): json.dump(st, open(state, "w"))
if op == "-S":
    if chain not in R: sys.exit(1)
    print("-P INPUT ACCEPT" if chain == "INPUT" else f"-N {chain}")
    for r in R[chain]: print(f"-A {chain} {r}")
    sys.exit(0)
if op == "-N":
    if chain in R: sys.exit(1)
    R[chain] = []
elif op == "-A": R[chain].append(" ".join(rest))
elif op == "-I": R[chain].insert(int(rest[0]) - 1, " ".join(rest[1:]))
elif op == "-D": del R[chain][int(rest[0]) - 1]
elif op == "-F": R[chain] = []
elif op == "-X":
    if any(r.endswith(f"-j {chain}") for rs in R.values() for r in rs): sys.exit(1)
    del R[chain]
elif op == "-E":
    R[rest[0]] = R.pop(chain)
    for c in R: R[c] = [r[:-len(chain)] + rest[0] if r.endswith(f"-j {chain}") else r for r in R[c]]
save()
EOF
printf '#!/bin/bash\nIPT_STATE="$IPT_STATE_DIR/v4.json" exec python3 %s "$@"\n' "$SCRATCH/ipt.py" > "$SCRATCH/ipt4"
printf '#!/bin/bash\nIPT_STATE="$IPT_STATE_DIR/v6.json" exec python3 %s "$@"\n' "$SCRATCH/ipt.py" > "$SCRATCH/ipt6"
chmod +x "$SCRATCH/ipt4" "$SCRATCH/ipt6"
export IPT_STATE_DIR="$SCRATCH/fw"; mkdir -p "$IPT_STATE_DIR"
fw() { IBG_IPTABLES="$SCRATCH/ipt4" IBG_IP6TABLES="$SCRATCH/ipt6" fakeroot_fw "$@"; }
# firewall.sh escalates with `sudo -n` when not root; run it with a sudo shim on PATH.
mkdir -p "$SCRATCH/bin"; printf '#!/bin/bash\n[[ "$1" == -n ]] && shift\nexec "$@"\n' > "$SCRATCH/bin/sudo"; chmod +x "$SCRATCH/bin/sudo"
fakeroot_fw() { PATH="$SCRATCH/bin:$PATH" bash "$IBG/firewall.sh" "$@"; }
set_input() { python3 - "$IPT_STATE_DIR/$1.json" "${@:2}" <<'EOF'
import json, sys
st = json.load(open(sys.argv[1])); st["rules"]["INPUT"] = sys.argv[2:]; json.dump(st, open(sys.argv[1], "w"))
EOF
}
JUMP="-p tcp -m multiport --dports 14001,9000,5900,5800,4001 -j RALPH-IBG"
fw --check > /dev/null 2>&1; rc=$?
check "--check fails on an empty ruleset" '[[ $rc -eq 1 ]]'
fw > "$SCRATCH/fw.out" 2>&1; rc=$?
check "apply on empty ruleset succeeds for v4 and v6" '[[ $rc -eq 0 ]] && [[ $(grep -c "✓" "$SCRATCH/fw.out") -eq 2 ]]'
check "chain is exactly lo/tailscale0 RETURN + DROP" '[[ "$("$SCRATCH/ipt4" -S RALPH-IBG | tr "\n" "|")" == "-N RALPH-IBG|-A RALPH-IBG -i lo -j RETURN|-A RALPH-IBG -i tailscale0 -j RETURN|-A RALPH-IBG -j DROP|" ]]'
check "jump at INPUT position 1" '[[ "$("$SCRATCH/ipt6" -S INPUT | sed -n 2p)" == "-A INPUT $JUMP" ]]'
before="$(cat "$IPT_STATE_DIR"/*.json)"
fw > /dev/null 2>&1
check "re-apply is a no-op (idempotent)" '[[ "$(cat "$IPT_STATE_DIR"/*.json)" == "$before" ]]'
set_input v4 "-j ts-input" "$JUMP"
fw --check > /dev/null 2>&1; rc=$?
check "jump behind tailscaled's ts-input still passes --check" '[[ $rc -eq 0 ]]'
set_input v4 "-p tcp -j ACCEPT" "$JUMP"
fw --check > "$SCRATCH/fw.out" 2>&1; rc=$?
check "an ACCEPT ahead of the jump fails --check" '[[ $rc -eq 1 ]] && grep -q "precedes" "$SCRATCH/fw.out"'
set_input v4 "$JUMP" "-j ts-input" "$JUMP"
fw > /dev/null 2>&1; fw --check > /dev/null 2>&1; rc=$?
check "duplicate jumps are collapsed to one" '[[ $rc -eq 0 && $("$SCRATCH/ipt4" -S INPUT | grep -c RALPH-IBG) -eq 1 ]]'
"$SCRATCH/ipt6" -D RALPH-IBG 3
fw --check > /dev/null 2>&1; rc=$?
check "missing DROP fails --check" '[[ $rc -eq 1 ]]'
fw > /dev/null 2>&1; fw --check > /dev/null 2>&1; rc=$?
check "apply rebuilds a tampered chain" '[[ $rc -eq 0 && "$("$SCRATCH/ipt6" -S RALPH-IBG | tail -1)" == "-A RALPH-IBG -j DROP" ]]'
check "no RALPH-IBG-NEW chain left behind" '! "$SCRATCH/ipt6" -S RALPH-IBG-NEW >/dev/null 2>&1'

echo "── 6. ib-gateway-guard.sh"
NOTIFY_LOG="$SCRATCH/notify.log"
printf '#!/bin/bash\nprintf "%%s\\n" "$*" >> %s\n' "$NOTIFY_LOG" > "$SCRATCH/notify"; chmod +x "$SCRATCH/notify"
printf '#!/bin/bash\nexit "${FW_RC:-0}"\n' > "$SCRATCH/fwstub"; chmod +x "$SCRATCH/fwstub"
cat > "$SCRATCH/bin/docker" <<'EOF'
#!/bin/bash
[[ "$1" == inspect ]] || exit 1
printf '%s\n' "${STUB_IMAGE:-heshiming/ibga@sha256:82bba0d8befb40720b4e70be604ca57cc234cc4930ddbaf5cc45ed6f41e586c9}"
printf '%s\n' IBG_PORT=14001 ${STUB_ENV:-IB_READONLY=yes}
EOF
chmod +x "$SCRATCH/bin/docker"
mkdir -p "$SCRATCH/base/program/Jts/ibgateway/.install4j"
echo '<variable name="buildInfo" value="Build 10.50.1f Oct 5, 2026" />' > "$SCRATCH/base/program/Jts/ibgateway/.install4j/i4jparams.conf"
guard() {
    PATH="$SCRATCH/bin:$PATH" IBG_BASE_DIR="$SCRATCH/base" IBG_GUARD_NOTIFY="$SCRATCH/notify" \
        IBG_GUARD_FIREWALL="$SCRATCH/fwstub" IBG_GUARD_STATE_DIR="$SCRATCH/gstate" IBG_GUARD_LOCK="$SCRATCH/glock" \
        IBG_GUARD_ENV_FILE="$SCRATCH/none.env" "$@" bash "$IBG/ib-gateway-guard.sh" > "$SCRATCH/g.out" 2>&1
}
pages() { grep -c -- '--severity WARNING' "$NOTIFY_LOG" 2>/dev/null || true; }
: > "$NOTIFY_LOG"; guard env; rc=$?
check "clean state exits 0 and pages nothing" '[[ $rc -eq 0 && "$(pages)" == 0 ]]'
echo '<variable name="buildInfo" value="Build 10.48.1c Jun 25, 2026" />' > "$SCRATCH/base/program/Jts/ibgateway/.install4j/i4jparams.conf"
: > "$NOTIFY_LOG"; guard env; rc=$?
check "below-floor build exits 1 and pages once" '[[ $rc -eq 1 && "$(pages)" == 1 ]] && grep -q "ib_gateway_guard_build" "$NOTIFY_LOG"'
: > "$NOTIFY_LOG"; guard env
check "same condition same day is not re-paged" '[[ "$(pages)" == 0 ]]'
echo '<variable name="buildInfo" value="Build 10.50.1f Oct 5, 2026" />' > "$SCRATCH/base/program/Jts/ibgateway/.install4j/i4jparams.conf"
: > "$NOTIFY_LOG"; guard env FW_RC=1; rc=$?
check "firewall drift pages" '[[ $rc -eq 1 ]] && grep -q "ib_gateway_guard_firewall" "$NOTIFY_LOG"'
: > "$NOTIFY_LOG"; guard env FW_RC=2; rc=$?
check "firewall check unusable is exit 2 + page, never a pass" '[[ $rc -eq 2 ]] && grep -q "ib_gateway_guard_firewall_unknown" "$NOTIFY_LOG"'
: > "$NOTIFY_LOG"; guard env STUB_ENV="IB_PASSWORD=TOPSECRET TOTP_KEY=TOPSECRET" STUB_IMAGE=heshiming/ibga; rc=$?
check "config drift pages naming keys, never values" '[[ $rc -eq 1 ]] && grep -q "ib_gateway_guard_config" "$NOTIFY_LOG" && grep -q "IB_PASSWORD" "$NOTIFY_LOG" && ! grep -q TOPSECRET "$NOTIFY_LOG" "$SCRATCH/g.out"'
check "config drift reports read-write API and unpinned image" 'grep -q "IB_READONLY=yes not set" "$SCRATCH/g.out" && grep -q "not the pinned digest" "$SCRATCH/g.out"'
rm -f "$SCRATCH/base/program/Jts/ibgateway/.install4j/i4jparams.conf"
: > "$NOTIFY_LOG"; guard env; rc=$?
check "unreadable build is exit 2 + page" '[[ $rc -eq 2 ]] && grep -q "ib_gateway_guard_build_unknown" "$NOTIFY_LOG"'
check "guard alerts only via notify.sh (no direct curl)" '! grep -v "^[[:space:]]*#" "$IBG/ib-gateway-guard.sh" | grep -qE "api\.telegram\.org|\bcurl\b"'

echo "── 7. units"
M="$REPO_ROOT/scripts/systemd/UNITS_MANIFEST.tsv"
check "guard timer manifest row is live" 'grep -qP "^ralph-ib-gateway-guard\.timer\tlive\t" "$M"'
check "firewall service manifest row is system:live" 'grep -qP "^ralph-ib-gateway-firewall\.service\tsystem:live\t" "$M"'
check "guard is SAFE on live, not on discovery" '[[ "$(bash "$REPO_ROOT/scripts/smoke-audit-timers.sh" live --list-expected | grep -P "^ralph-ib-gateway-guard\t")" == $'"'"'ralph-ib-gateway-guard\tSAFE'"'"' ]] && ! bash "$REPO_ROOT/scripts/smoke-audit-timers.sh" discovery --list-expected | grep -q ralph-ib-gateway-guard'
FWU="$REPO_ROOT/scripts/systemd/ralph-ib-gateway-firewall.service"
check "firewall unit: absolute /home/ubuntu path, no %h, before docker, oneshot+RemainAfterExit" 'grep -q "^ExecStart=/bin/bash /home/ubuntu/live/ralph-trades-v3/scripts/ib-gateway/firewall.sh$" "$FWU" && ! grep -v "^#" "$FWU" | grep -q "%h" && grep -q "^Before=.*docker.service" "$FWU" && grep -q "^RemainAfterExit=yes" "$FWU"'
check "guard service uses %h" 'grep -q "^ExecStart=/bin/bash %h/live/ralph-trades-v3/scripts/ib-gateway/ib-gateway-guard.sh$" "$REPO_ROOT/scripts/systemd/ralph-ib-gateway-guard.service"'

echo
echo "ib_gateway_scripts: $PASS passed, $FAIL failed"
[[ "$FAIL" -eq 0 ]]
