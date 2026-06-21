-- INCIDENT FOLLOW-UP — prop_farm_accounts historical reconstruction + payouts FK validate
-- Issue #588 (items 2 + 4). Closes the 2026-06-12 table-drop incident (PR #579 review;
-- root cause + 11-row restore documented in MEMORY/WORK/fix-576/INCIDENT-pfa-drop.md and
-- scripts equivalent 576-pfa-reconstruct.sql; status sign-offs = item 1, done 2026-06-12;
-- nightly money-path pg_dump = item 5, done PR #669/#670).
--
-- APPROACH (operator-approved 2026-06-21, "evidence-only" + "delete the test payout row"):
--   * Reconstruct ONLY the historical rows with SURVIVING evidence. Of the 19 dropped
--     legacy ids (1-13, 18-23), exactly 5 have recoverable evidence (see provenance below).
--     The other ~13 predate ALL surviving sources — nt_account_snapshots only reach back
--     to 2026-05-10, and the ralph-prop-farm-balance journal no longer exists on dora
--     (journalctl returns "No entries"; the journal floor is 2026-04-30). They are NOT
--     fabricated into this real-money table (the incident doc's standing rule:
--     "do NOT freehand into the money path"). Their ids remain harmless sequence gaps.
--   * The single prop_farm_payouts row is self-described TEST data
--     ("Sample row — issue #36 /scaling test data", $500, account_id=3). id 3 is one of the
--     unrecoverable legacy accounts. Rather than fabricate an account to anchor test data,
--     the orphan test row is DELETED, then the NOT-VALID FK is VALIDATEd against real rows.
--
-- EVIDENCE SOURCES (per row):
--   * nt_account_snapshots (SURVIVED the drop): balance/HWM/date ground truth. HWM is
--     floored at account_size 50000 (trailing-DD equity high starts at the account size).
--   * docs/prop-farming/12-COPY-TRADE-SLIPPAGE.md:110 pins id=12 = BX-M103090052061.
--   * docs CLAUDE.md gotcha #87 + closed issue #217: BX-M103090052061 blew 2026-05-12
--     (Rithmic admin-only signature).
--   * sim_accounts.tradovate_account_id (stale, pre-repoint): SimCT-Tradeify-1 (sim 24) ->
--     TDFYSL50386091176; SimCT-Bulenox-2 (sim 34) -> BX103090-05 (both since re-pointed to
--     active accounts 25 / 24 — so historical rows keep sim_account_id NULL, never claiming
--     an active follower link).
--   * docs/forward-testing/PRD.md:87: TDFYSL50386091176 = tradeify eval, Electric Avenger,
--     RTY.v.0. docs/.../11-BULENOX-NEWS-LOCKOUTS.md: BX103090-01 ran Crimson Defender.
--
-- SAFETY: purely additive INSERTs at unused ids (current rows are 14-30; 10/11/12/13/18 are
-- free) + one orphan-test-row DELETE. sim_account_id NULL on every row, so the
-- block_real_account_on_bench_master BEFORE-INSERT trigger is a no-op (it only RAISEs for a
-- bench-role sim). Apply on dora prod via host psql against the SYSTEM cluster (prod ralph is
-- bare-metal postgres on 127.0.0.1:5432 — NOT a container; the 3 docker pg containers are all
-- non-prod). Preflight: SELECT current_database(), inet_server_port(); must be ralph|5432.
--
-- UNCERTAIN per-row values (terminal/historical, no money-path consumer; documented in notes,
-- operator may correct): status blown-vs-closed where no positive [BLOWN] evidence exists.

-- ⚠️ ONE-SHOT. Not idempotent by design: a second apply PK-collides on ids 10/11/12/13/18
--    and (with ON_ERROR_STOP) rolls the whole transaction back — fail-closed, no partial
--    state. The pre-apply guard below converts that into a clear message.

\set ON_ERROR_STOP on

BEGIN;

-- ── 0. Pre-apply guard: target ids must be free (loud message if already applied) ─────────
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM prop_farm_accounts WHERE id IN (10,11,12,13,18)) THEN
        RAISE EXCEPTION 'ABORT: one of target ids (10,11,12,13,18) already exists — script already applied? Investigate before re-running.';
    END IF;
END;
$$;

-- ── 1. Evidenced historical rows (ids 1-13/18-23 subset with surviving evidence) ──────────
INSERT INTO prop_farm_accounts
  (id, account_name, firm, account_size, sim_account_id, status, drawdown_type,
   apex_trail_type, instrument, current_balance, high_water_mark, balance_updated_at,
   blown_date, eval_start_date, created_at, notes)
VALUES
-- id 10: TDFYSL50386091176 — tradeify eval (Electric Avenger, RTY.v.0; fwd-test PRD:87).
--   Behind SimCT-Tradeify-1 (sim 24, since re-pointed to active row 25). Snapshots
--   2026-05-11→21, last $48,243.29 (below start). Terminal; no positive [BLOWN] evidence →
--   status=closed. ORIGINAL ID UNRECOVERABLE — assigned 10 to fill the historical band.
(10, 'TDFYSL50386091176', 'tradeify', 50000, NULL, 'closed', 'trailing',
 NULL, 'RTY.v.0', 48243.29, 50000.00, '2026-05-21',
 NULL, NULL, '2026-05-11',
 'RECONSTRUCTED 2026-06-21 (#588 item 2, evidence-only). Original id UNRECOVERABLE (assigned 10). Tradeify eval, Electric Avenger RTY.v.0 (fwd-test PRD), behind SimCT-Tradeify-1 (sim 24, since re-pointed). Snapshots 05-11..05-21, last $48,243.29. STATUS=closed (terminal, no [BLOWN] line; blown-vs-closed unrecoverable). The TDFYSL int()-cast crash account (KNOWN_ISSUES.md:1211).'),
-- id 11: BX103090-03 — bulenox. Snapshots 2026-05-10→11, last $47,863.80. Terminal.
--   ORIGINAL ID UNRECOVERABLE — assigned 11.
(11, 'BX103090-03', 'bulenox', 50000, NULL, 'closed', 'trailing',
 NULL, NULL, 47863.80, 50000.00, '2026-05-11',
 NULL, NULL, '2026-05-10',
 'RECONSTRUCTED 2026-06-21 (#588 item 2, evidence-only). Original id UNRECOVERABLE (assigned 11). Bulenox, snapshots 05-10..05-11, last $47,863.80. STATUS=closed (terminal, no [BLOWN] line; blown-vs-closed unrecoverable).'),
-- id 12: BX-M103090052061 — bulenox PA. KNOWN id (docs 12-COPY-TRADE-SLIPPAGE.md:110).
--   Blew 2026-05-12 (gotcha #87 + closed issue #217, Rithmic admin-only). Formerly
--   BX103090-02. Snapshots 05-10→11, last $47,474.00.
(12, 'BX-M103090052061', 'bulenox', 50000, NULL, 'blown', 'trailing',
 NULL, NULL, 47474.00, 50000.00, '2026-05-11',
 '2026-05-12', NULL, '2026-05-10',
 'RECONSTRUCTED 2026-06-21 (#588 item 2, evidence-only). KNOWN id=12 (docs 12-COPY-TRADE-SLIPPAGE.md:110). Bulenox PA (formerly BX103090-02). STATUS=blown 2026-05-12 (gotcha #87 + closed #217, Rithmic admin-only). Snapshots 05-10..05-11, last $47,474.00. (Note: slippage doc earlier prescribed status=closed to detach the follower; final state is blown.)'),
-- id 13: BX103090-01 — bulenox. Single-day snapshots 2026-05-10, last $48,978.18; FOMC
--   order lockouts 05-06; ran Crimson Defender via SimCT-Bulenox-1. Terminal.
--   ORIGINAL ID UNRECOVERABLE — assigned 13.
(13, 'BX103090-01', 'bulenox', 50000, NULL, 'closed', 'trailing',
 NULL, NULL, 48978.18, 50000.00, '2026-05-10',
 NULL, NULL, '2026-05-10',
 'RECONSTRUCTED 2026-06-21 (#588 item 2, evidence-only). Original id UNRECOVERABLE (assigned 13). Bulenox, single-day snapshots 05-10, last $48,978.18; FOMC lockouts 05-06 (11-BULENOX-NEWS-LOCKOUTS); ran Crimson Defender via SimCT-Bulenox-1. STATUS=closed (terminal, no [BLOWN] line; blown-vs-closed unrecoverable).'),
-- id 18: BX103090-05 — bulenox. Snapshots 2026-05-19→21, last $53,868.04 (ABOVE start →
--   not a floor blow). Behind SimCT-Bulenox-2 (sim 34, since re-pointed to active row 24).
--   ORIGINAL ID UNRECOVERABLE — assigned 18 (historical band 18-23).
(18, 'BX103090-05', 'bulenox', 50000, NULL, 'closed', 'trailing',
 NULL, NULL, 53868.04, 53872.66, '2026-05-21',
 NULL, NULL, '2026-05-19',
 'RECONSTRUCTED 2026-06-21 (#588 item 2, evidence-only). Original id UNRECOVERABLE (assigned 18). Bulenox, snapshots 05-19..05-21, last $53,868.04 (above start → not blown). Behind SimCT-Bulenox-2 (sim 34, since re-pointed). STATUS=closed.');

-- ── 2. Payouts FK fix (item 4) — delete the orphan TEST row, then VALIDATE ────────────────
-- The FK is NOT VALID solely because the sole prop_farm_payouts row references the gone
-- legacy id=3 (self-labeled "Sample row — issue #36 /scaling test data", no real $).
-- Key the DELETE on the FK-invalidating condition itself (account_id=3, which no real
-- payout references because id 3 does not exist) — robust to any notes-text drift.
DELETE FROM prop_farm_payouts WHERE account_id = 3;

ALTER TABLE prop_farm_payouts VALIDATE CONSTRAINT prop_farm_payouts_account_id_fkey;

-- ── 3. Self-verify (RAISEs on any violation; asserts VALUES + objects BY NAME) ─────────────
DO $$
DECLARE
    n_ok integer; n_orphan_pay integer; fk_valid boolean;
    n_checks integer; n_trig integer;
BEGIN
    -- (a) value-level: each of the 5 rows landed with the EXACT expected tuple + sim NULL.
    SELECT COUNT(*) INTO n_ok
    FROM prop_farm_accounts pfa
    JOIN (VALUES
        (10,'TDFYSL50386091176','tradeify','closed',48243.29::numeric,50000.00::numeric),
        (11,'BX103090-03','bulenox','closed',47863.80::numeric,50000.00::numeric),
        (12,'BX-M103090052061','bulenox','blown',47474.00::numeric,50000.00::numeric),
        (13,'BX103090-01','bulenox','closed',48978.18::numeric,50000.00::numeric),
        (18,'BX103090-05','bulenox','closed',53868.04::numeric,53872.66::numeric)
    ) AS exp(id, account_name, firm, status, bal, hwm)
      ON pfa.id = exp.id
     AND pfa.account_name = exp.account_name
     AND (pfa.firm)::text = exp.firm
     AND (pfa.status)::text = exp.status
     AND pfa.account_size = 50000
     AND (pfa.drawdown_type)::text = 'trailing'
     AND pfa.current_balance = exp.bal
     AND pfa.high_water_mark = exp.hwm
     AND pfa.sim_account_id IS NULL;
    IF n_ok <> 5 THEN RAISE EXCEPTION 'SELF-VERIFY FAILED: only % of 5 historical rows match the expected value tuple', n_ok; END IF;

    -- (b) payouts FK: no payout references the gone id=3, and the constraint is VALID.
    SELECT COUNT(*) INTO n_orphan_pay FROM prop_farm_payouts WHERE account_id = 3;
    IF n_orphan_pay <> 0 THEN RAISE EXCEPTION 'SELF-VERIFY FAILED: % payout rows still reference gone id=3', n_orphan_pay; END IF;

    SELECT convalidated INTO fk_valid FROM pg_constraint WHERE conname = 'prop_farm_payouts_account_id_fkey';
    IF NOT fk_valid THEN RAISE EXCEPTION 'SELF-VERIFY FAILED: payouts FK still NOT VALID'; END IF;

    -- (c) the 5 CHECK constraints still present BY NAME (not just a count).
    SELECT COUNT(*) INTO n_checks FROM pg_constraint
     WHERE conrelid='prop_farm_accounts'::regclass AND contype='c'
       AND conname IN ('prop_farm_accounts_account_size_check','prop_farm_accounts_apex_trail_type_chk',
                       'prop_farm_accounts_drawdown_type_check','prop_farm_accounts_firm_check',
                       'prop_farm_accounts_status_check');
    IF n_checks <> 5 THEN RAISE EXCEPTION 'SELF-VERIFY FAILED: % of 5 named CHECK constraints present', n_checks; END IF;

    -- (d) BOTH prod BEFORE-INSERT triggers intact BY NAME (Forge CRITICAL: prod has 2, not 1 —
    --     bench-master guard + the #576 seed-balance trigger).
    SELECT COUNT(*) INTO n_trig FROM pg_trigger
     WHERE tgrelid='prop_farm_accounts'::regclass AND NOT tgisinternal
       AND tgname IN ('prop_farm_accounts_block_bench_master','prop_farm_accounts_seed_balance');
    IF n_trig <> 2 THEN RAISE EXCEPTION 'SELF-VERIFY FAILED: % of 2 named triggers present (bench-master + seed-balance)', n_trig; END IF;

    RAISE NOTICE 'SELF-VERIFY OK: 5 historical rows match exact tuples, 0 payouts reference gone id=3, FK VALID, 5 named CHECKs, 2 named triggers intact';
END;
$$;

COMMIT;
