# Issue #2022 — Activation Contract

**Status:** owner-directed activation doctrine. This document describes the intended behavior after the approved implementation is deployed; it is not evidence of a live change.

## Contract

When a strategy is **enabled and authorized**, the executor submits its configured signal with its selected quantity, bracket/stop, and session and position logic. Preserve broker truth and the strategy's selected parameters in telemetry and operator surfaces.

The only intentional lifecycle stops are:

1. configured graduation or payout;
2. a positive configured per-seat daily-loss limit; and
3. an explicit operator disable.

`max_positions`, CME maintenance windows, and configured session gates remain strategy or market mechanics. They are not lifecycle risk vetoes.

## Diagnostics do not independently reject an order

The following remain observable diagnostics, alerts, and operator inputs, but do not independently reject a configured order under #2022:

- the internal firm-floor 2× cushion;
- the Apex intraday dispatch buffer;
- maxDD auto-disable;
- unloaded balance or snapshot-freshness vetoes; and
- internal `instrument_sl_floor` activation refusal.

If account telemetry is missing or stale, report that state distinctly. Do not invent equity, and do not represent missing or stale telemetry as sizing. Actual broker or exchange rejection remains visible; this contract does not bypass broker, exchange, firm, or venue restrictions.

## Scope boundary

Copy-route containment is a companion issue and is out of scope for #2022. This contract governs activation and order submission only; it does not redefine copy-route controls.

## Database and rollout boundary

The #1226 DB trigger is removed only by the separate forward migration:

`scripts/migrate_2026-09-25_2022_activation_contract.sql`

**Before merging or deploying the code, the production migration must be separately authorized and endpoint-verified on the intended production application DB connection.** This ordering is mandatory because merging can auto-deploy. Keep the draft PR unmergeable until that completed migration step has been independently evidenced. There is no code-first window: autodeploy never applies DDL.

Before any separately authorized DDL, observe `SELECT current_database(), inet_server_port()` at the intended endpoint. The migration drops only the legacy #1226 trigger; it leaves the trigger function and all existing data intact. Do not alter the historical migration, run fixture DDL against shared or production databases, or infer approval to execute this migration from this document.

Until the code merge, the old API behavior remains in effect. This document records required procedure only; it does not claim that the migration, merge, deployment, or rollout has occurred.

Approved autodeploy pulls code, verifies the SHA, and gates a money-path queue/restart when safe; it may return queued exit `42` and does not apply SQL migrations. After activation, verify both the deployed revision and the actual runtime before declaring success.

## Operator checklist

- Confirm the strategy is enabled and authorized.
- Confirm configured signal, quantity, bracket/stop, and session/position mechanics are selected as intended.
- Treat missing or stale telemetry as a distinct operational condition, not an inferred balance.
- Investigate visible broker/exchange rejections at their source.
- Require deployed-SHA and runtime evidence before declaring activation live.

## Related records

- [13-FIRM-RISK-GATE.md](13-FIRM-RISK-GATE.md) is a historical, unimplemented 2026-05 design superseded for activation behavior.
- [1336-sl-floor-audit.md](1336-sl-floor-audit.md) retains bar-noise and broker stop-through observations as evidence, not an activation veto.
