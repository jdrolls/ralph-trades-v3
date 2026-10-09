#!/bin/bash
# winner_firm_scores Staleness Watchdog (issue #822)
#
# Fires a SINGLE Telegram alert when the active corrected firm-scoring chain has
# gone silent — i.e. winner_firm_scores_current.max(scored_at) is older than
# STALE_HOURS (default 48h). FindStrategy / /api/leaderboard/candidates read the
# same no-fallback view; when the
# nightly firm-score sweep stops producing (issue #822: the run-firm-score.sh
# wrapper `cd`-failed under set -e for ~3 weeks and nobody was paged), every
# recommendation silently rots to weeks-stale scores. This watchdog makes that
# failure LOUD. After a fresh global check, it also checks each producible firm
# independently, so a frequently refreshed firm cannot hide a stale firm (issue #2126).
#
# Mirrors scripts/backfill_silent_watchdog.sh (issue #223), which carries the
# hard-won defenses from PR #229 review:
#   - Telegram creds REQUIRED — a silent watchdog with no alert channel is not a
#     watchdog; missing creds => exit non-zero so the unit shows red.
#   - send_telegram gates on a confirmed HTTP 200 (%{http_code}); a failed
#     delivery does NOT consume the dedup slot, so the next tick retries.
#   - Dedup is keyed on the observed max(scored_at) CONTENT, not a state-file
#     mtime (immune to NTP skew / manual touch / partial recovery).
#   - State cleared when freshness returns, so the next outage fires anew.
#
# Runs on ralph-live (where the winner_firm_scores table lives), user systemd.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ENGINE_DIR="${RALPH_ENGINE_DIR:-$SCRIPT_DIR/../engine}"
ENV_FILE="${RALPH_ENV_FILE:-$ENGINE_DIR/.env}"
STATE_DIR="${RALPH_STATE_DIR:-${HOME}/.ralph-state}"
STATE_FILE="$STATE_DIR/firm-score-staleness-alerted-at"
PER_FIRM_STATE_FILE="$STATE_DIR/firm-score-per-firm-staleness-alerted"
STALE_HOURS="${RALPH_FIRM_SCORE_STALE_HOURS:-48}"
# psql binary is overridable so the stub-harness can inject a fake on PATH.
PSQL_BIN="${RALPH_PSQL_BIN:-psql}"

EXIT_CODE=0

# Ensure state dir exists; if we can't write state we'd false-fire forever.
mkdir -p "$STATE_DIR" || EXIT_CODE=$?
if [[ "$EXIT_CODE" -ne 0 ]]; then
    echo "FATAL: cannot create state dir $STATE_DIR (exit=$EXIT_CODE)" >&2
    exit "$EXIT_CODE"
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
    echo "FATAL: Telegram creds missing/empty in $ENV_FILE — refusing to run a silent watchdog" >&2
    exit 1
fi

# send_telegram returns 0 only on confirmed delivery.
send_telegram() {
    local msg="$1" notify_status=0
    # gotcha #81: under `set -e` a bare `cmd; rc=$?` never reaches the capture —
    # the shell aborts first. Bind the capture to the command with `||`.
    TELEGRAM_BOT_TOKEN="$TELEGRAM_BOT_TOKEN" TELEGRAM_CHAT_ID="$TELEGRAM_CHAT_ID" \
        "$SCRIPT_DIR/notify.sh" --type firm_score_stale --subject winner_firm_scores \
        --severity CRITICAL --source scripts/firm_score_staleness_watchdog.sh \
        --message "$msg" --parse-mode HTML --timeout 30 || notify_status=$?
    if [[ "$notify_status" -ne 0 ]]; then
        echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') firm-score-watchdog ERROR: curl exit=$notify_status — alert NOT delivered" >&2
        return 1
    fi
    return 0
}

# --------------------------------------------------------------------------
# 1. Query the freshest active corrected signal.
#    Output: "<iso_scored_at>|<seconds_stale>|<epoch_state>".
#    Empty scores with a prepared/active epoch are an outage, not startup noise.
# --------------------------------------------------------------------------
QUERY="SELECT COALESCE(to_char(max(scored_at), 'YYYY-MM-DD\"T\"HH24:MI:SS'), '') || '|' || COALESCE(EXTRACT(EPOCH FROM (now() - max(scored_at)))::bigint::text, '-1') || '|' || COALESCE((SELECT state FROM economic_model_epoch_current_state WHERE state IN ('prepared','activated') ORDER BY event_at DESC, id DESC LIMIT 1), '') FROM winner_firm_scores_current;"

# Capture stdout and stderr SEPARATELY. A `2>&1` capture would fold a psql
# NOTICE/WARNING (server-side notice, connection teardown, async message) into
# the data — and if that stderr text contains a '|', `${ROW##*|}` below yields a
# non-numeric SECONDS_STALE, which under `set -u` aborts the arithmetic with an
# "unbound variable" error (NO alert fires during a real outage) or pollutes the
# content-keyed dedup slot. Keep stderr out of the data; log it only on failure.
PSQL_ERR="$(mktemp "${TMPDIR:-/tmp}/firm-score-wd-err.XXXXXX")"
ROW_RAW=""
if ! ROW_RAW=$(PGPASSWORD="$PGPASS_VAL" "$PSQL_BIN" -h "$PGHOST_VAL" -p "$PGPORT_VAL" -U "$PGUSER_VAL" -d "$PGDB_VAL" -qAt -c "$QUERY" 2>"$PSQL_ERR"); then
    # DB unreachable / query failed. We cannot distinguish "fresh" from "stale",
    # so do NOT fire a false alert — but exit non-zero so the unit shows red and
    # the operator notices the watchdog itself is impaired.
    echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') firm-score-watchdog ERROR: psql query failed: $(cat "$PSQL_ERR" 2>/dev/null)" >&2
    rm -f "$PSQL_ERR"
    exit 1
fi
rm -f "$PSQL_ERR"

# Parse the last stdout line (tail, NOT grep|tail — a `grep -v` on all-blank
# stdout returns 1 and, under pipefail, would abort this assignment BEFORE the
# numeric-validation branch below fires its descriptive "impaired" log, turning a
# would-be loud exit into a silent red unit). tail always exits 0; `$(...)` has
# already stripped trailing newlines, so ROW_RAW carries no trailing blank line.
# An empty ROW_RAW -> ROW="" -> the numeric check below loud-exits with a log.
ROW=$(printf '%s\n' "$ROW_RAW" | tail -n1)
IFS='|' read -r MAX_SCORED_AT SECONDS_STALE EPOCH_STATE <<< "$ROW"

# Validate numeric BEFORE any arithmetic. A non-numeric value means the query
# returned something unexpected — treat it as watchdog-impaired (loud exit 1,
# unit red) rather than aborting on `unbound variable` or firing a garbled alert.
if ! [[ "$SECONDS_STALE" =~ ^-?[0-9]+$ ]]; then
    echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') firm-score-watchdog ERROR: unexpected psql output (non-numeric staleness): '${ROW}'" >&2
    exit 1
fi

if [[ -z "$MAX_SCORED_AT" || "$SECONDS_STALE" == "-1" ]]; then
    if [[ "$EPOCH_STATE" == "prepared" || "$EPOCH_STATE" == "activated" ]]; then
        EMPTY_KEY="empty-current-view:${EPOCH_STATE}"
        ALERTED_FOR=$(cat "$STATE_FILE" 2>/dev/null || echo "")
        if [[ "$ALERTED_FOR" != "$EMPTY_KEY" ]]; then
            MSG="🚨 <b>Firm-scoring current view is empty</b>%0A%0A"
            MSG="${MSG}Economic epoch state: ${EPOCH_STATE}%0A"
            MSG="${MSG}The corrected worker/current publication chain is unavailable.%0A"
            if send_telegram "$MSG"; then
                echo "$EMPTY_KEY" > "$STATE_FILE"
                echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') firm-score-watchdog FIRED: empty current view with epoch ${EPOCH_STATE}"
            else
                echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') firm-score-watchdog FIRE-FAILED: empty-current-view alert delivery failed" >&2
            fi
        else
            echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') firm-score-watchdog: empty current view already alerted for epoch ${EPOCH_STATE}. Suppressing."
        fi
        exit 0
    fi
    # No prepared/active epoch means the corrected publication has not started.
    echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') firm-score-watchdog: current view has no rows and no prepared/active epoch; skipping."
    exit 0
fi

STALE_SECONDS_THRESHOLD=$((STALE_HOURS * 3600))
HOURS_STALE=$((SECONDS_STALE / 3600))

# --------------------------------------------------------------------------
# 2. State-aware fire/clear (once per outage, keyed on max(scored_at) content).
# --------------------------------------------------------------------------
if (( SECONDS_STALE > STALE_SECONDS_THRESHOLD )); then
    SHOULD_FIRE=true
    if [[ -f "$STATE_FILE" ]]; then
        ALERTED_FOR=$(cat "$STATE_FILE" 2>/dev/null || echo "")
        # Same outage if the freshest scored_at hasn't advanced since we alerted.
        if [[ "$ALERTED_FOR" == "$MAX_SCORED_AT" ]]; then
            SHOULD_FIRE=false
        fi
    fi

    if [[ "$SHOULD_FIRE" == "true" ]]; then
        MSG="🚨 <b>Firm-scoring chain silent ${HOURS_STALE}h</b>%0A%0A"
        MSG="${MSG}winner_firm_scores newest scored_at: ${MAX_SCORED_AT} UTC%0A"
        MSG="${MSG}Threshold: ${STALE_HOURS}h%0A%0A"
        MSG="${MSG}FindStrategy / leaderboard candidates read this table — every%0A"
        MSG="${MSG}recommendation is now this stale (issue #822).%0A%0A"
        MSG="${MSG}Likely cause: ralph-firm-score.service failing on ralph-discovery%0A"
        MSG="${MSG}(check the nightly sweep), or its input feeds stale.%0A%0A"
        MSG="${MSG}Recovery:%0A"
        MSG="${MSG}<code>ssh ralph-discovery journalctl --user -u ralph-firm-score -n 40</code>%0A"
        MSG="${MSG}<code>ssh ralph-discovery systemctl --user start ralph-firm-score</code>%0A%0A"
        MSG="${MSG}This alert will not repeat until scored_at advances."
        if send_telegram "$MSG"; then
            echo "$MAX_SCORED_AT" > "$STATE_FILE"
            echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') firm-score-watchdog FIRED: stale ${HOURS_STALE}h (scored_at $MAX_SCORED_AT written to state file)"
        else
            echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') firm-score-watchdog FIRE-FAILED: alert delivery failed; state file unchanged so next run will retry." >&2
        fi
    else
        echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') firm-score-watchdog: stale ${HOURS_STALE}h but already alerted for scored_at $MAX_SCORED_AT (state file matches). Suppressing."
    fi
    # The global alert already covers this outage; do not run or page the per-firm tier.
    exit 0
else
    # Fresh. Clear any prior alert state so the next outage fires anew.
    if [[ -f "$STATE_FILE" ]]; then
        rm -f "$STATE_FILE" || true
        echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') firm-score-watchdog: fresh (stale ${HOURS_STALE}h < ${STALE_HOURS}h); cleared state file."
    else
        echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') firm-score-watchdog: fresh (stale ${HOURS_STALE}h < ${STALE_HOURS}h). OK."
    fi
fi

# --------------------------------------------------------------------------
# 3. Per-firm freshness. This runs only after the global chain is fresh: when
#    that chain is stale its alert already covers the outage, so do not page
#    twice. Firms with no successful row are intentionally absent from this
#    query; they are unsupported/error-only, not producible work.
#    Output per row: "<firm>|<iso_scored_at>|<seconds_stale>", sorted by firm.
# --------------------------------------------------------------------------
PER_FIRM_QUERY="SELECT firm::text || '|' || to_char(max(scored_at), 'YYYY-MM-DD\"T\"HH24:MI:SS') || '|' || EXTRACT(EPOCH FROM (now() - max(scored_at)))::bigint::text FROM winner_firm_scores_current WHERE error_message IS NULL GROUP BY firm ORDER BY firm;"
PER_FIRM_PSQL_ERR="$(mktemp "${TMPDIR:-/tmp}/firm-score-per-firm-wd-err.XXXXXX")"
PER_FIRM_RAW=""
if ! PER_FIRM_RAW=$(PGPASSWORD="$PGPASS_VAL" "$PSQL_BIN" -h "$PGHOST_VAL" -p "$PGPORT_VAL" -U "$PGUSER_VAL" -d "$PGDB_VAL" -qAt -c "$PER_FIRM_QUERY" 2>"$PER_FIRM_PSQL_ERR"); then
    echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') firm-score-watchdog ERROR: per-firm psql query failed: $(cat "$PER_FIRM_PSQL_ERR" 2>/dev/null)" >&2
    rm -f "$PER_FIRM_PSQL_ERR"
    exit 1
fi
rm -f "$PER_FIRM_PSQL_ERR"

STALE_FIRM_ROWS=()
if [[ -n "$PER_FIRM_RAW" ]]; then
    while IFS= read -r PER_FIRM_ROW || [[ -n "$PER_FIRM_ROW" ]]; do
        IFS='|' read -r FIRM FIRM_MAX_SCORED_AT FIRM_SECONDS_STALE FIRM_EXTRA <<< "$PER_FIRM_ROW"
        if [[ -z "$FIRM" || -z "$FIRM_MAX_SCORED_AT" || -n "$FIRM_EXTRA" || \
              "$PER_FIRM_ROW" != "${FIRM}|${FIRM_MAX_SCORED_AT}|${FIRM_SECONDS_STALE}" || \
              ! "$FIRM_MAX_SCORED_AT" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}$ || \
              ! "$FIRM_SECONDS_STALE" =~ ^-?[0-9]+$ ]]; then
            echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') firm-score-watchdog ERROR: unexpected per-firm psql output: '${PER_FIRM_ROW}'" >&2
            exit 1
        fi

        if (( FIRM_SECONDS_STALE > STALE_SECONDS_THRESHOLD )); then
            FIRM_HOURS_STALE=$((FIRM_SECONDS_STALE / 3600))
            STALE_FIRM_ROWS+=("${FIRM}|${FIRM_MAX_SCORED_AT}|${FIRM_HOURS_STALE}")
        fi
    done <<< "$PER_FIRM_RAW"
fi

if (( ${#STALE_FIRM_ROWS[@]} == 0 )); then
    if [[ -f "$PER_FIRM_STATE_FILE" ]]; then
        rm -f "$PER_FIRM_STATE_FILE" || true
        echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') firm-score-watchdog: all producible firms fresh; cleared per-firm state file."
    else
        echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') firm-score-watchdog: all producible firms fresh. OK."
    fi
    exit 0
fi

# PER_FIRM_QUERY orders by firm, so this content key is deterministically sorted.
PER_FIRM_ALERT_KEY=""
for STALE_FIRM_ROW in "${STALE_FIRM_ROWS[@]}"; do
    IFS='|' read -r FIRM FIRM_MAX_SCORED_AT FIRM_HOURS_STALE <<< "$STALE_FIRM_ROW"
    PER_FIRM_ALERT_KEY+="${FIRM}@${FIRM_MAX_SCORED_AT}"$'\n'
done
PER_FIRM_ALERT_KEY="${PER_FIRM_ALERT_KEY%$'\n'}"
ALERTED_PER_FIRM_FOR=$(cat "$PER_FIRM_STATE_FILE" 2>/dev/null || echo "")

if [[ "$ALERTED_PER_FIRM_FOR" == "$PER_FIRM_ALERT_KEY" ]]; then
    echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') firm-score-watchdog: per-firm staleness already alerted for ${PER_FIRM_ALERT_KEY}. Suppressing."
    exit 0
fi

MSG="🚨 <b>Firm-scoring per-firm staleness</b>%0A%0A"
for STALE_FIRM_ROW in "${STALE_FIRM_ROWS[@]}"; do
    IFS='|' read -r FIRM FIRM_MAX_SCORED_AT FIRM_HOURS_STALE <<< "$STALE_FIRM_ROW"
    MSG="${MSG}${FIRM}: newest successful scored_at ${FIRM_MAX_SCORED_AT} UTC (${FIRM_HOURS_STALE}h stale)%0A"
done
MSG="${MSG}%0ALikely cause (issue #2126): this firm is missing from the nightly%0A"
MSG="${MSG}sweep's firm set, or its dedicated pass is failing.%0A%0A"
MSG="${MSG}Recovery:%0A"
MSG="${MSG}<code>ssh ralph-discovery journalctl --user -u ralph-firm-score -n 40</code>%0A"
MSG="${MSG}<code>ssh ralph-discovery systemctl --user start ralph-firm-score</code>%0A%0A"
MSG="${MSG}This alert will not repeat until a stale firm's scored_at advances."
if send_telegram "$MSG"; then
    printf '%s\n' "$PER_FIRM_ALERT_KEY" > "$PER_FIRM_STATE_FILE"
    echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') firm-score-watchdog FIRED: per-firm staleness (${PER_FIRM_ALERT_KEY}) written to state file"
else
    echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') firm-score-watchdog FIRE-FAILED: per-firm alert delivery failed; state file unchanged so next run will retry." >&2
fi

exit 0
