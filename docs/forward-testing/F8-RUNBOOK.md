# F8 Runbook — Sim Account Provisioning for Forward-Test Bench

**Status:** Awaiting Jonathan-manual NT provisioning step.
**Scope:** PRD §7.2 — agent cannot create NinjaTrader sim accounts; this runbook closes the manual gap.
**Satisfies design ISA:** ISC-22, 48.

---

## Current State (probed 2026-05-15)

- `sim_accounts` table contains 20 `SimRalph-N` rows (N ∈ 1..20) plus `SimRalph-test`.
- After F1 migration: all 20 carry `role = 'bench'`; `SimRalph-test` carries `role = 'test'`.
- PRD §7.2 calls for **30 total bench seats** to support 6 firms × 5 seats each → **provision SimRalph-21..30** (10 new accounts).
- Of the existing 20, **11 are actively trading sim (`live_strategies.is_enabled=true`)**: SimRalph-1, 3, 4, 5, 6, 7, 8, 9, 10, 11, 20. The remaining 9 (SimRalph-2, 12, 13, 14, 15, 16, 17, 18, 19) are dark — these need heartbeat investigation per design ISA ISC-48.

---

## Jonathan's Steps (operational, ~3–4h)

1. **Open NinjaTrader 8 on `nt-windows` (Tailscale `100.70.48.95`).**
2. **Connections → Simulator → Account → New** → create 10 new sim accounts:
   - `SimRalph-21`
   - `SimRalph-22`
   - `SimRalph-23`
   - `SimRalph-24`
   - `SimRalph-25`
   - `SimRalph-26`
   - `SimRalph-27`
   - `SimRalph-28`
   - `SimRalph-29`
   - `SimRalph-30`
3. **For each new account, NinjaTrader will assign a `tradovate_account_id`.** Record it.
4. **Configure CrossTrade pipe per existing convention** (reuse the runbook used for `SimCT-{firm}-N` masters — Jonathan already has this).
5. **Hand back a CSV** to the agent in this shape:
   ```csv
   name,tradovate_account_id,broker_account_name
   SimRalph-21,<NT-assigned-id>,<broker name if any>
   SimRalph-22,<NT-assigned-id>,...
   ...
   SimRalph-30,<NT-assigned-id>,...
   ```

---

## Agent Steps (programmatic, ~30 min)

1. **Receive CSV from Jonathan** (paste into chat or save to `~/live/ralph-trades-v3/docs/forward-testing/F8-seed-input.csv`).
2. **Render `seed_bench_accounts.sql`** by substituting CSV rows into `~/live/ralph-trades-v3/scripts/seed_bench_accounts.sql.template`.
3. **Verify locally with `--dry-run`** (psql `BEGIN; ... ROLLBACK;`).
4. **Apply to dora prod DB:** `ssh dora 'PGPASSWORD=ralph psql -h localhost -U ralph -d ralph -f /tmp/seed_bench_accounts.sql'`.
5. **Verify post-insert:**
   ```bash
   ssh dora "PGPASSWORD=ralph psql -h localhost -U ralph -d ralph -c \"
     SELECT id, name, role, is_active, tradovate_account_id
     FROM sim_accounts
     WHERE name LIKE 'SimRalph-2_' OR name = 'SimRalph-30'
     ORDER BY id;\""
   ```
   Expected: 10 new rows, role='bench', is_active=true, tradovate_account_id populated.
6. **Enroll one low-friction donchian-CL strategy on each new seat** with `is_enabled=true` — heartbeat probe (ISC-48).
7. **Schedule a follow-up task at T+24h:**
   ```
   bun ~/.claude/PAI/Tools/ScheduleWakeup.ts \
     --delaySeconds 86400 \
     --prompt "Re-enter forward-testing-impl ISA; verify 24h heartbeat per ISC-48"
   ```
8. **At T+24h:** for each new seat, verify ≥1 fill in `nt_executions` AND zero `orphan_quarantined_at`. Record outcomes in `bench-seed-log.md`. Heartbeat-fail seats: flip `sim_accounts.role` from `bench` to `retired` and Telegram-alert Jonathan.

---

## Hard Stop

If heartbeat probe FAILS on ≥3 of 10 new seats: STOP F8 immediately, do NOT proceed to F2 enrollment, surface to Jonathan — possible CrossTrade pipe or NT API issue per PRD §7.2.

---

## Heartbeat Probe — Triple-Source (Advisor-hardening, 2026-05-15)

**Per `feedback_verify_columns_against_fills.md`: never trust a single column to declare a seat alive.** The probe at T+24h MUST hit three sources and all three must agree:

1. **`sim_accounts`** — row exists, `role='bench'`, `is_active=true`, `tradovate_account_id` matches the CSV Jonathan submitted (NOT a placeholder).
2. **`nt_heartbeats`** (if exists) OR `nt_executions.executed_at` — a fill or heartbeat in the last 5 minutes, **timestamps explicitly compared `AT TIME ZONE 'UTC'`** (don't trust session TZ).
3. **`live_positions` OR `nt_executions`** — at least one row since `enrolled_at` (a sim master with a strategy enabled but ZERO fills is functionally dark, even if heartbeats are flowing).

**Probe SQL template (run per new seat).** Verified live 2026-05-15: `nt_executions` keys by `account TEXT` (not `sim_account_id`), and `received_at` is `TIMESTAMP WITH TIME ZONE` — both timestamps are TIMESTAMPTZ so direct comparison is correct (no `AT TIME ZONE` strip/convert).

```sql
WITH probe AS (
    SELECT
        sa.id, sa.name, sa.role, sa.is_active, sa.tradovate_account_id,
        (SELECT MAX(received_at) FROM nt_executions ne
           WHERE ne.account = sa.tradovate_account_id)              AS last_fill,
        (SELECT COUNT(*) FROM nt_executions ne
           WHERE ne.account = sa.tradovate_account_id)              AS total_fills,
        (SELECT COUNT(*) FROM live_strategies ls
           WHERE ls.sim_account_id = sa.id AND ls.is_enabled = true) AS enabled_strategies
    FROM sim_accounts sa
    WHERE sa.name = '<SimRalph-NN>'
)
SELECT
    *,
    CASE
        WHEN role <> 'bench'                                    THEN 'FAIL: role mismatch'
        WHEN NOT is_active                                      THEN 'FAIL: is_active=false'
        WHEN tradovate_account_id ~ '^<.*>$'                    THEN 'FAIL: tradovate_account_id is placeholder'
        WHEN tradovate_account_id IS NULL OR tradovate_account_id = '0'
                                                                THEN 'FAIL: tradovate_account_id missing or zero'
        WHEN enabled_strategies = 0                             THEN 'FAIL: no enabled strategy — heartbeat probe cannot fire'
        WHEN total_fills = 0                                    THEN 'FAIL: zero lifetime fills since enrollment'
        WHEN last_fill < (NOW() - INTERVAL '24 hours')          THEN 'FAIL: no fills in last 24h'
        ELSE 'PASS'
    END AS verdict
FROM probe;
```

**Schema notes (Cato 2026-05-15 verification):**
- `nt_executions.account` is `text` and holds the NinjaTrader `tradovate_account_id` value (e.g., `APEX2573690000054`). The JOIN must be on `sa.tradovate_account_id`, not `sa.id`.
- `nt_executions.received_at` is `TIMESTAMP WITH TIME ZONE`, so comparison with `NOW()` (also TIMESTAMPTZ) is direct.
- `live_strategies.sim_account_id` is `INTEGER` FK to `sim_accounts.id` — this JOIN stays on `sa.id`.

All-PASS is the bar. Any FAIL → flip the seat to `role='retired'`, record in `bench-seed-log.md`, Telegram-alert.

---

## CONNECTION_ID Verification (Jonathan-side)

After NT account creation, Jonathan pastes back the NinjaTrader CONNECTION_ID per account. Agent diffs against expected mapping:

```
SimRalph-21 → <NT-assigned-connection-id>
SimRalph-22 → <NT-assigned-connection-id>
...
SimRalph-30 → <NT-assigned-connection-id>
```

Agent verifies the CONNECTION_ID does NOT collide with any existing `sim_accounts.tradovate_account_id` row (uniqueness in NT's namespace). If collision: STOP, surface to Jonathan — NT may have reused an old ID.

---

## Display-Name Strict Match

The INSERT template's DO-block-verify asserts row count = 10 BEFORE COMMIT. Add a per-row name check too: every inserted name must match the CSV exactly (case-sensitive, no whitespace drift, no `SimRalpht-21` typo). The template already has the COUNT check; **also add an EXCEPT check before COMMIT** to catch name typos:

```sql
DO $$
DECLARE
    csv_names TEXT[] := ARRAY['SimRalph-21','SimRalph-22','SimRalph-23','SimRalph-24','SimRalph-25',
                              'SimRalph-26','SimRalph-27','SimRalph-28','SimRalph-29','SimRalph-30'];
    inserted_names TEXT[];
    missing TEXT[];
BEGIN
    SELECT ARRAY_AGG(name) INTO inserted_names
    FROM sim_accounts WHERE name = ANY(csv_names);
    missing := ARRAY(SELECT UNNEST(csv_names) EXCEPT SELECT UNNEST(inserted_names));
    IF ARRAY_LENGTH(missing, 1) > 0 THEN
        RAISE EXCEPTION 'CSV/INSERT mismatch — missing names: %', missing;
    END IF;
END $$;
```

---

## Dark-Seat Partial-Pass Exit Condition

**If T+24h probe shows N PASS and M FAIL where 0 < M < 3:** the natural temptation is "well, 7 of 10 work, enroll those." DO NOT do this — partial-pass invites F2 to bind a winner to a dark seat and hide the failure under "look it's enrolled." Rule:

- **Either all 10 PASS, or zero new seats enter the active bench pool until the FAIL seats are diagnosed and either FIXED or retired.**
- M failures of 1-2 → diagnose first; if not recoverable, `role='retired'` for the failed seats AND reduce `forward_test_config.target_bench_size` for affected firms until replacement seats are provisioned.
- M ≥ 3 → hard stop (see Hard Stop above).

---

## Existing-Dark-Seat Investigation (ISC-48 second responsibility)

For each of `SimRalph-{2,12,13,14,15,16,17,18,19}` (currently dark per probe 2026-05-15):
- Read git log of `live_strategies` rows that ever referenced that `sim_account_id`.
- Record in `bench-seed-log.md` under that seat's section: "was it ever active?", "what strategy ran?", "why was it retired?".
- If unclear and no prior history: heartbeat-test it with a low-friction strategy for 24h before F2 enrollment is allowed to consume it.
