from datetime import datetime, timedelta, timezone

import pandas as pd
import pytest

from build_known_at_manifest import build


def test_prefix_owns_overlap_and_future_bars_are_excluded(tmp_path):
    cutoff = datetime.now(timezone.utc) + timedelta(days=1)
    past = pd.Timestamp(cutoff) - pd.Timedelta(days=1)
    prefix = tmp_path / 'prefix.parquet'
    pd.DataFrame({'Close': [1.]}, index=[past]).to_parquet(prefix)
    pd.DataFrame({'Close': [999., 2., 999.]}, index=[past, past + pd.Timedelta(hours=1), pd.Timestamp(cutoff) + pd.Timedelta(days=1)]).to_parquet(tmp_path / 'daily_NQ.parquet')
    receipt = tmp_path / 'receipt.log'
    receipt.write_text('Dated source receipt requires independent verification.\n')
    output = tmp_path / 'manifest.json'
    frame_output = tmp_path / 'frame.parquet'
    result = build(tmp_path, 'NQ', cutoff, output, frame_output, prefix, receipt)
    assert pd.read_parquet(frame_output).Close.tolist() == [1., 2.]
    assert result['selected_file_count'] == 1
    assert len(result['selected_files'][0]['sha256']) == 64
    assert result['archive_prefix']['receipt_status'] == 'requires_independent_verification'


def test_naive_cutoff_and_unreceipted_prefix_reject(tmp_path):
    with pytest.raises(ValueError, match='timezone'):
        build(tmp_path, 'NQ', datetime(2026, 1, 1), tmp_path / 'out')
    with pytest.raises(ValueError, match='receipt'):
        build(tmp_path, 'NQ', datetime.now(timezone.utc), tmp_path / 'out', archive_prefix=tmp_path / 'p')


def test_conflicting_sources_require_explicit_known_time_precedence(tmp_path):
    import os
    cutoff = datetime.now(timezone.utc) + timedelta(days=1)
    stamp = pd.Timestamp(cutoff) - pd.Timedelta(days=1)
    older = tmp_path / 'a_NQ.parquet'
    newer = tmp_path / 'b_NQ.parquet'
    pd.DataFrame({'Close': [1.]}, index=[stamp]).to_parquet(older)
    pd.DataFrame({'Close': [2.]}, index=[stamp]).to_parquet(newer)
    os.utime(older, (cutoff.timestamp() - 200, cutoff.timestamp() - 200))
    os.utime(newer, (cutoff.timestamp() - 100, cutoff.timestamp() - 100))
    with pytest.raises(ValueError, match='conflicting'):
        build(tmp_path, 'NQ', cutoff, tmp_path / 'rejected.json')
    result = build(tmp_path, 'NQ', cutoff, tmp_path / 'manifest.json',
                   tmp_path / 'frame.parquet', conflict_policy='latest_mtime')
    assert result['conflicting_timestamps'] == 1
    assert result['duplicate_rows_removed'] == 1
    assert pd.read_parquet(tmp_path / 'frame.parquet').Close.tolist() == [2.]
