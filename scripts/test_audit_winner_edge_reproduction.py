#!/usr/bin/env python3
"""Safety checks for the issue #1933 reproduction harness."""
import ast
import hashlib
import json
from pathlib import Path
import tempfile
from typing import Any, Mapping


def test_declaration_hash_verification(source_path: Path):
    tree = ast.parse(source_path.read_text())
    names = {"_jsonable", "digest", "load_verified_declaration"}
    funcs = [node for node in tree.body
             if isinstance(node, ast.FunctionDef) and node.name in names]
    namespace = {"Any": Any, "Mapping": Mapping, "hashlib": hashlib,
                 "json": json, "Path": Path}
    module = ast.Module(body=funcs, type_ignores=[])
    exec(compile(ast.fix_missing_locations(module), str(source_path), "exec"), namespace)
    payload = {"entries": [{"winner_id": "w1"}]}
    declaration = dict(payload, declaration_hash=namespace["digest"](payload))
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "declaration.json"
        path.write_text(json.dumps(declaration))
        assert namespace["load_verified_declaration"](str(path)) == declaration
        declaration["entries"][0]["winner_id"] = "tampered"
        path.write_text(json.dumps(declaration))
        try:
            namespace["load_verified_declaration"](str(path))
        except ValueError as exc:
            assert "hash mismatch" in str(exc)
        else:
            raise AssertionError("tampered declaration was accepted")


def main():
    source_path = Path(__file__).parent / "audit_winner_edge_reproduction.py"
    source = source_path.read_text()
    assert "SET TRANSACTION READ ONLY" in source
    assert "UPDATE WINNERS" not in source.upper()
    assert '"edge_status": "edge_rejected" if is_appeal else "discovered"' in source
    assert '"reproduction_mode": "appeal" if row["stratum"] == "terminal_appeal"' in source
    test_declaration_hash_verification(source_path)
    print("PASS: audit_winner_edge_reproduction safety")


if __name__ == "__main__":
    main()
