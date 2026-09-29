"""Python signer to real PostgreSQL verifier interoperability test.

Run against the disposable migration fixture with
``COPIER_OBSERVER_PG_DSN=... pytest -q scripts/__tests__/test_copier_observer_python_pg.py``.
The fixture must have the observer key ``observer-key-1`` enrolled with 32
bytes of ``0x11`` and grant the test role the reviewed record function.
"""
from datetime import datetime, timedelta, timezone
import os
from uuid import uuid4

import pytest

psycopg2 = pytest.importorskip("psycopg2")
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from copier_repair_preconditions import CopierObservationProvenance, sign_observer_receipt


@pytest.mark.parametrize("microseconds", [0, 123456])
def test_python_signature_is_accepted_by_real_postgres(microseconds):
    dsn = os.environ.get("COPIER_OBSERVER_PG_DSN")
    if not dsn:
        pytest.skip("set COPIER_OBSERVER_PG_DSN to the disposable migration fixture")
    copier_id = "python-interoperability-test"
    current = datetime.now(timezone.utc)
    observed_at = current.replace(microsecond=microseconds)
    if observed_at > current:
        observed_at -= timedelta(seconds=1)
    intent = str(uuid4())
    observation_id = "python-observation-" + uuid4().hex
    observed_digest = "a" * 64
    unsigned = CopierObservationProvenance(
        "windows_uia", observation_id, observed_at, observed_digest,
        key_id="observer-key-1", observer_id="observer-a", host="host-a",
        session_id="session-a", replay_key="python-replay-" + uuid4().hex[:20],
        claim_id="python-claim-" + uuid4().hex[:12],
        desired_topology_digest="b" * 64,
        exclusion_attestation_digest="c" * 64,
        repair_plan_digest="d" * 64,
    )
    signature = sign_observer_receipt(copier_id, intent, unsigned, bytes.fromhex("11" * 32))
    conn = psycopg2.connect(dsn)
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT public.production_capability_record_copier_observation(" + ",".join(["%s"] * 17) + ")",
                (observation_id, intent, copier_id, "b" * 64, "c" * 64, "d" * 64,
                 observed_digest, "windows_uia", "observer-key-1", "observer-a", "host-a",
                 "session-a", unsigned.replay_key, unsigned.claim_id, signature, None, observed_at),
            )
            assert cur.fetchone()[0] is True
        conn.commit()
    finally:
        conn.close()
