from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
from types import SimpleNamespace
from uuid import UUID

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import incident_operational_capability as capability


NOW = datetime(2026, 9, 8, 12, 0, tzinfo=timezone.utc)
INTENT = UUID('11111111-1111-1111-1111-111111111111')


def request():
    return SimpleNamespace(
        durable_intent=SimpleNamespace(intent_id=INTENT),
        scope=SimpleNamespace(copier_id='copier-a'),
    )


def observation(**overrides):
    values = {
        'durable_intent_id': str(INTENT), 'copier_id': 'copier-a',
        'observed_at': NOW - timedelta(seconds=1),
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_binding_is_explicitly_bound_to_request_intent_and_copier():
    assert capability._copier_observation_matches_request(observation(), request(), NOW)
    assert not capability._copier_observation_matches_request(
        observation(durable_intent_id=str(UUID('22222222-2222-2222-2222-222222222222'))), request(), NOW,
    )
    assert not capability._copier_observation_matches_request(
        observation(copier_id='copier-other'), request(), NOW,
    )


def test_binding_must_still_be_fresh_after_claim_fence():
    assert not capability._copier_observation_matches_request(
        observation(observed_at=NOW - timedelta(seconds=10, microseconds=1)), request(), NOW,
    )
    assert not capability._copier_observation_matches_request(
        observation(observed_at=NOW + timedelta(microseconds=1)), request(), NOW,
    )
