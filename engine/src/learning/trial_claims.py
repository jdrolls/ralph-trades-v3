"""PostgreSQL-backed discovery trial reservations."""

from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Optional
from uuid import UUID

from sqlalchemy import delete, select, update
from sqlalchemy.dialects.postgresql import insert

from src.database.connection import get_db
from src.database.models import TrialClaim


class ClaimOutcome(str, Enum):
    WON = "won"
    BUSY = "busy"
    COMPLETED = "completed"
    RECLAIMED = "reclaimed"


class TrialClaimManager:
    """Claim ownership before expensive work; completed claims are immutable evidence.

    An expired claim is not proof that no result was written. Callers must re-check
    ``runs`` before treating BUSY/RECLAIMED as permission to execute or reclaim.
    """

    def __init__(self, mode: str):
        self.mode = mode

    def claim(self, trial_identity: str, strategy_type_id: str, instrument_id: str,
              regime_id: Optional[int], worker_id: str, lease_seconds: int) -> ClaimOutcome:
        now = datetime.now(timezone.utc)
        expires = now + timedelta(seconds=lease_seconds)
        with get_db() as db:
            key = (TrialClaim.trial_identity == trial_identity,
                   TrialClaim.mode == self.mode,
                   TrialClaim.regime_id.is_not_distinct_from(regime_id))
            row = db.execute(select(TrialClaim).where(*key)).scalar_one_or_none()
            if row and row.run_id is not None:
                return ClaimOutcome.COMPLETED
            if row is None:
                result = db.execute(insert(TrialClaim).values(
                    trial_identity=trial_identity, strategy_type_id=strategy_type_id,
                    instrument_id=instrument_id, regime_id=regime_id, mode=self.mode,
                    worker_id=worker_id, claimed_at=now, lease_expires_at=expires,
                ).on_conflict_do_nothing(
                    index_elements=[TrialClaim.trial_identity, TrialClaim.regime_id, TrialClaim.mode]
                ))
                if result.rowcount == 1:
                    db.commit()
                    return ClaimOutcome.WON
                db.rollback()
                row = db.execute(select(TrialClaim).where(*key)).scalar_one_or_none()
            if row is None:
                return ClaimOutcome.BUSY
            if row.run_id is not None:
                return ClaimOutcome.COMPLETED
            if row.lease_expires_at > now and row.worker_id != worker_id:
                return ClaimOutcome.BUSY
            result = db.execute(update(TrialClaim).where(
                TrialClaim.id == row.id, TrialClaim.run_id.is_(None),
                TrialClaim.lease_expires_at <= now,
            ).values(worker_id=worker_id, claimed_at=now, lease_expires_at=expires))
            if result.rowcount == 1:
                db.commit()
                return ClaimOutcome.RECLAIMED
            db.rollback()
            row = db.execute(select(TrialClaim).where(*key)).scalar_one_or_none()
            return ClaimOutcome.COMPLETED if row and row.run_id is not None else ClaimOutcome.BUSY

    def complete(self, trial_identity: str, regime_id: Optional[int], mode: str,
                 worker_id: str, run_id: UUID) -> bool:
        with get_db() as db:
            result = db.execute(update(TrialClaim).where(
                TrialClaim.trial_identity == trial_identity,
                TrialClaim.mode == mode,
                TrialClaim.regime_id.is_not_distinct_from(regime_id),
                TrialClaim.worker_id == worker_id, TrialClaim.run_id.is_(None),
            ).values(run_id=run_id, completed_at=datetime.now(timezone.utc)))
            db.commit()
            return result.rowcount == 1

    def release(self, trial_identity: str, regime_id: Optional[int], mode: str,
                worker_id: str) -> bool:
        with get_db() as db:
            result = db.execute(delete(TrialClaim).where(
                TrialClaim.trial_identity == trial_identity, TrialClaim.mode == mode,
                TrialClaim.regime_id.is_not_distinct_from(regime_id),
                TrialClaim.worker_id == worker_id, TrialClaim.run_id.is_(None),
            ))
            db.commit()
            return result.rowcount == 1
