-- #1148: `research_cap` distinguishes a deployable-priority displacement from
-- genuine exhausted account capacity in the immutable allocator projection.
BEGIN;

ALTER TABLE evidence_velocity_target_allocations
  DROP CONSTRAINT IF EXISTS evidence_velocity_target_allocations_blocker_known_check;
ALTER TABLE evidence_velocity_target_allocations
  ADD CONSTRAINT evidence_velocity_target_allocations_blocker_known_check
  CHECK (blocker IS NULL OR blocker IN ('candidate_supply','capacity','research_cap','firm_legality','instrument_legality',
    'session_legality','roll_legality','stop_legality','enrollment_legality','zero_valid_candidate',
    'edge_legality','inherited_same_fingerprint','certified_exact','blocked_data'));

ALTER TABLE evidence_velocity_target_blockers
  DROP CONSTRAINT IF EXISTS evidence_velocity_target_blockers_blocker_known_check;
ALTER TABLE evidence_velocity_target_blockers
  ADD CONSTRAINT evidence_velocity_target_blockers_blocker_known_check
  CHECK (blocker IN ('candidate_supply','capacity','research_cap','firm_legality','instrument_legality',
    'session_legality','roll_legality','stop_legality','enrollment_legality','zero_valid_candidate',
    'edge_legality','inherited_same_fingerprint','certified_exact','blocked_data'));

COMMIT;
