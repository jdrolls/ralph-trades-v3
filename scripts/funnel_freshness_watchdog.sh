#!/bin/bash
# Funnel-Freshness Watchdog — positive-liveness assertion (issue #883, split from #867)
#
# WHY THIS EXISTS (positive liveness > failure alerts):
# The #867 bench-lifecycle freeze fired nightly 🚨 FAILED Telegram alerts for 4
# nights and went UNACTIONED (alert fatigue — #800). Failure alerts proved
# ignorable. A positive-liveness watchdog does not depend on humans reading
# noise: it asserts the graduation funnel is *advancing* and fires exactly once,
# per stalled stage, when that stage's freshest timestamp stops moving.
#
# STAGES (per-stage MAX timestamp, per-stage staleness threshold):
#   bench_enroll   forward_test_bench.max(enrolled_at)          (bench enroll)
#   exec_verify    live_strategies.max(execution_verified_at)   (exec-verify)
#   edge_validate  winners.max(edge_validated_at)               (edge-validate)
#   linker         nt_executions.max(reconciled_at)             (round-trip fill linkage)
#
# The issue names a "linker completion timestamp"; the round-trip linker
# (scripts/link_roundtrip_fills.py) has NO dedicated linked_at column — it stamps
# nt_executions.matched_position_id (untimed). reconciled_at is set by TWO writers,
# both `WHERE ... AND reconciled_at IS NULL` (once-per-row): the 60s executor
# reconciler on the primary leg AND the round-trip linker on the opposite leg.
# So max(reconciled_at) measures TOTAL fill-linkage liveness (does ANY linking
# still happen), NOT round-trip-linker-only liveness — during active trading the
# 60s reconciler keeps it fresh even if the round-trip linker alone is frozen.
# It therefore fires only when ALL fill-linking dies (which is what starves
# exec-verify of fresh data). The stage is labelled "Fill-linkage" for honesty;
# a dedicated oldest-unlinked-opposite-leg signal is the follow-up for
# round-trip-linker-only coverage. (Documented choice — see ISA `## Decisions`.)
#
# Mirrors scripts/firm_score_staleness_watchdog.sh (#822) and
# scripts/backfill_silent_watchdog.sh (#223), inheriting the PR #229 defenses:
#   - Telegram creds REQUIRED — a silent watchdog with no alert channel is not a
#     watchdog; missing creds => exit non-zero so the unit shows red.
#   - send_telegram gates on a confirmed HTTP 200 (%{http_code}); a failed
#     delivery does NOT consume the dedup slot, so the next tick retries.
#   - Dedup is per-stage, keyed on the observed max(ts) CONTENT (not a state-file
#     mtime) — immune to NTP skew / manual touch / partial recovery, and a NEW
#     outage (max ts advanced then stalled again) fires anew.
#   - State cleared per-stage when that stage's freshness returns.
#   - psql stdout/stderr captured SEPARATELY so a server NOTICE containing '|'
#     cannot pollute the parse or the content-keyed dedup slot.
#
# Runs on ralph-discovery (bench/edge/exec-verify funnel host; it reaches the
# authoritative Postgres), user systemd, daily.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ENGINE_DIR="${RALPH_ENGINE_DIR:-$SCRIPT_DIR/../engine}"
ENV_FILE="${RALPH_ENV_FILE:-$ENGINE_DIR/.env}"
STATE_DIR="${RALPH_STATE_DIR:-${HOME}/.ralph-state}"
# psql binary is overridable so the stub-harness can inject a fake on PATH.
PSQL_BIN="${RALPH_PSQL_BIN:-psql}"

# Per-stage staleness thresholds (HOURS). Defaults are generous enough to survive
# a weekend + a normal 1–2 day no-advance spell, yet catch a multi-day freeze:
#   bench_enroll  48h  — bench-refresh runs nightly (every day incl weekends).
#   exec_verify   96h  — live-eval runs nightly but execution_verified_at only
#                        advances when a seat newly passes; 96h tolerates a normal
#                        no-pass spell and catches a true freeze (#867 was ~5 days).
#   edge_validate 72h  — FT edge-validate runs nightly on discovery; 72h survives
#                        a weekend pause.
#   linker        72h  — reconciled_at advances only when there are live fills
#                        (trading days); 72h survives Fri-close → Mon-open.
STALE_BENCH_HOURS="${RALPH_FUNNEL_STALE_BENCH_HOURS:-48}"
STALE_EXEC_VERIFY_HOURS="${RALPH_FUNNEL_STALE_EXEC_VERIFY_HOURS:-96}"
STALE_EDGE_HOURS="${RALPH_FUNNEL_STALE_EDGE_HOURS:-72}"
STALE_LINKER_HOURS="${RALPH_FUNNEL_STALE_LINKER_HOURS:-72}"

log() { echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') funnel-freshness-watchdog: $*"; }
err() { echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') funnel-freshness-watchdog ERROR: $*" >&2; }

# Ensure state dir exists; if we can't write state we'd false-fire forever.
if ! mkdir -p "$STATE_DIR"; then
    err "cannot create state dir $STATE_DIR"
    exit 1
fi

# Load Telegram + Postgres credentials from engine/.env.
TELEGRAM_BOT_TOKEN=""
TELEGRAM_CHAT_ID=""
PGHOST_VAL="127.0.0.1"
PGPORT_VAL="5432"
PGUSER_VAL="ralph"
PGPASS_VAL="ralph"
PGDB_VAL="ralph"
if [[ -f "$ENV_FILE" ]]; then
    TELEGRAM_BOT_TOKEN=$(grep '^TELEGRAM_BOT_TOKEN=' "$ENV_FILE" | cut -d= -f2- || true)
    TELEGRAM_CHAT_ID=$(grep '^TELEGRAM_CHAT_ID=' "$ENV_FILE" | cut -d= -f2- || true)
    PGHOST_VAL=$(grep '^POSTGRES_HOST=' "$ENV_FILE" | cut -d= -f2- || echo "$PGHOST_VAL")
    PGPORT_VAL=$(grep '^POSTGRES_PORT=' "$ENV_FILE" | cut -d= -f2- || echo "$PGPORT_VAL")
    PGUSER_VAL=$(grep '^POSTGRES_USER=' "$ENV_FILE" | cut -d= -f2- || echo "$PGUSER_VAL")
    PGPASS_VAL=$(grep '^POSTGRES_PASSWORD=' "$ENV_FILE" | cut -d= -f2- || echo "$PGPASS_VAL")
    PGDB_VAL=$(grep '^POSTGRES_DB=' "$ENV_FILE" | cut -d= -f2- || echo "$PGDB_VAL")
fi
# Fall back to sane defaults if the .env line was present-but-empty.
PGHOST_VAL="${PGHOST_VAL:-127.0.0.1}"
PGPORT_VAL="${PGPORT_VAL:-5432}"
PGUSER_VAL="${PGUSER_VAL:-ralph}"
PGPASS_VAL="${PGPASS_VAL:-ralph}"
PGDB_VAL="${PGDB_VAL:-ralph}"

if [[ -z "${TELEGRAM_BOT_TOKEN:-}" || -z "${TELEGRAM_CHAT_ID:-}" ]]; then
    err "Telegram creds missing/empty in $ENV_FILE — refusing to run a silent watchdog"
    exit 1
fi

# send_telegram returns 0 only on confirmed HTTP 200 delivery.
send_telegram() {
    local msg="$1"
    local http_code
    http_code=$(curl -s -o /dev/null -w '%{http_code}' -X POST \
        "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/sendMessage" \
        -d chat_id="$TELEGRAM_CHAT_ID" \
        -d parse_mode="HTML" \
        --data-urlencode "text=${msg}" \
        --max-time 30 2>/dev/null) || {
        err "curl exit=$? — alert NOT delivered"
        return 1
    }
    if [[ "$http_code" != "200" ]]; then
        err "Telegram HTTP $http_code — alert NOT delivered"
        return 1
    fi
    return 0
}

# --------------------------------------------------------------------------
# 1. One query returns every stage's freshest signal in the fixed order:
#      <stage>|<iso_ts_or_empty>|<seconds_stale_or_-1>
#    Empty iso / -1 seconds => that table has no rows (skip, don't false-fire).
#    A single query means a DB failure fails ALL stages at once => loud exit 1,
#    no false per-stage alerts.
# --------------------------------------------------------------------------
read -r -d '' QUERY <<'SQL' || true
SELECT 'bench_enroll' || '|' ||
  COALESCE(to_char(max(enrolled_at), 'YYYY-MM-DD"T"HH24:MI:SS'), '') || '|' ||
  COALESCE(EXTRACT(EPOCH FROM (now() - max(enrolled_at)))::bigint::text, '-1')
FROM forward_test_bench
UNION ALL
SELECT 'exec_verify' || '|' ||
  COALESCE(to_char(max(execution_verified_at), 'YYYY-MM-DD"T"HH24:MI:SS'), '') || '|' ||
  COALESCE(EXTRACT(EPOCH FROM (now() - max(execution_verified_at)))::bigint::text, '-1')
FROM live_strategies
UNION ALL
SELECT 'edge_validate' || '|' ||
  COALESCE(to_char(max(edge_validated_at), 'YYYY-MM-DD"T"HH24:MI:SS'), '') || '|' ||
  COALESCE(EXTRACT(EPOCH FROM (now() - max(edge_validated_at)))::bigint::text, '-1')
FROM winners
UNION ALL
SELECT 'linker' || '|' ||
  COALESCE(to_char(max(reconciled_at), 'YYYY-MM-DD"T"HH24:MI:SS'), '') || '|' ||
  COALESCE(EXTRACT(EPOCH FROM (now() - max(reconciled_at)))::bigint::text, '-1')
FROM nt_executions
SQL

PSQL_ERR="$(mktemp "${TMPDIR:-/tmp}/funnel-freshness-wd-err.XXXXXX")"
ROWS_RAW=""
if ! ROWS_RAW=$(PGPASSWORD="$PGPASS_VAL" "$PSQL_BIN" -h "$PGHOST_VAL" -p "$PGPORT_VAL" -U "$PGUSER_VAL" -d "$PGDB_VAL" -qAt -c "$QUERY" 2>"$PSQL_ERR"); then
    # DB unreachable / query failed. We cannot distinguish fresh from stale, so do
    # NOT fire a false alert — but exit non-zero so the unit shows red.
    err "psql query failed: $(cat "$PSQL_ERR" 2>/dev/null)"
    rm -f "$PSQL_ERR"
    exit 1
fi
rm -f "$PSQL_ERR"

# --------------------------------------------------------------------------
# 2. Per-stage human label, threshold, and recovery hint.
# --------------------------------------------------------------------------
stage_label() {
    case "$1" in
        bench_enroll)  echo "Bench enroll (forward_test_bench.enrolled_at)" ;;
        exec_verify)   echo "Execution-verify (live_strategies.execution_verified_at)" ;;
        edge_validate) echo "Edge-validate (winners.edge_validated_at)" ;;
        linker)        echo "Fill-linkage (nt_executions.reconciled_at)" ;;
        *)             echo "$1" ;;
    esac
}
stage_threshold_hours() {
    case "$1" in
        bench_enroll)  echo "$STALE_BENCH_HOURS" ;;
        exec_verify)   echo "$STALE_EXEC_VERIFY_HOURS" ;;
        edge_validate) echo "$STALE_EDGE_HOURS" ;;
        linker)        echo "$STALE_LINKER_HOURS" ;;
        *)             echo "72" ;;
    esac
}
stage_recovery() {
    case "$1" in
        bench_enroll)  echo "ssh ralph-discovery systemctl --user start forward-test-bench-refresh" ;;
        exec_verify)   echo "ssh ralph-live sudo -n /usr/bin/systemctl start ralph-live-eval" ;;
        edge_validate) echo "ssh ralph-discovery systemctl --user start ralph-edge-validate" ;;
        linker)        echo "ssh ralph-live journalctl -u ralph-live -n 60  # ALL fill-linking stopped (60s reconciler + round-trip linker)" ;;
        *)             echo "(no recovery hint)" ;;
    esac
}

# --------------------------------------------------------------------------
# 3. Per-stage fire/clear (once per outage, keyed on max(ts) content).
# --------------------------------------------------------------------------
STALE_STAGES=0
FIRED=0
LINES_SEEN=0

while IFS= read -r line; do
    [[ -z "$line" ]] && continue
    LINES_SEEN=$((LINES_SEEN + 1))
    STAGE="${line%%|*}"
    REST="${line#*|}"            # "<iso>|<seconds>"
    MAX_TS="${REST%%|*}"
    SECONDS_STALE="${REST##*|}"

    # Validate numeric BEFORE any arithmetic. A non-numeric value means the query
    # returned an unexpected shape — treat it as watchdog-impaired (loud exit 1)
    # rather than aborting on `unbound variable` or firing a garbled alert.
    if ! [[ "$SECONDS_STALE" =~ ^-?[0-9]+$ ]]; then
        err "unexpected psql output for stage '$STAGE' (non-numeric staleness): '${line}'"
        exit 1
    fi

    if [[ -z "$MAX_TS" || "$SECONDS_STALE" == "-1" ]]; then
        log "stage $STAGE has no rows yet; nothing to compare. Skipping."
        continue
    fi

    THRESH_HOURS="$(stage_threshold_hours "$STAGE")"
    THRESH_SECONDS=$((THRESH_HOURS * 3600))
    HOURS_STALE=$((SECONDS_STALE / 3600))
    STATE_FILE="$STATE_DIR/funnel-freshness-${STAGE}-alerted-at"

    if (( SECONDS_STALE > THRESH_SECONDS )); then
        STALE_STAGES=$((STALE_STAGES + 1))
        SHOULD_FIRE=true
        if [[ -f "$STATE_FILE" ]]; then
            ALERTED_FOR=$(cat "$STATE_FILE" 2>/dev/null || echo "")
            # Same outage if the freshest ts hasn't advanced since we alerted.
            [[ "$ALERTED_FOR" == "$MAX_TS" ]] && SHOULD_FIRE=false
        fi

        if [[ "$SHOULD_FIRE" == "true" ]]; then
            LABEL="$(stage_label "$STAGE")"
            RECOVERY="$(stage_recovery "$STAGE")"
            MSG="🕳️ <b>Funnel stage stalled: ${LABEL}</b>%0A%0A"
            MSG="${MSG}This stage has not advanced in <b>${HOURS_STALE}h</b> (threshold ${THRESH_HOURS}h).%0A"
            MSG="${MSG}Last advance: ${MAX_TS} UTC%0A%0A"
            MSG="${MSG}Positive-liveness watchdog (#883): the graduation funnel has stopped%0A"
            MSG="${MSG}moving at this stage. Unlike the ignorable nightly FAILED alerts (#800),%0A"
            MSG="${MSG}this fires once and names the exact stalled stage.%0A%0A"
            MSG="${MSG}Check:%0A<code>${RECOVERY}</code>%0A%0A"
            MSG="${MSG}This alert will not repeat until this stage advances."
            if send_telegram "$MSG"; then
                FIRED=$((FIRED + 1))
                # Guard the dedup write: under `set -e` a bare `echo > file` failure
                # would abort the whole loop and skip remaining stale stages this run.
                # A failed write only means the dedup slot isn't recorded → the next
                # daily run re-fires (a duplicate alert, tolerable) — never a crash.
                if echo "$MAX_TS" > "$STATE_FILE"; then
                    log "FIRED for $STAGE: stale ${HOURS_STALE}h (max_ts $MAX_TS written to state file)"
                else
                    err "FIRED for $STAGE but state-file write failed ($STATE_FILE) — next run may duplicate this alert."
                fi
            else
                err "FIRE-FAILED for $STAGE: alert delivery failed; state file unchanged so next run retries."
            fi
        else
            log "stage $STAGE stale ${HOURS_STALE}h but already alerted for max_ts $MAX_TS. Suppressing."
        fi
    else
        # Fresh. Clear any prior alert state so the next outage fires anew.
        if [[ -f "$STATE_FILE" ]]; then
            rm -f "$STATE_FILE" || true
            log "stage $STAGE fresh (stale ${HOURS_STALE}h < ${THRESH_HOURS}h); cleared state file."
        else
            log "stage $STAGE fresh (stale ${HOURS_STALE}h < ${THRESH_HOURS}h). OK."
        fi
    fi
done <<< "$ROWS_RAW"

# The query is fixed to emit one row per stage. Zero non-empty rows (psql exited 0
# but returned nothing) is an unexpected/impaired shape — loud exit 1, no silent
# green unit, no false alert (nothing fired above because no stage was seen).
if (( LINES_SEEN == 0 )); then
    err "psql returned no stage rows (expected 4) — watchdog impaired, not firing."
    exit 1
fi

log "run complete: stages=$LINES_SEEN stale_stages=$STALE_STAGES fired=$FIRED"
exit 0
