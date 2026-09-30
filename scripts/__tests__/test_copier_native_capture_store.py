from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from copier_native_capture_v1 import PROTOCOL, COPIER_ID, APEX_ASSEMBLY_SHA256, sanitize_native_capture_for_database
from copier_observation_store import DurableCopierObservationStore


def _capture():
    return {
        "protocol": PROTOCOL, "phase": "pre_action", "copier_id": COPIER_ID,
        "durable_intent_id": "11111111-1111-1111-1111-111111111111",
        "execution_claim_id": "22222222-2222-2222-2222-222222222222",
        "pre_action_observation_id": "observation-1617", "grant_id": "33333333-3333-3333-3333-333333333333",
        "lease_id": "44444444-4444-4444-4444-444444444444", "lease_generation": 21,
        "nonce": "a" * 32, "action_plan_digest": "b" * 64,
        "desired_topology_digest": "c" * 64, "exclusion_attestation_digest": "d" * 64,
        "observer_key_id": "native-key-1617", "observer_id": "ralph-native-copier-observer",
        "observer_host": "nt-windows", "observer_session_id": "administrator-interactive-console",
        "native_pid": 11732, "native_process_start_ticks": 639263650860576173,
        "native_root_hwnd": 5899850, "native_session_id": 3,
        "captured_at": "2026-09-30T10:00:00.000000+00:00", "replay_id": "native-" + "a" * 32,
        "apex_assembly_sha256": APEX_ASSEMBLY_SHA256, "status": "reserved_master_candidate",
        "observer_addon_sha256": "a" * 64,
        "observer_addon_mvid": "11111111-2222-3333-4444-555555555555",
        "observer_source_sha256": "b" * 64, "activation_receipt_digest": "c" * 64,
        "inventory_stable": True, "target_master_present": True, "reserved_master_count": 1,
        "target_tab_selected": True, "filter_empty": True, "instrument_exact": True,
        "expected_source_count": 2, "row_count": 2, "row_source_set_exact": True,
        "follower_found": True, "follower_ratio_one": True, "follower_cross_off": True,
        "follower_copy_off": True, "source_roster_digest": "e" * 64,
        "authoritative_topology": False, "signature": "f" * 64,
    }


class _Connection:
    autocommit = False

    def __init__(self, result=True):
        self.result = result
        self.calls = []
        self.commits = 0
        self.rollbacks = 0
        self.closed = False

    def cursor(self):
        return _Cursor(self)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        self.closed = True


class _Cursor:
    def __init__(self, connection):
        self.connection = connection

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def execute(self, sql, args=None):
        self.connection.calls.append((sql, args))

    def fetchone(self):
        return (self.connection.result,)


def test_sanitizer_rejects_unknown_or_non_native_payload_before_database_access():
    malformed = _capture()
    malformed["raw_account_name"] = "must not be emitted"
    with pytest.raises(ValueError):
        sanitize_native_capture_for_database(malformed)
    with pytest.raises(ValueError):
        sanitize_native_capture_for_database({**_capture(), "native_session_id": True})


def test_store_submits_only_sanitized_capture_and_commits_only_guarded_acceptance():
    capture = _capture()
    connection = _Connection()
    DurableCopierObservationStore(lambda: connection).record_native_capture(capture)
    assert connection.calls[:2] == [
        ("SET LOCAL lock_timeout = '750ms'", None),
        ("SET LOCAL statement_timeout = '2500ms'", None),
    ]
    sql, args = connection.calls[2]
    assert "production_capability_record_copier_native_capture_v1" in sql
    assert args[1] == capture["signature"]
    assert '"raw_account_name"' not in args[0]
    assert connection.commits == 1 and connection.rollbacks == 0 and connection.closed


def test_store_rolls_back_refusal_and_does_not_treat_it_as_success():
    connection = _Connection(False)
    with pytest.raises(RuntimeError, match="native copier capture refused"):
        DurableCopierObservationStore(lambda: connection).record_native_capture(_capture())
    assert connection.commits == 0 and connection.rollbacks == 1 and connection.closed


def test_store_rejects_autocommit_and_never_submits_a_partial_payload():
    connection = _Connection()
    connection.autocommit = True
    with pytest.raises(ValueError, match="requires a transaction"):
        DurableCopierObservationStore(lambda: connection).record_native_capture(_capture())
    assert connection.calls == [] and connection.rollbacks == 1 and connection.closed
