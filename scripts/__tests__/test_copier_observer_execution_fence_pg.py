"""Real PostgreSQL lock tests for the #1617 execution transaction fence.

Run only from migrate_copier_observation_store.test.sh against its disposable
PostgreSQL container. No production database or copier transport is used.
"""
import os
from contextlib import closing
from pathlib import Path
import sys
import threading
import time
from uuid import UUID

import pytest

psycopg2 = pytest.importorskip("psycopg2")
from psycopg2.extras import register_uuid
register_uuid()
sys_path = str(Path(__file__).resolve().parents[1])
if sys_path not in sys.path:
    sys.path.insert(0, sys_path)
from copier_observation_store import DurableCopierObservationStore


INTENT = UUID("11111111-1111-1111-1111-111111111111")
CLAIM = UUID("55555555-5555-5555-5555-555555555555")
OWNER = "owner-1"
OBSERVATION = "obs-123456789"


def _connections():
    cap_dsn = os.environ.get("COPIER_OBSERVER_PG_DSN")
    admin_dsn = os.environ.get("COPIER_OBSERVER_PG_ADMIN_DSN")
    if not cap_dsn or not admin_dsn:
        pytest.skip("requires disposable capability and admin PostgreSQL DSNs")
    return cap_dsn, admin_dsn


def _store(dsn, application_name=None):
    return DurableCopierObservationStore(
        lambda: psycopg2.connect(
            dsn, options="-c role=ralph_production_capability",
            application_name=application_name,
        )
    )


def _assert_refused(store):
    with pytest.raises(RuntimeError, match="revalidation rejected|fence refused"):
        with store.execution_fence(INTENT, CLAIM, OWNER, OBSERVATION):
            pytest.fail("refused execution fence yielded its transaction")


def _wait_for_blocker(admin_dsn, application_name, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with closing(psycopg2.connect(admin_dsn)) as conn:
            with conn, conn.cursor() as cur:
                cur.execute(
                    "SELECT EXISTS (SELECT 1 FROM pg_stat_activity a "
                    "WHERE a.application_name = %s AND cardinality(pg_blocking_pids(a.pid)) > 0)",
                    (application_name,),
                )
                if cur.fetchone()[0]:
                    return
        time.sleep(0.025)
    raise AssertionError(f"PostgreSQL did not show {application_name} waiting on a row lock")


def _exercise_revocation_axis(store, admin_dsn, label, update_sql, restore_sql):
    entered = threading.Event()
    release = threading.Event()
    fence_errors = []

    def hold_fence():
        try:
            with store.execution_fence(INTENT, CLAIM, OWNER, OBSERVATION):
                entered.set()
                if not release.wait(2.0):
                    raise TimeoutError("test did not release execution fence")
        except BaseException as exc:  # surfaced in the parent thread below
            fence_errors.append(exc)

    fence_thread = threading.Thread(target=hold_fence, daemon=True)
    fence_thread.start()
    assert entered.wait(2.0), f"execution fence did not open for {label} test"

    application_name = "fence-revoke-" + label
    updater_errors = []
    updater_done = threading.Event()

    def revoke():
        try:
            with closing(psycopg2.connect(admin_dsn, application_name=application_name)) as conn:
                with conn, conn.cursor() as cur:
                    cur.execute(update_sql)
            updater_done.set()
        except BaseException as exc:
            updater_errors.append(exc)
            updater_done.set()

    updater_thread = threading.Thread(target=revoke, daemon=True)
    updater_thread.start()
    try:
        _wait_for_blocker(admin_dsn, application_name)
        assert not updater_done.is_set(), f"{label} revocation was not held behind the open fence"
    finally:
        release.set()
    fence_thread.join(2.0)
    updater_thread.join(2.0)
    assert not fence_thread.is_alive(), f"execution fence leaked for {label} test"
    assert not updater_thread.is_alive(), f"{label} updater remained blocked after fence exit"
    assert not fence_errors, f"execution fence failed during {label} test: {fence_errors!r}"
    assert not updater_errors, f"{label} revocation failed: {updater_errors!r}"
    assert updater_done.is_set()
    _assert_refused(store)
    with closing(psycopg2.connect(admin_dsn)) as conn:
        with conn, conn.cursor() as cur:
            cur.execute(restore_sql)


def test_execution_fence_holds_real_guard_rows_against_all_revocation_axes():
    cap_dsn, admin_dsn = _connections()
    store = _store(cap_dsn)
    axes = (
        (
            "kill",
            "UPDATE public.production_capability_kill_switch SET is_active=true WHERE singleton",
            "UPDATE public.production_capability_kill_switch SET is_active=false WHERE singleton",
        ),
        (
            "grant",
            "UPDATE public.production_capability_grants SET grant_state='revoked', revoked_at=clock_timestamp() "
            "WHERE grant_id='22222222-2222-2222-2222-222222222222'",
            "UPDATE public.production_capability_grants SET grant_state='active', revoked_at=NULL "
            "WHERE grant_id='22222222-2222-2222-2222-222222222222'",
        ),
        (
            "lease",
            "UPDATE public.production_capability_leases SET lease_state='expired', released_at=clock_timestamp() "
            "WHERE lease_id='33333333-3333-3333-3333-333333333333'",
            "UPDATE public.production_capability_leases SET lease_state='active', released_at=NULL "
            "WHERE lease_id='33333333-3333-3333-3333-333333333333'",
        ),
        (
            "observer-key",
            "UPDATE public.production_capability_copier_observer_keys SET active=false WHERE key_id='observer-key-1'",
            "UPDATE public.production_capability_copier_observer_keys SET active=true WHERE key_id='observer-key-1'",
        ),
    )
    for label, update_sql, restore_sql in axes:
        _exercise_revocation_axis(store, admin_dsn, label, update_sql, restore_sql)


def _run_behind_observer_key_lock(store, admin_dsn, application_name, release_after):
    yielded = []
    errors = []
    with closing(psycopg2.connect(admin_dsn, application_name=application_name + "-holder")) as key_conn:
        with key_conn.cursor() as cur:
            cur.execute(
                "SELECT key_id FROM public.production_capability_copier_observer_keys "
                "WHERE key_id='observer-key-1' FOR UPDATE"
            )
        def revalidate():
            try:
                with store.execution_fence(INTENT, CLAIM, OWNER, OBSERVATION):
                    yielded.append(True)
            except BaseException as exc:
                errors.append(exc)

        thread = threading.Thread(target=revalidate, daemon=True)
        thread.start()
        _wait_for_blocker(admin_dsn, application_name)
        time.sleep(release_after)
        key_conn.commit()
        thread.join(2.0)
        assert not thread.is_alive(), "revalidation remained blocked after observer-key lock release"
    return yielded, errors


def _assert_time_expiry_refused(store, admin_dsn, application_name, update_sql, restore_sql,
                               release_after=0.48):
    with closing(psycopg2.connect(admin_dsn)) as conn:
        with conn, conn.cursor() as cur:
            cur.execute(update_sql)
    try:
        yielded, errors = _run_behind_observer_key_lock(
            store, admin_dsn, application_name, release_after
        )
        assert not yielded, "execution fence yielded after its time-sensitive guard expired while waiting"
        assert len(errors) == 1 and isinstance(errors[0], RuntimeError), f"unexpected refusal: {errors!r}"
    finally:
        with closing(psycopg2.connect(admin_dsn)) as conn:
            with conn, conn.cursor() as cur:
                cur.execute(restore_sql)


def test_execution_fence_rechecks_expiry_and_risk_after_waiting_for_observer_key():
    cap_dsn, admin_dsn = _connections()
    store = _store(cap_dsn, application_name="fence-delayed-expiry")

    # The initial grant and lease checks happen before the final key lock. Test
    # each expiry independently while the other row remains live. The 480ms
    # key wait stays inside the adapter's 750ms local lock timeout.
    _assert_time_expiry_refused(
        store, admin_dsn, "fence-delayed-expiry",
        "UPDATE public.production_capability_grants SET expires_at=clock_timestamp()+interval '350 milliseconds' "
        "WHERE grant_id='22222222-2222-2222-2222-222222222222'",
        "UPDATE public.production_capability_grants SET expires_at=clock_timestamp()+interval '5 minutes' "
        "WHERE grant_id='22222222-2222-2222-2222-222222222222'",
    )
    _assert_time_expiry_refused(
        store, admin_dsn, "fence-delayed-expiry",
        "UPDATE public.production_capability_leases SET expires_at=clock_timestamp()+interval '350 milliseconds' "
        "WHERE lease_id='33333333-3333-3333-3333-333333333333'",
        "UPDATE public.production_capability_leases SET expires_at=clock_timestamp()+interval '4 minutes' "
        "WHERE lease_id='33333333-3333-3333-3333-333333333333'",
    )

    # Likewise, risk evidence that is current at the pre-key check but ages
    # past its 60-second bound while waiting must not authorize a yield.
    with closing(psycopg2.connect(admin_dsn)) as conn:
        with conn, conn.cursor() as cur:
            cur.execute("SET LOCAL session_replication_role=replica")
            cur.execute(
                "UPDATE public.production_capability_leases SET acquired_at=clock_timestamp()-interval '65 seconds', "
                "expires_at=clock_timestamp()+interval '3 minutes' "
                "WHERE lease_id='33333333-3333-3333-3333-333333333333'; "
                "UPDATE public.production_capability_risk_attestations SET observed_at=clock_timestamp()-interval '59.5 seconds' "
                "WHERE risk_attestation_id='risk-1'"
            )
            cur.execute("SET LOCAL session_replication_role=origin")
    try:
        _assert_time_expiry_refused(
            store, admin_dsn, "fence-delayed-expiry",
            "UPDATE public.production_capability_leases SET expires_at=clock_timestamp()+interval '3 minutes' "
            "WHERE lease_id='33333333-3333-3333-3333-333333333333'",
            "UPDATE public.production_capability_leases SET expires_at=clock_timestamp()+interval '3 minutes' "
            "WHERE lease_id='33333333-3333-3333-3333-333333333333'",
            release_after=0.55,
        )
    finally:
        with closing(psycopg2.connect(admin_dsn)) as conn:
            with conn, conn.cursor() as cur:
                cur.execute("SET LOCAL session_replication_role=replica")
                cur.execute(
                    "UPDATE public.production_capability_leases SET acquired_at=clock_timestamp()-interval '1 second', "
                    "expires_at=clock_timestamp()+interval '4 minutes' "
                    "WHERE lease_id='33333333-3333-3333-3333-333333333333'; "
                    "UPDATE public.production_capability_risk_attestations SET observed_at=clock_timestamp() "
                    "WHERE risk_attestation_id='risk-1'"
                )
                cur.execute("SET LOCAL session_replication_role=origin")


def test_execution_fence_exception_rolls_back_and_releases_observer_key_lock():
    cap_dsn, admin_dsn = _connections()
    store = _store(cap_dsn)
    with pytest.raises(RuntimeError, match="simulated reconciliation failure"):
        with store.execution_fence(INTENT, CLAIM, OWNER, OBSERVATION):
            raise RuntimeError("simulated reconciliation failure")

    # If rollback did not release the real key-row lock, this short-timeout
    # update would fail. The deactivation must then be observed by fresh guard
    # validation, demonstrating both lock cleanup and the new predicate.
    with closing(psycopg2.connect(admin_dsn)) as conn:
        with conn, conn.cursor() as cur:
            cur.execute("SET LOCAL lock_timeout='500ms'")
            cur.execute("UPDATE public.production_capability_copier_observer_keys SET active=false WHERE key_id='observer-key-1'")
    _assert_refused(store)
    with closing(psycopg2.connect(admin_dsn)) as conn:
        with conn, conn.cursor() as cur:
            cur.execute("UPDATE public.production_capability_copier_observer_keys SET active=true WHERE key_id='observer-key-1'")
