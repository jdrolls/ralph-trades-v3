#!/bin/bash
# run_nt_csv_recheck.sh — invoke post_market_audit.py --nt-csv-recheck (issue #784).
#
# Re-runs ONLY the NT CSV cross-reference for a date (no backtests). The
# nightly-batch audit's CSV cross-reference runs ~5 min after the close and races
# the NT Grid CSV copy+Syncthing (~10-15 min later), so a clean day is often
# falsely AUDIT_CSV_SKIPPED. The PostMarketCheck orchestrator runs ~2h later when
# the CSV is present and calls this to upgrade the attestation cheaply.
#
# Mirrors run_full_post_market_audit.sh so an L4-restricted caller can invoke via
# the whitelisted `bash <script-path>` pattern without a cd/source/python chain.
#
# Usage:
#   bash ~/live/ralph-trades-v3/scripts/run_nt_csv_recheck.sh [YYYY-MM-DD]
#   bash ~/live/ralph-trades-v3/scripts/run_nt_csv_recheck.sh --recover [YYYY-MM-DD]
#
# Defaults date to today (UTC). Prints the recheck output (incl. exactly one
# AUDIT_CSV_RECHECK=present|absent line) to stdout.
#
# Ralph-live default path (issue #1711): if the local recheck is absent, try
# Path A (`pull_nt_csv_from_windows.sh`) once and re-run. Production preExec
# SSHes this wrapper, not Mac `--recover`, so a CSV sitting on nt-windows
# must be fetchable here or the orchestrator files a false audit-degraded.
# Pull failure / absent-upstream stays PARTIAL (exit 0 + original absent).

set -uo pipefail

# --recover is Mac Path-B hop repair (opt-in). The default path runs on
# ralph-live and, since #1711, Path-A pulls once if the local recheck is absent.
if [[ "${1:-}" == "--recover" ]]; then
    shift
    RECOVER_MODE=true
else
    RECOVER_MODE=false
fi

AUDIT_DATE="${1:-$(date -u +%Y-%m-%d)}"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"

has_persistence_degraded_marker() {
    grep -Eq '^AUDIT_NT_PERSISTENCE_DEGRADED=true count=[0-9]+([[:space:]]|$)' <<< "$1"
}

if [[ "$RECOVER_MODE" == true ]]; then
    if [[ ! "$AUDIT_DATE" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]]; then
        echo "ERROR: date must be YYYY-MM-DD" >&2
        exit 2
    fi

    SSH="${SSH_BIN:-ssh}"
    SCP="${SCP_BIN:-scp}"
    JQ="${JQ_BIN:-jq}"
    DEST_HOST="${NT_CSV_DEST_HOST:-ralph-live}"
    REMOTE_RECHECK_PATH="${NT_CSV_REMOTE_RECHECK_PATH:-~/live/ralph-trades-v3/scripts/run_nt_csv_recheck.sh}"
    HOP_STATUS_BIN="${NT_CSV_HOP_STATUS_BIN:-$SCRIPT_DIR/nt_csv_hop_status.sh}"
    SHIP_SCRIPT="${NT_CSV_SHIP_SCRIPT:-$SCRIPT_DIR/ship_nt_csv_to_ralph_live.sh}"
    LOCAL_DIR="${NT_CSV_LOCAL_DIR:-$HOME/live/ninjatrader/backtests}"
    WINDOWS_HOST="${NT_CSV_WINDOWS_HOST:-nt-windows}"
    # These stay separate from the PowerShell probe dirs below.  OpenSSH's
    # SFTP implementation needs a literal forward-slash Windows path, not a
    # PowerShell expression or a remotely quoted path.
    SCP_HOP1_DIR="${NT_CSV_WINDOWS_HOP1_SCP_DIR:-C:/backtests}"
    SCP_HOP2_DIR="${NT_CSV_WINDOWS_HOP2_SCP_DIR:-C:/Users/Administrator/Documents/backtests}"
    GH="${GH_BIN:-gh}"
    REPO="${NT_CSV_GH_REPO:-jdrolls/ralph-trades-v3}"
    PAI_DIR="${PAI_DIR:-$HOME/.claude/PAI}"
    NOTIFY_BIN="${NT_CSV_NOTIFY_BIN:-${PAI_DIR}/Tools/SendTelegramDM.ts}"
    # launchd cron has no reliable PATH; BUN_BIN remains an explicit test/ops seam.
    BUN="${BUN_BIN:-$HOME/.bun/bin/bun}"

    command -v "$JQ" >/dev/null 2>&1 || { echo "ERROR: jq is required" >&2; exit 2; }
    if [[ ! "$DEST_HOST" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ || ! "$WINDOWS_HOST" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]]; then
        echo "ERROR: NT CSV SSH hosts must be safe host aliases" >&2
        exit 2
    fi
    if [[ ! "$REMOTE_RECHECK_PATH" =~ ^~/[A-Za-z0-9._/-]+$ || "$REMOTE_RECHECK_PATH" == *..* ]]; then
        echo "ERROR: NT_CSV_REMOTE_RECHECK_PATH must be a safe ~/ relative path" >&2
        exit 2
    fi

    run_remote_recheck() {
        if [[ -n "${NT_CSV_REMOTE_RECHECK_BIN:-}" ]]; then
            "$NT_CSV_REMOTE_RECHECK_BIN" "$AUDIT_DATE"
        else
            # ssh joins remote argv into a login-shell command. A transmitted
            # ~/ prefix is expanded before the stdin program sees $1, so send
            # only the already-validated relative suffix and anchor it to HOME
            # inside the remote program.
            remote_recheck_rel="${REMOTE_RECHECK_PATH#\~/}"
            printf '%s\n' 'set -eu
rel="$1"
case "$rel" in
  ""|/*|*..*|*[!A-Za-z0-9._/-]*) exit 2 ;;
esac
exec bash "$HOME/$rel" "$2"' | "$SSH" "$DEST_HOST" bash -s -- "$remote_recheck_rel" "$AUDIT_DATE"
        fi
    }

    # The wrapper contract is one machine verdict. Keep recovery diagnostics, but
    # only print the terminal verdict after the recovery decision is known.
    parse_recheck() {
        local output="$1"
        RECHECK_VERDICT="$(printf '%s\n' "$output" | awk '
            /^AUDIT_CSV_RECHECK=/ {
                verdicts++
                if ($0 ~ /^AUDIT_CSV_RECHECK=(present|absent)([[:space:]]|$)/) valid = $0
                else invalid = 1
            }
            END {
                if (verdicts == 1 && !invalid && valid != "") print valid
                else exit 1
            }
        ')" || return 1
        case "$RECHECK_VERDICT" in
            AUDIT_CSV_RECHECK=present*) RECHECK_STATE=present ;;
            AUDIT_CSV_RECHECK=absent*) RECHECK_STATE=absent ;;
            *) return 1 ;;
        esac
    }

    print_recheck_diagnostics() {
        printf '%s\n' "$1" | grep -Ev '^AUDIT_CSV_RECHECK=(present|absent)([[:space:]]|$)' || true
    }

    send_self_heal_notice() {
        local message="$1"
        if [[ -n "${NT_CSV_NOTIFY_BIN:-}" ]]; then
            # Test seam contract: NT_CSV_NOTIFY_BIN consumes the message on stdin.
            printf '%s\n' "$message" | "$NOTIFY_BIN"
        else
            # The trusted helper owns credentials; never source them or put tokens in a URL.
            printf '%s\n' "$message" | "$BUN" "$NOTIFY_BIN"
        fi
    }

    if ! recheck_output="$(run_remote_recheck 2>&1)"; then
        echo "ERROR: remote NT CSV recheck failed: $recheck_output" >&2
        exit 1
    fi
    if ! parse_recheck "$recheck_output"; then
        echo "ERROR: remote NT CSV recheck must return exactly one AUDIT_CSV_RECHECK verdict" >&2
        exit 1
    fi
    if [[ "$RECHECK_STATE" == present ]]; then
        print_recheck_diagnostics "$recheck_output"
        printf '%s\n' "$RECHECK_VERDICT"
        exit 0
    fi
    initial_absent_verdict="$RECHECK_VERDICT"
    print_recheck_diagnostics "$recheck_output"

    # The CSV reached the consumer. A bridge fetch cannot repair missing NT
    # persistence and must not file a misleading delivery issue.
    if has_persistence_degraded_marker "$recheck_output"; then
        echo 'NT_CSV_PULL=skipped_persistence_degraded'
        printf '%s\n' "$initial_absent_verdict"
        exit 0
    fi

    if ! hop_json="$(bash "$HOP_STATUS_BIN" "$AUDIT_DATE")"; then
        echo "ERROR: NT CSV hop probe failed" >&2
        exit 1
    fi
    if ! printf '%s' "$hop_json" | "$JQ" -e --arg date "$AUDIT_DATE" '
        type == "object" and .date == $date and
        ([.hop1_target_present, .hop2_target_present, .hop3_target_present, .hop4_target_present] | all(type == "boolean")) and
        ([.hop1_matching_basenames, .hop2_matching_basenames, .hop3_matching_basenames, .hop4_matching_basenames] | all(type == "array" and all(.[]; type == "string"))) and
        (.first_missing | type == "string")
    ' >/dev/null; then
        echo "ERROR: NT CSV hop probe returned invalid JSON schema" >&2
        exit 1
    fi
    printf 'NT_CSV_HOP_STATUS=%s\n' "$hop_json"

    target_present() { printf '%s' "$hop_json" | "$JQ" -e "$1 == true" >/dev/null; }
    # Hop-status orders matching names chronologically by their canonical
    # HH-MM AM|PM suffix, so the final entry is the latest filename time.
    target_name() { printf '%s' "$hop_json" | "$JQ" -er "${1}_matching_basenames[-1]"; }

    is_safe_windows_scp_dir() {
        local path="$1"
        [[ "$path" =~ ^[A-Za-z]:/([A-Za-z0-9._\ -]+/)*[A-Za-z0-9._\ -]+$ ]] &&
            [[ "$path" != *'/./'* && "$path" != */. && "$path" != *'/../'* && "$path" != */.. ]]
    }

    is_safe_target_basename() {
        local name="$1"
        [[ "$name" =~ ^NinjaTrader\ Grid\ ${AUDIT_DATE}\ (0[1-9]|1[0-2])-[0-5][0-9]\ (AM|PM)\.csv$ ]] &&
            [[ "$name" != */* && "$name" != *\\* && "$name" != *[[:cntrl:]]* ]]
    }

    time_sort_record() {
        local name="$1" hour minute meridiem hour24
        if [[ ! "$name" =~ ^NinjaTrader\ Grid\ ${AUDIT_DATE}\ (0[1-9]|1[0-2])-([0-5][0-9])\ (AM|PM)\.csv$ ]]; then
            return 1
        fi
        hour="${BASH_REMATCH[1]}"
        minute="${BASH_REMATCH[2]}"
        meridiem="${BASH_REMATCH[3]}"
        hour24=$((10#$hour))
        if [[ "$meridiem" == AM && "$hour24" -eq 12 ]]; then
            hour24=0
        elif [[ "$meridiem" == PM && "$hour24" -ne 12 ]]; then
            hour24=$((hour24 + 12))
        fi
        printf '%02d%02d\t%s\n' "$hour24" "$((10#$minute))" "$name"
    }

    fetch_windows_csv() {
        local hop="$1" scp_dir="$2" target="$3"
        if ! is_safe_windows_scp_dir "$scp_dir"; then
            echo "ERROR: SCP directory for Windows $hop must be a safe absolute forward-slash path" >&2
            exit 2
        fi
        if ! is_safe_target_basename "$target"; then
            echo "ERROR: probe $hop target must be a safe basename" >&2
            exit 2
        fi
        mkdir -p "$LOCAL_DIR" || { echo "ERROR: cannot create local CSV directory: $LOCAL_DIR" >&2; exit 1; }
        "$SCP" "${WINDOWS_HOST}:${scp_dir}/${target}" "$LOCAL_DIR/" || {
            printf 'NT_CSV_FETCH_FORWARD=hop_unreachable source=%s\n' "$hop" >&2
            echo "ERROR: SCP recovery fetch from Windows $hop failed" >&2
            exit 1
        }
    }

    select_local_target() {
        local path name record
        local -a records=()
        shopt -s nullglob
        for path in "$LOCAL_DIR"/NinjaTrader\ Grid\ "$AUDIT_DATE"\ *.csv; do
            [[ -f "$path" ]] || continue
            name="${path##*/}"
            is_safe_target_basename "$name" || continue
            record="$(time_sort_record "$name")" || continue
            records+=("$record")
        done
        shopt -u nullglob
        ((${#records[@]})) || return 0
        # Match hop-status: select the chronologically latest canonical suffix,
        # with basename as a stable tie-breaker.
        printf '%s\n' "${records[@]}" | LC_ALL=C sort -t $'\t' -k1,1n -k2,2 | tail -n 1 | cut -f2-
    }

    # Prefer hop2, the closest confirmed Windows copy, before hop1; select the latest
    # filename for a date.  If that exact file is already on the Mac, do not
    # fetch it again; otherwise fetch it before invoking the bridge.
    local_target="$(select_local_target)"
    source_hop=''
    source_dir=''
    if target_present '.hop2_target_present'; then
        local_target="$(target_name '.hop2')" || { echo "ERROR: probe hop2 target has no basename" >&2; exit 1; }
        source_hop=hop2
        source_dir="$SCP_HOP2_DIR"
    elif target_present '.hop1_target_present'; then
        local_target="$(target_name '.hop1')" || { echo "ERROR: probe hop1 target has no basename" >&2; exit 1; }
        source_hop=hop1
        source_dir="$SCP_HOP1_DIR"
    fi

    if [[ -n "$local_target" ]]; then
        if ! is_safe_target_basename "$local_target"; then
            echo "ERROR: probe target must be a safe NinjaTrader Grid basename for $AUDIT_DATE" >&2
            exit 2
        fi
        if [[ -n "$source_hop" && ! -f "$LOCAL_DIR/$local_target" ]]; then
            fetch_windows_csv "$source_hop" "$source_dir" "$local_target"
        fi
        if [[ ! -f "$LOCAL_DIR/$local_target" ]]; then
            echo "ERROR: target CSV is not present on Mac after recovery fetch" >&2
            exit 1
        fi
        # Preserve the bridge's argv contract while exposing the exact selected
        # basename to test seams and future bridge diagnostics.
        NT_CSV_SELECTED_TARGET="$local_target" bash "$SHIP_SCRIPT" || { echo "ERROR: NT CSV shipping script failed" >&2; exit 1; }
        if ! recheck_output="$(run_remote_recheck 2>&1)"; then
            echo "ERROR: second remote NT CSV recheck failed: $recheck_output" >&2
            exit 1
        fi
        if ! parse_recheck "$recheck_output"; then
            echo "ERROR: second remote recheck must return exactly one AUDIT_CSV_RECHECK verdict" >&2
            exit 1
        fi
        final_verdict="$RECHECK_VERDICT"
        print_recheck_diagnostics "$recheck_output"
        if [[ "$RECHECK_STATE" == present ]]; then
            notice="NT CSV self-healed for $AUDIT_DATE: recovered bridge input and restored the audit cross-reference."
            echo "AUDIT_CSV_SELF_HEALED=true"
            printf '%s\n' "$final_verdict"
            send_self_heal_notice "$notice" || { echo "ERROR: self-heal Telegram notice failed" >&2; exit 1; }
            exit 0
        fi
    fi

    if [[ "$(printf '%s' "$hop_json" | "$JQ" -r .first_missing)" == *:hop_unreachable ]]; then
        echo "ERROR: NT CSV recovery remains indeterminate because a bridge hop is unreachable" >&2
        exit 1
    fi

    title="[Audit Degraded $AUDIT_DATE] NT CSV cross-reference skipped"
    # Do not depend on GitHub's search parser here: enumerate the label
    # set and use jq for the exact title match. A failed list remains fatal.
    if ! issue_list="$("$GH" issue list --repo "$REPO" --label audit-degraded --state all --json number,title --limit 1000 2>&1)"; then
        echo "ERROR: audit-degraded issue dedup lookup failed: $issue_list" >&2
        exit 1
    fi
    if ! existing_issue="$(printf '%s' "$issue_list" | "$JQ" -r --arg title "$title" '[.[] | select(.title == $title) | .number] | .[0] // empty')"; then
        echo "ERROR: audit-degraded issue dedup response was invalid JSON" >&2
        exit 1
    fi
    if [[ -z "$existing_issue" ]]; then
        body_file="$(mktemp "${TMPDIR:-/tmp}/nt-csv-degraded.XXXXXX")" || { echo "ERROR: unable to create issue body file" >&2; exit 1; }
        trap 'rm -f "$body_file"' EXIT
        printf '## Audit-Degraded Run — %s\n\nThe post-market audit is missing its NT CSV cross-reference. The DB-side reconciler may still return a verdict, but this second attestation layer is unavailable; verdict is ⚠️ PARTIAL.\n\n## Four-hop diagnosis\n\n```json\n%s\n```\n\n*Auto-filed early by run_nt_csv_recheck.sh --recover; the later PostMarketCheck will deduplicate by this exact title.*\n' "$AUDIT_DATE" "$hop_json" > "$body_file"
        if ! create_output="$("$GH" issue create --repo "$REPO" --title "$title" --label audit-degraded --body-file "$body_file" 2>&1)"; then
            echo "ERROR: audit-degraded issue create failed: $create_output" >&2
            exit 1
        fi
        printf '%s\n' "$create_output"
    else
        echo "NT_CSV_DEGRADED_ISSUE_DEDUP=#${existing_issue}"
    fi
    printf '%s\n' "${final_verdict:-$initial_absent_verdict}"
    exit 0
fi

ENGINE_DIR="$(dirname "$SCRIPT_DIR")/engine"
VENV_PY="$ENGINE_DIR/.venv/bin/python3"
AUDIT_PY="$SCRIPT_DIR/post_market_audit.py"

if [[ ! -x "$VENV_PY" ]]; then
    echo "ERROR: engine venv python missing at $VENV_PY" >&2
    exit 2
fi
if [[ ! -f "$AUDIT_PY" ]]; then
    echo "ERROR: post_market_audit.py missing at $AUDIT_PY" >&2
    exit 2
fi

cd "$ENGINE_DIR" || exit 2

run_python_recheck() {
    "$VENV_PY" "$AUDIT_PY" --nt-csv-recheck --date "$AUDIT_DATE"
}

recheck_output="$(run_python_recheck)" || {
    echo "ERROR: NT CSV recheck python failed" >&2
    exit 1
}

if printf '%s\n' "$recheck_output" | grep -q '^AUDIT_CSV_RECHECK=present'; then
    printf '%s\n' "$recheck_output"
    exit 0
fi

# Persistence degradation means the audit could not establish a trustworthy
# classification. Pulling the CSV cannot repair that condition, so keep the
# classifier's fail-closed absent verdict and its diagnostics without starting
# Path A or running the audit a second time.
if has_persistence_degraded_marker "$recheck_output"; then
    printf '%s\n' "$recheck_output"
    echo 'NT_CSV_PULL=skipped_persistence_degraded'
    exit 0
fi

# Path A self-heal (#1711). NT_CSV_PULL_BIN is the test seam; production
# resolves to this repo's pull_nt_csv_from_windows.sh. Missing binary is
# treated as "could not pull" so older stub harnesses stay byte-identical.
PULL_BIN="${NT_CSV_PULL_BIN:-$SCRIPT_DIR/pull_nt_csv_from_windows.sh}"
if [[ -f "$PULL_BIN" ]]; then
    pull_rc=0
    pull_output="$(bash "$PULL_BIN" "$AUDIT_DATE" 2>&1)" || pull_rc=$?
    printf '%s\n' "$pull_output"
    if [[ "$pull_rc" -eq 0 ]] && printf '%s\n' "$pull_output" | grep -qE '^NT_CSV_PULL=(pulled|already-present)([[:space:]]|$)'; then
        recheck_output="$(run_python_recheck)" || {
            echo "ERROR: NT CSV recheck python failed after Path A pull" >&2
            exit 1
        }
        printf '%s\n' "$recheck_output"
        exit 0
    fi
else
    echo "NT CSV Path A pull skipped: $PULL_BIN not found" >&2
fi

printf '%s\n' "$recheck_output"
exit 0
