"""#1367 — every strategy that reads clock fields must read them in ET.

`session_mom` applied ET-authored session constants to the bar index's **UTC** hours.
The bar index is UTC, the backtester's Apex session-close mask is ET, so the strategy's
entry window landed inside the masked band and its signals were structurally unreachable
(two of three legal `london_start` values were 100%/54% blocked). PR #1369 re-based
`session_mom` to `America/New_York`; a manual sweep found `heartbeat_safety` was the only
other hour-based strategy and it already converted.

This guard codifies that sweep so the next strategy author cannot silently reintroduce the
class: a module that reads `.hour`/`.minute` off a timestamp must also name the ET zone.
"""

import ast
from pathlib import Path

import pytest

ET_TZ = "America/New_York"

STRATEGY_DIR = Path(__file__).resolve().parents[1] / "src" / "strategies"

CLOCK_FIELDS = {"hour", "minute"}


def reads_clock_field(source: str) -> bool:
    """True when the module reads a `.hour` / `.minute` attribute off anything.

    AST-based on purpose: a plain substring scan matches local names like
    `entry_hour` in `heartbeat_safety`, which are not timestamp reads.
    """
    return any(
        isinstance(node, ast.Attribute) and node.attr in CLOCK_FIELDS
        for node in ast.walk(ast.parse(source))
    )


def converts_to_et(source: str) -> bool:
    """True when the module names the ET zone it must interpret those fields in."""
    return ET_TZ in source


def _strategy_modules():
    return sorted(p for p in STRATEGY_DIR.glob("*.py") if p.name != "__init__.py")


@pytest.mark.parametrize("path", _strategy_modules(), ids=lambda p: p.name)
def test_hour_based_strategy_converts_to_et(path):
    source = path.read_text()
    if not reads_clock_field(source):
        pytest.skip(f"{path.name} reads no clock field")

    assert converts_to_et(source), (
        f"#1367: {path.name} reads .hour/.minute but never names {ET_TZ}. "
        "The bar index is UTC and the backtester's session-close mask is ET, so "
        "UTC-interpreted session constants produce structurally unreachable entries."
    )


def test_guard_covers_the_known_hour_based_strategies():
    """The guard is vacuous if it matches nothing — assert it still has targets."""
    matched = [p.name for p in _strategy_modules() if reads_clock_field(p.read_text())]

    assert "session_mom.py" in matched
    assert "heartbeat_safety.py" in matched


# --- mutation cases: prove the guard fails on the pre-#1369 shape ------------------

_BAD_SOURCE = """
import pandas as pd

def generate_signals(df, params):
    hour = df.index.hour
    return (hour >= params["london_start"])
"""

_FIXED_SOURCE = """
import pandas as pd

SESSION_TZ = "America/New_York"

def generate_signals(df, params):
    hour = pd.DatetimeIndex(df.index).tz_localize("UTC").tz_convert(SESSION_TZ).hour
    return (hour >= params["london_start"])
"""

_NO_CLOCK_SOURCE = """
def generate_signals(df, params):
    entry_hour = int(params["entry_hour"])
    return df["Close"] > entry_hour
"""


def test_guard_rejects_utc_hour_strategy():
    assert reads_clock_field(_BAD_SOURCE)
    assert not converts_to_et(_BAD_SOURCE)


def test_guard_accepts_et_converted_strategy():
    assert reads_clock_field(_FIXED_SOURCE)
    assert converts_to_et(_FIXED_SOURCE)


def test_guard_ignores_local_names_that_merely_contain_hour():
    assert not reads_clock_field(_NO_CLOCK_SOURCE)
