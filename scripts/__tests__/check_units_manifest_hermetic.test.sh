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

# Forces the no-systemd fallback branch of the OnCalendar gate (#1572) so the
# macOS-primary path is covered on a Linux runner too.
run_check_without_systemd() {
    CHECK_RC=0
    CHECK_OUT="$(UNITS_SYSTEMD_DIR="$FIXTURE/scripts/systemd" \
        UNITS_MANIFEST_FILE="$FIXTURE/scripts/systemd/UNITS_MANIFEST.tsv" \
        UNIT_SCAN_ROOT="$FIXTURE" SYSTEMD_ANALYZE_BIN="$WORK/absent-systemd-analyze" \
        bash "$TARGET" 2>&1)" || CHECK_RC=$?
}

HAVE_SYSTEMD_ANALYZE=0
command -v systemd-analyze >/dev/null 2>&1 && HAVE_SYSTEMD_ANALYZE=1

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

# --- OnCalendar parse gate (issue #1572) -------------------------------------
# systemd IGNORES an unparseable OnCalendar= and keeps loading the unit, so the
# schedule silently vanishes while every runtime health signal stays green. The
# only place it is visible is merge time.

write_timer() {  # write_timer <basename> <line>...
    local name="$1"; shift
    { printf '%s\n' '[Timer]'; printf '%s\n' "$@"; } > "$FIXTURE/scripts/systemd/$name"
    add_manifest_row "$name" "live" "fixture calendar probe"
}

# C16: the exact spec #1572 shipped — cron's `*/15` where systemd needs `0/15`.
make_fixture
write_timer "cron-repeat.timer" 'OnCalendar=Mon..Fri *-*-* 14,15,16,17,18,19,20,21:*/15:00 UTC' \
    'OnCalendar=*-*-* 23:30:00 UTC'
run_check
[[ "$CHECK_RC" -ne 0 ]] || die "C16 cron */15 spec expected non-zero: $CHECK_OUT"
grep -Fq 'cron-repeat.timer' <<< "$CHECK_OUT" || die "C16 violation omitted unit name: $CHECK_OUT"
grep -Fq '*/15' <<< "$CHECK_OUT" || die "C16 violation omitted the offending spec: $CHECK_OUT"
ok "C16 cron */15 OnCalendar -> non-zero + unit + spec"

# C17: a second VALID line must not launder the broken one. This is precisely
# what kept #1572 invisible — NEXT/LAST were populated by the 23:30 line.
grep -Fq '23:30' <<< "$CHECK_OUT" && die "C17 valid sibling line was wrongly flagged: $CHECK_OUT"
ok "C17 valid sibling OnCalendar line not flagged alongside the broken one"

# C18: the corrected spec, and the other repetition/range shapes in use, pass.
make_fixture
write_timer "good-calendar.timer" 'OnCalendar=Mon..Fri *-*-* 14..21:0/15:00 UTC' \
    'OnCalendar=*-*-* 23:30:00 UTC' \
    'OnCalendar=*:0/15' \
    'OnCalendar=daily' \
    'OnCalendar=Mon..Fri *-*-* 13:30/5:00 UTC'
run_check
[[ "$CHECK_RC" -eq 0 ]] || die "C18 valid calendar specs expected 0 got $CHECK_RC: $CHECK_OUT"
ok "C18 valid OnCalendar specs (0/15, ranges, shorthand) -> exit 0"

# C19: `OnCalendar=` with an empty value is systemd's documented reset of every
# earlier entry, not a broken schedule.
make_fixture
write_timer "reset-calendar.timer" 'OnCalendar=' 'OnCalendar=*-*-* 05:00:00 UTC'
run_check
[[ "$CHECK_RC" -eq 0 ]] || die "C19 empty OnCalendar reset expected 0 got $CHECK_RC: $CHECK_OUT"
ok "C19 empty OnCalendar= reset directive -> exit 0"

# C20: a commented-out bad spec is unit history, not configuration.
make_fixture
write_timer "commented-calendar.timer" '# OnCalendar=Mon..Fri *-*-* 14:*/15:00 UTC' \
    'OnCalendar=*-*-* 06:00:00 UTC'
run_check
[[ "$CHECK_RC" -eq 0 ]] || die "C20 commented bad spec expected 0 got $CHECK_RC: $CHECK_OUT"
ok "C20 commented-out bad OnCalendar -> exit 0"

# C21: the gate parses with systemd, it does not pattern-match. A spec that is
# invalid for a reason `*/N` screening cannot see must still be rejected — this
# is what separates a real parse from a lookalike regex.
if [[ "$HAVE_SYSTEMD_ANALYZE" -eq 1 ]]; then
    make_fixture
    write_timer "bogus-weekday.timer" 'OnCalendar=Frizzday *-*-* 12:00:00 UTC'
    run_check
    [[ "$CHECK_RC" -ne 0 ]] || die "C21 bogus weekday expected non-zero: $CHECK_OUT"
    grep -Fq 'bogus-weekday.timer' <<< "$CHECK_OUT" || die "C21 violation omitted unit: $CHECK_OUT"
    ok "C21 non-cron-shaped invalid spec -> non-zero (real parse, not a regex)"
else
    ok "C21 skipped — no systemd-analyze on this host"
fi

# C22: without systemd-analyze the gate still catches the cron class AND says
# out loud that the rest went unvalidated. Silently passing here would reproduce
# the exact invisibility #1572 was about.
make_fixture
write_timer "cron-repeat.timer" 'OnCalendar=Mon..Fri *-*-* 14:*/15:00 UTC'
run_check_without_systemd
[[ "$CHECK_RC" -ne 0 ]] || die "C22 fallback cron */15 expected non-zero: $CHECK_OUT"
grep -Fq 'cron-repeat.timer' <<< "$CHECK_OUT" || die "C22 fallback omitted unit: $CHECK_OUT"
grep -Fq '0/15' <<< "$CHECK_OUT" || die "C22 fallback omitted the repetition-base remediation: $CHECK_OUT"
ok "C22 no-systemd fallback still rejects cron */N"

make_fixture
write_timer "good-calendar.timer" 'OnCalendar=Mon..Fri *-*-* 14..21:0/15:00 UTC'
run_check_without_systemd
[[ "$CHECK_RC" -eq 0 ]] || die "C23 fallback valid spec expected 0 got $CHECK_RC: $CHECK_OUT"
grep -Fq 'NOT AUTHORITATIVELY PARSED' <<< "$CHECK_OUT" \
    || die "C23 fallback passed without announcing degraded coverage: $CHECK_OUT"
ok "C23 no-systemd fallback passes but announces degraded coverage"

# C24a-g: the gate must track the unit-file LEXER, not just the calendar parser —
# neither looser nor stricter than the loader. Every expectation below was probed
# against ralph-live's systemd 259 with `systemd-analyze --user verify` on a real
# unit (cross-vendor review of PR #1573). The loader strips a trailing CR and
# trims whitespace around key and value; it does NOT unquote and does NOT honour
# inline comments.
if [[ "$HAVE_SYSTEMD_ANALYZE" -eq 1 ]]; then
    # Accepted by the loader → must NOT be flagged.
    make_fixture
    write_timer "lex-ws-value.timer" 'OnCalendar=  daily  '
    run_check
    [[ "$CHECK_RC" -eq 0 ]] || die "C24a padded value expected 0 got $CHECK_RC: $CHECK_OUT"
    ok "C24a OnCalendar value padded with whitespace -> exit 0 (loader trims)"

    make_fixture
    write_timer "lex-ws-key.timer" 'OnCalendar = daily'
    run_check
    [[ "$CHECK_RC" -eq 0 ]] || die "C24b spaced assignment expected 0 got $CHECK_RC: $CHECK_OUT"
    ok "C24b 'OnCalendar = daily' -> exit 0 (loader trims around =)"

    make_fixture
    printf '[Timer]\r\nOnCalendar=daily\r\n' > "$FIXTURE/scripts/systemd/lex-crlf.timer"
    add_manifest_row "lex-crlf.timer" "live" "fixture CRLF probe"
    run_check
    [[ "$CHECK_RC" -eq 0 ]] || die "C24c CRLF unit expected 0 got $CHECK_RC: $CHECK_OUT"
    ok "C24c CRLF line endings -> exit 0 (loader strips the CR)"

    # Rejected by the loader → must BE flagged. systemd does not unquote
    # OnCalendar, so a quoted value is a genuinely dead schedule.
    for probe in 'OnCalendar="daily"' "OnCalendar='daily'" 'OnCalendar=daily # trailing comment'; do
        make_fixture
        write_timer "lex-reject.timer" "$probe"
        run_check
        [[ "$CHECK_RC" -ne 0 ]] || die "C24d-f loader-rejected shape [$probe] expected non-zero: $CHECK_OUT"
        grep -Fq 'lex-reject.timer' <<< "$CHECK_OUT" || die "C24d-f omitted unit for [$probe]: $CHECK_OUT"
    done
    ok "C24d-f quoted and inline-comment values -> non-zero (systemd rejects them too)"

    # A padded value must still be REJECTED when the trimmed spec is bad — the
    # normalization must not become a way to launder a broken spec.
    make_fixture
    write_timer "lex-padded-bad.timer" 'OnCalendar=  Mon..Fri *-*-* 14:*/15:00 UTC  '
    run_check
    [[ "$CHECK_RC" -ne 0 ]] || die "C24g padded cron spec expected non-zero: $CHECK_OUT"
    ok "C24g trimming does not launder a broken spec -> non-zero"
else
    ok "C24a-g skipped — no systemd-analyze on this host"
fi

# C24h-l: `\` line continuations. A folded assignment is ONE logical line to
# systemd, so validating the first physical fragment alone would reject a unit
# that schedules perfectly. Every expectation was probed against ralph-live's
# systemd 259 with `systemd-analyze --user verify` on a real unit (round-2
# cross-vendor review of PR #1573).
if [[ "$HAVE_SYSTEMD_ANALYZE" -eq 1 ]]; then
    fold_case() {  # fold_case <label> <expected-rc> <printf-body>
        make_fixture
        printf "[Timer]\n$3\n" > "$FIXTURE/scripts/systemd/fold.timer"
        add_manifest_row "fold.timer" "live" "fixture continuation probe"
        run_check
        [[ "$CHECK_RC" -eq "$2" ]] || die "$1 expected rc=$2 got $CHECK_RC: $CHECK_OUT"
    }

    fold_case "C24h break after weekday, continuation indented" 0 \
        'OnCalendar=Mon..Fri \\\n  *-*-* 14..21:0/15:00 UTC'
    fold_case "C24i break after weekday with no trailing space" 0 \
        'OnCalendar=Mon..Fri\\\n  *-*-* 14..21:0/15:00 UTC'
    fold_case "C24j break after date, continuation indented" 0 \
        'OnCalendar=Mon..Fri *-*-* \\\n  14..21:0/15:00 UTC'
    fold_case "C24k break after date, continuation flush left" 0 \
        'OnCalendar=Mon..Fri *-*-*\\\n14..21:0/15:00 UTC'
    ok "C24h-k folded OnCalendar continuations -> exit 0 (the loader schedules them)"

    # The mid-token break is the case that proves the join inserts exactly ONE
    # space rather than concatenating: systemd folds this to `...0/15 :00 UTC`
    # and rejects it, so the gate must reject it too. A concatenating fold would
    # produce the valid `...0/15:00 UTC` and wrongly pass.
    fold_case "C24l mid-token continuation" 1 \
        'OnCalendar=Mon..Fri *-*-* 14..21:0/15\\\n:00 UTC'
    grep -Fq '0/15 :00 UTC' <<< "$CHECK_OUT" \
        || die "C24l fold did not insert the single joining space: $CHECK_OUT"
    ok "C24l mid-token continuation -> non-zero, folded to '0/15 :00 UTC' (single-space join)"

    # A continuation must not launder cron syntax either.
    fold_case "C24m folded cron spec" 1 \
        'OnCalendar=Mon..Fri \\\n  *-*-* 14:*/15:00 UTC'
    ok "C24m folded cron */15 -> non-zero"

    # C24n: a continuation still pending at EOF is PARSED by the loader, not
    # dropped. This is the bypass case: without the post-loop parse the gate's
    # own fold state machine swallows exactly the defect it exists to catch.
    # Probed: a unit ending `OnCalendar=Frizzday \` makes systemd report
    # "Failed to parse calendar specification, ignoring: Frizzday".
    fold_case "C24n continuation pending at EOF" 1 \
        'OnCalendar=Frizzday \\'
    grep -Fq 'Frizzday' <<< "$CHECK_OUT" || die "C24n omitted the folded spec: $CHECK_OUT"
    ok "C24n continuation pending at EOF -> non-zero (no silent bypass)"

    # C24o: only an ODD number of trailing backslashes continues the line. An
    # even count is an escaped literal backslash that stays in the value, so
    # `OnCalendar=daily \\` is a DEAD schedule (loader spec: `daily \\`), not a
    # fold of the following line.
    fold_case "C24o even trailing backslashes" 1 \
        'OnCalendar=daily \\\\\n*-*-* 05:00:00'
    ok "C24o even trailing backslashes -> non-zero (escape, not continuation)"

    # C24p: three backslashes IS a continuation, and exactly one is consumed —
    # the loader folds this to `daily \\ *-*-* 05:00:00` and rejects it. A fold
    # that stripped all trailing backslashes would yield the valid
    # `daily *-*-* 05:00:00` and wrongly pass.
    fold_case "C24p odd(3) trailing backslashes" 1 \
        'OnCalendar=daily \\\\\\\n*-*-* 05:00:00'
    grep -Fq 'daily \\ *-*-* 05:00:00' <<< "$CHECK_OUT" \
        || die "C24p consumed the wrong number of backslashes: $CHECK_OUT"
    ok "C24p odd(3) backslashes -> folds consuming exactly one"

    # C24q: the loader DISCARDS comment lines while a continuation is pending
    # and resumes folding on the next non-comment line. Appending the comment
    # text into the value would reject a unit that schedules fine.
    fold_case "C24q hash comment inside a continuation" 0 \
        'OnCalendar=Mon..Fri \\\n# interposed comment\n  *-*-* 14..21:0/15:00 UTC'
    fold_case "C24r semicolon comment inside a continuation" 0 \
        'OnCalendar=Mon..Fri \\\n; interposed comment\n  *-*-* 14..21:0/15:00 UTC'
    ok "C24q-r comments inside a pending continuation -> exit 0 (loader discards them)"

    # C24s: `;` is a comment prefix too, so a `; OnCalendar=<broken>` line is
    # not a schedule and must not be flagged.
    fold_case "C24s semicolon-commented bad spec" 0 \
        '; OnCalendar=Mon..Fri *-*-* 14:*/15:00 UTC\nOnCalendar=daily'
    ok "C24s semicolon-commented bad spec -> exit 0 (loader ignores it)"
else
    ok "C24h-s skipped — no systemd-analyze on this host"
fi

# C24: the real repo's own timers all parse — the regression lock for #1572.
REAL_RC=0
REAL_OUT="$(bash "$TARGET" 2>&1)" || REAL_RC=$?
[[ "$REAL_RC" -eq 0 ]] || die "C24 real scripts/systemd/ failed the checker: $REAL_OUT"
ok "C24 every OnCalendar in scripts/systemd/ parses"

echo "check_units_manifest_hermetic: PASS=$PASS FAIL=0"
