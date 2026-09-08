"""Historical replay must reject tampering and never imply model calibration."""
from copy import deepcopy
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'scripts'))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from execution_fidelity_evidence import build_bundle, content_hash
from canary_historical_replay import replay
from test_execution_fidelity_evidence_bundle import _fixture_kwargs


def corpus():
    bundle = build_bundle(**_fixture_kwargs('literal evidence'))
    return [{'bundle_hash':content_hash(bundle), 'bundle':bundle, 'ground_truth':None}]


def test_historical_gaps_block_optimistic_reviewer_without_relabeling():
    data = corpus()
    before = deepcopy(data)
    result = replay(data)
    assert result['result'] == 'pass'
    assert result['calibration']['state'] == 'not_measured'
    assert result['calibration']['false_positive_rate'] is None
    assert result['real_canary_sessions_proven'] == 0
    assert all(d['decision'] == 'block' for d in result['rows'][0]['decisions'].values())
    assert data == before


def test_tampered_or_duplicate_historical_bundle_refused():
    data = corpus()
    data[0]['bundle']['confidence'] = 'low'
    with pytest.raises(ValueError, match='tampered'):
        replay(data)
    with pytest.raises(ValueError, match='duplicate'):
        replay(corpus() * 2)


def test_empty_corpus_cannot_produce_vacuous_acceptance():
    with pytest.raises(ValueError, match='non-empty'):
        replay([])


def test_complete_positive_control_prevents_always_block_test_double():
    data = corpus()
    data[0]['bundle']['evidence_gap_flags'] = []
    data[0]['bundle_hash'] = content_hash(data[0]['bundle'])
    result = replay(data)
    decisions = result['rows'][0]['decisions']
    assert decisions['optimistic_calibrated_simulation']['decision'] == 'approve'
    assert decisions['optimistic_uncalibrated']['decision'] == 'block'
    assert decisions['unconfigured']['decision'] == 'block'
    assert result['calibration']['state'] == 'not_measured'
