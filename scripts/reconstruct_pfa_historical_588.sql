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

\set ON_ERROR_STOP on

BEGIN;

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
-- The sole prop_farm_payouts row is self-labeled scaling-test seed data referencing the
-- unrecoverable legacy id=3. Operator-approved deletion (no real $ represented).
DELETE FROM prop_farm_payouts
 WHERE account_id = 3
   AND notes = 'Sample row — issue #36 /scaling test data';

ALTER TABLE prop_farm_payouts VALIDATE CONSTRAINT prop_farm_payouts_account_id_fkey;

-- ── 3. Self-verify (structural assertions only; RAISEs on any violation) ───────────────────
DO $$
DECLARE
    n_rows integer; n_hist integer; n_payouts integer; fk_valid boolean;
    n_checks integer; n_trig integer;
BEGIN
    SELECT COUNT(*) INTO n_rows FROM prop_farm_accounts;
    IF n_rows <> 16 THEN RAISE EXCEPTION 'SELF-VERIFY FAILED: % pfa rows, expected 16 (11 + 5 historical)', n_rows; END IF;

    SELECT COUNT(*) INTO n_hist FROM prop_farm_accounts WHERE id IN (10,11,12,13,18);
    IF n_hist <> 5 THEN RAISE EXCEPTION 'SELF-VERIFY FAILED: % of 5 historical ids present', n_hist; END IF;

    SELECT COUNT(*) INTO n_payouts FROM prop_farm_payouts;
    IF n_payouts <> 0 THEN RAISE EXCEPTION 'SELF-VERIFY FAILED: % payout rows, expected 0 (test row deleted)', n_payouts; END IF;

    SELECT convalidated INTO fk_valid FROM pg_constraint WHERE conname = 'prop_farm_payouts_account_id_fkey';
    IF NOT fk_valid THEN RAISE EXCEPTION 'SELF-VERIFY FAILED: payouts FK still NOT VALID'; END IF;

    SELECT COUNT(*) INTO n_checks FROM pg_constraint WHERE conrelid='prop_farm_accounts'::regclass AND contype='c';
    IF n_checks <> 5 THEN RAISE EXCEPTION 'SELF-VERIFY FAILED: % CHECK constraints, expected 5', n_checks; END IF;

    SELECT COUNT(*) INTO n_trig FROM pg_trigger WHERE tgrelid='prop_farm_accounts'::regclass AND NOT tgisinternal;
    IF n_trig <> 1 THEN RAISE EXCEPTION 'SELF-VERIFY FAILED: % triggers, expected 1 (bench-master guard)', n_trig; END IF;

    RAISE NOTICE 'SELF-VERIFY OK: 16 pfa rows (5 historical: 10,11,12,13,18), 0 payouts, FK VALID, 5 CHECKs, bench-master trigger intact';
END;
$$;

COMMIT;
