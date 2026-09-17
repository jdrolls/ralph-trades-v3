"""Executor coverage for issue #1943 assignment entry authorization."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from pathlib import Path

from src.live.executor import LiveStrategy, StrategyExecutor


class _DbContext:
    def __init__(self, db):
        self.db = db

    def __enter__(self):
        return self.db

    def __exit__(self, *_args):
        return False


def _executor() -> StrategyExecutor:
    executor = StrategyExecutor.__new__(StrategyExecutor)
    executor.strategies = []
    return executor


def _strategy(*, strategy_id=17, authorization_revision=3) -> LiveStrategy:
    return LiveStrategy(
        id=strategy_id,
        winner_id="winner",
        winner_name="Winner",
        strategy_type_id="trend",
        instrument_id="NQ.v.0",
        parameters={"sl_ticks": 8},
        sim_account_id=4,
        tradovate_account_id="SIM4",
        role="live",
        broker_account_name="SimCT-4",
        authorization_revision=authorization_revision,
    )


def test_entry_eligibility_fails_closed_on_false_or_missing_row():
    db = MagicMock()
    db.execute.return_value.fetchone.side_effect = [
        SimpleNamespace(eligible=False, eligibility={"eligible": False}, authorization_revision=3),
        None,
    ]
    executor = _executor()

    with patch("src.live.executor.get_db", return_value=_DbContext(db)):
        assert executor._entry_eligibility_snapshot(17) == (False, 3)
        assert executor._entry_eligibility_snapshot(17) == (False, None)


def test_entry_eligibility_fails_closed_on_database_error():
    db = MagicMock()
    db.execute.side_effect = RuntimeError("database unavailable")

    with patch("src.live.executor.get_db", return_value=_DbContext(db)):
        assert _executor()._entry_eligibility_snapshot(17) == (False, None)


def test_entry_eligibility_returns_revision_from_shared_function():
    db = MagicMock()
    db.execute.return_value.fetchone.return_value = SimpleNamespace(
        eligible=True, eligibility={"eligible": True}, authorization_revision=9
    )

    with patch("src.live.executor.get_db", return_value=_DbContext(db)):
        assert _executor()._entry_eligibility_snapshot(17) == (True, 9)

    query = str(db.execute.call_args.args[0])
    assert "live_strategy_entry_eligibility" in query
    assert "authorization_revision" in query
    assert "is_enabled = TRUE" in query


def test_entry_eligibility_blocks_stale_loaded_configuration():
    db = MagicMock()
    db.execute.return_value.fetchone.return_value = SimpleNamespace(
        eligible=True,
        eligibility={"eligible": True},
        configuration_fingerprint="sha256:new",
        authorization_revision=0,
    )
    with patch("src.live.executor.get_db", return_value=_DbContext(db)):
        assert _executor()._entry_eligibility_snapshot(17, "sha256:loaded") == (False, 0)


def test_authorization_revision_is_part_of_reload_fingerprint():
    low = _strategy(authorization_revision=1)
    high = _strategy(authorization_revision=2)

    assert StrategyExecutor._strategy_field_fingerprint(low) != StrategyExecutor._strategy_field_fingerprint(high)


def test_shared_entry_gate_only_applies_to_real_live_assignments():
    executor = _executor()
    assert executor._entry_authorization_required(_strategy()) is True
    bench = _strategy()
    bench.role = "bench"
    assert executor._entry_authorization_required(bench) is False


def test_runtime_ack_uses_shared_sql_config_fingerprint_when_schema_is_present():
    db = MagicMock()
    db.execute.return_value.scalar.side_effect = [True, True]
    db.execute.return_value.fetchone.return_value = SimpleNamespace(
        eligibility={"authorization_id": 41, "authorization_revision": 7},
        config_fingerprint="sha256:" + "a" * 64,
    )

    executor = _executor()
    strategy = _strategy(authorization_revision=7)
    executor.strategies = [strategy]

    with patch("src.live.executor.get_db", return_value=_DbContext(db)):
        executor._persist_runtime_acknowledgements()

    statements = [str(call.args[0]) for call in db.execute.call_args_list]
    assert any("live_strategy_configuration_fingerprint" in statement for statement in statements)
    ack_call = next(call for call in db.execute.call_args_list if "INSERT INTO live_strategy_runtime_acknowledgements" in str(call.args[0]))
    assert ack_call.args[1]["config_fingerprint"] == "sha256:" + "a" * 64
    assert ack_call.args[1]["authorization_revision"] == 7


def test_executor_load_and_reload_use_one_db_entry_contract():
    source = (Path(__file__).parents[1] / "src/live/executor.py").read_text(encoding="utf-8")
    normalized = " ".join(source.split())
    assert normalized.count("live_strategy_entry_eligible(ls.id)") >= 2
    assert "live_strategy_configuration_fingerprint" in source


def test_operator_activation_ack_reload_interval_is_bounded():
    source = (Path(__file__).parents[1] / "src/live/executor.py").read_text(encoding="utf-8")
    assert "self._reload_interval: float = 5.0" in source
