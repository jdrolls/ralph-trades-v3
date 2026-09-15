from datetime import datetime, timezone
from pathlib import Path

import pytest

from discovery_historical_cohort import _artifact_ids, _evidence_lines


def test_artifact_ids_reject_non_uuid_names_and_deduplicate(tmp_path: Path):
    paths = [tmp_path / "00000000-0000-0000-0000-000000000001.parquet",
             tmp_path / "00000000-0000-0000-0000-000000000001.parquet",
             tmp_path / "not-a-run.parquet"]
    ids, invalid = _artifact_ids(paths)
    assert ids == {"00000000-0000-0000-0000-000000000001"}
    assert invalid == 1


def test_evidence_lines_exclude_later_receipts_and_reject_missing_timestamps(tmp_path: Path):
    path = tmp_path / "source.log"
    path.write_text("2026-02-01T18:00:00Z parquet_cache_hit symbol=NQ\n"
                    "2026-02-02T18:00:00Z Saved NQ\n")
    cutoff = datetime(2026, 2, 1, 20, tzinfo=timezone.utc)
    assert len(_evidence_lines(path, cutoff)) == 1
    path.write_text("Saved NQ without timestamp\n")
    with pytest.raises(ValueError, match="no timestamp"):
        _evidence_lines(path, cutoff)


def test_evidence_lines_preserves_offsets_and_rejects_ambiguous_naive_time(tmp_path: Path):
    path = tmp_path / "source.log"
    path.write_text("2026-02-01T12:59:59.900-07:00 parquet_cache_hit symbol=NQ\n"
                    "2026-02-01T20:00:00.100Z parquet_cache_hit symbol=ES\n")
    cutoff = datetime(2026, 2, 1, 20, tzinfo=timezone.utc)
    lines = _evidence_lines(path, cutoff)
    assert len(lines) == 1
    assert "12:59:59.900-07:00" in lines[0]

    path.write_text("2026-02-01 13:00:00 parquet_cache_hit symbol=NQ\n")
    with pytest.raises(ValueError, match="naive source evidence timestamp"):
        _evidence_lines(path, cutoff)
    assert len(_evidence_lines(path, cutoff, "America/Denver")) == 1
