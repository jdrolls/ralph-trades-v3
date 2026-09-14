"""Issue #767 contract test: data_end_timestamp is captured by the single
scorer and persisted by score_winners_for_firms.py on BOTH a fresh INSERT and
an ON CONFLICT update (the stale-conflict path #767 reported).

Pure AST/string checks — no engine deps, collection-order/pollution-immune.
Locks the three-place invariant (scorer return x2, writer INSERT/VALUES/UPDATE)
against regression without needing the DataLoader/backtest stack.
"""
import ast
import os

HERE = os.path.dirname(__file__)
ENGINE = os.path.join(HERE, "..", "engine", "src", "core", "firm_configs.py")
WRITER = os.path.join(HERE, "score_winners_for_firms.py")


def _func_source(path, name):
    with open(path) as f:
        src = f.read()
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == name:
            seg = ast.get_source_segment(src, node)
            assert seg is not None
            return seg
    raise AssertionError(f"{name} not found in {path}")


def test_score_winner_for_firm_returns_data_end_timestamp_in_both_dicts():
    body = _func_source(ENGINE, "score_winner_for_firm")
    # Derived from the actual loaded frame (the real "data through" timestamp),
    # computed only after the .empty guard so .index.max() is a real Timestamp.
    assert "df_1m.index.max()" in body, \
        "data_end_timestamp must derive from the loaded frame's max bar"
    # Present in every return dict: no-trades, contract-incompatible, and the
    # normal supported result.
    assert body.count('"data_end_timestamp": data_end_timestamp') == 3, \
        "every score_winner_for_firm result must carry data_end_timestamp"


def test_writer_persists_data_end_timestamp_on_insert_and_conflict():
    with open(WRITER) as f:
        sql = f.read()
    assert "contract_compatible, data_end_timestamp," in sql, \
        "INSERT column list must include data_end_timestamp"
    assert ":cc, :det," in sql, \
        "VALUES list must bind :det for data_end_timestamp"
    assert "data_end_timestamp = EXCLUDED.data_end_timestamp" in sql, \
        "ON CONFLICT DO UPDATE SET must refresh data_end_timestamp (stale-conflict path #767)"
    assert 'result.get("data_end_timestamp")' in sql, \
        ":det must bind from the scorer result, not a constant"
