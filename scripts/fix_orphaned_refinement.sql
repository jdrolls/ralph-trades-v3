-- V3.11.1: Reset orphaned in_progress refinement items
-- Run on VPS: PGPASSWORD=ralph psql -h localhost -U ralph -d ralph -f this_file.sql

UPDATE winners 
SET refinement_status = 'pending'
WHERE refinement_status = 'in_progress';

-- Verify the fix
SELECT 
  refinement_status,
  COUNT(*) as count
FROM winners
WHERE refinement_status IS NOT NULL
GROUP BY refinement_status
ORDER BY refinement_status;
