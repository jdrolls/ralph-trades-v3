#!/usr/bin/env python3
"""Read-only equity-path audit for a caller-supplied historical JSON export."""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import inspect
import json
import math
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

ENGINE_ROOT = Path(__file__).resolve().parents[1]
if str(ENGINE_ROOT) not in sys.path:
    sys.path.insert(0, str(ENGINE_ROOT))

from src.core.apex import (
    APEX_V4_ACCOUNTS,
    EQUITY_PATH_METRICS_VERSION,
    _session_date_ordinals,
    apex_daily_loss_limit,
    calculate_market_edge,
    run_equity_path_eval_batch,
    run_equity_path_pa_batch,
    score_for_eval,
    score_for_pa,
)

ROOT_FIELDS = {
    "schema_version", "source", "capital_denominator", "window_start", "window_end",
    "instruments", "bars", "candidates",
}
EPSILON = 1e-8
TRADE_BASIS_CONTRACT_SIZE = 1.0
_BASELINE_MODULES: dict[tuple[str, str, str], Any] = {}


@dataclass(frozen=True)
class TradePath:
    profit: float
    cost: float
    mae: float
    exit_bar_mae: float
    date: int
    close_time: datetime
    values: list[float]


def _finite_number(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number")
    numeric_value = float(value)
    if not math.isfinite(numeric_value):
        raise ValueError(f"{name} must be a finite number")
    return numeric_value


def _timestamp(value: Any, name: str) -> datetime:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be an ISO timestamp")
    normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as error:
        raise ValueError(f"{name} must be an ISO timestamp") from error
    if parsed.tzinfo is None:
        raise ValueError(f"{name} must include a timezone")
    return parsed.astimezone(timezone.utc)


def _require_mapping(value: Any, name: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{name} must be an object")
    return value


def _bar_value(bar: dict[str, Any], name: str) -> float:
    return _finite_number(bar.get(name), f"bar.{name}")


def _money_value(price: float, entry_price: float, direction: str, point_value: float, cost: float) -> float:
    signed_delta = price - entry_price if direction == "Long" else entry_price - price
    return signed_delta * point_value - cost


def _touches(level: float, bar: dict[str, Any], direction: str, kind: str) -> bool:
    high = _bar_value(bar, "high")
    low = _bar_value(bar, "low")
    if kind == "target":
        return high >= level - EPSILON if direction == "Long" else low <= level + EPSILON
    return low <= level + EPSILON if direction == "Long" else high >= level - EPSILON


def _is_gap_stop(bar: dict[str, Any], stop: float, direction: str) -> bool:
    opening = _bar_value(bar, "open")
    return opening <= stop + EPSILON if direction == "Long" else opening >= stop - EPSILON


def _append_price(values: list[float], price: float, entry: float, direction: str, point_value: float, cost: float) -> None:
    value = _money_value(price, entry, direction, point_value, cost)
    if not values or not math.isclose(values[-1], value, rel_tol=0.0, abs_tol=EPSILON):
        values.append(value)


def _candidate_reason(exit_reason: Any) -> str:
    if not isinstance(exit_reason, str):
        raise ValueError("trade.ExitReason must be a string")
    upper_reason = exit_reason.upper()
    if upper_reason in {"TP", "TARGET", "TAKE_PROFIT", "TAKEPROFIT"}:
        return "target"
    if upper_reason in {"SL", "STOP", "STOP_LOSS", "STOPLOSS"}:
        return "stop"
    if upper_reason in {"SESSION_CLOSE", "DATA_END"}:
        return "terminal"
    raise ValueError("trade.ExitReason must be TP, SL, SESSION_CLOSE, or DATA_END")


def _validate_bars(raw_bars: Any, window_start: datetime, window_end: datetime) -> list[tuple[datetime, dict[str, Any]]]:
    if not isinstance(raw_bars, list) or not raw_bars:
        raise ValueError("bars for each instrument must be a non-empty list")
    parsed: list[tuple[datetime, dict[str, Any]]] = []
    previous: datetime | None = None
    for index, raw_bar in enumerate(raw_bars):
        bar = _require_mapping(raw_bar, f"bars[{index}]")
        timestamp = _timestamp(bar.get("timestamp"), f"bars[{index}].timestamp")
        if timestamp < window_start or timestamp > window_end:
            raise ValueError("bar timestamp is outside the declared window")
        opening, high, low, close = (_bar_value(bar, key) for key in ("open", "high", "low", "close"))
        volume = _finite_number(bar.get("volume"), "bar.volume")
        if opening <= 0.0 or high <= 0.0 or low <= 0.0 or close <= 0.0:
            raise ValueError("bar OHLC values must be positive")
        if volume < 0.0:
            raise ValueError("bar.volume must be non-negative")
        if low > min(opening, close) + EPSILON or high < max(opening, close) - EPSILON or low > high:
            raise ValueError("bar OHLC values are inconsistent")
        if previous is not None and timestamp <= previous:
            raise ValueError("bar timestamps must be strictly increasing and unique")
        parsed.append((timestamp, bar))
        previous = timestamp
    return parsed


def _bar_index_for_time(bars: list[tuple[datetime, dict[str, Any]]], value: datetime, name: str) -> int:
    for index, (timestamp, _) in enumerate(bars):
        if timestamp <= value < timestamp + timedelta(minutes=1):
            return index
    raise ValueError(f"{name} is not covered by observed one-minute bars")


def _require_held_bar_coverage(
    bars: list[tuple[datetime, dict[str, Any]]], entry_index: int, exit_index: int,
) -> None:
    for index in range(entry_index + 1, exit_index + 1):
        if bars[index][0] - bars[index - 1][0] != timedelta(minutes=1):
            raise ValueError("observed one-minute coverage is missing during a held trade")


def _is_adverse_or_equal_fill(exit_price: float, trigger: float, direction: str) -> bool:
    return exit_price <= trigger + EPSILON if direction == "Long" else exit_price >= trigger - EPSILON


def _trade_path(
    trade: dict[str, Any], bars: list[tuple[datetime, dict[str, Any]]], tick_size: float, point_value: float,
) -> TradePath:
    entry_time = _timestamp(trade.get("EntryTime"), "trade.EntryTime")
    exit_time = _timestamp(trade.get("ExitTime"), "trade.ExitTime")
    close_time = _timestamp(trade.get("CloseTime"), "trade.CloseTime")
    if entry_time > exit_time or exit_time != close_time:
        raise ValueError("trade times must satisfy EntryTime <= ExitTime == CloseTime")
    direction = trade.get("Direction")
    if direction not in {"Long", "Short"}:
        raise ValueError("trade.Direction must be Long or Short")
    entry_price = _finite_number(trade.get("EntryPrice"), "trade.EntryPrice")
    exit_price = _finite_number(trade.get("ExitPrice"), "trade.ExitPrice")
    recorded_profit = _finite_number(trade.get("Profit"), "trade.Profit")
    gross_profit = (exit_price - entry_price if direction == "Long" else entry_price - exit_price) * point_value
    cost = gross_profit - recorded_profit
    if cost < -EPSILON:
        raise ValueError("inferred one-contract net cost is negative")
    cost = max(0.0, cost)
    entry_index = _bar_index_for_time(bars, entry_time, "EntryTime")
    exit_index = _bar_index_for_time(bars, exit_time, "ExitTime")
    if exit_index < entry_index:
        raise ValueError("trade exit occurs before its entry bar")
    _require_held_bar_coverage(bars, entry_index, exit_index)
    parameters = _require_mapping(trade.get("_parameters"), "candidate.parameters")
    stop_ticks = _finite_number(parameters.get("sl_ticks"), "parameters.sl_ticks")
    target_ticks = _finite_number(parameters.get("tp_ticks"), "parameters.tp_ticks")
    if stop_ticks <= 0.0 or target_ticks <= 0.0:
        raise ValueError("parameters.sl_ticks and parameters.tp_ticks must be positive")
    stop = entry_price - stop_ticks * tick_size if direction == "Long" else entry_price + stop_ticks * tick_size
    target = entry_price + target_ticks * tick_size if direction == "Long" else entry_price - target_ticks * tick_size
    reason = _candidate_reason(trade.get("ExitReason"))
    values: list[float] = [-cost]
    for index in range(entry_index, exit_index):
        _, bar = bars[index]
        if _touches(stop, bar, direction, "stop") or _touches(target, bar, direction, "target"):
            raise ValueError("a modeled stop or target touches before the recorded terminal bar")
        if index != entry_index:
            _append_price(values, _bar_value(bar, "open"), entry_price, direction, point_value, cost)
        favorable = _bar_value(bar, "high") if direction == "Long" else _bar_value(bar, "low")
        adverse = _bar_value(bar, "low") if direction == "Long" else _bar_value(bar, "high")
        _append_price(values, favorable, entry_price, direction, point_value, cost)
        _append_price(values, adverse, entry_price, direction, point_value, cost)
        _append_price(values, _bar_value(bar, "close"), entry_price, direction, point_value, cost)
    _, terminal = bars[exit_index]
    stop_touch = _touches(stop, terminal, direction, "stop")
    target_touch = _touches(target, terminal, direction, "target")
    if stop_touch and target_touch:
        raise ValueError("ambiguous terminal bar touches both modeled stop and target")
    if reason == "target":
        if not target_touch or stop_touch or not _is_adverse_or_equal_fill(exit_price, target, direction):
            raise ValueError("recorded target exit is inconsistent with the terminal bar or adverse-fill contract")
        if entry_index != exit_index:
            _append_price(values, _bar_value(terminal, "open"), entry_price, direction, point_value, cost)
        adverse = _bar_value(terminal, "low") if direction == "Long" else _bar_value(terminal, "high")
        _append_price(values, adverse, entry_price, direction, point_value, cost)
        _append_price(values, target, entry_price, direction, point_value, cost)
        _append_price(values, exit_price, entry_price, direction, point_value, cost)
    elif reason == "stop":
        if not stop_touch or target_touch:
            raise ValueError("recorded stop exit is inconsistent with the terminal bar")
        terminal_open = _bar_value(terminal, "open")
        if _is_gap_stop(terminal, stop, direction):
            if not _is_adverse_or_equal_fill(exit_price, terminal_open, direction):
                raise ValueError("gap stop exit must be no better than the terminal bar open")
            _append_price(values, terminal_open, entry_price, direction, point_value, cost)
            _append_price(values, exit_price, entry_price, direction, point_value, cost)
        else:
            if not _is_adverse_or_equal_fill(exit_price, stop, direction):
                raise ValueError("recorded stop exit must be no better than the modeled stop level")
            if entry_index != exit_index:
                _append_price(values, terminal_open, entry_price, direction, point_value, cost)
            favorable = _bar_value(terminal, "high") if direction == "Long" else _bar_value(terminal, "low")
            _append_price(values, favorable, entry_price, direction, point_value, cost)
            _append_price(values, stop, entry_price, direction, point_value, cost)
            _append_price(values, exit_price, entry_price, direction, point_value, cost)
    else:
        if stop_touch or target_touch:
            raise ValueError("terminal SESSION_CLOSE or DATA_END bar touches a modeled bracket")
        if entry_index != exit_index:
            _append_price(values, _bar_value(terminal, "open"), entry_price, direction, point_value, cost)
        favorable = _bar_value(terminal, "high") if direction == "Long" else _bar_value(terminal, "low")
        adverse = _bar_value(terminal, "low") if direction == "Long" else _bar_value(terminal, "high")
        _append_price(values, favorable, entry_price, direction, point_value, cost)
        _append_price(values, adverse, entry_price, direction, point_value, cost)
        _append_price(values, exit_price, entry_price, direction, point_value, cost)
    if not math.isclose(values[-1], recorded_profit, rel_tol=0.0, abs_tol=EPSILON):
        raise ValueError("terminal reconstructed net equity does not equal recorded Profit")
    terminal_adverse = _bar_value(terminal, "low") if direction == "Long" else _bar_value(terminal, "high")
    exit_bar_mae = max(0.0, -_money_value(terminal_adverse, entry_price, direction, point_value, 0.0))
    gross_mae = max(0.0, -min(value + cost for value in values))
    date = int(_session_date_ordinals(pd.Series([close_time]))[0])
    return TradePath(recorded_profit, cost, gross_mae, exit_bar_mae, date, close_time, values)


def _path_arrays(paths: list[TradePath]) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    profits = np.asarray([path.profit for path in paths], dtype=np.float64)
    dates = np.asarray([path.date for path in paths], dtype=np.int64)
    mae = np.asarray([path.mae for path in paths], dtype=np.float64)
    costs = np.asarray([path.cost for path in paths], dtype=np.float64)
    offsets = np.zeros(len(paths) + 1, dtype=np.int64)
    values: list[float] = []
    for index, path in enumerate(paths):
        values.extend(path.values)
        offsets[index + 1] = len(values)
    starts = np.asarray([np.searchsorted(dates, date) for date in np.unique(dates)], dtype=np.int64)
    return profits, dates, mae, costs, starts, np.asarray(values, dtype=np.float64), offsets


def _market_edge_basis(
    paths: list[TradePath], bars: list[tuple[datetime, dict[str, Any]]], capital_denominator: float,
) -> dict[str, Any]:
    trades = pd.DataFrame({"Profit": [path.profit for path in paths], "CloseTime": [path.close_time for path in paths]})
    evaluated_bars = pd.DataFrame({"CloseTime": [timestamp for timestamp, _ in bars]})
    return calculate_market_edge(trades, evaluated_bars=evaluated_bars, capital_denominator=capital_denominator)


def _drawdown_inputs(config: Any, drawdown_type: str) -> tuple[int, float]:
    drawdown_code = 0 if drawdown_type == "intraday" else 1
    return drawdown_code, float(apex_daily_loss_limit(config.account_size, drawdown_type))


def _metric_eval(
    paths: list[TradePath], config: Any, drawdown_type: str, market_edge: dict[str, Any],
) -> tuple[dict[str, Any], float]:
    profits, dates, mae, costs, starts, values, offsets = _path_arrays(paths)
    drawdown_code, daily_loss_limit = _drawdown_inputs(config, drawdown_type)
    success, duration, terminal = run_equity_path_eval_batch(
        profits, dates, mae, starts, float(config.account_size), float(config.profit_target),
        float(config.trailing_drawdown), drawdown_code, daily_loss_limit, costs, values, offsets,
    )
    pass_rate = float(np.mean(success))
    metrics = {
        "start_count": int(len(starts)), "pass_rate": pass_rate,
        "avg_days_to_pass": float(np.mean(duration[success > 0])) if np.any(success > 0) else 0.0,
        "passes_eval": bool(pass_rate >= 0.5), "terminal_profit_mean": float(np.mean(terminal)),
        "drawdown_type": drawdown_type, "daily_loss_limit": daily_loss_limit,
    }
    score_input = {"pass_rate_90d": pass_rate, "avg_days_to_pass": metrics["avg_days_to_pass"]}
    return metrics, float(score_for_eval(score_input, market_edge))


def _metric_pa(paths: list[TradePath], config: Any, drawdown_type: str) -> tuple[dict[str, Any], float]:
    profits, dates, mae, costs, starts, values, offsets = _path_arrays(paths)
    drawdown_code, daily_loss_limit = _drawdown_inputs(config, drawdown_type)
    maximum_ratio = min(1.0, float(config.pa_max_contracts) / TRADE_BASIS_CONTRACT_SIZE)
    start_ratio = min(maximum_ratio, float(config.pa_scaling_start_contracts) / TRADE_BASIS_CONTRACT_SIZE)
    safety_net = float(config.account_size - config.trailing_drawdown + config.safety_net_buffer)
    survived, cycles, extracted, violations = run_equity_path_pa_batch(
        profits, dates, mae, starts, float(config.account_size), float(config.trailing_drawdown), safety_net,
        maximum_ratio, start_ratio, float(config.consistency_threshold), int(config.payout_qualifying_days),
        float(config.payout_min_day_profit), drawdown_code, daily_loss_limit, costs, values, offsets,
    )
    survival_rate = float(np.mean(survived))
    average_cycles = float(np.mean(cycles))
    average_extracted = float(np.mean(extracted))
    attempted = float(np.sum(cycles) + np.sum(violations))
    violation_rate = float(np.sum(violations) / attempted) if attempted else 0.0
    metrics = {
        "start_count": int(len(starts)), "survival_rate": survival_rate,
        "avg_payout_cycles": average_cycles, "avg_total_extracted": average_extracted,
        "consistency_violation_rate": violation_rate, "drawdown_type": drawdown_type,
        "daily_loss_limit": daily_loss_limit, "trade_basis_contract_size": TRADE_BASIS_CONTRACT_SIZE,
    }
    score = score_for_pa({"survival_rate_90d": survival_rate, "avg_total_extracted": average_extracted,
                          "avg_payout_cycles": average_cycles, "consistency_violation_rate": violation_rate})
    return metrics, float(score)


def _load_baseline(path_text: str | None, revision: str | None) -> tuple[Any | None, dict[str, Any] | None]:
    if path_text is None and revision is None:
        return None, None
    if path_text is None or revision is None or len(revision) != 40 or any(character not in "0123456789abcdef" for character in revision):
        raise ValueError("--baseline-source and lowercase 40-hex --baseline-revision must be supplied together")
    path = Path(path_text).resolve()
    if not path.is_file() or path.suffix != ".py":
        raise ValueError("--baseline-source must name a readable local Python source file")
    source = path.read_bytes()
    source_sha256 = hashlib.sha256(source).hexdigest()
    cache_key = (str(path), revision, source_sha256)
    cached_module = _BASELINE_MODULES.get(cache_key)
    if cached_module is not None:
        return cached_module, {"revision": revision, "source_sha256": source_sha256}
    module_name = f"audit_baseline_{source_sha256[:16]}"
    specification = importlib.util.spec_from_file_location(module_name, path)
    if specification is None or specification.loader is None:
        raise ValueError("could not load --baseline-source")
    module = importlib.util.module_from_spec(specification)
    sys.modules[module_name] = module
    try:
        specification.loader.exec_module(module)
    except Exception:
        sys.modules.pop(module_name, None)
        raise
    required = ("run_eval_sim_batch", "run_pa_sim_batch", "score_for_eval", "score_for_pa")
    if not all(callable(getattr(module, name, None)) for name in required):
        sys.modules.pop(module_name, None)
        raise ValueError("baseline source lacks required simulation or scoring helpers")
    _BASELINE_MODULES[cache_key] = module
    return module, {"revision": revision, "source_sha256": source_sha256}


def _call_baseline(function: Any, arguments: list[Any], transaction_costs: np.ndarray) -> Any:
    signature = inspect.signature(function)
    if "transaction_costs" in signature.parameters:
        return function(*arguments, transaction_costs=transaction_costs)
    return function(*arguments)


def _baseline_metric_contract(baseline: Any) -> dict[str, Any] | None:
    helper = getattr(baseline, "metric_contract", None)
    if not callable(helper):
        return None
    contract = helper()
    if not isinstance(contract, dict):
        raise ValueError("baseline metric_contract must return an object")
    return contract


def _legacy_metrics(
    paths: list[TradePath], config: Any, mode: str, baseline: Any, drawdown_type: str, market_edge: dict[str, Any],
) -> tuple[dict[str, Any], float]:
    profits = np.asarray([path.profit for path in paths], dtype=np.float64)
    dates = np.asarray([path.date for path in paths], dtype=np.int64)
    exit_bar_mae = np.asarray([path.exit_bar_mae for path in paths], dtype=np.float64)
    costs = np.asarray([path.cost for path in paths], dtype=np.float64)
    starts = np.asarray([np.searchsorted(dates, date) for date in np.unique(dates)], dtype=np.int64)
    drawdown_code, daily_loss_limit = _drawdown_inputs(config, drawdown_type)
    if mode == "eval":
        success, duration, terminal = _call_baseline(baseline.run_eval_sim_batch, [
            profits, dates, exit_bar_mae, starts, float(config.account_size), float(config.profit_target),
            float(config.trailing_drawdown), drawdown_code, daily_loss_limit,
        ], costs)
        pass_rate = float(np.mean(success))
        metrics = {"start_count": int(len(starts)), "pass_rate": pass_rate,
                   "avg_days_to_pass": float(np.mean(duration[success > 0])) if np.any(success > 0) else 0.0,
                   "passes_eval": bool(pass_rate >= 0.5), "terminal_profit_mean": float(np.mean(terminal)),
                   "drawdown_type": drawdown_type, "daily_loss_limit": daily_loss_limit,
                   "mae_provenance": "reconstructed_exit_bar_ohlc_gross", "mae_limitations": "not observed legacy MAE; terminal-bar-only reconstruction"}
        score_input = {"pass_rate_90d": pass_rate, "avg_days_to_pass": metrics["avg_days_to_pass"]}
        return metrics, float(baseline.score_for_eval(score_input, market_edge))
    maximum_ratio = min(1.0, float(config.pa_max_contracts) / TRADE_BASIS_CONTRACT_SIZE)
    start_ratio = min(maximum_ratio, float(config.pa_scaling_start_contracts) / TRADE_BASIS_CONTRACT_SIZE)
    safety_net = float(config.account_size - config.trailing_drawdown + config.safety_net_buffer)
    survived, cycles, extracted, violations = _call_baseline(baseline.run_pa_sim_batch, [
        profits, dates, exit_bar_mae, starts, float(config.account_size), float(config.trailing_drawdown), safety_net,
        maximum_ratio, start_ratio, float(config.consistency_threshold), int(config.payout_qualifying_days),
        float(config.payout_min_day_profit), drawdown_code, daily_loss_limit,
    ], costs)
    survival_rate = float(np.mean(survived))
    average_cycles = float(np.mean(cycles))
    average_extracted = float(np.mean(extracted))
    attempted = float(np.sum(cycles) + np.sum(violations))
    violation_rate = float(np.sum(violations) / attempted) if attempted else 0.0
    metrics = {"start_count": int(len(starts)), "survival_rate": survival_rate, "avg_payout_cycles": average_cycles,
               "avg_total_extracted": average_extracted, "consistency_violation_rate": violation_rate,
               "drawdown_type": drawdown_type, "daily_loss_limit": daily_loss_limit,
               "trade_basis_contract_size": TRADE_BASIS_CONTRACT_SIZE,
               "mae_provenance": "reconstructed_exit_bar_ohlc_gross", "mae_limitations": "not observed legacy MAE; terminal-bar-only reconstruction"}
    score_input = {"survival_rate_90d": survival_rate, "avg_total_extracted": average_extracted,
                   "avg_payout_cycles": average_cycles, "consistency_violation_rate": violation_rate}
    return metrics, float(baseline.score_for_pa(score_input))


def audit_export(
    payload: dict[str, Any], input_sha256: str, baseline: Any | None = None,
    baseline_info: dict[str, Any] | None = None, drawdown_type: str = "eod",
) -> dict[str, Any]:
    if drawdown_type not in {"eod", "intraday"}:
        raise ValueError("drawdown_type must be eod or intraday")
    if set(payload) != ROOT_FIELDS or payload.get("schema_version") != 1 or payload.get("source") != "read-only historical export":
        raise ValueError("input must match the schema_version 1 read-only historical export contract")
    capital = _finite_number(payload.get("capital_denominator"), "capital_denominator")
    if capital != int(capital) or int(capital) not in APEX_V4_ACCOUNTS:
        raise ValueError("capital_denominator must be a configured Apex account size")
    config = APEX_V4_ACCOUNTS[int(capital)]
    window_start = _timestamp(payload.get("window_start"), "window_start")
    window_end = _timestamp(payload.get("window_end"), "window_end")
    if window_start >= window_end:
        raise ValueError("window_start must precede window_end")
    instruments = _require_mapping(payload.get("instruments"), "instruments")
    raw_bars = _require_mapping(payload.get("bars"), "bars")
    parsed_bars: dict[str, list[tuple[datetime, dict[str, Any]]]] = {}
    instrument_values: dict[str, tuple[float, float]] = {}
    for instrument_id, raw_instrument in instruments.items():
        instrument = _require_mapping(raw_instrument, f"instruments.{instrument_id}")
        if not isinstance(instrument.get("symbol"), str) or not instrument["symbol"]:
            raise ValueError(f"instruments.{instrument_id}.symbol must be a non-empty string")
        tick_size = _finite_number(instrument.get("tick_size"), f"instruments.{instrument_id}.tick_size")
        point_value = _finite_number(instrument.get("point_value"), f"instruments.{instrument_id}.point_value")
        if tick_size <= 0.0 or point_value <= 0.0:
            raise ValueError("instrument tick_size and point_value must be positive")
        if instrument_id not in raw_bars:
            raise ValueError(f"bars missing instrument {instrument_id}")
        parsed_bars[instrument_id] = _validate_bars(raw_bars[instrument_id], window_start, window_end)
        instrument_values[instrument_id] = (tick_size, point_value)
    if set(raw_bars) != set(instruments):
        raise ValueError("bars keys must exactly match instruments keys")
    candidates = payload.get("candidates")
    if not isinstance(candidates, list):
        raise ValueError("candidates must be a list")
    results: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for index, raw_candidate in enumerate(candidates):
        candidate = _require_mapping(raw_candidate, f"candidates[{index}]")
        candidate_id = candidate.get("candidate_id")
        mode = candidate.get("mode")
        instrument_id = candidate.get("instrument_id")
        raw_trades = candidate.get("trades")
        result: dict[str, Any] = {"candidate_id": candidate_id, "mode": mode, "instrument_id": instrument_id,
                                   "corrected_version": EQUITY_PATH_METRICS_VERSION, "eligible": False,
                                   "ambiguity_count": 0, "failure_reasons": [],
                                   "source_counts": {"trades": len(raw_trades) if isinstance(raw_trades, list) else 0,
                                                     "bars": len(parsed_bars[instrument_id]) if instrument_id in parsed_bars else 0,
                                                     "inferred_cost_trades": 0}}
        if not isinstance(candidate_id, str) or not candidate_id or candidate_id in seen_ids:
            result["failure_reasons"].append("candidate_id must be a unique non-empty string")
            results.append(result)
            continue
        seen_ids.add(candidate_id)
        try:
            if mode not in {"eval", "PA"}:
                raise ValueError("candidate.mode must be eval or PA")
            if instrument_id not in instrument_values:
                raise ValueError("candidate references an unknown instrument")
            if not isinstance(candidate.get("strategy_type_id"), str) or not candidate["strategy_type_id"]:
                raise ValueError("candidate.strategy_type_id must be a non-empty string")
            parameters = _require_mapping(candidate.get("parameters"), "candidate.parameters")
            contract_size = _finite_number(parameters.get("contract_size"), "parameters.contract_size")
            if contract_size <= 0.0:
                raise ValueError("parameters.contract_size must be positive")
            trades = candidate.get("trades")
            if not isinstance(trades, list) or not trades:
                raise ValueError("candidate.trades must be a non-empty list")
            paths: list[TradePath] = []
            last_entry: datetime | None = None
            last_exit: datetime | None = None
            tick_size, point_value = instrument_values[instrument_id]
            for trade_index, raw_trade in enumerate(trades):
                trade = _require_mapping(raw_trade, f"candidate.trades[{trade_index}]").copy()
                trade["_parameters"] = parameters
                entry_time = _timestamp(trade.get("EntryTime"), "trade.EntryTime")
                exit_time = _timestamp(trade.get("ExitTime"), "trade.ExitTime")
                if entry_time < window_start or exit_time > window_end:
                    raise ValueError("trade time is outside the declared window")
                if last_entry is not None and (entry_time <= last_entry or entry_time <= last_exit or exit_time <= last_exit):
                    raise ValueError("trade timestamps must be strictly increasing, unique, and non-overlapping")
                path = _trade_path(trade, parsed_bars[instrument_id], tick_size, point_value)
                paths.append(path)
                last_entry, last_exit = entry_time, exit_time
            result["source_counts"] = {"trades": len(paths), "bars": len(parsed_bars[instrument_id]), "inferred_cost_trades": len(paths)}
            market_edge = _market_edge_basis(paths, parsed_bars[instrument_id], float(config.account_size))
            if mode == "eval":
                corrected_metrics, corrected_score = _metric_eval(paths, config, drawdown_type, market_edge)
            else:
                corrected_metrics, corrected_score = _metric_pa(paths, config, drawdown_type)
            result["corrected"] = {"account_metrics": corrected_metrics,
                                   "market_edge": market_edge if mode == "eval" else None,
                                   "score_contract": "current_score_helper"}
            result["eligible"] = True
            if baseline is None:
                result["legacy_comparison"] = {"available": False, "reason": "no --baseline-source was supplied"}
            else:
                try:
                    legacy_metrics, legacy_score = _legacy_metrics(paths, config, mode, baseline, drawdown_type, market_edge)
                except Exception as error:
                    result["legacy_comparison"] = {"available": False,
                                                   "reason": f"baseline execution failed: {type(error).__name__}: {error}"}
                else:
                    result["legacy_comparison"] = {
                        "available": True, "legacy_account_metrics": legacy_metrics,
                        "legacy_score": legacy_score, "corrected_score": corrected_score,
                        "score_basis": "common reconstructed Profit/CloseTime and observed evaluated-bar session calendar",
                        "path_only_counterfactual": True,
                        "current_metric_contract": market_edge.get("metric_contract"),
                        "baseline_metric_contract": _baseline_metric_contract(baseline),
                    }
        except ValueError as error:
            message = str(error)
            result["failure_reasons"].append(message)
            if "ambiguous" in message:
                result["ambiguity_count"] = 1
        except Exception as error:
            result["failure_reasons"].append(f"unexpected reconstruction failure: {type(error).__name__}: {error}")
        results.append(result)
    comparable = [result for result in results if result["eligible"] and result.get("legacy_comparison", {}).get("available")]
    complete_comparison = baseline is not None and len(comparable) == len(results)
    numerical_changes: list[dict[str, Any]] = []
    rank_changes: list[dict[str, Any]] = []
    for mode in ("eval", "PA"):
        group = [result for result in comparable if result["mode"] == mode]
        old_order = sorted(group, key=lambda result: -result["legacy_comparison"]["legacy_score"])
        new_order = sorted(group, key=lambda result: -result["legacy_comparison"]["corrected_score"])
        for ordered, score_key, rank_key in ((old_order, "legacy_score", "old_rank"), (new_order, "corrected_score", "new_rank")):
            previous_score: float | None = None
            rank = 0
            for position, result in enumerate(ordered, start=1):
                score = result["legacy_comparison"][score_key]
                if previous_score is None or not math.isclose(score, previous_score, rel_tol=0.0, abs_tol=EPSILON):
                    rank = position
                result["legacy_comparison"][rank_key] = rank
                previous_score = score
        for result in group:
            comparison = result["legacy_comparison"]
            if not math.isclose(comparison["legacy_score"], comparison["corrected_score"], rel_tol=0.0, abs_tol=EPSILON):
                numerical_changes.append({
                    "candidate_id": result["candidate_id"], "mode": mode,
                    "legacy_score": comparison["legacy_score"], "corrected_score": comparison["corrected_score"],
                })
            if comparison["old_rank"] != comparison["new_rank"]:
                rank_changes.append({"candidate_id": result["candidate_id"], "mode": mode,
                                     "old_rank": comparison["old_rank"], "new_rank": comparison["new_rank"]})
    return {
        "schema_version": 1, "audit_version": EQUITY_PATH_METRICS_VERSION, "input_sha256": input_sha256,
        "read_only": True, "baseline": baseline_info or {"available": False},
        "path_contract": "Costs are charged once in net paths; held bars use open→favorable→adverse→close; SESSION_CLOSE/DATA_END terminals include feasible extrema before the recorded exit. Both-touch OHLC bars are ineligible.",
        "legacy_mae_provenance": "Legacy MAE is a terminal-bar-only gross reconstruction, not observed historical MAE and never corrected accumulated MAE.",
        "candidates": results, "comparison_complete": complete_comparison,
        "ranking_changed": bool(rank_changes) if complete_comparison else None,
        "ranking_changes": rank_changes,
        "changed_comparable_outcomes": numerical_changes,
        "drawdown_type": drawdown_type,
        "trade_basis_contract_size": TRADE_BASIS_CONTRACT_SIZE,
        "limitations": ["OHLC cannot establish intrabar high/low order; both modeled stop/target touches are excluded.",
                        "No baseline source means no old-version score, rank, or ranking-change claim.",
                        "This tool reads only the supplied JSON and optional trusted local baseline source."],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", help="historical export JSON path")
    parser.add_argument("--output", help="explicit local output JSON path; stdout is the default")
    parser.add_argument("--baseline-source", help="trusted local old apex.py source path")
    parser.add_argument("--baseline-revision", help="trusted source revision as lowercase 40-hex")
    parser.add_argument("--drawdown-type", choices=("eod", "intraday"), default="eod",
                        help="account drawdown contract for both eval and PA; default: eod")
    arguments = parser.parse_args(argv)
    try:
        input_path = Path(arguments.input).resolve()
        raw_input = input_path.read_bytes()
        payload = json.loads(raw_input.decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("input root must be an object")
        baseline, baseline_info = _load_baseline(arguments.baseline_source, arguments.baseline_revision)
        report = audit_export(payload, hashlib.sha256(raw_input).hexdigest(), baseline, baseline_info, arguments.drawdown_type)
        rendered = json.dumps(report, indent=2, sort_keys=True, allow_nan=False) + "\n"
        if arguments.output:
            output_path = Path(arguments.output).resolve()
            if output_path == input_path:
                raise ValueError("--output must not overwrite the input export")
            output_path.write_text(rendered, encoding="utf-8")
        else:
            sys.stdout.write(rendered)
        return 0
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as error:
        print(f"audit_equity_path_scores: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
