#!/usr/bin/env bash
# Isolated docker restore drill for the latest money-path dump (#1707).
#
# Restores into an ephemeral postgres:16 container published on 127.0.0.1::<ephemeral>
# — never host port 5432, never database `ralph` on the live cluster, never a path
# under /var/lib/postgresql. Success is journal-only; failure pages CRITICAL.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_DIR="$SCRIPT_DIR/.."
ENGINE_DIR="$REPO_DIR/engine"
ENV_FILE="$ENGINE_DIR/.env"
BACKUP_DIR="${RALPH_BACKUP_DIR:-$REPO_DIR/backups/money-path}"

DUMP_FILE=""
MANIFEST_FILE=""
SCHEMA_FILE=""
REPORT_FILE=""
KEEP=0
FROM_LATEST=0
OFFHOST_SOURCE=false

while [[ $# -gt 0 ]]; do
    case "$1" in
        --dump) DUMP_FILE="${2:-}"; shift 2 ;;
        --manifest) MANIFEST_FILE="${2:-}"; shift 2 ;;
        --schema) SCHEMA_FILE="${2:-}"; shift 2 ;;
        --report) REPORT_FILE="${2:-}"; shift 2 ;;
        --keep) KEEP=1; shift ;;
        --from-latest-backup) FROM_LATEST=1; shift ;;
        -h|--help)
            echo "Usage: $0 --dump FILE.sql.gz [--manifest FILE] [--schema FILE] [--report FILE] [--keep]" >&2
            echo "       $0 --from-latest-backup [--keep]" >&2
            exit 0
            ;;
        *) echo "Unknown argument: $1" >&2; exit 2 ;;
    esac
done

DOCKER_BIN="${RALPH_RESTORE_DOCKER:-docker}"
SKIP_DOCKER="${RALPH_RESTORE_SKIP_DOCKER:-0}"
REQUIRE_OFFHOST="${RALPH_RESTORE_REQUIRE_OFFHOST:-1}"
PUBLISH_PORT="${RALPH_RESTORE_PUBLISH_PORT:-}"

TELEGRAM_BOT_TOKEN="${TELEGRAM_BOT_TOKEN:-}"
TELEGRAM_CHAT_ID="${TELEGRAM_CHAT_ID:-}"
if [[ -f "$ENV_FILE" ]]; then
    [[ -n "$TELEGRAM_BOT_TOKEN" ]] || TELEGRAM_BOT_TOKEN=$(grep '^TELEGRAM_BOT_TOKEN=' "$ENV_FILE" | cut -d= -f2- || true)
    [[ -n "$TELEGRAM_CHAT_ID" ]] || TELEGRAM_CHAT_ID=$(grep '^TELEGRAM_CHAT_ID=' "$ENV_FILE" | cut -d= -f2- || true)
fi

send_telegram() {
    local msg="$1"
    TELEGRAM_BOT_TOKEN="$TELEGRAM_BOT_TOKEN" TELEGRAM_CHAT_ID="$TELEGRAM_CHAT_ID" \
        "$SCRIPT_DIR/notify.sh" --type money_path_restore_drill_failed --subject money_path_restore_drill --severity CRITICAL \
        --source "scripts/restore-money-path-drill.sh" --message "$msg" \
        --parse-mode HTML --timeout 15 --silent-on-missing-creds > /dev/null 2>&1 || true
}

FAILURE_ALERTED=0
CONTAINER=""
ROW_COUNTS_TMP=""
COUNT_LIST_TMP=""
STARTED_EPOCH="$(date +%s)"
START_TS="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"

on_exit() {
    local rc="$1"
    rm -f "${ROW_COUNTS_TMP:-}" "${COUNT_LIST_TMP:-}"
    if [[ "$KEEP" -eq 0 && -n "$CONTAINER" ]]; then
        "$DOCKER_BIN" rm -f "$CONTAINER" >/dev/null 2>&1 || true
    fi
    if [[ "$rc" -ne 0 && "${FAILURE_ALERTED:-0}" -eq 0 ]]; then
        send_telegram "❌ <b>Money-Path Restore Drill: FAILED</b>
Unhandled failure (exit ${rc}).
Host: $(hostname) · inspect the ralph-db-restore-drill journal."
    fi
}
trap 'on_exit $?' EXIT

fail_loud() {
    echo "ERROR: $*" >&2
    FAILURE_ALERTED=1
    send_telegram "❌ <b>Money-Path Restore Drill: FAILED</b>
$*
Started: ${START_TS}
Host: $(hostname)"
    exit 1
}

refuse_prod_port() {
    local p="${1:-}"
    if [[ "$p" == "5432" ]]; then
        fail_loud "refusing host port 5432 (production Postgres)"
    fi
}

refuse_prod_path() {
    local p="$1"
    case "$p" in
        /var/lib/postgresql|/var/lib/postgresql/*|*/var/lib/postgresql|*/var/lib/postgresql/*)
            fail_loud "refusing dump path under /var/lib/postgresql: $p"
            ;;
    esac
}

latest_data_dump() {
    local f
    ls -1t "$BACKUP_DIR"/ralph_moneypath_*.sql.gz 2>/dev/null | while read -r f; do
        [[ "$f" == *.schema.sql.gz ]] && continue
        printf '%s\n' "$f"
        break
    done
}

if [[ "$FROM_LATEST" -eq 1 ]]; then
    DUMP_FILE="$(latest_data_dump || true)"
    [[ -n "$DUMP_FILE" ]] || fail_loud "no ralph_moneypath_*.sql.gz in $BACKUP_DIR"
fi

[[ -n "$DUMP_FILE" ]] || fail_loud "--dump FILE is required (or pass --from-latest-backup)"
refuse_prod_path "$DUMP_FILE"
[[ -f "$DUMP_FILE" ]] || fail_loud "dump not found: $DUMP_FILE"

STAMP_BASE="$(basename "$DUMP_FILE")"
STAMP_BASE="${STAMP_BASE%.sql.gz}"
DUMP_DIR="$(cd "$(dirname "$DUMP_FILE")" && pwd)"
if [[ -z "$MANIFEST_FILE" ]]; then
    MANIFEST_FILE="${DUMP_DIR}/${STAMP_BASE}.manifest.json"
fi
if [[ -z "$SCHEMA_FILE" && -f "${DUMP_DIR}/${STAMP_BASE}.schema.sql.gz" ]]; then
    SCHEMA_FILE="${DUMP_DIR}/${STAMP_BASE}.schema.sql.gz"
fi
MARKER_FILE="${DUMP_DIR}/${STAMP_BASE}.offhost"
if [[ -f "$MARKER_FILE" ]]; then
    OFFHOST_SOURCE=true
fi
if [[ "$FROM_LATEST" -eq 1 && "$REQUIRE_OFFHOST" != "0" && ! -f "$MARKER_FILE" ]]; then
    fail_loud "latest dump has no sibling off-host marker (${MARKER_FILE}); set RALPH_RESTORE_REQUIRE_OFFHOST=0 only for tests"
fi

[[ -f "$MANIFEST_FILE" ]] || fail_loud "manifest required but missing: $MANIFEST_FILE"

refuse_prod_port "${PGPORT:-}"
refuse_prod_port "$PUBLISH_PORT"
if [[ "${PGHOST:-}" == "localhost" && "${PGPORT:-}" == "5432" ]]; then
    fail_loud "refusing connection to localhost:5432"
fi

mkdir -p "$BACKUP_DIR"
if [[ -z "$REPORT_FILE" ]]; then
    REPORT_FILE="$BACKUP_DIR/restore-drill-$(date -u '+%Y%m%dT%H%M%SZ').json"
fi

if [[ "$SKIP_DOCKER" == "1" ]]; then
    echo "SKIP_DOCKER=1: argument/guard checks only (no container)"
    python3 - "$REPORT_FILE" "$DUMP_FILE" "$START_TS" "$OFFHOST_SOURCE" <<'PY'
import json, sys
from datetime import datetime, timezone
path, dump, started, offhost = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]
doc = {
    "ok": True,
    "skipped_docker": True,
    "rpo_seconds": 86400,
    "rto_seconds": 0,
    "dump_path": dump,
    "offhost_source": offhost == "true",
    "row_counts": {},
    "started": started,
    "finished": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
}
with open(path, "w") as fh:
    json.dump(doc, fh, indent=2)
    fh.write("\n")
PY
    echo "Wrote skip report $REPORT_FILE"
    exit 0
fi

CONTAINER="ralph-restore-drill-$$"
"$DOCKER_BIN" run -d --name "$CONTAINER" -p 127.0.0.1::5432 -e POSTGRES_PASSWORD=drill postgres:16 >/dev/null \
    || fail_loud "docker run failed"

READY=0
for _ in $(seq 1 60); do
    if "$DOCKER_BIN" exec "$CONTAINER" pg_isready -U postgres >/dev/null 2>&1; then
        READY=1
        break
    fi
    sleep 1
done
[[ "$READY" -eq 1 ]] || fail_loud "postgres in $CONTAINER never became ready"

HOSTPORT="$("$DOCKER_BIN" port "$CONTAINER" 5432/tcp | head -1 | sed 's/.*://')"
refuse_prod_port "$HOSTPORT"

"$DOCKER_BIN" exec "$CONTAINER" createdb -U postgres ralph_restore_drill \
    || fail_loud "createdb ralph_restore_drill failed"

# -i only for piped SQL. A `docker exec -i` inside `while read` would steal the rest
# of the table list from stdin (classic one-row restore).
drill_psql() {
    "$DOCKER_BIN" exec "$CONTAINER" psql -X -U postgres -d ralph_restore_drill -v ON_ERROR_STOP=1 "$@"
}
drill_psql_i() {
    "$DOCKER_BIN" exec -i "$CONTAINER" psql -X -U postgres -d ralph_restore_drill -v ON_ERROR_STOP=1 "$@"
}

# Schema dumps still emit RLS CREATE POLICY ... TO <role> even with
# --no-owner --no-privileges. Pre-create those roles (and ralph) so the
# isolated cluster does not need production pg_dumpall --roles-only.
precreate_schema_roles() {
    local schema="$1"
    local roles
    roles="$(gunzip -c "$schema" | awk '
        /^CREATE POLICY / {
            while (match($0, / TO [A-Za-z_][A-Za-z0-9_]*/)) {
                r = substr($0, RSTART + 4, RLENGTH - 4)
                if (r != "public" && r != "postgres") print r
                $0 = substr($0, RSTART + RLENGTH)
            }
        }
    ' | sort -u)"
    {
        echo "DO \$\$ BEGIN CREATE ROLE ralph LOGIN PASSWORD 'drill'; EXCEPTION WHEN duplicate_object THEN NULL; END \$\$;"
        while IFS= read -r role; do
            [[ -n "$role" ]] || continue
            printf "DO \$\$ BEGIN CREATE ROLE %s NOLOGIN; EXCEPTION WHEN duplicate_object THEN NULL; END \$\$;\n" "$role"
        done <<< "$roles"
    } | drill_psql_i >/dev/null || fail_loud "could not pre-create schema roles"
}

if [[ -n "$SCHEMA_FILE" ]]; then
    [[ -f "$SCHEMA_FILE" ]] || fail_loud "schema dump missing: $SCHEMA_FILE"
    precreate_schema_roles "$SCHEMA_FILE"
    gunzip -c "$SCHEMA_FILE" | drill_psql_i >/dev/null \
        || fail_loud "schema restore failed"
fi

# session_replication_role=replica skips winners→runs FKs (runs is excluded).
# When a full schema is already loaded, replay COPY only — the --clean dump's
# DROP TABLE would fail on views/FKs from regenerable tables. Without a schema
# file the dump's CREATE TABLE is required (fixture / table-only restore).
{
    echo "SET session_replication_role = replica;"
    if [[ -n "$SCHEMA_FILE" ]]; then
        gunzip -c "$DUMP_FILE" | awk '
            /^COPY / { copying = 1 }
            copying { print }
            copying && /^\\\.$/ { copying = 0 }
        '
    else
        gunzip -c "$DUMP_FILE"
    fi
    echo "SET session_replication_role = origin;"
} | drill_psql_i >/dev/null || fail_loud "data restore failed"

# Manifest tables + counts.
COUNT_LIST_TMP="$(mktemp)"
ROW_COUNTS_TMP="$(mktemp)"
python3 -c 'import json,sys
doc=json.load(open(sys.argv[1]))
tables=doc.get("tables") or {}
if not tables:
    sys.exit(2)
for name, count in tables.items():
    print("%s\t%s" % (name, count))
' "$MANIFEST_FILE" > "$COUNT_LIST_TMP" \
    || fail_loud "manifest has no tables object: $MANIFEST_FILE"
[[ -s "$COUNT_LIST_TMP" ]] || fail_loud "manifest has no tables object: $MANIFEST_FILE"

TABLE_LIST=()
MISMATCH=""
while IFS=$'\t' read -r tname mcount || [[ -n "${tname:-}" ]]; do
    [[ -n "${tname:-}" ]] || continue
    TABLE_LIST+=("$tname")
    restored="$(drill_psql -tAc "SELECT count(*) FROM ${tname}" | tr -d '[:space:]')"
    echo "${tname} ${mcount} ${restored}" >> "$ROW_COUNTS_TMP"
    if [[ "$restored" != "$mcount" ]]; then
        MISMATCH="${MISMATCH} ${tname}:manifest=${mcount}:restored=${restored}"
    fi
done < "$COUNT_LIST_TMP"
rm -f "$COUNT_LIST_TMP"
[[ ${#TABLE_LIST[@]} -gt 0 ]] || fail_loud "manifest table list empty: $MANIFEST_FILE"
[[ -z "$MISMATCH" ]] || fail_loud "row-count mismatch:${MISMATCH}"

# Intra-set FK orphans: both ends in the restored table set.
IN_LIST=""
for t in "${TABLE_LIST[@]}"; do
    [[ -z "$IN_LIST" ]] && IN_LIST="'$t'" || IN_LIST="$IN_LIST,'$t'"
done
FK_PAIRS="$(drill_psql -tAc "
SELECT src.relname || E'\t' || src_att.attname || E'\t' || dst.relname || E'\t' || dst_att.attname
FROM pg_constraint c
JOIN pg_class src ON src.oid = c.conrelid
JOIN pg_class dst ON dst.oid = c.confrelid
JOIN pg_namespace n ON n.oid = src.relnamespace
JOIN LATERAL unnest(c.conkey, c.confkey) AS u(src_num, dst_num) ON true
JOIN pg_attribute src_att ON src_att.attrelid = src.oid AND src_att.attnum = u.src_num
JOIN pg_attribute dst_att ON dst_att.attrelid = dst.oid AND dst_att.attnum = u.dst_num
WHERE c.contype = 'f' AND n.nspname = 'public'
  AND src.relname IN (${IN_LIST})
  AND dst.relname IN (${IN_LIST})
" || true)"

ORPHANS=""
if [[ -n "$FK_PAIRS" ]]; then
    while IFS=$'\t' read -r src src_col dst dst_col; do
        [[ -n "$src" ]] || continue
        n="$(drill_psql -tAc "SELECT count(*) FROM ${src} s WHERE s.${src_col} IS NOT NULL AND NOT EXISTS (SELECT 1 FROM ${dst} d WHERE d.${dst_col} = s.${src_col})" | tr -d '[:space:]')"
        if [[ "$n" != "0" ]]; then
            ORPHANS="${ORPHANS} ${src}.${src_col}->${dst}.${dst_col}=${n}"
        fi
    done <<< "$FK_PAIRS"
fi
[[ -z "$ORPHANS" ]] || fail_loud "intra-set FK orphans:${ORPHANS}"

# ACL / existence: --no-owner dumps have no ACL. Require pg_class presence.
for t in "${TABLE_LIST[@]}"; do
    exists="$(drill_psql -tAc "SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname='public' AND c.relname='${t}'" | tr -d '[:space:]')"
    [[ "$exists" == "1" ]] || fail_loud "restored table missing from pg_class: $t"
done
RALPH_ROLE="$(drill_psql -tAc "SELECT 1 FROM pg_roles WHERE rolname='ralph' AND rolcanlogin" | tr -d '[:space:]' || true)"
ACL_NOTE="no-owner dump has no ACL; table existence checked via pg_class"
if [[ "$RALPH_ROLE" == "1" ]]; then
    ACL_NOTE="ralph login role present"
fi

# Read-only recon vs manifest for the two money-path canaries when present.
for recon in live_strategies prop_farm_accounts; do
    if grep -q "^${recon} " "$ROW_COUNTS_TMP"; then
        recon_count="$(drill_psql -tAc "SELECT count(*) FROM ${recon}" | tr -d '[:space:]')"
        want="$(awk -v t="$recon" '$1==t {print $2; exit}' "$ROW_COUNTS_TMP")"
        [[ "$recon_count" == "$want" ]] || fail_loud "recon mismatch $recon restored=$recon_count manifest=$want"
    fi
done

FINISHED_TS="$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
RTO="$(( $(date +%s) - STARTED_EPOCH ))"

python3 - "$REPORT_FILE" "$DUMP_FILE" "$START_TS" "$FINISHED_TS" "$RTO" "$OFFHOST_SOURCE" \
    "$HOSTPORT" "$CONTAINER" "$ACL_NOTE" "$ROW_COUNTS_TMP" <<'PY'
import json, sys
path, dump, started, finished, rto, offhost, port, container, acl, counts_path = sys.argv[1:]
row_counts = {}
for ln in open(counts_path):
    parts = ln.split()
    if len(parts) < 3:
        continue
    row_counts[parts[0]] = {"manifest": int(parts[1]), "restored": int(parts[2])}
doc = {
    "ok": True,
    "rpo_seconds": 86400,
    "rto_seconds": int(rto),
    "dump_path": dump,
    "offhost_source": offhost == "true",
    "row_counts": row_counts,
    "started": started,
    "finished": finished,
    "published_port": int(port),
    "container": container,
    "acl": acl,
}
with open(path, "w") as fh:
    json.dump(doc, fh, indent=2)
    fh.write("\n")
PY

echo "RESTORE DRILL OK rto_seconds=$RTO report=$REPORT_FILE port=$HOSTPORT"
exit 0
