"""Regression test for issue #922.

``HOLIDAY_EARLY_CLOSES`` listed the WEDNESDAY BEFORE Thanksgiving as the
~13:00-ET early close (2025-11-26, 2026-11-25). The actual US-futures half-day
is the FRIDAY AFTER Thanksgiving (2025-11-28, 2026-11-27); the Wednesday trades
a full session. The table is duplicated in two money-path modules —
``engine/src/data/loader.py`` (the canonical copy, imported by
``scripts/settle_confirm.py``) and ``engine/src/backtest/vectorized.py`` — so
both must carry the corrected dates AND stay byte-identical (drift guard).

Pollution-immune: several sibling engine tests stub ``sys.modules["pandas"]`` /
``["numpy"]`` with MagicMocks at import time. Drop any such stub (numpy before
pandas, since pandas reads numpy at import) before importing the modules under
test.
"""

from __future__ import annotations

import sys


def _drop_if_mocked(mod: str) -> None:
    cur = sys.modules.get(mod)
    if cur is not None and type(cur).__name__ == "MagicMock":
        for key in [k for k in list(sys.modules) if k == mod or k.startswith(mod + ".")]:
            sys.modules.pop(key, None)


for _m in ("numpy", "pandas"):  # numpy first — pandas imports it
    _drop_if_mocked(_m)

import pandas as pd  # noqa: E402
import pytest  # noqa: E402

from src.data.loader import (  # noqa: E402
    EASTERN_TZ,
    HOLIDAY_EARLY_CLOSES as LOADER_TABLE,
    compute_session_close_flags,
)
from src.backtest.vectorized import HOLIDAY_EARLY_CLOSES as VEC_TABLE  # noqa: E402

# Wednesday BEFORE Thanksgiving (WRONG — a full session) and Friday AFTER (the real half-day).
WED_BEFORE = ("2025-11-26", "2026-11-25")
FRI_AFTER = ("2025-11-28", "2026-11-27")


@pytest.mark.parametrize("table", [LOADER_TABLE, VEC_TABLE], ids=["loader", "vectorized"])
def test_thanksgiving_uses_friday_after_not_wed_before(table):
    for wed in WED_BEFORE:
        assert wed not in table, f"{wed} (Wed before Thanksgiving) must NOT be an early close"
    for fri in FRI_AFTER:
        assert table.get(fri) == (13, 0), (
            f"{fri} (Fri after Thanksgiving) must be a 13:00 ET half-day"
        )


def test_two_tables_stay_in_sync():
    """loader.py and vectorized.py duplicate the same table — they must be identical."""
    assert dict(LOADER_TABLE) == dict(VEC_TABLE)


def test_session_close_flags_thanksgiving_2025():
    """Behavioural: Fri 2025-11-28 flags session-close from 13:00 ET; Wed 2025-11-26 is a full session."""
    idx_et = pd.date_range("2025-11-26 09:00", "2025-11-28 15:00", freq="1min", tz=EASTERN_TZ)
    df = pd.DataFrame({"Close": 1.0}, index=idx_et.tz_convert("UTC"))
    flags = pd.Series(compute_session_close_flags(df), index=idx_et)

    # Friday after Thanksgiving = early half-day: 13:00 ET is session-close, 12:59 is not.
    assert bool(flags.loc["2025-11-28 13:00"]) is True
    assert bool(flags.loc["2025-11-28 12:59"]) is False
    # Wednesday before Thanksgiving = FULL session: 13:00/14:00 ET are mid-session.
    assert bool(flags.loc["2025-11-26 13:00"]) is False
    assert bool(flags.loc["2025-11-26 14:00"]) is False
    # Sanity: the full-session close (16:59 ET) still flags on the Wednesday.
    assert bool(flags.loc["2025-11-26 16:59"]) is True


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
