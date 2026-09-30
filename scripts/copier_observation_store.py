"""Durable binding for validated copier observations (#1617).

The binder remains the authority for validating signed observer evidence. This
adapter makes that validated result restart- and concurrency-safe by recording
its exact digests/replay identity in the protected capability database, then
requiring an exact claimed ``copier_repair`` intent before an executor can use
it. It does not accept topology payloads, XML, or caller-supplied proof text.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import re
from typing import Any, Callable
from uuid import UUID

from copier_coverage_reconcile import CopierStatePlan, DesiredCopierState, ExclusionEvidence, CopierTab
from copier_repair_preconditions import (
    CopierObservationVerifier,
    CopierRepairPrecondition,
    validate_copier_repair_precondition,
)


_RECORD_SQL = """SELECT public.production_capability_record_copier_observation(
%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)"""
_CLAIM_SQL = """SELECT public.production_capability_claim_copier_observation(
%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)"""
_REVALIDATE_SQL = """SELECT public.production_capability_revalidate_copier_execution(%s,%s,%s,%s)"""
_SET_LOCK_TIMEOUT_SQL = "SET LOCAL lock_timeout = '750ms'"
_SET_STATEMENT_TIMEOUT_SQL = "SET LOCAL statement_timeout = '2500ms'"
_SAFE_OWNER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_SAFE_OBSERVATION_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,255}$")


def _aware(value: datetime) -> datetime:
    if type(value) is not datetime or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("observation timestamp must be timezone-aware")
    return value.astimezone(timezone.utc)


def _uuid(value: str) -> UUID:
    try:
        return UUID(value)
    except (AttributeError, TypeError, ValueError) as exc:
        raise ValueError("durable intent identity must be a UUID") from exc


def _strict_bool(value: Any) -> bool:
    if type(value) is not bool:
        raise RuntimeError("copier observation store returned malformed result")
    return value


class DurableCopierObservationStore:
    """Small DB-API adapter over the guarded capability migration functions."""

    def __init__(self, connection_factory: Callable[[], Any]):
        if not callable(connection_factory):
            raise TypeError("connection factory is required")
        self._connection_factory = connection_factory

    @staticmethod
    def _record_args(binding: CopierRepairPrecondition) -> tuple[Any, ...]:
        if type(binding) is not CopierRepairPrecondition:
            raise TypeError("copier repair precondition is required")
        fields = (
            binding.observation_id, _uuid(binding.durable_intent_id), binding.copier_id,
            binding.desired_topology_digest, binding.exclusion_attestation_digest,
            binding.repair_plan_digest, binding.observed_topology_digest,
            binding.observation_source, binding.observer_key_id, binding.observer_id, binding.observer_host,
            binding.observer_session_id, binding.observer_replay_key,
            binding.observer_claim_id, binding.observer_signature,
            binding.xml_sha256,
            _aware(binding.observed_at),
        )
        if any(value is None for value in fields[:15]) or fields[16] is None:
            raise ValueError("incomplete authenticated copier observation")
        return fields

    def record(
        self,
        binding: CopierRepairPrecondition,
        *,
        desired: DesiredCopierState,
        exclusions: ExclusionEvidence,
        plan: CopierStatePlan,
        tabs: tuple[CopierTab, ...] | list[CopierTab],
        observer_verifier: CopierObservationVerifier,
        now: datetime,
    ) -> None:
        """Append one validated observation; reject replay/intent collisions."""
        if not validate_copier_repair_precondition(
            binding, copier_id=binding.copier_id, durable_intent_id=binding.durable_intent_id,
            desired=desired, exclusions=exclusions, plan=plan, tabs=tabs,
            observer_verifier=observer_verifier, now=now,
        ):
            raise ValueError("copier repair precondition failed binder revalidation")
        args = self._record_args(binding)
        connection = self._connection_factory()
        try:
            with connection.cursor() as cursor:
                cursor.execute(_RECORD_SQL, args)
                inserted = _strict_bool(cursor.fetchone()[0])
            if not inserted:
                connection.rollback()
                # The guarded SQL function intentionally returns only a boolean;
                # callers must not treat a false result as an idempotent success.
                # It may be a replay, intent collision, stale evidence, or any
                # other refusal introduced by the database contract.
                raise RuntimeError("copier observation record refused")
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def claim(self, binding: CopierRepairPrecondition, execution_claim_id: UUID, owner_id: str) -> None:
        """Atomically bind the observation to the exact claimed capability intent."""
        args = self._record_args(binding)
        if type(execution_claim_id) is not UUID or not isinstance(owner_id, str) or not owner_id.strip():
            raise ValueError("execution claim and owner are required")
        connection = self._connection_factory()
        try:
            with connection.cursor() as cursor:
                cursor.execute(_CLAIM_SQL, (
                    args[0], args[1], execution_claim_id, args[2], owner_id.strip(), *args[3:],
                ))
                claimed = _strict_bool(cursor.fetchone()[0])
            if not claimed:
                connection.rollback()
                raise RuntimeError("copier observation claim rejected")
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def revalidate(self, durable_intent_id: UUID, execution_claim_id: UUID, owner_id: str,
                   observation_id: str) -> None:
        """Check the exact claim once; this method does not retain DB locks."""
        if type(durable_intent_id) is not UUID or type(execution_claim_id) is not UUID \
                or not isinstance(owner_id, str) or not owner_id.strip() \
                or not isinstance(observation_id, str) or not observation_id.strip():
            raise ValueError("execution claim and owner are required")
        args = (durable_intent_id, execution_claim_id, owner_id.strip(), observation_id.strip())
        connection = self._connection_factory()
        try:
            with connection.cursor() as cursor:
                cursor.execute(_REVALIDATE_SQL, args)
                valid = _strict_bool(cursor.fetchone()[0])
            if not valid:
                connection.rollback()
                raise RuntimeError("copier execution revalidation rejected")
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    @staticmethod
    def _revalidation_args(durable_intent_id: UUID, execution_claim_id: UUID,
                           owner_id: str, observation_id: str) -> tuple[Any, ...]:
        if (type(durable_intent_id) is not UUID or type(execution_claim_id) is not UUID
                or not isinstance(owner_id, str) or not _SAFE_OWNER.fullmatch(owner_id)
                or not isinstance(observation_id, str) or not _SAFE_OBSERVATION_ID.fullmatch(observation_id)):
            raise ValueError("execution claim and observation identity are required")
        return durable_intent_id, execution_claim_id, owner_id, observation_id

    @contextmanager
    def execution_fence(self, durable_intent_id: UUID, execution_claim_id: UUID,
                        owner_id: str, observation_id: str):
        """Hold revalidated production guard-row locks until the caller exits.

        This deliberately exposes no DB connection or executor callback. A
        future, separately reviewed copier adapter must keep its bounded
        synchronous transport dispatch and post-action reconciliation inside
        this context. An unresolved/queued UI operation is not completion and
        must not leave the context normally. COPIER_REPAIR remains unavailable.
        """
        args = self._revalidation_args(durable_intent_id, execution_claim_id, owner_id, observation_id)
        connection = self._connection_factory()
        try:
            if getattr(connection, "autocommit", None) is not False:
                raise RuntimeError("copier execution fence requires a non-autocommit connection")
            with connection.cursor() as cursor:
                cursor.execute(_SET_LOCK_TIMEOUT_SQL)
                cursor.execute(_SET_STATEMENT_TIMEOUT_SQL)
                cursor.execute(_REVALIDATE_SQL, args)
                valid = _strict_bool(cursor.fetchone()[0])
            if not valid:
                raise RuntimeError("copier execution fence refused")
            # The DB-API transaction remains open here. The revalidation SQL
            # holds kill/grant/lease/intent/observation row locks until commit
            # or rollback below; never return the connection to a pool in-body.
            yield
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()
