-- #1097 slice 3: dual-version executor canary isolation.
-- Additive/idempotent. Existing seats remain executor_revision='stable'; this
-- migration never designates a seat as canary and never changes a seat role.
-- Inspect this identity receipt and the pre-existing constraints before DDL.
SELECT current_database(), inet_server_port();
SELECT conrelid::regclass AS relation_name, conname, pg_get_constraintdef(oid)
FROM pg_constraint
WHERE conrelid IN (
  COALESCE(to_regclass('public.live_strategies'), 0::regclass),
  COALESCE(to_regclass('public.executor_feature_flags'), 0::regclass),
  COALESCE(to_regclass('public.executor_canary_events'), 0::regclass)
)
ORDER BY conrelid::regclass::text, conname;

BEGIN;

-- The existing role contract is load-bearing for both DB and executor routing.
-- Fail visibly if this migration is pointed at a schema that does not carry the
-- established live|bench|test vocabulary.
DO $role_probe$
DECLARE
  role_type text;
BEGIN
  SELECT data_type INTO role_type
  FROM information_schema.columns
  WHERE table_schema = 'public'
    AND table_name = 'live_strategies'
    AND column_name = 'role';

  IF role_type IS NULL THEN
    RAISE EXCEPTION '#1097 canary isolation refused: live_strategies.role is missing';
  END IF;
  IF role_type NOT IN ('character varying', 'text') THEN
    RAISE EXCEPTION '#1097 canary isolation refused: live_strategies.role has unexpected type %', role_type;
  END IF;
  IF EXISTS (
    SELECT 1 FROM live_strategies
    WHERE role IS NULL OR role NOT IN ('live', 'bench', 'test')
  ) THEN
    RAISE EXCEPTION '#1097 canary isolation refused: live_strategies contains an unknown role';
  END IF;
END
$role_probe$;

ALTER TABLE live_strategies
  ADD COLUMN IF NOT EXISTS executor_revision TEXT NOT NULL DEFAULT 'stable';
ALTER TABLE live_strategies
  ALTER COLUMN executor_revision SET DEFAULT 'stable';
ALTER TABLE live_strategies
  ALTER COLUMN executor_revision SET NOT NULL;

-- Re-assert exact constraint bodies on every apply. PostgreSQL lacks portable
-- ADD CONSTRAINT IF NOT EXISTS, so the guarded add follows the explicit drop.
ALTER TABLE live_strategies
  DROP CONSTRAINT IF EXISTS live_strategies_executor_revision_check;
DO $executor_revision_constraint$
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM pg_constraint
    WHERE conrelid = 'public.live_strategies'::regclass
      AND conname = 'live_strategies_executor_revision_check'
  ) THEN
    ALTER TABLE live_strategies
      ADD CONSTRAINT live_strategies_executor_revision_check
      CHECK (executor_revision IN ('stable', 'canary'));
  END IF;
END
$executor_revision_constraint$;

-- Belt-and-suspenders table invariant: even if a trigger is accidentally
-- disabled during maintenance, a real-money seat cannot store canary state.
ALTER TABLE live_strategies
  DROP CONSTRAINT IF EXISTS live_strategies_canary_isolation_check;
DO $canary_isolation_constraint$
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM pg_constraint
    WHERE conrelid = 'public.live_strategies'::regclass
      AND conname = 'live_strategies_canary_isolation_check'
  ) THEN
    ALTER TABLE live_strategies
      ADD CONSTRAINT live_strategies_canary_isolation_check
      CHECK (NOT (role = 'live' AND executor_revision = 'canary'));
  END IF;
END
$canary_isolation_constraint$;

CREATE OR REPLACE FUNCTION live_strategies_canary_isolation_guard()
RETURNS trigger LANGUAGE plpgsql AS $fn$
BEGIN
  IF NEW.role = 'live' AND NEW.executor_revision = 'canary' THEN
    RAISE EXCEPTION
      '#1097 canary isolation: role=live live_strategies.id=% cannot use executor_revision=canary',
      COALESCE(NEW.id, 0);
  END IF;
  RETURN NEW;
END
$fn$;

DROP TRIGGER IF EXISTS trg_live_strategies_canary_isolation ON live_strategies;
CREATE TRIGGER trg_live_strategies_canary_isolation
  BEFORE INSERT OR UPDATE ON live_strategies
  FOR EACH ROW EXECUTE FUNCTION live_strategies_canary_isolation_guard();

CREATE TABLE IF NOT EXISTS executor_feature_flags (
  feature_name text PRIMARY KEY,
  phase text NOT NULL DEFAULT 'disabled',
  description text,
  target_commit text,
  updated_at timestamptz NOT NULL DEFAULT now(),
  updated_by text
);

ALTER TABLE executor_feature_flags
  DROP CONSTRAINT IF EXISTS executor_feature_flags_phase_check;
DO $feature_phase_constraint$
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM pg_constraint
    WHERE conrelid = 'public.executor_feature_flags'::regclass
      AND conname = 'executor_feature_flags_phase_check'
  ) THEN
    ALTER TABLE executor_feature_flags
      ADD CONSTRAINT executor_feature_flags_phase_check
      CHECK (phase IN ('disabled', 'canary', 'stable'));
  END IF;
END
$feature_phase_constraint$;

CREATE OR REPLACE FUNCTION executor_feature_flags_stamp_updated_at()
RETURNS trigger LANGUAGE plpgsql AS $fn$
BEGIN
  NEW.updated_at := clock_timestamp();
  RETURN NEW;
END
$fn$;

DROP TRIGGER IF EXISTS trg_executor_feature_flags_updated_at
  ON executor_feature_flags;
CREATE TRIGGER trg_executor_feature_flags_updated_at
  BEFORE INSERT OR UPDATE ON executor_feature_flags
  FOR EACH ROW EXECUTE FUNCTION executor_feature_flags_stamp_updated_at();

CREATE OR REPLACE FUNCTION executor_feature_flags_stable_delete_guard()
RETURNS trigger LANGUAGE plpgsql AS $fn$
BEGIN
  IF OLD.phase = 'stable' THEN
    RAISE EXCEPTION
      '#1097 executor feature flag % is stable rollout history and cannot be deleted',
      OLD.feature_name;
  END IF;
  RETURN OLD;
END
$fn$;

DROP TRIGGER IF EXISTS trg_executor_feature_flags_stable_delete_guard
  ON executor_feature_flags;
CREATE TRIGGER trg_executor_feature_flags_stable_delete_guard
  BEFORE DELETE ON executor_feature_flags
  FOR EACH ROW EXECUTE FUNCTION executor_feature_flags_stable_delete_guard();

INSERT INTO executor_feature_flags (
  feature_name, phase, description, target_commit, updated_by
) VALUES (
  'canary_selfcheck',
  'canary',
  'plumbing demonstration feature — no market-facing behavior change',
  NULL,
  'migration:#1097-slice-3'
)
ON CONFLICT (feature_name) DO NOTHING;

CREATE TABLE IF NOT EXISTS executor_canary_events (
  id bigserial PRIMARY KEY,
  event_hash text UNIQUE,
  feature_name text,
  phase text,
  live_strategy_id bigint,
  executor_revision text,
  detail jsonb,
  created_at timestamptz DEFAULT now()
);

CREATE OR REPLACE FUNCTION executor_canary_events_immutable()
RETURNS trigger LANGUAGE plpgsql AS $fn$
BEGIN
  RAISE EXCEPTION '#1097 executor canary events are immutable';
END
$fn$;

DROP TRIGGER IF EXISTS trg_executor_canary_events_immutable
  ON executor_canary_events;
CREATE TRIGGER trg_executor_canary_events_immutable
  BEFORE UPDATE OR DELETE ON executor_canary_events
  FOR EACH ROW EXECUTE FUNCTION executor_canary_events_immutable();

REVOKE ALL ON TABLE executor_feature_flags FROM PUBLIC;
REVOKE ALL ON TABLE executor_canary_events FROM PUBLIC;
REVOKE ALL ON SEQUENCE executor_canary_events_id_seq FROM PUBLIC;
REVOKE ALL ON FUNCTION live_strategies_canary_isolation_guard() FROM PUBLIC;
REVOKE ALL ON FUNCTION executor_feature_flags_stamp_updated_at() FROM PUBLIC;
REVOKE ALL ON FUNCTION executor_feature_flags_stable_delete_guard() FROM PUBLIC;
REVOKE ALL ON FUNCTION executor_canary_events_immutable() FROM PUBLIC;

-- Runtime may read rollout state and append receipts, but it can never mutate
-- rollout configuration or rewrite/delete event history.
DO $grant$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ralph') THEN
    EXECUTE 'GRANT SELECT ON TABLE public.executor_feature_flags TO ralph';
    EXECUTE 'GRANT SELECT, INSERT ON TABLE public.executor_canary_events TO ralph';
    EXECUTE 'GRANT USAGE, SELECT ON SEQUENCE public.executor_canary_events_id_seq TO ralph';
  END IF;
END
$grant$;

-- Structural proof: all three DB boundaries must exist in the committed DDL.
DO $verify$
BEGIN
  IF NOT EXISTS (
    SELECT 1 FROM information_schema.columns
    WHERE table_schema = 'public'
      AND table_name = 'live_strategies'
      AND column_name = 'executor_revision'
      AND is_nullable = 'NO'
      AND column_default LIKE '%stable%'
  ) THEN
    RAISE EXCEPTION '#1097 executor_revision NOT NULL/default contract missing';
  END IF;
  IF (
    SELECT count(*) FROM pg_constraint
    WHERE conrelid = 'public.live_strategies'::regclass
      AND conname IN (
        'live_strategies_executor_revision_check',
        'live_strategies_canary_isolation_check'
      )
  ) <> 2 THEN
    RAISE EXCEPTION '#1097 live_strategies canary CHECK constraints missing';
  END IF;
  IF NOT EXISTS (
    SELECT 1 FROM pg_trigger
    WHERE tgrelid = 'public.live_strategies'::regclass
      AND tgname = 'trg_live_strategies_canary_isolation'
      AND NOT tgisinternal
  ) THEN
    RAISE EXCEPTION '#1097 live_strategies canary isolation trigger missing';
  END IF;
  IF to_regclass('public.executor_feature_flags') IS NULL
     OR to_regclass('public.executor_canary_events') IS NULL THEN
    RAISE EXCEPTION '#1097 executor canary support tables missing';
  END IF;
  IF NOT EXISTS (
    SELECT 1 FROM executor_feature_flags
    WHERE feature_name = 'canary_selfcheck'
      AND phase IN ('disabled', 'canary', 'stable')
  ) THEN
    RAISE EXCEPTION '#1097 canary_selfcheck seed flag missing';
  END IF;
  IF NOT EXISTS (
    SELECT 1 FROM pg_trigger
    WHERE tgrelid = 'public.executor_canary_events'::regclass
      AND tgname = 'trg_executor_canary_events_immutable'
      AND NOT tgisinternal
  ) THEN
    RAISE EXCEPTION '#1097 executor canary event immutability trigger missing';
  END IF;
END
$verify$;

-- #1097 (Claude review #85): promotion MUST reset executor_revision to 'stable'.
-- A canary-designated bench seat that later becomes promotion-eligible would
-- otherwise hit the canary isolation constraint (role='live' AND
-- executor_revision='canary') and RAISE inside promote_live_strategy's cursor
-- loop, aborting the ENTIRE nightly promotion batch. A seat promoted to live
-- starts on the stable executor by definition, so reset it at the promotion write.
-- This CREATE OR REPLACE is the exact live definition (pg_get_functiondef) with
-- the single added `executor_revision = 'stable'` clause on the promotion UPDATE.
CREATE OR REPLACE FUNCTION public.promote_live_strategy(p_target_ids integer[], p_winner_id uuid DEFAULT NULL::uuid, p_max_rows integer DEFAULT 5, p_actor text DEFAULT NULL::text)
 RETURNS TABLE(id integer, promoted boolean, reason text)
 LANGUAGE plpgsql
AS $function$
DECLARE
    n_targets INTEGER;
    hard_cap  CONSTANT INTEGER := 10;   -- absolute ceiling (mirrors MASS_DISABLE_THRESHOLD)
    eff_cap   INTEGER;
    rec       RECORD;
    w_edge    VARCHAR;
    v_cap_reason TEXT;   -- #724: diversity/hard-exclude block reason (NULL => may promote)
BEGIN
    -- Mandatory scoping — refuse an unscoped call outright (the 43-row-incident class).
    IF p_target_ids IS NULL OR cardinality(p_target_ids) = 0 THEN
        RAISE EXCEPTION 'promote_live_strategy: refused — target id list is required (no unscoped promotion)';
    END IF;

    eff_cap := LEAST(COALESCE(p_max_rows, 5), hard_cap);
    IF eff_cap < 1 THEN
        RAISE EXCEPTION 'promote_live_strategy: refused — p_max_rows must be >= 1 (got %)', p_max_rows;
    END IF;

    -- Single-writer advisory lock (xact-scoped → auto-released on COMMIT/ROLLBACK).
    PERFORM pg_advisory_xact_lock(1163218053);   -- 1163218053 = 0x45554C85 (keep in lockstep with the test harness)

    -- Row-count cap: count the scoped target set BEFORE any write; refuse if oversized.
    SELECT COUNT(*) INTO n_targets
      FROM live_strategies ls
     WHERE ls.id = ANY(p_target_ids)
       AND (p_winner_id IS NULL OR ls.winner_id = p_winner_id);
    IF n_targets > eff_cap THEN
        RAISE EXCEPTION 'promote_live_strategy: refused — % rows in scope exceeds cap of % (target=%, winner=%)',
            n_targets, eff_cap, cardinality(p_target_ids), p_winner_id;
    END IF;

    -- Per-row, staggered: promote only verified+validated rows; skip (don't force) the rest.
    FOR rec IN
        SELECT ls.id AS ls_id, ls.winner_id, ls.execution_status
          FROM live_strategies ls
         WHERE ls.id = ANY(p_target_ids)
           AND (p_winner_id IS NULL OR ls.winner_id = p_winner_id)
         ORDER BY ls.id
    LOOP
        SELECT edge_status INTO w_edge FROM winners WHERE winners.id = rec.winner_id;

        IF rec.execution_status <> 'execution_verified' THEN
            id := rec.ls_id; promoted := FALSE;
            reason := format('skipped: execution_status=%s (need execution_verified)', rec.execution_status);
            RETURN NEXT;
        ELSIF w_edge IS DISTINCT FROM 'edge_validated' THEN
            id := rec.ls_id; promoted := FALSE;
            reason := format('skipped: winner edge_status=%s (need edge_validated)', COALESCE(w_edge, '<none>'));
            RETURN NEXT;
        ELSE
            -- #724: diversity-cap + hard-exclude gate (after L1 edge + L2 verify, before the
            -- write). Evaluated under the advisory lock against the live cohort, so concurrent
            -- promotions cannot both squeeze past the same cap. A blocked row is skipped, not forced.
            v_cap_reason := promotion_cap_block_reason(rec.ls_id);
            IF v_cap_reason IS NOT NULL THEN
                id := rec.ls_id; promoted := FALSE;
                reason := 'skipped: ' || v_cap_reason;
                RETURN NEXT;
            ELSE
                -- Re-assert eligibility INSIDE the UPDATE predicate (atomic, TOCTOU-safe):
                -- a concurrent winner-demotion or re-verify between the cursor read and here
                -- must not let a now-ineligible row through. If the row no longer qualifies,
                -- the UPDATE matches 0 rows and we report it skipped rather than forcing it.
                UPDATE live_strategies
                   SET role = 'live', is_enabled = TRUE, executor_revision = 'stable', updated_at = NOW()
                 WHERE live_strategies.id = rec.ls_id
                   AND live_strategies.execution_status = 'execution_verified'
                   AND EXISTS (SELECT 1 FROM winners w
                                WHERE w.id = live_strategies.winner_id
                                  AND w.edge_status = 'edge_validated');
                IF FOUND THEN
                    id := rec.ls_id; promoted := TRUE;
                    reason := COALESCE('promoted by ' || NULLIF(p_actor, ''), 'promoted');
                ELSE
                    id := rec.ls_id; promoted := FALSE;
                    reason := 'skipped: eligibility changed concurrently (re-check failed at write time)';
                END IF;
                RETURN NEXT;
            END IF;
        END IF;
    END LOOP;

    RETURN;
END;
$function$;

DO $promote_verify$
BEGIN
  IF pg_get_functiondef('promote_live_strategy'::regproc) NOT ILIKE '%executor_revision = ''stable''%' THEN
    RAISE EXCEPTION '#1097 promote_live_strategy did not reset executor_revision to stable on promotion';
  END IF;
END
$promote_verify$;

COMMIT;
