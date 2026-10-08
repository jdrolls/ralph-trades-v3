-- READ-ONLY EVIDENCE QUERY for #2064. It writes nothing and repairs nothing.
--
-- Lists every source order whose live_fills receipts sum past the order's
-- filled quantity, with all independent evidence side by side, so a human
-- can decide on an attended, exact-evidence correction. Do NOT turn this
-- into a DELETE/UPDATE without that review, and never adjust live_positions
-- or strategy P&L from it: native execution quantity and position accounting
-- are independent evidence that this query only displays.
--
-- Run (the transaction is READ ONLY, so any accidental write is rejected):
--   ssh ralph-live "PGPASSWORD=ralph psql -X -h 127.0.0.1 -U ralph -d ralph \
--     -v ON_ERROR_STOP=1 -f -" < scripts/live_fills_duplicate_receipts_evidence.sql
-- Optional: -v since="'2026-09-01'" to narrow the window (default: all rows).

\set ON_ERROR_STOP on
\if :{?since}
\else
\set since '1970-01-01'
\endif

BEGIN TRANSACTION READ ONLY;

WITH receipts AS (
    SELECT live_order_id,
           COUNT(*)                                        AS receipt_count,
           SUM(quantity)                                   AS receipt_qty,
           ARRAY_AGG(id ORDER BY filled_at, id)            AS receipt_ids,
           ARRAY_AGG(quantity ORDER BY filled_at, id)      AS receipt_qtys,
           ARRAY_AGG(price ORDER BY filled_at, id)         AS receipt_prices,
           ARRAY_AGG(filled_at ORDER BY filled_at, id)     AS receipt_times,
           ARRAY_AGG(receipt_key ORDER BY filled_at, id)   AS receipt_keys,
           EXTRACT(EPOCH FROM MAX(filled_at) - MIN(filled_at)) AS receipt_span_s
      FROM live_fills
     WHERE filled_at >= :'since'::timestamp
     GROUP BY live_order_id
),
native AS (
    SELECT matched_order_id                                AS live_order_id,
           COUNT(*)                                        AS native_exec_count,
           SUM(quantity)                                   AS native_qty,
           SUM(price * quantity) / NULLIF(SUM(quantity), 0) AS native_vwap,
           ARRAY_AGG(DISTINCT order_id)                    AS native_order_ids,
           ARRAY_AGG(id ORDER BY nt_time, id)              AS native_exec_ids,
           MIN(nt_time)                                    AS native_first_time
      FROM nt_executions
     WHERE matched_order_id IS NOT NULL
     GROUP BY matched_order_id
)
SELECT lo.id                    AS live_order_id,
       lo.live_strategy_id,
       lo.effective_account,
       lo.contract_symbol,
       lo.action,
       lo.quantity              AS order_qty,
       lo.filled_quantity,
       lo.avg_fill_price,
       lo.filled_at             AS order_filled_at,
       r.receipt_count,
       r.receipt_qty,
       r.receipt_qty - COALESCE(lo.filled_quantity, 0) AS excess_receipt_qty,
       r.receipt_ids,
       r.receipt_qtys,
       r.receipt_prices,
       r.receipt_times,
       r.receipt_keys,
       r.receipt_span_s,
       n.native_exec_count,
       n.native_qty,
       n.native_vwap,
       n.native_order_ids,
       n.native_exec_ids,
       n.native_first_time,
       -- Classification hints only; the decision stays human.
       CASE
         WHEN n.native_qty IS NULL THEN 'no_native_evidence'
         WHEN n.native_qty <> lo.filled_quantity THEN 'native_qty_disagrees_with_order'
         WHEN r.receipt_count = 2 AND r.receipt_qtys[1] = r.receipt_qtys[2]
              AND r.receipt_qtys[1] = lo.filled_quantity THEN 'exact_double_full_receipt'
         ELSE 'other_shape_review_manually'
       END                      AS evidence_shape
  FROM receipts r
  JOIN live_orders lo ON lo.id = r.live_order_id
  LEFT JOIN native n ON n.live_order_id = lo.id
 WHERE r.receipt_qty > COALESCE(lo.filled_quantity, 0)
 ORDER BY lo.id;

ROLLBACK;
