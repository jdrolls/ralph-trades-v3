#!/usr/bin/env bash
# Read-only inventory of public tables vs the money-path backup set (#1707).
#
# Classifies every public relation as irreplaceable (backup list), regenerable
# (named excluded), excluded_large, or other. Records FK edges, triggers, and
# sequences owned by backup tables. Never writes to the database.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
# shellcheck source=lib/money-path-backup-tables.sh
source "$SCRIPT_DIR/lib/money-path-backup-tables.sh"

OUT_FILE=""
while [[ $# -gt 0 ]]; do
    case "$1" in
        --out) OUT_FILE="${2:-}"; shift 2 ;;
        -h|--help)
            echo "Usage: $0 [--out FILE]" >&2
            exit 0
            ;;
        *) echo "Usage: $0 [--out FILE]" >&2; exit 2 ;;
    esac
done

PGHOST="${RALPH_BACKUP_PGHOST:-localhost}"
PGUSER="${RALPH_BACKUP_PGUSER:-ralph}"
PGDATABASE="${RALPH_BACKUP_PGDATABASE:-ralph}"
export PGPASSWORD="${RALPH_BACKUP_PGPASSWORD:-ralph}"

inventory_psql() {
    local sql="$1"
    if [[ -n "${RALPH_INVENTORY_PSQL:-}" ]]; then
        # shellcheck disable=SC2086
        $RALPH_INVENTORY_PSQL -tAc "$sql"
    else
        psql -h "$PGHOST" -U "$PGUSER" -d "$PGDATABASE" -tAc "$sql"
    fi
}

IDENTITY_SQL="SELECT current_database(), current_setting('port')"
echo "$IDENTITY_SQL;" >&2
IDENTITY="$(inventory_psql "$IDENTITY_SQL" | tr -d '[:space:]')"
echo "$IDENTITY" >&2

INV_DB="${IDENTITY%%|*}"
INV_PORT="${IDENTITY#*|}"
if [[ "$INV_PORT" == "5432" \
      && "${RALPH_INVENTORY_ALLOW_PROD:-0}" != "1" \
      && "${RALPH_DB_LOCAL:-0}" != "1" ]]; then
    echo "REFUSING port 5432 without RALPH_DB_LOCAL=1 or RALPH_INVENTORY_ALLOW_PROD=1 (host-default is prod)." >&2
    exit 1
fi

sql_in_list() {
    local t first=1
    printf "("
    for t in "$@"; do
        [[ "$first" -eq 1 ]] && first=0 || printf ","
        printf "'%s'" "$t"
    done
    printf ")"
}

BACKUP_SQL_LIST="$(sql_in_list "${MONEY_PATH_BACKUP_TABLES[@]}")"
REGEN_SQL_LIST="$(sql_in_list "${MONEY_PATH_REGENERABLE_TABLES[@]}")"
LARGE_SQL_LIST="$(sql_in_list "${MONEY_PATH_EXCLUDED_LARGE_TABLES[@]}")"

TABLES_SQL="SELECT c.relname || E'\t' || pg_total_relation_size(c.oid)::text || E'\t' || pg_size_pretty(pg_total_relation_size(c.oid)) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = 'public' AND c.relkind = 'r' ORDER BY 1"
FK_SQL="SELECT src.relname || E'\t' || src_att.attname || E'\t' || dst.relname || E'\t' || dst_att.attname || E'\t' || c.conname FROM pg_constraint c JOIN pg_class src ON src.oid = c.conrelid JOIN pg_class dst ON dst.oid = c.confrelid JOIN pg_namespace n ON n.oid = src.relnamespace JOIN LATERAL unnest(c.conkey, c.confkey) AS u(src_num, dst_num) ON true JOIN pg_attribute src_att ON src_att.attrelid = src.oid AND src_att.attnum = u.src_num JOIN pg_attribute dst_att ON dst_att.attrelid = dst.oid AND dst_att.attnum = u.dst_num WHERE c.contype = 'f' AND n.nspname = 'public' AND src.relname IN ${BACKUP_SQL_LIST} ORDER BY 1"
TRIG_SQL="SELECT event_object_table || E'\t' || trigger_name FROM information_schema.triggers WHERE trigger_schema = 'public' AND event_object_table IN ${BACKUP_SQL_LIST} GROUP BY 1, 2 ORDER BY 1"
SEQ_SQL="SELECT t.relname || E'\t' || s.relname FROM pg_class t JOIN pg_depend d ON d.refobjid = t.oid JOIN pg_class s ON s.oid = d.objid JOIN pg_namespace n ON n.oid = t.relnamespace WHERE d.deptype = 'a' AND s.relkind = 'S' AND n.nspname = 'public' AND t.relname IN ${BACKUP_SQL_LIST} ORDER BY 1"

TABLE_ROWS="$(inventory_psql "$TABLES_SQL" || true)"
FK_ROWS="$(inventory_psql "$FK_SQL" || true)"
TRIG_ROWS="$(inventory_psql "$TRIG_SQL" || true)"
SEQ_ROWS="$(inventory_psql "$SEQ_SQL" || true)"

BACKUP_JOIN="$(IFS=','; echo "${MONEY_PATH_BACKUP_TABLES[*]}")"
REGEN_JOIN="$(IFS=','; echo "${MONEY_PATH_REGENERABLE_TABLES[*]}")"
LARGE_JOIN="$(IFS=','; echo "${MONEY_PATH_EXCLUDED_LARGE_TABLES[*]}")"

JSON="$(TABLE_ROWS="$TABLE_ROWS" FK_ROWS="$FK_ROWS" TRIG_ROWS="$TRIG_ROWS" SEQ_ROWS="$SEQ_ROWS" \
INV_DB="$INV_DB" INV_PORT="$INV_PORT" PGHOST="$PGHOST" \
BACKUP_JOIN="$BACKUP_JOIN" REGEN_JOIN="$REGEN_JOIN" LARGE_JOIN="$LARGE_JOIN" \
python3 - <<'PY'
import json, os
from datetime import datetime, timezone

def lines(key):
    raw = os.environ.get(key, "") or ""
    return [ln for ln in raw.splitlines() if ln.strip()]

def split_csv(key):
    raw = os.environ.get(key, "") or ""
    return [p for p in raw.split(",") if p]

backup = set(split_csv("BACKUP_JOIN"))
regen = set(split_csv("REGEN_JOIN"))
large = set(split_csv("LARGE_JOIN"))

classes = {"irreplaceable": [], "regenerable": [], "excluded_large": [], "other": []}
seen = set()
for ln in lines("TABLE_ROWS"):
    parts = ln.split("\t")
    if len(parts) < 3:
        continue
    name, nbytes, pretty = parts[0], parts[1], parts[2]
    seen.add(name)
    rec = {"name": name, "bytes": int(nbytes), "pretty": pretty}
    if name in backup:
        classes["irreplaceable"].append(rec)
    elif name in regen:
        classes["regenerable"].append(rec)
    elif name in large:
        classes["excluded_large"].append(rec)
    else:
        classes["other"].append(rec)

# Named list members missing from the catalog still appear so a dropped table is visible.
for name in sorted(backup - seen):
    classes["irreplaceable"].append({"name": name, "bytes": None, "pretty": "missing"})
for name in sorted(regen - seen):
    classes["regenerable"].append({"name": name, "bytes": None, "pretty": "missing"})
for name in sorted(large - seen):
    classes["excluded_large"].append({"name": name, "bytes": None, "pretty": "missing"})

fks = []
for ln in lines("FK_ROWS"):
    p = ln.split("\t")
    if len(p) < 5:
        continue
    fks.append({"src": p[0], "src_col": p[1], "dst": p[2], "dst_col": p[3], "name": p[4]})

trigs = []
for ln in lines("TRIG_ROWS"):
    p = ln.split("\t")
    if len(p) < 2:
        continue
    trigs.append({"table": p[0], "name": p[1]})

seqs = []
for ln in lines("SEQ_ROWS"):
    p = ln.split("\t")
    if len(p) < 2:
        continue
    seqs.append({"table": p[0], "sequence": p[1]})

doc = {
    "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    "database": os.environ.get("INV_DB", ""),
    "port": os.environ.get("INV_PORT", ""),
    "host": os.environ.get("PGHOST", ""),
    "classes": classes,
    "fk_edges": fks,
    "triggers": trigs,
    "sequences": seqs,
    "excluded_note": "runs/optimizer_state/winner_* /live_strategies_audit are regenerable; nt_account_snapshots/nt_tick_heartbeats/live_bars are excluded-large",
}
print(json.dumps(doc, indent=2))
PY
)"

printf '%s\n' "$JSON"
if [[ -n "$OUT_FILE" ]]; then
    mkdir -p "$(dirname "$OUT_FILE")"
    printf '%s\n' "$JSON" > "$OUT_FILE"
fi
