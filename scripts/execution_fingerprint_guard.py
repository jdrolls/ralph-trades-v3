#!/usr/bin/env python3
"""Execution-fingerprint drift guard (#1901 item 6).

``scripts/archetype_verify.py::EXECUTION_FINGERPRINT_COMPONENTS`` holds
hand-bumped semantic versions; archetype certificates are keyed on the
fingerprint derived from them.  A material change to the code implementing a
component must bump that component's version, otherwise reusable certificates
would vouch for an executable mechanism that no longer exists.

``scripts/execution_fingerprint_sources.json`` maps each component to the
functions (``path`` + qualified ``symbol``) that implement it, with a
normalized-AST hash and the component version it was recorded at.

Normalization (so cosmetic edits never trip the guard):
  * parsed with ``ast`` — comments and whitespace do not exist;
  * docstrings removed from every function/class body;
  * bare logging statements removed (``log.info(...)`` / ``logger.*`` /
    ``logging.*`` expression statements — message wording is not semantics);
  * type annotations removed;
  * multi-line string literals (embedded SQL) lose `--` line comments and
    whitespace runs collapse;
  * serialized with a version-stable walker that omits ``None``/empty fields,
    so the hash is identical across Python 3.11-3.13 ``ast`` shapes.

Commands:
  check                         exit 1 if any component drifted (CI/test entry)
  record                        refresh hashes; refuses an unbumped semantic
                                change unless --acknowledge-nonsemantic REASON
  diff-since REV                list mapped symbols whose normalized source
                                differs between git REV and the working tree

Standard library only: never imports the files it inspects.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import re
import subprocess
import sys
from datetime import date
from pathlib import Path
from typing import Iterable, Optional

MANIFEST_SCHEMA = "execution-fingerprint-sources/v1"
DEFAULT_MANIFEST = Path("scripts/execution_fingerprint_sources.json")
COMPONENTS_FILE = Path("scripts/archetype_verify.py")
COMPONENTS_NAME = "EXECUTION_FINGERPRINT_COMPONENTS"

_LOG_RECEIVERS = frozenset({"log", "logger", "_log", "_logger", "logging", "LOG"})
_LOG_METHODS = frozenset({
    "debug", "info", "warning", "warn", "error", "exception", "critical", "log",
})
# Fields that never carry execution semantics.
_SKIP_FIELDS = frozenset({"type_comment", "kind", "annotation", "returns", "ctx"})


class GuardError(Exception):
    """Operator-actionable refusal."""


class SymbolNotFound(GuardError):
    pass


# --------------------------------------------------------------------------
# Normalized hashing
# --------------------------------------------------------------------------

def _is_docstring(stmt: ast.stmt) -> bool:
    return (
        isinstance(stmt, ast.Expr)
        and isinstance(stmt.value, ast.Constant)
        and isinstance(stmt.value.value, str)
    )


def _is_log_statement(stmt: ast.stmt) -> bool:
    if not (isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call)):
        return False
    func = stmt.value.func
    if not isinstance(func, ast.Attribute) or func.attr not in _LOG_METHODS:
        return False
    recv = func.value
    if isinstance(recv, ast.Name):
        return recv.id in _LOG_RECEIVERS
    # self.log.info(...) / self._logger.warning(...)
    return isinstance(recv, ast.Attribute) and recv.attr in _LOG_RECEIVERS


class _Strip(ast.NodeTransformer):
    def _clean_body(self, body: list) -> list:
        out = []
        for i, stmt in enumerate(body):
            if i == 0 and _is_docstring(stmt):
                continue
            if _is_log_statement(stmt):
                continue
            out.append(stmt)
        return out

    def generic_visit(self, node):
        super().generic_visit(node)
        for field in ("body", "orelse", "finalbody"):
            value = getattr(node, field, None)
            if isinstance(value, list) and value and isinstance(value[0], ast.stmt):
                setattr(node, field, self._clean_body(value))
        return node


def _serialize(node) -> object:
    if isinstance(node, ast.AST):
        fields = {}
        for name in node._fields:
            if name in _SKIP_FIELDS:
                continue
            value = getattr(node, name, None)
            if value is None or value == []:
                continue
            fields[name] = _serialize(value)
        return [type(node).__name__, fields]
    if isinstance(node, list):
        return [_serialize(item) for item in node]
    if isinstance(node, (bytes, complex)):
        return [type(node).__name__, repr(node)]
    if isinstance(node, float):
        return ["float", repr(node)]
    if isinstance(node, str) and "\n" in node:
        return _normalize_multiline_string(node)
    return node


_SQL_LINE_COMMENT = re.compile(r"--[^\n]*")
_WS = re.compile(r"\s+")


def _normalize_multiline_string(value: str) -> str:
    """Multi-line literals in the mapped code are SQL (``text(\"\"\"...\"\"\")``);
    their ``--`` comments and indentation are not semantics."""
    return _WS.sub(" ", _SQL_LINE_COMMENT.sub("", value)).strip()


def _find_symbol(tree: ast.Module, symbol: str) -> ast.AST:
    scope: Iterable[ast.stmt] = tree.body
    parts = symbol.split(".")
    for depth, part in enumerate(parts):
        found = None
        for node in scope:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name == part:
                found = node
            elif depth == 0 and len(parts) == 1 and isinstance(node, ast.Assign):
                if any(isinstance(t, ast.Name) and t.id == part for t in node.targets):
                    found = node.value
            elif depth == 0 and len(parts) == 1 and isinstance(node, ast.AnnAssign):
                if isinstance(node.target, ast.Name) and node.target.id == part and node.value is not None:
                    found = node.value
        if found is None:
            raise SymbolNotFound(f"symbol {symbol!r} not found (missing part {part!r})")
        if depth < len(parts) - 1:
            if not isinstance(found, ast.ClassDef):
                raise SymbolNotFound(f"symbol {symbol!r}: {part!r} is not a class")
            scope = found.body
        else:
            return found
    raise SymbolNotFound(symbol)  # pragma: no cover


def symbol_hash_from_source(source: str, symbol: str) -> str:
    node = _find_symbol(ast.parse(source), symbol)
    node = _Strip().visit(node)
    payload = json.dumps(_serialize(node), sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(payload.encode()).hexdigest()


def _symbol_hash(root: Path, path: str, symbol: str, cache: dict) -> str:
    if path not in cache:
        file_path = root / path
        if not file_path.is_file():
            raise SymbolNotFound(f"{path}::{symbol}: file does not exist")
        cache[path] = file_path.read_text()
    try:
        return symbol_hash_from_source(cache[path], symbol)
    except SymbolNotFound as exc:
        raise SymbolNotFound(f"{path}::{symbol}: {exc}") from None


# --------------------------------------------------------------------------
# Manifest + component versions
# --------------------------------------------------------------------------

def load_component_versions(root: Path) -> dict:
    tree = ast.parse((root / COMPONENTS_FILE).read_text())
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == COMPONENTS_NAME for t in node.targets
        ):
            return dict(ast.literal_eval(node.value))
    raise GuardError(f"{COMPONENTS_FILE}: {COMPONENTS_NAME} not found")


def _load_manifest(manifest_path: Path) -> dict:
    manifest = json.loads(manifest_path.read_text())
    if manifest.get("schema") != MANIFEST_SCHEMA:
        raise GuardError(f"{manifest_path}: unexpected schema {manifest.get('schema')!r}")
    return manifest


def _write_manifest(manifest_path: Path, manifest: dict) -> None:
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=False) + "\n")


def _ref(src: dict) -> str:
    return f"{src['path']}::{src['symbol']}"


def _problem(code: str, component: Optional[str], message: str, **extra) -> dict:
    return {"code": code, "component": component, "message": message, **extra}


def check(root: Path, manifest_path: Path) -> list[dict]:
    root = Path(root)
    manifest = _load_manifest(Path(manifest_path))
    versions = load_component_versions(root)
    components = manifest.get("components", {})
    problems: list[dict] = []
    cache: dict = {}

    for name in sorted(set(versions) - set(components)):
        problems.append(_problem(
            "unmapped_component", name,
            f"component {name!r} exists in {COMPONENTS_NAME} but has no source mapping in "
            f"{DEFAULT_MANIFEST}; add its implementing symbols then run `record`.",
        ))
    for name in sorted(set(components) - set(versions)):
        problems.append(_problem(
            "unknown_component", name,
            f"manifest component {name!r} is not in {COMPONENTS_NAME}; remove it from {DEFAULT_MANIFEST}.",
        ))

    for name in sorted(set(versions) & set(components)):
        entry = components[name]
        current_version = versions[name]
        if not entry.get("sources"):
            problems.append(_problem("unmapped_component", name, f"component {name!r} maps no sources"))
            continue
        changed, unrecorded = [], []
        for src in entry["sources"]:
            try:
                digest = _symbol_hash(root, src["path"], src["symbol"], cache)
            except SymbolNotFound as exc:
                problems.append(_problem(
                    "missing_symbol", name,
                    f"[{name}] mapped symbol no longer exists: {exc}. Update the mapping in "
                    f"{DEFAULT_MANIFEST} to the function that now implements this behavior, decide whether "
                    f"the move is semantic (bump {name!r} in {COMPONENTS_FILE}), then run `record`.",
                    symbol=_ref(src),
                ))
                continue
            if not src.get("sha256"):
                unrecorded.append(_ref(src))
            elif src["sha256"] != digest:
                changed.append(_ref(src))

        if entry.get("recorded_version") != current_version:
            problems.append(_problem(
                "version_changed", name,
                f"[{name}] version {entry.get('recorded_version')!r} -> {current_version!r}; "
                f"run `scripts/execution_fingerprint_guard.py record` to re-record source hashes.",
            ))
        elif changed:
            problems.append(_problem(
                "semantic_change_without_bump", name,
                f"[{name}] semantic source changed but component version is still "
                f"{current_version!r}: {', '.join(changed)}.\n"
                f"  Either bump {name!r} in {COMPONENTS_FILE}::{COMPONENTS_NAME} (invalidates only "
                f"certificates that depend on this fingerprint component) and run `record`,\n"
                f"  or, if the change cannot alter orders/fills/brackets/sizing/timing, run\n"
                f"  `scripts/execution_fingerprint_guard.py record --acknowledge-nonsemantic \"<reason>\"`.",
                symbols=changed,
            ))
        if unrecorded:
            problems.append(_problem(
                "unrecorded", name,
                f"[{name}] symbols without a recorded hash: {', '.join(unrecorded)}; run `record`.",
                symbols=unrecorded,
            ))
    return problems


def record(root: Path, manifest_path: Path, acknowledge_nonsemantic: Optional[str] = None) -> dict:
    """Refresh hashes. Returns {component: [changed symbols]} actually rewritten."""
    root = Path(root)
    manifest_path = Path(manifest_path)
    manifest = _load_manifest(manifest_path)
    versions = load_component_versions(root)
    components = manifest.get("components", {})
    missing = sorted(set(versions) - set(components))
    if missing:
        raise GuardError(f"components without a source mapping: {missing}; add them to {manifest_path}")
    extra = sorted(set(components) - set(versions))
    if extra:
        raise GuardError(f"manifest components not in {COMPONENTS_NAME}: {extra}")

    cache: dict = {}
    plan: dict = {}
    refusals: list[str] = []
    for name, entry in components.items():
        bumped = entry.get("recorded_version") != versions[name]
        changed = []
        new_hashes = {}
        for src in entry["sources"]:
            digest = _symbol_hash(root, src["path"], src["symbol"], cache)  # raises if missing
            new_hashes[_ref(src)] = digest
            if src.get("sha256") and src["sha256"] != digest:
                changed.append(_ref(src))
        if changed and not bumped and not acknowledge_nonsemantic:
            refusals.append(f"[{name}] {', '.join(changed)}")
        plan[name] = (bumped, changed, new_hashes)

    if refusals:
        raise GuardError(
            "semantic source changed without a component version bump:\n  "
            + "\n  ".join(refusals)
            + f"\nBump the component in {COMPONENTS_FILE}::{COMPONENTS_NAME}, or pass "
            "--acknowledge-nonsemantic \"<reason>\" if the change cannot alter execution."
        )

    rewritten: dict = {}
    for name, (bumped, changed, new_hashes) in plan.items():
        entry = components[name]
        for src in entry["sources"]:
            src["sha256"] = new_hashes[_ref(src)]
        if changed and not bumped:
            entry.setdefault("acknowledgments", []).append({
                "date": date.today().isoformat(),
                "version": versions[name],
                "reason": acknowledge_nonsemantic,
                "symbols": changed,
            })
        entry["recorded_version"] = versions[name]
        if changed:
            rewritten[name] = changed
    _write_manifest(manifest_path, manifest)
    return rewritten


def _git_source(root: Path, rev: str, path: str) -> Optional[str]:
    proc = subprocess.run(
        ["git", "-C", str(root), "show", f"{rev}:{path}"], capture_output=True, text=True,
    )
    return proc.stdout if proc.returncode == 0 else None


def _hash_or_none(source: Optional[str], symbol: str) -> Optional[str]:
    if source is None:
        return None
    try:
        return symbol_hash_from_source(source, symbol)
    except SymbolNotFound:
        return None


def diff_since(root: Path, manifest_path: Path, rev: str, to_rev: Optional[str] = None) -> list[dict]:
    """Mapped symbols whose normalized source differs between ``rev`` and
    ``to_rev`` (default: the working tree)."""
    root = Path(root)
    manifest = _load_manifest(Path(manifest_path))
    out = []
    old_cache: dict = {}
    new_cache: dict = {}
    for name, entry in manifest["components"].items():
        for src in entry["sources"]:
            path = src["path"]
            if path not in old_cache:
                old_cache[path] = _git_source(root, rev, path)
            if path not in new_cache:
                if to_rev is None:
                    file_path = root / path
                    new_cache[path] = file_path.read_text() if file_path.is_file() else None
                else:
                    new_cache[path] = _git_source(root, to_rev, path)
            old = _hash_or_none(old_cache[path], src["symbol"])
            new = _hash_or_none(new_cache[path], src["symbol"])
            if old != new:
                out.append({"component": name, "symbol": _ref(src),
                            "status": "added" if old is None else ("removed" if new is None else "changed")})
    return out


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def _default_root() -> Path:
    return Path(__file__).resolve().parents[1]


def main(argv: Optional[list[str]] = None) -> int:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--root", type=Path, default=None, help="repository root (default: this checkout)")
    common.add_argument("--manifest", type=Path, default=None, help="manifest path")
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_check = sub.add_parser("check", parents=[common], help="fail if any component drifted")
    p_check.add_argument("--json", action="store_true")
    p_rec = sub.add_parser("record", parents=[common], help="refresh recorded hashes")
    p_rec.add_argument("--acknowledge-nonsemantic", metavar="REASON", default=None)
    p_diff = sub.add_parser("diff-since", parents=[common], help="symbols changed since a git revision")
    p_diff.add_argument("rev")
    p_diff.add_argument("--to", dest="to_rev", default=None, help="compare against this revision instead of the working tree")
    p_diff.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    root = (args.root or _default_root()).resolve()
    manifest = args.manifest or (root / DEFAULT_MANIFEST)
    try:
        if args.cmd == "check":
            problems = check(root, manifest)
            if args.json:
                print(json.dumps({"ok": not problems, "problems": problems}, indent=2))
            elif problems:
                for p in problems:
                    print(f"FAIL {p['code']}: {p['message']}")
            else:
                print("OK: every execution fingerprint component matches its recorded source hashes")
            return 1 if problems else 0
        if args.cmd == "record":
            if args.acknowledge_nonsemantic is not None and not args.acknowledge_nonsemantic.strip():
                raise GuardError("--acknowledge-nonsemantic needs a non-empty reason")
            rewritten = record(root, manifest, args.acknowledge_nonsemantic)
            print(json.dumps({"recorded": str(manifest), "changed": rewritten}, indent=2))
            return 0
        if args.cmd == "diff-since":
            rows = diff_since(root, manifest, args.rev, args.to_rev)
            if args.json:
                print(json.dumps(rows, indent=2))
            else:
                for r in rows:
                    print(f"{r['status']:8} {r['component']:40} {r['symbol']}")
            return 0
    except GuardError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    return 2  # pragma: no cover


if __name__ == "__main__":
    sys.exit(main())
