from __future__ import annotations

from datetime import datetime, timedelta, timezone
from dataclasses import replace
from pathlib import Path
import sys
import threading
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from copier_observation_store import DurableCopierObservationStore, _REVALIDATE_SQL
from copier_repair_preconditions import sign_observer_receipt, bind_copier_repair_precondition, CopierObservationProvenance
from test_copier_repair_preconditions import desired_and_plan, evidence, tabs, verifier, observation

NOW = datetime(2026, 9, 8, 12, 0, tzinfo=timezone.utc)
MIGRATION = Path(__file__).resolve().parents[1] / 'migrate_2026-09-10_copier_observation_store.sql'


class FakeDB:
    observations = {}
    claims = {}
    intents = {}
    lock = threading.Lock()

    @classmethod
    def reset(cls):
        with cls.lock:
            cls.observations.clear(); cls.claims.clear(); cls.intents.clear()

    def cursor(self):
        return _Cursor(self)
    def commit(self): pass
    def rollback(self): pass
    def close(self): pass


class _Cursor:
    def __init__(self, db): self.db = db; self.row = None
    def __enter__(self): return self
    def __exit__(self, *_): return False
    def execute(self, sql, args):
        with FakeDB.lock:
            if 'record_copier_observation' in sql:
                key = (args[9], args[12])
                if args[0] in FakeDB.observations or key in {(v[9], v[12]) for v in FakeDB.observations.values()} or args[1] in FakeDB.intents:
                    self.row = (False,); return
                FakeDB.observations[args[0]] = args
                self.row = (True,); return
            if 'claim_copier_observation' in sql:
                obs = FakeDB.observations.get(args[0])
                intent = FakeDB.intents.get(args[1])
                valid = bool(obs and intent and obs[1] == args[1] and obs[2] == args[3]
                             and intent == (args[2], args[3], args[4])
                             and tuple(obs[3:]) == (args[5], args[6], args[7], args[8], args[9], args[10],
                                                    args[11], args[12], args[13], args[14], args[15], args[16],
                                                    args[17], args[18]))
                if valid and args[0] not in FakeDB.claims and args[2] not in FakeDB.claims.values():
                    FakeDB.claims[args[0]] = args[2]
                    self.row = (True,); return
                self.row = (False,); return
        raise AssertionError(sql)
    def fetchone(self): return self.row


def _binding():
    desired, plan = desired_and_plan()
    intent = str(uuid4())
    unsigned = observation(intent=intent, replay='replay-' + intent.replace('-', '')[:16])
    signed = replace(unsigned, signature=sign_observer_receipt(
        'sim-topology-a', intent, unsigned, b'observer-secret-1617-0123456789012345'))
    binding = bind_copier_repair_precondition(
        copier_id='sim-topology-a', durable_intent_id=intent, desired=desired,
        exclusions=evidence(), plan=plan, tabs=tabs(), observation=signed,
        observer_verifier=verifier(), evidence_id='evidence-' + intent[:8], now=NOW,
    )
    return desired, plan, binding


@pytest.fixture(autouse=True)
def reset_db():
    FakeDB.reset()


def store(): return DurableCopierObservationStore(FakeDB)


def test_record_replay_is_durable_across_store_instances():
    desired, plan, binding = _binding()
    store().record(binding, desired=desired, exclusions=evidence(), plan=plan, tabs=tabs(), observer_verifier=verifier(), now=NOW)
    with pytest.raises(RuntimeError, match='record refused'):
        store().record(binding, desired=desired, exclusions=evidence(), plan=plan, tabs=tabs(), observer_verifier=verifier(), now=NOW)


def test_claim_is_one_shot_and_binds_exact_intent_after_restart():
    desired, plan, binding = _binding()
    store().record(binding, desired=desired, exclusions=evidence(), plan=plan, tabs=tabs(), observer_verifier=verifier(), now=NOW)
    intent = UUID(binding.durable_intent_id)
    claim = uuid4()
    FakeDB.intents[intent] = (claim, binding.copier_id, 'owner-1')
    store().claim(binding, claim, 'owner-1')
    with pytest.raises(RuntimeError, match='claim rejected'):
        store().claim(binding, claim, 'owner-1')


def test_tampered_binding_is_rejected_before_database_write():
    desired, plan, binding = _binding()
    tampered = replace(binding, repair_plan_digest='f' * 64)
    with pytest.raises(ValueError, match='binder revalidation'):
        store().record(tampered, desired=desired, exclusions=evidence(), plan=plan, tabs=tabs(), observer_verifier=verifier(), now=NOW)
    assert not FakeDB.observations


def test_wrong_claim_scope_and_owner_fail_closed():
    desired, plan, binding = _binding()
    store().record(binding, desired=desired, exclusions=evidence(), plan=plan, tabs=tabs(), observer_verifier=verifier(), now=NOW)
    intent = UUID(binding.durable_intent_id); claim = uuid4()
    FakeDB.intents[intent] = (claim, binding.copier_id, 'owner-1')
    with pytest.raises(RuntimeError, match='claim rejected'):
        store().claim(binding, claim, 'other-owner')


def test_claim_rechecks_immutable_observer_binding_fields():
    desired, plan, binding = _binding()
    store().record(binding, desired=desired, exclusions=evidence(), plan=plan, tabs=tabs(), observer_verifier=verifier(), now=NOW)
    intent = UUID(binding.durable_intent_id); claim = uuid4()
    FakeDB.intents[intent] = (claim, binding.copier_id, 'owner-1')
    tampered = replace(binding, repair_plan_digest='f' * 64)
    with pytest.raises(RuntimeError, match='claim rejected'):
        store().claim(tampered, claim, 'owner-1')


def test_migration_is_append_only_and_claim_is_atomic():
    sql = MIGRATION.read_text()
    assert 'UNIQUE (observer_id, observer_replay_key)' in sql
    assert 'UNIQUE (durable_intent_id)' in sql
    assert 'FOR SHARE' in sql
    assert 'ON CONFLICT DO NOTHING' in sql
    assert "intent.operation IS DISTINCT FROM 'copier_repair'" in sql
    assert "intent.execution_state IS DISTINCT FROM 'claimed'" in sql
    assert "p_observation_source <> 'windows_uia'" in sql
    assert 'c.copier_id IS DISTINCT FROM i.scope->>\'copier_id\'' in sql
    assert 'o.copier_id IS DISTINCT FROM i.scope->>\'copier_id\'' in sql
    assert 'COALESCE(public.production_capability_risk_is_current' in sql
    assert "g.grant_state IS DISTINCT FROM 'active'" in sql
    assert "l.lease_state IS DISTINCT FROM 'active'" in sql
    assert "i.grant_id IS DISTINCT FROM g.grant_id" in sql
    assert "i.lease_id IS DISTINCT FROM l.lease_id" in sql
    assert "i.scope_digest IS DISTINCT FROM g.scope_digest" in sql
    assert "i.source_intent_id IS DISTINCT FROM g.source_intent_id" in sql
    assert 'o.observed_at IS NULL' in sql
    assert 'production_capability_copier_claims_no_mutation' in sql
    assert 'BEFORE TRUNCATE' in sql
    assert 'production_capability_copier_observer_keys' in sql


class FenceDB:
    def __init__(self, *, valid=True, autocommit=False, commit_raises=False):
        self.valid = valid
        self.autocommit = autocommit
        self.commit_raises = commit_raises
        self.guard = threading.Lock()
        self.statements = []
        self.commits = 0
        self.rollbacks = 0
        self.closed = False
        self.lock_held = False

    def cursor(self): return FenceCursor(self)
    def commit(self):
        if self.commit_raises:
            raise RuntimeError("commit unavailable")
        self.commits += 1
        self._release_guard()
    def rollback(self):
        self.rollbacks += 1
        self._release_guard()
    def close(self): self.closed = True
    def _release_guard(self):
        if self.lock_held:
            self.lock_held = False
            self.guard.release()


class FenceCursor:
    def __init__(self, db): self.db = db; self.row = None
    def __enter__(self): return self
    def __exit__(self, *_): return False
    def execute(self, sql, args=None):
        self.db.statements.append((sql, args))
        if "production_capability_revalidate_copier_execution" in sql:
            self.db.guard.acquire()
            self.db.lock_held = True
            self.row = (self.db.valid,)
        elif sql not in ("SET LOCAL lock_timeout = '750ms'", "SET LOCAL statement_timeout = '2500ms'"):
            raise AssertionError("unexpected execution-fence SQL")
    def fetchone(self): return self.row


def fence_store(db):
    return DurableCopierObservationStore(lambda: db)


def fence_args():
    return uuid4(), uuid4(), "owner-1", "observation-1617"


def test_execution_fence_keeps_one_transaction_and_blocks_guarded_revocation_until_exit():
    db = FenceDB()
    intent, claim, owner, observation_id = fence_args()
    revocation_started = threading.Event()
    revocation_finished = threading.Event()

    def revoke_guarded_grant():
        revocation_started.set()
        with db.guard:
            revocation_finished.set()

    with fence_store(db).execution_fence(intent, claim, owner, observation_id):
        assert db.lock_held and not db.closed and db.commits == 0
        thread = threading.Thread(target=revoke_guarded_grant)
        thread.start()
        assert revocation_started.wait(1)
        assert not revocation_finished.wait(.05)
        # The adapter must dispatch and reconcile synchronously in this body;
        # this store test intentionally performs no external action.

    thread.join(1)
    assert revocation_finished.is_set()
    assert db.commits == 1 and db.rollbacks == 0 and db.closed
    assert [statement for statement, _ in db.statements] == [
        "SET LOCAL lock_timeout = '750ms'",
        "SET LOCAL statement_timeout = '2500ms'",
        _REVALIDATE_SQL,
    ]
    assert db.statements[-1][1] == (intent, claim, owner, observation_id)


def test_execution_fence_rolls_back_and_releases_locks_on_dispatch_or_reconciliation_exception():
    db = FenceDB()
    args = fence_args()
    with pytest.raises(RuntimeError, match="reconciliation unavailable"):
        with fence_store(db).execution_fence(*args):
            assert db.lock_held and not db.closed
            raise RuntimeError("reconciliation unavailable")
    assert db.commits == 0 and db.rollbacks == 1 and db.closed and not db.lock_held


def test_execution_fence_refusal_never_yields_and_rolls_back():
    db = FenceDB(valid=False)
    with pytest.raises(RuntimeError, match="copier execution fence refused"):
        with fence_store(db).execution_fence(*fence_args()):
            pytest.fail("refused fence must not yield")
    assert db.commits == 0 and db.rollbacks == 1 and db.closed


def test_execution_fence_rejects_autocommit_before_revalidation():
    db = FenceDB(autocommit=True)
    with pytest.raises(RuntimeError, match="non-autocommit"):
        with fence_store(db).execution_fence(*fence_args()):
            pytest.fail("autocommit connection must not enter fence")
    assert db.statements == []
    assert db.commits == 0 and db.rollbacks == 1 and db.closed


def test_execution_fence_commit_failure_rolls_back_and_closes_connection():
    db = FenceDB(commit_raises=True)
    with pytest.raises(RuntimeError, match="commit unavailable"):
        with fence_store(db).execution_fence(*fence_args()):
            assert db.lock_held and not db.closed
    assert db.commits == 0 and db.rollbacks == 1 and db.closed and not db.lock_held


@pytest.mark.parametrize("index,value", [
    (0, "not-a-uuid"),
    (1, "not-a-uuid"),
    (2, "owner with spaces"),
    (3, "observation\nleak"),
])
def test_execution_fence_rejects_noncanonical_identity_before_connection(index, value):
    args = list(fence_args())
    args[index] = value
    store = DurableCopierObservationStore(lambda: pytest.fail("invalid input opened a DB connection"))
    with pytest.raises(ValueError, match="execution claim and observation identity"):
        with store.execution_fence(*args):
            pytest.fail("invalid input must not enter fence")


def test_revalidation_sql_holds_guard_rows_in_expected_lock_order():
    sql = MIGRATION.read_text()
    body = sql.split("CREATE OR REPLACE FUNCTION public.production_capability_revalidate_copier_execution(", 1)[1]
    body = body.split("END $$;", 1)[0]
    markers = (
        "production_capability_kill_switch WHERE singleton FOR UPDATE",
        "production_capability_grants WHERE grant_id = i.grant_id FOR SHARE",
        "production_capability_leases WHERE lease_id = i.lease_id FOR SHARE",
        "production_capability_intents WHERE intent_id = p_durable_intent_id FOR SHARE",
        "FROM public.production_capability_copier_observation_claims\n   WHERE observation_id = p_observation_id FOR SHARE",
        "FROM public.production_capability_copier_observations\n   WHERE observation_id = p_observation_id FOR SHARE",
    )
    offsets = [body.index(marker) for marker in markers]
    assert offsets == sorted(offsets)
