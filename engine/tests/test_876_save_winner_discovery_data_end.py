"""#876: Producer-side regression test — save_winner MUST seed discovery_data_end.

Guards the exact #869 regression: if ``RalphEngine.save_winner`` silently stops
issuing the ``discovery_data_end = created_at`` UPDATE, every newly discovered
winner gets a NULL OOS boundary and can *never* edge-validate — it just piles up
in the ``discovered`` backlog behind the fail-safe "NULL discovery_data_end"
defer. PR #875 wired the producer seed AND added a CI test for the *backfill
migration*, but nothing asserted the PRODUCER itself emits the seed. This is
that missing test.

Built via ``RalphEngine.__new__`` + a patched pre-insert gate chain — the
pollution-immune pattern the executor helper tests use (``__new__`` + mock only
what the target reads). Everything the DB block would touch is a MagicMock, so
the test asserts the *recorded* ``db.execute`` calls, never real DB state. Run
polluter-first against the real dora venv (the engine suite carries documented
sibling ``sys.modules`` pollution — a ``test_876_*`` digit-prefixed name sorts
*before* the pandas/numpy-mocking siblings so this module imports src.main with
real deps).
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from src.main import RalphEngine


def _mock_get_db():
    """Context-manager stand-in for ``get_db()``; records every ``db.execute``."""
    db = MagicMock()
    db.execute.return_value = MagicMock(rowcount=1)
    cm = MagicMock()
    cm.__enter__.return_value = db
    cm.__exit__.return_value = False
    return cm, db


class _FakeWinner:
    """Stand-in for the ORM ``Winner`` (``discovery_data_end`` is not a mapped
    column, so the seed is a raw UPDATE keyed on ``winner.id``). Records the id
    passed at construction so the seed UPDATE's ``wid`` param is derivable."""

    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


def _engine() -> RalphEngine:
    eng = RalphEngine.__new__(RalphEngine)
    eng.mode = "eval"
    eng.settings = SimpleNamespace(ralph_dsr_gate_enabled=False)
    # Not a duplicate → save_winner proceeds to the insert/seed block.
    eng.check_duplicate_winner = MagicMock(return_value=False)
    return eng


def _args():
    strategy_type = {"id": "trend_mtf", "symbol": "ES"}
    instrument = {"id": "ES.v.0", "symbol": "ES"}
    # No ``sl_ticks`` → skips check_sl_floor + compute_bar_range_realism_score,
    # both of which open their own DB sessions we don't want to exercise here.
    params = {"contract_size": 1.0}
    result = {
        "net_profit": 1000.0,
        "sharpe_ratio": 1.5,
        "profit_factor": 1.8,
        "trades_per_tradeable_day": 2.0,
        "apex_potential_score": 50.0,
        "base_timeframe": "1m",
        "required_timeframes": ["1m"],
    }
    return strategy_type, instrument, params, result


def _run_save_winner():
    cm, db = _mock_get_db()
    strategy_type, instrument, params, result = _args()
    with patch("src.main.get_db", return_value=cm), patch(
        "src.main.Winner", _FakeWinner
    ), patch("src.main.generate_name", return_value="Hero"), patch(
        "src.main.get_settings",
        return_value=SimpleNamespace(ralph_realism_threshold=1.0),
    ), patch(
        "src.main.dsr_gate_verdict", return_value=None
    ), patch(
        "src.main.deflated_sharpe_ratio",
        return_value=SimpleNamespace(deflated_sharpe=0.5),
    ):
        eng = _engine()
        ok = eng.save_winner(
            "run-1", strategy_type, instrument, params, result, n_trials=100
        )
    return ok, db


def _seed_calls(db):
    """Recorded db.execute calls whose SQL seeds ``discovery_data_end = created_at``."""
    out = []
    for c in db.execute.call_args_list:
        sql = str(c.args[0]) if c.args else ""
        if "discovery_data_end = created_at" in sql:
            out.append(c)
    return out


def test_save_winner_seeds_discovery_data_end():
    """The producer must issue exactly one discovery_data_end = created_at seed."""
    ok, db = _run_save_winner()
    assert ok is True, "save_winner should persist (non-duplicate, gate passes)"

    seeds = _seed_calls(db)
    assert len(seeds) == 1, (
        "save_winner must issue exactly ONE `discovery_data_end = created_at` "
        f"UPDATE (the #869 producer seed); got {len(seeds)}. If this is 0, the "
        "producer regressed to NULL boundaries — the exact #869 stall."
    )


def test_seed_is_null_guarded_and_keyed_to_winner():
    """The seed is idempotent (NULL-guarded) and scoped to the new winner's id."""
    ok, db = _run_save_winner()
    assert ok is True

    call = _seed_calls(db)[0]
    sql = str(call.args[0])
    # NULL-guard makes a later idempotent backfill a no-op on this row.
    assert "discovery_data_end IS NULL" in sql
    # Bound to THIS winner, not a blanket table update.
    assert "id = :wid" in sql
    bind = call.args[1] if len(call.args) > 1 else call.kwargs
    assert "wid" in bind and bind["wid"], "seed must bind the new winner's id"
