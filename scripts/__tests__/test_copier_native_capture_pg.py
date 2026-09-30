"""Disposable-PostgreSQL checks for signed native capture ingestion (#1617)."""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
from threading import Event, Thread
import time
from uuid import UUID

import pytest
psycopg2 = pytest.importorskip("psycopg2")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import copier_native_capture_v1 as native
import copier_post_action_receipt_v2 as post_action


ADMIN_DSN = os.environ.get("COPIER_OBSERVER_ADMIN_DSN")
CAP_DSN = os.environ.get("COPIER_OBSERVER_PG_DSN")
INTENT = UUID("11111111-1111-1111-1111-111111111111")
CLAIM = UUID("55555555-5555-5555-5555-555555555555")
SECRET = bytes.fromhex("33" * 32)
KEY = native.NativeCaptureKey("native-test-1617", SECRET,
                              "ralph-native-copier-observer", "nt-windows", "session-1617",
                              "a" * 64, "11111111-2222-3333-4444-555555555555", "b" * 64, "c" * 64)
OTHER = post_action.NonTargetFollowerState(native.native_other_identity_hmac(
    "NativeOther", SECRET, durable_intent_id=INTENT, execution_claim_id=CLAIM, nonce="1" * 32))
ROSTER_DIGEST = post_action.post_action_roster_digest((OTHER,))


def _connections():
    if not ADMIN_DSN or not CAP_DSN:
        pytest.skip("requires the disposable copier-observation PostgreSQL fixture")
    admin = psycopg2.connect(ADMIN_DSN)
    cap = psycopg2.connect(CAP_DSN)
    return admin, cap


def test_signed_native_capture_is_append_only_exactly_claim_bound_and_capability_cannot_read_keys():
    admin, cap = _connections()
    now = datetime.now(timezone.utc)
    try:
        with admin.cursor() as cur:
            cur.execute("""INSERT INTO public.production_capability_copier_native_observer_keys_v1(
                key_id,observer_id,observer_host,observer_session_id,expected_addon_sha256,
                expected_addon_mvid,expected_source_sha256,expected_activation_receipt_digest,secret)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (key_id) DO NOTHING""",
                        (KEY.key_id, KEY.observer_id, KEY.host, KEY.observer_session_id,
                         KEY.expected_addon_sha256, KEY.expected_addon_mvid, KEY.expected_source_sha256,
                         KEY.expected_activation_receipt_digest, SECRET))
            cur.execute("""SELECT i.execution_claimed_at,i.grant_id,i.lease_id,i.owner_id,
                       o.observation_id,o.repair_plan_digest,o.desired_topology_digest,
                       o.observer_key_id,
                       o.exclusion_attestation_digest
                  FROM public.production_capability_intents i
                  JOIN public.production_capability_copier_observations o ON o.durable_intent_id=i.intent_id
                 WHERE i.intent_id=%s AND i.execution_claim_id=%s""", (str(INTENT), str(CLAIM)))
            context = cur.fetchone()
        admin.commit()
        assert context is not None
        (claimed_at, grant_id, lease_id, _owner, observation_id, plan, desired,
         preaction_key_id, exclusions) = context
        capture = {
            "protocol": native.PROTOCOL, "phase": "pre_action", "copier_id": native.COPIER_ID,
            "durable_intent_id": str(INTENT), "execution_claim_id": str(CLAIM),
            "pre_action_observation_id": observation_id, "grant_id": str(grant_id),
                "lease_id": str(lease_id), "lease_generation": 21, "nonce": "1" * 32,
            "action_plan_digest": plan, "desired_topology_digest": desired,
            "exclusion_attestation_digest": exclusions, "observer_key_id": KEY.key_id,
            "observer_id": KEY.observer_id, "observer_host": KEY.host,
            "observer_session_id": KEY.observer_session_id, "native_pid": 11732,
            "native_process_start_ticks": 639263650860576173, "native_root_hwnd": 5899850,
            "native_session_id": 3, "captured_at": now.isoformat(timespec="microseconds"),
            "replay_id": "pg-native-capture-1617", "apex_assembly_sha256": native.APEX_ASSEMBLY_SHA256,
            "observer_addon_sha256": KEY.expected_addon_sha256,
            "observer_addon_mvid": KEY.expected_addon_mvid,
            "observer_source_sha256": KEY.expected_source_sha256,
            "activation_receipt_digest": KEY.expected_activation_receipt_digest,
            "status": "reserved_master_candidate", "inventory_stable": True,
            "target_master_present": True, "reserved_master_count": 1, "target_tab_selected": True,
            "filter_empty": True, "instrument_exact": True, "expected_source_count": 2,
            "row_count": 2, "row_source_set_exact": True, "follower_found": True,
            "follower_ratio_one": True, "follower_cross_off": True, "follower_copy_off": True,
                "source_roster_digest": ROSTER_DIGEST, "authoritative_topology": False, "signature": "",
        }
        capture["signature"] = native.sign_native_capture(capture, SECRET)
        encoded = json.dumps(capture, sort_keys=True, separators=(",", ":"))
        # A revoked pre-action key must reject capture even though the native
        # capture's own signature remains valid.
        with admin.cursor() as cur:
            cur.execute("UPDATE public.production_capability_copier_observer_keys SET active=false WHERE key_id=%s",
                        (preaction_key_id,))
        admin.commit()
        with cap.cursor() as cur:
            cur.execute("SELECT public.production_capability_record_copier_native_capture_v1(%s::jsonb,%s)",
                        (encoded, capture["signature"]))
            assert cur.fetchone()[0] is False
        cap.rollback()
        with admin.cursor() as cur:
            cur.execute("UPDATE public.production_capability_copier_observer_keys SET active=true WHERE key_id=%s",
                        (preaction_key_id,))
        admin.commit()
        with cap.cursor() as cur:
            cur.execute("""SELECT has_table_privilege(current_user,
                'public.production_capability_copier_native_observer_keys_v1','SELECT'),
                has_table_privilege(current_user,
                'public.production_capability_copier_native_observer_keys_v1','INSERT')""")
            assert cur.fetchone() == (False, False)
            cur.execute("SELECT public.production_capability_record_copier_native_capture_v1(%s::jsonb,%s)",
                        (encoded, capture["signature"]))
            assert cur.fetchone()[0] is True
            # The successful ingestion retains the pre-action key FOR SHARE
            # until commit, so concurrent revocation waits for the transaction.
            updater_ready = Event()
            updater_done = Event()
            updater_pid = []
            def revoke_preaction_key():
                connection = psycopg2.connect(ADMIN_DSN)
                try:
                    with connection.cursor() as revoke:
                        revoke.execute("SELECT pg_backend_pid()")
                        updater_pid.append(revoke.fetchone()[0])
                        updater_ready.set()
                        revoke.execute("UPDATE public.production_capability_copier_observer_keys SET active=false WHERE key_id=%s",
                                       (preaction_key_id,))
                    connection.commit()
                finally:
                    connection.close()
                    updater_done.set()
            updater = Thread(target=revoke_preaction_key, daemon=True)
            updater.start()
            assert updater_ready.wait(2)
            deadline = time.monotonic() + 3
            blocked = False
            while time.monotonic() < deadline:
                with admin.cursor() as monitor:
                    monitor.execute("SELECT cardinality(pg_blocking_pids(%s)) > 0", (updater_pid[0],))
                    blocked = bool(monitor.fetchone()[0])
                if blocked:
                    break
                time.sleep(0.02)
            assert blocked
            cap.commit()
            updater.join(timeout=3)
            assert updater_done.is_set()
            with admin.cursor() as restore:
                restore.execute("UPDATE public.production_capability_copier_observer_keys SET active=true WHERE key_id=%s",
                                (preaction_key_id,))
            admin.commit()
            # Unique intent/claim/nonce/replay makes resubmission non-idempotent.
            cur.execute("SELECT public.production_capability_record_copier_native_capture_v1(%s::jsonb,%s)",
                        (encoded, capture["signature"]))
            assert cur.fetchone()[0] is False
            cap.rollback()
            bad = dict(capture)
            bad["native_session_id"] = 4
            cur.execute("SELECT public.production_capability_record_copier_native_capture_v1(%s::jsonb,%s)",
                        (json.dumps(bad, sort_keys=True, separators=(",", ":")), capture["signature"]))
            assert cur.fetchone()[0] is False
            cap.rollback()
            # ->> would render this JSON number as the same decimal nonce; the
            # SQL boundary must enforce JSON string type, not regex alone.
            bad = dict(capture)
            bad["nonce"] = int(capture["nonce"])
            bad["signature"] = native.sign_native_capture(bad, SECRET)
            cur.execute("SELECT public.production_capability_record_copier_native_capture_v1(%s::jsonb,%s)",
                        (json.dumps(bad, sort_keys=True, separators=(",", ":")), bad["signature"]))
            assert cur.fetchone()[0] is False
            cap.rollback()
        with admin.cursor() as cur:
            cur.execute("""SELECT count(*),min(native_session_id),min(source_roster_count),
                       bool_and(capture_payload->>'authoritative_topology'='false')
                  FROM public.production_capability_copier_native_captures_v1
                 WHERE intent_id=%s""", (str(INTENT),))
            assert cur.fetchone() == (1, 3, 2, True)
            cur.execute("""SELECT lease_generation,nonce,source_roster_count,source_roster_digest
                  FROM public.production_capability_copier_attempt_context_v2 WHERE intent_id=%s""",
                        (str(INTENT),))
            assert cur.fetchone() == (21, "1" * 32, 2, ROSTER_DIGEST)
        admin.commit()
    finally:
        cap.close()
        admin.close()
