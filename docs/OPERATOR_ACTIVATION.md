# Direct Operator Activation

Issue #1963 adds an attended, assignment-scoped deployment command for an
operator's explicit strategy/master/follower instruction. It is separate from
FindStrategy and ordinary dashboard activation: research and certification
states remain truthful warnings, while independent money-path protections
remain enforced.

## Natural-language grammar

Translate an instruction of the form:

> Activate `<strategy name or UUID>` on `<sim master>` copying to
> `<broker follower>` at `<firm>`.

into this command on `ralph-live`:

```bash
cd ~/live/ralph-trades-v3
~/.bun/bin/bun scripts/operator-activate.ts \
  --strategy "Solar Warrior-6261" \
  --master "SimCT-Apex-4" \
  --follower "APEX2573690000065" \
  --firm apex \
  --authorize \
  --reason "Explicit operator deployment request"
```

`--authorize` is mandatory. The actor defaults to the local OS user and host;
use `--actor` or `RALPH_OPERATOR_ACTOR` when a stronger attributable identity
is available. `--replace` is required to replace an occupied execution slot,
and replacement still fails closed for open positions or pending orders.

The named master and follower must already exist in the live account inventory.
That inventory is authoritative for account size, lifecycle, drawdown type, and
risk defaults; the CLI will not guess those money-path fields from an account
name. It creates a missing `live_strategies` assignment and reconciles an
existing follower's unambiguous strategy/instrument binding. A missing or
ambiguous account is an explicit input-resolution error.

The command resolves exact, case-insensitive names, verifies the current
NinjaTrader Copier master/contract/follower route before taking database
locks, writes the configuration-bound `operator_direct` authorization in one
transaction, enables the assignment, and waits for the executor's exact
configuration/revision acknowledgement. Polling is bounded to 59 seconds;
the default is 45 seconds.

## Result contract

The command prints exactly one JSON object and exits zero only for `activated`
or `activated_with_warnings`. Other verdicts are `input_error`,
`blocked_operational`, and `timeout`. Always inspect:

- `enabled`, assignment/account IDs, authorization revision, and resolved route;
- `runtimeAcknowledged` before treating the deployment as loaded;
- `warnings` for unchanged research/certification evidence;
- `operationalState` and `nextAction` for runtime dependencies or controls.

Evidence warnings do not rewrite `winners.edge_status`, assignment eligibility,
or execution certification. Active-master validity, exact Copier topology,
account lifecycle, execution-slot collision, risk limits, stop floors, and all
executor pre-dispatch/risk/broker gates remain independent and non-waivable.
Follower lifecycle and other fingerprinted configuration changes automatically
invalidate the grant; rerun the command after reviewing an expected lifecycle
transition.

## Rollout and rollback

Apply `scripts/migrate_2026-09-17_1963_operator_direct.sql` as the database
owner before deploying the API or using the CLI. The migration adds no grants
or enabled assignments. It preserves the historical `ordinary_override`
semantics and makes the database taxonomy the single gate authority.

For rollback, stop new direct activations, revoke the exact authorization with
the authenticated assignment authorization-revoke endpoint, and disable the
assignment through the normal authenticated assignment-disable endpoint when
there is no open exposure. Never delete authorization or operator-event rows;
they are the immutable audit history. Disabling/revoking stops fresh entries
but is not an emergency flatten operation.

`--copier-xml-file` exists only for isolated fixtures/canaries. Normal live use
must read the supported NinjaTrader deployment surface. This command is not a
timer, service, or unattended production writer, and it does not alter a deploy
trigger.
