"""Trading-day entry-model vocabulary and admission resolution (#1390)."""

from __future__ import annotations

import logging
from typing import Dict, Mapping, Tuple

ENTRY_MODEL_CALENDAR_DAY = "calendar_day"
ENTRY_MODEL_TRADING_DAY = "trading_day"
ENTRY_MODELS = frozenset({ENTRY_MODEL_CALENDAR_DAY, ENTRY_MODEL_TRADING_DAY})

_LOGGER = logging.getLogger(__name__)
_admissions_degrade_warned = False


def entry_model_to_trading_day_entries(model: str) -> bool:
    """Translate persisted model provenance to the backtest mask flag."""
    if model == ENTRY_MODEL_CALENDAR_DAY:
        return False
    if model == ENTRY_MODEL_TRADING_DAY:
        return True
    raise ValueError("unknown entry model: %r" % (model,))


def trading_day_entries_to_entry_model(flag: bool) -> str:
    """Translate the backtest mask flag to persisted model provenance."""
    if not isinstance(flag, bool):
        raise ValueError("trading_day_entries flag must be bool, got %r" % (flag,))
    return ENTRY_MODEL_TRADING_DAY if flag else ENTRY_MODEL_CALENDAR_DAY


def resolve_entry_model(
    instrument: str,
    strategy: str,
    admissions: Mapping[Tuple[str, str], str],
) -> str:
    """Resolve one pair; only an exact admission opts into the new model."""
    return (
        ENTRY_MODEL_TRADING_DAY
        if admissions.get((instrument, strategy)) == "admitted"
        else ENTRY_MODEL_CALENDAR_DAY
    )


def load_admissions(db) -> Dict[Tuple[str, str], str]:
    """Load eligibility verdicts, safely degrading before the migration exists."""
    global _admissions_degrade_warned
    try:
        from sqlalchemy import text

        rows = db.execute(
            text("SELECT instrument, strategy, verdict FROM trading_day_entry_eligibility")
        ).fetchall()
        admissions: Dict[Tuple[str, str], str] = {}
        for row in rows:
            mapping = getattr(row, "_mapping", row)
            admissions[(str(mapping["instrument"]), str(mapping["strategy"]))] = str(
                mapping["verdict"]
            )
        return admissions
    except Exception as exc:  # Missing migration must preserve today's model.
        if not _admissions_degrade_warned:
            _LOGGER.warning(
                "trading_day_entry_eligibility unavailable; using calendar_day for all pairs: %s",
                exc,
            )
            _admissions_degrade_warned = True
        return {}
