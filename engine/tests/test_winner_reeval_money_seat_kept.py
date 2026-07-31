"""#1325 — hard degradation must NOT strip a strategy off a live-money account.

On 2026-07-28 winner_reeval hard-degraded the winner behind seat 731 and disabled it.
The executor dropped the seat and Apex eval APEX2573690000058 sat with ZERO enabled
seats afterwards — a paid account burning its evaluation clock while flat.

Operator directive (2026-07-29, issue #1325):

    "No, a hard degradation on a live money account should not auto-remove.
     It should notify me and let me decide."

The load-bearing property is a NEGATIVE one: `demote_live_strategy()` is never called
for a money seat. Asserting only "the winner got marked ineligible" would pass on an
implementation that ALSO disabled the seat — i.e. on the bug. So every test here
checks `db.demote_calls` directly.

Fake DB throughout — no backtest compute, no real database.
"""
import os
import re
import sys
from pathlib import Path

import pytest

_HERE = os.path.dirname(__file__)
_ENGINE = os.path.abspath(os.path.join(_HERE, ".."))
if _ENGINE not in sys.path:
    sys.path.insert(0, _ENGINE)

from src.jobs import winner_reeval as wr  # noqa: E402


class FakeResult:
    def __init__(self, rows=None, one=None):
        self._rows = rows or []
        self._one = one

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._one


class FakeDB:
    """Routes execute() by SQL substring.

    `money_seats` is the set of seat ids whose sim_account maps to a non-terminal
    prop_farm_accounts row — i.e. what `_money_seats_for_winner()` would return.
    """

    def __init__(self, *, seats=(1,), money_seats=(), block_raises=False,
                 already_blocked=False):
        self.seats = list(seats)
        self.money_seats = set(money_seats)
        self.block_raises = block_raises
        self.already_blocked = already_blocked
        self.demote_calls = []
        self.block_calls = []
        self.commits = 0
        self.rollbacks = 0

    def execute(self, stmt, params=None):
        s = str(stmt)
        if "prop_farm_accounts" in s:
            return FakeResult(rows=[(sid,) for sid in sorted(self.money_seats)])
        if "mark_winner_assignment_ineligible(" in s:
            self.block_calls.append(params)
            if self.block_raises:
                raise RuntimeError("simulated eligibility write failure")
            return FakeResult(
                one=(params["wid"], not self.already_blocked, "assignment blocked")
            )
        if "FROM live_strategies" in s and "role = 'live'" in s:
            return FakeResult(rows=[(sid,) for sid in self.seats])
        if "demote_live_strategy(" in s:
            self.demote_calls.append(params)
            return FakeResult(one=(params["id"], True, "demoted to quarantined"))
        return FakeResult()

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1


# --------------------------------------------------------------------------
# The core guarantee
# --------------------------------------------------------------------------

def test_money_seat_is_never_demoted():
    """The seat-731 reproduction: one live seat, on an eval account."""
    db = FakeDB(seats=(731,), money_seats=(731,))
    out = wr._auto_disable_winner(db, "w-731", "hard degradation: net profit at 17%")

    # THE assertion. Not "was it marked ineligible" — "was it left alone".
    assert db.demote_calls == [], (
        "demote_live_strategy() was called on a money seat — this is the #1325 bug"
    )
    assert out["kept"] == [731]
    assert out["disabled"] == []
    assert out["deferred"] == []


def test_money_seat_marks_the_winner_assignment_ineligible():
    db = FakeDB(seats=(731,), money_seats=(731,))
    out = wr._auto_disable_winner(db, "w-731", "hard degradation: net profit at 17%")

    assert len(db.block_calls) == 1
    assert db.block_calls[0]["wid"] == "w-731"
    assert db.block_calls[0]["actor"] == "winner_reeval"
    assert "17%" in db.block_calls[0]["rs"], "the degradation reason must be carried through"
    assert out["assignment_blocked"]["newly_blocked"] is True


def test_repeat_degradation_does_not_re_notify():
    """A hard-degraded winner stays degraded every subsequent night. Re-paging nightly
    would train the operator to ignore the alert, which is how a real one gets missed."""
    db = FakeDB(seats=(731,), money_seats=(731,), already_blocked=True)
    out = wr._auto_disable_winner(db, "w-731", "hard degradation: same as last night")
    assert out["assignment_blocked"]["newly_blocked"] is False
    assert db.demote_calls == []


# --------------------------------------------------------------------------
# The carve-out is exactly a carve-out — sim seats keep the legacy behavior
# --------------------------------------------------------------------------

def test_sim_only_seat_still_disabled():
    """Nothing is being burned on a sim seat, so cleanup still costs nothing.
    Guards against over-correcting #1325 into 'never disable anything, ever'."""
    db = FakeDB(seats=(42,), money_seats=())
    out = wr._auto_disable_winner(db, "w-sim", "hard degradation: test")

    assert [c["id"] for c in db.demote_calls] == [42]
    assert out["disabled"] == [42]
    assert out["kept"] == []
    # No money seat => no reason to bar the winner from new accounts.
    assert out["assignment_blocked"] is None
    assert db.block_calls == []


def test_mixed_seats_split_correctly():
    """Same winner on a funded account AND a sim seat: keep one, disable the other."""
    db = FakeDB(seats=(10, 20, 30), money_seats=(20,))
    out = wr._auto_disable_winner(db, "w-mixed", "hard degradation: test")

    assert out["kept"] == [20]
    assert sorted(out["disabled"]) == [10, 30]
    assert sorted(c["id"] for c in db.demote_calls) == [10, 30]
    assert 20 not in [c["id"] for c in db.demote_calls]
    # ANY money seat bars the winner from new assignment.
    assert out["assignment_blocked"] is not None


# --------------------------------------------------------------------------
# Failure handling
# --------------------------------------------------------------------------

def test_eligibility_write_failure_still_keeps_the_seat():
    """If the eligibility write fails, the seat must STILL not be demoted.

    Fail-safe direction matters: the expensive, hard-to-undo action is removing a
    strategy from a paid account. A failed bookkeeping write must never escalate
    into that.
    """
    db = FakeDB(seats=(731,), money_seats=(731,), block_raises=True)
    out = wr._auto_disable_winner(db, "w-731", "hard degradation: test")

    assert db.demote_calls == [], "a failed eligibility write must not fall back to demoting"
    assert out["kept"] == [731]
    assert out["assignment_blocked"]["error"]
    assert db.rollbacks >= 1


def test_assignment_block_happens_before_any_demote():
    """Ordering guard: bar assignment FIRST, so a later failure on the sim-disable
    path cannot leave a degraded winner still eligible for fresh accounts."""
    order = []
    db = FakeDB(seats=(10,), money_seats=(20,))

    real_execute = db.execute

    def tracking_execute(stmt, params=None):
        s = str(stmt)
        if "mark_winner_assignment_ineligible(" in s:
            order.append("block")
        elif "demote_live_strategy(" in s:
            order.append("demote")
        return real_execute(stmt, params)

    db.execute = tracking_execute
    wr._auto_disable_winner(db, "w-order", "hard degradation: test")

    assert order == ["block", "demote"], f"unexpected order: {order}"


# --------------------------------------------------------------------------
# The status vocabulary the carve-out depends on
# --------------------------------------------------------------------------

TERMINAL_MONEY_ACCOUNT_STATUSES = {"blown", "closed"}
EXPECTED_MONEY_ACCOUNT_STATUSES = {
    "eval", "eval_passed", "pa_pending", "pa_active", "funded", "payout_received",
}


def test_money_account_statuses_are_pinned_to_the_canonical_nonterminal_set():
    """Pin the Python list to money_account_statuses()'s canonical SQL membership."""
    assert set(wr.MONEY_ACCOUNT_STATUSES) == EXPECTED_MONEY_ACCOUNT_STATUSES
    assert "blown" not in wr.MONEY_ACCOUNT_STATUSES
    assert "closed" not in wr.MONEY_ACCOUNT_STATUSES
    assert {"eval_passed", "pa_pending", "pa_active", "payout_received"} <= set(
        wr.MONEY_ACCOUNT_STATUSES
    )


def test_every_prop_farm_account_status_is_classified_as_money_or_terminal():
    """A new CHECK value must be deliberately classified before this test can pass.

    This database-free suite parses the checked-in schema snapshot instead of connecting
    to a database, so it never needs (or risks) a production connection. The file read
    here is the seed for the opt-in ephemeral docker-pg fixture (#1335/#1340).

    NOT THE AUTHORITATIVE GATE — read this before trusting it. `fixtures/schema.sql` is
    hand-refreshed and is NOT covered by the weekly schema drift detector (that timer
    watches `scripts/__tests__/fixtures/dora_schema_snapshot.txt`, which records columns
    and functions but carries no CHECK constraints at all). So if prod's CHECK gains a
    status and this fixture is not refreshed, the assertion below passes VACUOUSLY —
    the set it compares is the stale set, not the real one.

    The authoritative check is verify block 4c in
    `scripts/migrate_2026-07-31_money_seat_demote_guard.sql`, which reads the LIVE
    constraint via pg_get_constraintdef() and hard-fails the migration on any
    unclassified status. This test is fast local feedback that mirrors it; the migration
    is what actually holds the line against the #1325 class recurring.
    """
    schema_path = Path(__file__).parent / "fixtures" / "schema.sql"
    schema = schema_path.read_text(encoding="utf-8")
    match = re.search(
        r"CONSTRAINT prop_farm_accounts_status_check CHECK \(.*?\n\s*\);",
        schema,
        re.DOTALL,
    )
    assert match is not None, "prop_farm_accounts_status_check missing from schema snapshot"
    allowed_statuses = set(re.findall(
        r"'([a-z_]+)'::character varying", match.group(0)
    ))
    assert allowed_statuses, "could not extract prop_farm_accounts status values"
    assert allowed_statuses <= set(wr.MONEY_ACCOUNT_STATUSES) | TERMINAL_MONEY_ACCOUNT_STATUSES


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
