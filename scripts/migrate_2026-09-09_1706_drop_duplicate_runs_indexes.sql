-- #1706: drop unused exact-duplicate nonconstraint btree indexes on public.runs.
--
-- psql/autocommit-only. DROP INDEX CONCURRENTLY cannot run in a transaction.
-- Stop on the first statement failure; do not wrap this file in an outer
-- transaction (BEGIN/COMMIT). Closes #1706.
--
-- Drop targets (0 scans on ralph-live):
--   idx_runs_hash_regime     — duplicate of keeper idx_runs_parameter_hash_regime
--   idx_runs_run_timestamp   — duplicate of keeper idx_runs_timestamp
-- Keepers (the names actually scanned):
--   idx_runs_parameter_hash_regime  btree (parameter_hash, regime_id)
--   idx_runs_timestamp              btree (run_timestamp DESC)
--
-- For each drop target: DROP INDEX CONCURRENTLY via \gexec only when every
-- guard holds. If the drop target exists and the keeper is missing, the
-- definitions differ, or the drop target is a constraint/primary/unique
-- index: RAISE EXCEPTION (fail closed). If the drop target does not exist:
-- no-op (idempotent).
--
-- dora_schema_snapshot.txt is unaffected (columns+functions only).

\set ON_ERROR_STOP on
SET lock_timeout = '3s';
SET search_path TO public;

-- ========== Pair 1: idx_runs_hash_regime / idx_runs_parameter_hash_regime ==========

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM pg_class AS index_rel
        JOIN pg_namespace AS index_ns ON index_ns.oid = index_rel.relnamespace
        WHERE index_ns.nspname = 'public'
          AND index_rel.relname = 'idx_runs_hash_regime'
          AND index_rel.relkind = 'i'
    ) THEN
        RETURN;
    END IF;

    IF NOT EXISTS (
        SELECT 1
        FROM pg_class AS index_rel
        JOIN pg_namespace AS index_ns ON index_ns.oid = index_rel.relnamespace
        JOIN pg_index AS drop_idx ON drop_idx.indexrelid = index_rel.oid
        WHERE index_ns.nspname = 'public'
          AND index_rel.relname = 'idx_runs_hash_regime'
          AND drop_idx.indrelid = 'public.runs'::regclass
    ) THEN
        RAISE EXCEPTION '#1706 refused: idx_runs_hash_regime exists but is not attached to public.runs';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM pg_class AS index_rel
        JOIN pg_namespace AS index_ns ON index_ns.oid = index_rel.relnamespace
        JOIN pg_constraint AS constraint_row ON constraint_row.conindid = index_rel.oid
        WHERE index_ns.nspname = 'public'
          AND index_rel.relname = 'idx_runs_hash_regime'
    ) OR EXISTS (
        SELECT 1
        FROM pg_class AS index_rel
        JOIN pg_namespace AS index_ns ON index_ns.oid = index_rel.relnamespace
        JOIN pg_index AS drop_idx ON drop_idx.indexrelid = index_rel.oid
        WHERE index_ns.nspname = 'public'
          AND index_rel.relname = 'idx_runs_hash_regime'
          AND (drop_idx.indisprimary OR drop_idx.indisunique)
    ) THEN
        RAISE EXCEPTION '#1706 refused: idx_runs_hash_regime is a constraint, primary, or unique index';
    END IF;

    IF NOT EXISTS (
        SELECT 1
        FROM pg_class AS keeper_rel
        JOIN pg_namespace AS keeper_ns ON keeper_ns.oid = keeper_rel.relnamespace
        JOIN pg_index AS keeper_idx ON keeper_idx.indexrelid = keeper_rel.oid
        WHERE keeper_ns.nspname = 'public'
          AND keeper_rel.relname = 'idx_runs_parameter_hash_regime'
          AND keeper_rel.relkind = 'i'
          AND keeper_idx.indrelid = 'public.runs'::regclass
          AND keeper_idx.indisvalid
    ) THEN
        RAISE EXCEPTION '#1706 refused: drop target idx_runs_hash_regime exists but keeper idx_runs_parameter_hash_regime is missing or invalid';
    END IF;

    IF NOT EXISTS (
        SELECT 1
        FROM pg_class AS drop_rel
        JOIN pg_namespace AS drop_ns ON drop_ns.oid = drop_rel.relnamespace
        JOIN pg_index AS drop_idx ON drop_idx.indexrelid = drop_rel.oid
        JOIN pg_class AS keeper_rel
          ON keeper_rel.relname = 'idx_runs_parameter_hash_regime'
         AND keeper_rel.relnamespace = 'public'::regnamespace
         AND keeper_rel.relkind = 'i'
        JOIN pg_index AS keeper_idx ON keeper_idx.indexrelid = keeper_rel.oid
        WHERE drop_rel.relname = 'idx_runs_hash_regime'
          AND drop_ns.nspname = 'public'
          AND drop_idx.indrelid = 'public.runs'::regclass
          AND keeper_idx.indrelid = 'public.runs'::regclass
          AND drop_idx.indkey IS NOT DISTINCT FROM keeper_idx.indkey
          AND drop_idx.indclass IS NOT DISTINCT FROM keeper_idx.indclass
          AND drop_idx.indoption IS NOT DISTINCT FROM keeper_idx.indoption
          AND drop_idx.indisunique IS NOT DISTINCT FROM keeper_idx.indisunique
          AND drop_idx.indexprs IS NOT DISTINCT FROM keeper_idx.indexprs
          AND drop_idx.indpred IS NOT DISTINCT FROM keeper_idx.indpred
    ) THEN
        RAISE EXCEPTION '#1706 refused: idx_runs_hash_regime is not an exact duplicate of keeper idx_runs_parameter_hash_regime';
    END IF;
END
$$;

SELECT format('DROP INDEX CONCURRENTLY %I.%I', index_ns.nspname, index_rel.relname)
FROM pg_class AS index_rel
JOIN pg_namespace AS index_ns ON index_ns.oid = index_rel.relnamespace
JOIN pg_index AS drop_idx ON drop_idx.indexrelid = index_rel.oid
JOIN pg_class AS keeper_rel
  ON keeper_rel.relname = 'idx_runs_parameter_hash_regime'
 AND keeper_rel.relnamespace = 'public'::regnamespace
 AND keeper_rel.relkind = 'i'
JOIN pg_index AS keeper_idx ON keeper_idx.indexrelid = keeper_rel.oid
WHERE index_rel.relname = 'idx_runs_hash_regime'
  AND index_rel.relnamespace = 'public'::regnamespace
  AND index_rel.relkind = 'i'
  AND drop_idx.indrelid = 'public.runs'::regclass
  AND drop_idx.indisvalid
  AND NOT drop_idx.indisprimary
  AND NOT drop_idx.indisunique
  AND NOT EXISTS (
      SELECT 1 FROM pg_constraint WHERE conindid = index_rel.oid
  )
  AND keeper_idx.indrelid = 'public.runs'::regclass
  AND keeper_idx.indisvalid
  AND drop_idx.indkey IS NOT DISTINCT FROM keeper_idx.indkey
  AND drop_idx.indclass IS NOT DISTINCT FROM keeper_idx.indclass
  AND drop_idx.indoption IS NOT DISTINCT FROM keeper_idx.indoption
  AND drop_idx.indisunique IS NOT DISTINCT FROM keeper_idx.indisunique
  AND drop_idx.indexprs IS NOT DISTINCT FROM keeper_idx.indexprs
  AND drop_idx.indpred IS NOT DISTINCT FROM keeper_idx.indpred
\gexec

-- ========== Pair 2: idx_runs_run_timestamp / idx_runs_timestamp ==========

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM pg_class AS index_rel
        JOIN pg_namespace AS index_ns ON index_ns.oid = index_rel.relnamespace
        WHERE index_ns.nspname = 'public'
          AND index_rel.relname = 'idx_runs_run_timestamp'
          AND index_rel.relkind = 'i'
    ) THEN
        RETURN;
    END IF;

    IF NOT EXISTS (
        SELECT 1
        FROM pg_class AS index_rel
        JOIN pg_namespace AS index_ns ON index_ns.oid = index_rel.relnamespace
        JOIN pg_index AS drop_idx ON drop_idx.indexrelid = index_rel.oid
        WHERE index_ns.nspname = 'public'
          AND index_rel.relname = 'idx_runs_run_timestamp'
          AND drop_idx.indrelid = 'public.runs'::regclass
    ) THEN
        RAISE EXCEPTION '#1706 refused: idx_runs_run_timestamp exists but is not attached to public.runs';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM pg_class AS index_rel
        JOIN pg_namespace AS index_ns ON index_ns.oid = index_rel.relnamespace
        JOIN pg_constraint AS constraint_row ON constraint_row.conindid = index_rel.oid
        WHERE index_ns.nspname = 'public'
          AND index_rel.relname = 'idx_runs_run_timestamp'
    ) OR EXISTS (
        SELECT 1
        FROM pg_class AS index_rel
        JOIN pg_namespace AS index_ns ON index_ns.oid = index_rel.relnamespace
        JOIN pg_index AS drop_idx ON drop_idx.indexrelid = index_rel.oid
        WHERE index_ns.nspname = 'public'
          AND index_rel.relname = 'idx_runs_run_timestamp'
          AND (drop_idx.indisprimary OR drop_idx.indisunique)
    ) THEN
        RAISE EXCEPTION '#1706 refused: idx_runs_run_timestamp is a constraint, primary, or unique index';
    END IF;

    IF NOT EXISTS (
        SELECT 1
        FROM pg_class AS keeper_rel
        JOIN pg_namespace AS keeper_ns ON keeper_ns.oid = keeper_rel.relnamespace
        JOIN pg_index AS keeper_idx ON keeper_idx.indexrelid = keeper_rel.oid
        WHERE keeper_ns.nspname = 'public'
          AND keeper_rel.relname = 'idx_runs_timestamp'
          AND keeper_rel.relkind = 'i'
          AND keeper_idx.indrelid = 'public.runs'::regclass
          AND keeper_idx.indisvalid
    ) THEN
        RAISE EXCEPTION '#1706 refused: drop target idx_runs_run_timestamp exists but keeper idx_runs_timestamp is missing or invalid';
    END IF;

    IF NOT EXISTS (
        SELECT 1
        FROM pg_class AS drop_rel
        JOIN pg_namespace AS drop_ns ON drop_ns.oid = drop_rel.relnamespace
        JOIN pg_index AS drop_idx ON drop_idx.indexrelid = drop_rel.oid
        JOIN pg_class AS keeper_rel
          ON keeper_rel.relname = 'idx_runs_timestamp'
         AND keeper_rel.relnamespace = 'public'::regnamespace
         AND keeper_rel.relkind = 'i'
        JOIN pg_index AS keeper_idx ON keeper_idx.indexrelid = keeper_rel.oid
        WHERE drop_rel.relname = 'idx_runs_run_timestamp'
          AND drop_ns.nspname = 'public'
          AND drop_idx.indrelid = 'public.runs'::regclass
          AND keeper_idx.indrelid = 'public.runs'::regclass
          AND drop_idx.indkey IS NOT DISTINCT FROM keeper_idx.indkey
          AND drop_idx.indclass IS NOT DISTINCT FROM keeper_idx.indclass
          AND drop_idx.indoption IS NOT DISTINCT FROM keeper_idx.indoption
          AND drop_idx.indisunique IS NOT DISTINCT FROM keeper_idx.indisunique
          AND drop_idx.indexprs IS NOT DISTINCT FROM keeper_idx.indexprs
          AND drop_idx.indpred IS NOT DISTINCT FROM keeper_idx.indpred
    ) THEN
        RAISE EXCEPTION '#1706 refused: idx_runs_run_timestamp is not an exact duplicate of keeper idx_runs_timestamp';
    END IF;
END
$$;

SELECT format('DROP INDEX CONCURRENTLY %I.%I', index_ns.nspname, index_rel.relname)
FROM pg_class AS index_rel
JOIN pg_namespace AS index_ns ON index_ns.oid = index_rel.relnamespace
JOIN pg_index AS drop_idx ON drop_idx.indexrelid = index_rel.oid
JOIN pg_class AS keeper_rel
  ON keeper_rel.relname = 'idx_runs_timestamp'
 AND keeper_rel.relnamespace = 'public'::regnamespace
 AND keeper_rel.relkind = 'i'
JOIN pg_index AS keeper_idx ON keeper_idx.indexrelid = keeper_rel.oid
WHERE index_rel.relname = 'idx_runs_run_timestamp'
  AND index_rel.relnamespace = 'public'::regnamespace
  AND index_rel.relkind = 'i'
  AND drop_idx.indrelid = 'public.runs'::regclass
  AND drop_idx.indisvalid
  AND NOT drop_idx.indisprimary
  AND NOT drop_idx.indisunique
  AND NOT EXISTS (
      SELECT 1 FROM pg_constraint WHERE conindid = index_rel.oid
  )
  AND keeper_idx.indrelid = 'public.runs'::regclass
  AND keeper_idx.indisvalid
  AND drop_idx.indkey IS NOT DISTINCT FROM keeper_idx.indkey
  AND drop_idx.indclass IS NOT DISTINCT FROM keeper_idx.indclass
  AND drop_idx.indoption IS NOT DISTINCT FROM keeper_idx.indoption
  AND drop_idx.indisunique IS NOT DISTINCT FROM keeper_idx.indisunique
  AND drop_idx.indexprs IS NOT DISTINCT FROM keeper_idx.indexprs
  AND drop_idx.indpred IS NOT DISTINCT FROM keeper_idx.indpred
\gexec

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM pg_class AS keeper_rel
        JOIN pg_namespace AS keeper_ns ON keeper_ns.oid = keeper_rel.relnamespace
        JOIN pg_index AS keeper_idx ON keeper_idx.indexrelid = keeper_rel.oid
        WHERE keeper_ns.nspname = 'public'
          AND keeper_rel.relname = 'idx_runs_parameter_hash_regime'
          AND keeper_rel.relkind = 'i'
          AND keeper_idx.indrelid = 'public.runs'::regclass
          AND keeper_idx.indisvalid
          AND keeper_idx.indisready
    ) THEN
        RAISE EXCEPTION '#1706 refused: keeper idx_runs_parameter_hash_regime is missing, invalid, not ready, or not attached to public.runs';
    END IF;

    IF NOT EXISTS (
        SELECT 1
        FROM pg_class AS keeper_rel
        JOIN pg_namespace AS keeper_ns ON keeper_ns.oid = keeper_rel.relnamespace
        JOIN pg_index AS keeper_idx ON keeper_idx.indexrelid = keeper_rel.oid
        WHERE keeper_ns.nspname = 'public'
          AND keeper_rel.relname = 'idx_runs_timestamp'
          AND keeper_rel.relkind = 'i'
          AND keeper_idx.indrelid = 'public.runs'::regclass
          AND keeper_idx.indisvalid
          AND keeper_idx.indisready
    ) THEN
        RAISE EXCEPTION '#1706 refused: keeper idx_runs_timestamp is missing, invalid, not ready, or not attached to public.runs';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM pg_class AS index_rel
        JOIN pg_namespace AS index_ns ON index_ns.oid = index_rel.relnamespace
        WHERE index_ns.nspname = 'public'
          AND index_rel.relkind = 'i'
          AND index_rel.relname IN ('idx_runs_hash_regime', 'idx_runs_run_timestamp')
    ) THEN
        RAISE EXCEPTION '#1706 refused: drop target idx_runs_hash_regime or idx_runs_run_timestamp is still present';
    END IF;
END
$$;

RESET lock_timeout;
-- dora_schema_snapshot.txt is unaffected (columns+functions only).
