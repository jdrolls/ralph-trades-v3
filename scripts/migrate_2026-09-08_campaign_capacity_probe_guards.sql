-- #1100: short-lived simulation probe ownership; no strategy/account activation.
-- Apply as table owner on ralph-live. Existing copy-path leases remain unchanged.
BEGIN;
SET LOCAL lock_timeout = '3s';
SET LOCAL statement_timeout = '30s';
DO $$ BEGIN
  IF to_regclass('public.copy_path_canary_leases') IS NULL THEN
    RAISE EXCEPTION 'existing bounded canary lease migration is required';
  END IF;
END $$;

CREATE OR REPLACE FUNCTION public.guard_campaign_capacity_probe_assignment()
RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog, public AS $$
DECLARE account_ids bigint[]; account_row record;
BEGIN
  IF TG_OP='UPDATE' THEN
    -- State/exit persistence and risk-reducing disable remain available.
    IF NEW.sim_account_id IS NOT DISTINCT FROM OLD.sim_account_id
       AND NEW.winner_id IS NOT DISTINCT FROM OLD.winner_id
       AND NEW.role IS NOT DISTINCT FROM OLD.role
       AND NEW.executor_revision IS NOT DISTINCT FROM OLD.executor_revision
       AND (NEW.is_enabled IS NOT DISTINCT FROM OLD.is_enabled OR NEW.is_enabled=false) THEN
      RETURN NEW;
    END IF;
    account_ids := ARRAY[OLD.sim_account_id,NEW.sim_account_id];
  ELSE
    IF NEW.is_enabled=false THEN RETURN NEW; END IF;
    account_ids := ARRAY[NEW.sim_account_id];
  END IF;
  -- Same ordered parent locks as the probe's lease acquisition. Regular executor
  -- state updates take the fast path above and never wait for a probe to finish.
  FOR account_row IN
    SELECT id,COALESCE(broker_account_name,name) AS account FROM public.sim_accounts
    WHERE id=ANY(account_ids) ORDER BY id FOR UPDATE
  LOOP
    IF account_row.account ~ '^SimRalph-[0-9]+$' AND EXISTS (
      SELECT 1 FROM public.copy_path_canary_leases
      WHERE account=account_row.account AND run_id LIKE 'capacity-probe:%'
        AND released_at IS NULL AND expires_at>clock_timestamp()
    ) THEN RAISE EXCEPTION 'account % has active capacity probe ownership',account_row.id; END IF;
  END LOOP;
  RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS campaign_capacity_probe_assignment_guard ON public.live_strategies;
CREATE TRIGGER campaign_capacity_probe_assignment_guard
  BEFORE INSERT OR UPDATE OF sim_account_id,winner_id,role,is_enabled,executor_revision ON public.live_strategies
  FOR EACH ROW EXECUTE FUNCTION public.guard_campaign_capacity_probe_assignment();

CREATE OR REPLACE FUNCTION public.guard_campaign_capacity_probe_account()
RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog, public AS $$
BEGIN
  IF NEW.name IS NOT DISTINCT FROM OLD.name
     AND NEW.broker_account_name IS NOT DISTINCT FROM OLD.broker_account_name
     AND NEW.role IS NOT DISTINCT FROM OLD.role
     AND (NEW.is_active IS NOT DISTINCT FROM OLD.is_active OR NEW.is_active=false) THEN
    RETURN NEW;
  END IF;
  IF COALESCE(OLD.broker_account_name,OLD.name) ~ '^SimRalph-[0-9]+$' AND EXISTS (
    SELECT 1 FROM public.copy_path_canary_leases
    WHERE account=COALESCE(OLD.broker_account_name,OLD.name) AND run_id LIKE 'capacity-probe:%'
      AND released_at IS NULL AND expires_at>clock_timestamp()
  ) THEN RAISE EXCEPTION 'account % has active capacity probe ownership',OLD.id; END IF;
  RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS campaign_capacity_probe_account_guard ON public.sim_accounts;
CREATE TRIGGER campaign_capacity_probe_account_guard
  BEFORE UPDATE OF name,broker_account_name,role,is_active ON public.sim_accounts
  FOR EACH ROW EXECUTE FUNCTION public.guard_campaign_capacity_probe_account();
COMMIT;
