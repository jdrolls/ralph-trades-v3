"""Unit-level proof that the executor's demonstration path is canary-only.

The executor imports broker/feed integrations at module load. This harness runs
the synthetic object proof in an isolated interpreter with those integrations
stubbed, so collection never needs IBKR and cannot pollute sibling tests'
``sys.modules`` state.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path


ENGINE_ROOT = Path(__file__).resolve().parents[1]
EXECUTOR_PATH = ENGINE_ROOT / "src" / "live" / "executor.py"


def test_canary_selfcheck_plumbing_isolated_from_broker_event_loop() -> None:
    script = r'''
import inspect
import io
import logging
import sys
from unittest.mock import MagicMock

for module_name in (
    "src.database.connection",
    "src.database.models",
    "src.tradovate.auth",
    "src.tradovate.client",
    "src.tradovate.contracts",
    "src.tradovate.data",
    "src.tradovate.trading",
    "src.tradovate.ibkr_feed",
    "src.crosstrade.auth",
    "src.crosstrade.client",
    "src.crosstrade.trading",
    "src.config",
):
    sys.modules.setdefault(module_name, MagicMock())
sys.modules["src.config"].MINI_INSTRUMENT_MAP = {}

from src.live.executor import LiveStrategy, StrategyExecutor, emit_canary_selfcheck, emit_canary_evaluation
from src.live.feature_router import FeatureRouter

def strategy(strategy_id, role, executor_revision):
    return LiveStrategy(
        id=strategy_id,
        winner_id=f"winner-{strategy_id}",
        winner_name=f"Canary Plumbing {strategy_id}",
        strategy_type_id="orb",
        instrument_id="MES.v.0",
        parameters={},
        sim_account_id=strategy_id,
        tradovate_account_id="0",
        role=role,
        executor_revision=executor_revision,
    )

router = FeatureRouter({"canary_selfcheck": "canary"})
real_seat = strategy(109701, "live", "stable")
canary_seat = strategy(109702, "bench", "canary")

stream = io.StringIO()
handler = logging.StreamHandler(stream)
logger = logging.getLogger("src.live.executor")
logger.setLevel(logging.INFO)
logger.addHandler(handler)
try:
    assert emit_canary_selfcheck(router, real_seat) is False
    assert emit_canary_selfcheck(router, canary_seat) is True
finally:
    logger.removeHandler(handler)

receipt = stream.getvalue()
assert receipt.count("executor_canary_selfcheck:") == 1
assert "strategy_id=109702" in receipt
assert "role=bench" in receipt
assert "executor_revision=canary" in receipt
assert "109701" not in receipt

stream.seek(0); stream.truncate(0)
logger.addHandler(handler)
try:
    assert emit_canary_evaluation(router, canary_seat, "2026-09-08 16:50:00", 50)
    assert not emit_canary_evaluation(router, real_seat, "bar", 50)
    assert not emit_canary_evaluation(FeatureRouter({"canary_selfcheck": "stable"}),
                                     strategy(109703, "live", "canary"), "bar", 50)
    assert not emit_canary_evaluation(router, strategy(109704, "bench", "stable"), "bar", 50)
    assert not emit_canary_evaluation(FeatureRouter({}), canary_seat, "bar", 50)
    for bad_rows in (0, -1, True, None, "50"):
        assert not emit_canary_evaluation(router, canary_seat, "bar", bad_rows)
finally:
    logger.removeHandler(handler)
receipt = stream.getvalue()
assert receipt.count("executor_canary_evaluation:") == 1
assert "evidence_kind=evaluation_only" in receipt
assert "strategy_id=109702" in receipt
assert "bar_time=2026-09-08 16:50:00 signal_rows=50" in receipt
assert "executor_canary_selfcheck:" not in receipt
# No entry/order call is needed to prove the evaluation-only route.
source = inspect.getsource(StrategyExecutor.generate_signal)
assert source.index("module.generate_signals(") < source.index("emit_canary_evaluation(")
assert source.index("emit_canary_evaluation(") < source.index("# Issue #343")

source = inspect.getsource(StrategyExecutor.execute_signal)
assert "emit_canary_selfcheck" in source
assert source.index("emit_canary_selfcheck") < source.index("signal.pop")

# Execute the real dispatch wrapper: evidence enrichment and its failure must
# both preserve the original order call, while live seats never gain a receipt.
import asyncio
from unittest.mock import patch
import src.live.executor as executor_module
async def exercise():
    executor = StrategyExecutor.__new__(StrategyExecutor)
    executor.feature_router = router
    sent = []
    async def send(strategy, signal, mode):
        sent.append((strategy.id, signal, mode))
    executor._send_order_now = send
    payload = {"action": "Buy", "_candidate_decision_evidence": {"decision_fingerprint": "a" * 64}}
    with patch.object(executor_module, "exercised_signal_context", return_value={"target_commit": "b" * 40}):
        await executor.execute_signal(canary_seat, payload)
    assert sent[-1][1]["_candidate_decision_evidence"]["_canary_exercise"]["target_commit"] == "b" * 40
    payload = {"action": "Buy", "_candidate_decision_evidence": {}}
    with patch.object(executor_module, "exercised_signal_context", side_effect=RuntimeError("evidence unavailable")):
        await executor.execute_signal(canary_seat, payload)
    assert sent[-1][1] is payload and "_canary_exercise" not in payload["_candidate_decision_evidence"]
    payload = {"action": "Buy", "_candidate_decision_evidence": {}}
    with patch.object(executor_module, "exercised_signal_context") as context:
        await executor.execute_signal(real_seat, payload)
        context.assert_not_called()
    assert len(sent) == 3
asyncio.run(exercise())
'''
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=ENGINE_ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_executor_load_reload_shapes_and_real_seat_predicate_remain_pinned() -> None:
    source = EXECUTOR_PATH.read_text()
    load_block = source.split("async def load_strategies", 1)[1].split(
        "async def _maybe_reload_strategies", 1
    )[0]
    reload_block = source.split("async def _maybe_reload_strategies", 1)[1].split(
        "def _read_latest_account_snapshot", 1
    )[0]

    assert "ls.role, ls.execution_status, ls.executor_revision" in load_block
    assert "role=(row.role if row.role in" in load_block
    assert "executor_revision=(" in load_block
    assert "ls.role, ls.executor_revision" in reload_block
    assert 'getattr(s, "role", "")' in load_block
    assert 'getattr(s, "executor_revision", "stable")' in load_block

    normalized = " ".join(source.split())
    pinned = (
        "AND (ls.role <> 'live' OR ls.execution_status IN "
        "('execution_verified', 'grandfathered'))"
    )
    assert normalized.count(pinned) == 2
