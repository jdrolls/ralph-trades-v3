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
is available. The ordinary CLI path delegates to the same activation core as
the dashboard. `--replace` is required to replace an occupied execution slot;
it retains its explicit incumbent-disable workflow and still fails closed for
open positions or pending orders. New CLI assignments use one contract, matching
the prior executor default; research run sizing is never inherited. Existing
configured assignment sizing is retained and the standard CLI receipt reports
`contractSize`. Configure a different live size explicitly before activation.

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

## Dashboard fast activation (#1986)

For a purchased account that is already configured at the broker and in the
Apex Copier, use **Prop Farm → Register & activate account**. It makes one
attended, authenticated request that either registers the new account or links
a specifically selected existing account, then creates/reconciles its Ralph
assignment and waits briefly for the executor's *exact* configuration receipt.

The modal does **not** buy an eval, configure broker credentials, change
CrossTrade, wire the Copier, or place a trade. Those remain external
prerequisites. Before it commits, Ralph verifies the exact Copier
master/instrument/follower route, lifecycle, slot, stop-floor, risk-breaker,
and eligibility controls. A normalized firm/account-name collision is returned
as a conflict; select the existing account explicitly rather than silently
reusing a purchase.

Normal activation is the default and requires strict eligibility. The distinct
**operator-direct** path requires an explicit reason and confirmation. It can
only acknowledge SQL-classified evidence/lifecycle gates; it cannot waive
Copier topology, lifecycle, risk, stop-floor, exposure, execution-slot, broker,
or unclassified policy gates. The browser never supplies gate codes, actor
identity, or an execution route.

The receipt is authoritative only when it says `loaded`. `waiting_for_executor`
or `ack_timeout` means the transaction committed but the executor has not yet
acknowledged the exact assignment/fingerprint/revision; the modal replays the immutable request through the same receipt checks. Each
check requires a new database-timed observation and verifies current enablement,
entry eligibility, operation identity, revision, and fingerprint. `committed`
is historical; `enabled` reports current verified enablement, or `null` when
a receipt read fails. Unknown enablement must never be interpreted as off. A superseded or
disabled operation never reports loaded.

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
invalidate the grant. Inspect and explicitly disable a stale assignment before
reactivating it. CLI retries of an enabled assignment reuse its stored request;
a later disabled generation gets a new key. New Apex accounts persist their
EOD/intraday trail type, and every Apex follower must have a known trail type
before risk derivation. Adding or reattributing a follower requires other enabled
strategies on that master to be disabled first.

## Rollout and rollback

Apply `scripts/migrate_2026-09-17_1963_operator_direct.sql`,
`scripts/migrate_2026-09-21_1943_assignment_authorization_runtime_grants.sql`
(with `-v runtime_role=ralph`), and
`scripts/migrate_2026-09-22_1986_pfa_normalized_identity.sql` as the database
owner before deploying the API or exposing the dashboard control. The ACL
repair restores the runtime's append-only authorization/audit write surface;
the identity migration fails loudly on historical normalized duplicates. These
migrations create no enabled assignments. They preserve historical
`ordinary_override` semantics and keep SQL taxonomy as the sole direct-gate
authority.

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
