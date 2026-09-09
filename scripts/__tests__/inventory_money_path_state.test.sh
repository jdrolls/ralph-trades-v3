#!/usr/bin/env bash
# issue #1707 — inventory stub: JSON classes + port-5432 refuse unless allowed.
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
TARGET="$ROOT/scripts/inventory-money-path-state.sh"
[[ -f "$TARGET" ]] || { echo "FAIL: missing $TARGET"; exit 1; }

FAILURES=0
ok() { echo "  PASS: $1"; }
bad() { echo "  FAIL: $1"; FAILURES=$((FAILURES + 1)); }

T="$(mktemp -d)"
trap 'rm -rf "$T"' EXIT
mkdir -p "$T/bin"

cat > "$T/bin/stub_psql" <<'EOF'
#!/bin/bash
sql=""
while [[ $# -gt 0 ]]; do
    case "$1" in
        -tAc|-c) sql="$2"; shift 2 ;;
        *) shift ;;
    esac
done
if [[ "$sql" == *current_database* ]]; then
    printf '%s\n' "${STUB_IDENTITY:-testdb|5433}"
elif [[ "$sql" == *pg_total_relation_size* ]]; then
    printf '%s\n' $'live_strategies\t100\t100 bytes'
    printf '%s\n' $'prop_farm_accounts\t50\t50 bytes'
    printf '%s\n' $'runs\t9999\t9999 bytes'
    printf '%s\n' $'nt_account_snapshots\t8888\t8888 bytes'
    printf '%s\n' $'unrelated_other\t10\t10 bytes'
elif [[ "$sql" == *pg_constraint* ]]; then
    printf '%s\n' $'live_strategies\tinstrument_id\tinstruments\tid\tlive_strategies_instrument_id_fkey'
elif [[ "$sql" == *information_schema.triggers* ]]; then
    printf '%s\n' $'live_strategies\tlive_strategies_updated'
elif [[ "$sql" == *relkind* && "$sql" == *pg_depend* ]]; then
    printf '%s\n' $'live_strategies\tlive_strategies_id_seq'
else
    exit 0
fi
EOF
chmod +x "$T/bin/stub_psql"

echo "── stub inventory JSON classes ──"
OUT="$T/inv.json"
RC=0
RALPH_INVENTORY_PSQL="$T/bin/stub_psql" \
    bash "$TARGET" --out "$OUT" >"$T/stdout" 2>"$T/stderr" || RC=$?
[[ "$RC" -eq 0 ]] && ok "inventory exit 0" || bad "inventory rc=$RC stderr=$(cat "$T/stderr")"
grep -q '"irreplaceable"' "$T/stdout" && ok "stdout has irreplaceable class" || bad "missing irreplaceable"
grep -q '"regenerable"' "$T/stdout" && ok "stdout has regenerable class" || bad "missing regenerable"
grep -q live_strategies "$T/stdout" && ok "classifies live_strategies" || bad "live_strategies absent"
grep -q '"name": "runs"' "$T/stdout" && ok "classifies runs as named excluded" || bad "runs absent"
grep -q unrelated_other "$T/stdout" && ok "other class includes unrelated_other" || bad "other missing"
grep -q '"fk_edges"' "$T/stdout" && ok "includes fk_edges" || bad "no fk_edges"
[[ -s "$OUT" ]] && ok "--out wrote file" || bad "--out empty"

echo "── port 5432 refused without locality ──"
RC=0
STUB_IDENTITY='ralph|5432' RALPH_INVENTORY_PSQL="$T/bin/stub_psql" \
    env -u RALPH_DB_LOCAL -u RALPH_INVENTORY_ALLOW_PROD \
    bash "$TARGET" >"$T/stdout2" 2>"$T/stderr2" || RC=$?
[[ "$RC" -ne 0 ]] && ok "port 5432 refused" || bad "port 5432 was allowed"
grep -qi REFUSING "$T/stderr2" && ok "refuse is loud" || bad "refuse silent: $(cat "$T/stderr2")"

echo "── port 5432 allowed with RALPH_DB_LOCAL=1 ──"
RC=0
STUB_IDENTITY='ralph|5432' RALPH_INVENTORY_PSQL="$T/bin/stub_psql" RALPH_DB_LOCAL=1 \
    bash "$TARGET" >"$T/stdout3" 2>"$T/stderr3" || RC=$?
[[ "$RC" -eq 0 ]] && ok "RALPH_DB_LOCAL=1 allows 5432" || bad "local inventory rc=$RC $(cat "$T/stderr3")"

if [[ "$FAILURES" == 0 ]]; then
    echo "ALL PASSED — inventory_money_path_state"
    exit 0
fi
echo "$FAILURES assertion(s) failed"
exit 1
