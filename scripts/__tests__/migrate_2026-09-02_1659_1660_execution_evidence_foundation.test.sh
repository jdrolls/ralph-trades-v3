#!/usr/bin/env bash
# Hermetic PostgreSQL contract test for #1659/#1660 Phase 0.
#
# Proves only the narrowed prerequisite schema: native execution identity plus
# durable intent-before-transport records. It uses an unpublished PostgreSQL 16
# container and never accesses a configured DB, VPS, broker, or runtime service.

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
MIGRATION="$REPO_ROOT/scripts/migrate_2026-09-02_1659_1660_execution_evidence_foundation.sql"
CONTAINER="ralph-1659-1660-schema-test-$$"
DB="execution_evidence_foundation"

[[ -f "$MIGRATION" ]] || { echo "FAIL: migration not found at $MIGRATION"; exit 1; }

FAIL_COUNT=0
fail() { printf 'FAIL: %s\n' "$1"; FAIL_COUNT=$((FAIL_COUNT + 1)); }
pass() { printf 'PASS: %s\n' "$1"; }
cleanup() { docker rm -f "$CONTAINER" >/dev/null 2>&1 || true; }
trap cleanup EXIT

printf '%s\n' 'Booting ephemeral PostgreSQL 16.'
docker run -d --name "$CONTAINER" -e POSTGRES_PASSWORD=test -e POSTGRES_DB=postgres postgres:16 >/dev/null
for _ in $(seq 1 60); do
    docker exec "$CONTAINER" pg_isready -U postgres >/dev/null 2>&1 && break
    sleep 1
done
docker exec "$CONTAINER" pg_isready -U postgres >/dev/null 2>&1 || {
    echo 'FAIL: PostgreSQL never became ready'
    exit 1
}

psql_q() { docker exec -i "$CONTAINER" psql -U postgres -d "$1" -tAqX -c "$2"; }
psql_f() { docker exec -i "$CONTAINER" psql -U postgres -d "$1" -qX -v ON_ERROR_STOP=1 -f -; }
apply() { docker exec -i "$CONTAINER" psql -U postgres -d "$1" -qX -v ON_ERROR_STOP=1 -f - < "$MIGRATION"; }
apply_nondefault_search_path() {
    docker exec -i "$CONTAINER" psql -U postgres -d "$1" -qX -v ON_ERROR_STOP=1 \
        -c 'SET search_path TO shadow' -f - < "$MIGRATION"
}
refuses() {
    if docker exec -i "$CONTAINER" psql -U postgres -d "$1" -qX -v ON_ERROR_STOP=1 -c "$2" >/dev/null 2>&1; then
        return 1
    fi
    return 0
}
seed_legacy() {
    docker exec "$CONTAINER" createdb -U postgres "$1" >/dev/null
    psql_f "$1" <<'SQL'
CREATE TABLE live_orders (id INTEGER PRIMARY KEY);
CREATE TABLE nt_executions (id INTEGER PRIMARY KEY, execution_id TEXT NOT NULL UNIQUE);
INSERT INTO live_orders (id) VALUES (101), (102);
INSERT INTO nt_executions (id, execution_id) VALUES (201, 'legacy-execution-201');
SQL
}

# UUID is built into PostgreSQL. No uuid-ossp or pgcrypto extension is installed.
seed_legacy "$DB"
printf '%s\n' 'Applying narrowed Phase 0 migration.'
apply "$DB" >/dev/null

# One query asserts table creation, legacy compatibility, exact partial-index
# validity, and absence of a UUID-generation extension requirement.
CORE="$(psql_q "$DB" "
SELECT string_agg(result::text, ':' ORDER BY ordinal)
FROM (
    VALUES
      (1, to_regclass('public.execution_intents') IS NOT NULL),
      (2, to_regclass('public.execution_transport_attempts') IS NOT NULL),
      (3, EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema='public' AND table_name='nt_executions' AND column_name='native_execution_id')),
      (4, (SELECT execution_id='legacy-execution-201' FROM nt_executions WHERE id=201)),
      (5, NOT EXISTS (SELECT 1 FROM pg_extension WHERE extname IN ('uuid-ossp', 'pgcrypto'))),
      (6, EXISTS (
          SELECT 1 FROM pg_class i JOIN pg_index x ON x.indexrelid=i.oid
          WHERE i.relname='uq_nt_executions_native_execution_id'
            AND x.indrelid='nt_executions'::regclass AND x.indisunique AND x.indisvalid AND x.indisready
            AND x.indnkeyatts = 1
            AND x.indkey[0] = (SELECT attnum FROM pg_attribute
                               WHERE attrelid='nt_executions'::regclass
                                 AND attname='native_execution_id' AND NOT attisdropped)
            AND pg_get_expr(x.indpred, x.indrelid)='(native_execution_id IS NOT NULL)'
      ))
) AS assertions(ordinal, result);")"
[[ "$CORE" == 'true:true:true:true:true:true' ]] \
    && pass 'created only retained contracts, preserved legacy identity, and built valid concurrent index' \
    || fail "core Phase 0 contract mismatch: $CORE"

# Intent exists before the first accepted transport record.
psql_f "$DB" <<'SQL'
INSERT INTO execution_intents
    (id, live_order_id, source_account, canonical_contract, requested_action, requested_quantity, created_at)
VALUES
    ('00000000-0000-0000-0000-000000000101', 101, 'SimCT-Tradeify-3', 'M2K 09-26', 'Sell', 2, '2026-09-01T13:32:00Z');
INSERT INTO execution_transport_attempts
    (id, execution_intent_id, attempt_number, transport_name, attempted_at, transport_state, transport_accepted_at, completed_at, transport_response)
VALUES
    ('00000000-0000-0000-0000-000000000102', '00000000-0000-0000-0000-000000000101', 1, 'CrossTrade',
     '2026-09-01T13:32:00Z', 'accepted', '2026-09-01T13:32:01Z', '2026-09-01T13:32:01Z', '{"success":true}'::jsonb);
SQL
[[ "$(psql_q "$DB" "SELECT count(*) FROM execution_transport_attempts WHERE execution_intent_id='00000000-0000-0000-0000-000000000101';")" == '1' ]] \
    && pass 'accepted transport is causally linked to pre-existing intent' || fail 'accepted transport was not persisted'

# Database-enforced FK, uniqueness, quantity, and causal timing contracts.
refuses "$DB" "INSERT INTO execution_transport_attempts
    (id, execution_intent_id, attempt_number, transport_name, attempted_at, transport_state)
VALUES ('00000000-0000-0000-0000-000000000103', '00000000-0000-0000-0000-000000009999', 1, 'CrossTrade', NOW(), 'pending');" \
    && pass 'transport attempt foreign key rejects a missing intent' || fail 'attempt accepted without intent'
refuses "$DB" "INSERT INTO execution_transport_attempts
    (id, execution_intent_id, attempt_number, transport_name, attempted_at, transport_state)
VALUES ('00000000-0000-0000-0000-000000000104', '00000000-0000-0000-0000-000000000101', 1, 'CrossTrade', NOW(), 'pending');" \
    && pass 'attempt number is unique within an intent' || fail 'duplicate attempt number accepted'
refuses "$DB" "INSERT INTO execution_intents
    (id, live_order_id, source_account, canonical_contract, requested_action, requested_quantity, created_at)
VALUES ('00000000-0000-0000-0000-000000000105', 102, '', 'M2K 09-26', 'Sell', 0, NOW());" \
    && pass 'intent rejects blank account and non-positive requested quantity' || fail 'invalid intent accepted'
refuses "$DB" "INSERT INTO execution_transport_attempts
    (id, execution_intent_id, attempt_number, transport_name, attempted_at, transport_state)
VALUES ('00000000-0000-0000-0000-000000000106', '00000000-0000-0000-0000-000000000101', 2, 'CrossTrade', NOW(), 'accepted');" \
    && pass 'accepted state requires a transport acceptance timestamp' || fail 'accepted state lacked acceptance timestamp'
refuses "$DB" "INSERT INTO execution_transport_attempts
    (id, execution_intent_id, attempt_number, transport_name, attempted_at, transport_state, transport_accepted_at)
VALUES ('00000000-0000-0000-0000-000000000107', '00000000-0000-0000-0000-000000000101', 2, 'CrossTrade', '2026-09-01T13:32:00Z', 'accepted', '2026-09-01T13:31:59Z');" \
    && pass 'acceptance cannot predate an attempt' || fail 'pre-attempt acceptance accepted'
refuses "$DB" "INSERT INTO execution_transport_attempts
    (id, execution_intent_id, attempt_number, transport_name, attempted_at, transport_state, transport_accepted_at, completed_at)
VALUES ('00000000-0000-0000-0000-000000000108', '00000000-0000-0000-0000-000000000101', 2, 'CrossTrade', '2026-09-01T13:32:00Z', 'accepted', '2026-09-01T13:32:02Z', '2026-09-01T13:32:01Z');" \
    && pass 'completion cannot predate acceptance' || fail 'pre-acceptance completion accepted'

# Re-apply is idempotent and validates the existing contract rather than merely
# accepting object names. A malformed table or same-named wrong index fails loud.
BEFORE="$(psql_q "$DB" "SELECT count(*) FROM execution_transport_attempts;")"
apply "$DB" >/dev/null
AFTER="$(psql_q "$DB" "SELECT count(*) FROM execution_transport_attempts;")"
[[ "$BEFORE" == "$AFTER" ]] && pass 'migration re-apply preserves evidence' || fail 'migration re-apply changed evidence'

BROKEN_TABLE_DB="execution_evidence_bad_table"
seed_legacy "$BROKEN_TABLE_DB"
psql_f "$BROKEN_TABLE_DB" <<'SQL'
-- Full-column collision: every retained column name exists, but id/quantity
-- types and nullability are wrong and same-named checks are weakened to TRUE.
CREATE TABLE execution_intents (
    id TEXT NOT NULL,
    live_order_id INTEGER NOT NULL,
    source_account TEXT,
    canonical_contract TEXT NOT NULL,
    requested_action TEXT NOT NULL,
    requested_quantity BIGINT NOT NULL,
    created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL,
    CONSTRAINT execution_intents_pkey PRIMARY KEY (id),
    CONSTRAINT execution_intents_live_order_fkey FOREIGN KEY (live_order_id) REFERENCES live_orders(id),
    CONSTRAINT execution_intents_live_order_unique UNIQUE (live_order_id),
    CONSTRAINT execution_intents_source_account_present CHECK (TRUE),
    CONSTRAINT execution_intents_canonical_contract_present CHECK (TRUE),
    CONSTRAINT execution_intents_requested_action_known CHECK (TRUE),
    CONSTRAINT execution_intents_requested_quantity_positive CHECK (TRUE)
);
SQL
if apply "$BROKEN_TABLE_DB" >/dev/null 2>&1; then
    fail 'migration accepted a full-column incompatible execution_intents table'
else
    pass 'migration refuses wrong types, nullability, and weakened retained checks'
fi

BROKEN_INDEX_DB="execution_evidence_bad_index"
seed_legacy "$BROKEN_INDEX_DB"
apply "$BROKEN_INDEX_DB" >/dev/null
psql_f "$BROKEN_INDEX_DB" <<'SQL'
DROP INDEX public.uq_nt_executions_native_execution_id;
-- Same name, predicate, and uniqueness—but composite keys do not make native
-- execution identity unique by itself and must be rejected.
CREATE UNIQUE INDEX uq_nt_executions_native_execution_id
    ON public.nt_executions (native_execution_id, execution_id)
    WHERE native_execution_id IS NOT NULL;
SQL
if apply "$BROKEN_INDEX_DB" >/dev/null 2>&1; then
    fail 'migration accepted a same-named composite native identity index'
else
    pass 'migration refuses a same-named composite native identity index'
fi

BROKEN_FK_DB="execution_evidence_bad_fk"
seed_legacy "$BROKEN_FK_DB"
apply "$BROKEN_FK_DB" >/dev/null
psql_f "$BROKEN_FK_DB" <<'SQL'
ALTER TABLE public.execution_intents DROP CONSTRAINT execution_intents_live_order_fkey;
ALTER TABLE public.execution_intents
    ADD CONSTRAINT execution_intents_live_order_fkey
    FOREIGN KEY (live_order_id) REFERENCES public.live_orders(id) ON DELETE CASCADE;
ALTER TABLE public.execution_transport_attempts DROP CONSTRAINT execution_transport_attempts_intent_fkey;
ALTER TABLE public.execution_transport_attempts
    ADD CONSTRAINT execution_transport_attempts_intent_fkey
    FOREIGN KEY (execution_intent_id) REFERENCES public.execution_intents(id) ON DELETE CASCADE;
SQL
if apply "$BROKEN_FK_DB" >/dev/null 2>&1; then
    fail 'migration accepted otherwise-valid cascading execution evidence foreign keys'
else
    pass 'migration refuses otherwise-valid ON DELETE CASCADE foreign-key collisions'
fi

BROKEN_NATIVE_ID_DB="execution_evidence_bad_native_identity"
seed_legacy "$BROKEN_NATIVE_ID_DB"
psql_f "$BROKEN_NATIVE_ID_DB" <<'SQL'
ALTER TABLE public.nt_executions
    ADD COLUMN native_execution_id INTEGER NOT NULL DEFAULT 0;
SQL
if apply "$BROKEN_NATIVE_ID_DB" >/dev/null 2>&1; then
    fail 'migration accepted an incompatible pre-existing native execution identity column'
else
    pass 'migration refuses wrong type and nullability for native execution identity'
fi

NONDEFAULT_PATH_DB="execution_evidence_nondefault_path"
seed_legacy "$NONDEFAULT_PATH_DB"
psql_f "$NONDEFAULT_PATH_DB" <<'SQL'
CREATE SCHEMA shadow;
SQL
if apply_nondefault_search_path "$NONDEFAULT_PATH_DB" >/dev/null \
   && [[ "$(psql_q "$NONDEFAULT_PATH_DB" "SELECT to_regclass('public.execution_intents') IS NOT NULL AND to_regclass('public.execution_transport_attempts') IS NOT NULL AND to_regclass('shadow.execution_intents') IS NULL AND to_regclass('shadow.execution_transport_attempts') IS NULL;")" == 't' ]]; then
    pass 'migration remains bound to public under a non-default search_path'
else
    fail 'migration split schema creation or validation under a non-default search_path'
fi

if [[ "$FAIL_COUNT" -eq 0 ]]; then
    echo 'ALL CHECKS PASSED'
    exit 0
fi
printf 'FAIL: %d check(s) failed\n' "$FAIL_COUNT"
exit 1
