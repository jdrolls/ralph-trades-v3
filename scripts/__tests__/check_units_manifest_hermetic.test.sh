#!/usr/bin/env bash
# Hermetic checks for the manifest validator. Every case uses a temporary repo
# tree; no host, systemd, or database access is possible.

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
TARGET="$REPO_ROOT/scripts/check-units-manifest.sh"
PASS=0

ok() { echo "  ✓ $*"; PASS=$((PASS + 1)); }
die() { echo "✗ FAIL: $*" >&2; exit 1; }
[[ -x "$TARGET" || -f "$TARGET" ]] || die "target not found: $TARGET"

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

make_fixture() {
    FIXTURE="$(mktemp -d "$WORK/fixture.XXXXXX")"
    mkdir -p "$FIXTURE/scripts/systemd"
    cat > "$FIXTURE/scripts/systemd/clean.timer" <<'EOF'
[Timer]
OnCalendar=daily
EOF
    cat > "$FIXTURE/scripts/systemd/clean.service" <<'EOF'
[Service]
Type=oneshot
ExecStart=/bin/true
EOF
    printf '%s\n' '# fixture manifest' $'clean.timer\tlive\tclean timer' \
        > "$FIXTURE/scripts/systemd/UNITS_MANIFEST.tsv"
}

add_manifest_row() {
    printf '%s\t%s\t%s\n' "$1" "$2" "$3" >> "$FIXTURE/scripts/systemd/UNITS_MANIFEST.tsv"
}

run_check() {
    CHECK_RC=0
    CHECK_OUT="$(UNITS_SYSTEMD_DIR="$FIXTURE/scripts/systemd" \
        UNITS_MANIFEST_FILE="$FIXTURE/scripts/systemd/UNITS_MANIFEST.tsv" \
        UNIT_SCAN_ROOT="$FIXTURE" bash "$TARGET" 2>&1)" || CHECK_RC=$?
}

# C1: a paired service needs only its timer row and a clean fixture passes.
make_fixture
run_check
[[ "$CHECK_RC" -eq 0 ]] || die "C1 clean fixture expected 0 got $CHECK_RC: $CHECK_OUT"
ok "C1 clean fixture -> exit 0"

# C2: executable unit content may never pin the deploy account home.
make_fixture
cat > "$FIXTURE/scripts/systemd/home-path.timer" <<'EOF'
[Timer]
ExecStart=/home/administrator/live/ralph-trades-v3/x.sh
EOF
add_manifest_row "home-path.timer" "live" "fixture absolute path"
run_check
[[ "$CHECK_RC" -ne 0 ]] || die "C2 absolute home path expected non-zero"
grep -Fq 'home-path.timer' <<< "$CHECK_OUT" || die "C2 violation omitted unit name: $CHECK_OUT"
grep -Fq '%h' <<< "$CHECK_OUT" || die "C2 violation omitted %h remediation: $CHECK_OUT"
ok "C2 absolute home-rooted path -> non-zero + unit + %h"

# C3: comments may document historical absolute paths without becoming config.
make_fixture
cat > "$FIXTURE/scripts/systemd/comment-path.timer" <<'EOF'
# ExecStart=/home/administrator/live/ralph-trades-v3/x.sh
[Timer]
OnCalendar=weekly
EOF
add_manifest_row "comment-path.timer" "live" "fixture comment path"
run_check
[[ "$CHECK_RC" -eq 0 ]] || die "C3 comment-only path expected 0 got $CHECK_RC: $CHECK_OUT"
ok "C3 comment-only absolute path -> exit 0"

# C4: an unallowlisted unit outside the deployment rail is rejected by name.
make_fixture
mkdir -p "$FIXTURE/other"
printf '%s\n' '[Service]' 'ExecStart=/bin/true' > "$FIXTURE/other/stray.service"
run_check
[[ "$CHECK_RC" -ne 0 ]] || die "C4 stray unit expected non-zero"
grep -Fq 'other/stray.service' <<< "$CHECK_OUT" || die "C4 violation omitted stray unit: $CHECK_OUT"
ok "C4 unit outside scripts/systemd -> non-zero + unit"

# C5: the location allowlist is gone (#1421 AC-4). A system unit declares
# system:* inside scripts/systemd/ instead; it never lives outside the rail.
make_fixture
mkdir -p "$FIXTURE/engine"
printf '%s\n' '[Service]' 'ExecStart=/bin/true' > "$FIXTURE/engine/ralph-live.service"
run_check
[[ "$CHECK_RC" -ne 0 ]] || die "C5 outside engine service expected non-zero"
grep -Fq 'engine/ralph-live.service' <<< "$CHECK_OUT" || die "C5 violation omitted engine unit: $CHECK_OUT"
ok "C5 engine/ralph-live.service outside scripts/systemd -> non-zero + unit"

# C6: a timer-less service ships through autodeploy and therefore needs a row.
make_fixture
printf '%s\n' '[Service]' 'ExecStart=/bin/true' > "$FIXTURE/scripts/systemd/onfailure.service"
run_check
[[ "$CHECK_RC" -ne 0 ]] || die "C6 timer-less service without row expected non-zero"
grep -Fq 'onfailure.service' <<< "$CHECK_OUT" || die "C6 violation omitted service: $CHECK_OUT"
ok "C6 timer-less service without manifest row -> non-zero + unit"

# C7: a service with a sibling timer is covered by the timer row alone.
make_fixture
printf '%s\n' '[Timer]' 'OnCalendar=hourly' > "$FIXTURE/scripts/systemd/paired.timer"
printf '%s\n' '[Service]' 'ExecStart=/bin/true' > "$FIXTURE/scripts/systemd/paired.service"
add_manifest_row "paired.timer" "discovery" "fixture paired timer"
run_check
[[ "$CHECK_RC" -eq 0 ]] || die "C7 paired service expected 0 got $CHECK_RC: $CHECK_OUT"
ok "C7 paired service with timer-only manifest row -> exit 0"

# C8: a system:live unit may legitimately use ralph-live's absolute HOME.
make_fixture
printf '%s\n' '[Service]' 'ExecStart=/home/ubuntu/live/ralph-trades-v3/x' > "$FIXTURE/scripts/systemd/sys-live.service"
add_manifest_row "sys-live.service" "system:live" "fixture system unit"
run_check
[[ "$CHECK_RC" -eq 0 ]] || die "C8 correctly rooted system:live unit expected 0 got $CHECK_RC: $CHECK_OUT"
ok "C8 system:live /home/ubuntu path -> exit 0"

# C9: system:live must reject the pre-split deploy account HOME.
make_fixture
printf '%s\n' '[Service]' 'ExecStart=/home/administrator/live/ralph-trades-v3/x' > "$FIXTURE/scripts/systemd/sys-live.service"
add_manifest_row "sys-live.service" "system:live" "fixture system unit"
run_check
[[ "$CHECK_RC" -ne 0 ]] || die "C9 wrong system:live HOME expected non-zero"
grep -Fq 'sys-live.service' <<< "$CHECK_OUT" || die "C9 violation omitted unit name: $CHECK_OUT"
grep -Fq '/home/ubuntu' <<< "$CHECK_OUT" || die "C9 violation omitted expected HOME: $CHECK_OUT"
ok "C9 system:live /home/administrator path -> non-zero + /home/ubuntu"

# C10: system:discovery is rooted at /root and rejects the live HOME.
make_fixture
printf '%s\n' '[Service]' 'ExecStart=/root/live/ralph-trades-v3/x' > "$FIXTURE/scripts/systemd/sys-discovery.service"
add_manifest_row "sys-discovery.service" "system:discovery" "fixture system unit"
run_check
[[ "$CHECK_RC" -eq 0 ]] || die "C10 system:discovery /root path expected 0 got $CHECK_RC: $CHECK_OUT"
printf '%s\n' '[Service]' 'ExecStart=/home/ubuntu/live/ralph-trades-v3/x' > "$FIXTURE/scripts/systemd/sys-discovery.service"
run_check
[[ "$CHECK_RC" -ne 0 ]] || die "C10 system:discovery live HOME expected non-zero"
grep -Fq 'sys-discovery.service' <<< "$CHECK_OUT" || die "C10 violation omitted unit name: $CHECK_OUT"
grep -Fq '/root' <<< "$CHECK_OUT" || die "C10 violation omitted expected HOME: $CHECK_OUT"
ok "C10 system:discovery /root path passes; /home/ubuntu path fails"

# C11: %h is unsafe under the system manager even with User= configured.
make_fixture
printf '%s\n' '[Service]' 'ExecStart=%h/live/ralph-trades-v3/x' > "$FIXTURE/scripts/systemd/sys-percent.service"
add_manifest_row "sys-percent.service" "system:live" "fixture system unit"
run_check
[[ "$CHECK_RC" -ne 0 ]] || die "C11 system-scope %h expected non-zero"
grep -Fq '%h' <<< "$CHECK_OUT" || die "C11 violation omitted %h: $CHECK_OUT"
grep -Fq 'sys-percent.service' <<< "$CHECK_OUT" || die "C11 violation omitted unit name: $CHECK_OUT"
ok "C11 system-scope %h -> non-zero + unit"

# C12: only the documented system:* vocabulary is valid.
make_fixture
printf '%s\n' '[Service]' 'ExecStart=/bin/true' > "$FIXTURE/scripts/systemd/sys-invalid.service"
add_manifest_row "sys-invalid.service" "system:mars" "fixture invalid system box"
run_check
[[ "$CHECK_RC" -ne 0 ]] || die "C12 invalid system box expected non-zero"
grep -Fq 'INVALID BOX' <<< "$CHECK_OUT" || die "C12 invalid box failure missing: $CHECK_OUT"
ok "C12 system:mars -> non-zero + INVALID BOX"

# C13: the unconditional location rule must not quietly regain an allowlist.
if grep -q 'UNIT_LOCATION_ALLOWLIST' "$TARGET"; then
    die "C13 UNIT_LOCATION_ALLOWLIST must not be reintroduced"
fi
ok "C13 no unit-location allowlist remains"

# C14: the HOME pin matches the WHOLE path, not just its prefix. Comparing the
# matched prefix alone let /home/ubuntu/../../tmp read as correctly pinned while
# resolving outside HOME entirely (Forge cross-vendor review, HIGH).
make_fixture
printf '%s\n' '[Service]' 'WorkingDirectory=/home/ubuntu/../../tmp' 'ExecStart=/home/ubuntu/x' \
    > "$FIXTURE/scripts/systemd/sys-traversal.service"
add_manifest_row "sys-traversal.service" "system:live" "fixture traversal probe"
run_check
[[ "$CHECK_RC" -ne 0 ]] || die "C14 '..' escape expected non-zero"
grep -Fq 'sys-traversal.service' <<< "$CHECK_OUT" || die "C14 violation omitted unit name: $CHECK_OUT"
grep -Fq '..' <<< "$CHECK_OUT" || die "C14 violation omitted the escaping component: $CHECK_OUT"
ok "C14 system:live path escaping HOME via '..' -> non-zero + unit"

# C15: the tightened matcher must not reject a legitimate deep path — the real
# ralph-live ExecStart is six levels below HOME.
make_fixture
printf '%s\n' '[Service]' \
    'ExecStart=/home/ubuntu/live/ralph-trades-v3/engine/.venv/bin/python -m src.live' \
    > "$FIXTURE/scripts/systemd/sys-deep.service"
add_manifest_row "sys-deep.service" "system:live" "fixture legitimate deep path"
run_check
[[ "$CHECK_RC" -eq 0 ]] || die "C15 legitimate deep path expected 0 got $CHECK_RC: $CHECK_OUT"
ok "C15 system:live deep path under HOME -> exit 0"

echo "check_units_manifest_hermetic: PASS=$PASS FAIL=0"
