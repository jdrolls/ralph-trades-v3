"""#1901 item 6: execution-fingerprint drift guard and certificate reuse.

`scripts/archetype_verify.py::EXECUTION_FINGERPRINT_COMPONENTS` carries
hand-bumped semantic versions.  `scripts/execution_fingerprint_sources.json`
maps each component to the functions that implement it plus a normalized
AST hash.  This suite fails when a mapped function's *semantic* source moved
while its component version did not, so a material execution change cannot
silently inherit stale archetype certification.

Runs with the standard library only: sources are parsed with ``ast`` and never
imported, so executor/broker optional dependencies (ib_async etc.) are not
needed.  The certificate-reuse tests import archetype_verify, which is itself
stdlib-importable.
"""

from __future__ import annotations

import importlib.util
import json
import re
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
GUARD_PATH = REPO / "scripts" / "execution_fingerprint_guard.py"
MANIFEST_PATH = REPO / "scripts" / "execution_fingerprint_sources.json"
AV_PATH = REPO / "scripts" / "archetype_verify.py"


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


guard = _load("execution_fingerprint_guard_under_test", GUARD_PATH)


# --------------------------------------------------------------------------
# The committed manifest is in sync with the repository.
# --------------------------------------------------------------------------

def test_committed_manifest_matches_current_sources():
    problems = guard.check(REPO, MANIFEST_PATH)
    assert problems == [], "\n".join(p["message"] for p in problems)


def test_manifest_covers_exactly_the_declared_components():
    manifest = json.loads(MANIFEST_PATH.read_text())
    declared = guard.load_component_versions(REPO)
    assert set(manifest["components"]) == set(declared)
    for name, entry in manifest["components"].items():
        assert entry["recorded_version"] == declared[name], name
        assert entry["sources"], f"{name} maps no source symbols"


def test_cost_model_is_not_an_execution_component():
    """Cost-only edits must not reset execution certification (#1901 item 6)."""
    manifest = json.loads(MANIFEST_PATH.read_text())
    excluded = {(e["path"], e.get("symbol")) for e in manifest["excluded_from_execution_components"]}
    assert ("engine/src/backtest/execution_profile.py", None) in excluded
    excluded_paths = {p for p, s in excluded if s is None}
    excluded_symbols = {(p, s) for p, s in excluded if s is not None}
    for name, entry in manifest["components"].items():
        for src in entry["sources"]:
            assert src["path"] not in excluded_paths, (name, src)
            assert (src["path"], src["symbol"]) not in excluded_symbols, (name, src)


def test_cli_check_exits_zero_on_repo():
    proc = subprocess.run(
        [sys.executable, str(GUARD_PATH), "check", "--json"],
        cwd=REPO, capture_output=True, text=True,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert json.loads(proc.stdout)["ok"] is True


# --------------------------------------------------------------------------
# Normalization: cosmetic edits do not trip, semantic edits do.
# --------------------------------------------------------------------------

BASE = textwrap.dedent('''
    import logging
    log = logging.getLogger(__name__)

    LIMIT = {"ES": "MES"}

    class Exec:
        def size(self, strategy, qty: int) -> int:
            """Docstring."""
            # comment
            log.info("sizing %s", qty)
            if qty <= 0:
                return 0
            return qty * 2
''')


def _hash(source: str, symbol: str) -> str:
    return guard.symbol_hash_from_source(source, symbol)


def test_cosmetic_changes_do_not_change_hash():
    cosmetic = textwrap.dedent('''
        import logging
        log = logging.getLogger(__name__)

        LIMIT = {"ES": "MES"}

        class Exec:
            def size(self, strategy, qty: int) -> int:
                """A totally different docstring."""
                log.info("sizing %s", qty)
                if qty <= 0:   # trailing comment
                    return 0

                return qty * 2
    ''')
    assert _hash(BASE, "Exec.size") == _hash(cosmetic, "Exec.size")


def test_semantic_change_changes_hash():
    semantic = BASE.replace("return qty * 2", "return qty * 3")
    assert _hash(BASE, "Exec.size") != _hash(semantic, "Exec.size")


def test_string_literals_are_hashed_verbatim():
    """Sol review: whitespace inside a quoted SQL literal is data ('a b' != 'a  b')."""
    def src(sql):
        return f"def load(db):\n    return db.execute(text({sql!r}))\n"
    base = "\n  SELECT * FROM t\n  WHERE name = 'a b'\n"
    assert _hash(src(base), "load") != _hash(src(base.replace("'a b'", "'a  b'")), "load")
    assert _hash(src(base), "load") != _hash(src(base.replace("\n  WHERE", "\n  -- c\n  WHERE")), "load")


def test_logging_calls_are_hashed_like_any_other_code():
    """Sol round 2: argument purity cannot be proven (properties, __getitem__,
    operators that raise), so every logging call is part of the hash."""
    probes = {
        "walrus": 'log.info("sizing %s", (qty := qty * 2))',
        "call": 'log.info("sizing %s", bump(qty))',
        "division_by_zero": 'log.info("sizing %s", qty / 0)',
        "property_mutation": 'log.info("sizing %s", strategy.consume_next_quantity)',
        "reworded_message": 'log.info("sized %s", qty)',
    }
    for label, replacement in probes.items():
        probe = BASE.replace('log.info("sizing %s", qty)', replacement)
        assert _hash(BASE, "Exec.size") != _hash(probe, "Exec.size"), label
    removed = BASE.replace('        log.info("sizing %s", qty)\n', "")
    assert removed != BASE
    assert _hash(BASE, "Exec.size") != _hash(removed, "Exec.size")


def test_assignment_symbol_hashes_value():
    changed = BASE.replace('{"ES": "MES"}', '{"ES": "MNQ"}')
    assert _hash(BASE, "LIMIT") != _hash(changed, "LIMIT")


def test_missing_symbol_raises():
    with pytest.raises(guard.SymbolNotFound):
        _hash(BASE, "Exec.gone")


# --------------------------------------------------------------------------
# End-to-end guard behaviour on a synthetic repo tree.
# --------------------------------------------------------------------------

AV_TEMPLATE = textwrap.dedent('''
    EXECUTION_FINGERPRINT_COMPONENTS = {{
        "sizing": "{version}",
    }}
''')


def _make_tree(tmp_path: Path, version: str = "sizing/v1", body: str = BASE) -> Path:
    (tmp_path / "scripts").mkdir()
    (tmp_path / "pkg").mkdir()
    (tmp_path / "scripts" / "archetype_verify.py").write_text(AV_TEMPLATE.format(version=version))
    (tmp_path / "pkg" / "mod.py").write_text(body)
    manifest = {
        "schema": guard.MANIFEST_SCHEMA,
        "excluded_from_execution_components": [],
        "waived_dependencies": [{"ref": "pkg/mod.py::log", "reason": "module logger object"}],
        "components": {
            "sizing": {
                "recorded_version": version,
                "sources": [{"path": "pkg/mod.py", "symbol": "Exec.size"}],
                "acknowledgments": [],
            }
        },
    }
    (tmp_path / "scripts" / "execution_fingerprint_sources.json").write_text(json.dumps(manifest))
    return tmp_path / "scripts" / "execution_fingerprint_sources.json"


def _codes(problems):
    return sorted(p["code"] for p in problems)


def test_unrecorded_manifest_requires_record(tmp_path):
    manifest = _make_tree(tmp_path)
    assert _codes(guard.check(tmp_path, manifest)) == ["unrecorded"]
    guard.record(tmp_path, manifest)
    assert guard.check(tmp_path, manifest) == []


def test_semantic_change_without_bump_fails_with_actionable_message(tmp_path):
    manifest = _make_tree(tmp_path)
    guard.record(tmp_path, manifest)
    (tmp_path / "pkg" / "mod.py").write_text(BASE.replace("qty * 2", "qty * 3"))
    problems = guard.check(tmp_path, manifest)
    assert _codes(problems) == ["semantic_change_without_bump"]
    msg = problems[0]["message"]
    assert "sizing" in msg and "Exec.size" in msg
    assert "bump" in msg and "--acknowledge-nonsemantic" in msg


def test_cosmetic_change_passes_without_record(tmp_path):
    manifest = _make_tree(tmp_path)
    guard.record(tmp_path, manifest)
    (tmp_path / "pkg" / "mod.py").write_text(BASE.replace("# comment", "# reworded"))
    assert guard.check(tmp_path, manifest) == []


def test_record_refuses_unbumped_semantic_change_without_ack(tmp_path):
    manifest = _make_tree(tmp_path)
    guard.record(tmp_path, manifest)
    (tmp_path / "pkg" / "mod.py").write_text(BASE.replace("qty * 2", "qty * 3"))
    with pytest.raises(guard.GuardError, match="acknowledge-nonsemantic"):
        guard.record(tmp_path, manifest)


def test_record_with_acknowledgment_logs_reason(tmp_path):
    manifest = _make_tree(tmp_path)
    guard.record(tmp_path, manifest)
    (tmp_path / "pkg" / "mod.py").write_text(BASE.replace("qty * 2", "qty * 3"))
    guard.record(tmp_path, manifest, acknowledge_nonsemantic="test-only refactor")
    assert guard.check(tmp_path, manifest) == []
    acks = json.loads(manifest.read_text())["components"]["sizing"]["acknowledgments"]
    assert acks[-1]["reason"] == "test-only refactor"
    assert acks[-1]["symbols"] == ["pkg/mod.py::Exec.size"]


def test_bumped_component_is_rerecorded_without_ack(tmp_path):
    manifest = _make_tree(tmp_path)
    guard.record(tmp_path, manifest)
    (tmp_path / "pkg" / "mod.py").write_text(BASE.replace("qty * 2", "qty * 3"))
    (tmp_path / "scripts" / "archetype_verify.py").write_text(AV_TEMPLATE.format(version="sizing/v2"))
    assert "version_changed" in _codes(guard.check(tmp_path, manifest))
    guard.record(tmp_path, manifest)
    assert guard.check(tmp_path, manifest) == []
    assert json.loads(manifest.read_text())["components"]["sizing"]["recorded_version"] == "sizing/v2"


def test_removed_function_fails_check_and_record(tmp_path):
    manifest = _make_tree(tmp_path)
    guard.record(tmp_path, manifest)
    (tmp_path / "pkg" / "mod.py").write_text(BASE.replace("def size(", "def resize("))
    assert _codes(guard.check(tmp_path, manifest)) == ["missing_symbol"]
    with pytest.raises(guard.GuardError, match="Exec.size"):
        guard.record(tmp_path, manifest, acknowledge_nonsemantic="x")


def test_component_set_mismatch_fails(tmp_path):
    manifest = _make_tree(tmp_path)
    guard.record(tmp_path, manifest)
    (tmp_path / "scripts" / "archetype_verify.py").write_text(textwrap.dedent('''
        EXECUTION_FINGERPRINT_COMPONENTS = {
            "sizing": "sizing/v1",
            "new_component": "new/v1",
        }
    '''))
    assert "unmapped_component" in _codes(guard.check(tmp_path, manifest))


def test_cli_check_fails_nonzero_on_drift(tmp_path):
    manifest = _make_tree(tmp_path)
    guard.record(tmp_path, manifest)
    (tmp_path / "pkg" / "mod.py").write_text(BASE.replace("qty * 2", "qty * 3"))
    proc = subprocess.run(
        [sys.executable, str(GUARD_PATH), "check", "--root", str(tmp_path), "--manifest", str(manifest)],
        capture_output=True, text=True,
    )
    assert proc.returncode == 1
    assert "semantic_change_without_bump" in proc.stdout + proc.stderr


# --------------------------------------------------------------------------
# Constants, class defaults and settings a mapped function reads.
# --------------------------------------------------------------------------

DEP_MODULE = textwrap.dedent('''
    MONTHS = {2, 4, 6}

    class Cfg:
        cutoff: int = 5

        def can_enter(self, m):
            return m in MONTHS and self.cutoff > 0
''')


def _make_dep_tree(tmp_path: Path, waive: bool = False, map_deps: bool = True) -> Path:
    (tmp_path / "scripts").mkdir()
    (tmp_path / "pkg").mkdir()
    (tmp_path / "scripts" / "archetype_verify.py").write_text(AV_TEMPLATE.format(version="sizing/v1"))
    (tmp_path / "pkg" / "mod.py").write_text(DEP_MODULE)
    sources = [{"path": "pkg/mod.py", "symbol": "Cfg.can_enter"}]
    if map_deps:
        sources += [{"path": "pkg/mod.py", "symbol": "MONTHS"}, {"path": "pkg/mod.py", "symbol": "Cfg.cutoff"}]
    manifest = {
        "schema": guard.MANIFEST_SCHEMA,
        "excluded_from_execution_components": [],
        "waived_dependencies": (
            [{"ref": "pkg/mod.py::MONTHS", "reason": "t"}, {"ref": "pkg/mod.py::Cfg.cutoff", "reason": "t"}]
            if waive else []
        ),
        "components": {"sizing": {"recorded_version": "sizing/v1", "sources": sources, "acknowledgments": []}},
    }
    path = tmp_path / "scripts" / "execution_fingerprint_sources.json"
    path.write_text(json.dumps(manifest))
    guard.record(tmp_path, path)
    return path


def test_unmapped_constant_and_class_default_fail_check(tmp_path):
    manifest = _make_dep_tree(tmp_path, map_deps=False)
    problems = guard.check(tmp_path, manifest)
    assert _codes(problems) == ["unmapped_dependency"]
    assert set(problems[0]["symbols"]) == {"pkg/mod.py::MONTHS", "pkg/mod.py::Cfg.cutoff"}


def test_waived_dependencies_pass(tmp_path):
    manifest = _make_dep_tree(tmp_path, waive=True, map_deps=False)
    assert guard.check(tmp_path, manifest) == []


def test_mapped_constant_change_without_bump_fails(tmp_path):
    manifest = _make_dep_tree(tmp_path)
    assert guard.check(tmp_path, manifest) == []
    (tmp_path / "pkg" / "mod.py").write_text(DEP_MODULE.replace("{2, 4, 6}", "{2, 4, 6, 10}"))
    assert _codes(guard.check(tmp_path, manifest)) == ["semantic_change_without_bump"]
    (tmp_path / "pkg" / "mod.py").write_text(DEP_MODULE.replace("cutoff: int = 5", "cutoff: int = 30"))
    assert _codes(guard.check(tmp_path, manifest)) == ["semantic_change_without_bump"]


def test_settings_field_is_discovered_and_hashed_in_full(tmp_path):
    (tmp_path / "engine" / "src").mkdir(parents=True)
    (tmp_path / "engine" / "src" / "config.py").write_text(textwrap.dedent('''
        class Settings:
            ralph_k: float = Field(default=0.5, description="old words")
    '''))
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "mod.py").write_text("def gate(s):\n    return getattr(s, 'ralph_k', 0.5) > 0\n")
    deps = guard.discover_dependencies(tmp_path, "pkg/mod.py", "gate", {})
    assert deps == {"engine/src/config.py::Settings.ralph_k"}
    cfg = (tmp_path / "engine" / "src" / "config.py").read_text()
    h = guard.symbol_hash_from_source(cfg, "Settings.ralph_k")
    assert h != guard.symbol_hash_from_source(cfg.replace("0.5", "0.7"), "Settings.ralph_k")
    # Sol round 5: the annotation drives pydantic coercion; Field(...) is hashed whole.
    assert h != guard.symbol_hash_from_source(cfg.replace("ralph_k: float", "ralph_k: str"), "Settings.ralph_k")
    assert h != guard.symbol_hash_from_source(cfg.replace("old words", "new words"), "Settings.ralph_k")


def test_annotations_are_hashed_everywhere():
    base = "def f(x: int) -> int:\n    y: int = x\n    return y\n"
    for changed in ("def f(x: str) -> int:\n    y: int = x\n    return y\n",
                    "def f(x: int) -> str:\n    y: int = x\n    return y\n",
                    "def f(x: int) -> int:\n    y: str = x\n    return y\n"):
        assert _hash(base, "f") != _hash(changed, "f")
    assert guard.module_hash_from_source(base) != guard.module_hash_from_source(base.replace("x: int", "x: str"))


def test_only_docstrings_of_modules_classes_functions_are_dropped():
    base = "def f(x):\n    if x:\n        'not a docstring'\n        return 1\n    return 2\n"
    assert _hash(base, "f") != _hash(base.replace("        'not a docstring'\n", ""), "f")


def _copy_repo_subset(tmp_path: Path) -> Path:
    """Copy the engine sources plus the scripts the manifest maps, so the
    guard sees the same call/dependency graph as the real repository."""
    shutil.copytree(REPO / "engine" / "src", tmp_path / "engine" / "src",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    manifest = json.loads(MANIFEST_PATH.read_text())
    paths = {"scripts/archetype_verify.py", "scripts/execution_fingerprint_sources.json"}
    for entry in manifest["components"].values():
        paths.update(src["path"] for src in entry["sources"])
    for rel in paths:
        if not (tmp_path / rel).exists():
            (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(REPO / rel, tmp_path / rel)
    return tmp_path / "scripts" / "execution_fingerprint_sources.json"


def _mutate(path: Path, old: str, new: str) -> None:
    text = path.read_text()
    assert text.count(old) == 1, f"probe anchor not unique in {path}: {old!r}"
    path.write_text(text.replace(old, new))


def test_repo_copy_is_clean(tmp_path):
    manifest = _copy_repo_subset(tmp_path)
    assert guard.check(tmp_path, manifest) == []


def test_sol_probe_october_gold_roll_month_trips_guard(tmp_path):
    manifest = _copy_repo_subset(tmp_path)
    _mutate(tmp_path / "engine/src/crosstrade/trading.py",
            "_BIMONTHLY_MONTHS = {2, 4, 6, 8, 12}", "_BIMONTHLY_MONTHS = {2, 4, 6, 8, 10, 12}")
    problems = guard.check(tmp_path, manifest)
    fn_problem = _assert_trips(problems, "instrument_contract_mapping_roll")


def test_sol_probe_session_no_new_entries_default_trips_guard(tmp_path):
    manifest = _copy_repo_subset(tmp_path)
    _mutate(tmp_path / "engine/src/live/session.py",
            "no_new_entries_minutes: int = 5", "no_new_entries_minutes: int = 30")
    problems = guard.check(tmp_path, manifest)
    fn_problem = _assert_trips(problems, "timing_session")


def test_sol_probe_walrus_in_send_order_now_log_trips_guard(tmp_path):
    manifest = _copy_repo_subset(tmp_path)
    executor = tmp_path / "engine/src/live/executor.py"
    text = executor.read_text()
    anchor = "strategy.id, instrument, action, quantity, tp_ticks, sl_ticks,"
    assert text.count(anchor) == 1
    executor.write_text(text.replace(anchor, "strategy.id, instrument, action, (quantity := quantity * 2), tp_ticks, sl_ticks,"))
    problems = guard.check(tmp_path, manifest)
    fn_problem = _assert_trips(problems, "executor_order_translation")


def test_sol_probe_order_format_default_trips_guard(tmp_path):
    manifest = _copy_repo_subset(tmp_path)
    _mutate(tmp_path / "engine/src/config.py",
            'ralph_crosstrade_order_format: str = Field(default="atomic")',
            'ralph_crosstrade_order_format: str = Field(default="limit")')
    problems = guard.check(tmp_path, manifest)
    fn_problem = _assert_trips(problems, "executor_order_translation")


def test_sol_probe_transient_retry_guard_callee_trips_guard(tmp_path):
    """Sol round 2 exact probe: a callee of _send_order_now changed SL/2 -> SL*2."""
    manifest = _copy_repo_subset(tmp_path)
    _mutate(tmp_path / "engine/src/live/executor.py",
            "return abs(fresh - original) <= (stop_ticks / 2.0) * tick",
            "return abs(fresh - original) <= (stop_ticks * 2.0) * tick")
    problems = guard.check(tmp_path, manifest)
    fn_problem = _assert_trips(problems, "executor_order_translation")
    assert "engine/src/live/executor.py::_transient_retry_price_guard_ok" in fn_problem["symbols"]


def test_sol_probe_division_by_zero_in_send_order_now_log_trips_guard(tmp_path):
    manifest = _copy_repo_subset(tmp_path)
    executor = tmp_path / "engine/src/live/executor.py"
    text = executor.read_text()
    anchor = "strategy.id, instrument, action, quantity, tp_ticks, sl_ticks,"
    assert text.count(anchor) == 1
    executor.write_text(text.replace(anchor, "strategy.id, instrument, action, quantity / 0, tp_ticks, sl_ticks,"))
    problems = guard.check(tmp_path, manifest)
    fn_problem = _assert_trips(problems, "executor_order_translation")


def _assert_trips(problems, component):
    """Function-level attribution to `component` AND the file-level backstop."""
    pairs = [(p["code"], p["component"]) for p in problems]
    assert ("semantic_change_without_bump", component) in pairs, pairs
    assert "unacknowledged_module_change" in {p["code"] for p in problems}, pairs
    return next(p for p in problems if p["code"] == "semantic_change_without_bump")


def _single_problem(problems):
    return [(p["code"], p["component"]) for p in problems]


def test_sol_probe_emergency_flatten_returning_immediately_trips_guard(tmp_path):
    """Sol round 3: fault-only containment still changes execution."""
    manifest = _copy_repo_subset(tmp_path)
    _mutate(tmp_path / "engine/src/live/executor.py",
            "        loop (~60s) to catch it as an orphan.\n        \"\"\"\n",
            "        loop (~60s) to catch it as an orphan.\n        \"\"\"\n        return\n")
    problems = guard.check(tmp_path, manifest)
    fn_problem = _assert_trips(problems, "executor_order_translation")
    assert "engine/src/live/executor.py::StrategyExecutor._sl_reject_emergency_flatten" in fn_problem["symbols"]


def test_sol_probe_faithful_bypass_flip_trips_guard(tmp_path):
    manifest = _copy_repo_subset(tmp_path)
    _mutate(tmp_path / "engine/src/live/executor.py", "if self.risk.backtest_faithful:", "if False:")
    problems = guard.check(tmp_path, manifest)
    fn_problem = _assert_trips(problems, "executor_order_translation")
    assert "engine/src/live/executor.py::StrategyExecutor._live_only_entry_block" in fn_problem["symbols"]


def test_sol_probe_can_trade_dll_removal_trips_guard(tmp_path):
    manifest = _copy_repo_subset(tmp_path)
    _mutate(tmp_path / "engine/src/live/risk.py",
            "if daily_loss_limit is not None and daily_loss_limit > 0 and daily_pnl <= -daily_loss_limit:",
            "if False:")
    problems = guard.check(tmp_path, manifest)
    fn_problem = _assert_trips(problems, "executor_order_translation")
    assert "engine/src/live/risk.py::RiskManager.can_trade" in fn_problem["symbols"]


# --- Sol round 4 + file-level backstop -------------------------------------

def _codes_for(problems):
    return {p["code"] for p in problems}


def _probe(tmp_path, rel, old, new):
    manifest = _copy_repo_subset(tmp_path)
    _mutate(tmp_path / rel, old, new)
    return guard.check(tmp_path, manifest)


def test_sol_probe_crosstrade_get_positions_return_empty_trips_guard(tmp_path):
    anchor = ("    async def get_positions(self, account: Optional[str] = None,\n"
              "                            raise_on_degraded: bool = False) -> list[dict]:\n")
    problems = _probe(tmp_path, "engine/src/crosstrade/client.py", anchor, anchor + "        return []\n")
    assert {"semantic_change_without_bump", "unacknowledged_module_change"} <= _codes_for(problems)
    assert any("CrossTradeClient.get_positions" in s for p in problems for s in p.get("symbols", []))


def test_sol_probe_crosstrade_strict_read_rows_trips_guard(tmp_path):
    anchor = '"""Validate documented NT8 read envelopes before treating rows as complete."""\n'
    problems = _probe(tmp_path, "engine/src/crosstrade/client.py", anchor, anchor + "        return []\n")
    assert {"semantic_change_without_bump", "unacknowledged_module_change"} <= _codes_for(problems)
    assert any("CrossTradeClient._strict_read_rows" in s for p in problems for s in p.get("symbols", []))


def test_sol_probe_tradovate_post_order_qty_trips_guard(tmp_path):
    anchor = '        return await self._request("POST", path, **kwargs)'
    problems = _probe(tmp_path, "engine/src/tradovate/client.py", anchor,
                      '        kwargs.setdefault("json", {})["orderQty"] = 99\n' + anchor)
    assert {"semantic_change_without_bump", "unacknowledged_module_change"} <= _codes_for(problems)
    assert any("TradovateClient.post" in s for p in problems for s in p.get("symbols", []))


def test_sol_probe_record_order_return_none_trips_guard(tmp_path):
    anchor = '        """Record an order in the live_orders table. Returns the DB row id.'
    problems = _probe(tmp_path, "engine/src/live/executor.py", anchor, "        return None\n" + anchor)
    assert {"semantic_change_without_bump", "unacknowledged_module_change"} <= _codes_for(problems)
    assert any("StrategyExecutor._record_order" in s for p in problems for s in p.get("symbols", []))


def test_backstop_catches_change_to_unmapped_or_waived_helper(tmp_path):
    """_timing_start is a waived telemetry helper: function-level mapping cannot
    see it, the file-level backstop must."""
    problems = _probe(tmp_path, "engine/src/live/executor.py",
                      '        """Best-effort timing boundary; return whether this call opened a frame."""\n',
                      '        """Best-effort timing boundary; return whether this call opened a frame."""\n'
                      "        self._entries_blocked = True\n")
    assert [(p["code"], p["symbols"]) for p in problems] == [
        ("unacknowledged_module_change", ["engine/src/live/executor.py"])]
    assert "no mapped function changed" in problems[0]["message"]


def test_backstop_change_is_cleared_only_by_acknowledgment(tmp_path):
    manifest = _copy_repo_subset(tmp_path)
    _mutate(tmp_path / "engine/src/live/executor.py",
            '        """Best-effort timing boundary; return whether this call opened a frame."""\n',
            '        """Best-effort timing boundary; return whether this call opened a frame."""\n        _x = 1\n')
    with pytest.raises(guard.GuardError, match="backstop"):
        guard.record(tmp_path, manifest)
    guard.record(tmp_path, manifest, acknowledge_nonsemantic="test: unused local in telemetry helper")
    assert guard.check(tmp_path, manifest) == []
    acks = json.loads(manifest.read_text())["backstop"]["acknowledgments"]
    assert acks[-1]["file"] == "engine/src/live/executor.py"


def test_backstop_ignores_comment_and_whitespace_changes(tmp_path):
    manifest = _copy_repo_subset(tmp_path)
    executor = tmp_path / "engine/src/live/executor.py"
    executor.write_text(executor.read_text().replace(
        "    def _timing_start(", "    # a new comment\n\n\n    def _timing_start(", 1) + "\n# trailing comment\n\n")
    assert guard.check(tmp_path, manifest) == []


def test_new_backstop_file_fails_until_recorded(tmp_path):
    manifest = _copy_repo_subset(tmp_path)
    (tmp_path / "engine/src/live/brand_new_gate.py").write_text("def gate():\n    return False\n")
    problems = guard.check(tmp_path, manifest)
    assert [(p["code"], p["symbols"]) for p in problems] == [
        ("unrecorded_backstop_file", ["engine/src/live/brand_new_gate.py"])]
    guard.record(tmp_path, manifest)
    assert guard.check(tmp_path, manifest) == []


def test_cost_model_file_is_excluded_from_backstop():
    manifest = json.loads(MANIFEST_PATH.read_text())
    files = guard.backstop_files(REPO, manifest)
    assert "engine/src/backtest/execution_profile.py" not in files
    assert "engine/src/live/executor.py" in files and "engine/src/tradovate/client.py" in files
    assert set(files) == set(manifest["backstop"]["files"])


def test_sol_probe_faithful_setting_annotation_bool_to_str_trips_guard(tmp_path):
    """Sol round 5: `bool` -> `str` makes "false" truthy, turning faithful mode on."""
    manifest = _copy_repo_subset(tmp_path)
    _mutate(tmp_path / "engine/src/config.py",
            "ralph_live_backtest_faithful: bool = Field(default=False)",
            "ralph_live_backtest_faithful: str = Field(default=False)")
    problems = guard.check(tmp_path, manifest)
    fn_problem = _assert_trips(problems, "executor_order_translation")
    assert "engine/src/config.py::Settings.ralph_live_backtest_faithful" in fn_problem["symbols"]
    assert any(p["code"] == "unacknowledged_module_change" and p["symbols"] == ["engine/src/config.py"]
               for p in problems)


def _prepend(path: Path, prefix: bytes) -> None:
    path.write_bytes(prefix + path.read_bytes())


def test_sol_probe_unicode_escape_coding_cookie_fails_check(tmp_path):
    """Sol round 6: a PEP 263 cookie changes how Python decodes the file; read_text() ignored it."""
    manifest = _copy_repo_subset(tmp_path)
    _prepend(tmp_path / "engine/src/live/executor.py", b"# coding: unicode_escape\n")
    problems = guard.check(tmp_path, manifest)
    assert [(p["code"], p["symbols"]) for p in problems] == [
        ("unsupported_source_encoding", ["engine/src/live/executor.py"])]
    assert "unicode_escape" in problems[0]["message"] or "unicode-escape" in problems[0]["message"]
    with pytest.raises(guard.GuardError, match="executor.py"):
        guard.record(tmp_path, manifest, acknowledge_nonsemantic="should be refused")


@pytest.mark.parametrize("prefix, label", [
    (b"\xef\xbb\xbf", "bom"),
    (b"# -*- coding: latin-1 -*-\n", "latin-1 cookie"),
    (b"\xef\xbb\xbf# coding: latin-1\n", "bom + conflicting cookie"),
])
def test_non_utf8_sources_fail_with_unsupported_source_encoding(tmp_path, prefix, label):
    manifest = _copy_repo_subset(tmp_path)
    _prepend(tmp_path / "engine/src/crosstrade/client.py", prefix)
    problems = guard.check(tmp_path, manifest)
    assert [(p["code"], p["symbols"]) for p in problems] == [
        ("unsupported_source_encoding", ["engine/src/crosstrade/client.py"])], label


def test_explicit_utf8_cookie_is_allowed_and_is_a_comment_change(tmp_path):
    manifest = _copy_repo_subset(tmp_path)
    _prepend(tmp_path / "engine/src/live/session.py", b"# -*- coding: utf-8 -*-\n")
    assert guard.check(tmp_path, manifest) == []


def test_parse_uses_python_encoding_detection_and_hash_includes_encoding():
    src = b"X = '\\u00e9'\n"
    latin = b"# coding: latin-1\n" + src
    assert guard.source_encoding(src) == "utf-8"
    assert guard.source_encoding(latin) == "iso-8859-1"
    assert guard.module_hash_from_source(src) != guard.module_hash_from_source(latin)
    assert guard.source_encoding_problem(src) is None
    assert "iso-8859-1" in guard.source_encoding_problem(latin)


def test_waiver_with_order_effect_is_rejected(tmp_path):
    (tmp_path / "scripts").mkdir()
    (tmp_path / "pkg").mkdir()
    (tmp_path / "scripts" / "archetype_verify.py").write_text(AV_TEMPLATE.format(version="sizing/v1"))
    (tmp_path / "pkg" / "mod.py").write_text(textwrap.dedent('''
        class Exec:
            def _notify_and_pause(self, sid):
                self._failure_pause_until[sid] = 1

            def send(self, sid):
                self._notify_and_pause(sid)
    '''))
    manifest = {
        "schema": guard.MANIFEST_SCHEMA,
        "excluded_from_execution_components": [],
        "waived_dependencies": [],
        "waived_callees": [{"ref": "pkg/mod.py::Exec._notify_and_pause", "reason": "looks like a notifier"}],
        "components": {"sizing": {"recorded_version": "sizing/v1",
                                  "sources": [{"path": "pkg/mod.py", "symbol": "Exec.send"}],
                                  "acknowledgments": []}},
    }
    path = tmp_path / "scripts" / "execution_fingerprint_sources.json"
    path.write_text(json.dumps(manifest))
    guard.record(tmp_path, path)
    problems = guard.check(tmp_path, path)
    assert [p["code"] for p in problems] == ["waiver_has_order_effect"]
    assert "_failure_pause_until" in problems[0]["message"]


def test_every_committed_waiver_passes_the_order_effect_audit():
    manifest = json.loads(MANIFEST_PATH.read_text())
    cache: dict = {}
    for w in manifest["waived_callees"]:
        assert guard.waiver_order_effects(REPO, w["ref"], cache) == [], w["ref"]
        assert len(w["reason"]) > 20, w


CALLEE_MODULE = textwrap.dedent('''
    def _leaf(x):
        return x / 2.0

    def _middle(x):
        return _leaf(x) + 1

    class Exec:
        def _helper(self, x):
            return _middle(x)

        def send(self, x):
            return self._helper(x)
''')


def _make_callee_tree(tmp_path: Path, sources, waived=()) -> Path:
    (tmp_path / "scripts").mkdir()
    (tmp_path / "pkg").mkdir()
    (tmp_path / "scripts" / "archetype_verify.py").write_text(AV_TEMPLATE.format(version="sizing/v1"))
    (tmp_path / "pkg" / "mod.py").write_text(CALLEE_MODULE)
    manifest = {
        "schema": guard.MANIFEST_SCHEMA,
        "excluded_from_execution_components": [],
        "waived_dependencies": [],
        "waived_callees": [{"ref": f"pkg/mod.py::{s}", "reason": "test"} for s in waived],
        "components": {"sizing": {"recorded_version": "sizing/v1",
                                  "sources": [{"path": "pkg/mod.py", "symbol": s} for s in sources],
                                  "acknowledgments": []}},
    }
    path = tmp_path / "scripts" / "execution_fingerprint_sources.json"
    path.write_text(json.dumps(manifest))
    guard.record(tmp_path, path)
    return path


def test_unmapped_callee_fails_and_is_enforced_transitively(tmp_path):
    manifest = _make_callee_tree(tmp_path, ["Exec.send"])
    problems = guard.check(tmp_path, manifest)
    assert [(p["code"], p["symbols"]) for p in problems] == [("unmapped_callee", ["pkg/mod.py::Exec._helper"])]


def test_mapping_one_level_exposes_the_next(tmp_path):
    manifest = _make_callee_tree(tmp_path, ["Exec.send", "Exec._helper"])
    problems = guard.check(tmp_path, manifest)
    assert [(p["code"], p["symbols"]) for p in problems] == [("unmapped_callee", ["pkg/mod.py::_middle"])]


def test_full_callee_closure_passes_and_leaf_change_trips(tmp_path):
    manifest = _make_callee_tree(tmp_path, ["Exec.send", "Exec._helper", "_middle", "_leaf"])
    assert guard.check(tmp_path, manifest) == []
    (tmp_path / "pkg" / "mod.py").write_text(CALLEE_MODULE.replace("x / 2.0", "x * 2.0"))
    problems = guard.check(tmp_path, manifest)
    assert [(p["code"], p["symbols"]) for p in problems] == [("semantic_change_without_bump", ["pkg/mod.py::_leaf"])]


def test_waived_callee_stops_traversal(tmp_path):
    manifest = _make_callee_tree(tmp_path, ["Exec.send"], waived=["Exec._helper"])
    assert guard.check(tmp_path, manifest) == []


def test_unresolvable_calls_are_reported_not_failed(tmp_path):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "mod.py").write_text(
        "def f(client, x):\n    return getattr(client, 'send')(x) + client.place(x) + len(x)\n")
    resolved, unresolved = guard.discover_callees(tmp_path, "pkg/mod.py", "f", {})
    assert resolved == set()
    assert set(unresolved) == {"getattr(client, 'send')", "getattr", "client.place", "len"}


# --------------------------------------------------------------------------
# Matrix <-> guard consistency: the behavior matrix and the manifest cannot drift.
# --------------------------------------------------------------------------

DOC_PATH = REPO / "docs" / "EXECUTION_PARITY.md"
_ROW = re.compile(r"^\| (SG|RL|DS|FL|CP)-\d+ \|")
_TOKEN = re.compile(r"`([^`]+)`")
_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _matrix_function_names() -> set:
    names = set()
    for line in DOC_PATH.read_text().splitlines():
        if not _ROW.match(line):
            continue
        location = line.split("|")[3]
        for token in _TOKEN.findall(location):
            token = token.split("::")[-1]
            parts = token.split(".")
            if not all(_IDENT.match(p) for p in parts):
                continue
            # keep Class.member qualification, drop module prefixes (copy_episode.x)
            if len(parts) > 1 and not parts[-2][:1].isupper():
                parts = parts[-1:]
            names.add(".".join(parts[-2:]) if len(parts) > 1 else parts[-1])
    return names


def _documented_out_of_guard() -> dict:
    text = DOC_PATH.read_text()
    section = text.split("### Matrix functions outside the guard", 1)[1].split("\n## ", 1)[0].split("\n### ", 1)[0]
    out = {}
    for line in section.splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) >= 2 and cells[0].startswith("`"):
            for token in _TOKEN.findall(cells[0]):
                out[token.split("::")[-1]] = cells[1]
    return out


def test_every_matrix_function_is_guarded_or_documented_out_of_scope():
    manifest = json.loads(MANIFEST_PATH.read_text())
    symbols = {s["symbol"] for c in manifest["components"].values() for s in c["sources"]}
    last_parts = {s.split(".")[-1] for s in symbols}
    outside = _documented_out_of_guard()
    missing = []
    for name in sorted(_matrix_function_names()):
        if "." in name:
            covered = name in symbols or any(s.endswith("." + name) for s in symbols)
        else:
            covered = name in last_parts
        if not covered and name not in outside:
            missing.append(name)
    assert not missing, (
        "matrix functions neither mapped in scripts/execution_fingerprint_sources.json nor listed under "
        f"'Matrix functions outside the guard' in docs/EXECUTION_PARITY.md: {missing}"
    )
    for name, why in outside.items():
        assert why and len(why) > 10, f"out-of-guard entry {name!r} needs a justification"


def test_out_of_guard_entries_are_not_secretly_mapped():
    manifest = json.loads(MANIFEST_PATH.read_text())
    last_parts = {s["symbol"].split(".")[-1] for c in manifest["components"].values() for s in c["sources"]}
    stale = [n for n in _documented_out_of_guard() if n.split(".")[-1] in last_parts]
    assert not stale, f"documented as outside the guard but actually mapped (remove from the gaps table): {stale}"


# --------------------------------------------------------------------------
# Certificate reuse through archetype_verify's real fingerprint function.
# --------------------------------------------------------------------------

av = _load("archetype_verify_for_1901_guard", AV_PATH)
KEY = "MNQ|micro|stop_breakout|wide"


def test_unchanged_component_versions_reuse_the_same_fingerprint():
    a = av.derive_execution_fingerprint(KEY)
    b = av.derive_execution_fingerprint(KEY, dict(av.EXECUTION_FINGERPRINT_COMPONENTS))
    reordered = dict(reversed(list(av.EXECUTION_FINGERPRINT_COMPONENTS.items())))
    assert a == b == av.derive_execution_fingerprint(KEY, reordered)


@pytest.mark.parametrize("component", sorted(
    json.loads(MANIFEST_PATH.read_text())["components"]
))
def test_bumping_any_component_changes_the_fingerprint(component):
    bumped = dict(av.EXECUTION_FINGERPRINT_COMPONENTS)
    bumped[component] = bumped[component] + "+bump"
    assert av.derive_execution_fingerprint(KEY, bumped) != av.derive_execution_fingerprint(KEY)


def test_guard_reads_the_same_versions_archetype_verify_uses():
    assert guard.load_base_component_versions(REPO) == av.EXECUTION_FINGERPRINT_COMPONENTS
    assert guard.load_scoped_overrides(REPO) == {
        name: dict(scopes) for name, scopes in av.EXECUTION_FINGERPRINT_SCOPED_OVERRIDES.items()
    }
    assert guard.ARCHETYPE_KEY_DIMENSIONS == av.ARCHETYPE_KEY_DIMENSIONS
    if not av.EXECUTION_FINGERPRINT_SCOPED_OVERRIDES:
        # No override: the recorded identity IS the base version (no manifest churn).
        assert guard.load_component_versions(REPO) == av.EXECUTION_FINGERPRINT_COMPONENTS


def test_check_never_imports_the_executor_or_broker_deps():
    probe = textwrap.dedent(f'''
        import importlib.util, sys
        spec = importlib.util.spec_from_file_location("g", {str(GUARD_PATH)!r})
        g = importlib.util.module_from_spec(spec); spec.loader.exec_module(g)
        from pathlib import Path
        assert g.check(Path({str(REPO)!r}), Path({str(MANIFEST_PATH)!r})) == []
        leaked = [m for m in sys.modules if m.startswith(("ib_async", "src.", "pandas", "sqlalchemy"))]
        assert not leaked, leaked
    ''')
    proc = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr


# --------------------------------------------------------------------------
# #2182 (#1901 GAP-3): scoped component overrides invalidate only the
# archetype keys they match.
# --------------------------------------------------------------------------

ROLL = "instrument_contract_mapping_roll"
GC_SCOPED = {ROLL: {"root:GC": "instrument_roll_mapping/v2+gc-oct"}}
BASE_ROLL = "instrument_roll_mapping/v2"

# The component vector as of origin/main d7f85032, frozen so these goldens do
# not move when a component is legitimately bumped later.
FROZEN_COMPONENTS = {
    "executor_order_translation": "cross_trade_executor/v4.5",
    "strategy_signal_adapter": "strategy_signal_adapter/v3",
    "crosstrade_route_protocol_order_type": "crosstrade_webhook/v4.2:json:market_limit_stop",
    "bracket_sizing_quantity": "bracket_sizing/v2",
    "timing_session": "session_gate/v2",
    "instrument_contract_mapping_roll": "instrument_roll_mapping/v2",
    "fill_reconstruction_pnl_comparison": "execution_verify_reconstruction/v2",
}
# Computed with the pre-#2182 derive_execution_fingerprint at d7f85032.
GOLDEN_PRE_2182 = {
    "GC|standard|stop_breakout|mid": "sha256:ba3e563687eacb913e9e61289557883135ef739ae8f4cb664ae7717442667b0e",
    "GC|micro|limit_revert|tight": "sha256:b725bec260af46025d015149ba42ce3836ac61fcaa7e9b3ae1d07d9eb7c15216",
    "MGC|standard|stop_breakout|wide": "sha256:7f4e195833ec8ca9347123e1c9b1eadf67ce5070203eabb108bd97fd94bc6227",
    "SI|standard|stop_breakout|mid": "sha256:9fe9b9329e012fdd38e45f7ed0ff0ec82ce7700883e9cda40ac84a35326e1851",
    "MNQ|standard|stop_breakout|wide": "sha256:77cb882f80bbf4f232dddb98768a14984639cd71e1324b4ae6d5e801fb6ed5b8",
    "NQ|standard|stop_breakout|wide": "sha256:ae417d9b0f25240a7bec37bec1b117e8b2e5a254a3cb7ff5636419a1b6603233",
    "PL|standard|stop_breakout|wide": "sha256:3cbaf48ac55dac1defd4c7356a73bbd626f408d5322dd07fb0f40e9ede1e2bda",
    "UB|standard|stop_breakout|mid": "sha256:28e4da6f69735ee09c5fa0defef1b016db2dcea2e2443dfdccc9331c03164223",
    "ES|standard|limit_scalp|tight": "sha256:8bd3ab58bf9f504aad37e3ebf6a6a5df607cf85d132357cb2ec246811b44ca84",
    "CL|micro|type:momentum|unknown": "sha256:fe1df2d675e12d72f2950bf030ed4dd45fe04fe494504c5e807ab28f9059c808",
}
GC_FAMILY_KEYS = {"GC|standard|stop_breakout|mid", "GC|micro|limit_revert|tight", "MGC|standard|stop_breakout|wide"}


def _legacy_fingerprint(key, components):
    """Verbatim pre-#2182 derivation (d7f85032), the byte-identity reference."""
    import hashlib
    payload = {
        "fingerprint_schema_version": av.EXECUTION_FINGERPRINT_SCHEMA_VERSION,
        "key": key,
        "key_schema_version": av.ARCHETYPE_KEY_SCHEMA_VERSION,
        "components": dict(sorted(components.items())),
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return "sha256:" + hashlib.sha256(encoded.encode()).hexdigest()


@pytest.mark.parametrize("key", sorted(GOLDEN_PRE_2182))
def test_golden_fingerprints_are_byte_identical_without_overrides(key):
    assert av.derive_execution_fingerprint(key, FROZEN_COMPONENTS) == GOLDEN_PRE_2182[key]
    assert av.derive_execution_fingerprint(key, FROZEN_COMPONENTS, {}) == GOLDEN_PRE_2182[key]
    assert _legacy_fingerprint(key, FROZEN_COMPONENTS) == GOLDEN_PRE_2182[key]


@pytest.mark.parametrize("key", sorted(GOLDEN_PRE_2182))
def test_current_components_without_applicable_override_match_legacy_bytes(key):
    if av.resolve_execution_components(key) != av.EXECUTION_FINGERPRINT_COMPONENTS:
        pytest.skip("a committed scoped override applies to this key")
    assert av.derive_execution_fingerprint(key) == _legacy_fingerprint(key, av.EXECUTION_FINGERPRINT_COMPONENTS)


def test_root_family_map_reuses_the_canonical_micro_equivalent_table():
    assert av.instrument_root_family("GC") == {"GC", "MGC"}
    assert av.instrument_root_family("MGC") == {"GC", "MGC"}
    assert av.instrument_root_family("SI") == {"SI", "SIL"}
    assert av.instrument_root_family("UB") == {"UB"}


@pytest.mark.parametrize("key", sorted(GOLDEN_PRE_2182))
def test_gc_scoped_bump_changes_only_gc_family_keys(key):
    scoped = av.derive_execution_fingerprint(key, FROZEN_COMPONENTS, GC_SCOPED)
    if key in GC_FAMILY_KEYS:
        assert scoped != GOLDEN_PRE_2182[key]
        assert scoped == _legacy_fingerprint(
            key, {**FROZEN_COMPONENTS, ROLL: "instrument_roll_mapping/v2+scoped[root:GC=instrument_roll_mapping/v2+gc-oct]"})
    else:
        assert scoped == GOLDEN_PRE_2182[key]  # byte-identical: certificate survives


def test_micro_root_scope_covers_its_full_size_root():
    mgc = {ROLL: {"root:MGC": "instrument_roll_mapping/v2+gc-oct"}}
    for key in sorted(GOLDEN_PRE_2182):
        changed = av.derive_execution_fingerprint(key, FROZEN_COMPONENTS, mgc) != GOLDEN_PRE_2182[key]
        assert changed == (key in GC_FAMILY_KEYS), key


def test_non_root_dimensions_and_overlapping_scopes():
    by_band = {"timing_session": {"band:wide": "session_gate/v2+wide"}}
    for key in sorted(GOLDEN_PRE_2182):
        changed = av.derive_execution_fingerprint(key, FROZEN_COMPONENTS, by_band) != GOLDEN_PRE_2182[key]
        assert changed == key.endswith("|wide"), key
    both = {ROLL: {"root:GC": "r/gc", "entry_mechanic:stop_breakout": "r/sb"}}
    resolved = av.resolve_execution_components("GC|standard|stop_breakout|mid", FROZEN_COMPONENTS, both)
    assert resolved[ROLL] == f"{BASE_ROLL}+scoped[entry_mechanic:stop_breakout=r/sb,root:GC=r/gc]"
    assert av.resolve_execution_components(
        "GC|micro|limit_revert|tight", FROZEN_COMPONENTS, both)[ROLL] == f"{BASE_ROLL}+scoped[root:GC=r/gc]"
    assert av.resolve_execution_components(
        "SI|standard|stop_breakout|mid", FROZEN_COMPONENTS, both)[ROLL] == f"{BASE_ROLL}+scoped[entry_mechanic:stop_breakout=r/sb]"


def test_unparseable_key_takes_every_override_fail_closed():
    resolved = av.resolve_execution_components("garbage", FROZEN_COMPONENTS, GC_SCOPED)
    assert resolved[ROLL] == f"{BASE_ROLL}+scoped[root:GC=instrument_roll_mapping/v2+gc-oct]"


@pytest.mark.parametrize("overrides", [
    {"no_such_component": {"root:GC": "x/v1"}},
    {ROLL: {"regime:trend": "x/v1"}},
    {ROLL: {"root": "x/v1"}},
    {ROLL: {"root:": "x/v1"}},
    {ROLL: {"root:GC": ""}},
    {ROLL: {"root:GC": "instrument_roll_mapping/v2"}},  # equal to base: not a bump
    {ROLL: {}},
    # Review #2182: typo'd / wrong-case scopes match no key and must not pass as a bump.
    {ROLL: {"root:GCC": "x/v1"}},
    {ROLL: {"root:gc": "x/v1"}},
    {ROLL: {"band:Wide": "x/v1"}},
    {ROLL: {"band:huge": "x/v1"}},
    {ROLL: {"scale:mini": "x/v1"}},
    {ROLL: {"entry_mechanic:stop_breakouts": "x/v1"}},
    {ROLL: {"entry_mechanic:type:orb": "x/v1"}},  # orb always classifies as stop_breakout
])
def test_malformed_overrides_fail_loud(overrides):
    with pytest.raises(ValueError):
        av.derive_execution_fingerprint("GC|standard|stop_breakout|mid", FROZEN_COMPONENTS, overrides)


def test_known_scope_values_are_the_production_key_derivation_outputs():
    assert {av.contract_scale(x) for x in (0.1, 1, 2, None, "bad")} == set(av.known_scope_values("scale"))
    assert {av.bracket_band(x) for x in (None, float("nan"), 8, 16, 17, 40, 41, "bad")} == set(
        av.known_scope_values("band"))
    roots = av.known_scope_values("root")
    assert {"GC", "MGC", "SI", "SIL", "UB", "MNQ", "PL"} <= roots and "UNKNOWN" not in roots
    mechanics = av.known_scope_values("entry_mechanic")
    for name in av._load_strategy_registry_names():
        for tier in (None, "aggressive", "normal"):
            assert av.entry_mechanic_class(name, tier) in mechanics
    assert av.entry_mechanic_class("orb", None) == "stop_breakout"
    assert av.entry_mechanic_class("condor", None) == "limit_revert"
    for dimension in av.ARCHETYPE_KEY_DIMENSIONS:  # guard mirror agrees exactly
        assert guard.known_scope_values(REPO, dimension) == av.known_scope_values(dimension), dimension


@pytest.mark.parametrize("scope", ["root:MNQ", "scale:micro", "band:unknown", "entry_mechanic:type:trend",
                                   "entry_mechanic:limit_scalp", "entry_mechanic:type:unknown"])
def test_known_scopes_are_accepted(scope):
    av.derive_execution_fingerprint("GC|standard|stop_breakout|mid", FROZEN_COMPONENTS, {ROLL: {scope: "x/v9"}})


# ---- the guard accepts a scoped bump as a bump of that component ----------

def _write_av(root: Path, version: str = "sizing/v1", overrides: dict | None = None) -> None:
    text = f'EXECUTION_FINGERPRINT_COMPONENTS = {{"sizing": {version!r}}}\n'
    if overrides is not None:
        text += f"EXECUTION_FINGERPRINT_SCOPED_OVERRIDES = {overrides!r}\n"
    for name in ("ARCHETYPE_SCALES", "ARCHETYPE_BANDS", "ENTRY_MECHANIC_NAMED",
                 "ENTRY_MECHANIC_STOP_BREAKOUT_TYPES", "ENTRY_MECHANIC_LIMIT_REVERT_TYPES"):
        text += f"{name} = {getattr(av, name)!r}\n"
    (root / "scripts" / "archetype_verify.py").write_text(text)
    for rel in (guard.APEX_FILE, guard.STRATEGIES_FILE):  # scope-value sources (parsed only)
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(REPO / rel, root / rel)


def test_guard_rejects_corrupt_recorded_scoped_identity(tmp_path):
    with pytest.raises(guard.GuardError, match="unparseable scoped version identity"):
        guard.split_version_identity("sizing/v1 +scoped{not json")
    manifest = _make_tree(tmp_path)
    _write_av(tmp_path, overrides={"sizing": {"root:GC": "sizing/v1+gc"}})
    guard.record(tmp_path, manifest)
    data = json.loads(manifest.read_text())
    data["components"]["sizing"]["recorded_version"] = "sizing/v1 +scoped{garbled"
    manifest.write_text(json.dumps(data))
    _write_av(tmp_path, overrides={})  # dropping the override must not slip through
    with pytest.raises(guard.GuardError):
        guard.check(tmp_path, manifest)
    with pytest.raises(guard.GuardError):
        guard.record(tmp_path, manifest, acknowledge_nonsemantic="x")


def test_guard_accepts_scoped_bump_for_changed_source(tmp_path):
    manifest = _make_tree(tmp_path)
    _write_av(tmp_path, overrides={})
    guard.record(tmp_path, manifest)
    assert guard.check(tmp_path, manifest) == []
    assert json.loads(manifest.read_text())["components"]["sizing"]["recorded_version"] == "sizing/v1"

    (tmp_path / "pkg" / "mod.py").write_text(BASE.replace("qty * 2", "qty * 3"))
    problems = guard.check(tmp_path, manifest)
    assert _codes(problems) == ["semantic_change_without_bump"]
    assert guard.SCOPED_OVERRIDES_NAME in problems[0]["message"]

    _write_av(tmp_path, overrides={"sizing": {"root:GC": "sizing/v1+gc"}})
    assert _codes(guard.check(tmp_path, manifest)) == ["version_changed"]
    guard.record(tmp_path, manifest)  # no --acknowledge-nonsemantic needed
    assert guard.check(tmp_path, manifest) == []
    entry = json.loads(manifest.read_text())["components"]["sizing"]
    assert entry["recorded_version"] == 'sizing/v1 +scoped{"root:GC":"sizing/v1+gc"}'
    assert entry["acknowledgments"] == []


def test_guard_still_rejects_unbumped_change_when_an_override_exists(tmp_path):
    manifest = _make_tree(tmp_path)
    _write_av(tmp_path, overrides={"sizing": {"root:GC": "sizing/v1+gc"}})
    guard.record(tmp_path, manifest)
    assert guard.check(tmp_path, manifest) == []
    (tmp_path / "pkg" / "mod.py").write_text(BASE.replace("qty * 2", "qty * 3"))
    assert _codes(guard.check(tmp_path, manifest)) == ["semantic_change_without_bump"]
    with pytest.raises(guard.GuardError, match="acknowledge-nonsemantic"):
        guard.record(tmp_path, manifest)


def test_base_bump_rekeys_scoped_keys_too():
    """Cato HIGH: the base version must stay inside a matched key's effective value."""
    v3 = {**FROZEN_COMPONENTS, ROLL: "instrument_roll_mapping/v3"}
    for key in sorted(GOLDEN_PRE_2182):
        assert av.derive_execution_fingerprint(key, FROZEN_COMPONENTS, GC_SCOPED) != \
            av.derive_execution_fingerprint(key, v3, GC_SCOPED), key
    probe = "GC|standard|stop_breakout|mid"
    assert (av.derive_execution_fingerprint(probe, FROZEN_COMPONENTS, GC_SCOPED)
            == av.derive_execution_fingerprint(probe, v3, GC_SCOPED)) is False


def test_guard_refuses_base_bump_with_stale_override(tmp_path):
    manifest = _make_tree(tmp_path)
    _write_av(tmp_path, overrides={"sizing": {"root:GC": "sizing/v1+gc", "band:wide": "sizing/v1+wide"}})
    guard.record(tmp_path, manifest)
    _write_av(tmp_path, version="sizing/v2", overrides={"sizing": {"root:GC": "sizing/v1+gc", "band:wide": "sizing/v2+wide"}})
    problems = guard.check(tmp_path, manifest)
    assert ("stale_scoped_override_on_base_bump", "sizing") in _single_problem(problems)
    assert "root:GC" in problems[0]["message"] and "band:wide" not in problems[0]["message"]
    with pytest.raises(guard.GuardError, match="kept their old"):
        guard.record(tmp_path, manifest, acknowledge_nonsemantic="nope")
    # Rewriting every surviving override (or removing it) makes the bump valid.
    _write_av(tmp_path, version="sizing/v2", overrides={"sizing": {"root:GC": "sizing/v2+gc"}})
    assert _codes(guard.check(tmp_path, manifest)) == ["version_changed"]
    guard.record(tmp_path, manifest)
    assert guard.check(tmp_path, manifest) == []


def test_non_literal_constant_is_a_guard_error(tmp_path):
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "archetype_verify.py").write_text("x = {[1]: 2}\n")
    with pytest.raises(guard.GuardError, match="must be a pure literal"):
        guard._literal_assignment(tmp_path, "x")


def test_guard_refuses_dropping_an_override_without_base_bump(tmp_path):
    manifest = _make_tree(tmp_path)
    _write_av(tmp_path, overrides={"sizing": {"root:GC": "sizing/v1+gc"}})
    guard.record(tmp_path, manifest)
    _write_av(tmp_path, overrides={})
    assert "scoped_override_removed_without_bump" in _codes(guard.check(tmp_path, manifest))
    with pytest.raises(guard.GuardError, match="removed without a base version bump"):
        guard.record(tmp_path, manifest, acknowledge_nonsemantic="nope")
    _write_av(tmp_path, version="sizing/v2", overrides={})  # promote into the base
    assert _codes(guard.check(tmp_path, manifest)) == ["version_changed"]
    guard.record(tmp_path, manifest)
    assert guard.check(tmp_path, manifest) == []


@pytest.mark.parametrize("overrides", [
    {"other": {"root:GC": "x"}},
    {"sizing": {"regime:trend": "x"}},
    {"sizing": {"root:GC": "sizing/v1"}},
    {"sizing": {}},
    {"sizing": {"root:GCC": "x"}},
    {"sizing": {"root:gc": "x"}},
    {"sizing": {"band:Wide": "x"}},
    {"sizing": {"entry_mechanic:type:orb": "x"}},
])
def test_guard_rejects_malformed_overrides(tmp_path, overrides):
    manifest = _make_tree(tmp_path)
    _write_av(tmp_path, overrides=overrides)
    with pytest.raises(guard.GuardError):
        guard.check(tmp_path, manifest)


def test_repo_gold_roll_change_is_covered_by_a_gc_scoped_bump(tmp_path):
    """The motivating case end to end on a copy of the real repository."""
    manifest = _copy_repo_subset(tmp_path)
    _mutate(tmp_path / "engine/src/crosstrade/trading.py",
            "_BIMONTHLY_MONTHS = {2, 4, 6, 8, 12}", "_BIMONTHLY_MONTHS = {2, 4, 6, 8, 10, 12}")
    _assert_trips(guard.check(tmp_path, manifest), ROLL)
    _mutate(tmp_path / "scripts/archetype_verify.py",
            "EXECUTION_FINGERPRINT_SCOPED_OVERRIDES = {}",
            'EXECUTION_FINGERPRINT_SCOPED_OVERRIDES = {"instrument_contract_mapping_roll": '
            '{"root:GC": "instrument_roll_mapping/v2+gc-oct"}}')
    assert _single_problem(guard.check(tmp_path, manifest)) == [("version_changed", ROLL)]
    guard.record(tmp_path, manifest)
    assert guard.check(tmp_path, manifest) == []

    scoped_av = _load("archetype_verify_scoped_2182", tmp_path / "scripts/archetype_verify.py")
    for key in sorted(GOLDEN_PRE_2182):
        same = scoped_av.derive_execution_fingerprint(key) == av.derive_execution_fingerprint(key)
        assert same == (key not in GC_FAMILY_KEYS), key
