-- #2069 attended repair: live_orders 20976 (native Rejected) and 23834 (native Filled).
-- Order/intent receipts plus one execution label (47377). No live_positions, P&L,
-- current_position, quarantine, execution links, or transport-attempt rows are written.
-- Dry-run ends in ROLLBACK; the reviewed apply copy replaces the last line with COMMIT.
--
-- REQUIRED ATTENDED PRECONDITIONS (not provable in SQL; the operator records each):
--   1. ralph-live.service stopped; reconciler timer, nt-webhook receiver and
--      heartbeat paused (no concurrent writer of live_orders / nt_* rows).
--   2. IMMEDIATELY BEFORE COMMIT: a strict CrossTrade broker read
--      (get_positions/get_orders with raise_on_degraded=True) for SimRalph-24
--      shows NO RTY position and NO working orders on the account. Any degraded
--      read, any RTY exposure, or any working order => ROLLBACK.
--   Moving 23834 to Filled removes it from the API pending-order exposure gate
--   (status IN Sent/Pending/PartiallyFilled/Unknown/Uncertain); that is only
--   safe because the native ledger below proves its exposure was closed by
--   execution 47377 and the broker read in (2) proves the account is flat now.
--
-- 47377 relabel pre_session_test -> orphan: consumers audited 2026-10-09.
--   link_roundtrip_fills.py binds only classification='matched_order' (no leg
--   fabrication); post_market_audit_pipeline.sh counts orphans per audit date
--   and excludes bench accounts (SimRalph-24 is bench); copier/dark-seat
--   monitors (copier_fill_classes master predicate) are <=168h windows and
--   SimRalph-24 is not a copy master; the reconciler orphan page counts only the
--   current pass; the executor never reads classification. No alert, recovery,
--   flatten, or P&L path reads a historical 'orphan' row.
\set ON_ERROR_STOP on
BEGIN;
SET LOCAL lock_timeout = '2s';
SET LOCAL statement_timeout = '30s';
SET LOCAL application_name = 'issue-2069-lo20976-lo23834';

-- Lock both source pairs plus the strategy row before checking preimages.
SELECT lo.id FROM live_orders lo JOIN execution_intents ei ON ei.live_order_id = lo.id
 WHERE lo.id IN (20976, 23834) FOR UPDATE OF lo, ei;
SELECT id FROM live_strategies WHERE id = 321 FOR UPDATE;

DO $$
DECLARE n integer;
BEGIN
  -- 20976 preimage
  SELECT count(*) INTO n FROM live_orders lo JOIN execution_intents ei ON ei.live_order_id = lo.id
   WHERE lo.id = 20976 AND ei.id = 'b6a3e53f-2c59-4cea-9568-1f7b81e53484'
     AND lo.live_strategy_id = 321 AND lo.effective_account = 'SimRalph-24'
     AND lo.contract_symbol = 'RTY.v.0' AND lo.action = 'Sell' AND lo.quantity = 1
     AND lo.status = 'Uncertain' AND lo.filled_quantity = 0 AND lo.avg_fill_price IS NULL
     AND lo.filled_at IS NULL AND ei.finality_state = 'uncertain' AND ei.native_order_id IS NULL;
  IF n <> 1 THEN RAISE EXCEPTION '2069: 20976 preimage changed'; END IF;
  -- exactly one native order on the WHOLE account in the window; Market/no OCO/qty 1/
  -- SEP26 Sell; first event inside dispatch [12:00:01.560835, 12:00:08.815688+2s]; Rejected; no fill.
  SELECT count(DISTINCT order_id) INTO n FROM nt_order_events
   WHERE account = 'SimRalph-24' AND nt_time BETWEEN '2026-09-10 11:50Z' AND '2026-09-10 12:10Z';
  IF n <> 1 THEN RAISE EXCEPTION '2069: 20976 native order cardinality %', n; END IF;
  SELECT count(*) INTO n FROM nt_order_events
   WHERE order_id = '036d7a8746274e96bfc084cca6568ed9' AND account = 'SimRalph-24'
     AND (instrument <> 'RTY SEP26' OR order_type <> 'Market' OR order_action <> 'Sell'
          OR quantity <> 1 OR COALESCE(oco_id, '') <> ''
          OR lower(order_state) IN ('filled', 'fill', 'partfilled', 'partiallyfilled')
          OR nt_time < '2026-09-10 12:00:01.560835Z');
  IF n <> 0 THEN RAISE EXCEPTION '2069: 20976 native lifecycle shape'; END IF;
  SELECT count(*) INTO n FROM nt_order_events
   WHERE id = 15500 AND order_id = '036d7a8746274e96bfc084cca6568ed9' AND order_state = 'Rejected'
     AND nt_time = '2026-09-10 12:00:28.723318Z';
  IF n <> 1 THEN RAISE EXCEPTION '2069: 20976 Rejected event missing'; END IF;
  SELECT count(*) INTO n FROM nt_order_events
   WHERE order_id = '036d7a8746274e96bfc084cca6568ed9' AND account = 'SimRalph-24'
     AND order_state IN ('Initialized', 'Submitted')
     AND nt_time BETWEEN '2026-09-10 12:00:01.560835Z' AND '2026-09-10 12:00:10.815688Z';
  IF n <> 2 THEN RAISE EXCEPTION '2069: 20976 creation not inside dispatch interval'; END IF;
  SELECT count(*) INTO n FROM nt_executions
   WHERE account = 'SimRalph-24'
     AND (order_id = '036d7a8746274e96bfc084cca6568ed9' OR matched_order_id = 20976
          OR nt_time BETWEEN '2026-09-10 11:50Z' AND '2026-09-10 12:10Z');
  IF n <> 0 THEN RAISE EXCEPTION '2069: 20976 has fill evidence'; END IF;
  SELECT count(*) INTO n FROM execution_intents WHERE native_order_id = '036d7a8746274e96bfc084cca6568ed9';
  IF n <> 0 THEN RAISE EXCEPTION '2069: 20976 native id already owned'; END IF;

  -- 23834 preimage
  SELECT count(*) INTO n FROM live_orders lo JOIN execution_intents ei ON ei.live_order_id = lo.id
   WHERE lo.id = 23834 AND ei.id = 'c90e3f69-604e-4610-b87d-ae970070f9a8'
     AND lo.live_strategy_id = 321 AND lo.effective_account = 'SimRalph-24'
     AND lo.contract_symbol = 'RTY.v.0' AND lo.action = 'Sell' AND lo.quantity = 1
     AND lo.status IN ('Sent', 'Uncertain') AND lo.filled_quantity = 0
     AND lo.avg_fill_price IS NULL AND lo.filled_at IS NULL
     AND ei.finality_state IN ('pending', 'uncertain') AND ei.native_order_id IS NULL;
  IF n <> 1 THEN RAISE EXCEPTION '2069: 23834 preimage changed'; END IF;
  -- exactly one execution linked to 23834 / native 8e68..., Short 1 @ 2866.5 RTY DEC26
  SELECT count(*) INTO n FROM nt_executions
   WHERE (matched_order_id = 23834 OR order_id = '8e68a4f4dded4cf08aa2641e77abc9b3');
  IF n <> 1 THEN RAISE EXCEPTION '2069: 23834 execution cardinality %', n; END IF;
  SELECT count(*) INTO n FROM nt_executions
   WHERE id = 47376 AND matched_order_id = 23834 AND matched_position_id IS NULL
     AND order_id = '8e68a4f4dded4cf08aa2641e77abc9b3' AND account = 'SimRalph-24'
     AND instrument = 'RTY DEC26' AND side = 'Short' AND quantity = 1 AND price = 2866.5
     AND nt_time = '2026-09-25 12:22:48.10082Z';
  IF n <> 1 THEN RAISE EXCEPTION '2069: 23834 execution 47376 changed'; END IF;
  SELECT count(*) INTO n FROM nt_order_events
   WHERE order_id = '8e68a4f4dded4cf08aa2641e77abc9b3' AND lower(order_state) IN ('filled', 'fill');
  IF n <> 1 THEN RAISE EXCEPTION '2069: 23834 Filled lifecycle cardinality %', n; END IF;
  SELECT count(*) INTO n FROM nt_order_events
   WHERE order_id = '8e68a4f4dded4cf08aa2641e77abc9b3'
     AND (account <> 'SimRalph-24' OR instrument <> 'RTY DEC26' OR order_type <> 'Market'
          OR order_action <> 'Sell' OR quantity <> 1 OR COALESCE(oco_id, '') <> ''
          OR lower(order_state) IN ('rejected', 'reject', 'partfilled', 'partiallyfilled'));
  IF n <> 0 THEN RAISE EXCEPTION '2069: 23834 native lifecycle shape'; END IF;
  SELECT count(*) INTO n FROM execution_intents WHERE native_order_id = '8e68a4f4dded4cf08aa2641e77abc9b3';
  IF n <> 0 THEN RAISE EXCEPTION '2069: 23834 native id already owned'; END IF;

  -- 47377: the executor's reconcile flatten of the unbooked 23834 short.
  SELECT count(*) INTO n FROM nt_executions
   WHERE id = 47377 AND execution_id = 'nt:11:SimRalph-24:17f3fcd055f44cff837edd90e78d38e1'
     AND order_id = '52008e18144c45788d84bdc74c137e5f' AND account = 'SimRalph-24'
     AND instrument = 'RTY DEC26' AND side = 'Long' AND quantity = 1 AND price = 2866.8
     AND nt_time = '2026-09-25 12:24:12.609419Z'
     AND matched_order_id IS NULL AND matched_position_id IS NULL
     AND classification = 'pre_session_test' AND reconciled_at IS NOT NULL;
  IF n <> 1 THEN RAISE EXCEPTION '2069: execution 47377 preimage changed'; END IF;
  SELECT count(*) INTO n FROM nt_executions WHERE order_id = '52008e18144c45788d84bdc74c137e5f';
  IF n <> 1 THEN RAISE EXCEPTION '2069: 47377 native execution cardinality %', n; END IF;
  SELECT count(*) INTO n FROM nt_order_events
   WHERE order_id = '52008e18144c45788d84bdc74c137e5f' AND lower(order_state) IN ('filled', 'fill')
     AND account = 'SimRalph-24' AND instrument = 'RTY DEC26' AND order_action = 'BuyToCover'
     AND order_type = 'Market' AND quantity = 1 AND COALESCE(oco_id, '') = ''
     AND nt_time = '2026-09-25 12:24:12.49569Z';
  IF n <> 1 THEN RAISE EXCEPTION '2069: 47377 Filled lifecycle missing'; END IF;
  SELECT count(*) INTO n FROM nt_order_events
   WHERE order_id = '52008e18144c45788d84bdc74c137e5f'
     AND (account <> 'SimRalph-24' OR instrument <> 'RTY DEC26' OR order_action <> 'BuyToCover'
          OR order_type <> 'Market' OR quantity <> 1 OR COALESCE(oco_id, '') <> ''
          OR lower(order_state) IN ('rejected', 'reject', 'partfilled', 'partfill', 'partiallyfilled')
          OR (lower(order_state) IN ('filled', 'fill') AND nt_time <> '2026-09-25 12:24:12.49569Z'));
  IF n <> 0 THEN RAISE EXCEPTION '2069: 47377 native lifecycle shape'; END IF;
  -- Native RTY on SimRalph-24 after 21061 closed through NOW: exactly 47376
  -- (Short 1) + 47377 (Long 1), net zero, no other RTY execution.
  SELECT count(*) INTO n FROM nt_executions
   WHERE lower(btrim(account)) = 'simralph-24'
     AND upper(split_part(btrim(instrument), ' ', 1)) = 'RTY'
     AND nt_time > '2026-09-25 12:22:45.625979Z' AND id NOT IN (47376, 47377);
  IF n <> 0 THEN RAISE EXCEPTION '2069: other RTY executions after 21061 close: %', n; END IF;
  SELECT COALESCE(SUM(CASE side WHEN 'Long' THEN quantity WHEN 'Short' THEN -quantity END), 99)
    INTO n FROM nt_executions WHERE id IN (47376, 47377);
  IF n <> 0 THEN RAISE EXCEPTION '2069: RTY native net after 21061 close is %', n; END IF;

  -- Ledger invariants retained: no open position for 321, prior trip 21061 untouched.
  SELECT count(*) INTO n FROM live_positions WHERE live_strategy_id = 321 AND closed_at IS NULL;
  IF n <> 0 THEN RAISE EXCEPTION '2069: open ledger position for 321'; END IF;
  SELECT count(*) INTO n FROM live_positions
   WHERE id = 21061 AND realized_pnl = -65.0 AND closed_at = '2026-09-25 12:22:45.625979';
  IF n <> 1 THEN RAISE EXCEPTION '2069: position 21061 changed'; END IF;
END $$;

-- 20976: native-proven rejection (format matches precedent live_orders 23032).
UPDATE execution_intents SET native_order_id = '036d7a8746274e96bfc084cca6568ed9'
 WHERE id = 'b6a3e53f-2c59-4cea-9568-1f7b81e53484' AND native_order_id IS NULL;
UPDATE live_orders
   SET status = 'Rejected',
       error_message = 'operator_reconciled_2069: NinjaTrader rejected without fill at 2026-09-10T12:00:28.723318Z native_order=036d7a8746274e96bfc084cca6568ed9'
 WHERE id = 20976 AND status = 'Uncertain';
UPDATE execution_intents
   SET finality_state = 'rejected', finality_reason = 'native_order_rejected', finalized_at = NOW()
 WHERE id = 'b6a3e53f-2c59-4cea-9568-1f7b81e53484' AND finality_state = 'uncertain';
INSERT INTO execution_finality_events
       (execution_intent_id, finality_state, native_reason, evidence_ids, evidence_fingerprint)
VALUES ('b6a3e53f-2c59-4cea-9568-1f7b81e53484', 'rejected', 'operator_reconciled_2069',
        '["rejection:15500"]',
        encode(sha256(convert_to('issue-2069:20976:rejection:15500', 'UTF8')), 'hex'));

-- 23834: native-proven entry fill (receipt fields only; filled_at = native fill, naive UTC,
-- same convention as 23833 -> execution 47374).
UPDATE execution_intents SET native_order_id = '8e68a4f4dded4cf08aa2641e77abc9b3'
 WHERE id = 'c90e3f69-604e-4610-b87d-ae970070f9a8' AND native_order_id IS NULL;
UPDATE live_orders
   SET status = 'Filled', filled_quantity = 1, avg_fill_price = 2866.5,
       filled_at = '2026-09-25 12:22:48.10082',
       error_message = 'operator_reconciled_2069: native entry fill nt_execution=47376 native_order=8e68a4f4dded4cf08aa2641e77abc9b3; executor never booked a position; broker exposure closed by executor reconcile flatten 47377 (unbooked)'
 WHERE id = 23834 AND status IN ('Sent', 'Uncertain');
UPDATE execution_intents
   SET finality_state = 'filled', finality_reason = 'operator_reconciled_2069', finalized_at = NOW()
 WHERE id = 'c90e3f69-604e-4610-b87d-ae970070f9a8' AND finality_state IN ('pending', 'uncertain');
INSERT INTO execution_finality_events
       (execution_intent_id, finality_state, native_reason, evidence_ids, evidence_fingerprint)
VALUES ('c90e3f69-604e-4610-b87d-ae970070f9a8', 'filled', 'operator_reconciled_2069',
        '["fill:nt:11:SimRalph-24:8e1e5c97d9c846aea3490eafedef9cd5"]',
        encode(sha256(convert_to('issue-2069:23834:fill:47376', 'UTF8')), 'hex'));

-- 47377: truthful label only (Ralph-seat flatten, not an NT connectivity test).
-- reconciled_at and all links are left as-is; no position or P&L is booked.
UPDATE nt_executions SET classification = 'orphan'
 WHERE id = 47377 AND classification = 'pre_session_test'
   AND matched_order_id IS NULL AND matched_position_id IS NULL;

-- Post-image (must show exactly these two pairs + one label changed).
SELECT lo.id, lo.status, lo.filled_quantity, lo.avg_fill_price, lo.filled_at,
       ei.finality_state, ei.finality_reason, ei.native_order_id
  FROM live_orders lo JOIN execution_intents ei ON ei.live_order_id = lo.id
 WHERE lo.id IN (20976, 23834) ORDER BY lo.id;
SELECT id, classification, reconciled_at, matched_order_id, matched_position_id
  FROM nt_executions WHERE id IN (47376, 47377) ORDER BY id;
SELECT id, current_position, orphan_quarantined_at, orphan_recovery_suppressed, total_pnl
  FROM live_strategies WHERE id = 321;
ROLLBACK;
