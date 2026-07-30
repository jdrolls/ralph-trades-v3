-- ═══════════════════════════════════════════════════════════════════════════
-- migrate_2026-07-30_1354_nt_execution_replay_phantoms.sql  (#1354)
-- ═══════════════════════════════════════════════════════════════════════════
-- Remove the phantom nt_executions rows admitted by the broker-reconnect
-- execution replay described in issue #1354.
--
-- MECHANISM: RalphFillsExporter composites execution_id as
-- `{account}_{orderId}_{ts}`. When NT re-fires Account.ExecutionUpdate on a
-- broker reconnect, `ex.Order` is DETACHED, so orderId degrades to "" and the
-- id becomes `ACCOUNT__<ts>` — a different key for the SAME physical fill.
-- `nt_executions_execution_id_key` cannot collapse the pair, so the
-- authoritative reconciliation surface ends up holding the fill twice.
--
-- WHAT THIS DELETES: only an empty-`order_id` row that has a TWIN carrying a
-- populated `order_id` and an identical physical fill identity
-- (account, instrument, side, quantity, price, nt_time). Such a row is not a
-- record of anything — the twin is the same fill, complete. An empty-`order_id`
-- row with NO twin is the sole record of a real fill and is PRESERVED (the
-- exporter's FILL_ORDER_UNRESOLVED log is how those surface instead).
--
-- FAIL-SAFE: a phantom already bound by the reconciler to a live order or
-- position (matched_order_id / matched_position_id NOT NULL) is left in place
-- rather than silently breaking that linkage; the NOTICE reports the count so an
-- operator can adjudicate. As of 2026-07-30 all 14 phantoms in prod are
-- unmatched, so this branch is expected to report zero.
--
-- Idempotent: a second run matches nothing. Data-only — no schema change, so
-- dora_schema_snapshot.txt is unaffected.
--
-- Prevention (the actual fix; this migration only cleans up the residue):
--   services/nt-webhook/server.py      FILL_IDENTITY_INSERT_SQL  (durable guard)
--   services/nt-webhook/RalphFillsExporter.cs  _fillIdentitySeen  (source guard)
-- ═══════════════════════════════════════════════════════════════════════════

BEGIN;

CREATE TEMP TABLE _m1354_phantoms AS
SELECT d.id,
       d.account,
       d.instrument,
       d.nt_time,
       t.id           AS twin_id,
       t.order_id     AS twin_order_id,
       (d.matched_order_id IS NOT NULL OR d.matched_position_id IS NOT NULL) AS is_matched
  FROM nt_executions d
  JOIN nt_executions t
    ON t.account    = d.account
   AND t.instrument = d.instrument
   AND t.side       = d.side
   AND t.quantity   = d.quantity
   AND t.price      = d.price
   AND t.nt_time    = d.nt_time
   AND COALESCE(t.order_id, '') <> ''
 WHERE COALESCE(d.order_id, '') = '';

DO $$
DECLARE
    v_total   INT;
    v_matched INT;
BEGIN
    SELECT count(*), count(*) FILTER (WHERE is_matched) INTO v_total, v_matched
      FROM _m1354_phantoms;
    RAISE NOTICE '#1354 replay phantoms found: % (deletable: %, skipped as reconciler-matched: %)',
        v_total, v_total - v_matched, v_matched;
    IF v_matched > 0 THEN
        RAISE WARNING '#1354 % phantom row(s) are bound to a live order/position and were '
                      'LEFT IN PLACE — adjudicate manually before deleting.', v_matched;
    END IF;
END $$;

DELETE FROM nt_executions e
 USING _m1354_phantoms p
 WHERE e.id = p.id
   AND NOT p.is_matched;

-- Self-verify: every remaining empty-order_id row must be twin-less (a real,
-- sole-record fill) or reconciler-matched. Anything else means the DELETE above
-- did not do what this migration claims.
DO $$
DECLARE
    v_left INT;
BEGIN
    SELECT count(*) INTO v_left
      FROM nt_executions d
      JOIN nt_executions t
        ON t.account = d.account AND t.instrument = d.instrument
       AND t.side = d.side AND t.quantity = d.quantity
       AND t.price = d.price AND t.nt_time = d.nt_time
       AND COALESCE(t.order_id, '') <> ''
     WHERE COALESCE(d.order_id, '') = ''
       AND d.matched_order_id IS NULL
       AND d.matched_position_id IS NULL;
    IF v_left <> 0 THEN
        RAISE EXCEPTION '#1354 self-verify FAILED: % unmatched replay phantom(s) remain', v_left;
    END IF;
    RAISE NOTICE '#1354 self-verify OK: no unmatched replay phantoms remain';
END $$;

DROP TABLE _m1354_phantoms;

COMMIT;
