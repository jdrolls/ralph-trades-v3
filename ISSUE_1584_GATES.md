# Issue #1584 — Alert Ledger Ownership Hardening Gate

## Scope

Correct the already-merged monitoring-only incident observer migration before production application. Live `ralph-live` shows `public.alert_fires` and `public.alert_fires_id_seq` are owned by runtime role `ralph`, so ordinary `REVOKE` statements cannot remove the owner's implicit destructive privileges.

This PR must not activate the observer timer or add any remediation authority.

## Ideal State Criteria

1. The owner-only migration transfers `public.alert_fires` and `public.alert_fires_id_seq` to `postgres` before runtime privilege revocation/grants.
2. The migration fails closed if the source ledger or sequence is missing or if the final owner is not `postgres`.
3. The production-shaped integration fixture begins with the table and sequence owned by `ralph`, then proves migration reapplication is idempotent.
4. After migration, `ralph` has only table `SELECT, INSERT` and sequence `USAGE`; `UPDATE`, `DELETE`, `TRUNCATE`, `REFERENCES`, `TRIGGER`, sequence `SELECT`, and sequence `UPDATE` are denied.
5. The real `notify.write_alert_fire()` insert/default-nextval path still works as `ralph`.
6. Existing monitoring-only incident observer tests and deployability checks pass.
7. Actual changed files equal the intended manifest; no observer activation, service enablement, model call, broker action, or remediation is introduced.

## Intended Files

- `scripts/migrate_2026-08-13_incident_observer.sql`
- `scripts/test_incident_observer_migration.py`
- `scripts/__tests__/incident_observer_unit_deployable.test.sh`

This gate file is temporary orchestration scaffolding and will not be included in the final PR.

## Verification

- `python3 scripts/test_incident_observer_migration.py`
- `bash scripts/__tests__/incident_observer_unit_deployable.test.sh`
- focused unit tests for alert envelope and observer
- `git diff --check`
- intended-file equality check before commit
