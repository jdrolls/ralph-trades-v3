"""Hermetic containment receipt writer coverage; no database or broker I/O."""
from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

from src.live._containment_audit import ContainmentAudit

T0 = datetime(2026, 9, 23, 20, 13, tzinfo=timezone.utc)


def _row(audit: ContainmentAudit, sequence: int = 1) -> dict:
    return audit._freeze_row(
        sequence, "copy_episode_observed", "observed", strategy_id=7,
        source_account="source", follower_account="follower", canonical_contract="NQ SEP26",
        before={"state": "open", "source_position": 1},
        after={"state": "open", "follower_position": 0},
        policy_snapshot={"halt_enabled": True, "follower_accounts": ["follower"]},
        observed_at=T0,
    )


@pytest.mark.asyncio
async def test_record_freezes_allowlisted_privacy_safe_snapshots_before_enqueue():
    audit = ContainmentAudit()
    captured = []
    released = asyncio.Event()

    async def capture(row):
        captured.append(row)
        await released.wait()

    audit._insert = capture  # type: ignore[method-assign]
    before = {"state": "open", "token": "never-store"}
    policy = {
        "halt_enabled": True,
        "follower_accounts": ["b", "a"],
        "bindings": [{"source_account": "source", "follower_account": "a", "enabled": True}],
        "broker": {"password": "never-store"},
    }
    assert audit.record("copy_episode_observed", "observed", before=before, policy_snapshot=policy) == 1
    await asyncio.sleep(0)
    before["state"] = "mutated"
    policy["follower_accounts"].append("mutated")
    assert captured[0]["before_state"] == {"state": "open"}
    assert captured[0]["policy_snapshot"] == {
        "bindings": [{"enabled": True, "follower_account": "a", "source_account": "source"}],
        "follower_accounts": ["a", "b"],
        "halt_enabled": True,
    }
    assert "password" not in repr(captured[0])
    released.set()
    await asyncio.sleep(0)


def test_no_running_loop_allocates_gap_and_exposes_external_health():
    audit = ContainmentAudit()
    assert audit.record("copy_episode_observed", "observed") == 1
    health = audit.health()
    assert health["next_sequence"] == 1
    assert health["pending"] == 0
    assert health["losses"] == {"no_loop": 1}


@pytest.mark.asyncio
async def test_queue_saturation_drops_without_unbounded_tasks():
    audit = ContainmentAudit(max_pending=1)
    blocker = asyncio.Event()

    async def wait_forever(_row):
        await blocker.wait()

    audit._insert = wait_forever  # type: ignore[method-assign]
    assert audit.record("copy_episode_observed", "observed") == 1
    await asyncio.sleep(0)
    assert audit.record("copy_episode_observed", "observed") == 2
    assert audit.health()["losses"] == {"queue_full": 1}
    assert audit.health()["pending"] == 1
    blocker.set()
    await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_malformed_payload_is_lost_not_raised_and_rate_logs_are_bounded(caplog):
    ticks = iter((0.0, 1.0))
    audit = ContainmentAudit(monotonic_clock=lambda: next(ticks))
    with caplog.at_level("WARNING"):
        assert audit.record("copy_episode_observed", "observed", before=["raw-broker-payload"]) == 1
        assert audit.record("copy_episode_observed", "observed", policy_snapshot={"halt_enabled": "yes"}) == 2
    assert audit.health()["losses"] == {"malformed": 2}
    assert caplog.text.count("containment_audit_loss") == 1


@pytest.mark.asyncio
async def test_actual_writer_preserves_allowlisted_unknown_route_marker():
    audit = ContainmentAudit()
    writes = []

    class Result:
        def scalar_one_or_none(self):
            return "inserted"

    class DB:
        async def execute(self, _statement, params):
            writes.append(dict(params))
            return Result()

    @asynccontextmanager
    async def database():
        yield DB()

    with patch("src.database.connection.get_async_db", database):
        audit.record(
            "legacy_copy_leg_halt", "divergence_resolved",
            before={"halted": True, "route": "unknown"},
            after={"halted": False, "route": "unknown"},
        )
        await asyncio.sleep(0)

    assert audit.health()["losses"] == {}
    assert json.loads(writes[0]["before_state"]) == {"halted": True, "route": "unknown"}
    assert json.loads(writes[0]["after_state"]) == {"halted": False, "route": "unknown"}


@pytest.mark.asyncio
async def test_later_completion_does_not_hide_prior_sequence_gap_loss():
    audit = ContainmentAudit()

    class Result:
        def scalar_one_or_none(self):
            return "inserted"

    class DB:
        async def execute(self, *_args, **_kwargs):
            return Result()

    @asynccontextmanager
    async def database():
        yield DB()

    with patch("src.database.connection.get_async_db", database):
        assert audit.record("copy_episode_observed", "observed", before=["malformed"]) == 1
        assert audit.record("copy_episode_observed", "observed") == 2
        for _ in range(10):
            if not audit.health()["pending"]:
                break
            await asyncio.sleep(0)
        else:
            raise AssertionError("containment audit writer did not drain")

    assert audit.health() == {
        "epoch": audit.epoch,
        "next_sequence": 2,
        "last_completed_sequence": 2,
        "pending": 0,
        "losses": {"malformed": 1},
    }


def test_maximum_binding_snapshot_rejected_when_joint_byte_bound_is_exceeded():
    audit = ContainmentAudit()
    bindings = [{"binding_id": f"{index:03d}-" + "a" * 252} for index in range(64)]

    assert audit.record(
        "copy_episode_observed", "observed",
        policy_snapshot={"bindings": bindings},
    ) == 1
    assert audit.health()["losses"] == {"malformed": 1}
    assert audit.health()["pending"] == 0


@pytest.mark.asyncio
async def test_insert_failure_missing_schema_stays_in_health_not_caller():
    audit = ContainmentAudit()

    class DB:
        async def execute(self, *_args, **_kwargs):
            raise RuntimeError("relation containment_events does not exist")

    @asynccontextmanager
    async def database():
        yield DB()

    with patch("src.database.connection.get_async_db", database):
        audit.record("copy_episode_observed", "observed")
        await asyncio.sleep(0.01)
    assert audit.health()["losses"] == {"insert_failed": 1}
    assert audit.health()["pending"] == 0


@pytest.mark.asyncio
async def test_timeout_including_db_write_is_bounded_and_visible():
    audit = ContainmentAudit(write_timeout_seconds=0.01)
    never = asyncio.Event()

    class DB:
        async def execute(self, *_args, **_kwargs):
            await never.wait()

    @asynccontextmanager
    async def database():
        yield DB()

    with patch("src.database.connection.get_async_db", database):
        audit.record("copy_episode_observed", "observed")
        await asyncio.sleep(0.05)
    assert audit.health()["losses"] == {"timeout": 1}
    assert audit.health()["pending"] == 0


@pytest.mark.asyncio
async def test_cancelled_writer_re_raises_but_records_the_loss():
    audit = ContainmentAudit()
    never = asyncio.Event()

    class DB:
        async def execute(self, *_args, **_kwargs):
            await never.wait()

    @asynccontextmanager
    async def database():
        yield DB()

    with patch("src.database.connection.get_async_db", database):
        task = asyncio.create_task(audit._insert(_row(audit)))
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert audit.health()["losses"] == {"cancelled": 1}


@pytest.mark.asyncio
@pytest.mark.parametrize("existing_matches", [True, False])
async def test_duplicate_epoch_sequence_is_idempotent_only_when_hash_matches(existing_matches):
    audit = ContainmentAudit()
    row = _row(audit)

    class Result:
        def __init__(self, value):
            self.value = value
        def scalar_one_or_none(self):
            return self.value

    class DB:
        def __init__(self):
            self.calls = 0
        async def execute(self, *_args, **_kwargs):
            self.calls += 1
            return Result(None if self.calls == 1 else row["receipt_hash"] if existing_matches else "f" * 64)

    @asynccontextmanager
    async def database():
        yield DB()

    with patch("src.database.connection.get_async_db", database):
        await audit._insert(row)
    if existing_matches:
        assert audit.health()["last_completed_sequence"] == 1
        assert audit.health()["losses"] == {}
    else:
        assert audit.health()["last_completed_sequence"] == 0
        assert audit.health()["losses"] == {"integrity_conflict": 1}


def test_epoch_and_sequence_are_immutable_per_writer_and_unique_between_writers():
    first, second = ContainmentAudit(), ContainmentAudit()
    assert first.epoch != second.epoch
    assert first.record("copy_episode_observed", "observed") == 1
    assert first.record("copy_episode_observed", "observed") == 2
    assert first.health()["next_sequence"] == 2


def test_containment_migration_is_forward_only_append_only_and_runtime_insert_select_only():
    migration = (Path(__file__).resolve().parents[2] / "scripts" / "migrate_2026-09-23_2013_containment_events.sql").read_text()
    assert "CREATE TABLE IF NOT EXISTS public.containment_events" in migration
    assert "process_epoch UUID NOT NULL" in migration
    assert "UNIQUE (process_epoch, sequence)" in migration
    assert "received_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP" in migration
    assert "BEFORE UPDATE OR DELETE" in migration
    assert "BEFORE TRUNCATE" in migration
    assert "GRANT SELECT, INSERT ON TABLE public.containment_events TO ralph" in migration
    assert "REVOKE UPDATE, DELETE, TRUNCATE ON TABLE public.containment_events FROM ralph" in migration
    assert "contain_2000_copy_route.sql" in migration
