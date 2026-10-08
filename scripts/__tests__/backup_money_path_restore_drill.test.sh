#!/usr/bin/env bash
# issue #1707 — restore-drill hermetic guards + optional docker two-container path.
set -uo pipefail
# Issue #2104: notify.sh defaults to RALPH_TELEGRAM_MODE=off (no Telegram send);
# this harness asserts on Telegram sends, so it runs in `all` mode.
export RALPH_TELEGRAM_MODE=all

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
TARGET="$ROOT/scripts/restore-money-path-drill.sh"
[[ -f "$TARGET" ]] || { echo "FAIL: missing $TARGET"; exit 1; }

FAILURES=0
ok() { echo "  PASS: $1"; }
bad() { echo "  FAIL: $1"; FAILURES=$((FAILURES + 1)); }

T="$(mktemp -d)"
cleanup() {
    rm -rf "$T"
    [[ -n "${FIX_CONTAINER:-}" ]] && docker rm -f "$FIX_CONTAINER" >/dev/null 2>&1 || true
}
trap cleanup EXIT
mkdir -p "$T/bin" "$T/backups"
TG="$T/telegram"
cat > "$T/bin/curl" <<EOF
#!/bin/bash
echo "\$*" >> "$TG"
EOF
chmod +x "$T/bin/curl"

run_drill() {
    RC=0
    PATH="$T/bin:$PATH" \
        TELEGRAM_BOT_TOKEN=x TELEGRAM_CHAT_ID=y \
        RALPH_BACKUP_DIR="$T/backups" \
        RALPH_RESTORE_REQUIRE_OFFHOST=0 \
        RALPH_RESTORE_SKIP_DOCKER="${RALPH_RESTORE_SKIP_DOCKER:-}" \
        RALPH_RESTORE_PUBLISH_PORT="${RALPH_RESTORE_PUBLISH_PORT:-}" \
        bash "$TARGET" "$@"
}

echo "── missing dump fails and pages ──"
: > "$TG"
RALPH_RESTORE_SKIP_DOCKER=1 run_drill --dump "$T/no-such.sql.gz" \
    >"$T/out" 2>"$T/err" || RC=$?
[[ "$RC" -ne 0 ]] && ok "missing dump fails" || bad "missing dump rc=$RC"
grep -q 'Money-Path Restore Drill: FAILED' "$TG" && ok "missing dump pages" || bad "missing dump silent: $(cat "$TG" 2>/dev/null)"

echo "── dump path under /var/lib/postgresql is refused ──"
: > "$TG"
RALPH_RESTORE_SKIP_DOCKER=1 run_drill --dump /var/lib/postgresql/ralph.sql.gz \
    >"$T/out" 2>"$T/err" || RC=$?
[[ "$RC" -ne 0 ]] && ok "prod data-dir dump refused" || bad "prod data-dir dump rc=$RC"
grep -q '/var/lib/postgresql' "$T/err" && ok "names the forbidden path" || bad "path refuse silent: $(cat "$T/err")"

echo "── SKIP_DOCKER refuses published port 5432 ──"
printf 'fake' > "$T/backups/ralph_moneypath_testdump.sql.gz"
printf '{"tables":{"alpha":1}}\n' > "$T/backups/ralph_moneypath_testdump.manifest.json"
: > "$TG"
RALPH_RESTORE_SKIP_DOCKER=1 RALPH_RESTORE_PUBLISH_PORT=5432 run_drill \
    --dump "$T/backups/ralph_moneypath_testdump.sql.gz" \
    --manifest "$T/backups/ralph_moneypath_testdump.manifest.json" \
    >"$T/out" 2>"$T/err" || RC=$?
[[ "$RC" -ne 0 ]] && ok "port 5432 refused" || bad "port 5432 rc=$RC"
grep -q '5432' "$T/err" && ok "port refuse names 5432" || bad "port refuse silent: $(cat "$T/err")"
grep -q 'Money-Path Restore Drill: FAILED' "$TG" && ok "port 5432 pages" || bad "port 5432 silent"

echo "── SKIP_DOCKER with valid dump writes a skip report ──"
: > "$TG"
RALPH_RESTORE_SKIP_DOCKER=1 run_drill \
    --dump "$T/backups/ralph_moneypath_testdump.sql.gz" \
    --manifest "$T/backups/ralph_moneypath_testdump.manifest.json" \
    --report "$T/backups/skip-report.json" \
    >"$T/out" 2>"$T/err" || RC=$?
[[ "$RC" -eq 0 ]] && ok "skip-docker valid dump exits 0" || bad "skip-docker rc=$RC $(cat "$T/err")"
grep -q '"skipped_docker": true' "$T/backups/skip-report.json" && ok "skip report written" || bad "skip report missing"
[[ ! -s "$TG" ]] && ok "skip-docker success is Telegram-silent" || bad "skip-docker success paged"

if command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1; then
    echo "── docker fixture dump → isolated restore ──"
    FIX_CONTAINER="ralph-1707-fix-$$"
    docker run -d --name "$FIX_CONTAINER" -p 127.0.0.1::5432 -e POSTGRES_PASSWORD=test postgres:16 >/dev/null
    READY=0
    for _ in $(seq 1 60); do
        docker exec "$FIX_CONTAINER" pg_isready -U postgres >/dev/null 2>&1 && { READY=1; break; }
        sleep 1
    done
    if [[ "$READY" -ne 1 ]]; then
        bad "fixture postgres never ready"
    else
        FIXPORT="$(docker port "$FIX_CONTAINER" 5432/tcp | head -1 | sed 's/.*://')"
        [[ "$FIXPORT" != "5432" ]] && ok "fixture published port != 5432 ($FIXPORT)" || bad "fixture published 5432"
        docker exec "$FIX_CONTAINER" createdb -U postgres fixture_src
        docker exec -i "$FIX_CONTAINER" psql -X -U postgres -d fixture_src -v ON_ERROR_STOP=1 >/dev/null <<'SQL'
CREATE TABLE alpha (id integer PRIMARY KEY);
CREATE TABLE beta (id integer PRIMARY KEY);
INSERT INTO alpha VALUES (1), (2);
INSERT INTO beta VALUES (9);
SQL
        docker exec "$FIX_CONTAINER" pg_dump -U postgres -d fixture_src \
            --no-owner --no-privileges --clean --if-exists --strict-names \
            -t alpha -t beta \
            > "$T/backups/ralph_moneypath_docker.sql"
        gzip -f "$T/backups/ralph_moneypath_docker.sql"
        printf '{"tables":{"alpha":2,"beta":1}}\n' > "$T/backups/ralph_moneypath_docker.manifest.json"
        : > "$TG"
        run_drill --dump "$T/backups/ralph_moneypath_docker.sql.gz" \
            --manifest "$T/backups/ralph_moneypath_docker.manifest.json" \
            --report "$T/backups/drill-report.json" \
            >"$T/out" 2>"$T/err" || RC=$?
        [[ "$RC" -eq 0 ]] && ok "docker restore drill exit 0" || bad "docker restore rc=$RC $(tail -n 30 "$T/err")"
        if [[ -f "$T/backups/drill-report.json" ]]; then
            grep -q '"ok": true' "$T/backups/drill-report.json" && ok "report ok" || bad "report not ok"
            grep -q '"rpo_seconds": 86400' "$T/backups/drill-report.json" && ok "RPO 24h" || bad "RPO missing"
            if python3 -c 'import json,sys
doc=json.load(open(sys.argv[1]))
rc=doc.get("row_counts") or {}
assert rc.get("alpha",{}).get("restored")==2, rc
assert rc.get("beta",{}).get("restored")==1, rc
assert int(doc.get("published_port") or 0)!=5432
' "$T/backups/drill-report.json"; then
                ok "row counts match manifest (alpha=2 beta=1)"
            else
                bad "row counts mismatch: $(cat "$T/backups/drill-report.json")"
            fi
            [[ "$(python3 -c "import json; print(json.load(open('$T/backups/drill-report.json'))['published_port'])")" != "5432" ]] \
                && ok "restore published port != 5432" || bad "restore published 5432"
        else
            bad "drill report missing"
        fi
        [[ ! -s "$TG" ]] && ok "docker restore success is Telegram-silent" || bad "docker restore success paged"
    fi
    docker rm -f "$FIX_CONTAINER" >/dev/null 2>&1 || true
    FIX_CONTAINER=""
else
    echo "SKIP docker restore path (docker unavailable)"
fi

if [[ "$FAILURES" == 0 ]]; then
    echo "ALL PASSED — backup_money_path_restore_drill"
    exit 0
fi
echo "$FAILURES assertion(s) failed"
exit 1
