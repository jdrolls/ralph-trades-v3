"""Disposable-PostgreSQL tests for the reserved #1617 terminal receipt wrapper."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from dataclasses import replace
import os
from pathlib import Path
import sys
from threading import Barrier
from uuid import UUID

import pytest
import psycopg2.extras
psycopg2 = pytest.importorskip("psycopg2")

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import copier_observation_store as store_module
import copier_post_action_receipt_v2 as v2
import copier_native_capture_v1 as native_capture

INTENT = UUID("11111111-1111-1111-1111-111111111111")
CLAIM = UUID("55555555-5555-5555-5555-555555555555")
CAP_DSN = os.environ.get("COPIER_OBSERVER_PG_DSN")
ADMIN_DSN = os.environ.get("COPIER_OBSERVER_ADMIN_DSN")


def _admin():
    if not ADMIN_DSN:
        pytest.skip("set COPIER_OBSERVER_ADMIN_DSN to the disposable migration fixture")
    conn = psycopg2.connect(ADMIN_DSN)
    psycopg2.extras.register_uuid(conn_or_curs=conn)
    return conn


def _cap():
    if not CAP_DSN:
        pytest.skip("set COPIER_OBSERVER_PG_DSN to the disposable migration fixture")
    conn = psycopg2.connect(CAP_DSN)
    psycopg2.extras.register_uuid(conn_or_curs=conn)
    return conn


def _receipt() -> tuple[v2.CopierPostActionReceiptV2, str, object, str]:
    conn = _admin()
    try:
        with conn.cursor() as cur:
            cur.execute("""SELECT i.execution_claimed_at,i.replay_key,i.grant_id,i.lease_id,
                       o.observation_id,o.desired_topology_digest,o.exclusion_attestation_digest,
                       o.repair_plan_digest,o.observer_key_id,o.observer_id,o.observer_host,
                       o.observer_session_id
                  FROM public.production_capability_intents i
                  JOIN public.production_capability_copier_observations o ON o.durable_intent_id=i.intent_id
                 WHERE i.intent_id=%s""", (str(INTENT),))
            row = cur.fetchone()
        assert row is not None
        (claimed_at, replay_key, grant_id, lease_id, observation_id, desired, exclusions,
         plan, key_id, observer_id, host, session_id) = row
        action_at = claimed_at + timedelta(milliseconds=1)
        with conn.cursor() as cur:
            cur.execute("SELECT prepared_at,recorded_at FROM public.production_capability_copier_attempt_context_v2 WHERE intent_id=%s",
                        (str(INTENT),))
            prepared = cur.fetchone()
        if prepared is not None:
            action_at = max(action_at, prepared[0] + timedelta(milliseconds=1),
                            prepared[1] + timedelta(milliseconds=1))
        other_identity = native_capture.native_other_identity_hmac(
            "NativeOther", bytes.fromhex("33" * 32), durable_intent_id=INTENT,
            execution_claim_id=CLAIM, nonce="1" * 32)
        other = v2.NonTargetFollowerState(other_identity)
        with conn.cursor() as cur:
            cur.execute("""SELECT source_roster_count,source_roster_digest
                FROM public.production_capability_copier_attempt_context_v2 WHERE intent_id=%s""",
                        (str(INTENT),))
            native_context = cur.fetchone()
        assert native_context == (2, v2.post_action_roster_digest((other,)))
        receipt = v2.CopierPostActionReceiptV2(
            copier_id=v2.COPIER_ID, durable_intent_id=INTENT, execution_claim_id=CLAIM,
            attempt_claimed_at=claimed_at, pre_action_observation_id=observation_id,
            grant_id=UUID(str(grant_id)), lease_id=UUID(str(lease_id)), lease_generation=21,
            nonce="1" * 32, action_plan_digest=plan,
            desired_topology_digest=desired, exclusion_attestation_digest=exclusions,
            observer_key_id=key_id, observer_id=observer_id, observer_host=host,
            observer_session_id=session_id, native_pid=11732,
            native_process_start_ticks=639263650860576173, native_root_hwnd=5899850,
            native_session_id=3, action_receipt_sha256="d" * 64,
            replay_id="post-action-" + str(replay_key), action_completed_at=action_at,
            capture_started_at=action_at + timedelta(milliseconds=1),
            capture_completed_at=action_at + timedelta(milliseconds=2),
            other_followers=(other,), source_roster_count=2,
            source_roster_digest=native_context[1],
            post_topology_digest=v2.post_action_topology_digest((other,)),
        )
        secret = bytes.fromhex("11" * 32)
        signed = replace(receipt, signature=v2.sign_post_action_receipt(receipt, secret))
        return signed, observation_id, action_at, secret.hex()
    finally:
        conn.close()


def _seed_attempt_and_completion(receipt):
    """Owner-only setup mirrors future independently reviewed producers."""
    conn = _admin()
    try:
        with conn.cursor() as cur:
            cur.execute("""INSERT INTO public.production_capability_copier_attempt_context_v2(
                intent_id,execution_claim_id,pre_action_observation_id,grant_id,lease_id,
                lease_generation,nonce,action_plan_digest,desired_topology_digest,
                exclusion_attestation_digest,native_pid,native_process_start_ticks,
                native_root_hwnd,native_session_id,source_roster_count,source_roster_digest,prepared_at,recorded_at)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT (intent_id) DO NOTHING""", (
                    str(receipt.durable_intent_id),str(receipt.execution_claim_id),
                    receipt.pre_action_observation_id,str(receipt.grant_id),str(receipt.lease_id),
                    receipt.lease_generation,receipt.nonce,receipt.action_plan_digest,
                    receipt.desired_topology_digest,receipt.exclusion_attestation_digest,
                    receipt.native_pid,receipt.native_process_start_ticks,receipt.native_root_hwnd,
                    receipt.native_session_id,receipt.source_roster_count,receipt.source_roster_digest,
                    receipt.attempt_claimed_at+timedelta(microseconds=500),
                    receipt.attempt_claimed_at+timedelta(microseconds=750)))
            cur.execute("""INSERT INTO public.production_capability_copier_executor_completions_v2(
                intent_id,execution_claim_id,action_receipt_sha256,action_completed_at,recorded_at)
                VALUES (%s,%s,%s,%s,%s)""", (
                    str(receipt.durable_intent_id),str(receipt.execution_claim_id),
                    receipt.action_receipt_sha256,receipt.action_completed_at,
                    receipt.action_completed_at+timedelta(microseconds=500)))
        conn.commit()
    finally:
        conn.close()


def _store():
    return store_module.DurableCopierObservationStore(_cap)


def _attempt(store, receipt, observation_id, action_at, barrier=None, expected_sha="d" * 64, expected_completed_at=None):
    try:
        if barrier:
            barrier.wait(timeout=3)
        with store.copier_terminal_fence(INTENT, CLAIM, "owner-1", observation_id) as fence:
            fence.record_complete_receipt(
                receipt, expected_action_receipt_sha256=expected_sha,
                expected_action_completed_at=expected_completed_at or action_at,
            )
        return "accepted"
    except Exception as exc:
        return "refused:" + type(exc).__name__ + ":" + str(exc)


def test_post_action_v2_hmac_and_terminalizer_are_atomic_and_one_shot():
    if not CAP_DSN or not ADMIN_DSN:
        pytest.skip("requires the disposable copier observation fixture")
    conn = _admin()
    try:
        with conn.cursor() as cur:
            cur.execute("""SET session_replication_role=replica;
                UPDATE public.production_capability_intents
                   SET execution_claimed_at=clock_timestamp()-interval '2 seconds'
                 WHERE intent_id=%s;
                UPDATE public.production_capability_risk_attestations SET observed_at=clock_timestamp()
                 WHERE risk_attestation_id='risk-1';
                UPDATE public.production_capability_copier_observations
                   SET observed_at=(SELECT execution_claimed_at FROM public.production_capability_intents WHERE intent_id=%s)
                 WHERE durable_intent_id=%s;
                SET session_replication_role=origin""",(str(INTENT),str(INTENT),str(INTENT)))
        conn.commit()
    finally:
        conn.close()
    receipt, observation_id, action_at, _ = _receipt()
    # A signed pre-action native capture supplies attempt context. The terminal
    # path still refuses until independent executor completion is recorded.
    no_completion = _attempt(_store(), receipt, observation_id, action_at)
    assert no_completion.startswith("refused:RuntimeError:copier terminal receipt refused"), no_completion
    _seed_attempt_and_completion(receipt)
    check = _admin()
    try:
        with check.cursor() as cur:
            cur.execute("""SELECT a.execution_claim_id,a.pre_action_observation_id,a.grant_id,a.lease_id,
                       a.lease_generation,a.nonce,a.action_plan_digest,a.desired_topology_digest,
                       a.exclusion_attestation_digest,a.native_pid,a.native_process_start_ticks,
                       a.native_root_hwnd,a.native_session_id,a.source_roster_count,a.source_roster_digest,
                       a.prepared_at,a.recorded_at,e.action_receipt_sha256,e.action_completed_at,e.recorded_at
                  FROM public.production_capability_copier_attempt_context_v2 a
                  JOIN public.production_capability_copier_executor_completions_v2 e USING (intent_id)
                 WHERE a.intent_id=%s""", (str(INTENT),))
            bound = cur.fetchone()
        assert bound is not None
        expected = (receipt.execution_claim_id, receipt.pre_action_observation_id, receipt.grant_id,
                    receipt.lease_id, receipt.lease_generation, receipt.nonce, receipt.action_plan_digest,
                    receipt.desired_topology_digest, receipt.exclusion_attestation_digest, receipt.native_pid,
                    receipt.native_process_start_ticks, receipt.native_root_hwnd, receipt.native_session_id,
                    receipt.source_roster_count, receipt.source_roster_digest)
        assert bound[:15] == expected, (bound[:15], expected)
        assert bound[15] <= bound[16] <= receipt.action_completed_at <= bound[19]
        assert bound[17] == receipt.action_receipt_sha256
        assert bound[18] == receipt.action_completed_at
    finally:
        check.close()
    secret = bytes.fromhex("11" * 32)
    wrong_contexts = (
        replace(receipt, native_pid=receipt.native_pid + 1),
        replace(receipt, native_session_id=receipt.native_session_id + 1),
        replace(receipt, native_process_start_ticks=receipt.native_process_start_ticks + 1),
        replace(receipt, native_root_hwnd=receipt.native_root_hwnd + 1),
        replace(receipt, lease_generation=receipt.lease_generation + 1),
        replace(receipt, nonce="2" * 32),
        replace(receipt, other_followers=(), source_roster_count=1,
                source_roster_digest=v2.post_action_roster_digest(()),
                post_topology_digest=v2.post_action_topology_digest(())),
    )
    for altered in wrong_contexts:
        altered = replace(altered, signature=v2.sign_post_action_receipt(replace(altered, signature=None), secret))
        assert _attempt(_store(), altered, observation_id, action_at).startswith(
            "refused:RuntimeError:copier terminal receipt refused")
    wrong_hash = replace(receipt, action_receipt_sha256="f" * 64, signature=None)
    wrong_hash = replace(wrong_hash, signature=v2.sign_post_action_receipt(wrong_hash, secret))
    assert _attempt(_store(), wrong_hash, observation_id, action_at, expected_sha="f" * 64).startswith(
        "refused:RuntimeError:copier terminal receipt refused")
    wrong_completion = replace(receipt, action_completed_at=action_at + timedelta(milliseconds=1), signature=None)
    wrong_completion = replace(wrong_completion, signature=v2.sign_post_action_receipt(wrong_completion, secret))
    assert _attempt(_store(), wrong_completion, observation_id, action_at, expected_completed_at=wrong_completion.action_completed_at).startswith(
        "refused:RuntimeError:copier terminal receipt refused")
    admin = _admin()
    with admin.cursor() as cur:
        payload = v2.canonical_post_action_payload(receipt).decode("utf-8")
        cur.execute("""SELECT public.production_capability_canonical_json_v2(%s::jsonb)=%s,
                 encode(public.production_capability_crypto_hmac(convert_to(
                   public.production_capability_canonical_json_v2(%s::jsonb),'UTF8'),
                   decode(repeat('11',32),'hex')),'hex')=%s,
                 public.production_capability_canonical_json_v2(%s::jsonb)""",
                    (payload,payload,payload,receipt.signature,payload))
        canonical_ok,hmac_ok,pg_payload = cur.fetchone()
        if not canonical_ok:
            mismatch = next((i for i,(a,b) in enumerate(zip(payload,pg_payload)) if a != b), min(len(payload),len(pg_payload)))
            raise AssertionError((mismatch,payload[max(0,mismatch-50):mismatch+100],pg_payload[max(0,mismatch-50):mismatch+100],len(payload),len(pg_payload)))
        assert hmac_ok, "PostgreSQL HMAC mismatch"
    try:
        with admin.cursor() as cur:
            # Simulate a generic receipt refusal after the signed terminal row is
            # tentatively inserted. The wrapper must raise and roll everything back.
            cur.execute("""CREATE FUNCTION public.test_refuse_generic_receipt() RETURNS trigger
                          LANGUAGE plpgsql AS $$ BEGIN
                            INSERT INTO public.production_capability_receipts
                              (receipt_id,intent_id,result,detail_code,observation)
                            VALUES ('ralph:production-capability:v1:' || repeat('0',64),
                                    NEW.intent_id,'unknown','reconciliation_test',NULL);
                            RETURN NEW;
                          END $$""")
            cur.execute("""CREATE TRIGGER test_refuse_generic_receipt
                          BEFORE INSERT ON public.production_capability_copier_terminal_receipts
                          FOR EACH ROW EXECUTE FUNCTION public.test_refuse_generic_receipt()""")
        admin.commit()
    finally:
        admin.close()

    result = _attempt(_store(), receipt, observation_id, action_at)
    assert result.startswith(("refused:RaiseException:copier successful receipt terminalization refused",
                              "refused:RuntimeError:copier terminal receipt refused")), result
    check = _admin()
    try:
        with check.cursor() as cur:
            cur.execute("""SELECT
                  (SELECT count(*) FROM public.production_capability_copier_terminal_receipts WHERE intent_id=%s),
                  (SELECT count(*) FROM public.production_capability_receipts WHERE intent_id=%s),
                  (SELECT execution_state FROM public.production_capability_intents WHERE intent_id=%s)""",
                (str(INTENT), str(INTENT), str(INTENT)))
            assert cur.fetchone() == (0, 0, "claimed")
            cur.execute("DROP TRIGGER test_refuse_generic_receipt ON public.production_capability_copier_terminal_receipts")
            cur.execute("DROP FUNCTION public.test_refuse_generic_receipt()")
        check.commit()
    finally:
        check.close()

    # Two independent capability connections contend on the same claim. The
    # first terminalizes; the second observes completed state and refuses.
    barrier = Barrier(2)
    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(lambda _: _attempt(_store(), receipt, observation_id, action_at, barrier), range(2)))
    assert sum(value == "accepted" for value in outcomes) == 1, outcomes
    assert sum(value.startswith(("refused:RaiseException:", "refused:RuntimeError:")) for value in outcomes) == 1, outcomes
    final = _admin()
    try:
        with final.cursor() as cur:
            cur.execute("""SELECT t.receipt_kind,r.result,i.execution_state
                  FROM public.production_capability_copier_terminal_receipts t
                  JOIN public.production_capability_receipts r USING (intent_id)
                  JOIN public.production_capability_intents i USING (intent_id)
                 WHERE t.intent_id=%s""", (str(INTENT),))
            assert cur.fetchone() == ("complete", "success", "completed")
            cur.execute("""SELECT has_function_privilege('ralph_production_capability',
                       'public.production_capability_record_receipt(text,uuid,uuid,text,text,text,jsonb)','EXECUTE'),
                       has_function_privilege('ralph_production_capability',
                       'public.production_capability_record_copier_terminal_receipt_v2(jsonb,text,text,timestamptz)','EXECUTE'),
                       has_table_privilege('ralph_production_capability',
                       'public.production_capability_copier_attempt_context_v2','INSERT'),
                       has_table_privilege('ralph_production_executor',
                       'public.production_capability_copier_attempt_context_v2','INSERT')""")
            assert cur.fetchone() == (False, True, False, False)
        final.commit()
    finally:
        final.close()


def test_unknown_requires_protected_drain_and_serializes_with_claim_recovery():
    if not CAP_DSN or not ADMIN_DSN:
        pytest.skip("requires the disposable copier observation fixture")
    complete, observation_id, _, _ = _receipt()
    admin = _admin()
    try:
        with admin.cursor() as cur:
            cur.execute("""SET session_replication_role=replica;
                DELETE FROM public.production_capability_copier_terminal_receipts WHERE intent_id=%s;
                DELETE FROM public.production_capability_copier_attempt_context_v2 WHERE intent_id=%s;
                DELETE FROM public.production_capability_copier_executor_completions_v2 WHERE intent_id=%s;
                DELETE FROM public.production_capability_copier_dispatch_drains_v2 WHERE intent_id=%s;
                DELETE FROM public.production_capability_receipts WHERE intent_id=%s;
                UPDATE public.production_capability_intents
                   SET execution_state='claimed',execution_claimed_at=clock_timestamp()-interval '31 seconds'
                 WHERE intent_id=%s;
                UPDATE public.production_capability_copier_observations
                   SET observed_at=(SELECT execution_claimed_at FROM public.production_capability_intents WHERE intent_id=%s)
                 WHERE observation_id=%s;
                SET session_replication_role=origin""",
                (str(INTENT),str(INTENT),str(INTENT),str(INTENT),str(INTENT),str(INTENT),str(INTENT),observation_id))
            cur.execute("""SELECT execution_claimed_at,grant_id,lease_id,replay_key
                             FROM public.production_capability_intents WHERE intent_id=%s""", (str(INTENT),))
            claimed_at, grant_id, lease_id, replay_key = cur.fetchone()
        admin.commit()
    finally:
        admin.close()

    unknown = v2.CopierPostActionUnknownV2(
        copier_id=v2.COPIER_ID, durable_intent_id=INTENT, execution_claim_id=CLAIM,
        attempt_claimed_at=claimed_at, pre_action_observation_id=observation_id,
        grant_id=UUID(str(grant_id)), lease_id=UUID(str(lease_id)), lease_generation=1,
        nonce="1" * 32, action_plan_digest="a" * 64,
        desired_topology_digest="a" * 64, exclusion_attestation_digest="a" * 64,
        observer_key_id="observer-key-1", observer_id="observer-a", observer_host="host-a",
        observer_session_id="session-a", native_pid=11732,
        native_process_start_ticks=639263650860576173, native_root_hwnd=5899850,
        native_session_id=3, action_receipt_sha256=None, replay_id="unknown-" + str(replay_key),
        observed_at=__import__("datetime").datetime.now(__import__("datetime").timezone.utc),
        reason=v2.PostActionUnknownReason.DISPATCH_OUTCOME_UNKNOWN,
    )
    unknown = replace(unknown, signature=v2.sign_post_action_receipt(unknown, bytes.fromhex("11" * 32)))
    admin = _admin()
    try:
        with admin.cursor() as cur:
            cur.execute("""INSERT INTO public.production_capability_copier_attempt_context_v2(
                intent_id,execution_claim_id,pre_action_observation_id,grant_id,lease_id,
                lease_generation,nonce,action_plan_digest,desired_topology_digest,
                exclusion_attestation_digest,native_pid,native_process_start_ticks,
                native_root_hwnd,native_session_id,source_roster_count,source_roster_digest,prepared_at,recorded_at)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""", (
                    str(INTENT),str(CLAIM),observation_id,str(grant_id),str(lease_id),1,"1"*32,
                    "a"*64,"a"*64,"a"*64,11732,639263650860576173,5899850,3,1,
                    v2.post_action_roster_digest(()),claimed_at+timedelta(seconds=1),
                    claimed_at+timedelta(seconds=1.5)))
            cur.execute("""INSERT INTO public.production_capability_copier_dispatch_drains_v2(
                intent_id,execution_claim_id,latest_dispatch_permit_at,confirmed_drained_at,recorded_at)
                VALUES (%s,%s,%s,%s,%s)""", (
                    str(INTENT),str(CLAIM),claimed_at+timedelta(seconds=30),
                    claimed_at+timedelta(seconds=30,milliseconds=100),
                    claimed_at+timedelta(seconds=30,milliseconds=200)))
        admin.commit()
    finally:
        admin.close()
    # A premature signed UNKNOWN is rejected by the SQL protected drain-time gate.
    early = replace(unknown, observed_at=claimed_at + timedelta(seconds=1), signature=None)
    early = replace(early, signature=v2.sign_post_action_receipt(early, bytes.fromhex("11" * 32)))
    with pytest.raises(RuntimeError, match="copier terminal receipt refused"):
        _store().record_drained_unknown(early)

    admin = _admin()
    try:
        with admin.cursor() as cur:
            cur.execute("""CREATE FUNCTION public.test_delay_terminal_insert() RETURNS trigger
                          LANGUAGE plpgsql AS $$ BEGIN PERFORM pg_advisory_xact_lock(1617,1); PERFORM pg_sleep(0.6); RETURN NEW; END $$""")
            cur.execute("""CREATE TRIGGER test_delay_terminal_insert
                          AFTER INSERT ON public.production_capability_copier_terminal_receipts
                          FOR EACH ROW EXECUTE FUNCTION public.test_delay_terminal_insert()""")
        admin.commit()
    finally:
        admin.close()

    def terminalize():
        try:
            _store().record_drained_unknown(unknown)
            return "terminal"
        except Exception:
            return "refused"

    def recover():
        conn = _cap()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT public.production_capability_recover_execution_claim(%s,%s)",
                            (str(INTENT), "owner-1"))
                result = cur.fetchone()[0]
            conn.commit()
            return bool(result)
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        terminal_future = pool.submit(terminalize)
        # Wait until the terminalizer's AFTER INSERT trigger has acquired its
        # test advisory lock. At that point it already holds the intent lock.
        import time
        deadline = time.monotonic() + 2.0
        entered = False
        probe = _admin()
        try:
            while time.monotonic() < deadline:
                with probe.cursor() as cur:
                    cur.execute("SELECT EXISTS (SELECT 1 FROM pg_locks WHERE locktype='advisory' AND classid=1617 AND objid=1 AND granted)")
                    entered = cur.fetchone()[0]
                if entered:
                    break
                time.sleep(0.01)
        finally:
            probe.close()
        assert entered, "terminal insert trigger did not acquire synchronization lock"
        recovery_future = pool.submit(recover)
        terminal_result = terminal_future.result(timeout=4)
        recovery_result = recovery_future.result(timeout=4)

    admin = _admin()
    try:
        with admin.cursor() as cur:
            cur.execute("DROP TRIGGER test_delay_terminal_insert ON public.production_capability_copier_terminal_receipts")
            cur.execute("DROP FUNCTION public.test_delay_terminal_insert()")
            cur.execute("""SELECT i.execution_state,r.result,r.detail_code,
                              (SELECT count(*) FROM public.production_capability_copier_terminal_receipts t WHERE t.intent_id=i.intent_id)
                         FROM public.production_capability_intents i
                         JOIN public.production_capability_receipts r USING (intent_id)
                        WHERE i.intent_id=%s""", (str(INTENT),))
            state, result, detail, terminal_count = cur.fetchone()
        admin.commit()
    finally:
        admin.close()
    assert state == "completed" and result == "unknown"
    assert detail in ("reconciliation_copier_post_action_dispatch_outcome_unknown",
                      "reconciliation_execution_claim_recovered")
    assert terminal_count in (0, 1)
    assert terminal_result in ("terminal", "refused")
    assert recovery_result in (True, False)
