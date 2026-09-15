-- Economic table pre-data DDL inspected on production 2026-09-15. No account data.
--
--



SET statement_timeout = 0;
SET lock_timeout = 0;
SET idle_in_transaction_session_timeout = 0;
SET client_encoding = 'UTF8';
SET standard_conforming_strings = on;
SELECT pg_catalog.set_config('search_path', '', false);
SET check_function_bodies = false;
SET xmloption = content;
SET client_min_messages = warning;
SET row_security = off;

SET default_tablespace = '';

SET default_table_access_method = heap;

--
-- Name: economic_model_epoch_events; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.economic_model_epoch_events (
    event_id bigint NOT NULL,
    epoch_id bigint NOT NULL,
    event_type text NOT NULL,
    event_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
    actor text DEFAULT CURRENT_USER NOT NULL,
    reason text,
    CONSTRAINT economic_model_epoch_events_event_type_check CHECK ((event_type = ANY (ARRAY['prepared'::text, 'activated'::text, 'retired'::text, 'rolled_back'::text, 'abandoned'::text])))
);


--
-- Name: economic_model_epochs; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.economic_model_epochs (
    id bigint NOT NULL,
    epoch_key text NOT NULL,
    model_version text NOT NULL,
    cost_model_version text NOT NULL,
    fill_model_version text NOT NULL,
    rule_version text NOT NULL,
    source_revision text NOT NULL,
    source_snapshot_id text NOT NULL,
    source_snapshot_hash text NOT NULL,
    data_as_of timestamp with time zone NOT NULL,
    effective_at timestamp with time zone NOT NULL,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    metadata jsonb DEFAULT '{}'::jsonb NOT NULL,
    objective_identity text,
    CONSTRAINT economic_model_epochs_key_present CHECK ((btrim(epoch_key) <> ''::text)),
    CONSTRAINT economic_model_epochs_objective_identity_check CHECK (((objective_identity IS NULL) OR (btrim(objective_identity) <> ''::text))),
    CONSTRAINT economic_model_epochs_source_present CHECK (((btrim(source_revision) <> ''::text) AND (btrim(source_snapshot_id) <> ''::text) AND (btrim(source_snapshot_hash) <> ''::text))),
    CONSTRAINT economic_model_epochs_versions_present CHECK (((btrim(model_version) <> ''::text) AND (btrim(cost_model_version) <> ''::text) AND (btrim(fill_model_version) <> ''::text) AND (btrim(rule_version) <> ''::text)))
);


--
-- Name: TABLE economic_model_epochs; Type: COMMENT; Schema: public; Owner: -
--

COMMENT ON TABLE public.economic_model_epochs IS '#1899 immutable exact economic objective/provenance fence for strategy inventory re-evaluation.';


--
-- Name: COLUMN economic_model_epochs.objective_identity; Type: COMMENT; Schema: public; Owner: -
--

COMMENT ON COLUMN public.economic_model_epochs.objective_identity IS '#1899 exact objective/mode identity; NULL legacy epochs cannot become current.';


--
-- Name: winner_economic_evaluations; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.winner_economic_evaluations (
    id bigint NOT NULL,
    evaluation_key text NOT NULL,
    winner_id uuid NOT NULL,
    epoch_id bigint NOT NULL,
    firm text NOT NULL,
    product text NOT NULL,
    plan text NOT NULL,
    stage text NOT NULL,
    account_size integer NOT NULL,
    horizon_days integer NOT NULL,
    currency text NOT NULL,
    model_version text NOT NULL,
    cost_model_version text NOT NULL,
    fill_model_version text NOT NULL,
    rule_version text NOT NULL,
    source_snapshot_id text NOT NULL,
    source_snapshot_hash text NOT NULL,
    source_revision text NOT NULL,
    data_start_at timestamp with time zone,
    data_end_at timestamp with time zone,
    data_as_of timestamp with time zone NOT NULL,
    evaluated_at timestamp with time zone NOT NULL,
    available_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    gross_cash_received numeric(20,6),
    trader_cash_received numeric(20,6),
    account_withdrawal_debits numeric(20,6),
    evaluation_fees numeric(20,6),
    activation_fees numeric(20,6),
    renewal_fees numeric(20,6),
    payout_fees numeric(20,6),
    transaction_fees numeric(20,6),
    total_fees numeric(20,6),
    net_received_cash numeric(20,6),
    expected_purchase_outlay numeric(20,6),
    uncertainty_method text,
    effective_sample_size numeric(20,6),
    sample_count integer,
    censored_count integer,
    net_cash_stddev numeric(20,6),
    net_cash_p05 numeric(20,6),
    net_cash_p50 numeric(20,6),
    net_cash_p95 numeric(20,6),
    integrity_status text NOT NULL,
    integrity_reasons jsonb DEFAULT '[]'::jsonb NOT NULL,
    source_completeness numeric(6,5),
    lifecycle_result jsonb DEFAULT '{}'::jsonb NOT NULL,
    lifecycle_starts jsonb DEFAULT '[]'::jsonb NOT NULL,
    provenance jsonb DEFAULT '{}'::jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    objective_identity text,
    optimization_mode text,
    product_rule_version text,
    CONSTRAINT winner_economic_evaluations_account_positive CHECK ((account_size > 0)),
    CONSTRAINT winner_economic_evaluations_completeness_range CHECK (((source_completeness IS NULL) OR ((source_completeness >= (0)::numeric) AND (source_completeness <= (1)::numeric)))),
    CONSTRAINT winner_economic_evaluations_effective_sample CHECK (((effective_sample_size IS NULL) OR ((effective_sample_size >= (0)::numeric) AND ((sample_count IS NULL) OR (effective_sample_size <= (sample_count)::numeric))))),
    CONSTRAINT winner_economic_evaluations_horizon_positive CHECK ((horizon_days > 0)),
    CONSTRAINT winner_economic_evaluations_identity_present CHECK (((btrim(firm) <> ''::text) AND (btrim(product) <> ''::text) AND (btrim(plan) <> ''::text) AND (btrim(stage) <> ''::text) AND (btrim(currency) <> ''::text))),
    CONSTRAINT winner_economic_evaluations_integrity_known CHECK ((integrity_status = ANY (ARRAY['valid'::text, 'partial'::text, 'unavailable'::text, 'deferred'::text, 'invalid'::text]))),
    CONSTRAINT winner_economic_evaluations_json_shapes CHECK (((jsonb_typeof(integrity_reasons) = 'array'::text) AND (jsonb_typeof(lifecycle_result) = 'object'::text) AND (jsonb_typeof(lifecycle_starts) = 'array'::text) AND (jsonb_typeof(provenance) = 'object'::text))),
    CONSTRAINT winner_economic_evaluations_key_present CHECK ((btrim(evaluation_key) <> ''::text)),
    CONSTRAINT winner_economic_evaluations_nonnegative_counts CHECK ((((sample_count IS NULL) OR (sample_count >= 0)) AND ((censored_count IS NULL) OR (censored_count >= 0)))),
    CONSTRAINT winner_economic_evaluations_nonnegative_fees CHECK ((((evaluation_fees IS NULL) OR (evaluation_fees >= (0)::numeric)) AND ((activation_fees IS NULL) OR (activation_fees >= (0)::numeric)) AND ((renewal_fees IS NULL) OR (renewal_fees >= (0)::numeric)) AND ((payout_fees IS NULL) OR (payout_fees >= (0)::numeric)) AND ((transaction_fees IS NULL) OR (transaction_fees >= (0)::numeric)) AND ((total_fees IS NULL) OR (total_fees >= (0)::numeric)) AND ((expected_purchase_outlay IS NULL) OR (expected_purchase_outlay >= (0)::numeric)))),
    CONSTRAINT winner_economic_evaluations_optimization_mode_check CHECK (((optimization_mode IS NULL) OR (optimization_mode = ANY (ARRAY['eval'::text, 'pa'::text])))),
    CONSTRAINT winner_economic_evaluations_product_rule_version_check CHECK (((product_rule_version IS NULL) OR (btrim(product_rule_version) <> ''::text))),
    CONSTRAINT winner_economic_evaluations_source_present CHECK (((btrim(source_revision) <> ''::text) AND (btrim(source_snapshot_id) <> ''::text) AND (btrim(source_snapshot_hash) <> ''::text))),
    CONSTRAINT winner_economic_evaluations_stage_known CHECK ((stage = ANY (ARRAY['new_eval_attempt'::text, 'fresh_pa_conditional'::text, 'continuation'::text]))),
    CONSTRAINT winner_economic_evaluations_time_order CHECK ((((data_end_at IS NULL) OR (data_start_at IS NULL) OR (data_end_at >= data_start_at)) AND (evaluated_at >= data_as_of))),
    CONSTRAINT winner_economic_evaluations_versions_present CHECK (((btrim(model_version) <> ''::text) AND (btrim(cost_model_version) <> ''::text) AND (btrim(fill_model_version) <> ''::text) AND (btrim(rule_version) <> ''::text)))
);


--
-- Name: TABLE winner_economic_evaluations; Type: COMMENT; Schema: public; Owner: -
--

COMMENT ON TABLE public.winner_economic_evaluations IS '#1899 immutable, idempotently published winner economics; never update or delete an evidence row.';


--
-- Name: economic_model_epoch_events_event_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

ALTER TABLE public.economic_model_epoch_events ALTER COLUMN event_id ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME public.economic_model_epoch_events_event_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);


--
-- Name: economic_model_epochs_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

ALTER TABLE public.economic_model_epochs ALTER COLUMN id ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME public.economic_model_epochs_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);


--
-- Name: winner_economic_evaluations_id_seq; Type: SEQUENCE; Schema: public; Owner: -
--

ALTER TABLE public.winner_economic_evaluations ALTER COLUMN id ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME public.winner_economic_evaluations_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);


--
--


