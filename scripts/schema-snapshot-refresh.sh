#!/usr/bin/env bash
# =============================================================================
# schema-snapshot-refresh.sh
#
# Wrapper for scripts/schema-snapshot-refresh.ts. Closes issue #263
# (FU-2026-05-22-SCHEMA-SNAPSHOT-CRON). Fires every Sunday 04:00 UTC.
#
# Hardening:
#   - gotcha #81 EXIT_CODE pattern (`set -e` + `cmd; EXIT_CODE=$?` is silently
#     broken; use `EXIT_CODE=0; cmd || EXIT_CODE=$?` so non-zero exits are
#     captured instead of aborting before the FAILED Telegram fires).
#   - STARTING Telegram heartbeat on every run (silence is diagnostic — the
#     entire F3 cron Telegram path was silent for a week before
#     feedback_curl_silent_telegram_failure.md documented the pattern).
#   - HTTP-status-aware Telegram POSTs per feedback_curl_silent_telegram_failure.md
#     (NEVER `curl -s ... && echo OK` — curl exits 0 on 401/404/429/5xx).
#
# Exit codes inherited from the TS script:
#   0 — no drift (silent success)
#   1 — drift detected, Telegram alert sent inline by TS
#   2 — snapshot file missing/corrupt
#   3 — psql dump failed (ssh, auth, network)
#   4 — drift + Telegram POST failed (compound)
#   5 — uncaught exception
# A non-zero check_migrations_applied.sh exit also surfaces through this wrapper.
# =============================================================================
set -euo pipefail

EXIT_CODE=0
TELEGRAM_BOT_TOKEN="${TELEGRAM_BOT_TOKEN:-}"
TELEGRAM_CHAT_ID="${TELEGRAM_CHAT_ID:-}"
BUN_BIN="${BUN_BIN:-$HOME/.bun/bin/bun}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

# ---------------------------------------------------------------------------
# send_tg — HTTP-status-aware Telegram POST.
#
# Critical pattern from feedback_curl_silent_telegram_failure.md (2026-05-15):
# `curl -s ... && echo OK` returns curl exit 0 on HTTP 401/404/429/5xx because
# the HTTP transaction completed. We must capture `%{http_code}` and branch.
#
# Returns 0 on 2xx, prints diagnostic + returns 1 on non-2xx (but does NOT
# abort the wrapper — Telegram failure is observable but not fatal to the
# main work the wrapper guards).
# ---------------------------------------------------------------------------
send_tg() {
    local text="$1"
    if [ -z "${TELEGRAM_BOT_TOKEN}" ] || [ -z "${TELEGRAM_CHAT_ID}" ]; then
        echo "WARN: TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID empty — skipping Telegram POST" >&2
        return 1
    fi

    local type="schema_snapshot_refresh_failed"
    if [[ "$text" == "🗂️  schema-snapshot-refresh STARTING"* ]]; then
        type="schema_snapshot_refresh_starting"
    elif [[ "$text" == "🚨 schema-snapshot-refresh UNKNOWN-EXIT"* ]]; then
        type="schema_snapshot_refresh_unknown_exit"
    elif [[ "$text" == "🚨 check_migrations_applied FAILED"* ]]; then
        # Distinct type: #1311's repeat-alert killer dedups on (alert_type, subject,
        # severity) — folding this into schema_snapshot_refresh_failed would group two
        # semantically distinct failure modes once #1311 arms. Mirrors the dedicated
        # schema_snapshot_drift type in schema-snapshot-refresh.ts.
        type="schema_snapshot_migrations_check_failed"
    elif [[ "$text" == "⚠️ prod carries objects declared nowhere on main"* ]]; then
        type="schema_snapshot_undeclared_objects"
    fi

    local severity
    case "$type" in
        schema_snapshot_refresh_starting) severity="INFO" ;;
        schema_snapshot_undeclared_objects) severity="WARNING" ;;
        *) severity="CRITICAL" ;;
    esac

    if TELEGRAM_BOT_TOKEN="$TELEGRAM_BOT_TOKEN" TELEGRAM_CHAT_ID="$TELEGRAM_CHAT_ID" \
        "$SCRIPT_DIR/notify.sh" --type "$type" --subject "-" --severity \
        "$severity" \
        --source "scripts/schema-snapshot-refresh.sh" --message "$text" \
        --parse-mode none --timeout 15; then
        return 0
    fi

    echo "ERROR: Telegram POST not delivered" >&2
    return 1
}

# #1303 — the column-drift detector is blind to a migration that was committed but never
# applied. Composite exit: a migrations failure must not be masked by a clean drift run.
finish() {
    local code="$1"
    if [ "${code}" -eq 0 ] && [ "${MIG_EXIT}" -ne 0 ]; then
        exit "${MIG_EXIT}"
    fi
    exit "${code}"
}
MIG_EXIT=0
MIGRATIONS_OUTPUT="$(mktemp)" || exit 2
trap 'rm -f "$MIGRATIONS_OUTPUT"' EXIT

# STARTING heartbeat (silence is diagnostic).
if ! send_tg "🗂️  schema-snapshot-refresh STARTING ($(date -u +%Y-%m-%dT%H:%M:%SZ))"; then
    echo "WARN: STARTING heartbeat send_tg returned non-zero — continuing run anyway" >&2
fi

# #1303 — a migration can be committed and never applied. The snapshot differ only
# sees that as a missing FUNCTION| line if the fixture was refreshed AFTER the
# migration landed; this check asserts it directly against the migration corpus.
# Gotcha #81 capture pattern applies here too. Capture to a file rather than a
# pipeline so the checker's status remains authoritative under pipefail, then
# replay it unchanged for journal visibility.
MIG_EXIT=0
bash "${MIGRATIONS_CHECK:-${PROJECT_ROOT}/scripts/check_migrations_applied.sh}" \
    >"$MIGRATIONS_OUTPUT" 2>&1 || MIG_EXIT=$?
cat "$MIGRATIONS_OUTPUT"
if [ "${MIG_EXIT}" -ne 0 ]; then
    send_tg "🚨 check_migrations_applied FAILED (exit=${MIG_EXIT}) — a migration-declared SQL function is missing from prod, or a deferred-migration precondition expired. See issue #1303. journalctl --user -u ralph-schema-snapshot-refresh -n 200" \
        || echo "WARN: migrations-check Telegram POST also failed — check journal manually" >&2
fi

# A skipped warning-tier audit has no summary line and must not change wrapper
# behavior. The final summary is used because the checker may emit diagnostics.
if audit_summary="$(grep -E 'UNDECLARED-AUDIT: [0-9]+ undeclared, [0-9]+ acknowledged, [0-9]+ stale' "$MIGRATIONS_OUTPUT" | tail -n 1)"; then
    if [[ "$audit_summary" =~ UNDECLARED-AUDIT:\ ([0-9]+)\ undeclared,\ ([0-9]+)\ acknowledged,\ ([0-9]+)\ stale ]]; then
        AUDIT_UNDECLARED="${BASH_REMATCH[1]}"
        AUDIT_STALE="${BASH_REMATCH[3]}"
        if (( AUDIT_UNDECLARED > 0 || AUDIT_STALE > 0 )); then
            audit_objects="$(grep -E '⚠ UNDECLARED ON MAIN:|⚠ STALE ALLOWLIST ROW:' "$MIGRATIONS_OUTPUT" | head -n 20 | cut -c1-300 || true)"
            send_tg "⚠️ prod carries objects declared nowhere on main — ${audit_summary}
${audit_objects}" \
                || echo "WARN: undeclared-object Telegram POST also failed — check journal manually" >&2
        fi
    fi
fi

# Gotcha #81: capture exit code via `|| EXIT_CODE=$?` (the `cmd; EXIT_CODE=$?`
# pattern aborts under `set -e` BEFORE the capture line and leaves EXIT_CODE=0).
"${BUN_BIN}" "${PROJECT_ROOT}/scripts/schema-snapshot-refresh.ts" \
    || EXIT_CODE=$?

case "${EXIT_CODE}" in
    0)
        # Silent success — no Telegram needed (STARTING already fired so silence
        # downstream is the success signal).
        finish 0
        ;;
    1)
        # Drift detected — TS script sent the Telegram alert inline. We still
        # exit non-zero so systemd marks the unit failed and the journal flags it.
        finish 1
        ;;
    2|3|4|5)
        send_tg "🚨 schema-snapshot-refresh FAILED (exit=${EXIT_CODE}) — investigate: journalctl --user -u ralph-schema-snapshot-refresh -n 200" \
            || echo "WARN: FAILED Telegram POST also failed — check journal manually" >&2
        finish "${EXIT_CODE}"
        ;;
    *)
        send_tg "🚨 schema-snapshot-refresh UNKNOWN-EXIT (exit=${EXIT_CODE}) — investigate journal" \
            || echo "WARN: FAILED Telegram POST also failed — check journal manually" >&2
        finish "${EXIT_CODE}"
        ;;
esac
