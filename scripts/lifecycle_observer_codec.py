"""Authenticated lifecycle observer payloads for the guarded SQL publisher."""
from __future__ import annotations

import hashlib
import hmac
from datetime import datetime
from typing import Any


def _epoch(value: datetime) -> str:
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise TypeError("observer timestamps must be timezone-aware")
    return str(int(value.timestamp() * 1_000_000))


def _sign(payload: str, key: bytes) -> bytes:
    if not isinstance(key, bytes) or len(key) < 32:
        raise ValueError("observer key must contain at least 32 bytes")
    return hmac.new(key, payload.encode(), hashlib.sha256).digest()


def close_attempt_signature(close_intent_id: str, incident_id: str, owner_id: str,
                            host: str, process_id: int, process_started_at: datetime,
                            evidence_id: str, observed_at: datetime, key: bytes) -> bytes:
    payload = "|".join(("ralph:nt-close-attempt:v1", close_intent_id, incident_id, owner_id,
                        host, str(process_id), _epoch(process_started_at), evidence_id,
                        _epoch(observed_at)))
    return _sign(payload, key)


def observer_proof_signature(close_intent_id: str, terminate_intent_id: str, incident_id: str,
                             owner_id: str, host: str, process_id: int,
                             process_started_at: datetime, evidence_id: str,
                             observed_at: datetime, gates: tuple[bool, bool, bool, bool],
                             key: bytes) -> bytes:
    if len(gates) != 4 or not all(type(v) is bool for v in gates):
        raise ValueError("observer gates must be four booleans")
    payload = "|".join(("ralph:nt-observer-proof:v1", close_intent_id, terminate_intent_id,
                        incident_id, owner_id, host, str(process_id), _epoch(process_started_at),
                        evidence_id, _epoch(observed_at), *(str(v).lower() for v in gates)))
    return _sign(payload, key)


class LifecycleObserverPublisher:
    """DB-API publisher using a dedicated observer connection and key."""
    def __init__(self, connection: Any, observer_id: str, observer_key: bytes):
        if not callable(getattr(connection, "cursor", None)):
            raise TypeError("observer DB connection required")
        if not observer_id or not isinstance(observer_key, bytes) or len(observer_key) < 32:
            raise ValueError("dedicated observer identity and key required")
        self.connection, self.observer_id, self.key = connection, observer_id, observer_key

    def publish_close_attempt(self, **kwargs: Any) -> bool:
        signature = close_attempt_signature(key=self.key, **kwargs)
        return self._call("production_capability_publish_close_attempt", kwargs, signature)

    def publish_observer_proof(self, *, gates: tuple[bool, bool, bool, bool], **kwargs: Any) -> bool:
        signature = observer_proof_signature(key=self.key, gates=gates, **kwargs)
        return self._call("production_capability_publish_observer_proof", kwargs, signature,
                          gates=gates)

    def _call(self, function: str, values: dict[str, Any], signature: bytes, gates: tuple[bool, bool, bool, bool] | None = None) -> bool:
        cursor = self.connection.cursor()
        try:
            if function.endswith("close_attempt"):
                params = (values["close_intent_id"], values["host"], values["process_id"], values["process_started_at"], values["evidence_id"], values["observed_at"], self.observer_id, signature)
            else:
                params = (values["close_intent_id"], values["terminate_intent_id"], values["host"], values["process_id"], values["process_started_at"], values["evidence_id"], values["observed_at"], *gates, self.observer_id, signature)
            cursor.execute(f"SELECT public.{function}({','.join(['%s'] * len(params))})", params)
            result = cursor.fetchone()[0]
            self.connection.commit()
            return type(result) is bool and result
        except Exception:
            self.connection.rollback()
            raise
        finally:
            cursor.close()
