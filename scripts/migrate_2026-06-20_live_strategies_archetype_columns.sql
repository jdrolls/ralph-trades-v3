-- Issue #721 — [pipeline-levels][P0] Schema foundation.
--
-- SCOPE (RE-SCOPED against live dora, 2026-06-20):
--   Issue #721 specified the full P0 schema foundation — winners L1 columns, the DB invariant
--   trigger, the guarded promotion-write function, the grandfathered cutover state, and the
--   archetype pooling columns. An OBSERVE diagnosis against the live `ralph` DB found that the
--   prior forward-test-verification-pipeline epic (#485/#492/#520/#530/#641) ALREADY shipped all
--   of it EXCEPT the three archetype-pooling columns on `live_strategies`:
--
--     * winners.edge_status / discovery_data_end / oos_trade_count / oos_expectancy / oos_ci_low
--         — ALL EXIST and are populated (edge_status 100%, dde ~99%, oos_* 54-61%).
--     * live_strategies_verification_guard_fn() + trg_live_strategies_verification_guard
--         — EXIST: the §4-req-2 cross-product invariant (role='live' AND is_enabled AND NOT
--           execution_verified → REJECT), the §4-req-3 legal-transition CASE, the §4-req-4
--           grandfather continuation+TTL, and the #520 identity pins. Flag-gated by
--           ft_pipeline_config.invariant_enforced (currently FALSE; flip deferred to the P5
--           cutover per the seed note and memory #492). [AC-4]
--     * promote_live_strategy() — EXISTS: pg_advisory_xact_lock, required scoped id-list (no
--           unscoped promotion), row-count cap (LEAST(p_max_rows,5), hard cap 10), TOCTOU-safe
--           re-assert inside the UPDATE predicate, edge_validated + execution_verified gates,
--           audited via trg_live_strategies_audit_upd. [AC-5 / §4 req 5-6]
--     * 'grandfathered' execution_status + begin_grandfather_verification() — EXIST. [§4 req 4]
--
--   The full re-scope rationale + the AC-4/5/8/10 already-satisfied evidence is in
--   docs/migrations/2026-06-20-pipeline-levels-p0-verification.md.
--
-- THIS MIGRATION (the genuine net-new gap, §12 item 5):
--   Adds the three per-seat archetype-pooling columns to live_strategies. They mirror the
--   columns on archetype_shadow_verdicts (text), where the shadow producer (#526/#528) already
--   populates archetype_key / archetype_status / inherited_status. These columns on
--   live_strategies are the destination the P2 archetype-pooling work (INHERITANCE_ENABLED flip)
--   will write to; until then they are INERT (NULL on every row) and consumed by nothing.
--
-- SAFETY (money-path table):
--   ADD COLUMN ... <type> with NO DEFAULT and nullable is a metadata-only catalog change on
--   PostgreSQL 11+ — no table rewrite, no full-table lock held for the scan, instant on a live
--   table. The columns are nullable and default NULL, so every existing live_strategies row is
--   unchanged and the executor / verification guard / audit triggers see no row-level change
--   (ADD COLUMN is DDL; it does not fire the BEFORE INSERT/UPDATE row triggers). No feature flag
--   is needed for inert storage columns — the enforcement flag (invariant_enforced) already
--   exists and governs the guard, not these columns.
--
-- IDEMPOTENT: ADD COLUMN IF NOT EXISTS. Re-runnable. Self-verifying: the final DO block is a
--   STRUCTURAL information_schema assertion (no row writes — per the money-path-migration
--   self-verify rule that a row-write probe can abort a prod apply on an unrelated constraint),
--   RAISEs loudly if any of the three columns is absent after the ADD.
--
-- NOT auto-applied by the PR that lands it. Apply on dora deliberately:
--   cat scripts/migrate_2026-06-20_live_strategies_archetype_columns.sql \
--     | ssh dora "PGPASSWORD=ralph psql -h localhost -U ralph -d ralph -f -"
--
-- SCHEMA SNAPSHOT: this adds three columns to live_strategies → the drift detector
--   (ralph-schema-snapshot-refresh.timer, issue #263) will alert unless the fixture
--   scripts/__tests__/fixtures/dora_schema_snapshot.txt is updated in the same PR. It is.

BEGIN;

-- ─────────────────────────────────────────────────────────────────────────
-- Archetype-pooling columns (§12 item 5 / §4 L2 table). Per-seat, text, nullable, inert
-- until the P2 archetype-pooling consumer is wired. Types mirror archetype_shadow_verdicts.
-- ─────────────────────────────────────────────────────────────────────────
ALTER TABLE live_strategies
  ADD COLUMN IF NOT EXISTS archetype_key    text,   -- pooling key: instrument_root|contract_scale|entry_mechanic|bracket_band
  ADD COLUMN IF NOT EXISTS archetype_status text,   -- per-seat archetype verdict: archetype_verified | archetype_unverified
  ADD COLUMN IF NOT EXISTS inherited_status text;   -- L2 inheritance state: not_inherited | inherited_from_archetype

-- ─────────────────────────────────────────────────────────────────────────
-- Structural self-verify (no row writes). RAISEs if any column is missing post-ADD.
-- ─────────────────────────────────────────────────────────────────────────
DO $$
DECLARE
    n_present INTEGER;
BEGIN
    -- Assert presence AND data_type='text' (not just the column name): IF NOT EXISTS would skip
    -- a re-add if a prior divergent run had created one of these as a non-text type, so a
    -- name-only COUNT could pass with the wrong type. Pinning data_type makes the self-verify
    -- airtight (Forge LOW, #721).
    SELECT COUNT(*) INTO n_present
    FROM information_schema.columns
    WHERE table_schema = 'public'
      AND table_name = 'live_strategies'
      AND column_name IN ('archetype_key', 'archetype_status', 'inherited_status')
      AND data_type = 'text';

    IF n_present <> 3 THEN
        RAISE EXCEPTION
          'migrate archetype columns: expected 3 text archetype columns on live_strategies, found % with the correct name+type — migration did not install cleanly', n_present;
    END IF;

    RAISE NOTICE 'migrate archetype columns: OK — archetype_key / archetype_status / inherited_status present on live_strategies (3/3)';
END $$;

COMMIT;
