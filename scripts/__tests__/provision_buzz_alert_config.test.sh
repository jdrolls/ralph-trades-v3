#!/bin/bash
# Hermetic contract test for the host-level Buzz alert config provisioner (#1539).
#
# The one property that matters: the emitted /etc file must contain NO $HOME
# indirection, because the account that reads it (root, on ralph-live) has a
# different home than the account the config was written for. That indirection —
# not just the file's location — is what silently dropped 235 alerts.
set -u

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
SCRIPT="$ROOT/scripts/provision_buzz_alert_config.sh"
FAILURES=0
ok() { echo "  PASS: $1"; }
bad() { echo "  FAIL: $1"; FAILURES=$((FAILURES + 1)); }

temp="$(mktemp -d)"
trap 'rm -rf "$temp"' EXIT

# Model ralph-live: a per-user config whose key path is written as $HOME/...
src_home="$temp/home/ubuntu"
mkdir -p "$src_home/.config/ralph" "$src_home/.local/bin"
printf '%064d\n' 0 | tr '0' 'a' > "$src_home/.config/ralph/ralph-alerts.key"
cat > "$src_home/.config/ralph/buzz-alerts.env" <<'EOF'
ALERT_RELAY_URL=https://buzz.rhds.dev
ALERT_CHANNEL=9803fda3-a655-404e-a30a-1edd356c79c6
ALERT_KEY_FILE=$HOME/.config/ralph/ralph-alerts.key
EOF
printf '#!/bin/sh\nexit 0\n' > "$src_home/.local/bin/buzz"
chmod +x "$src_home/.local/bin/buzz"

etc_dir="$temp/etc-ralph"
log_dir="$temp/var-log-ralph"
src_env="$src_home/.config/ralph/buzz-alerts.env"

# --check before provisioning must FAIL — an absent host-level config is exactly
# the #1539 state and reporting it clean would defeat the purpose.
rc=0
bash "$SCRIPT" --check --from "$src_env" --etc-dir "$etc_dir" --log-dir "$log_dir" >/dev/null 2>&1 || rc=$?
[[ "$rc" -ne 0 ]] && ok "--check fails when the host-level config is absent" \
    || bad "--check passed with no host-level config"

rc=0
bash "$SCRIPT" --from "$src_env" --etc-dir "$etc_dir" --log-dir "$log_dir" >/dev/null 2>&1 || rc=$?
[[ "$rc" -eq 0 && -f "$etc_dir/buzz-alerts.env" ]] && ok "provisioning writes the host-level config" \
    || bad "provisioning did not write $etc_dir/buzz-alerts.env (rc=$rc)"

emitted="$etc_dir/buzz-alerts.env"
grep -q '\$HOME' "$emitted" && bad "emitted config still contains \$HOME" \
    || ok "emitted config contains no \$HOME indirection"
grep -Fxq "ALERT_KEY_FILE=$src_home/.config/ralph/ralph-alerts.key" "$emitted" \
    && ok "key path is absolute and resolved against the OWNING account's home" \
    || bad "key path was not resolved correctly: $(grep '^ALERT_KEY_FILE=' "$emitted")"
grep -Fxq "ALERT_BUZZ_BIN=$src_home/.local/bin/buzz" "$emitted" \
    && ok "buzz binary path is recorded absolutely" || bad "ALERT_BUZZ_BIN missing or wrong"
grep -q '^ALERT_LOG_FILE=' "$emitted" && ok "log destination is recorded" || bad "ALERT_LOG_FILE missing"
grep -q '^ALERT_RELAY_URL=https://buzz.rhds.dev$' "$emitted" \
    && grep -q '^ALERT_CHANNEL=9803fda3-a655-404e-a30a-1edd356c79c6$' "$emitted" \
    && ok "relay and channel are carried over verbatim" || bad "relay/channel were not carried over"

# No secret material may be copied: the private key stays at its 0600 per-user
# path and the emitted file only points at it.
grep -q 'aaaaaaaaaaaaaaaa' "$emitted" && bad "private key material was copied into $etc_dir" \
    || ok "no key material is written into the host-level config"
[[ ! -f "$etc_dir/ralph-alerts.key" ]] && ok "no duplicate key file is created" \
    || bad "a duplicate key file was created in $etc_dir"

perms="$(stat -c '%a' "$emitted" 2>/dev/null || stat -f '%Lp' "$emitted")"
[[ "$perms" == "644" ]] && ok "host-level config is world-readable (644), as every account must read it" \
    || bad "unexpected config mode: $perms"

rc=0
bash "$SCRIPT" --check --from "$src_env" --etc-dir "$etc_dir" --log-dir "$log_dir" >/dev/null 2>&1 || rc=$?
[[ "$rc" -eq 0 ]] && ok "--check passes after provisioning" || bad "--check still fails after provisioning (rc=$rc)"

# Re-running must be idempotent — this is installed by hand on a money-path box.
before="$(cat "$emitted")"
bash "$SCRIPT" --from "$src_env" --etc-dir "$etc_dir" --log-dir "$log_dir" >/dev/null 2>&1
[[ "$before" == "$(cat "$emitted")" ]] && ok "re-provisioning is idempotent" || bad "re-run changed the config"

# The sink must actually be able to READ what the provisioner wrote. A config
# that parses in the test but not in the POSIX-sh sink is the classic
# plumbing-correct/payload-broken failure.
args="$temp/buzz-args"
stdin_capture="$temp/buzz-stdin"
cat > "$temp/messages" <<'EOF'
printf '%s\n' "$0" "$@" > "$BUZZ_ARGS"
cat > "$BUZZ_STDIN"
EOF
# Point the config's recorded binary at the stub the same way the real one is
# resolved, then drive the sink as a root-shaped caller: a HOME with no config.
sed -i.bak "s#^ALERT_BUZZ_BIN=.*#ALERT_BUZZ_BIN=/bin/sh#" "$emitted" && rm -f "$emitted.bak"
rc=0
(
    cd "$temp" || exit 1
    printf 'provisioned body' | HOME="$temp/home/nobody" RALPH_BUZZ_ALERT_ETC="$etc_dir" \
        BUZZ_ARGS="$args" BUZZ_STDIN="$stdin_capture" \
        /bin/sh "$ROOT/scripts/buzz_alert.sh" --source test >/dev/null 2>&1
) || rc=$?
[[ "$rc" -eq 0 ]] && grep -Fq 'provisioned body' "$stdin_capture" \
    && ok "buzz_alert.sh consumes the provisioned config from a HOME with none" \
    || bad "the sink could not use the provisioned config (rc=$rc)"

if [[ "$FAILURES" -eq 0 ]]; then
    echo "ALL PASSED — provision_buzz_alert_config.sh"
    exit 0
fi
exit 1
