-- #1099 owner-only evidence for an exact guarded release and rollback.
-- No scheduled writer, grant of campaign authority, or capacity-ceiling change.
\set ON_ERROR_STOP on
SELECT set_config('release_drill.expected_cluster', :'expected_cluster', false);
SELECT set_config('release_drill.expected_database', :'expected_database', false);
BEGIN;
SET LOCAL lock_timeout='5s';
SET LOCAL statement_timeout='30s';
DO $$ BEGIN
 IF current_database() <> current_setting('release_drill.expected_database') OR current_user <> (SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname=current_database())
 OR (pg_control_system()).system_identifier::text <> current_setting('release_drill.expected_cluster') THEN
  RAISE EXCEPTION 'release-drill migration owner/cluster identity mismatch';
 END IF;
END $$;
CREATE TABLE evidence_velocity_release_drill_receipts (
 plan_id bigint PRIMARY KEY REFERENCES evidence_velocity_plans(id),
 recorded_at timestamptz NOT NULL DEFAULT now(),
 evidence jsonb NOT NULL CHECK(jsonb_typeof(evidence)='object')
);
CREATE FUNCTION validate_evidence_velocity_release_drill_receipt() RETURNS trigger
LANGUAGE plpgsql SET search_path=pg_catalog,public AS $$
DECLARE p public.evidence_velocity_plans%ROWTYPE; a public.evidence_velocity_applied_actions%ROWTYPE;
 m public.evidence_velocity_rollback_manifests%ROWTYPE; source public.evidence_velocity_plans%ROWTYPE;
 current_inventory jsonb; expected_after jsonb; account_name text; field text;
BEGIN
 IF TG_OP <> 'INSERT' THEN RAISE EXCEPTION 'release drill receipts are append-only'; END IF;
 SELECT * INTO STRICT p FROM public.evidence_velocity_plans WHERE id=NEW.plan_id;
 SELECT * INTO STRICT source FROM public.evidence_velocity_plans WHERE id=(p.body->'operator_release_drill'->>'source_plan_id')::bigint;
 IF p.mode<>'bounded_write' OR source.mode<>'observe' OR source.applied_at IS NOT NULL
 OR p.body-'operator_release_drill' IS DISTINCT FROM source.body
 OR p.input_as_of<>source.input_as_of THEN RAISE EXCEPTION 'drill must preserve observe source provenance'; END IF;
 SELECT * INTO STRICT a FROM public.evidence_velocity_applied_actions WHERE plan_id=p.id;
 SELECT * INTO STRICT m FROM public.evidence_velocity_rollback_manifests WHERE applied_action_id=a.id;
 IF a.action_kind<>'release_certified' OR a.rolled_back_at IS NULL OR m.rolled_back_at IS NULL
 OR a.old_live_strategy_id<>(p.body->'operator_release_drill'->>'seat')::int
 OR a.new_winner_id IS NOT NULL OR a.new_sim_account_id IS NOT NULL THEN RAISE EXCEPTION 'exact one-seat release/rollback absent'; END IF;
 IF NOT EXISTS(SELECT 1 FROM public.evidence_velocity_actions WHERE id=a.action_id AND applied_at IS NOT NULL AND rolled_back_at IS NOT NULL)
 OR NOT EXISTS(SELECT 1 FROM public.live_strategies s WHERE s.id=a.old_live_strategy_id AND to_jsonb(s)-'updated_at'=(m.before_state->'old_live')-'updated_at')
 OR NOT EXISTS(SELECT 1 FROM public.forward_test_bench b WHERE b.id=(m.before_state->'old_bench'->>'id')::int AND to_jsonb(b)=m.before_state->'old_bench')
 THEN RAISE EXCEPTION 'original ledger state not restored'; END IF;
 PERFORM public.assert_evidence_velocity_audit();
 SELECT COALESCE(jsonb_agg(jsonb_build_object('id',s.id,'winner_id',s.winner_id::text,'sim_account_id',s.sim_account_id,'role',s.role) ORDER BY s.id),'[]')
 INTO current_inventory FROM public.live_strategies s WHERE s.is_enabled;
 SELECT COALESCE(jsonb_agg(x ORDER BY (x->>'id')::int),'[]') INTO expected_after
 FROM jsonb_array_elements(current_inventory) x WHERE (x->>'id')::int<>a.old_live_strategy_id;
 IF current_inventory IS DISTINCT FROM p.body->'operator_release_drill'->'baseline_inventory'
 OR current_inventory IS DISTINCT FROM NEW.evidence->'baseline_inventory'
 OR current_inventory IS DISTINCT FROM NEW.evidence->'restored'->'inventory'
 OR expected_after IS DISTINCT FROM NEW.evidence->'released_inventory'
 OR jsonb_array_length(expected_after)<>jsonb_array_length(current_inventory)-1
 THEN RAISE EXCEPTION 'non-expanding inventory proof failed'; END IF;
 IF (SELECT count(*) FROM public.campaign_activation_modes)<>10
 OR EXISTS(SELECT 1 FROM public.campaign_activation_modes WHERE enabled IS DISTINCT FROM (stage<=2))
 OR (SELECT paused FROM public.campaign_activation_controller_state WHERE singleton) IS DISTINCT FROM false
 THEN RAISE EXCEPTION 'observe activation baseline not restored'; END IF;
 IF NOT EXISTS(SELECT 1 FROM public.campaign_activation_transitions en JOIN public.campaign_activation_transitions de ON de.rolled_back_from=en.id
 WHERE en.id=(NEW.evidence->'enable_transition'->>'transition_id')::bigint AND de.id=(NEW.evidence->'disable_transition'->>'transition_id')::bigint
 AND en.mode='controller_bounded_write' AND en.previous_enabled=false AND en.new_enabled=true
 AND de.mode=en.mode AND de.previous_enabled=true AND de.new_enabled=false
 AND en.transitioned_at=de.transitioned_at AND en.actor=p.body->'operator_release_drill'->>'actor')
 THEN RAISE EXCEPTION 'transaction-local authority receipt pair absent'; END IF;
 SELECT COALESCE(sa.broker_account_name,sa.name) INTO account_name FROM public.sim_accounts sa WHERE sa.id=a.old_sim_account_id;
 IF NEW.evidence->>'scope'='transactional-release-restore' THEN
  IF a.applied_at IS DISTINCT FROM a.rolled_back_at
  OR NEW.evidence->'exposed_inventory_delta' IS DISTINCT FROM '0'::jsonb
  OR NEW.evidence->'new_orders' IS DISTINCT FROM '0'::jsonb
  OR NEW.evidence->>'executor_observation' IS DISTINCT FROM 'no committed configuration transition'
  OR NEW.evidence->'broker_before'->'positions' IS DISTINCT FROM '0'::jsonb
  OR NEW.evidence->'broker_restored'->'positions' IS DISTINCT FROM '0'::jsonb
  OR jsonb_typeof(NEW.evidence->'broker_before'->'pending') IS DISTINCT FROM 'array'
  OR NEW.evidence->'broker_before'->'pending' IS DISTINCT FROM NEW.evidence->'broker_restored'->'pending'
  THEN RAISE EXCEPTION 'atomic production transaction/broker preservation proof absent'; END IF;
  FOREACH field IN ARRAY ARRAY['broker_before','broker_restored'] LOOP
   IF NEW.evidence->field->>'account' IS DISTINCT FROM account_name
   OR NEW.evidence->field->'working_orders' IS DISTINCT FROM to_jsonb(jsonb_array_length(NEW.evidence->field->'pending'))
   OR EXISTS(SELECT 1 FROM jsonb_array_elements(NEW.evidence->field->'pending') o
     WHERE jsonb_typeof(o->'id') IS DISTINCT FROM 'string'
        OR jsonb_typeof(o->'instrument') IS DISTINCT FROM 'string'
        OR jsonb_typeof(o->'state') IS DISTINCT FROM 'string'
        OR jsonb_typeof(o->'quantity') IS DISTINCT FROM 'number'
        OR jsonb_typeof(o->'filled') IS DISTINCT FROM 'number')
   THEN RAISE EXCEPTION 'atomic broker account/order inventory proof invalid'; END IF;
  END LOOP;
 ELSE
 IF jsonb_typeof(NEW.evidence->'executor_removed') IS DISTINCT FROM 'array'
 OR jsonb_array_length(NEW.evidence->'executor_removed')<>2
 OR jsonb_typeof(NEW.evidence->'executor_restored') IS DISTINCT FROM 'array'
 OR jsonb_array_length(NEW.evidence->'executor_restored')<>2
 THEN RAISE EXCEPTION 'owner-observed completed executor reload evidence absent'; END IF;
 IF jsonb_typeof(NEW.evidence->'executor_removed'->0) IS DISTINCT FROM 'string'
 OR jsonb_typeof(NEW.evidence->'executor_removed'->1) IS DISTINCT FROM 'string'
 OR jsonb_typeof(NEW.evidence->'executor_restored'->0) IS DISTINCT FROM 'string'
 OR jsonb_typeof(NEW.evidence->'executor_restored'->1) IS DISTINCT FROM 'string'
 OR NEW.evidence->>'scope' IS DISTINCT FROM 'one-seat-release-restore'
 OR NEW.evidence->'new_orders' IS DISTINCT FROM '0'::jsonb
 OR (NEW.evidence->'executor_removed'->>0) !~ ('removed=\['||a.old_live_strategy_id||'\]')
 OR (NEW.evidence->'executor_restored'->>0) !~ ('added=\['||a.old_live_strategy_id||'\]')
 OR (NEW.evidence->'executor_removed'->>1) NOT LIKE '%strategies_reloaded:%'
 OR (NEW.evidence->'executor_restored'->>1) NOT LIKE '%strategies_reloaded:%'
 THEN RAISE EXCEPTION 'exact configuration canary evidence absent'; END IF;
 SELECT COALESCE(sa.broker_account_name,sa.name) INTO account_name FROM public.sim_accounts sa WHERE sa.id=a.old_sim_account_id;
 FOREACH field IN ARRAY ARRAY['broker_after_release','broker_restored'] LOOP
  IF NEW.evidence->field->'positions' IS DISTINCT FROM '0'::jsonb
  OR NEW.evidence->field->'working_orders' IS DISTINCT FROM '0'::jsonb
  OR NEW.evidence->field->>'account' IS DISTINCT FROM account_name
  THEN RAISE EXCEPTION 'broker flat/zero-working proof absent'; END IF;
 END LOOP;
 END IF;
 RETURN NEW;
END $$;
CREATE TRIGGER evidence_velocity_release_drill_receipt_guard BEFORE INSERT OR UPDATE OR DELETE ON evidence_velocity_release_drill_receipts
 FOR EACH ROW EXECUTE FUNCTION validate_evidence_velocity_release_drill_receipt();
REVOKE ALL ON evidence_velocity_release_drill_receipts FROM PUBLIC,ralph;
REVOKE ALL ON FUNCTION validate_evidence_velocity_release_drill_receipt() FROM PUBLIC,ralph;
GRANT SELECT ON evidence_velocity_release_drill_receipts TO ralph;
-- Preserve all drills in the original ledger. Only owner-certified, fully restored
-- drills are excluded from daily-cycle accounting; incomplete attempts still block.
CREATE VIEW evidence_velocity_daily_plans AS SELECT p.* FROM evidence_velocity_plans p
 WHERE NOT EXISTS(SELECT 1 FROM evidence_velocity_release_drill_receipts r WHERE r.plan_id=p.id);
REVOKE ALL ON evidence_velocity_daily_plans FROM PUBLIC;
GRANT SELECT ON evidence_velocity_daily_plans TO ralph;
GRANT SELECT ON evidence_velocity_daily_plans TO :"reader_role";
COMMIT;
