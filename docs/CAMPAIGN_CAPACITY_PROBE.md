# Manual campaign capacity probe (#1100)

The capacity sampler counts actual NinjaTrader fills in fixed four-minute buckets.
An idle configured account is not capacity evidence. This manual probe supplies
bounded, native MES bracket traffic on existing numbered simulation accounts so
that the unchanged sampler can measure the observed ceiling. It does not activate
campaign modes or replace the staged allocator/canary/rollback acceptance drill.

Deploy the reviewed, merged source on **ralph-live only**. Apply
`scripts/migrate_2026-09-08_campaign_capacity_probe_guards.sql` as the table owner
using the canonical owner connection after verifying database identity. The
migration installs two simulation-account assignment guards; it adds no grants,
account provisioning, unattended job, or deploy trigger. Runtime writes from the
manual CLI are confined to exact short-lived `copy_path_canary_leases` rows.

Run from the deployed engine directory so its existing `.env` is loaded:

```bash
cd ~/live/ralph-trades-v3/engine
.venv/bin/python ../scripts/campaign_capacity_probe.py --size 1 --output /tmp/capacity-plan-1.json
.venv/bin/python ../scripts/campaign_capacity_probe.py --size 1 --execute --output /tmp/capacity-run-1.json
```

Only after a passing one-account report, repeat planning/execution at 10 accounts;
only after that passes, repeat at the current enabled-seat demand (initially 90,
maximum 100). Schedule the full dispatch away from a four-minute bucket boundary
so the actual fills fit one bucket. No threshold or account count is changed.
The CLI submits at most four requests concurrently, one MES contract per account,
with ten-tick native TP and SL, a 90-second dispatch deadline, and no unknown-outcome
retry. CrossTrade account inventory must agree with the DB and report Enabled.
A cohort account must have bench role and no enabled ES/MES, non-bench, or canary
actor. Existing attended canary pilots are excluded.
Copier masters and enabled followers are excluded; only explicitly disabled
follower slots are accepted. Other instruments on these accounts keep running.

A passing report requires native marker-to-order-to-fill correlation within two
seconds, both protective orders with matching OCO and prices, unchanged copier
and roster, an exact native round trip per account, and two empty MES broker-book
reads. The report records source SHA, watermarks, exact cohort and native IDs.
After the run, use the existing capacity measurement service and independent
reverse-check producer to record and adjudicate the real evidence. A passing
probe alone does not mean capacity or campaign activation has passed.

Every possibly submitted account is saved to the report before its request. On
failure, submission stops and in-flight tasks settle before exact-MES cleanup.
Cleanup uses `closeposition` and account-and-instrument-scoped `cancelorders`.
It never calls the misleading `cancel_all_orders` helper, which is global.
The scoped command follows the [CrossTrade command reference](https://crosstrade.io/docs/webhooks/examples-and-use-cases). Unknown native entry outcomes or failed
cleanup retain the probe's leases until their bounded ten-minute expiry; the
report cannot claim success. Risk-reducing disables and executor state/exit
persistence stay available under a lease. Assignment, re-enable, or account
identity changes are blocked until release/expiry.

A process kill, host loss, or network ambiguity may prevent cleanup. Inspect the
saved cohort and broker/native evidence and close/cancel **only its MES contract**
through the existing exact-instrument operator path. Confirm no delayed entry and
flat/zero orders before retrying. Lease expiry is not proof of a flat book. Never
clear unrelated canary ownership, flatten another instrument, send orders to a
funded/master account, or classify probe fills as strategy-fidelity evidence.
