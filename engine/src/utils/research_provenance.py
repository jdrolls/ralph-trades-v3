"""Versioned provenance for reproducible research runs.

The discovery engine deliberately keeps the large bar files outside PostgreSQL.
This module stores the small, immutable description needed to find those files,
prove which bytes were used, and decide whether an old optimizer observation is
compatible with a new trial.  Reporting-only fields must not be added to the
identity functions below: changing a label must not invalidate the data.
"""

from __future__ import annotations

import hashlib
import ast
import json
import subprocess
from datetime import date, datetime
from pathlib import Path
from typing import Any, Iterable, Mapping

PROVENANCE_SCHEMA_VERSION = "research-provenance/v1"
SOURCE_CONTRACT_POLICY = "nt-history-roll-v1"
OBJECTIVE_VERSION = "dual-mode-corrected-cash-objective-v3"
# The complete explicit execution contract is carried separately in each run;
# this compatibility label identifies the corrected producer epoch.
FILL_MODEL_VERSION = "explicit-baseline-fill/v3"
CALENDAR_VERSION = "cme-calendar-v1"
# These identities are part of the executable objective fence.  A change to
# transaction costs or funded-account cash rules must never reuse optimizer
# observations from the prior economic epoch.
COST_MODEL_VERSION = "round-trip-cost/v2"
LIFECYCLE_MODEL_VERSION = "pa-cash-lifecycle-v1"
ECONOMICS_EPOCH = "corrected-cash-economics-v1"

# Files whose executable semantics determine discovery results.  Hashing the
# normalized AST makes strategy/backtest changes invalidate research state
# while comments, formatting, and module/function docstrings remain
# reporting-only changes.
RESEARCH_CODE_PATHS = (
    "src/main.py",
    "src/config.py",
    "src/strategies",
    "src/backtest/vectorized.py",
    "src/backtest/prepared_inputs.py",
    "src/backtest/execution_profile.py",
    "src/backtest/signal_align.py",
    "src/data/loader.py",
    "src/learning",
    "src/core/apex.py",
    "src/core/firm_configs.py",
    "src/core/session_metrics.py",
    "src/core/statistics.py",
    "src/utils/trading_calendar.py",
)


class DatasetRevisionChanged(RuntimeError):
    """Raised when a worker's pinned source bytes change mid-epoch."""


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def sha256_file(path: str | Path, chunk_size: int = 1024 * 1024) -> str:
    """Hash a file without loading an entire potentially-large export."""
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(chunk_size), b""):
            digest.update(chunk)
    return digest.hexdigest()


def file_manifest(paths: Iterable[str | Path]) -> list[dict[str, Any]]:
    """Return deterministic byte-level records for source files."""
    records: list[dict[str, Any]] = []
    for raw_path in sorted((Path(p) for p in paths), key=lambda p: str(p)):
        if not raw_path.is_file():
            continue
        stat = raw_path.stat()
        records.append(
            {
                "path": str(raw_path.resolve()),
                "name": raw_path.name,
                "size": stat.st_size,
                "sha256": sha256_file(raw_path),
            }
        )
    return records


def source_manifest(
    *,
    symbol: str,
    source_kind: str,
    paths: Iterable[str | Path],
    rows: int | None = None,
    start: Any = None,
    end: Any = None,
    timeframes: Iterable[str] = ("1m",),
    source_contract_policy: str = SOURCE_CONTRACT_POLICY,
    decoder_kind: str | None = None,
    decoder_paths: Iterable[str | Path] | None = None,
) -> dict[str, Any]:
    """Build the reconstructable manifest for one loaded instrument."""
    identity_paths = list(paths)
    actual_paths = list(decoder_paths) if decoder_paths is not None else identity_paths
    files = file_manifest(identity_paths)
    decoder_files = (
        files
        if [str(path) for path in actual_paths] == [str(path) for path in identity_paths]
        else file_manifest(actual_paths)
    )
    manifest: dict[str, Any] = {
        "schema_version": PROVENANCE_SCHEMA_VERSION,
        "source_contract_policy": source_contract_policy,
        "symbol": symbol,
        "source_kind": source_kind,
        "timeframes": sorted(set(timeframes)),
        "files": files,
        "decoder": {
            "source_kind": decoder_kind or source_kind,
            "files": decoder_files,
        },
    }
    if rows is not None:
        manifest["rows"] = int(rows)
    if start is not None:
        manifest["start"] = _timestamp(start)
    if end is not None:
        manifest["end"] = _timestamp(end)
    manifest["dataset_hash"] = dataset_hash(manifest)
    return manifest


def dataset_hash(manifest: Mapping[str, Any]) -> str:
    """Hash source identity/content, excluding reporting metadata.

    Bounds, row counts, and requested resampling timeframes describe a use of a
    source, not its bytes.  Keeping them out prevents metadata-only changes
    from invalidating every optimizer observation.
    """
    identity_keys = {"schema_version", "source_contract_policy", "symbol", "source_kind"}
    content = {key: manifest.get(key) for key in identity_keys if key in manifest}
    # Absolute paths are retained in the manifest for reconstruction, but are
    # not identity inputs: the same complete source snapshot on another host
    # must produce the same trial/cache identity.
    content["files"] = [
        {key: record.get(key) for key in ("name", "size", "sha256")}
        for record in manifest.get("files", [])
    ]
    return sha256_bytes(_canonical(content).encode("utf-8"))


def source_signature(paths: Iterable[str | Path]) -> tuple[tuple[str, int, int, int, int], ...]:
    """Cheap change detector used on every access within a pinned epoch.

    ``ctime_ns`` and inode close the common hole where a producer atomically
    replaces a file while preserving its size and mtime.  The byte-level
    manifest remains the durable identity; this stat signature only decides
    when a worker must leave its pinned epoch.
    """
    records = []
    for raw_path in sorted((Path(p) for p in paths), key=lambda p: str(p)):
        if not raw_path.is_file():
            continue
        stat = raw_path.stat()
        records.append(
            (
                str(raw_path.resolve()),
                stat.st_size,
                stat.st_mtime_ns,
                stat.st_ctime_ns,
                stat.st_ino,
            )
        )
    return tuple(records)


def code_revision(repo_root: str | Path | None = None) -> str:
    """Return the exact git revision, with a deterministic source fallback."""
    root = Path(repo_root) if repo_root else Path(__file__).resolve().parents[3]
    try:
        result = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
            timeout=2,
        )
        revision = result.stdout.strip()
        if revision:
            return revision
    except (OSError, subprocess.SubprocessError):
        pass
    version_file = root / "VERSION"
    return version_file.read_text(encoding="utf-8").strip() if version_file.exists() else "unknown"


def engine_version(repo_root: str | Path | None = None) -> str:
    """Read the repository's release version instead of a stale ORM default."""
    root = Path(repo_root) if repo_root else Path(__file__).resolve().parents[3]
    version_file = root / "VERSION"
    return version_file.read_text(encoding="utf-8").strip() if version_file.exists() else "unknown"


class _WithoutDocstrings(ast.NodeTransformer):
    """Remove docstrings before producing the executable-source identity."""

    def _strip(self, node: Any) -> Any:
        self.generic_visit(node)
        body = getattr(node, "body", None)
        if (
            body
            and isinstance(body[0], ast.Expr)
            and isinstance(body[0].value, ast.Constant)
            and isinstance(body[0].value.value, str)
        ):
            node.body = body[1:]
        return node

    visit_Module = _strip
    visit_ClassDef = _strip
    visit_FunctionDef = _strip
    visit_AsyncFunctionDef = _strip


def research_code_identity(engine_root: str | Path | None = None) -> str:
    """Hash normalized executable research code, excluding presentation edits."""
    root = Path(engine_root) if engine_root else Path(__file__).resolve().parents[2]
    records: list[dict[str, str]] = []
    for relative in RESEARCH_CODE_PATHS:
        candidate = root / relative
        paths = sorted(candidate.rglob("*.py")) if candidate.is_dir() else [candidate]
        for path in paths:
            if not path.is_file():
                raise FileNotFoundError(f"research contract source missing: {path}")
            tree = _WithoutDocstrings().visit(ast.parse(path.read_text(encoding="utf-8")))
            records.append(
                {
                    "path": str(path.relative_to(root)),
                    "ast": ast.dump(tree, annotate_fields=True, include_attributes=False),
                }
            )
    return sha256_bytes(_canonical(records).encode("utf-8"))


def objective_identity(
    *,
    mode: str,
    metric_version: str,
    fill_model_version: str = FILL_MODEL_VERSION,
    cost_model_version: str = COST_MODEL_VERSION,
    lifecycle_model_version: str = LIFECYCLE_MODEL_VERSION,
    economics_epoch: str = ECONOMICS_EPOCH,
    calendar_version: str = CALENDAR_VERSION,
    rule_version: str = "apex-v4",
    objective_version: str = OBJECTIVE_VERSION,
    wfv_enabled: bool = True,
    wfv_exclude_holdout: bool = True,
    wfv_train_pct: float | None = None,
    wfv_min_pf: float | None = None,
    research_code_identity_value: str = "legacy-research-code",
    objective_settings: Mapping[str, Any] | None = None,
) -> str:
    """Identity for values that change the score, not presentation metadata."""
    return sha256_bytes(
        _canonical(
            {
                "objective_version": objective_version,
                "mode": mode,
                "metric_version": metric_version,
                "fill_model_version": fill_model_version,
                "cost_model_version": cost_model_version,
                "lifecycle_model_version": lifecycle_model_version,
                "economics_epoch": economics_epoch,
                "calendar_version": calendar_version,
                "rule_version": rule_version,
                "wfv_enabled": bool(wfv_enabled),
                "wfv_exclude_holdout": bool(wfv_exclude_holdout),
                "wfv_train_pct": wfv_train_pct,
                "wfv_min_pf": wfv_min_pf,
                "research_code_identity": research_code_identity_value,
                "objective_settings": dict(objective_settings or {}),
            }
        ).encode("utf-8")
    )


def trial_identity(
    *,
    strategy_type_id: str,
    instrument_id: str,
    regime_id: int,
    parameters: Mapping[str, Any],
    mode: str,
    dataset_hash_value: str,
    objective_identity_value: str,
    code_revision_value: str | None = None,
) -> str:
    """Identity used for duplicate suppression and optimizer compatibility."""
    return sha256_bytes(
        _canonical(
            {
                "strategy_type_id": strategy_type_id,
                "instrument_id": instrument_id,
                "regime_id": regime_id,
                "parameters": parameters,
                "mode": mode,
                "dataset_hash": dataset_hash_value,
                "objective_identity": objective_identity_value,
                # Code revision is retained as provenance, but semantic trial
                # compatibility is governed by the explicit objective/version
                # contract.  Docs/reporting commits must not invalidate data.
            }
        ).encode("utf-8")
    )


def optimizer_compatibility_identity(
    *, dataset_hash_value: str, objective_identity_value: str, code_revision_value: str | None = None
) -> str:
    """Identity shared by compatible checkpoints for one source/objective epoch.

    ``code_revision_value`` is accepted for callers that also persist it, but
    is intentionally excluded: a docs-only commit must not reset learning.
    """
    return sha256_bytes(
        _canonical(
            {
                "dataset_hash": dataset_hash_value,
                "objective_identity": objective_identity_value,
            }
        ).encode("utf-8")
    )


def deterministic_seed(*, strategy_type_id: str, instrument_id: str, parameters: Mapping[str, Any], dataset_hash_value: str, objective_identity_value: str) -> int:
    """Stable 31-bit seed recorded with every trial."""
    material = _canonical(
        {
            "strategy_type_id": strategy_type_id,
            "instrument_id": instrument_id,
            "parameters": parameters,
            "dataset_hash": dataset_hash_value,
            "objective_identity": objective_identity_value,
        }
    ).encode("utf-8")
    return int.from_bytes(hashlib.sha256(material).digest()[:4], "big") & 0x7FFFFFFF


def _timestamp(value: Any) -> str | None:
    if value is None:
        return None
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)


def timestamp_or_none(value: Any) -> datetime | None:
    """Normalize a pandas/python timestamp for SQLAlchemy DateTime columns."""
    if value is None:
        return None
    try:
        import pandas as pd

        result = pd.Timestamp(value).to_pydatetime()
    except (TypeError, ValueError):
        return None
    return result


def build_provenance(
    *,
    manifest: Mapping[str, Any],
    evaluated_start: Any,
    evaluated_end: Any,
    train_start: Any,
    train_end: Any,
    holdout_boundary: Any,
    holdout_end: Any,
    mode: str,
    metric_version: str,
    rule_version: str,
    fill_model_version: str,
    cost_model_version: str = COST_MODEL_VERSION,
    lifecycle_model_version: str = LIFECYCLE_MODEL_VERSION,
    economics_epoch: str = ECONOMICS_EPOCH,
    calendar_version: str,
    seed: int,
    code_revision_value: str,
    objective_identity_value: str,
    trial_identity_value: str,
    objective_settings: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Create the immutable JSON document persisted alongside typed columns."""
    return {
        "schema_version": PROVENANCE_SCHEMA_VERSION,
        "dataset": dict(manifest),
        "dataset_hash": manifest.get("dataset_hash") or dataset_hash(manifest),
        "evaluated": {"start": _timestamp(evaluated_start), "end": _timestamp(evaluated_end)},
        "train": {"start": _timestamp(train_start), "end": _timestamp(train_end)},
        "holdout": {
            "boundary": _timestamp(holdout_boundary) if holdout_boundary is not None else None,
            "end": _timestamp(holdout_end) if holdout_end is not None else None,
            "excluded_from_selection": holdout_boundary is not None,
        },
        "source_contract_policy": manifest.get("source_contract_policy", SOURCE_CONTRACT_POLICY),
        "versions": {
            "code_revision": code_revision_value,
            "metric_version": metric_version,
            "fill_model_version": fill_model_version,
            "cost_model_version": cost_model_version,
            "lifecycle_model_version": lifecycle_model_version,
            "economics_epoch": economics_epoch,
            "calendar_version": calendar_version,
            "rule_version": rule_version,
        },
        "mode": mode,
        "objective_settings": dict(objective_settings or {}),
        "seed": int(seed),
        "objective_identity": objective_identity_value,
        "trial_identity": trial_identity_value,
    }
