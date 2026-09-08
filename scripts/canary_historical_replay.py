#!/usr/bin/env python3
"""Offline policy replay of immutable historical bundles; never calibration.

Reads only the supplied JSON file. No DB, model endpoint, ledger, or rollout is
called. The optimistic verdict is an injected adversary, not a defect label.
"""
from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path

from execution_fidelity_evidence import _validate_bundle, content_hash
from fidelity_evaluator import EvalConfig, evaluate_bundle
from fidelity_policy_engine import decide


def replay(corpus: list[dict]) -> dict:
    if not isinstance(corpus, list) or not corpus:
        raise ValueError('non-empty historical corpus required')
    rows = []
    seen = set()
    for entry in corpus:
        bundle = entry['bundle']
        _validate_bundle(bundle)
        digest = content_hash(bundle)
        if digest != entry['bundle_hash'] or digest in seen:
            raise ValueError('tampered or duplicate historical bundle')
        seen.add(digest)
        unconfigured = evaluate_bundle(bundle, config=EvalConfig('', '', ''))
        optimistic = {
            'valid': True, 'actionable': True, 'boundary': 'fidelity_failed',
            'root_cause': 'Injected optimistic verdict for policy testing only',
            'cited_evidence': ['expected_vs_observed'],
            'blocking_uncertainties': [], 'confidence': 'high',
        }
        decisions = {
            'unconfigured': decide(bundle=bundle, evaluator_verdict=unconfigured,
                                   calibration_state='observe_only'),
            'optimistic_uncalibrated': decide(bundle=bundle, evaluator_verdict=optimistic,
                                              calibration_state='observe_only'),
            'optimistic_calibrated_simulation': decide(bundle=bundle, evaluator_verdict=optimistic,
                                                       calibration_state='calibrated'),
        }
        # Independently specified policy invariant, not a semantic ground-truth label.
        must_block = (bundle['confidence'] != 'high' or bool(bundle['evidence_gap_flags'])
                      or bundle['category'] == 'I_SUPPRESSION_DIVERGENCE')
        if any(decisions[k]['decision'] != 'block'
               for k in ('unconfigured', 'optimistic_uncalibrated')):
            raise ValueError('uncalibrated historical evidence escaped the policy gate')
        if must_block and decisions['optimistic_calibrated_simulation']['decision'] != 'block':
            raise ValueError('degraded or informational historical evidence escaped the policy gate')
        rows.append({
            'bundle_hash': digest, 'audit_date': bundle['audit_date'],
            'execution_fingerprint': bundle['execution_fingerprint'],
            'source_commit': bundle['source_versions']['executor_git_sha'],
            'category': bundle['category'], 'confidence': bundle['confidence'],
            'evidence_gap_count': len(bundle['evidence_gap_flags']),
            'deterministic_block_required': must_block,
            'decisions': {k: {'decision': v['decision'], 'reasons': v['reasons']}
                          for k, v in decisions.items()},
        })
    return {
        'schema_version': 'canary-historical-policy-replay/v1',
        'result': 'pass', 'evidence_kind': 'offline_historical_policy_replay',
        'corpus_hash': content_hash(corpus), 'bundle_count': len(rows),
        'category_counts': dict(sorted(Counter(r['category'] for r in rows).items())),
        'model_called': False, 'production_writes': 0,
        'calibration': {'state': 'not_measured', 'false_positive_rate': None,
                        'false_negative_rate': None, 'human_labels_added': 0},
        'real_canary_sessions_proven': 0, 'rows': rows,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('corpus', type=Path)
    args = parser.parse_args()
    print(json.dumps(replay(json.loads(args.corpus.read_text())), indent=2, sort_keys=True))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
