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
import json
import re
from typing import Any, Callable
from uuid import UUID

from copier_coverage_reconcile import CopierStatePlan, DesiredCopierState, ExclusionEvidence, CopierTab
from copier_post_action_receipt_v2 import (
    CopierPostActionReceiptV2, CopierPostActionUnknownV2, canonical_post_action_payload,
)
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
_TERMINAL_RECEIPT_SQL = "SELECT public.production_capability_record_copier_terminal_receipt_v2(%s::jsonb,%s,%s,%s)"
_NATIVE_CAPTURE_SQL = "SELECT public.production_capability_record_copier_native_capture_v1(%s::jsonb,%s)"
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


class _CopierTerminalFenceHandle:
    """Narrow same-transaction terminal receipt handle; never exposes its connection."""

    __slots__ = ("__connection", "__intent_id", "__claim_id", "__owner_id",
                 "__observation_id", "__recorded")

    def __init__(self, connection: Any, args: tuple[Any, ...]):
        self.__connection = connection
        self.__intent_id, self.__claim_id, self.__owner_id, self.__observation_id = args
        self.__recorded = False

    @property
    def recorded(self) -> bool:
        return self.__recorded

    def record_complete_receipt(
        self, receipt: CopierPostActionReceiptV2, *,
        expected_action_receipt_sha256: str, expected_action_completed_at: datetime,
    ) -> None:
        """Append a signed complete snapshot on the already-locked transaction.

        The expected executor hash and completion timestamp must come from the
        separately authenticated terminal result. They are compared in Python
        and again inside the SECURITY DEFINER database function.
        """
        from copier_post_action_receipt_v2 import _validate_complete

        if self.__recorded:
            raise RuntimeError("copier terminal receipt already recorded")
        if type(receipt) is not CopierPostActionReceiptV2:
            raise TypeError("complete copier post-action receipt is required")
        _validate_complete(receipt)
        if (receipt.durable_intent_id != self.__intent_id
                or receipt.execution_claim_id != self.__claim_id
                or receipt.pre_action_observation_id != self.__observation_id):
            raise ValueError("copier terminal receipt does not match held claim")
        if (type(expected_action_receipt_sha256) is not str
                or receipt.action_receipt_sha256 != expected_action_receipt_sha256
                or _aware(expected_action_completed_at) != _aware(receipt.action_completed_at)):
            raise ValueError("copier terminal receipt does not match executor result")
        if type(receipt.signature) is not str:
            raise ValueError("signed copier terminal receipt is required")
        payload = canonical_post_action_payload(receipt).decode("utf-8")
        with self.__connection.cursor() as cursor:
            cursor.execute(_TERMINAL_RECEIPT_SQL, (
                payload, receipt.signature, expected_action_receipt_sha256,
                _aware(expected_action_completed_at),
            ))
            accepted = _strict_bool(cursor.fetchone()[0])
        if not accepted:
            raise RuntimeError("copier terminal receipt refused")
        self.__recorded = True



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

    def record_native_capture(self, capture: dict[str, Any]) -> None:
        """Submit only the closed native pre-action envelope to its DB verifier.

        The database function verifies the HMAC using its separately provisioned
        key and binds the capture to locked claim/grant/lease/observation rows.
        This method does not authenticate a signer, establish topology authority,
        create a dispatch permit, or imply that any later action completed.
        """
        from copier_native_capture_v1 import sanitize_native_capture_for_database

        sanitized = sanitize_native_capture_for_database(capture)
        payload = json.dumps(sanitized, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        connection = self._connection_factory()
        try:
            if getattr(connection, "autocommit", False) is True:
                raise ValueError("native capture recording requires a transaction")
            with connection.cursor() as cursor:
                cursor.execute("SET LOCAL lock_timeout = '750ms'")
                cursor.execute("SET LOCAL statement_timeout = '2500ms'")
                cursor.execute(_NATIVE_CAPTURE_SQL, (payload, sanitized["signature"]))
                recorded = _strict_bool(cursor.fetchone()[0])
            if not recorded:
                raise RuntimeError("native copier capture refused")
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

    def record_drained_unknown(self, receipt: CopierPostActionUnknownV2) -> None:
        """Record a signed unresolved outcome only with protected drain evidence.

        This uses a new short transaction. The DB requires a separate append-only
        permit/drain row from a future reviewed executor source; claim age alone
        is not accepted as proof that an external handler has drained.
        """
        from copier_post_action_receipt_v2 import _validate_unknown

        if type(receipt) is not CopierPostActionUnknownV2:
            raise TypeError("unknown copier post-action receipt is required")
        _validate_unknown(receipt)
        if type(receipt.signature) is not str:
            raise ValueError("signed copier terminal receipt is required")
        payload = canonical_post_action_payload(receipt).decode("utf-8")
        connection = self._connection_factory()
        try:
            if getattr(connection, "autocommit", None) is not False:
                raise RuntimeError("copier terminal receipt requires a non-autocommit connection")
            with connection.cursor() as cursor:
                cursor.execute(_SET_LOCK_TIMEOUT_SQL)
                cursor.execute(_SET_STATEMENT_TIMEOUT_SQL)
                cursor.execute(_TERMINAL_RECEIPT_SQL, (
                    payload, receipt.signature, receipt.action_receipt_sha256, None,
                ))
                accepted = _strict_bool(cursor.fetchone()[0])
            if not accepted:
                raise RuntimeError("copier terminal receipt refused")
            connection.commit()
        except BaseException:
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
    def copier_terminal_fence(self, durable_intent_id: UUID, execution_claim_id: UUID,
                              owner_id: str, observation_id: str):
        """Hold the exact copier guard and require a terminal receipt before commit.

        The caller must perform only its separately reviewed bounded dispatch
        and reconciliation inside this context. It receives a fixed receipt
        handle, never a DB connection or arbitrary SQL/executor callback.
        """
        args = self._revalidation_args(durable_intent_id, execution_claim_id, owner_id, observation_id)
        connection = self._connection_factory()
        try:
            if getattr(connection, "autocommit", None) is not False:
                raise RuntimeError("copier terminal fence requires a non-autocommit connection")
            with connection.cursor() as cursor:
                cursor.execute(_SET_LOCK_TIMEOUT_SQL)
                cursor.execute(_SET_STATEMENT_TIMEOUT_SQL)
                cursor.execute(_REVALIDATE_SQL, args)
                valid = _strict_bool(cursor.fetchone()[0])
            if not valid:
                raise RuntimeError("copier terminal fence refused")
            handle = _CopierTerminalFenceHandle(connection, args)
            yield handle
            if not handle.recorded:
                raise RuntimeError("copier terminal fence exited without terminal evidence")
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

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
