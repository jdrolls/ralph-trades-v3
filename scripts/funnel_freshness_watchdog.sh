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

# #986 evidence-throughput guard.  A rate must have at least this many events in
# the preceding seven-day window before it is compared.  This intentionally
# avoids treating a 0/1 quiet-week fluctuation as a collapse.  The current rate
# fires when it is strictly below previous_7d * ratio (default: a >=50% fall).
RATE_COLLAPSE_RATIO="${RALPH_FUNNEL_RATE_COLLAPSE_RATIO:-0.50}"
RATE_MIN_BASELINE="${RALPH_FUNNEL_RATE_MIN_BASELINE:-2}"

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

# send_telegram returns 0 only when notify.sh confirms delivery.
send_telegram() {
    local msg="$1"
    local type="funnel_stage_stalled"

    if [[ "$msg" == *"Funnel evidence-rate collapse:"* ]]; then
        type="funnel_evidence_rate_collapse"
    fi

    if ! TELEGRAM_BOT_TOKEN="$TELEGRAM_BOT_TOKEN" TELEGRAM_CHAT_ID="$TELEGRAM_CHAT_ID" \
        "$SCRIPT_DIR/notify.sh" --type "$type" --subject "-" --severity CRITICAL \
        --source "scripts/funnel_freshness_watchdog.sh" --message "$msg" \
        --parse-mode HTML --timeout 30; then
        err "Telegram alert NOT delivered"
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
# 1b. Evidence-throughput snapshot (current 7d vs preceding 7d).
#
# A "matched trade" is one CLOSED live_position that has at least one linked
# non-pre-session NT execution. The position (not fill) count avoids counting
# entry+exit legs twice. `matched_trades_fleet` is deliberately fleet-wide:
# every non-test live_strategies row, regardless of bench status or enablement.
# The per-seat and on-pace rates use the separate, exact promotion cohort:
# enabled role=bench rows with execution_status='verifying' (never pending).
# execution_verified_at is the only available verdict timestamp (there is no
# verdict-history table), so it is a transition proxy, not an immutable event
# log.
# --------------------------------------------------------------------------
read -r -d '' RATE_QUERY <<'SQL' || true
WITH bounds AS (
  SELECT now() AS now_ts, now() - interval '7 days' AS current_start,
         now() - interval '14 days' AS previous_start
), verifying_seats AS (
  SELECT ls.id,
         GREATEST(
           COALESCE(ls.execution_evidence_reset_at, '-infinity'::timestamp),
           COALESCE((SELECT max(ftb.enrolled_at) FROM forward_test_bench ftb
                     WHERE ftb.winner_id = ls.winner_id AND ftb.sim_account_id = ls.sim_account_id), '-infinity'::timestamp),
           COALESCE(ls.created_at, now())
         ) AS evidence_start
  FROM live_strategies ls
  WHERE ls.role = 'bench' AND ls.is_enabled = TRUE
    AND ls.execution_status = 'verifying'
), fleet_matched AS (
  SELECT DISTINCT lp.id, lp.closed_at
  FROM live_positions lp
  JOIN live_strategies ls ON ls.id = lp.live_strategy_id
  CROSS JOIN bounds b
  WHERE lp.closed_at IS NOT NULL
    AND lp.closed_at >= b.previous_start
    AND COALESCE(ls.role, '') <> 'test'
    AND EXISTS (
      SELECT 1 FROM nt_executions ne
      WHERE ne.matched_position_id = lp.id
        AND COALESCE(ne.classification, '') <> 'pre_session_test'
    )
), verifying_matched AS (
  SELECT DISTINCT lp.live_strategy_id, lp.id, lp.closed_at
  FROM live_positions lp
  JOIN verifying_seats s ON s.id = lp.live_strategy_id
  CROSS JOIN bounds b
  WHERE lp.closed_at IS NOT NULL
    AND lp.closed_at >= b.previous_start
    AND lp.closed_at >= s.evidence_start
    AND EXISTS (
      SELECT 1 FROM nt_executions ne
      WHERE ne.matched_position_id = lp.id
        AND COALESCE(ne.classification, '') <> 'pre_session_test'
    )
), fleet_totals AS (
  SELECT
    (SELECT count(*) FROM live_strategies ls
      WHERE COALESCE(ls.role, '') <> 'test')::bigint AS strategy_count,
    count(*) FILTER (WHERE fm.closed_at >= b.current_start)::bigint AS matched_current,
    count(*) FILTER (WHERE fm.closed_at >= b.previous_start AND fm.closed_at < b.current_start)::bigint AS matched_previous
  FROM bounds b LEFT JOIN fleet_matched fm ON TRUE
), verifying_totals AS (
  SELECT
    (SELECT count(*) FROM verifying_seats)::bigint AS seat_count,
    count(*) FILTER (WHERE m.closed_at >= b.current_start)::bigint AS matched_current,
    count(*) FILTER (WHERE m.closed_at >= b.previous_start AND m.closed_at < b.current_start)::bigint AS matched_previous,
    count(DISTINCT m.live_strategy_id) FILTER (
      WHERE m.closed_at >= b.current_start
    )::bigint AS seats_with_current_matches
  FROM bounds b LEFT JOIN verifying_matched m ON TRUE
), pace AS (
  SELECT count(*)::bigint AS current_count
  FROM (
    SELECT s.id
    FROM verifying_seats s CROSS JOIN bounds b
    LEFT JOIN live_positions lp ON lp.live_strategy_id = s.id
      AND lp.closed_at IS NOT NULL AND lp.closed_at >= s.evidence_start
      AND EXISTS (SELECT 1 FROM nt_executions ne WHERE ne.matched_position_id = lp.id
                  AND COALESCE(ne.classification, '') <> 'pre_session_test')
    GROUP BY s.id, s.evidence_start, b.now_ts
    HAVING COALESCE(sum(CASE WHEN lp.closed_at >= b.current_start THEN 1 ELSE 0 END), 0)::numeric
             * GREATEST(0, EXTRACT(EPOCH FROM ((s.evidence_start + interval '90 days') - b.now_ts)) / 86400.0) / 7.0
           + COALESCE(sum(CASE WHEN lp.closed_at >= s.evidence_start THEN 1 ELSE 0 END), 0) >= 10
       AND b.now_ts < s.evidence_start + interval '90 days'
  ) on_pace
), previous_pace AS (
  SELECT count(*)::bigint AS previous_count
  FROM (
    SELECT s.id
    FROM verifying_seats s CROSS JOIN bounds b
    LEFT JOIN live_positions lp ON lp.live_strategy_id = s.id
      AND lp.closed_at IS NOT NULL AND lp.closed_at >= s.evidence_start
      AND EXISTS (SELECT 1 FROM nt_executions ne WHERE ne.matched_position_id = lp.id
                  AND COALESCE(ne.classification, '') <> 'pre_session_test')
    GROUP BY s.id, s.evidence_start, b.current_start
    HAVING COALESCE(sum(CASE WHEN lp.closed_at >= b.previous_start AND lp.closed_at < b.current_start THEN 1 ELSE 0 END), 0)::numeric
             * GREATEST(0, EXTRACT(EPOCH FROM ((s.evidence_start + interval '90 days') - b.current_start)) / 86400.0) / 7.0
           + COALESCE(sum(CASE WHEN lp.closed_at >= s.evidence_start AND lp.closed_at < b.current_start THEN 1 ELSE 0 END), 0) >= 10
       AND b.current_start < s.evidence_start + interval '90 days'
  ) on_pace
), verdicts AS (
  SELECT count(*) FILTER (WHERE ls.execution_verified_at >= b.current_start)::bigint AS current_count,
         count(*) FILTER (WHERE ls.execution_verified_at >= b.previous_start
                            AND ls.execution_verified_at < b.current_start)::bigint AS previous_count,
         count(*)::bigint AS strategy_count
  FROM live_strategies ls CROSS JOIN bounds b
  WHERE COALESCE(ls.role, '') <> 'test'
)
SELECT 'rate|matched_trades_fleet|' || t.matched_current || '|' || t.matched_previous || '|' || t.strategy_count
FROM fleet_totals t
UNION ALL
SELECT 'rate|matched_trades_per_enabled_verifying_seat_milli|' ||
       CASE WHEN t.seat_count = 0 THEN 0 ELSE (t.matched_current * 1000 / t.seat_count) END || '|' ||
       CASE WHEN t.seat_count = 0 THEN 0 ELSE (t.matched_previous * 1000 / t.seat_count) END || '|' || t.seat_count
FROM verifying_totals t
UNION ALL
SELECT 'rate|seats_on_pace|' || p.current_count || '|' || pp.previous_count || '|' || t.seat_count
FROM pace p CROSS JOIN previous_pace pp CROSS JOIN verifying_totals t
UNION ALL
SELECT 'rate|execution_verdicts|' || v.current_count || '|' || v.previous_count || '|' || v.strategy_count
FROM verdicts v
SQL

RATE_ERR="$(mktemp "${TMPDIR:-/tmp}/funnel-freshness-rate-err.XXXXXX")"
RATE_ROWS_RAW=""
if ! RATE_ROWS_RAW=$(PGPASSWORD="$PGPASS_VAL" "$PSQL_BIN" -h "$PGHOST_VAL" -p "$PGPORT_VAL" -U "$PGUSER_VAL" -d "$PGDB_VAL" -qAt -c "$RATE_QUERY" 2>"$RATE_ERR"); then
    err "psql evidence-rate query failed: $(cat "$RATE_ERR" 2>/dev/null)"
    rm -f "$RATE_ERR"
    exit 1
fi
rm -f "$RATE_ERR"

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

rate_label() {
    case "$1" in
        matched_trades_fleet) echo "matched trades/week (fleet)" ;;
        matched_trades_per_enabled_verifying_seat_milli) echo "matched trades/week per enabled verifying seat" ;;
        seats_on_pace) echo "enabled verifying seats on pace for 10 matched trades / 90d" ;;
        execution_verdicts) echo "execution verdicts/week (current execution_verified_at transitions)" ;;
        *) echo "$1" ;;
    esac
}

rate_scope_label() {
    case "$1" in
        matched_trades_fleet) echo "non-test live strategies" ;;
        execution_verdicts) echo "non-test live strategies" ;;
        *) echo "enabled verifying bench seats" ;;
    esac
}

# --------------------------------------------------------------------------
# 2b. Rate-collapse fire/clear.  Rate state is intentionally an *active
# collapse latch*, rather than a timestamp key: both seven-day windows move on
# every daily run, so content-keying here would re-alert for the same outage.
# A recovered metric clears the latch; a later collapse then fires once anew.
# --------------------------------------------------------------------------
RATE_LINES_SEEN=0
RATE_FIRED=0
while IFS= read -r line; do
    [[ -z "$line" ]] && continue
    RATE_LINES_SEEN=$((RATE_LINES_SEEN + 1))
    IFS='|' read -r KIND RATE_NAME RATE_CURRENT RATE_PREVIOUS RATE_SEATS EXTRA <<< "$line"
    if [[ "$KIND" != "rate" || -n "${EXTRA:-}" || ! "$RATE_CURRENT" =~ ^[0-9]+$ || ! "$RATE_PREVIOUS" =~ ^[0-9]+$ || ! "$RATE_SEATS" =~ ^[0-9]+$ ]]; then
        err "unexpected psql evidence-rate output: '${line}'"
        exit 1
    fi
    if ! [[ "$RATE_MIN_BASELINE" =~ ^[0-9]+$ ]] || ! awk -v r="$RATE_COLLAPSE_RATIO" 'BEGIN { exit !(r > 0 && r < 1) }'; then
        err "invalid rate thresholds: RALPH_FUNNEL_RATE_MIN_BASELINE='$RATE_MIN_BASELINE' RALPH_FUNNEL_RATE_COLLAPSE_RATIO='$RATE_COLLAPSE_RATIO'"
        exit 1
    fi
    RATE_SCOPE="$(rate_scope_label "$RATE_NAME")"

    # No baseline means no inference: report the metric, but do not alert.
    if (( RATE_PREVIOUS < RATE_MIN_BASELINE )); then
        log "rate $RATE_NAME current_7d=$RATE_CURRENT previous_7d=$RATE_PREVIOUS ${RATE_SCOPE}=$RATE_SEATS; baseline insufficient (min $RATE_MIN_BASELINE), skipping collapse alert."
        continue
    fi

    if awk -v c="$RATE_CURRENT" -v p="$RATE_PREVIOUS" -v r="$RATE_COLLAPSE_RATIO" 'BEGIN { exit !(c < p * r) }'; then
        RATE_STATE_FILE="$STATE_DIR/funnel-evidence-rate-${RATE_NAME}-collapse-active"
        if [[ -f "$RATE_STATE_FILE" ]]; then
            log "rate $RATE_NAME collapsed (current_7d=$RATE_CURRENT previous_7d=$RATE_PREVIOUS) but already alerted. Suppressing."
            continue
        fi
        LABEL="$(rate_label "$RATE_NAME")"
        MSG="📉 <b>Funnel evidence-rate collapse: ${LABEL}</b>%0A%0A"
        MSG="${MSG}Current 7d: <b>${RATE_CURRENT}</b>; previous 7d: <b>${RATE_PREVIOUS}</b>; ${RATE_SCOPE}: ${RATE_SEATS}.%0A"
        MSG="${MSG}Current rate is below ${RATE_COLLAPSE_RATIO}× the prior week (minimum baseline ${RATE_MIN_BASELINE}).%0A%0A"
        MSG="${MSG}This is a synthetic throughput alert (#986), independent of MAX-timestamp freshness.%0A"
        MSG="${MSG}It fires once per collapse and clears after recovery. Excludes pre-session test executions."
        if send_telegram "$MSG"; then
            RATE_FIRED=$((RATE_FIRED + 1))
            if echo "current_7d=$RATE_CURRENT previous_7d=$RATE_PREVIOUS" > "$RATE_STATE_FILE"; then
                log "RATE-FIRED for $RATE_NAME: current_7d=$RATE_CURRENT previous_7d=$RATE_PREVIOUS"
            else
                err "RATE-FIRED for $RATE_NAME but state-file write failed ($RATE_STATE_FILE) — next run may duplicate this alert."
            fi
        else
            err "RATE-FIRE-FAILED for $RATE_NAME: alert delivery failed; state file unchanged so next run retries."
        fi
    else
        RATE_STATE_FILE="$STATE_DIR/funnel-evidence-rate-${RATE_NAME}-collapse-active"
        if [[ -f "$RATE_STATE_FILE" ]]; then
            rm -f "$RATE_STATE_FILE" || true
            log "rate $RATE_NAME recovered (current_7d=$RATE_CURRENT previous_7d=$RATE_PREVIOUS); cleared collapse state."
        else
            log "rate $RATE_NAME current_7d=$RATE_CURRENT previous_7d=$RATE_PREVIOUS ${RATE_SCOPE}=$RATE_SEATS. OK."
        fi
    fi
done <<< "$RATE_ROWS_RAW"

if (( RATE_LINES_SEEN != 4 )); then
    err "psql returned $RATE_LINES_SEEN evidence-rate rows (expected 4) — watchdog impaired."
    exit 1
fi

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

log "run complete: stages=$LINES_SEEN stale_stages=$STALE_STAGES fired=$FIRED rate_rows=$RATE_LINES_SEEN rate_fired=$RATE_FIRED"
exit 0
