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
            def size(self, strategy, qty):
                """A totally different docstring."""
                log.warning("reworded log line %s %s", qty, strategy)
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


def test_logging_call_with_side_effect_is_kept_in_hash():
    """Sol probe: a walrus hidden in a log argument changes quantity."""
    walrus = BASE.replace('log.info("sizing %s", qty)', 'log.info("sizing %s", (qty := qty * 2))')
    assert _hash(BASE, "Exec.size") != _hash(walrus, "Exec.size")
    call = BASE.replace('log.info("sizing %s", qty)', 'log.info("sizing %s", bump(qty))')
    assert _hash(BASE, "Exec.size") != _hash(call, "Exec.size")


def test_pure_logging_variants_are_still_cosmetic():
    pure = BASE.replace('log.info("sizing %s", qty)',
                        'log.warning(f"sizing {qty} {self.name}", qty, strategy.cfg["x"], qty > 0, exc_info=True)')
    assert _hash(BASE, "Exec.size") == _hash(pure, "Exec.size")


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


def test_settings_default_is_discovered_and_only_default_is_hashed(tmp_path):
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
    assert h == guard.symbol_hash_from_source(cfg.replace("old words", "new words"), "Settings.ralph_k")
    assert h != guard.symbol_hash_from_source(cfg.replace("0.5", "0.7"), "Settings.ralph_k")


def _copy_repo_subset(tmp_path: Path) -> Path:
    manifest = json.loads(MANIFEST_PATH.read_text())
    paths = {"scripts/archetype_verify.py", "scripts/execution_fingerprint_sources.json", guard.SETTINGS_PATH}
    for entry in manifest["components"].values():
        paths.update(src["path"] for src in entry["sources"])
    # Import targets of mapped modules (dependency discovery parses them).
    paths.update({"engine/src/data/resampling.py", "engine/src/strategies/__init__.py",
                  "engine/src/utils/trading_calendar.py"})
    for rel in paths:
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
    assert [(p["code"], p["component"]) for p in problems] == [
        ("semantic_change_without_bump", "instrument_contract_mapping_roll")]


def test_sol_probe_session_no_new_entries_default_trips_guard(tmp_path):
    manifest = _copy_repo_subset(tmp_path)
    _mutate(tmp_path / "engine/src/live/session.py",
            "no_new_entries_minutes: int = 5", "no_new_entries_minutes: int = 30")
    problems = guard.check(tmp_path, manifest)
    assert [(p["code"], p["component"]) for p in problems] == [("semantic_change_without_bump", "timing_session")]


def test_sol_probe_walrus_in_send_order_now_log_trips_guard(tmp_path):
    manifest = _copy_repo_subset(tmp_path)
    executor = tmp_path / "engine/src/live/executor.py"
    text = executor.read_text()
    anchor = "strategy.id, instrument, action, quantity, tp_ticks, sl_ticks,"
    assert text.count(anchor) == 1
    executor.write_text(text.replace(anchor, "strategy.id, instrument, action, (quantity := quantity * 2), tp_ticks, sl_ticks,"))
    problems = guard.check(tmp_path, manifest)
    assert [(p["code"], p["component"]) for p in problems] == [
        ("semantic_change_without_bump", "executor_order_translation")]


def test_sol_probe_order_format_default_trips_guard(tmp_path):
    manifest = _copy_repo_subset(tmp_path)
    _mutate(tmp_path / "engine/src/config.py",
            'ralph_crosstrade_order_format: str = Field(default="atomic")',
            'ralph_crosstrade_order_format: str = Field(default="limit")')
    problems = guard.check(tmp_path, manifest)
    assert [(p["code"], p["component"]) for p in problems] == [
        ("semantic_change_without_bump", "executor_order_translation")]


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
