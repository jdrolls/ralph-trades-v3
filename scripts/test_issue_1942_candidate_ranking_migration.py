from pathlib import Path


MIGRATION = Path(__file__).with_name("migrate_2026-09-16_1942_candidate_ranking.sql")


def test_candidate_view_uses_only_technical_economic_fences():
    sql = MIGRATION.read_text()
    assert "e.integrity_status IN ('valid', 'partial')" in sql
    assert "e.optimization_mode = w.winner_mode" in sql
    assert "r.optimization_mode = w.winner_mode" in sql
    assert "e.net_received_cash IS NOT NULL" in sql
    for retired_gate in (
        "assignment_eligible IS TRUE",
        "sl_floor_status = 'pass'",
        "edge_status NOT IN",
        "gate_forward_test = 'passed'",
        "gate_execution_verified = 'passed'",
    ):
        assert retired_gate not in sql


def test_candidate_view_has_deterministic_single_row_grain_and_safe_ddl():
    sql = MIGRATION.read_text()
    assert "SET LOCAL lock_timeout = '3s'" in sql
    assert "ROW_NUMBER() OVER" in sql
    assert "PARTITION BY e.winner_id, e.firm, e.account_size" in sql
    assert "w.winner_mode = 'eval' AND e.stage = 'new_eval_attempt'" in sql
    assert "w.winner_mode = 'pa' AND e.stage = 'fresh_pa_conditional'" in sql
    assert "ORDER BY e.available_at DESC, e.evaluated_at DESC, e.id DESC" in sql
    assert "WHERE evidence_ordinal = 1" in sql
    assert "jsonb_typeof(e.lifecycle_result->'pass_rate') = 'number'" in sql


def test_candidate_migration_does_not_write_money_path_tables():
    sql = MIGRATION.read_text().upper()
    for table in ("LIVE_STRATEGIES", "PROP_FARM_ACCOUNTS"):
        assert f"UPDATE {table}" not in sql
        assert f"DELETE FROM {table}" not in sql
        assert f"INSERT INTO {table}" not in sql
