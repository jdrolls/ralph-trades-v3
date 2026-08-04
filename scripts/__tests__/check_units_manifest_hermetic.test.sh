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

# C5: the sole documented system-level exception remains allowed.
make_fixture
mkdir -p "$FIXTURE/engine"
printf '%s\n' '[Service]' 'ExecStart=/bin/true' > "$FIXTURE/engine/ralph-live.service"
run_check
[[ "$CHECK_RC" -eq 0 ]] || die "C5 allowlisted engine service expected 0 got $CHECK_RC: $CHECK_OUT"
ok "C5 allowlisted engine/ralph-live.service -> exit 0"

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

echo "check_units_manifest_hermetic: PASS=$PASS FAIL=0"
