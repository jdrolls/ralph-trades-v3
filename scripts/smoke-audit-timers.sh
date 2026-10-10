#!/usr/bin/env bash
# =============================================================================
# smoke-audit-timers.sh   (issue #882, split from #867 remaining-work item 2)
#
# Smoke-audit every migrated systemd --user timer on a Ralph box: prove each
# timer's service is WIRED (its wrapper resolves + parses), that it has EXITED
# 0, and that every known/expected timer is ENABLED — either from a fresh run
# (safe units) or from its last real scheduled invocation (market-sensitive
# units). Catches post-cutover
# regressions at cutover instead of days later:
#   - #867  forward-test-bench-refresh bun exit-127 (dora-hardcoded BUN_BIN)
#   - #813  four ralph-live backfill/stats/watchdog timers inactive/dead
#   - #821  ralph-nightly-batch.timer disabled / never-fired
# The expected-manifest assertion below closes these cases even when a disabled
# timer is absent from systemctl's --state=enabled listing.
#
# SAFETY (this runs on a REAL-MONEY box) — explicit per-box ALLOWLIST, fail-safe:
#   Force-running the wrong unit is dangerous, so anything not PROVEN safe is
#   never force-run. It is attested from its last scheduled fire instead.
#     * ralph-eval-threshold-monitor  -> auto-FLATTENS live accounts (#336)
#     * ralph-{daily,sunday}-ibkr-backfill -> contends w/ the live executor's
#       IBKR gateway clientId (#813 warning: executor stability > backfill)
#     * ralph-nightly-batch -> PAUSES + restarts the discovery engine (#535)
#   These are DENY (never force-run) or HEAVY (opt-in via --include-heavy).
#   An enabled timer that is not in any list is SKIPPED with a loud
#   "unclassified" reason — never force-run by default.
#
# MODES
#   (default)          preflight every enabled timer's wrapper (bash -n +
#                      interpreter resolvable) AND attest exit-0 from the last
#                      real scheduled invocation. Non-invasive: starts nothing.
#   --run              additionally FORCE-run the SAFE allowlist fresh
#                      (systemctl --user start is synchronous for Type=oneshot)
#                      and assert ExecMainStatus==0. DENY/HEAVY units are still
#                      only attested from history, never force-run.
#   --include-heavy    with --run, also force-run HEAVY units (engine pause).
#   --telegram         emit a one-line STARTING + summary Telegram (opt-in;
#                      manual audits stay quiet by default).
#
# USAGE
#   bash scripts/smoke-audit-timers.sh [discovery|live] [--run] [--include-heavy] [--telegram]
#   bash scripts/smoke-audit-timers.sh <discovery|live> --list-expected
#       prints one pure-query record per timer: <timer-name><TAB><CLASS>, where
#       CLASS is SAFE, HEAVY, or DENY
#   bash scripts/smoke-audit-timers.sh --resolve-box
#       prints the resolved box (discovery|live) and exits 0; exits 2 when the
#       ladder cannot resolve one. Pure query, no side effects — this is the
#       single box-identity resolver other on-box producers must call.
#   (box auto-detected from hostname when omitted)
#
# EXIT: 0 = every audited timer wired + last-exit 0 (and fresh runs 0 under
#       --run), and every classified timer enabled; 1 = any failure (unwired
#       wrapper, non-zero exit, never-fired enabled timer, or an expected timer
#       disabled/masked/missing — the #813/#821 class). Fail-loud, names unit.
# =============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# ---- args -------------------------------------------------------------------
BOX=""
DO_RUN=0
INCLUDE_HEAVY=0
DO_TELEGRAM=0
LIST_EXPECTED=0
RESOLVE_BOX=0
for a in "$@"; do
    case "$a" in
        discovery|ralph-discovery) BOX="discovery" ;;
        live|ralph-live)           BOX="live" ;;
        --run)                     DO_RUN=1 ;;
        --include-heavy)           INCLUDE_HEAVY=1 ;;
        --telegram)                DO_TELEGRAM=1 ;;
        --list-expected)           LIST_EXPECTED=1 ;;
        --resolve-box)             RESOLVE_BOX=1 ;;
        -h|--help)
            # Derive the header block's extent instead of hardcoding a line range:
            # the old '2,52p' silently truncated --help the moment the header grew.
            awk '/^# ={10,}$/ {d++; if (d==2) exit} d>=1' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
            exit 0 ;;
        *) echo "ERROR: unknown argument '$a'" >&2; exit 2 ;;
    esac
done

if [ -z "$BOX" ]; then
    if [ "$LIST_EXPECTED" -eq 1 ]; then
        echo "ERROR: --list-expected requires 'live' or 'discovery'" >&2
        exit 2
    fi
    # Box-resolution ladder (issue #1421). The scheduled unit
    # (scripts/systemd/ralph-timer-smoke-audit.service) is ONE file installed on
    # BOTH boxes, so it cannot bake a box argument — and hostname inference alone
    # does NOT work: the real hostnames are `v2202606374065475836` (discovery) and
    # `vps-20eea485` (live), neither of which matches the substrings below. Left
    # unfixed, the scheduled audit would have exited 2 on every single fire —
    # scheduled and still blind, which is the #1421 failure mode wearing a timer.
    #
    #   1. explicit CLI arg (handled above)
    #   2. RALPH_BOX env — explicit operator/test override
    #   3. installed service topology — a structural on-box fact, not a name.
    #      ORDER MATTERS, and it is not symmetric. The money-path web units
    #      (ralph-api / ralph-dashboard / ralph-nt-webhook) exist ONLY on
    #      ralph-live, so they are a clean positive for live. `ralph-engine`
    #      is NOT a clean positive for discovery: ralph-live still carries a
    #      STALE ralph-engine.service in its user manager from before the
    #      dora-split (verified on the box, 2026-08-04), so an engine-vs-web
    #      symmetric test reads live as AMBIGUOUS and falls through to a
    #      hostname that carries no role — exit 2 on every scheduled fire.
    #      Check the live-only signal first, then treat engine as discovery.
    #   4. hostname substring — kept for boxes whose names DO carry the role
    #   5. fail loud
    if [ -n "${RALPH_BOX:-}" ]; then
        case "$RALPH_BOX" in
            discovery|ralph-discovery) BOX="discovery" ;;
            live|ralph-live)           BOX="live" ;;
            *) echo "ERROR: RALPH_BOX='$RALPH_BOX' is not 'discovery' or 'live'" >&2; exit 2 ;;
        esac
    fi
    if [ -z "$BOX" ]; then
        installed_units="$(systemctl --user list-unit-files --type=service --no-legend 2>/dev/null | awk '{print $1}' || true)"
        has_engine=0; has_web=0
        case $'\n'"$installed_units"$'\n' in *$'\n'ralph-engine.service$'\n'*) has_engine=1 ;; esac
        case $'\n'"$installed_units"$'\n' in
            *$'\n'ralph-api.service$'\n'*|*$'\n'ralph-dashboard.service$'\n'*|*$'\n'ralph-nt-webhook.service$'\n'*) has_web=1 ;;
        esac
        if [ "$has_web" -eq 1 ]; then BOX="live"
        elif [ "$has_engine" -eq 1 ]; then BOX="discovery"
        fi
    fi
    if [ -z "$BOX" ]; then
        h="$(hostname -s 2>/dev/null || hostname)"
        case "$h" in
            *discovery*) BOX="discovery" ;;
            *live*|*dora*) BOX="live" ;;
        esac
    fi
    if [ -z "$BOX" ]; then
        echo "ERROR: cannot resolve box (RALPH_BOX unset, service topology ambiguous, hostname '$(hostname -s 2>/dev/null || hostname)' carries no role) — pass 'discovery' or 'live', or set RALPH_BOX" >&2
        exit 2
    fi
fi

# --resolve-box: publish the ladder above as the ONE box-identity resolver on a
# Ralph box, so a second caller (scripts/campaign_reverse_checks.py's #1100
# scheduler-enablement check) reuses it instead of reimplementing the asymmetric
# web-before-engine topology test. A reimplementation is how gotcha #115 happened:
# a resolver that passes every offline test and disagrees with production.
if [ "$RESOLVE_BOX" -eq 1 ]; then
    printf '%s\n' "$BOX"
    exit 0
fi

# ---- per-box classification -------------------------------------------------
# SAFE: idempotent batch/report/reconcile — no IBKR gateway, no order placement,
#       no engine pause. Safe to force-run fresh. Order placement on ralph-live is
#       EXCLUSIVELY the live executor's job (`ralph-live.service`, a long-running
#       system unit — NOT one of these timers); every SAFE timer here is a
#       scoring / reconcile / backup / read-only-report job. The ONE timer that
#       can touch live accounts (eval-threshold-monitor auto-flatten) is DENY.
#       Re-audit this list if a NEW timer is added that talks to CrossTrade/NT.
# HEAVY: real disruptive side effect (engine pause) — force-run only w/ --include-heavy.
# DENY: force-running is unsafe on a money-path box — attest from history only.
SAFE=(); HEAVY=(); DENY_UNIT=(); DENY_REASON=()
if [ "$BOX" = "discovery" ]; then
    SAFE=(
        forward-test-bench-refresh forward-test-weekly-digest
        ralph-edge-validate ralph-firm-score ralph-ft-funnel
        ralph-health-check ralph-winner-refresh
        ralph-discovery-evidence-watchdog # (#1952) read-only completion/session deadline check
        ralph-campaign-reverse-checks # (#1100, scheduled by #1421) read-only campaign + account evidence reader; appends only its own receipt
        ralph-funnel-freshness-watchdog # (#883) read-only per-stage funnel freshness pager
        ralph-incident-responder # (#1584) bounded monitoring-only lease writes; no broker, order, service-control, UI, copier, GitHub, deploy, or remediation action
        ralph-timer-smoke-audit # (#1421) THIS audit. Bounded recursion, not eliminated: a run
                                # cannot observe its OWN disablement, so it is registered on BOTH
                                # boxes and each box's run names the other's dark audit.
    )
    HEAVY=(
        ralph-nightly-batch ralph-weekend-refresh # pause + restart discovery engine (#535, #1199)
        ralph-weekend-refresh-catchup # (#1275, #1343) same engine-pausing wrapper as weekend-refresh
        ralph-discovery-evidence-refresh # (#1952) bounded full-universe replay; pauses and restores engine
    )
else # live
    SAFE=(
        ralph-backfill-silent-watchdog ralph-db-backup ralph-db-restore-drill ralph-stats-refresh
        ralph-fill-parity-check ralph-nt-reconciler ralph-reconcile-realized-pnl
        ralph-overnight-follower-heartbeat ralph-prop-farm-balance
        ralph-daily-digest ralph-dark-follower-liveness
        ralph-copier-coverage-reconcile # (#1380) read-only copier XML + money-path policy coverage reconcile
        ralph-nt-addon-parity # (#1534) read-only NinjaScript source hash + git ref read over ssh; never writes to nt-windows, places no orders, pauses no engine
        ralph-nt-heartbeat-coverage # (#2156) two read-only SELECTs + notify chokepoint; dedup state is a local file; no orders, IBKR gateway, NT writes, or engine pause
        ralph-ib-gateway-guard # (#2167) read-only build-floor file read, docker inspect, sudo iptables -S + notify chokepoint; never restarts the gateway or touches rules
        ralph-copy-trade-silent # (#1380) read-only zero-fill copy-trade follower watchdog
        ralph-nt-csv-pull # (#1560) read-only nt-windows listing + one SCP into the audit's CSV dir; no orders, IBKR gateway, or engine pause
        ralph-winner-reeval ralph-live-eval ralph-canary-live-strategies
        ralph-post-market-audit # (#821) money-path post-market audit, co-located on ralph-live
        ralph-schema-snapshot-refresh # (#263, #1303) read-only psql aggregate + file diff + at most three Telegram POSTs; no orders, IBKR gateway, or engine pause
        ralph-payout-eligibility # (#1224) read-only eligibility computation off the money-path DB + notify chokepoint; no orders, IBKR gateway, or engine pause
        ralph-account-snapshot-liveness # (#1055) read-only NT account-snapshot liveness pager
        ralph-sl-floor-recheck # (#1460) idempotent winner sl_floor_status reconcile off the local DB + notify chokepoint; no orders, IBKR gateway, or engine pause
        ralph-firm-score-staleness-watchdog # (#822, armed by #2107) one read-only winner_firm_scores_current query + notify chokepoint; no orders, IBKR gateway, or engine pause
        ralph-incident-observer # (#1584) monitoring-only, idempotent alert_fires-to-lifecycle DB projection; no broker, orders, services, UI, leases, or escalations
        ralph-timer-smoke-audit # (#1421) THIS audit — see the discovery block for the bounded-recursion note
    )
    DENY_UNIT=(  ralph-eval-threshold-monitor   ralph-daily-ibkr-backfill        ralph-sunday-ibkr-backfill      ralph-link-roundtrip ralph-archetype-verify ralph-repeat-alert-killer ralph-critical-alert-promoter ralph-copier-desired-repair ralph-telemetry-archive )
    DENY_REASON=("auto-flattens live accounts (#336)" "IBKR gateway contention w/ live executor (#813)" "IBKR gateway contention w/ live executor (#813)" "runs --apply --live: scoped UPDATEs against funded-seat rows (#508, #546)" "publishes live archetype verdicts and may change guarded bench execution states (#524, #1099)" "files GitHub issues; attest scheduled runs without draining more backlog (#1312)" "files GitHub issues; attest scheduled runs without draining more backlog (#1312)" "applies exact copier onoff repairs (#1617); smoke must not mutate NT workspace" "bounded DELETE of archived NT telemetry; smoke must not drain production hot tables (#1705)")
fi

# Pure ownership query for autodeploy's systemd-units rail: no systemctl, ssh,
# Telegram, hostname inference, or other side effects. The hardcoded per-box
# classification above is the single source of truth for timer placement.
if [ "$LIST_EXPECTED" -eq 1 ]; then
    for timer in ${SAFE[@]+"${SAFE[@]}"}; do
        printf '%s\tSAFE\n' "$timer"
    done
    for timer in ${HEAVY[@]+"${HEAVY[@]}"}; do
        printf '%s\tHEAVY\n' "$timer"
    done
    for timer in ${DENY_UNIT[@]+"${DENY_UNIT[@]}"}; do
        printf '%s\tDENY\n' "$timer"
    done
    exit 0
fi

# membership check that is safe when the array is empty under `set -u`
is_safe()  { local x="$1" e; for e in ${SAFE[@]+"${SAFE[@]}"};   do [ "$e" = "$x" ] && return 0; done; return 1; }
is_heavy() { local x="$1" e; for e in ${HEAVY[@]+"${HEAVY[@]}"}; do [ "$e" = "$x" ] && return 0; done; return 1; }
deny_reason_for() {
    local u="$1" i
    for i in "${!DENY_UNIT[@]}"; do [ "${DENY_UNIT[$i]}" = "$u" ] && { echo "${DENY_REASON[$i]}"; return 0; }; done
    echo ""
}

# ---- telegram (opt-in) ------------------------------------------------------
TELEGRAM_BOT_TOKEN="${TELEGRAM_BOT_TOKEN:-}"
TELEGRAM_CHAT_ID="${TELEGRAM_CHAT_ID:-}"
# send_tg <message> [severity]
#
# SEVERITY IS LOAD-BEARING, NOT COSMETIC (issue #1421, gotchas #104-105).
# scripts/notification_policy.py maps INFO and DIGEST to DeliveryAction.BATCH,
# and there is NO batch drain — a batched alert is written to the audit log and
# NEVER reaches a phone. Until #1421 this function hardcoded `--severity INFO`
# for EVERY message including the `🚨 ... FAIL` line, so the one message the
# audit exists to deliver was structurally undeliverable: the detector could
# have run daily and still paged nobody.
#
# Contract now: STARTING / PASS stay INFO (log-only is correct for routine
# success). The FAIL path passes WARNING, which the policy routes IMMEDIATE.
send_tg() {
    [ "$DO_TELEGRAM" -eq 1 ] || return 0
    [ -z "$TELEGRAM_BOT_TOKEN" ] && return 0
    [ -z "$TELEGRAM_CHAT_ID" ]  && return 0
    local severity="${2:-INFO}"
    local telegram_rc=0
    # --timeout bounds a hung call (feedback_curl_silent_telegram_failure).
    TELEGRAM_BOT_TOKEN="$TELEGRAM_BOT_TOKEN" TELEGRAM_CHAT_ID="$TELEGRAM_CHAT_ID" \
        "$SCRIPT_DIR/notify.sh" \
        --type smoke_audit_timers_status --subject "$BOX" --severity "$severity" \
        --source scripts/smoke-audit-timers.sh --message "$1" \
        --parse-mode none --timeout 15 --silent-on-missing-creds || telegram_rc=$?
    if [ "$telegram_rc" -ne 0 ]; then
        echo "WARN: smoke-audit Telegram delivery failed (rc=$telegram_rc)" >&2
    fi
}

# ---- unit helpers -----------------------------------------------------------
uctl() { systemctl --user "$@"; }   # unit state / show / start
jctl() { journalctl --user "$@"; }  # journal reads (NOT systemctl — it has no -u/--since)

# The full ExecStart struct is the single source of truth. `systemctl show -p
# ExecStart --value` renders e.g.
#   { path=/bin/bash ; argv[]=/bin/bash /x/wrap.sh ; ... ;
#     start_time=[Sat 2026-07-04 ...] ; ... ; code=exited ; status=0 }
# It carries path=, argv[], start_time=, code=, status= for ANY invocation
# shape — a bash wrapper, `python -m mod`, or `psql -c SQL` — so we never depend
# on there being a *.sh file (the false-fail that masked healthy `python -m`
# units) or on ExecMainStatus (unset for some oneshot units + cleared by
# daemon-reload).
exec_struct() { uctl show "${1}.service" -p ExecStart --value 2>/dev/null || true; }

# Preflight: the launcher binary (path=) exists + is executable; if argv names a
# shell script, it parses (bash -n). Catches the #867 wiring class (missing
# interpreter / unwired wrapper) WITHOUT running business logic. Note a wrapper
# whose INNER command is missing (bun/psql not on the box) passes preflight
# (its launcher /bin/bash exists) and is caught by the last-run status=127 —
# preflight + last-run attestation are complementary, not redundant.
preflight() {
    local st="$1" bin scr
    bin="$(sed -n 's/.*[{ ]path=\([^ ;]*\).*/\1/p' <<<"$st" | head -1)"
    [ -n "$bin" ] || { echo "no-path-in-ExecStart"; return 1; }
    [ -x "$bin" ] || { echo "launcher-not-executable: $bin"; return 1; }
    scr="$(grep -oE '/[^ ;]+\.sh' <<<"$st" | head -1 || true)"
    if [ -n "$scr" ]; then
        [ -r "$scr" ] || { echo "wrapper-unreadable: $scr"; return 1; }
        bash -n "$scr" 2>/dev/null || { echo "wrapper-syntax-error: $scr"; return 1; }
        echo "ok:$scr"; return 0
    fi
    echo "ok:$bin"; return 0
}

# Journal fallback for the last terminal run. `systemctl show` in-memory run
# state is CLEARED by `daemon-reload` — which every git-deploy triggers — so
# right after a cutover the struct reads start_time=[n/a] even for a unit that
# ran (and maybe FAILED) minutes earlier. The persistent journal survives the
# reload, so we mine it for the last completed run. Returns "status|journal|when"
# or "" when the journal window shows no terminal event.
journal_last_status() {
    local svc="$1" j fail_ln ok_ln when s
    # Time-bounded window (not a line cap): a daily/weekly timer's last terminal
    # event must be found even after a reload cleared the struct, and even if the
    # unit is chatty enough to push that event past a fixed `-n` tail. 21 days
    # covers weekly timers; grep keeps only the terminal lines so volume is fine.
    j="$(jctl --no-pager --since '-21 days' -n 4000 -u "${svc}.service" -o short-iso 2>/dev/null || true)"
    [ -n "$j" ] || { echo ""; return 0; }
    # Line-ordered terminal outcomes (status=N lives on the "Main process exited"
    # line; the "Failed with result" line does NOT carry it, so pick by position).
    # Every grep is guarded with `|| true`: a legitimate no-match (grep exits 1)
    # inside a `x="$(...)"` substitution would otherwise ABORT this function under
    # `set -euo pipefail` on bash 5.x — and a SUCCESSFUL unit has zero failure
    # lines, so the fail-grep finding nothing is the NORMAL case, not an error.
    # (bash 3.2 on macOS did not abort, which is why the stub-harness masked this.)
    fail_ln="$(grep -nE 'Failed with result|Main process exited, code=exited, status=[1-9]' <<<"$j" | tail -1 | cut -d: -f1 || true)"
    ok_ln="$(grep -nE 'Deactivated successfully|Finished ' <<<"$j" | tail -1 | cut -d: -f1 || true)"
    if [ -n "$fail_ln" ] && { [ -z "$ok_ln" ] || [ "$fail_ln" -gt "$ok_ln" ]; }; then
        s="$(grep -E 'Main process exited, code=exited, status=[0-9]' <<<"$j" | tail -1 | grep -oE 'status=[0-9]+' | grep -oE '[0-9]+' || true)"
        when="$(grep -E 'Failed with result|Main process exited' <<<"$j" | tail -1 | awk '{print $1}' || true)"
        echo "${s:-1}|journal|${when}"
    elif [ -n "$ok_ln" ]; then
        when="$(grep -E 'Deactivated successfully|Finished ' <<<"$j" | tail -1 | awk '{print $1}' || true)"
        echo "0|journal|${when}"
    else
        echo ""   # no terminal event in window — treat as no-attestation
    fi
}

# Last real invocation. Prefer the struct (start_time/status); when the struct
# is cleared (start_time=[n/a], e.g. post daemon-reload) fall back to the
# persistent journal before concluding NEVER_RAN. code column is "exited" for
# a struct hit, "journal" for a journal-attested hit.
last_state() {
    local st="$1" svc="$2" when status code jl
    when="$(sed -n 's/.*start_time=\[\([^]]*\)\].*/\1/p' <<<"$st")"
    if [ -z "$when" ] || [ "$when" = "n/a" ]; then
        jl="$(journal_last_status "$svc")"
        [ -n "$jl" ] && { echo "$jl"; return 0; }
        echo "NEVER_RAN"; return 0
    fi
    status="$(sed -n 's/.*[; ]status=\([0-9][0-9]*\).*/\1/p' <<<"$st")"; status="${status:-?}"
    code="$(sed -n 's/.*[; ]code=\([a-z()-]*\).*/\1/p' <<<"$st")"; code="${code:-?}"
    echo "${status}|${code}|${when}"
}

# Timer armed? A loaded-but-unstarted timer (the #813/#821 class) has NO next
# elapse: NextElapseUSecRealtime empty AND NextElapseUSecMonotonic=infinity.
# An armed realtime timer has NextElapseUSecRealtime set (Monotonic=0);
# a monotonic timer has a finite Monotonic. So: armed iff Realtime is set OR
# Monotonic is finite-and-nonzero.
timer_armed() {
    local rt mono
    rt="$(uctl show "${1}.timer" -p NextElapseUSecRealtime --value 2>/dev/null || true)"
    mono="$(uctl show "${1}.timer" -p NextElapseUSecMonotonic --value 2>/dev/null || true)"
    [ -n "$rt" ] && return 0
    { [ -n "$mono" ] && [ "$mono" != "infinity" ] && [ "$mono" != "0" ]; } && return 0
    return 1
}

journal_tail() { jctl --no-pager -n 20 -u "${1}.service" 2>/dev/null | sed 's/^/      /' || true; }

# ---- run --------------------------------------------------------------------
enabled_timers="$(uctl list-unit-files 'ralph-*' 'forward-test*' --type=timer --state=enabled --no-legend 2>/dev/null | awk '{print $1}' | sed 's/\.timer$//' | sort)"
[ -n "$enabled_timers" ] || { echo "ERROR: no enabled ralph timers found on box=$BOX (systemctl --user)"; exit 1; }

echo "=================================================================="
echo " smoke-audit-timers  box=$BOX  mode=$([ $DO_RUN -eq 1 ] && echo run || echo preflight)  heavy=$INCLUDE_HEAVY"
echo " $(date -u '+%Y-%m-%d %H:%M:%SZ')  host=$(hostname -s 2>/dev/null || hostname)"
echo "=================================================================="
send_tg "🩺 smoke-audit-timers STARTING box=$BOX mode=$([ $DO_RUN -eq 1 ] && echo run || echo preflight)"

FAILURES=0; PENDING=0
declare -a FAIL_NAMES=()
fail() { FAILURES=$((FAILURES+1)); FAIL_NAMES+=("$1"); }

for svc in $enabled_timers; do
    st="$(exec_struct "$svc")"
    pf="$(preflight "$st" || true)"
    if [[ "$pf" != ok:* ]]; then
        echo "  ✗ $svc  PREFLIGHT FAIL — $pf"
        journal_tail "$svc"
        fail "$svc(preflight:$pf)"
        continue
    fi

    # decide force-run eligibility
    force=0
    if is_safe "$svc"; then
        force=$DO_RUN
    elif is_heavy "$svc"; then
        [ "$DO_RUN" -eq 1 ] && [ "$INCLUDE_HEAVY" -eq 1 ] && force=1
    fi
    dreason="$(deny_reason_for "$svc")"

    if [ "$force" -eq 1 ]; then
        echo "  ▶ $svc  force-run (systemctl --user start, synchronous oneshot) ..."
        rc=0
        uctl start "${svc}.service" >/dev/null 2>&1 || rc=$?
        ls2="$(last_state "$(exec_struct "$svc")" "$svc")"; status2="${ls2%%|*}"
        if [ "$rc" -eq 0 ] && [ "$status2" = "0" ]; then
            echo "    ✓ $svc  fresh-run exit 0"
        else
            echo "    ✗ $svc  fresh-run FAIL rc=$rc status=$status2"
            journal_tail "$svc"
            fail "$svc(fresh:rc=$rc/status=$status2)"
        fi
        continue
    fi

    # not force-run: attest exit-0 from the last real scheduled invocation
    ls="$(last_state "$st" "$svc")"
    tag="wired"
    [ -n "$dreason" ] && tag="DENY[$dreason]"
    if ! is_safe "$svc" && ! is_heavy "$svc" && [ -z "$dreason" ]; then
        tag="UNCLASSIFIED(add to allowlist)"
    fi
    if [ "$ls" = "NEVER_RAN" ]; then
        if timer_armed "$svc"; then
            echo "  ○ $svc  $tag — PENDING (armed, no run yet; awaiting first scheduled fire)"
            PENDING=$((PENDING+1))
        else
            echo "  ✗ $svc  $tag — DEAD: enabled but NOT armed (no next-elapse, never ran; #813/#821 class)"
            fail "$svc(dead-unarmed)"
        fi
    else
        status="${ls%%|*}"; rest="${ls#*|}"; code="${rest%%|*}"; when="${ls##*|}"
        if [ "$status" = "0" ]; then
            echo "  ✓ $svc  $tag — preflight ok, last real run exit 0 ($when)"
        else
            echo "  ✗ $svc  $tag — last real run status=$status code=$code ($when)"
            journal_tail "$svc"
            fail "$svc(last:status=$status/$code)"
        fi
    fi
done

# EXPECTED is derived from the classification manifest, not a second list: an
# expected timer that is disabled/masked/missing would otherwise be invisible to
# the enabled-only loop above — exactly the #813/#821 recurrence class.
EXPECTED=(
    ${SAFE[@]+"${SAFE[@]}"}
    ${HEAVY[@]+"${HEAVY[@]}"}
    ${DENY_UNIT[@]+"${DENY_UNIT[@]}"}
)
for svc in "${EXPECTED[@]+"${EXPECTED[@]}"}"; do
    state="$(uctl is-enabled "${svc}.timer" 2>/dev/null || true)"
    if [ "$state" = "enabled" ]; then
        echo "  ✓ $svc  expected+enabled"
        continue
    fi

    case "$state" in
        disabled) state_label="DISABLED" ;;
        masked)   state_label="MASKED" ;;
        *)        state_label="MISSING-OR-UNKNOWN" ;;
    esac
    echo "  ✗ $svc  EXPECTED-BUT-${state_label} — #813/#821 class: timer known to this box but not enabled"
    fail "$svc(EXPECTED-BUT-${state_label}: #813/#821 class — timer known to this box but not enabled)"
done

echo "------------------------------------------------------------------"
if [ "$FAILURES" -eq 0 ]; then
    echo "  RESULT: PASS — all enabled + expected timers on box=$BOX wired + exit 0 (${PENDING} pending/armed)"
    send_tg "✅ smoke-audit-timers box=$BOX PASS (${PENDING} pending)"
    exit 0
else
    echo "  RESULT: FAIL ($FAILURES) — ${FAIL_NAMES[*]}"
    # WARNING (not INFO) — see send_tg: INFO is batched and never delivered.
    send_tg "🚨 smoke-audit-timers box=$BOX FAIL ($FAILURES): ${FAIL_NAMES[*]}" WARNING
    exit 1
fi
