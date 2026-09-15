import copy
import pandas as pd
import pytest
import audit_discovery_historical_coverage as coverage


def inputs(tmp_path, last_holdout):
    manifest = {'schema': 'historical-source-manifest/v1', 'symbols': {'NQ': {}}}
    hashes = {}
    for block, stamp in [('calibration', '2026-04-17T15:00Z'), ('holdout', last_holdout)]:
        path = tmp_path / f'{block}.parquet'
        pd.DataFrame({'Close': [1.]}, index=pd.to_datetime([stamp], utc=True)).to_parquet(path)
        hashes[block] = coverage.sha(path)
        manifest['symbols']['NQ'][block] = {'path': str(path), 'sha256': hashes[block]}
    report = {'input_hashes': {'NQ': hashes}, 'rows': [
        {'id': 'a', 'diversity_key': 'trend:NQ:GLOBEX', 'block': 'calibration', 'decision_at': '2026-04-20T00:00Z'},
        {'id': 'a', 'diversity_key': 'trend:NQ:GLOBEX', 'block': 'holdout', 'decision_at': '2026-07-01T00:00Z'}]}
    return report, manifest


def test_stale_april_source_does_not_count_as_july_coverage(tmp_path):
    report, manifest = inputs(tmp_path, '2026-04-17T15:00Z')
    result = coverage.audit(report, manifest)
    assert len(result['rows']) == 1
    assert result['coverage_audit']['trailing_coverage_exclusions'][0]['expected_last_session'] == '2026-06-30'
    assert result['calibration_status'] == 'insufficient_observations'
    assert len(report['rows']) == 2


def test_complete_source_reuses_identical_rows_with_canonical_comparison(tmp_path, monkeypatch):
    report, manifest = inputs(tmp_path, '2026-06-30T15:00Z')
    observed = []
    monkeypatch.setattr(coverage, 'compare', lambda cal, hold: observed.append((cal, hold)) or {'calibration_status': 'selected_on_calibration'})
    result = coverage.audit(report, manifest)
    assert result['rows'] == report['rows']
    assert observed == [([report['rows'][0]], [report['rows'][1]])]
    assert result['coverage_audit']['trailing_coverage_exclusions'] == []
    assert result['validation_status'] != 'reviewed_for_release'


def test_source_hash_mismatch_fails_closed(tmp_path):
    report, manifest = inputs(tmp_path, '2026-06-30T15:00Z')
    manifest['symbols']['NQ']['holdout']['sha256'] = 'f' * 64
    with pytest.raises(ValueError, match='source hash mismatch'):
        coverage.audit(report, manifest)
