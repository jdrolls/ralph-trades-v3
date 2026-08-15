#!/usr/bin/env bash
# Verify that scripts/systemd timer units and their manifest stay in sync.
# There is deliberately no location allowlist: a unit the deploy rail must not
# touch declares none or system:* in the manifest, not a location outside this directory (#1421 AC-4).

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
UNITS_SYSTEMD_DIR="${UNITS_SYSTEMD_DIR:-$REPO_ROOT/scripts/systemd}"
UNITS_MANIFEST_FILE="${UNITS_MANIFEST_FILE:-$UNITS_SYSTEMD_DIR/UNITS_MANIFEST.tsv}"
UNIT_SCAN_ROOT="${UNIT_SCAN_ROOT:-$REPO_ROOT}"

violations=""
fail() {
    violations+="$*"$'\n'
}

if [[ ! -d "$UNITS_SYSTEMD_DIR" ]]; then
    fail "SYSTEMD DIRECTORY MISSING: $UNITS_SYSTEMD_DIR"
fi
if [[ ! -f "$UNITS_MANIFEST_FILE" ]]; then
    fail "MANIFEST FILE MISSING: $UNITS_MANIFEST_FILE"
fi
if [[ ! -d "$UNIT_SCAN_ROOT" ]]; then
    fail "UNIT SCAN ROOT MISSING: $UNIT_SCAN_ROOT"
fi

# Read the manifest before scanning paths so system-scope units can be checked
# against the HOME of their named box. Row validation below remains authoritative.
manifest_unit_boxes=""
if [[ -f "$UNITS_MANIFEST_FILE" ]]; then
    while IFS= read -r line || [[ -n "$line" ]]; do
        IFS=$'\t' read -r unit _ <<< "$line"
        [[ -z "${unit//[[:space:]]/}" || "$unit" == \#* ]] && continue
        remainder="${line#*$'\t'}"
        box="${remainder%%$'\t'*}"
        manifest_unit_boxes+="$unit"$'\t'"$box"$'\n'
    done < "$UNITS_MANIFEST_FILE"
fi

box_for_unit() {
    local candidate="$1" lookup_unit lookup_box
    while IFS=$'\t' read -r lookup_unit lookup_box; do
        [[ "$lookup_unit" == "$candidate" ]] && { printf '%s\n' "$lookup_box"; return 0; }
    done <<< "$manifest_unit_boxes"

    case "$candidate" in
        *.service)
            candidate="${candidate%.service}.timer"
            while IFS=$'\t' read -r lookup_unit lookup_box; do
                [[ "$lookup_unit" == "$candidate" ]] && { printf '%s\n' "$lookup_box"; return 0; }
            done <<< "$manifest_unit_boxes"
            ;;
    esac
    return 0
}

# User units must use %h; system-scope rows must use their named box's absolute
# HOME. Comments are deliberately exempt so unit-history notes remain accurate.
if [[ -d "$UNITS_SYSTEMD_DIR" ]]; then
    while IFS= read -r unit_path; do
        [[ -n "$unit_path" ]] || continue
        unit_basename="$(basename "$unit_path")"
        unit_box="$(box_for_unit "$unit_basename")"
        line_number=0
        while IFS= read -r line || [[ -n "$line" ]]; do
            line_number=$((line_number + 1))
            [[ "$line" =~ ^[[:space:]]*# ]] && continue
            case "$unit_box" in
                system:live) expected_home="/home/ubuntu"; system_box_name="live" ;;
                system:discovery) expected_home="/root"; system_box_name="discovery" ;;
                *) expected_home=""; system_box_name="" ;;
            esac
            if [[ -n "$expected_home" ]]; then
                if [[ "$line" == *%h* ]]; then
                    fail "%h IN SYSTEM-SCOPE UNIT: $unit_basename line $line_number — the system manager expands %h to /root regardless of User=; use the absolute $expected_home path"
                fi
                # Match the WHOLE absolute path, not just its home prefix. Matching
                # the prefix alone let `/home/ubuntu/../../tmp` read as correctly
                # pinned (Forge review, HIGH): the prefix compares equal while the
                # path resolves outside HOME entirely. Any `..` component is a
                # rejection on its own — a unit has no legitimate reason to climb
                # out of the account it is pinned to.
                while IFS= read -r offending_path; do
                    [[ -n "$offending_path" ]] || continue
                    if [[ "$offending_path" == *"/../"* || "$offending_path" == */.. ]]; then
                        fail "SYSTEM UNIT PATH ESCAPES $expected_home VIA '..': $unit_basename line $line_number: $offending_path — write the resolved absolute path under $expected_home"
                        continue
                    fi
                    [[ "$offending_path" == "$expected_home" || "$offending_path" == "$expected_home"/* ]] && continue
                    fail "SYSTEM UNIT PATH NOT ROOTED AT $expected_home: $unit_basename line $line_number: $offending_path — manifest box $unit_box installs on $system_box_name, whose HOME is $expected_home"
                done < <(printf '%s\n' "$line" | grep -oE '(/home/[a-z][a-z0-9_-]*|/root)([^[:space:]"'"'"']*)' || true)
            else
                offending_path="$(printf '%s\n' "$line" | grep -oE '(/home/[a-z][a-z0-9_-]*|/root)/live/ralph-trades-v3' | head -1 || true)"
                [[ -n "$offending_path" ]] || continue
                fail "ABSOLUTE HOME-ROOTED REPO PATH: $unit_basename line $line_number: $offending_path — use %h"
            fi
        done < "$unit_path"
    done < <(find "$UNITS_SYSTEMD_DIR" -type f \( -name '*.service' -o -name '*.timer' \) -print)
fi

# Every OnCalendar= must PARSE. An unparseable calendar line is not fatal to
# systemd: it logs "Failed to parse calendar specification, ignoring" and keeps
# loading the unit. Nothing at runtime reports the loss — is-enabled stays
# enabled, and if the unit carries a second valid line, list-timers still shows a
# populated NEXT and a recent LAST, so even the dark-timer detector reads green.
# ralph-fill-parity-check.timer carried cron's `*/15` (systemd wants a repetition
# BASE, `0/15`) and its every-15-min RTH cadence never fired once; only the 23:30
# catch ran, and it was found by accident (issue #1572). Merge time is the only
# place this class is visible, so it fails here.
#
# SYSTEMD_ANALYZE_BIN is the parser seam: auto-detected, overridable for hosts
# that keep it off PATH and for the hermetic suite's fallback-path case.
SYSTEMD_ANALYZE_BIN="${SYSTEMD_ANALYZE_BIN:-$(command -v systemd-analyze 2>/dev/null || true)}"
calendar_unvalidated=0

# Validate ONE fully-folded logical line. Called from inside the read loop and
# again at EOF, because systemd parses a continuation that is still pending when
# the file ends — skipping it there would be a silent bypass of this very gate.
check_calendar_line() {
    local cal_unit="$1" cal_line="$2" cal_text="$3" spec parse_error

    if [[ ! "$cal_text" =~ ^[[:space:]]*OnCalendar[[:space:]]*= ]]; then
        return 0
    fi
    spec="${cal_text#*=}"
    # Reproduce the rest of the lexer's normalization, and ONLY it, so the gate
    # is neither looser nor stricter than the loader. Probed on ralph-live's
    # systemd 259: the loader trims whitespace around both the key and the value
    # (`OnCalendar = daily` and `OnCalendar=  daily  ` both schedule), but it
    # does NOT unquote and does NOT honour inline comments — `OnCalendar="daily"`,
    # `OnCalendar='daily'` and `OnCalendar=daily # note` are all rejected by
    # systemd itself, so this gate must reject them too.
    spec="${spec#"${spec%%[![:space:]]*}"}"
    spec="${spec%"${spec##*[![:space:]]}"}"
    # `OnCalendar=` with an empty value is systemd's documented reset of every
    # earlier entry, not a broken schedule.
    if [[ -z "$spec" ]]; then
        return 0
    fi

    if [[ -n "$SYSTEMD_ANALYZE_BIN" && -x "$SYSTEMD_ANALYZE_BIN" ]]; then
        # The authoritative parse: systemd-analyze calendar runs the same
        # calendar_spec_from_string() the timer loader uses, so a spec this
        # accepts is a spec the unit will actually schedule on.
        if ! parse_error="$("$SYSTEMD_ANALYZE_BIN" calendar "$spec" 2>&1 >/dev/null)"; then
            fail "UNPARSEABLE OnCalendar: $cal_unit line $cal_line: $spec — ${parse_error:-systemd rejected the specification}. systemd IGNORES an unparseable line and keeps loading the unit, so this never surfaces at runtime; verify the replacement with: systemd-analyze calendar '<spec>'"
        fi
    else
        # No systemd on this host (the macOS primary). Authoritative parsing is
        # impossible, so catch the class that put this check here — cron's
        # `*/N`, which systemd rejects in EVERY field (probed against systemd
        # 255 and ralph-live's 259) and which no valid spec contains — and say
        # out loud below that the rest went unvalidated. Passing silently here
        # would reproduce the exact failure being fixed.
        calendar_unvalidated=$((calendar_unvalidated + 1))
        if [[ "$spec" == *"*/"* ]]; then
            fail "CRON REPETITION SYNTAX IN OnCalendar: $cal_unit line $cal_line: $spec — systemd needs a repetition BASE (0/15), not cron's */15, and silently ignores the line otherwise"
        fi
    fi
}

if [[ -d "$UNITS_SYSTEMD_DIR" ]]; then
    while IFS= read -r unit_path; do
        [[ -n "$unit_path" ]] || continue
        unit_basename="$(basename "$unit_path")"
        line_number=0
        logical=""
        logical_start=0
        folding=0
        while IFS= read -r line || [[ -n "$line" ]]; do
            line_number=$((line_number + 1))
            raw="${line%$'\r'}"
            stripped="${raw#"${raw%%[![:space:]]*}"}"

            # The loader discards comment lines outright — including while a
            # continuation is pending, where folding simply resumes on the next
            # non-comment line. `;` is a comment prefix alongside `#`, and a
            # `; OnCalendar=<broken>` line is therefore not a schedule at all.
            if [[ "$stripped" == \#* || "$stripped" == \;* ]]; then
                continue
            fi

            # Fold `\` line continuations exactly the way the unit-file lexer
            # does: a folded assignment is ONE logical line to systemd, so
            # validating the first physical fragment alone would reject a unit
            # that schedules perfectly. Rule pinned by probing real units with
            # `systemd-analyze --user verify` on ralph-live's systemd 259 —
            # consume exactly one trailing backslash, drop the whitespace before
            # it, drop the continuation's leading whitespace, and join with
            # EXACTLY one space. Two probes make the details observable:
            # `...0/15\` + `:00 UTC` folds to `...0/15 :00 UTC` (so the joining
            # space is real, and systemd then rejects it), and `daily \\\` +
            # `*-*-* 05:00:00` folds to `daily \\ *-*-* 05:00:00` (so exactly
            # one backslash is consumed, not all of them). Approximating the
            # join matters: multiple spaces are tolerated between weekday and
            # date but NOT between date and time, so a sloppy fold invents
            # failures of its own.
            if [[ "$folding" -eq 1 ]]; then
                logical+=" $stripped"
            else
                logical_start=$line_number
                logical="$raw"
            fi

            # Only an ODD number of trailing backslashes continues the line —
            # an even count is an escaped literal backslash that stays in the
            # value. `OnCalendar=daily \\` is NOT folded by the loader; it is a
            # dead schedule whose spec is literally `daily \\`.
            tail_slashes=0
            slash_scan="$logical"
            while [[ "$slash_scan" == *\\ ]]; do
                slash_scan="${slash_scan%\\}"
                tail_slashes=$((tail_slashes + 1))
            done
            if (( tail_slashes % 2 == 1 )); then
                logical="${logical%\\}"
                logical="${logical%"${logical##*[![:space:]]}"}"
                folding=1
                continue
            fi

            folding=0
            check_calendar_line "$unit_basename" "$logical_start" "$logical"
            logical=""
        done < "$unit_path"

        # A continuation still pending at EOF is parsed by the loader, not
        # dropped: a file ending in `OnCalendar=Frizzday \` really does reach
        # the calendar parser and get ignored as invalid. Without this, the
        # gate's own fold state machine would swallow exactly the defect it
        # exists to catch.
        if [[ "$folding" -eq 1 && -n "$logical" ]]; then
            check_calendar_line "$unit_basename" "$logical_start" "$logical"
        fi
    done < <(find "$UNITS_SYSTEMD_DIR" -type f -name '*.timer' -print)
fi

# IN-PLANE is the UNION of two dirs on purpose. `UNITS_SYSTEMD_DIR` is a fixture
# seam that sibling suites (e.g. health_check_unit_drift.test.sh) point at a temp
# tree while leaving `UNIT_SCAN_ROOT` on the real repo. Keying the location check
# on the overridden dir alone made every real scripts/systemd/ unit read as
# "outside", which is a false positive that fires only under another suite's
# fixture — so also treat the scan root's own scripts/systemd/ as in-plane.
UNITS_SYSTEMD_DIR_CANONICAL="$UNIT_SCAN_ROOT/scripts/systemd"
if [[ -d "$UNIT_SCAN_ROOT" ]]; then
    while IFS= read -r unit_path; do
        [[ -n "$unit_path" ]] || continue
        relative_path="${unit_path#"$UNIT_SCAN_ROOT"/}"
        [[ "$unit_path" == "$UNITS_SYSTEMD_DIR"/* ]] && continue
        [[ "$unit_path" == "$UNITS_SYSTEMD_DIR_CANONICAL"/* ]] && continue
        fail "UNIT FILE OUTSIDE scripts/systemd/: $relative_path — move it into scripts/systemd/ and add a manifest row"
    done < <(find "$UNIT_SCAN_ROOT" \
        \( -type d \( -name node_modules -o -name .git -o -name .next -o -name dist \) -prune \) -o \
        -type f \( -name '*.service' -o -name '*.timer' \) -print)
fi

if [[ -d "$UNITS_SYSTEMD_DIR" && -f "$UNITS_MANIFEST_FILE" ]]; then
    seen_units=""
    duplicate_units=""
    manifest_rows=0

    while IFS= read -r line || [[ -n "$line" ]]; do
        IFS=$'\t' read -r unit _ <<< "$line"
        [[ -z "${unit//[[:space:]]/}" || "$unit" == \#* ]] && continue

        manifest_rows=$((manifest_rows + 1))
        field_count="$(awk -F $'\t' '{ print NF }' <<< "$line")"
        if [[ "$field_count" != "3" ]]; then
            fail "INVALID MANIFEST ROW (expected exactly 3 tab-separated fields): $line"
        fi

        remainder="${line#*$'\t'}"
        box="${remainder%%$'\t'*}"
        reason="${remainder#*$'\t'}"

        case "$box" in
            discovery|live|both|none|system:live|system:discovery) ;;
            *) fail "INVALID BOX '$box' FOR UNIT: $unit" ;;
        esac

        [[ -n "$reason" ]] || fail "EMPTY REASON FOR UNIT: $unit"
        [[ -f "$UNITS_SYSTEMD_DIR/$unit" ]] || fail "MANIFEST UNIT FILE MISSING: $unit"

        case $'\n'"$seen_units"$'\n' in
            *$'\n'"$unit"$'\n'*)
                case $'\n'"$duplicate_units"$'\n' in
                    *$'\n'"$unit"$'\n'*) ;;
                    *) duplicate_units+="$unit"$'\n' ;;
                esac
                ;;
        esac
        seen_units+="$unit"$'\n'
    done < "$UNITS_MANIFEST_FILE"

    if [[ -n "$duplicate_units" ]]; then
        while IFS= read -r unit; do
            [[ -n "$unit" ]] || continue
            unit_count=0
            while IFS= read -r seen_unit; do
                [[ "$seen_unit" == "$unit" ]] && unit_count=$((unit_count + 1))
            done <<< "$seen_units"
            fail "DUPLICATE MANIFEST ROW: $unit appears $unit_count times"
        done <<< "$duplicate_units"
    fi

    timer_count=0
    for timer_path in "$UNITS_SYSTEMD_DIR"/*.timer; do
        [[ -e "$timer_path" ]] || continue
        timer_count=$((timer_count + 1))
        unit="$(basename "$timer_path")"
        case $'\n'"$seen_units"$'\n' in
            *$'\n'"$unit"$'\n'*) ;;
            *) fail "MISSING MANIFEST ROW: $unit — add a row to UNITS_MANIFEST.tsv (box = discovery|live|both|none|system:live|system:discovery); a deliberately-inert unit uses 'none' with a reason, never omission." ;;
        esac
    done

    # A paired service is represented by its timer row. A timer-less service
    # still ships through this rail, so it needs an explicit manifest owner.
    for service_path in "$UNITS_SYSTEMD_DIR"/*.service; do
        [[ -e "$service_path" ]] || continue
        service_unit="$(basename "$service_path")"
        service_name="${service_unit%.service}"
        [[ -e "$UNITS_SYSTEMD_DIR/$service_name.timer" ]] && continue
        case $'\n'"$seen_units"$'\n' in
            *$'\n'"$service_unit"$'\n'*) ;;
            *) fail "MISSING MANIFEST ROW: $service_unit — timer-less services must have exactly one row in UNITS_MANIFEST.tsv." ;;
        esac
    done
else
    timer_count=0
    manifest_rows=0
fi

# Announce degraded calendar coverage on BOTH the pass and fail paths. A silent
# skip is the failure mode this whole block exists to stop (#1572).
if [[ "$calendar_unvalidated" -gt 0 ]]; then
    printf '⚠ OnCalendar NOT AUTHORITATIVELY PARSED: %s spec(s) — systemd-analyze is unavailable on this host, so only cron-`*/N` syntax was screened.\n' \
        "$calendar_unvalidated" >&2
    printf '  → Re-run on a systemd host (ssh ralph-live) before merging a timer change, or set SYSTEMD_ANALYZE_BIN to its path.\n' >&2
fi

if [[ -n "$violations" ]]; then
    while IFS= read -r violation; do
        [[ -n "$violation" ]] || continue
        printf '✗ %s\n' "$violation"
    done <<< "$violations"
    exit 1
fi

printf '✓ units manifest in sync (%s timer units, %s manifest rows)\n' "$timer_count" "$manifest_rows"
