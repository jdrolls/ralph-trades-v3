"""Offline safety/contract tests for the population observation runner."""
from pathlib import Path
import ast
import hashlib
import json
import sys

HERE = Path(__file__).parent
SOURCE = HERE / "edge_population_reassessment.py"


def test_runner_has_no_persistence_or_notification_sql():
    text = SOURCE.read_text()
    upper = text.upper()
    assert "UPDATE " not in upper
    assert "INSERT " not in upper
    assert "NOTIFY" not in upper
    assert "SET TRANSACTION READ ONLY" in upper
    tree = ast.parse(text)
    assert not any(isinstance(n, ast.Call) and getattr(n.func, "attr", "") in
                   {"persist_result", "_persist", "send_telegram"} for n in ast.walk(tree))


def test_manifest_and_jsonable_are_stable():
    namespace = {"hashlib": hashlib, "json": json}
    source = SOURCE.read_text()
    tree = ast.parse(source)
    keep = [n for n in tree.body if isinstance(n, ast.FunctionDef) and
            n.name in {"digest", "jsonable"}]
    exec(compile(ast.Module(body=keep, type_ignores=[]), str(SOURCE), "exec"), namespace)
    value = {"rows": [{"id": "b", "parameters": {"x": 1}}, {"id": "a"}]}
    assert namespace["digest"](value) == namespace["digest"](json.loads(json.dumps(value)))
    assert namespace["jsonable"](value) == value


def test_terminal_and_rejected_labels_are_explicit():
    text = SOURCE.read_text()
    assert "rejected_hypothetical_first_test" in text
    assert "terminal_stricter_control" in text
    assert "edge_rejected_final" in text


if __name__ == "__main__":
    raise SystemExit("use pytest")
