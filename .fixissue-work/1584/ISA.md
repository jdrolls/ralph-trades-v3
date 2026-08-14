# Issue #1584 — Monitoring-Only Remediation Contract

## Goal

Add the shared remediation planning contract and dispatcher-boundary scenario harness after the live monitoring observer foundation, without granting operational authority.

## Ideal State Criteria

1. Exact validated `remediation_class` dispatch supports NinjaTrader recovery, stale-tick recovery, copier repair, and failed-order/failed-close recovery.
2. Unknown or invalid classes fail closed; no prose, alert type, or details infer a handler.
3. Pure deterministic request/proposal/step/verification/result contracts produce stable incident-scoped idempotency keys.
4. Immediate intake and checkpoint replay use one dispatch seam and converge idempotently.
5. Proposals persist in existing attempt JSON; route records stay monitoring-only and `executed=false`.
6. Safety constraints prohibit Windows reboot, restart-only feed verification, real-follower canary execution, blind resend, increased exposure, and scoped treatment of global cancel.
7. Scenario tests cover all four classes, unknown suppression, duplicates, multiple observations, and zero operational calls.
8. PostgreSQL integration proves supported/suppressed persistence, stable keys, unchanged constraints/privileges, and empty lease/escalation tables.
9. No schema, grant, systemd, notification, model, broker, SSH, Windows, copier, GitHub, deploy, or executor changes.
10. Final changed-file set equals the six-file intended manifest and all focused/regression gates pass.

## Intended Files

- `scripts/incident_remediation.py` (create)
- `scripts/incident_observer.py` (modify)
- `scripts/__tests__/test_incident_remediation_scenarios.py` (create)
- `scripts/__tests__/test_incident_observer.py` (modify)
- `scripts/fixtures/incident_remediation_scenarios.json` (create)
- `scripts/test_incident_observer_migration.py` (modify)

## Test Strategy

```bash
engine/.venv/bin/python3 -m pytest -q scripts/__tests__/test_incident_remediation_scenarios.py scripts/__tests__/test_incident_observer.py scripts/__tests__/test_alert_envelope.py scripts/__tests__/test_incident_observer_preflight.py
python3 scripts/test_incident_observer_migration.py
python3 -m py_compile scripts/incident_remediation.py scripts/incident_observer.py scripts/__tests__/test_incident_remediation_scenarios.py scripts/__tests__/test_incident_observer.py scripts/test_incident_observer_migration.py
bash scripts/__tests__/incident_observer_unit_deployable.test.sh
bash scripts/__tests__/autodeploy_stub.test.sh
bash scripts/check-units-manifest.sh
bash scripts/__tests__/check_units_manifest_hermetic.test.sh
git diff --check
```

## Decisions

- Monitoring-only proposals are evidence, never action authorization.
- Existing schema is sufficient; no migration or privilege widening in this slice.
- Existing operational recovery seams remain unreachable and are represented only by declarative constraints/evidence requirements.
- The acceptance gates in this file are read-only for the producer.
