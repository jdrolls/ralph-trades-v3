# Money-path backup & isolated restore

Issue [#1707](https://github.com/jdrolls/ralph-trades-v3/issues/1707). Operator cheat sheet lives in [RUNBOOK.md](RUNBOOK.md) § Database Backup & Restore.

**Never restore a dump onto production Postgres (host port 5432, database `ralph`).** The only sanctioned restore is the isolated docker drill.

## What is backed up

Single source: `scripts/lib/money-path-backup-tables.sh` (`MONEY_PATH_BACKUP_TABLES`).

| Class | Contents |
|-------|----------|
| **irreplaceable** | Original 9 money-path tables plus newer execution, copy-path, capability/recovery, alerts, and small FK targets (`instruments`, `strategy_types`, `regimes`, `forward_test_config`) |
| **regenerable** (excluded) | `runs`, `optimizer_state`, `winner_fresh_trades`, `winner_score_history`, `winner_firm_scores`, `live_strategies_audit` |
| **excluded-large** | `nt_account_snapshots`, `nt_tick_heartbeats`, `live_bars` |

Inventory (read-only):

```bash
# On ralph-live the unit sets RALPH_DB_LOCAL=1. Off-box, pass it only when you
# intend a prod catalog read; otherwise a 5432 port refuses.
bash scripts/inventory-money-path-state.sh --out /tmp/mp-inventory.json
```

## Nightly dump (RPO = 24h)

`ralph-db-backup.timer` (daily 06:00 UTC on ralph-live) runs `scripts/backup-money-path-tables.sh`:

1. `sudo -n -u postgres pg_dump --strict-names --clean --if-exists --no-owner --no-privileges` of the sourced table list (gotcha #101 — `ralph` cannot LOCK owner-only capability/recovery tables)
2. Structural CREATE+COPY + completion-marker guard
3. JSON manifest with per-table `count(*)`
4. Schema-only dump via `sudo -n -u postgres pg_dump --schema-only --no-owner --no-privileges` (gotcha #101 — ralph cannot lock owner-only tables; no-owner so the isolated cluster does not need production roles)
5. Off-host copy of `ralph_moneypath_*.sql.gz` + matching `*.schema.sql.gz` + `*.manifest.json`

Artifacts: `backups/money-path/ralph_moneypath_<UTC>.{sql.gz,schema.sql.gz,manifest.json}` plus a sibling `.offhost` marker after a successful copy.

Success is journal-only. Failure pages CRITICAL via `scripts/notify.sh`.

## Off-host copy

Destination (provisioned, not committed): ralph-discovery `/root/ralph-backups/money-path`.

```
RALPH_BACKUP_OFFHOST_HOST=ralph-backup-offhost
RALPH_BACKUP_OFFHOST_USER=root
RALPH_BACKUP_OFFHOST_PATH=/root/ralph-backups/money-path
RALPH_BACKUP_OFFHOST_SSH_KEY=...   # optional IdentityFile
RALPH_BACKUP_OFFHOST_REQUIRED=1    # production: fail the backup if copy cannot run
```

Host unset + `REQUIRED=0` prints `SKIPPED` and exits 0 (dev/stub). Host unset + `REQUIRED=1` fails loud.

Remote retention deletes only `ralph_moneypath_*` older than `RALPH_BACKUP_RETENTION_DAYS` (default 30).

## Isolated restore drill (never prod)

`ralph-db-restore-drill.timer` (Sunday 07:00 UTC, after the 06:00 dump):

```bash
bash scripts/restore-money-path-drill.sh --from-latest-backup
# or explicitly:
bash scripts/restore-money-path-drill.sh --dump backups/money-path/ralph_moneypath_<UTC>.sql.gz
```

`--from-latest-backup` picks the newest data dump and **requires** a sibling `.offhost` marker unless `RALPH_RESTORE_REQUIRE_OFFHOST=0` (tests only).

The drill:

1. `docker run -d --name ralph-restore-drill-$$ -p 127.0.0.1::5432` `postgres:16` — published port **must not** be 5432
2. `createdb ralph_restore_drill` (never `ralph` on the live cluster)
3. Schema dump if present, then data with `session_replication_role=replica` (so `winners → runs` does not block; `runs` is regenerable/huge and not in the dump)
4. Per-table counts vs the manifest; intra-set FK orphan check; `pg_class` existence (ACL: `--no-owner` dumps have none)
5. JSON report: `rpo_seconds=86400`, `rto_seconds=<measured>`, `dump_path`, `offhost_source`, `row_counts`

Container is `docker rm -f`'d unless `--keep`. Dump paths under `/var/lib/postgresql` are refused.

**Manual recovery from an off-host copy** uses the same drill: scp the three artifacts onto a docker host and pass `--dump`. Do not pipe into live `psql`.

RTO is whatever the latest drill report recorded. RPO is the 24h daily logical dump.

## Why WAL is not enabled

Production `archive_mode` is `off`. Day-scale loss is the chosen bound (same as the original #585 nightly dump). Enabling WAL + `archive_command` + off-host WAL shipping is a separate operational project (disk, PITR runbooks, restore onto a new cluster). The PITR *equivalent* for irreplaceable state is: logical dump + off-host copy + isolated restore drill.

## Provider disk snapshots

```bash
bash scripts/check-provider-backup-coverage.sh
```

Records hostname / DMI vendor / cloud-init (if any), `SHOW archive_mode` only when `RALPH_DB_LOCAL=1`, and whether OVH/OpenStack CLI, `~/.ovh*`, or `OVH_*` env names exist (values never printed).

| `provider_snapshots` | Meaning |
|----------------------|---------|
| `configured` | A snapshot API call **succeeded** |
| `missing-on-box` | No credentials **and** archive_mode off/unknown — honest finding that coverage is missing **on this box** |
| `credentials-present-api-unconfirmed` | Creds/CLI exist but no successful API check — does **not** claim snapshots are absent at the provider |

## Failure signalling

| Event | Telegram |
|-------|----------|
| Dump / manifest / schema / required off-host failure | CRITICAL via `notify.sh` |
| Restore drill failure | CRITICAL |
| Success (dump or drill) | journal only |
