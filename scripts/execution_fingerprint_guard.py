#!/usr/bin/env python3
"""Execution-fingerprint drift guard (#1901 item 6).

``scripts/archetype_verify.py::EXECUTION_FINGERPRINT_COMPONENTS`` holds
hand-bumped semantic versions; archetype certificates are keyed on the
fingerprint derived from them.  A material change to the code implementing a
component must bump that component's version, otherwise reusable certificates
would vouch for an executable mechanism that no longer exists.

Scoped bumps (#2182): ``EXECUTION_FINGERPRINT_SCOPED_OVERRIDES`` holds
``{component: {"<dimension>:<value>": version}}``.  A component's recorded
version identity is its base version plus its scoped overrides, so adding or
changing an override is a valid bump of that component (only matching
archetype keys get a new fingerprint).  Dropping an override without a base
bump is refused (``scoped_override_removed_without_bump``), and so is a base
bump that leaves any override at its old version
(``stale_scoped_override_on_base_bump``): rewrite or remove each one.

``scripts/execution_fingerprint_sources.json`` maps each component to the
functions (``path`` + qualified ``symbol``) that implement it, with a
normalized-AST hash and the component version it was recorded at.

Two layers:
  1. Function attribution: mapped symbols (with callee/dependency closure and
     audited infrastructure-only waivers) say WHICH component to bump.
  2. File-level backstop: every file in the execution-path module set has a
     recorded normalized-AST hash; any change fails (`unacknowledged_module_change`)
     unless every component whose mapped functions changed there is bumped, or
     the file change is recorded with --acknowledge-nonsemantic.  New files fail
     until recorded.  Waivers affect attribution only and cannot hide a change.

Normalization (so cosmetic edits never trip the guard):
  * parsed with ``ast`` — comments and whitespace do not exist;
  * docstrings removed from every function/class body;
  * NOTHING else is dropped: annotations, ``Field(...)`` arguments and every
    AST field are hashed (annotations are runtime-significant for pydantic);
  * logging calls ARE hashed (argument purity cannot be proven: properties,
    ``__getitem__`` and operators can run code), and string literals,
    including embedded SQL, are hashed verbatim; such edits need
    ``record --acknowledge-nonsemantic``;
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
import copy
import functools
import ast
import hashlib
import io
import json
import re
import subprocess
import sys
import tokenize
from datetime import date
from pathlib import Path
from typing import Iterable, Optional

MANIFEST_SCHEMA = "execution-fingerprint-sources/v1"
DEFAULT_MANIFEST = Path("scripts/execution_fingerprint_sources.json")
COMPONENTS_FILE = Path("scripts/archetype_verify.py")
COMPONENTS_NAME = "EXECUTION_FINGERPRINT_COMPONENTS"
SCOPED_OVERRIDES_NAME = "EXECUTION_FINGERPRINT_SCOPED_OVERRIDES"
# Must equal archetype_verify.ARCHETYPE_KEY_DIMENSIONS (pinned by the test).
ARCHETYPE_KEY_DIMENSIONS = ("root", "scale", "entry_mechanic", "band")
SCOPED_MARKER = " +scoped"
APEX_FILE = Path("engine/src/core/apex.py")
STRATEGIES_FILE = Path("engine/src/strategies/__init__.py")

# Nothing in the AST is dropped: annotations are runtime-significant
# (pydantic coerces settings by them), and every other field is kept so the
# only normalization is the parser's own (comments, whitespace) plus
# docstrings of modules, classes and functions.
_SKIP_FIELDS: frozenset = frozenset()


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


class _Strip(ast.NodeTransformer):
    def _clean_body(self, body: list) -> list:
        out = []
        for i, stmt in enumerate(body):
            if i == 0 and _is_docstring(stmt):
                continue
            out.append(stmt)
        return out

    def generic_visit(self, node):
        super().generic_visit(node)
        # Docstrings only: the first string statement of a module, class or
        # function body.  No other statement is ever removed.
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            node.body = self._clean_body(node.body)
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
    if node is Ellipsis:
        return ["Ellipsis"]
    # String constants (including embedded SQL) are hashed verbatim: any
    # normalization inside a literal can collide distinct values.
    return node


def _assignment_stmt(node: ast.stmt, name: str) -> Optional[ast.stmt]:
    """The whole ``name = ...`` / ``name: T = ...`` statement, else None.  The
    statement is hashed in full: target, annotation (runtime-significant for
    pydantic settings), value, and every ``Field(...)`` argument."""
    if isinstance(node, ast.Assign):
        if any(isinstance(t, ast.Name) and t.id == name for t in node.targets):
            return node
    elif isinstance(node, ast.AnnAssign):
        if isinstance(node.target, ast.Name) and node.target.id == name:
            return node
    return None


def _find_symbol(tree: ast.Module, symbol: str) -> ast.AST:
    """Resolve ``func``, ``Class.method``, a module constant ``NAME``, or a class
    attribute/default ``Class.attr`` (``Settings.ralph_x``,
    ``SessionConfig.no_new_entries_minutes``)."""
    scope: Iterable[ast.stmt] = tree.body
    parts = symbol.split(".")
    for depth, part in enumerate(parts):
        last = depth == len(parts) - 1
        found = None
        for node in scope:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name == part:
                found = node
            elif last:
                stmt = _assignment_stmt(node, part)
                if stmt is not None:
                    found = stmt
        if found is None:
            raise SymbolNotFound(f"symbol {symbol!r} not found (missing part {part!r})")
        if not last:
            if not isinstance(found, ast.ClassDef):
                raise SymbolNotFound(f"symbol {symbol!r}: {part!r} is not a class")
            scope = found.body
        else:
            return found
    raise SymbolNotFound(symbol)  # pragma: no cover


@functools.lru_cache(maxsize=64)
def _parse(source) -> ast.Module:
    """Parse once per distinct source.  ``source`` is normally the file's raw
    BYTES so Python's own PEP 263 / BOM encoding detection applies exactly as
    the interpreter would.  Callers must never mutate the returned tree."""
    return compile(source, "<execution-fingerprint>", "exec", flags=ast.PyCF_ONLY_AST, dont_inherit=True)


ALLOWED_SOURCE_ENCODING = "utf-8"


def source_encoding(data: bytes) -> str:
    """Encoding Python would use for ``data`` (``utf-8-sig`` when a BOM is present)."""
    encoding, _lines = tokenize.detect_encoding(io.BytesIO(data).readline)
    return encoding


def source_encoding_problem(data: bytes) -> Optional[str]:
    """None when the file is plain UTF-8 (no BOM, no non-UTF-8 coding cookie)."""
    try:
        encoding = source_encoding(data)
    except SyntaxError as exc:  # e.g. BOM + conflicting cookie, unknown codec
        return f"invalid source encoding declaration ({exc})"
    if encoding == "utf-8-sig":
        return "UTF-8 byte-order mark present"
    if encoding != ALLOWED_SOURCE_ENCODING:
        return f"PEP 263 coding cookie declares {encoding!r}"
    try:
        data.decode("utf-8")
    except UnicodeDecodeError as exc:
        return f"not valid UTF-8 ({exc})"
    return None


def symbol_hash_from_source(source: str, symbol: str) -> str:
    node = _find_symbol(_parse(source), symbol)
    node = _Strip().visit(copy.deepcopy(node))
    payload = json.dumps(_serialize(node), sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(payload.encode()).hexdigest()


# --------------------------------------------------------------------------
# Dependency discovery: module constants, class defaults and settings that a
# mapped function reads.  Each must be mapped in the same component or waived
# in ``waived_dependencies`` with a reason; otherwise `check` fails.
# --------------------------------------------------------------------------

SETTINGS_PATH = "engine/src/config.py"
SETTINGS_CLASS = "Settings"
_SETTING_NAME = re.compile(r"^ralph_[a-z0-9_]+$")


def _assigned_names(body: Iterable[ast.stmt]) -> set:
    names = set()
    for node in body:
        if isinstance(node, ast.Assign):
            names.update(t.id for t in node.targets if isinstance(t, ast.Name))
        elif isinstance(node, ast.AnnAssign) and node.value is not None and isinstance(node.target, ast.Name):
            names.add(node.target.id)
    return names


def _module_file(root: Path, importer: str, module: Optional[str], level: int) -> Optional[str]:
    if level:
        base = Path(importer).parent
        for _ in range(level - 1):
            base = base.parent
        candidate = base.joinpath(*(module.split(".") if module else []))
    elif module and module.split(".")[0] == "src":
        candidate = Path("engine").joinpath(*module.split("."))
    else:
        return None
    for rel in (candidate.with_suffix(".py"), candidate / "__init__.py"):
        if (root / rel).is_file():
            return rel.as_posix()
    return None


def _imported_names(root: Path, path: str, nodes: Iterable[ast.AST]) -> dict:
    """local name -> (module path, original name) for in-repo ``from X import Y``."""
    out = {}
    for node in nodes:
        if isinstance(node, ast.ImportFrom):
            target = _module_file(root, path, node.module, node.level)
            if target is None:
                continue
            for alias in node.names:
                out[alias.asname or alias.name] = (target, alias.name)
    return out


_MODULE_IMPORTS: dict = {}


def _module_imports(root: Path, path: str, tree: ast.Module) -> dict:
    key = (str(root), path, id(tree))
    if key not in _MODULE_IMPORTS:
        _MODULE_IMPORTS[key] = _imported_names(root, path, tree.body)
    return _MODULE_IMPORTS[key]


def _docstring_node_ids(node: ast.AST) -> set:
    ids = set()
    for sub in ast.walk(node):
        body = getattr(sub, "body", None)
        if isinstance(body, list) and body and _is_docstring(body[0]):
            ids.add(id(body[0].value))
    return ids


def _read(root: Path, path: str, cache: dict) -> bytes:
    if path not in cache:
        file_path = root / path
        if not file_path.is_file():
            raise SymbolNotFound(f"{path}: file does not exist")
        cache[path] = file_path.read_bytes()
    return cache[path]


def discover_dependencies(root: Path, path: str, symbol: str, cache: dict) -> set:
    """Refs (``path::symbol``) of constants/defaults/settings read by a mapped
    function.  Functions and classes are not reported (see Coverage gaps)."""
    root = Path(root)
    tree = _parse(_read(root, path, cache))
    node = _find_symbol(tree, symbol)
    if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return set()
    # Docstrings contain no names, so discovery walks the parsed node directly.
    constants = _assigned_names(tree.body)
    imports = dict(_module_imports(root, path, tree))
    imports.update(_imported_names(root, path, ast.walk(node)))
    owner_name, owner_defaults = None, set()
    if "." in symbol:
        owner = _find_symbol(tree, symbol.rsplit(".", 1)[0])
        if isinstance(owner, ast.ClassDef):
            owner_name, owner_defaults = symbol.rsplit(".", 1)[0], _assigned_names(owner.body)
    target_constants: dict = {}
    settings_fields: Optional[set] = None
    doc_ids = _docstring_node_ids(node)
    deps = set()
    for sub in ast.walk(node):
        if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Load):
            if sub.id in constants:
                deps.add(f"{path}::{sub.id}")
            elif sub.id in imports:
                target, orig = imports[sub.id]
                if target not in target_constants:
                    target_constants[target] = _assigned_names(_parse(_read(root, target, cache)).body)
                if orig in target_constants[target]:
                    deps.add(f"{target}::{orig}")
        if (
            owner_name
            and isinstance(sub, ast.Attribute)
            and isinstance(sub.value, ast.Name)
            and sub.value.id in ("self", "cls")
            and sub.attr in owner_defaults
        ):
            deps.add(f"{path}::{owner_name}.{sub.attr}")
        setting = None
        if isinstance(sub, ast.Attribute) and _SETTING_NAME.match(sub.attr):
            setting = sub.attr
        elif (isinstance(sub, ast.Constant) and isinstance(sub.value, str) and id(sub) not in doc_ids
              and _SETTING_NAME.match(sub.value)):
            setting = sub.value
        if setting:
            if settings_fields is None:
                settings_fields = set()
                if (root / SETTINGS_PATH).is_file():
                    for top in _parse(_read(root, SETTINGS_PATH, cache)).body:
                        if isinstance(top, ast.ClassDef) and top.name == SETTINGS_CLASS:
                            settings_fields = _assigned_names(top.body)
            if setting in settings_fields:
                deps.add(f"{SETTINGS_PATH}::{SETTINGS_CLASS}.{setting}")
    deps.discard(f"{path}::{symbol}")
    return deps


def _defined_functions(body: Iterable[ast.stmt]) -> set:
    return {n.name for n in body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}


def discover_callees(root: Path, path: str, symbol: str, cache: dict) -> tuple:
    """Resolve calls inside a mapped function to in-repo functions.

    Returns ``(resolved, unresolved)``: ``resolved`` is a set of
    ``path::symbol`` refs for ``self._m()`` / ``cls._m()`` methods of the owning
    class, module-level functions of the same module, and functions imported
    from in-repo modules (``src.*`` or relative).  ``unresolved`` lists call
    expressions that cannot be resolved statically (attribute calls on other
    objects, ``getattr`` results, builtins and third-party code)."""
    root = Path(root)
    tree = _parse(_read(root, path, cache))
    node = _find_symbol(tree, symbol)
    if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return set(), []
    module_funcs = _defined_functions(tree.body)
    imports = dict(_module_imports(root, path, tree))
    imports.update(_imported_names(root, path, ast.walk(node)))
    owner_name, owner_methods = None, set()
    if "." in symbol:
        owner = _find_symbol(tree, symbol.rsplit(".", 1)[0])
        if isinstance(owner, ast.ClassDef):
            owner_name, owner_methods = symbol.rsplit(".", 1)[0], _defined_functions(owner.body)
    target_funcs: dict = {}
    nested_defs = {
        n.name for n in ast.walk(node)
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n is not node
    }
    resolved, unresolved = set(), []
    # Function *references* (callbacks, asyncio.to_thread(self._m, ...),
    # create_task targets, run_in_executor) are callees too.
    call_funcs = {id(s.func) for s in ast.walk(node) if isinstance(s, ast.Call)}
    for sub in ast.walk(node):
        if id(sub) in call_funcs:
            continue
        if (
            isinstance(sub, ast.Attribute)
            and isinstance(sub.ctx, ast.Load)
            and isinstance(sub.value, ast.Name)
            and owner_name
            and sub.value.id in ("self", "cls", owner_name)
            and sub.attr in owner_methods
        ):
            resolved.add(f"{path}::{owner_name}.{sub.attr}")
        elif isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Load) and sub.id not in nested_defs:
            if sub.id in module_funcs:
                resolved.add(f"{path}::{sub.id}")
            elif sub.id in imports:
                target, orig = imports[sub.id]
                if target not in target_funcs:
                    target_funcs[target] = _defined_functions(_parse(_read(root, target, cache)).body)
                if orig in target_funcs[target]:
                    resolved.add(f"{target}::{orig}")
    for sub in ast.walk(node):
        if not isinstance(sub, ast.Call):
            continue
        func = sub.func
        ref = None
        if isinstance(func, ast.Name):
            if func.id in module_funcs:
                ref = f"{path}::{func.id}"
            elif func.id in imports:
                target, orig = imports[func.id]
                if target not in target_funcs:
                    target_funcs[target] = _defined_functions(_parse(_read(root, target, cache)).body)
                if orig in target_funcs[target]:
                    ref = f"{target}::{orig}"
        elif (
            isinstance(func, ast.Attribute)
            and isinstance(func.value, ast.Name)
            and func.value.id in ("self", "cls", owner_name)
            and owner_name
            and func.attr in owner_methods
        ):
            ref = f"{path}::{owner_name}.{func.attr}"
        if ref is not None:
            resolved.add(ref)
        elif isinstance(func, ast.Name) and func.id in nested_defs:
            continue  # defined inside the mapped function: already part of its hash
        else:
            try:
                unresolved.append(ast.unparse(func))
            except Exception:  # pragma: no cover
                unresolved.append(type(func).__name__)
    resolved.discard(f"{path}::{symbol}")
    return resolved, unresolved


# A waived callee must be pure infrastructure (DB persistence, logging,
# telemetry, notification, settings read).  This audit is the mechanical part
# of that proof: it rejects a waiver whose body sends, cancels, flattens,
# quarantines, pauses or latches, or mutates executor order/gate state.
_ORDER_EFFECT_CALL = re.compile(
    r"(flatten|cancel|place_order|place_bracket|place_limit_bracket|send_webhook|closeposition|"
    r"quarantine|disable_strategy|enable_strategy|_set_daily_loss_latch|failure_pause|_execute_)",
    re.IGNORECASE,
)
_ORDER_STATE_ATTR = re.compile(
    r"^(_pending_orders|_pending_next_bar_entries|_failure_pause_until|_consecutive_failures|"
    r"current_position|orphan_quarantined_at|orphan_recovery_suppressed|_last_entry_bar_time|"
    r"entries_today|last_signal_time|_eval_pending_sim_accounts|_disabled_strategies|"
    r"_daily_loss_latch\w*|_flatten_pending|_sl_overlap_flatten_pending|live_quantity|"
    r"live_instrument_id|strategies|daily_pnl|unrealized_pnl)$"
)
_MUTATORS = frozenset({"pop", "discard", "add", "clear", "append", "update", "remove", "setdefault", "extend", "insert"})


def waiver_order_effects(root: Path, ref: str, cache: dict) -> list:
    """Order-affecting operations found in a waived function (empty == clean)."""
    path, symbol = ref.split("::", 1)
    node = _find_symbol(_parse(_read(Path(root), path, cache)), symbol)
    if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return []
    found = []

    def _state_target(t) -> Optional[str]:
        while isinstance(t, ast.Subscript):
            t = t.value
        if isinstance(t, ast.Attribute) and _ORDER_STATE_ATTR.match(t.attr):
            return t.attr
        return None

    for sub in ast.walk(node):
        if isinstance(sub, ast.Call):
            func = sub.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            if name and _ORDER_EFFECT_CALL.search(name):
                found.append(f"calls {name}()")
            if isinstance(func, ast.Attribute) and func.attr in _MUTATORS:
                attr = _state_target(func.value)
                if attr:
                    found.append(f"mutates {attr}.{func.attr}()")
        elif isinstance(sub, (ast.Assign, ast.AugAssign, ast.AnnAssign, ast.Delete)):
            targets = sub.targets if isinstance(sub, (ast.Assign, ast.Delete)) else [sub.target]
            for t in targets:
                attr = _state_target(t)
                if attr:
                    found.append(f"assigns {attr}")
    return sorted(set(found))


def _symbol_hash(root: Path, path: str, symbol: str, cache: dict) -> str:
    if path not in cache:
        file_path = root / path
        if not file_path.is_file():
            raise SymbolNotFound(f"{path}::{symbol}: file does not exist")
        cache[path] = file_path.read_bytes()
    try:
        return symbol_hash_from_source(cache[path], symbol)
    except SymbolNotFound as exc:
        raise SymbolNotFound(f"{path}::{symbol}: {exc}") from None


# --------------------------------------------------------------------------
# Manifest + component versions
# --------------------------------------------------------------------------

def _literal_assignment(root: Path, name: str, rel: Path = COMPONENTS_FILE, body=None):
    if body is None:
        file_path = Path(root) / rel
        if not file_path.is_file():
            raise GuardError(f"{rel}: file not found (needed to read {name})")
        body = _parse(file_path.read_bytes()).body
    for node in body:
        target = None
        if isinstance(node, ast.AnnAssign):
            target = node.target
        elif isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
        if isinstance(target, ast.Name) and target.id == name:
            try:
                return ast.literal_eval(node.value)
            except (ValueError, TypeError, SyntaxError, RecursionError, MemoryError) as exc:
                raise GuardError(f"{rel}: {name} must be a pure literal ({type(exc).__name__}: {exc})") from None
    return _MISSING


def _required_literal(root: Path, name: str, rel: Path = COMPONENTS_FILE, body=None):
    value = _literal_assignment(root, name, rel, body)
    if value is _MISSING:
        raise GuardError(f"{rel}: {name} not found")
    return value


def _apex_instrument_config(root: Path) -> dict:
    tree = _parse((Path(root) / APEX_FILE).read_bytes()) if (Path(root) / APEX_FILE).is_file() else None
    if tree is None:
        raise GuardError(f"{APEX_FILE}: file not found (root-scope validation needs INSTRUMENT_CONFIG)")
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == "ApexPhaseSimulator":
            config = _required_literal(root, "INSTRUMENT_CONFIG", APEX_FILE, node.body)
            if isinstance(config, dict) and config:
                return config
    raise GuardError(f"{APEX_FILE}: ApexPhaseSimulator.INSTRUMENT_CONFIG not found")


def known_scope_values(root: Path, dimension: str) -> frozenset:
    """Every value an archetype key can carry in ``dimension``; mirrors
    archetype_verify.known_scope_values without importing it (pinned by test)."""
    if dimension == "root":
        config = _apex_instrument_config(root)
        micros = {str(c["micro_equivalent"]).upper() for c in config.values()
                  if isinstance(c, dict) and c.get("micro_equivalent")}
        return frozenset(str(r).upper() for r in config) | frozenset(micros)
    if dimension == "scale":
        return frozenset(_required_literal(root, "ARCHETYPE_SCALES"))
    if dimension == "band":
        return frozenset(_required_literal(root, "ARCHETYPE_BANDS"))
    if dimension == "entry_mechanic":
        named = set(_required_literal(root, "ENTRY_MECHANIC_NAMED"))
        classified = set(_required_literal(root, "ENTRY_MECHANIC_STOP_BREAKOUT_TYPES")) | set(
            _required_literal(root, "ENTRY_MECHANIC_LIMIT_REVERT_TYPES"))
        registry = _required_literal_keys(root, "STRATEGY_REGISTRY", STRATEGIES_FILE)
        return frozenset(named | {f"type:{n.lower()}" for n in registry if n.lower() not in classified}
                         | {"type:unknown"})
    raise GuardError(f"unknown archetype key dimension {dimension!r}")


def _required_literal_keys(root: Path, name: str, rel: Path) -> list:
    file_path = Path(root) / rel
    if not file_path.is_file():
        raise GuardError(f"{rel}: file not found (needed to read {name})")
    for node in _parse(file_path.read_bytes()).body:
        target = node.target if isinstance(node, ast.AnnAssign) else (
            node.targets[0] if isinstance(node, ast.Assign) and len(node.targets) == 1 else None)
        if isinstance(target, ast.Name) and target.id == name and isinstance(node.value, ast.Dict):
            keys = node.value.keys
            if not keys or not all(isinstance(k, ast.Constant) and isinstance(k.value, str) for k in keys):
                raise GuardError(f"{rel}: {name} keys must all be string literals")
            return [k.value for k in keys]
    raise GuardError(f"{rel}: {name} not found")


_MISSING = object()


def load_base_component_versions(root: Path) -> dict:
    """``EXECUTION_FINGERPRINT_COMPONENTS`` exactly as declared."""
    value = _literal_assignment(root, COMPONENTS_NAME)
    if value is _MISSING:
        raise GuardError(f"{COMPONENTS_FILE}: {COMPONENTS_NAME} not found")
    return dict(value)


def load_scoped_overrides(root: Path, base: Optional[dict] = None) -> dict:
    """``EXECUTION_FINGERPRINT_SCOPED_OVERRIDES`` (#2182), validated.  Absent
    means no overrides.  Mirrors archetype_verify.resolve_execution_components'
    validation so a malformed override fails CI, not the nightly verifier."""
    value = _literal_assignment(root, SCOPED_OVERRIDES_NAME)
    if value is _MISSING:
        return {}
    if not isinstance(value, dict):
        raise GuardError(f"{COMPONENTS_FILE}: {SCOPED_OVERRIDES_NAME} must be a dict")
    base = load_base_component_versions(root) if base is None else base
    out: dict = {}
    for component, scopes in value.items():
        where = f"{COMPONENTS_FILE}::{SCOPED_OVERRIDES_NAME}[{component!r}]"
        if component not in base:
            raise GuardError(f"{where}: not a component of {COMPONENTS_NAME}")
        if not isinstance(scopes, dict) or not scopes:
            raise GuardError(f"{where}: must be a non-empty dict of {{'<dimension>:<value>': version}}")
        for scope, version in scopes.items():
            dimension, _, scope_value = str(scope).partition(":")
            if (not isinstance(scope, str) or dimension not in ARCHETYPE_KEY_DIMENSIONS
                    or not scope_value or "|" in scope_value):
                raise GuardError(
                    f"{where}: scope {scope!r} must be '<dimension>:<value>' with dimension in "
                    f"{ARCHETYPE_KEY_DIMENSIONS}")
            if scope_value not in known_scope_values(root, dimension):
                raise GuardError(
                    f"{where}: scope {scope!r} names no known {dimension} value; a typo'd scope matches "
                    f"no archetype key and would invalidate nothing")
            if not isinstance(version, str) or not version or version == base[component]:
                raise GuardError(
                    f"{where}[{scope!r}]: version must be a non-empty string different from the base "
                    f"{base[component]!r}")
        out[component] = dict(sorted(scopes.items()))
    return out


def scoped_version_identity(base_version: str, scopes: Optional[dict]) -> str:
    """The version string the manifest records for a component.  Identical to
    the base version when the component has no scoped override, so manifests
    recorded before #2182 do not churn; adding or changing a scoped override
    changes it, which the guard treats as a bump of that component."""
    if not scopes:
        return base_version
    return base_version + SCOPED_MARKER + json.dumps(
        dict(sorted(scopes.items())), sort_keys=True, separators=(",", ":"))


def split_version_identity(identity) -> tuple:
    """Inverse of scoped_version_identity: (base_version, {scope: version})."""
    text = str(identity or "")
    base, marker, rest = text.partition(SCOPED_MARKER)
    if not marker:
        return text, {}
    try:
        scopes = json.loads(rest)
    except ValueError:
        scopes = None
    if not isinstance(scopes, dict) or not scopes:
        # Never degrade to {}: that would hide a dropped override (fail-open).
        raise GuardError(f"unparseable scoped version identity {text!r}; re-record from a known-good manifest")
    return base, scopes


def load_component_versions(root: Path) -> dict:
    """{component: version identity} — the base version, extended with that
    component's scoped overrides when it has any."""
    base = load_base_component_versions(root)
    overrides = load_scoped_overrides(root, base)
    return {name: scoped_version_identity(version, overrides.get(name)) for name, version in base.items()}


def removed_scope_without_bump(recorded_identity, current_identity) -> list:
    """Scopes dropped from a component while its base version did not move.

    Dropping a scoped override reverts the matching keys to the base vector,
    i.e. back to a fingerprint certified BEFORE the scoped change, so it is
    accepted only together with a base-version bump that absorbs it."""
    old_base, old_scopes = split_version_identity(recorded_identity)
    new_base, new_scopes = split_version_identity(current_identity)
    if old_base != new_base:
        return []
    return sorted(set(old_scopes) - set(new_scopes))


def stale_scopes_on_base_bump(recorded_identity, current_identity) -> list:
    """Scopes carried unchanged across a base-version bump.

    A base bump re-keys every archetype key (the base is part of every
    effective value), but an override recorded against the OLD base was a
    judgement about the old code.  Each surviving override must therefore be
    rewritten with a new version, or removed, in the same change."""
    old_base, old_scopes = split_version_identity(recorded_identity)
    new_base, new_scopes = split_version_identity(current_identity)
    if old_base == new_base:
        return []
    return sorted(scope for scope, version in new_scopes.items() if old_scopes.get(scope) == version)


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


def _guarded_paths(root: Path, manifest: dict) -> list:
    paths = {src["path"] for entry in manifest.get("components", {}).values() for src in entry.get("sources", [])}
    paths |= {w["ref"].split("::", 1)[0] for w in manifest.get("waived_callees", []) + manifest.get("waived_dependencies", [])}
    if "backstop" in manifest:
        paths |= set(backstop_files(root, manifest))
    paths.add(COMPONENTS_FILE.as_posix())
    return sorted(p for p in paths if (Path(root) / p).is_file())


def _source_problems(root: Path, manifest: dict, cache: dict) -> list:
    problems = []
    for path in _guarded_paths(root, manifest):
        data = _read(Path(root), path, cache)
        reason = source_encoding_problem(data)
        if reason:
            problems.append(_problem(
                "unsupported_source_encoding", None,
                f"{path}: {reason}. Execution-path sources must be plain UTF-8 with no BOM and no non-UTF-8 "
                f"coding cookie, so the guard hashes exactly what Python compiles.",
                symbols=[path],
            ))
            continue
        try:
            _parse(data)
        except (SyntaxError, ValueError) as exc:
            problems.append(_problem(
                "unparseable_source", None, f"{path}: does not compile ({exc}).", symbols=[path],
            ))
    return problems


def check(root: Path, manifest_path: Path) -> list[dict]:
    root = Path(root)
    manifest = _load_manifest(Path(manifest_path))
    versions = load_component_versions(root)
    components = manifest.get("components", {})
    problems: list[dict] = []
    cache: dict = {}
    source_problems = _source_problems(root, manifest, cache)
    if source_problems:
        # Hashes of a file Python would decode differently are meaningless:
        # fail before attributing anything.
        return source_problems
    waived = {w["ref"] for w in manifest.get("waived_dependencies", [])}
    waived_callees = {w["ref"] for w in manifest.get("waived_callees", [])}
    for w in manifest.get("waived_dependencies", []) + manifest.get("waived_callees", []):
        if not str(w.get("reason", "")).strip():
            problems.append(_problem("waiver_without_reason", None, f"waiver {w.get('ref')!r} has no reason"))
    all_mapped = {_ref(src) for entry in components.values() for src in entry.get("sources", [])}
    for w in manifest.get("waived_callees", []):
        try:
            effects = waiver_order_effects(root, w["ref"], cache)
        except SymbolNotFound as exc:
            problems.append(_problem("missing_symbol", None, f"waived callee no longer exists: {exc}", symbol=w["ref"]))
            continue
        if effects:
            problems.append(_problem(
                "waiver_has_order_effect", None,
                f"waived callee {w['ref']} is not pure infrastructure ({'; '.join(effects)}); "
                f"map it into a component instead of waiving it.",
                symbols=[w["ref"]],
            ))
        if w["ref"] in all_mapped:
            problems.append(_problem("waived_and_mapped", None, f"{w['ref']} is both mapped and waived", symbols=[w["ref"]]))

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

    changed_by_component: dict = {}
    bumped: set = set()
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

        mapped = {_ref(src) for src in entry["sources"]}
        unmapped_deps: dict = {}
        for src in entry["sources"]:
            try:
                deps = discover_dependencies(root, src["path"], src["symbol"], cache)
            except SymbolNotFound:
                continue  # already reported as missing_symbol
            for dep in sorted(deps - mapped - waived):
                unmapped_deps.setdefault(dep, []).append(_ref(src))
        if unmapped_deps:
            listing = "\n".join(f"    {dep}  (read by {', '.join(users)})" for dep, users in sorted(unmapped_deps.items()))
            problems.append(_problem(
                "unmapped_dependency", name,
                f"[{name}] mapped functions read constants/defaults/settings that are neither mapped "
                f"in this component nor waived:\n{listing}\n"
                f"  Add each to the component's `sources` in {DEFAULT_MANIFEST} (then `record`), or, if it "
                f"cannot change execution, add it to `waived_dependencies` with a reason.",
                symbols=sorted(unmapped_deps),
            ))

        unmapped_callees: dict = {}
        for src in entry["sources"]:
            try:
                callees, _unresolved = discover_callees(root, src["path"], src["symbol"], cache)
            except SymbolNotFound:
                continue
            for callee in sorted(callees - all_mapped - waived_callees):
                unmapped_callees.setdefault(callee, []).append(_ref(src))
        if unmapped_callees:
            listing = "\n".join(f"    {c}  (called by {', '.join(users)})" for c, users in sorted(unmapped_callees.items()))
            problems.append(_problem(
                "unmapped_callee", name,
                f"[{name}] mapped functions call in-repo functions that are neither mapped (in any "
                f"component) nor waived:\n{listing}\n"
                f"  Map each callee that can change execution into a component's `sources` in "
                f"{DEFAULT_MANIFEST} (then `record`), or add it to `waived_callees` with a reason.",
                symbols=sorted(unmapped_callees),
            ))

        dropped = removed_scope_without_bump(entry.get("recorded_version"), current_version)
        if dropped:
            problems.append(_problem(
                "scoped_override_removed_without_bump", name,
                f"[{name}] scoped override(s) {', '.join(dropped)} removed from {SCOPED_OVERRIDES_NAME} "
                f"while the base version stayed {split_version_identity(current_version)[0]!r}. That would "
                f"revert the matching keys to a fingerprint certified before the scoped change; bump the base "
                f"version in {COMPONENTS_FILE}::{COMPONENTS_NAME} to absorb it (or restore the override), "
                f"then run `record`.",
            ))
        stale = stale_scopes_on_base_bump(entry.get("recorded_version"), current_version)
        if stale:
            problems.append(_problem(
                "stale_scoped_override_on_base_bump", name,
                f"[{name}] base version bumped to {split_version_identity(current_version)[0]!r} but scoped "
                f"override(s) {', '.join(stale)} in {SCOPED_OVERRIDES_NAME} kept their old version. On a base "
                f"bump every override for the component must be rewritten with a new version or removed; "
                f"then run `record`.",
            ))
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
                f"  Either bump {name!r} in {COMPONENTS_FILE}::{COMPONENTS_NAME} (this changes the "
                f"execution fingerprint, so archetype certificates are re-earned) and run `record`,\n"
                f"  or, if the change can only affect part of the archetype space, add a scoped bump for "
                f"{name!r} in {COMPONENTS_FILE}::{SCOPED_OVERRIDES_NAME} (only matching keys re-earn) and run `record`,\n"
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
        changed_by_component[name] = changed
        if entry.get("recorded_version") != current_version and not dropped and not stale:
            bumped.add(name)

    if "backstop" in manifest:
        problems.extend(_check_backstop(root, manifest, changed_by_component, bumped))
    return problems


# --------------------------------------------------------------------------
# Layer 2: file-level backstop.  Every file in the execution-path module set
# has a recorded normalized-AST hash (comments/whitespace/docstrings ignored;
# strings and logging exact).  Any change must be covered by a bump of every
# component whose mapped functions in that file changed, or by an explicit
# --acknowledge-nonsemantic record for that file.  Function mapping and
# waivers only ATTRIBUTE a change to components; they can never hide one.
# --------------------------------------------------------------------------

def module_hash_from_source(source) -> str:
    tree = _Strip().visit(copy.deepcopy(_parse(source)))
    data = source if isinstance(source, bytes) else source.encode("utf-8")
    try:
        encoding = source_encoding(data)
    except SyntaxError:
        encoding = "invalid"
    payload = json.dumps({"encoding": encoding, "ast": _serialize(tree)}, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(payload.encode()).hexdigest()


def backstop_files(root: Path, manifest: dict) -> list:
    spec = manifest.get("backstop", {})
    root = Path(root)
    files = set()
    for pattern in spec.get("globs", []):
        files.update(p.relative_to(root).as_posix() for p in root.glob(pattern) if p.is_file())
    files.update(f for f in spec.get("explicit", []) if (root / f).is_file())
    excluded = {e["path"] for e in spec.get("exclude", [])}
    return sorted(f for f in files if f not in excluded and "__pycache__" not in f)


def _backstop_state(root: Path, manifest: dict, cache: dict) -> dict:
    """{path: (status, current_hash)} with status in recorded/changed/new/removed."""
    recorded = manifest.get("backstop", {}).get("files", {})
    out = {}
    for path in backstop_files(root, manifest):
        digest = module_hash_from_source(_read(Path(root), path, cache))
        if path not in recorded:
            out[path] = ("new", digest)
        elif recorded[path] != digest:
            out[path] = ("changed", digest)
        else:
            out[path] = ("recorded", digest)
    for path in recorded:
        if path not in out:
            out[path] = ("removed", None)
    return out


def _file_attribution(changed_by_component: dict) -> dict:
    """{path: {component: [changed mapped refs in that file]}}."""
    out: dict = {}
    for comp, refs in changed_by_component.items():
        for ref in refs:
            out.setdefault(ref.split("::", 1)[0], {}).setdefault(comp, []).append(ref)
    return out


def _check_backstop(root: Path, manifest: dict, changed_by_component: dict, bumped: set) -> list:
    problems = []
    cache: dict = {}
    attribution = _file_attribution(changed_by_component)
    for path, (status, _digest) in sorted(_backstop_state(root, manifest, cache).items()):
        if status == "new":
            problems.append(_problem(
                "unrecorded_backstop_file", None,
                f"{path} is in the execution-path module set but has no recorded hash. Map any execution "
                f"functions it adds, then run `record` (with --acknowledge-nonsemantic if it is not execution).",
                symbols=[path],
            ))
        elif status == "removed":
            problems.append(_problem(
                "backstop_file_removed", None,
                f"{path} was recorded in the backstop but no longer exists; run `record` to drop it.",
                symbols=[path],
            ))
        elif status == "changed":
            touched = attribution.get(path, {})
            if touched and all(comp in bumped for comp in touched):
                continue  # covered by component bumps; `version_changed` asks for `record`
            if touched:
                detail = "mapped functions changed in component(s) " + ", ".join(
                    f"{c} ({', '.join(r.split('::', 1)[1] for r in refs)})" for c, refs in sorted(touched.items()))
                hint = f"bump {', '.join(sorted(touched))} in {COMPONENTS_FILE}::{COMPONENTS_NAME}"
            else:
                detail = "no mapped function changed (an unmapped helper, waived function or module code changed)"
                hint = "map the changed function into a component and bump it"
            problems.append(_problem(
                "unacknowledged_module_change", None,
                f"{path} changed: {detail}.\n  Either {hint} and run `record`, or, if the change cannot alter "
                f"orders/fills/brackets/sizing/timing, run `scripts/execution_fingerprint_guard.py record "
                f"--acknowledge-nonsemantic \"<reason>\"`.",
                symbols=[path],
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
    source_problems = _source_problems(root, manifest, cache)
    if source_problems:
        raise GuardError("; ".join(p["message"] for p in source_problems))
    plan: dict = {}
    refusals: list[str] = []
    for name, entry in components.items():
        dropped = removed_scope_without_bump(entry.get("recorded_version"), versions[name])
        if dropped:
            # Never waivable by --acknowledge-nonsemantic: it reverts certified fingerprints.
            raise GuardError(
                f"[{name}] scoped override(s) {', '.join(dropped)} removed without a base version bump; "
                f"bump {name!r} in {COMPONENTS_FILE}::{COMPONENTS_NAME} or restore the override."
            )
        stale = stale_scopes_on_base_bump(entry.get("recorded_version"), versions[name])
        if stale:
            raise GuardError(
                f"[{name}] base version bumped while scoped override(s) {', '.join(stale)} kept their old "
                f"version; rewrite each with a new version or remove it in {SCOPED_OVERRIDES_NAME}."
            )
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

    backstop_plan: dict = {}
    if "backstop" in manifest:
        attribution = _file_attribution({n: p[1] for n, p in plan.items()})
        bumped_components = {n for n, p in plan.items() if p[0]}
        for path, (status, digest) in _backstop_state(root, manifest, cache).items():
            if status == "changed":
                touched = attribution.get(path, {})
                covered = bool(touched) and all(c in bumped_components for c in touched)
                if not covered and not acknowledge_nonsemantic:
                    refusals.append(f"[backstop] {path} changed without a covering component bump")
                backstop_plan[path] = (status, digest, covered)
            elif status in ("new", "removed"):
                backstop_plan[path] = (status, digest, False)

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
    if "backstop" in manifest:
        spec = manifest["backstop"]
        files = spec.setdefault("files", {})
        for path, (status, digest, covered) in sorted(backstop_plan.items()):
            if status == "removed":
                files.pop(path, None)
            else:
                files[path] = digest
            if (status == "changed" and not covered) or (status != "changed" and acknowledge_nonsemantic):
                spec.setdefault("acknowledgments", []).append({
                    "date": date.today().isoformat(),
                    "file": path,
                    "status": status,
                    "reason": acknowledge_nonsemantic,
                })
            rewritten.setdefault("backstop", []).append(f"{status}:{path}")
        spec["files"] = dict(sorted(files.items()))
    _write_manifest(manifest_path, manifest)
    return rewritten


def _git_source(root: Path, rev: str, path: str) -> Optional[bytes]:
    proc = subprocess.run(
        ["git", "-C", str(root), "show", f"{rev}:{path}"], capture_output=True,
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
                    new_cache[path] = file_path.read_bytes() if file_path.is_file() else None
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
