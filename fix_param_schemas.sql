-- V3.4.3 Fix: Update parameter schemas to sensible tick ranges
-- Problem: max=3000 ticks is unrealistic (750 points on ES = $37,500)
-- Fix: max=200 for TP (50 points), max=100 for SL (25 points)

-- Update orb
UPDATE strategy_types 
SET parameter_schema = jsonb_set(
  jsonb_set(parameter_schema, '{tp_ticks}', '{"max": 200, "min": 4, "type": "int", "description": "Take profit in ticks"}'::jsonb),
  '{sl_ticks}', '{"max": 100, "min": 4, "type": "int", "description": "Stop loss in ticks"}'::jsonb
)
WHERE id = 'orb';

-- Update trend
UPDATE strategy_types 
SET parameter_schema = jsonb_set(
  jsonb_set(parameter_schema, '{tp_ticks}', '{"max": 200, "min": 4, "type": "int", "description": "Take profit in ticks"}'::jsonb),
  '{sl_ticks}', '{"max": 100, "min": 4, "type": "int", "description": "Stop loss in ticks"}'::jsonb
)
WHERE id = 'trend';

-- Update mr
UPDATE strategy_types 
SET parameter_schema = jsonb_set(
  jsonb_set(parameter_schema, '{tp_ticks}', '{"max": 200, "min": 4, "type": "int", "description": "Take profit in ticks"}'::jsonb),
  '{sl_ticks}', '{"max": 100, "min": 4, "type": "int", "description": "Stop loss in ticks"}'::jsonb
)
WHERE id = 'mr';

-- Update donchian
UPDATE strategy_types 
SET parameter_schema = jsonb_set(
  jsonb_set(parameter_schema, '{tp_ticks}', '{"max": 200, "min": 4, "type": "int", "description": "Take profit in ticks"}'::jsonb),
  '{sl_ticks}', '{"max": 100, "min": 4, "type": "int", "description": "Stop loss in ticks"}'::jsonb
)
WHERE id = 'donchian';

-- Update va (also fix dist_ticks)
UPDATE strategy_types 
SET parameter_schema = jsonb_set(
  jsonb_set(
    jsonb_set(parameter_schema, '{tp_ticks}', '{"max": 200, "min": 4, "type": "int", "description": "Take profit in ticks"}'::jsonb),
    '{sl_ticks}', '{"max": 100, "min": 4, "type": "int", "description": "Stop loss in ticks"}'::jsonb
  ),
  '{dist_ticks}', '{"max": 100, "min": 4, "type": "int", "description": "Distance from VA in ticks"}'::jsonb
)
WHERE id = 'va';

-- Verify
SELECT id, 
       parameter_schema->'tp_ticks'->>'max' as tp_max,
       parameter_schema->'sl_ticks'->>'max' as sl_max
FROM strategy_types;
