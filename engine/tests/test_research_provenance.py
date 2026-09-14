"""Focused unit tests for research provenance identity (#1686)."""

from pathlib import Path
from unittest.mock import MagicMock, patch

import importlib.util
import os
import pandas as pd
import pytest

_SPEC = importlib.util.spec_from_file_location(
    "research_provenance", Path(__file__).parents[1] / "src" / "utils" / "research_provenance.py"
)
_MODULE = importlib.util.module_from_spec(_SPEC)
assert _SPEC.loader is not None
_SPEC.loader.exec_module(_MODULE)
build_provenance = _MODULE.build_provenance
dataset_hash = _MODULE.dataset_hash
deterministic_seed = _MODULE.deterministic_seed
optimizer_compatibility_identity = _MODULE.optimizer_compatibility_identity
objective_identity = _MODULE.objective_identity
source_manifest = _MODULE.source_manifest
source_signature = _MODULE.source_signature
research_code_identity = _MODULE.research_code_identity
trial_identity = _MODULE.trial_identity


def test_corrected_cash_epoch_isolates_both_mode_specific_optimizer_states():
    assert _MODULE.OBJECTIVE_VERSION == "dual-mode-corrected-cash-objective-v3"
    eval_objective = objective_identity(mode="eval", metric_version="metric-v1")
    pa_objective = objective_identity(mode="pa", metric_version="metric-v1")
    assert eval_objective != pa_objective
    assert optimizer_compatibility_identity(
        dataset_hash_value="d" * 64, objective_identity_value=eval_objective,
    ) != optimizer_compatibility_identity(
        dataset_hash_value="d" * 64, objective_identity_value=pa_objective,
    )


def _manifest(tmp_path: Path, content: bytes = b"bars-v1") -> dict:
    source = tmp_path / "ES_2026_1min.txt"
    source.write_bytes(content)
    return source_manifest(symbol="ES", source_kind="ninjatrader_exports", paths=[source], rows=2,
                           start="2026-01-02T00:00:00+00:00", end="2026-01-02T00:01:00+00:00")


def test_source_bytes_change_dataset_and_trial_identity(tmp_path):
    first = _manifest(tmp_path)
    second = _manifest(tmp_path, b"bars-v2")
    assert first["dataset_hash"] != second["dataset_hash"]

    kwargs = dict(strategy_type_id="orb", instrument_id="ES.v.0", regime_id=1,
                  parameters={"tp_ticks": 20}, mode="eval",
                  objective_identity_value="objective-v1", code_revision_value="docs-only")
    assert trial_identity(dataset_hash_value=first["dataset_hash"], **kwargs) != trial_identity(
        dataset_hash_value=second["dataset_hash"], **kwargs
    )


def test_reporting_bounds_do_not_change_dataset_identity(tmp_path):
    manifest = _manifest(tmp_path)
    changed = dict(manifest, rows=99, start="different", end="different")
    assert dataset_hash(manifest) == dataset_hash(changed)


def test_code_revision_is_audit_field_not_compatibility_field():
    assert trial_identity(
        strategy_type_id="orb", instrument_id="ES.v.0", regime_id=1,
        parameters={"tp_ticks": 20}, mode="eval", dataset_hash_value="d" * 64,
        objective_identity_value="o" * 64, code_revision_value="a" * 40,
    ) == trial_identity(
        strategy_type_id="orb", instrument_id="ES.v.0", regime_id=1,
        parameters={"tp_ticks": 20}, mode="eval", dataset_hash_value="d" * 64,
        objective_identity_value="o" * 64, code_revision_value="b" * 40,
    )


def test_research_code_identity_ignores_comments_but_tracks_semantics(tmp_path):
    source = tmp_path / "src" / "strategies"
    source.mkdir(parents=True)
    (source / "sample.py").write_text('"""docs"""\nVALUE = 1  # comment\n', encoding="utf-8")
    with patch.object(_MODULE, "RESEARCH_CODE_PATHS", ("src/strategies",)):
        first = research_code_identity(tmp_path)
        (source / "sample.py").write_text('"""new docs"""\nVALUE = 1  # new comment\n', encoding="utf-8")
        assert research_code_identity(tmp_path) == first
        (source / "sample.py").write_text("VALUE = 2\n", encoding="utf-8")
        assert research_code_identity(tmp_path) != first


def test_research_code_contract_changes_objective_identity():
    base = dict(mode="eval", metric_version="metric-v1")
    assert objective_identity(**base, research_code_identity_value="a" * 64) != (
        objective_identity(**base, research_code_identity_value="b" * 64)
    )


def test_runtime_scoring_settings_change_objective_identity():
    base = dict(mode="eval", metric_version="metric-v1")
    first = objective_identity(
        **base, objective_settings={"apex_account_size": 50_000}
    )
    second = objective_identity(
        **base, objective_settings={"apex_account_size": 100_000}
    )
    assert first != second
    assert optimizer_compatibility_identity(
        dataset_hash_value="d" * 64, objective_identity_value=first
    ) != optimizer_compatibility_identity(
        dataset_hash_value="d" * 64, objective_identity_value=second
    )
    identity_inputs = dict(
        strategy_type_id="orb", instrument_id="ES.v.0", regime_id=1,
        parameters={"tp_ticks": 20}, mode="eval", dataset_hash_value="d" * 64,
    )
    assert trial_identity(**identity_inputs, objective_identity_value=first) != (
        trial_identity(**identity_inputs, objective_identity_value=second)
    )


def test_provenance_keeps_null_bounds_as_json_null():
    manifest = {"dataset_hash": "d" * 64, "source_contract_policy": "policy"}
    value = build_provenance(
        manifest=manifest, evaluated_start=None, evaluated_end=None,
        train_start=None, train_end=None, holdout_boundary=None, holdout_end=None,
        mode="eval", metric_version="metric-v1", rule_version="rule-v1",
        fill_model_version="fill-v1", calendar_version="cal-v1", seed=7,
        code_revision_value="revision", objective_identity_value="o" * 64,
        trial_identity_value="t" * 64,
    )
    assert value["evaluated"] == {"start": None, "end": None}
    assert value["holdout"]["excluded_from_selection"] is False


def test_optimizer_compatibility_includes_source_and_objective_not_code_revision():
    base = dict(dataset_hash_value="d" * 64, objective_identity_value="o" * 64)
    assert optimizer_compatibility_identity(**base, code_revision_value="a") == optimizer_compatibility_identity(**base, code_revision_value="b")
    assert optimizer_compatibility_identity(**base) != optimizer_compatibility_identity(
        dataset_hash_value="e" * 64, objective_identity_value="o" * 64
    )


def test_seed_is_stable_and_changes_with_source():
    kwargs = dict(strategy_type_id="orb", instrument_id="ES.v.0", parameters={"tp": 20}, objective_identity_value="o" * 64)
    assert deterministic_seed(dataset_hash_value="d" * 64, **kwargs) == deterministic_seed(dataset_hash_value="d" * 64, **kwargs)
    assert deterministic_seed(dataset_hash_value="d" * 64, **kwargs) != deterministic_seed(dataset_hash_value="e" * 64, **kwargs)


def test_epoch_signature_detects_same_size_edit_with_preserved_mtime(tmp_path):
    import os

    source = tmp_path / "bars.txt"
    source.write_bytes(b"abc")
    original_mtime_ns = source.stat().st_mtime_ns
    before = source_signature([source])
    replacement = tmp_path / "replacement.txt"
    replacement.write_bytes(b"xyz")
    os.utime(replacement, ns=(original_mtime_ns, original_mtime_ns))
    os.replace(replacement, source)
    assert source.stat().st_size == 3
    assert source.stat().st_mtime_ns == original_mtime_ns
    assert source_signature([source]) != before


def _bar_frame(close: float) -> pd.DataFrame:
    index = pd.date_range("2026-01-02T00:00:00Z", periods=2, freq="1min")
    return pd.DataFrame(
        {
            "Open": [close, close],
            "High": [close + 1, close + 1],
            "Low": [close - 1, close - 1],
            "Close": [close, close],
            "Volume": [1.0, 1.0],
        },
        index=index,
    )


def test_loader_pins_source_bytes_until_explicit_new_epoch(tmp_path):
    from src.data.loader import DataLoader, DatasetRevisionChanged

    DataLoader.clear_cache()
    nt = tmp_path / "nt"
    cache = nt / "cache"
    cache.mkdir(parents=True)
    source = cache / "ES_stitched.parquet"
    _bar_frame(100.0).to_parquet(source)

    loader = DataLoader(cache_dir=str(tmp_path / "legacy"))
    loader.nt_exports_dir = nt
    loader.start_new_epoch()
    assert loader.get_data("ES")["Close"].iloc[0] == 100.0
    first = loader.get_dataset_provenance("ES", timeframes=["1m", "15m"])
    assert first["source_kind"] == "stitched_parquet"
    assert first["timeframes"] == ["15m", "1m"]

    _bar_frame(200.0).to_parquet(source)
    with pytest.raises(DatasetRevisionChanged):
        loader.get_data("ES")

    loader.start_new_epoch()
    assert loader.get_data("ES")["Close"].iloc[0] == 200.0
    assert loader.get_dataset_provenance("ES")["dataset_hash"] != first["dataset_hash"]
    DataLoader.clear_cache()


def test_loader_rejects_malformed_canonical_source_without_legacy_fallback(tmp_path):
    from src.data.loader import DataLoader

    DataLoader.clear_cache()
    nt = tmp_path / "nt"
    nt.mkdir()
    (nt / "ES_BAD_1min.txt").write_text("malformed\n", encoding="utf-8")
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    _bar_frame(123.0).to_parquet(legacy / "ES.v.0.parquet")

    loader = DataLoader(cache_dir=str(legacy))
    loader.nt_exports_dir = nt
    loader.start_new_epoch()
    assert loader.get_data("ES").empty
    manifest = loader.get_dataset_provenance("ES")
    assert manifest["source_kind"] == "unavailable"
    assert manifest["decoder"]["source_kind"] == "unavailable"
    assert manifest["files"] == []
    DataLoader.clear_cache()


def test_nt_and_derived_cache_decoders_share_canonical_dataset_identity(tmp_path):
    from src.data.loader import DataLoader

    DataLoader.clear_cache()
    nt = tmp_path / "nt"
    nt.mkdir()
    source = nt / "ES_03-26_1min.txt"
    source.write_text(
        "20260102 000000;100;101;99;100;1\n"
        "20260102 000100;100;102;99;101;2\n",
        encoding="utf-8",
    )
    os.utime(source, (1_700_000_000, 1_700_000_000))
    first_loader = DataLoader(cache_dir=str(tmp_path / "legacy"))
    first_loader.nt_exports_dir = nt
    first_loader.start_new_epoch()
    first_loader.get_data("ES")
    first = first_loader.get_dataset_provenance("ES")
    assert first["source_kind"] == "ninjatrader_exports"
    assert first["decoder"]["source_kind"] == "ninjatrader_exports"

    # A new worker reads the derived parquet fast path, but compatibility is
    # still based on the same canonical NT source bytes.
    DataLoader.clear_cache()
    cache = nt / "cache" / "ES_stitched.parquet"
    cache.touch()
    second_loader = DataLoader(cache_dir=str(tmp_path / "legacy"))
    second_loader.nt_exports_dir = nt
    second_loader.start_new_epoch()
    second_loader.get_data("ES")
    second = second_loader.get_dataset_provenance("ES")
    assert second["decoder"]["source_kind"] == "stitched_parquet"
    assert second["source_kind"] == "ninjatrader_exports"
    assert second["dataset_hash"] == first["dataset_hash"]
    DataLoader.clear_cache()


class _CapturedRun:
    created = []

    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)
        self.id = "run-id"
        self.created.append(self)


def test_save_run_persists_exact_evaluated_bounds(tmp_path):
    from src.main import RalphEngine

    engine = RalphEngine.__new__(RalphEngine)
    engine.mode = "eval"
    engine.code_revision = "abc123"
    engine._research_metric_version = "session-return-v1"
    engine._research_objective_identity = "o" * 64
    engine._pair_trial_cache = {}
    engine._instrument_trial_cache = {}

    frame = _bar_frame(100.0)
    source = tmp_path / "ES.parquet"
    frame.to_parquet(source)
    manifest = source_manifest(
        symbol="ES", source_kind="stitched_parquet", paths=[source],
        rows=len(frame), start=frame.index[0], end=frame.index[-1],
    )
    provenance = engine._build_run_provenance(
        "orb", "ES.v.0", {"base_timeframe": "1m"}, 1, manifest, frame, None
    )
    result = {
        "provenance": provenance,
        "net_profit": 0.0,
        "total_trades": 0,
        "base_timeframe": "1m",
        "required_timeframes": ["1m"],
    }
    db = MagicMock()
    cm = MagicMock()
    cm.__enter__.return_value = db
    cm.__exit__.return_value = False
    _CapturedRun.created.clear()

    with patch("src.main.Run", _CapturedRun), patch("src.main.get_db", return_value=cm):
        engine.save_run(
            {"id": "orb"}, {"id": "ES.v.0", "symbol": "ES"},
            {"base_timeframe": "1m"}, 1, result, False, "no trades", 1,
        )

    saved = _CapturedRun.created[0]
    assert saved.evaluated_start == frame.index[0].to_pydatetime()
    assert saved.evaluated_end == frame.index[-1].to_pydatetime()
    assert saved.backtest_start == frame.index[0].date()
    assert saved.backtest_end == frame.index[-1].date()
    assert saved.dataset_hash == manifest["dataset_hash"]
