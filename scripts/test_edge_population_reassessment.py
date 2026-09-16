"""Offline safety/contract tests for the population observation runner."""
from pathlib import Path
import ast
import hashlib
import json
import sys
import types
import pytest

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


def test_cache_guard_rejects_missing_and_changed_symbols(monkeypatch):
    namespace = {"hashlib": hashlib, "json": json, "math": __import__("math")}
    tree = ast.parse(SOURCE.read_text())
    keep = [n for n in tree.body if isinstance(n, ast.FunctionDef) and
            n.name in {"digest", "jsonable", "cache_receipt", "source_signature_receipt", "assert_cache_unchanged"}]
    exec(compile(ast.Module(body=keep, type_ignores=[]), str(SOURCE), "exec"), namespace)
    class Loader:
        class Frame:
            columns = ["Close"]
            index = types.SimpleNamespace(min=lambda: 1, max=lambda: 1)
            def __len__(self): return 1
        _global_cache = {"ES": Frame()}
        _global_cache_signatures = {"ES": "one"}
        _global_cache_provenance = {"ES": {}}
        def _matching_source_paths(self, symbol): return [symbol]
    fake = types.ModuleType("src.data.loader")
    fake.DataLoader = Loader
    disk_signature = ["one"]
    fake.source_signature = lambda paths: disk_signature[0]
    monkeypatch.setitem(sys.modules, "src.data.loader", fake)
    pandas = types.ModuleType("pandas")
    pandas.util = types.SimpleNamespace(hash_pandas_object=lambda frame, index=True:
                                        types.SimpleNamespace(values=types.SimpleNamespace(tobytes=lambda: b"frame")))
    monkeypatch.setitem(sys.modules, "pandas", pandas)
    expected = {"cache_hash": "unused", "signature_hash": namespace["digest"]([("ES", "one")])}
    with pytest.raises(RuntimeError, match="missing"):
        namespace["assert_cache_unchanged"](expected, [{"instrument_id": "NQ.v.0"}])
    disk_signature[0] = "replaced-on-disk"
    with pytest.raises(RuntimeError, match="changed"):
        namespace["assert_cache_unchanged"](expected, [{"instrument_id": "ES.v.0"}])


def test_resume_and_checkpoint_guards_are_present():
    text = SOURCE.read_text()
    assert "duplicate winner ID in results JSONL" in text
    assert "incomplete result coverage" in text
    assert "os.fsync(out.fileno())" in text
    assert "source revision differs" in text


if __name__ == "__main__":
    raise SystemExit("use pytest")
