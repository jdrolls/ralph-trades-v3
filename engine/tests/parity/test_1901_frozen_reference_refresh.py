"""#1901 GAP-1 parity: a refresh does not replace a seat's frozen strategy.

Runs without a database (the parity suite forbids skips). The PostgreSQL
half — the winners trigger actually rejecting a refresh of a live-referenced
winner, end to end with the real loader — lives in
``tests/test_1901_frozen_reference.py::test_pg_refresh_*`` (``RALPH_TEST_PG``).

Here:
1. the trigger's frozen column list covers every winners column the live
   executor loads and every winners column the contract's executable section
   reads (minus declared research-only provenance), so code and DB cannot drift;
2. after a "refresh" mutates the current winner params, the audit reference for
   the seat is still the FIRST persisted contract and the change is reported.
"""
from __future__ import annotations

import importlib.util
import json
import re
import uuid
from pathlib import Path

from src.live import execution_contract as ec

ROOT = Path(__file__).resolve().parents[3]
MIGRATION = ROOT / "scripts" / "migrate_2026-10-09_1901_frozen_winner_reference.sql"
EXECUTOR = ROOT / "engine" / "src" / "live" / "executor.py"

# Winner columns the contract reads that are NOT executor behavior and have
# legitimate post-assignment writers (session_grid_score, refinement) or are
# cost/evaluation identity (cost_model section).
NOT_FROZEN = {
    "id",  # PK; covered by the trigger anyway
    "best_session", "session_selected_window", "refined_run_id",
    "edge_fill_model", "edge_gate_version", "metric_version", "metrics_entry_model",
}


def _frozen_columns() -> set[str]:
    sql = MIGRATION.read_text()
    match = re.search(r"CREATE TRIGGER winners_frozen_live_reference\s+BEFORE UPDATE OF (.*?)\s+ON winners", sql, re.S)
    assert match, "trigger column list not found"
    return {c.strip() for c in match.group(1).split(",")}


def test_trigger_covers_every_winner_column_the_executor_loads():
    source = EXECUTOR.read_text()
    start = source.index('"""Load enabled strategies from database."""')
    query = source[start:source.index('""")', source.index('text("""', start))]
    executor_cols = set(re.findall(r"\bw\.([a-z_]+)", query))
    assert {"parameters", "strategy_type_id", "instrument_id", "name"} <= executor_cols
    assert executor_cols - {"id"} <= _frozen_columns()


def test_trigger_covers_every_executable_winner_column_of_the_contract():
    loader_cols = set(re.findall(r"\bw\.([a-z_]+) AS w_", ec.LOADER_SQL))
    assert "parameters" in loader_cols
    assert loader_cols - NOT_FROZEN <= _frozen_columns()
    # and the trigger freezes nothing the session-grid / refinement writers own
    assert not (_frozen_columns() & (NOT_FROZEN - {"id"}))


def _audit():
    spec = importlib.util.spec_from_file_location(
        "post_market_audit_parity_1901", ROOT / "scripts" / "post_market_audit.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_refresh_of_current_params_does_not_replace_the_audit_reference():
    pma = _audit()
    winner = "22222222-2222-2222-2222-222222222222"
    frozen = {"sl_ticks": 24, "tp_ticks": 48, "lookback": 5}
    first = {"id": 1, "executable_hash": "sha256:" + "a" * 64, "recorded_at": "2026-10-09",
             "contract": {"executable": {
                 "strategy": {"winner_id": winner, "strategy_type_id": "orb", "parameters": frozen},
                 "instrument": {"winner_instrument_id": "ES.v.0"}}}}
    refreshed = json.dumps({"sl_ticks": 40, "tp_ticks": 80, "lookback": 5})
    seat = (77, "orb", "ES.v.0", refreshed, "SimRalph-77", 1.0, None, None, None, None,
            "Mon,Tue,Wed,Thu,Fri", "live", 1, uuid.UUID(winner), None, 5)

    # restart / re-run: resolving twice gives the same frozen reference
    for _ in range(2):
        strats, info = pma.resolve_frozen_reference([seat], {77: first})
        assert json.loads(strats[0][3]) == frozen
        assert info[77]["reference_source"] == pma.REFERENCE_SOURCE_FIRST_CONTRACT
        assert {c["key"] for c in info[77]["drift"]["changes"]} == {"sl_ticks", "tp_ticks"}
    text = "\n".join(pma.render_frozen_reference_lines(info))
    assert 'frozen_contract_drift Strategy 77 kind="parameters"' in text
