"""September 22 ZS close rejection: product hours must constrain execution."""
from datetime import datetime, time, timezone
from zoneinfo import ZoneInfo

import pytest

from src.live.session import (
    RTH, get_session_config, grain_can_enter, instrument_market_open,
)

ET = ZoneInfo('America/New_York')


def instant(day='2026-09-22', hour=14, minute=19):
    return datetime.fromisoformat(f'{day}T{hour:02}:{minute:02}:00').replace(tzinfo=ET)


@pytest.mark.parametrize('symbol', ['ZS', 'ZS.v.0', 'ZS NOV26', 'ZC', 'ZW', 'ZO', 'ZM', 'ZL'])
@pytest.mark.parametrize('day', ['2026-09-22', '2026-01-13'])
def test_grain_flattens_before_product_close(symbol, day):
    session = get_session_config(instrument=symbol)
    before = instant(day, 14, 14).astimezone(timezone.utc)
    cutoff = instant(day, 14, 15).astimezone(timezone.utc)
    flatten = instant(day).astimezone(timezone.utc)
    closed = instant(day, 14, 20).astimezone(timezone.utc)
    assert session.can_enter(before)
    assert not session.can_enter(cutoff)
    assert session.is_active(flatten) and session.should_flatten(flatten)
    assert not session.can_enter(flatten)
    assert not session.is_active(closed)
    assert not instrument_market_open(symbol, closed)
    # Incident was a 15:59 ET attempt, long after grains stopped trading.
    assert not session.is_active(instant(day, 15, 59))
    assert not instrument_market_open(symbol, instant(day, 15, 59))


def test_earlier_strategy_close_is_preserved():
    session = get_session_config(session_end=time(11, 30), instrument='ZS')
    assert session.should_flatten(instant(hour=11, minute=29))
    assert not session.is_active(instant())


def test_overnight_morning_break_and_recovery_reopen():
    session = get_session_config(preset='GLOBEX_24', instrument='ZS')
    assert session.can_enter(instant(hour=8, minute=39))
    assert not session.can_enter(instant(hour=8, minute=40))
    assert session.should_flatten(instant(hour=8, minute=44))
    assert not session.is_active(instant(hour=8, minute=45))
    assert not grain_can_enter('ZS', instant(hour=9, minute=29))
    assert grain_can_enter('ZS', instant(hour=9, minute=30))
    assert not instrument_market_open('ZS', instant(hour=19, minute=59))
    assert instrument_market_open('ZS', instant(hour=20, minute=0))
    # A safety exit may run outside this strategy's configured entry window.
    assert not get_session_config(instrument='ZS').is_active(instant(hour=20, minute=0))


@pytest.mark.parametrize(('day', 'hour', 'expected'), [
    ('2026-09-25', 14, True), ('2026-09-25', 20, False),
    ('2026-09-26', 2, False), ('2026-09-26', 20, False),
    ('2026-09-27', 2, False), ('2026-09-27', 19, False),
    ('2026-09-27', 20, True), ('2026-09-28', 2, True),
])
def test_weekly_envelope(day, hour, expected):
    assert instrument_market_open('ZS', instant(day, hour, 0)) is expected


def test_non_grain_and_shared_presets_remain_unchanged():
    grain = get_session_config(preset='RTH', instrument='ZS')
    equity = get_session_config(preset='RTH', instrument='NQ.v.0')
    assert grain is not RTH and equity is not RTH
    assert RTH.instrument is None
    assert equity.can_enter(instant(hour=14, minute=30))
    assert equity.should_flatten(instant(hour=15, minute=59))
    assert instrument_market_open('NQ.v.0', instant(hour=19, minute=0))
    assert not instrument_market_open('NQ.v.0', instant(hour=17, minute=30))
