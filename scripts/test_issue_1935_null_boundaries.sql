-- Fixture for test_issue_1935_null_boundaries.sh; intentionally minimal schema.
CREATE TABLE runs (
  id uuid PRIMARY KEY, strategy_type_id text, instrument_id text,
  optimization_mode text, holdout_boundary timestamptz, provenance jsonb,
  train_start timestamptz, train_end timestamptz, holdout_end timestamptz, evaluated_start timestamptz, evaluated_end timestamptz,
  dataset_hash text, dataset_manifest jsonb, code_revision text, rule_version text, metric_version text,
  calendar_version text, fill_model_version text, source_contract_policy text, objective_identity text,
  trial_identity text, random_seed integer,
  marker text NOT NULL DEFAULT 'run-unchanged'
);
CREATE TABLE winners (
  id uuid PRIMARY KEY, run_id uuid REFERENCES runs(id), strategy_type_id text,
  instrument_id text, winner_mode text, status text, edge_status text, discovery_source text,
  discovery_data_end timestamp,
  assignment_eligible boolean, assignment_ineligible_reason text,
  edge_appeal_count integer, edge_appeal_at timestamptz, edge_appeal_outcome text,
  marker text NOT NULL DEFAULT 'winner-unchanged'
);
CREATE TABLE live_strategies (id serial PRIMARY KEY, winner_id uuid REFERENCES winners(id));
CREATE TABLE forward_test_bench (id serial PRIMARY KEY, winner_id uuid REFERENCES winners(id));
CREATE TABLE run_trade_artifacts (id serial PRIMARY KEY, run_id uuid REFERENCES runs(id));

INSERT INTO runs (id,strategy_type_id,instrument_id,optimization_mode) VALUES
 ('0b1bb9f1-507c-4864-a617-7b5270a8f7ec','donchian','MES.v.0','pa'),
 ('d27dfa05-cc37-4ca0-9d6f-551d6974132c','stoch_pop','MYM.v.0','pa');
INSERT INTO winners (id,run_id,strategy_type_id,instrument_id,winner_mode,status,edge_status,discovery_source,assignment_eligible,edge_appeal_count) VALUES
 ('67444abc-e955-495c-80f3-9f782f9be53b','0b1bb9f1-507c-4864-a617-7b5270a8f7ec','donchian','MES.v.0','pa','discovered','discovered','live',true,1),
 ('d8850bb7-4085-40c5-b52e-8184ca5cad4e','d27dfa05-cc37-4ca0-9d6f-551d6974132c','stoch_pop','MYM.v.0','pa','discovered','discovered','live',true,0);

INSERT INTO winners (id,status,assignment_eligible,edge_status,edge_appeal_count)
VALUES ('00000000-0000-0000-0000-000000000001','discovered',true,'edge_rejected',1);
