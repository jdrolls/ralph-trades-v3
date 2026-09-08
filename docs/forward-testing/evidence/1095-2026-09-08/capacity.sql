-- Read-only evidence query. Snapshot membership is the currently enabled numbered sim bench.
-- A bucket is a throughput window, not proof of simultaneous outstanding orders.
WITH active AS (
 SELECT DISTINCT sa.broker_account_name account
 FROM live_strategies ls JOIN sim_accounts sa ON sa.id=ls.sim_account_id
 WHERE ls.role='bench' AND ls.is_enabled AND sa.is_active AND sa.environment='sim'
   AND sa.broker_account_name ~ '^SimRalph-[0-9]+$'
), fills AS (
 SELECT ne.*, date_bin(interval '4 minutes',ne.nt_time,timestamptz '2000-01-01') bucket
 FROM nt_executions ne JOIN active a USING(account)
 WHERE ne.nt_time BETWEEN '2026-09-08 13:30:00+00' AND '2026-09-08 16:27:42.725409+00'
   AND COALESCE(ne.classification,'') NOT IN ('pre_session_test','synthetic','test_fill','plumbing')
), buckets AS (
 SELECT bucket,count(DISTINCT account) seats,count(*) fills FROM fills GROUP BY bucket
), peak AS (SELECT * FROM buckets ORDER BY seats DESC,bucket LIMIT 1)
SELECT json_build_object(
 'kind','observed_capacity_lower_bound',
 'enabled_numbered_sim_bench_accounts',(SELECT count(*) FROM active),
 'total_native_fills',(SELECT count(*) FROM fills),
 'distinct_accounts',(SELECT count(DISTINCT account) FROM fills),
 'peak_bucket',(SELECT row_to_json(peak) FROM peak),
 'peak_accounts',(SELECT json_agg(DISTINCT account) FROM fills WHERE bucket=(SELECT bucket FROM peak)),
 'native_delivery_p95_ms',(SELECT percentile_cont(.95) WITHIN GROUP(ORDER BY extract(epoch FROM received_at-nt_time)*1000) FROM fills),
 'negative_delivery_lags',(SELECT count(*) FROM fills WHERE received_at<nt_time)
);
