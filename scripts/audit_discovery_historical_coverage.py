#!/usr/bin/env python3
"""Recheck trailing historical source coverage; preserve the original report.

This is an attended, read-only correction for v2 replays that bounded their
coverage check by the last available source row. Exclusions use source sessions
only. Selection is recomputed by the canonical calibration/holdout comparator.
"""
from __future__ import annotations
import argparse
from datetime import date, timedelta
import hashlib
import json
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'engine'))
import pandas as pd
from src.utils.trading_calendar import get_trading_days, trading_session_ordinals
from discovery_policy_comparison import compare


def sha(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def audit(report, manifest):
    if manifest.get('schema') != 'historical-source-manifest/v1' or not isinstance(manifest.get('symbols'), dict):
        raise ValueError('unsupported source manifest')
    indexes, boundaries, checks, kept, excluded = {}, {}, [], [], []
    for row in report['rows']:
        symbol = row['diversity_key'].split(':')[1]
        block = row['block']
        if block not in ('calibration', 'holdout'):
            raise ValueError('unsupported comparison block')
        key = (symbol, block)
        if key not in indexes:
            spec = manifest['symbols'][symbol][block]
            expected = report['input_hashes'][symbol][block]
            path = Path(spec['path'])
            if not expected or expected != spec['sha256'] or sha(path) != expected:
                raise ValueError(f'source hash mismatch: {symbol}/{block}')
            index = pd.to_datetime(pd.read_parquet(path, columns=[]).index, utc=True)
            if index.empty or index.has_duplicates or not index.is_monotonic_increasing:
                raise ValueError(f'invalid source index: {symbol}/{block}')
            indexes[key] = index
            checks.append({'symbol': symbol, 'block': block, 'sha256': expected})
        decision = pd.Timestamp(row['decision_at'])
        if decision.tzinfo is None:
            raise ValueError('decision must include timezone')
        prior_index = indexes[key][indexes[key] < decision]
        decision_day = decision.date()
        expected_days = get_trading_days(decision_day - timedelta(days=14), decision_day - timedelta(days=1))
        if not expected_days:
            raise ValueError('no expected prior session')
        expected_last = expected_days[-1].toordinal()
        # Ignore the partial next session whose overnight bars may precede UTC midnight.
        boundary_key = (symbol, block, decision.isoformat())
        if boundary_key not in boundaries:
            sessions = trading_session_ordinals(prior_index, 'cme-globex')
            completed = sessions[sessions < decision_day.toordinal()]
            boundaries[boundary_key] = int(completed.max()) if len(completed) else None
        actual_last = boundaries[boundary_key]
        if actual_last is None or actual_last < expected_last:
            excluded.append({'id': row['id'], 'block': block,
                'reason': 'uncovered_trailing_prior_session',
                'source_last_session': date.fromordinal(actual_last).isoformat() if actual_last else None,
                'expected_last_session': date.fromordinal(expected_last).isoformat()})
        else:
            kept.append(row)
    calibration = [r for r in kept if r['block'] == 'calibration']
    holdout = [r for r in kept if r['block'] == 'holdout']
    if calibration and holdout:
        comparison = compare(calibration, holdout)
    else:
        comparison = {'schema': 'discovery-policy-comparison/v1',
            'calibration_status': 'insufficient_observations',
            'calibration': {'thresholds': None, 'metrics': {'n': 0}},
            'holdout': {'metrics': {'n': 0}}, 'no_qualifying_cases': True}
    metadata_keys = ('manifest_hash', 'historical_strategy_revision', 'source_manifest_hash',
        'symbols', 'candidate_cohort_hash', 'candidate_scope', 'input_hashes',
        'rule_version', 'rule_availability', 'candidate_count', 'population_exclusions', 'limitations')
    return {**comparison, **{k: report[k] for k in metadata_keys if k in report},
        'contract_version': 'discovery-historical-experiment/v3', 'rows': kept,
        'replay_exclusions': [*report.get('replay_exclusions', []), *excluded],
        'coverage_audit': {'source_hash_checks': checks, 'rows_before': len(report['rows']),
            'rows_after': len(kept), 'trailing_coverage_exclusions': excluded,
            'method': 'canonical completed-session boundary; exclusions do not inspect strategy outcomes'},
        'validation_status': 'requires_independent_evidence_and_policy_review'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ('report', 'manifest', 'output'):
        parser.add_argument('--' + key, required=True, type=Path)
    args = parser.parse_args()
    if args.output.resolve() in (args.report.resolve(), args.manifest.resolve()):
        raise ValueError('audit must preserve original inputs')
    result = audit(json.loads(args.report.read_text()), json.loads(args.manifest.read_text()))
    result['coverage_audit'].update(original_report_sha256=sha(args.report),
        audited_source_manifest_sha256=sha(args.manifest))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    temporary = args.output.with_suffix(args.output.suffix + '.tmp')
    temporary.write_text(json.dumps(result, indent=2, sort_keys=True, allow_nan=False) + '\n')
    temporary.replace(args.output)
    print(json.dumps(result['coverage_audit']))


if __name__ == '__main__':
    main()
