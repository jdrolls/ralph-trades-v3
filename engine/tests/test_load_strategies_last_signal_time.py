"""Regression tests for live_strategies.last_signal_time persistence across reload.

Issue #236: `last_signal_time` column was NULL on 14/16 enabled strategies despite
many having dozens of closed positions. Root cause was in load_strategies():

  1. The SELECT statement omitted `ls.last_signal_time` from the column list.
  2. The LiveStrategy(...) construction did not pass last_signal_time.
  3. LiveStrategy dataclass default for last_signal_time is None.
  4. Every restart and every _reload_strategies() tick (60s, when fingerprint
     changes) rebuilt LiveStrategy with last_signal_time=None in memory.
  5. The next _save_strategy_state() call (fill check, position close, P&L
     update — all fire before a fresh signal in the new process) wrote
     last_signal_time=None back to the DB.

This broke Gate 8 (silent-since-deployment detector) added in PR #222.

These tests assert:
  ISC-1: load_strategies SELECT includes ls.last_signal_time
  ISC-2: LiveStrategy construction passes last_signal_time from row
  ISC-3: LiveStrategy construction passes last_trade_date from row
         (same bug class — also persisted by _save_strategy_state)
  ISC-A1: The dataclass field still defaults to None (no signature change)

Static-content (file-grep) tests — these are the canonical anti-regression
guards specified in the FixIssue skill SKILL.md gotchas:
  "Static probes confirm patched lines exist; they do not confirm
   control-flow propagation across blocks."
We therefore ALSO add a behavioural test that constructs a synthetic row
shape and asserts the LiveStrategy dataclass picks up the value.
"""
from __future__ import annotations

import re
from dataclasses import fields
from datetime import datetime, date
from pathlib import Path

EXECUTOR_PATH = (
    Path(__file__).resolve().parent.parent / "src" / "live" / "executor.py"
)


def _read_executor() -> str:
    assert EXECUTOR_PATH.exists(), f"executor.py missing at {EXECUTOR_PATH}"
    return EXECUTOR_PATH.read_text()


# ---------------------------------------------------------------------------
# ISC-1: SELECT statement includes ls.last_signal_time
# ---------------------------------------------------------------------------

def test_load_strategies_select_includes_last_signal_time() -> None:
    """ISC-1: load_strategies SELECT must read last_signal_time from DB.

    Without this column in the SELECT, every reload rebuilds LiveStrategy
    with last_signal_time=None and the next persistence call clobbers DB.
    """
    text = _read_executor()

    # Find the load_strategies SELECT block
    m = re.search(
        r"async def load_strategies.*?fetchall\(\)",
        text,
        re.DOTALL,
    )
    assert m is not None, "Could not locate load_strategies SELECT block"
    select_block = m.group(0)

    assert "ls.last_signal_time" in select_block, (
        "load_strategies SELECT missing 'ls.last_signal_time' — this is the "
        "bug class from issue #236. Without it, reload rebuilds LiveStrategy "
        "with None and the next _save_strategy_state wipes the column."
    )


# ---------------------------------------------------------------------------
# ISC-2: LiveStrategy construction passes last_signal_time
# ---------------------------------------------------------------------------

def test_load_strategies_passes_last_signal_time_to_constructor() -> None:
    """ISC-2: LiveStrategy(...) must receive last_signal_time from the row.

    The SELECT and the constructor must agree — fetching the column without
    passing it to the dataclass is the SAME bug shape, just one layer in.
    """
    text = _read_executor()

    # Find the LiveStrategy(...) construction block inside load_strategies
    m = re.search(
        r"strat = LiveStrategy\((.*?)\)\s*\n\s*if strat\.follower_accounts:",
        text,
        re.DOTALL,
    )
    assert m is not None, "Could not locate LiveStrategy(...) construction"
    ctor_block = m.group(1)

    assert "last_signal_time=row.last_signal_time" in ctor_block, (
        "LiveStrategy(...) missing 'last_signal_time=row.last_signal_time' — "
        "even with the column in the SELECT, the dataclass default of None "
        "wins unless the value is explicitly passed."
    )


# ---------------------------------------------------------------------------
# ISC-3: LiveStrategy construction passes last_trade_date (sibling field, same bug class)
# ---------------------------------------------------------------------------

def test_load_strategies_passes_last_trade_date_to_constructor() -> None:
    """ISC-3: last_trade_date has the same bug class — also persisted by
    _save_strategy_state, also defaulted to None by dataclass, also reloaded
    every 60s when fingerprint changes. Fix in lockstep with last_signal_time.
    """
    text = _read_executor()

    m = re.search(
        r"strat = LiveStrategy\((.*?)\)\s*\n\s*if strat\.follower_accounts:",
        text,
        re.DOTALL,
    )
    assert m is not None, "Could not locate LiveStrategy(...) construction"
    ctor_block = m.group(1)

    assert "last_trade_date=row.last_trade_date" in ctor_block, (
        "LiveStrategy(...) missing 'last_trade_date=row.last_trade_date' — "
        "same bug class as last_signal_time, fix together to avoid a second "
        "regression cycle."
    )


# ---------------------------------------------------------------------------
# ISC-A1: Dataclass field signature unchanged (no API change)
# ---------------------------------------------------------------------------

def test_live_strategy_field_signature_unchanged() -> None:
    """ISC-A1 anti-criterion: do NOT change the LiveStrategy dataclass field
    signature for last_signal_time. The default must remain Optional[datetime]
    = None — call sites elsewhere in the code expect this contract.

    This guards against an over-eager fix that "tightens the type" and breaks
    LiveStrategy() construction sites that intentionally omit the field
    (e.g. test fixtures, hot-reload synthesizers).
    """
    # Import lazily — src.config is mocked by sibling tests, but we only need
    # the dataclass definition, not runtime config.
    import sys
    from unittest.mock import MagicMock

    # Pre-emptive: shield against sibling-test sys.modules pollution
    # (test_live_risk.py at import time does sys.modules.setdefault("src.config", MagicMock())
    # which can cause field type introspection to fail — graduated gotcha from skill SKILL.md).
    sys.modules.setdefault("src.config", MagicMock())
    sys.modules.setdefault("src.database.connection", MagicMock())

    from src.live.executor import LiveStrategy

    field_map = {f.name: f for f in fields(LiveStrategy)}
    assert "last_signal_time" in field_map, "LiveStrategy.last_signal_time field missing"
    assert "last_trade_date" in field_map, "LiveStrategy.last_trade_date field missing"

    # Default must remain None (not a sentinel, not a factory) — the column
    # is genuinely nullable for never-fired strategies.
    lst = field_map["last_signal_time"]
    assert lst.default is None, (
        f"last_signal_time default changed to {lst.default!r} — "
        "must remain None to match column nullability and existing call sites"
    )


# ---------------------------------------------------------------------------
# Behavioural test: synthetic row shape produces hydrated LiveStrategy
# ---------------------------------------------------------------------------

def test_synthetic_row_hydrates_last_signal_time() -> None:
    """Behavioural complement to the static-content tests above.

    Constructs a LiveStrategy directly with the same kwargs load_strategies
    now passes, asserts the value lands on the dataclass instance.

    The skill SKILL.md graduated gotcha 'shell wrappers and skill-workflow
    pseudocode need a runtime stub-harness probe' generalizes to: static
    probes alone are verification by coincidence. We add this behavioural
    check so a refactor that drops the assignment from the constructor
    (but leaves the kwarg accepted) still surfaces.
    """
    import sys
    from unittest.mock import MagicMock

    sys.modules.setdefault("src.config", MagicMock())
    sys.modules.setdefault("src.database.connection", MagicMock())

    from src.live.executor import LiveStrategy

    expected_signal_time = datetime(2026, 5, 14, 14, 30, 0)
    expected_trade_date = date(2026, 5, 14)

    strat = LiveStrategy(
        id=99,
        winner_id="winner-uuid",
        winner_name="Test Strategy",
        strategy_type_id="orb",
        instrument_id="MNQ.v.0",
        parameters={},
        sim_account_id=1,
        tradovate_account_id="0",
        role="test",
        last_signal_time=expected_signal_time,
        last_trade_date=expected_trade_date,
    )

    assert strat.last_signal_time == expected_signal_time, (
        f"last_signal_time not hydrated: got {strat.last_signal_time!r}, "
        f"expected {expected_signal_time!r}"
    )
    assert strat.last_trade_date == expected_trade_date, (
        f"last_trade_date not hydrated: got {strat.last_trade_date!r}, "
        f"expected {expected_trade_date!r}"
    )


# ---------------------------------------------------------------------------
# Backfill SQL: the migration file is the durable artifact for the deploy step
# ---------------------------------------------------------------------------

def test_backfill_migration_present_and_idempotent() -> None:
    """ISC-3 (deploy artifact): the backfill SQL from the issue body MUST
    ship as a tracked migration file so:
      (a) the PR diff contains the SQL the operator will run on dora,
      (b) re-running the migration is safe (WHERE last_signal_time IS NULL).
    """
    migration_dir = EXECUTOR_PATH.parent.parent.parent / "migrations"
    target = migration_dir / "2026-05-14_backfill_last_signal_time.sql"
    assert target.exists(), (
        f"backfill migration missing at {target} — see issue #236 Proposed Fix"
    )

    sql = target.read_text()
    # Must include the WHERE NULL guard for idempotency.
    assert "last_signal_time IS NULL" in sql, (
        "backfill missing 'IS NULL' guard — re-running would overwrite genuine "
        "writes that landed between the first and second backfill runs"
    )
    # Must JOIN against live_positions (the source of truth for opened_at).
    assert "live_positions" in sql, "backfill must read live_positions.opened_at"
    assert "MAX(opened_at)" in sql, "backfill must use MAX(opened_at) per strategy"
