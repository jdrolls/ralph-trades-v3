#!/usr/bin/env python3
"""Read-only before/after decomposition for the #1900 execution contract."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import timedelta
from pathlib import Path

# Support the documented ``cd engine && python scripts/...`` invocation from a
# clean checkout, where Python otherwise exposes only ``engine/scripts``.
ENGINE_ROOT = Path(__file__).resolve().parents[1]
if str(ENGINE_ROOT) not in sys.path:
    sys.path.insert(0, str(ENGINE_ROOT))

from src.backtest.execution_profile import build_instrument_backtest_config
from src.backtest.signal_align import align_signals_to_1m
from src.backtest.vectorized import VectorizedBacktester
from src.config import SLIPPAGE_TIERS
from src.core.apex import ApexPhaseSimulator, evaluate_strategy_v5
from src.data.loader import DataLoader
from src.strategies import get_strategy


def _default_parameters(strategy) -> dict:
    return {
        name: definition["default"]
        for name, definition in strategy.parameter_schema.items()
        if "default" in definition
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--instrument", default="ES")
    parser.add_argument("--strategy", default="orb")
    parser.add_argument("--days", type=int, default=90)
    parser.add_argument("--params-json", default="{}")
    args = parser.parse_args()
    if args.days <= 0:
        parser.error("--days must be positive")

    symbol = args.instrument.split(".")[0].upper()
    instrument = ApexPhaseSimulator.INSTRUMENT_CONFIG.get(symbol)
    if not instrument:
        parser.error(f"no economically declared instrument config for {symbol}")
    strategy = get_strategy(args.strategy)
    params = _default_parameters(strategy)
    try:
        supplied = json.loads(args.params_json)
    except json.JSONDecodeError as error:
        parser.error(f"invalid --params-json: {error}")
    if not isinstance(supplied, dict):
        parser.error("--params-json must decode to an object")
    params.update(supplied)

    data = DataLoader().get_data(symbol)
    if data is None or data.empty:
        parser.error(f"no data for {symbol}")
    end = data.index.max()
    data = data[data.index >= end - timedelta(days=args.days)]
    signals = strategy.generate_signals(data, params)
    signals, entry_offset = align_signals_to_1m(
        signals, data.index, base_timeframe=params.get("base_timeframe", "1m")
    )
    eta = SLIPPAGE_TIERS.get(getattr(strategy, "slippage_tier", "standard"), 0.1)

    historical = build_instrument_backtest_config(
        symbol, instrument, slippage_eta=eta, historical_replay=True
    )
    corrected_touch = build_instrument_backtest_config(
        symbol, instrument, slippage_eta=eta, fill_profile="historical"
    )
    scenarios = {
        "historical": historical,
        "fees_only": corrected_touch,
        "stop_gap_only": {**corrected_touch, "stop_gap_through": True},
        "tp_trade_through_only": {**corrected_touch, "conservative_tp_fill": True},
        "time_of_day_only": {**corrected_touch, "tod_slippage": True},
        "baseline": build_instrument_backtest_config(
            symbol, instrument, slippage_eta=eta, fill_profile="baseline"
        ),
        "combined_stress": build_instrument_backtest_config(
            symbol, instrument, slippage_eta=eta, fill_profile="stress"
        ),
    }

    output: dict[str, object] = {
        "instrument": symbol,
        "strategy": args.strategy,
        "parameters": params,
        "data_start": str(data.index.min()),
        "data_end": str(data.index.max()),
        "bars": len(data),
        "scenarios": {},
    }
    for name, config in scenarios.items():
        backtester = VectorizedBacktester(config)
        trades = backtester.run(
            data,
            signals,
            int(params.get("tp_ticks", params.get("tp", 40))),
            int(params.get("sl_ticks", params.get("sl", 20))),
            entry_offset_bars=entry_offset,
        )
        evaluation = evaluate_strategy_v5(
            trades,
            symbol,
            evaluated_bars=data,
            account_size=50000,
            expected_equity_path_contract=backtester.equity_path_contract,
        )
        output["scenarios"][name] = {
            "trades": len(trades),
            "net_profit": float(trades["Profit"].sum()) if not trades.empty else 0.0,
            "transaction_cost": float(trades["TransactionCost"].sum())
            if not trades.empty
            else 0.0,
            "exit_counts": (
                {
                    str(key): int(value)
                    for key, value in trades["ExitReason"].value_counts().items()
                }
                if not trades.empty
                else {}
            ),
            "eval_pass_rate_90d": float(evaluation["eval"]["pass_rate_90d"]),
            "pa_survival_rate_90d": float(evaluation["pa"]["survival_rate_90d"]),
            "pa_avg_payout_cycles": float(evaluation["pa"]["avg_payout_cycles"]),
            "execution_contract": backtester.execution_assumptions,
        }

    historical_net = output["scenarios"]["historical"]["net_profit"]
    for scenario in output["scenarios"].values():
        scenario["net_delta_vs_historical"] = scenario["net_profit"] - historical_net
    print(json.dumps(output, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
