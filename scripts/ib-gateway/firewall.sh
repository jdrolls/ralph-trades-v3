#!/bin/bash
# firewall.sh — keep the ib-gateway ports off the public internet (#2167).
#
# ibga runs with --network host and binds its socat API port (14001), the
# gateway API (9000), x11vnc (5900) and noVNC (5800) on 0.0.0.0, and ufw is
# inactive on ralph-live — so before #2167 every one of them, including a VNC
# session with NO password, was reachable from the internet. This applies
# exactly the rules that were hot-fixed live, for IPv4 and IPv6:
#
#   -N RALPH-IBG
#   -A RALPH-IBG -i lo -j RETURN
#   -A RALPH-IBG -i tailscale0 -j RETURN
#   -A RALPH-IBG -j DROP
#   -I INPUT 1 -p tcp -m multiport --dports 14001,9000,5900,5800,4001 -j RALPH-IBG
#
# Loopback (executor via portbridge 4001 -> 14001, NinjaTrader's ssh tunnel)
# and tailscale0 (operator VNC) still reach the ports; everything else drops.
#
# Idempotent. A correct state is left untouched. A wrong chain is rebuilt as
# RALPH-IBG-NEW, the jump is pointed at it, and only THEN is the old chain
# removed and the new one renamed — the ports are never open mid-repair.
# tailscaled inserts `-j ts-input` at the head of INPUT when it starts, so the
# jump may legitimately sit behind that ONE rule; anything else ahead of it
# fails --check (an earlier ACCEPT could bypass the drop).
#
# Usage:
#   firewall.sh            # apply (needs root; escalates with sudo -n)
#   firewall.sh --check    # exit 0 if in place for v4 AND v6, 1 if not, 2 if iptables unusable
#
# Runs at boot via ralph-ib-gateway-firewall.service (system:live), and
# --check is part of ralph-ib-gateway-guard.timer.
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
# shellcheck source=scripts/ib-gateway/lib.sh
source "$SCRIPT_DIR/lib.sh"

CHAIN=RALPH-IBG
NEW_CHAIN=RALPH-IBG-NEW
PORTS=14001,9000,5900,5800,4001
# Test seams: point at stub binaries.
IPT4="${IBG_IPTABLES:-iptables}"
IPT6="${IBG_IP6TABLES:-ip6tables}"
# The one rule allowed to precede our jump in INPUT (see header).
ALLOWED_BEFORE_JUMP=("-A INPUT -j ts-input")

CHECK_ONLY=0
case "${1:-}" in
    --check) CHECK_ONLY=1 ;;
    "") ;;
    -h|--help) sed -n '/^# Usage:/,/^# --check is/p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "usage: $0 [--check]" >&2; exit 2 ;;
esac

expected_chain() {
    local c="${1:-$CHAIN}"
    printf '%s\n' "-N $c" "-A $c -i lo -j RETURN" "-A $c -i tailscale0 -j RETURN" "-A $c -j DROP"
}
jump_spec() { printf '%s\n' "-A INPUT -p tcp -m multiport --dports $PORTS -j ${1:-$CHAIN}"; }

ipt() { "${IBG_SUDO[@]}" "$IPT" -w "$@"; }

# INPUT rules (no policy line), one per line, in order — rule N is line N.
input_rules() { ipt -S INPUT | grep -v '^-P '; }

# Echo the reason the family is NOT in place; empty output means it is.
family_problem() {
    local rules jump pos=0 n=0 line allowed ok
    if [[ "$(ipt -S "$CHAIN" 2>/dev/null)" != "$(expected_chain)" ]]; then
        echo "chain $CHAIN missing or not exactly the expected 3 rules"
        return
    fi
    rules="$(input_rules)" || { echo "cannot list INPUT"; return; }
    jump="$(jump_spec)"
    while IFS= read -r line; do
        [[ -n "$line" ]] || continue
        n=$((n + 1))
        if [[ "$line" == "$jump" ]]; then
            if [[ "$pos" -ne 0 ]]; then
                echo "duplicate INPUT jump to $CHAIN (rules $pos and $n)"
                return
            fi
            pos=$n
        elif [[ "$pos" -eq 0 ]]; then
            ok=0
            for allowed in "${ALLOWED_BEFORE_JUMP[@]}"; do
                [[ "$line" == "$allowed" ]] && ok=1
            done
            [[ "$ok" -eq 1 ]] || { echo "INPUT rule $n precedes the $CHAIN jump: $line"; return; }
        fi
    done <<< "$rules"
    [[ "$pos" -ne 0 ]] || echo "no INPUT jump to $CHAIN for tcp ports $PORTS"
}

# Delete, highest number first, every INPUT rule equal to $1 except rule $2.
delete_input_rules_except() {
    local spec="$1" keep="$2" n=0 line nums=() i
    while IFS= read -r line; do
        [[ -n "$line" ]] || continue
        n=$((n + 1))
        [[ "$line" == "$spec" && "$n" -ne "$keep" ]] && nums+=("$n")
    done <<< "$(input_rules)"
    for ((i = ${#nums[@]} - 1; i >= 0; i--)); do
        ipt -D INPUT "${nums[$i]}" || return 1
    done
}

jump_args() {
    printf '%s\n' -p tcp -m multiport --dports "$PORTS" -j "${1:-$CHAIN}"
}

apply_family() {
    local args=()
    if [[ "$(ipt -S "$CHAIN" 2>/dev/null)" != "$(expected_chain)" ]]; then
        # Build the replacement first, point traffic at it, then retire the old.
        # A leftover NEW chain means an earlier repair was interrupted. If it is
        # complete it may be the chain INPUT is relying on right now — reuse it
        # as-is, never flush it. Only an incomplete one is torn down, after
        # dropping INPUT's jumps to it (an incomplete chain protects nothing).
        if ipt -S "$NEW_CHAIN" > /dev/null 2>&1 \
            && [[ "$(ipt -S "$NEW_CHAIN" 2>/dev/null)" != "$(expected_chain "$NEW_CHAIN")" ]]; then
            delete_input_rules_except "$(jump_spec "$NEW_CHAIN")" 0 || return 1
            ipt -F "$NEW_CHAIN" || return 1
            ipt -X "$NEW_CHAIN" || return 1
        fi
        if ! ipt -S "$NEW_CHAIN" > /dev/null 2>&1; then
            ipt -N "$NEW_CHAIN" || return 1
            ipt -A "$NEW_CHAIN" -i lo -j RETURN || return 1
            ipt -A "$NEW_CHAIN" -i tailscale0 -j RETURN || return 1
            ipt -A "$NEW_CHAIN" -j DROP || return 1
        fi
        mapfile -t args < <(jump_args "$NEW_CHAIN")
        ipt -I INPUT 1 "${args[@]}" || return 1
        if ipt -S "$CHAIN" > /dev/null 2>&1; then
            delete_input_rules_except "$(jump_spec)" 0 || return 1
            ipt -F "$CHAIN" || return 1
            ipt -X "$CHAIN" || return 1
        fi
        ipt -E "$NEW_CHAIN" "$CHAIN" || return 1
    fi
    # Jump: exactly one, ahead of everything except the allowed predecessor.
    if [[ -n "$(family_problem)" ]]; then
        mapfile -t args < <(jump_args "$CHAIN")
        ipt -I INPUT 1 "${args[@]}" || return 1
        delete_input_rules_except "$(jump_spec)" 1 || return 1
    fi
    return 0
}

rc=0
for IPT in "$IPT4" "$IPT6"; do
    if ! ipt -S INPUT > /dev/null 2>&1; then
        echo "✗ $IPT: cannot list INPUT (not root and no passwordless sudo, or iptables missing)" >&2
        exit 2
    fi
    if [[ "$CHECK_ONLY" -eq 0 ]]; then
        apply_family || { echo "✗ $IPT: applying $CHAIN rules failed" >&2; rc=1; continue; }
    fi
    problem="$(family_problem)"
    if [[ -n "$problem" ]]; then
        echo "✗ $IPT: $problem" >&2
        rc=1
    else
        echo "✓ $IPT: $CHAIN in place (tcp $PORTS: lo + tailscale0 only)"
    fi
done
exit "$rc"
