#!/usr/bin/env python3
"""Issue #1388 session-entry model parity panel (DB-free)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

# scripts/ entrypoints import src.* from the engine root. Resolve it from this file so
# the panel works whether it is invoked from the repository root or from engine/.
ENGINE_ROOT = Path(__file__).resolve().parents[1] / "engine"
if str(ENGINE_ROOT) not in sys.path:
    sys.path.insert(0, str(ENGINE_ROOT))

import numpy as np
import pandas as pd

from src.backtest.signal_align import align_signals_to_1m
from src.backtest.vectorized import VectorizedBacktester, session_masks
from src.core.apex import ApexPhaseSimulator
from src.data.loader import DataLoader
from src.strategies import get_strategy


def _csv_values(value: str, flag: str) -> List[str]:
    values = [item.strip() for item in value.split(",") if item.strip()]
    if not values:
        raise ValueError("%s must contain at least one value" % flag)
    return values


def _default_params(strategy: Any, timeframe: str) -> Dict[str, Any]:
    """Build the strategy's registered defaults without inventing parameters."""
    params = {
        name: definition["default"]
        for name, definition in strategy.parameter_schema.items()
        if "default" in definition
    }
    # Strategies that support a selectable base frame already read this registered
    # convention; strategies that do not use it simply retain their own defaults.
    params["base_timeframe"] = timeframe
    return params


def _instrument_config(symbol: str) -> Dict[str, Any]:
    base = symbol.split(".")[0].upper()
    config = ApexPhaseSimulator.INSTRUMENT_CONFIG.get(base)
    if not config:
        raise ValueError("no Apex instrument configuration for %s" % symbol)
    return {
        "symbol": base,
        "tick_size": float(config["tick_value"]) / float(config["point_value"]),
        "point_value": float(config["point_value"]),
        "fee": float(config["fee"]),
        "slippage_eta": 0.1,
    }


def _load_strategy_data(
    loader: DataLoader, symbol: str, strategy: Any, timeframe: str, days: int
) -> Tuple[pd.DataFrame, Any]:
    required = list(getattr(strategy, "required_timeframes", ["1m"]))
    timeframes = sorted(set(required + ["1m", timeframe]))
    data_by_timeframe = loader.get_multi_timeframe_data(symbol, timeframes)
    data_1m = data_by_timeframe.get("1m", pd.DataFrame())
    if data_1m is None or data_1m.empty:
        raise ValueError("no 1m bars loaded")

    cutoff = data_1m.index.max() - pd.Timedelta(days=days)
    data_by_timeframe = {
        tf: frame.loc[frame.index >= cutoff].copy()
        for tf, frame in data_by_timeframe.items()
    }
    data_1m = data_by_timeframe["1m"]
    if data_1m.empty:
        raise ValueError("no bars remain after --days filter")

    is_mtf = len(required) > 1
    if is_mtf or timeframe != "1m":
        return data_1m, data_by_timeframe
    return data_1m, data_1m


def _max_drawdown(trades: pd.DataFrame) -> float:
    if trades.empty:
        return 0.0
    profits = trades["Profit"].to_numpy(dtype=float)
    equity = np.cumsum(profits)
    peaks = np.maximum.accumulate(np.maximum(equity, 0.0))
    return float(np.max(peaks - equity)) if len(equity) else 0.0


def _pct_delta(old: float, new: float) -> Optional[float]:
    if old == 0:
        return None
    return float((new - old) / abs(old) * 100.0)


def _new_globex_entries(trades: pd.DataFrame) -> int:
    if trades.empty:
        return 0
    entries = pd.DatetimeIndex(trades["EntryTime"])
    if entries.tz is None:
        entries = entries.tz_localize("UTC")
    else:
        entries = entries.tz_convert("UTC")
    entries_et = entries.tz_convert("America/New_York")
    return int(np.count_nonzero((entries_et.hour >= 18) & (entries_et.hour <= 23)))


def _run_cell(
    loader: DataLoader, symbol: str, strategy_name: str, timeframe: str, days: int
) -> Dict[str, Any]:
    strategy = get_strategy(strategy_name)
    params = _default_params(strategy, timeframe)
    data_1m, strategy_data = _load_strategy_data(
        loader, symbol, strategy, timeframe, days
    )
    signals = strategy.generate_signals(strategy_data, params)
    signals, entry_offset_bars = align_signals_to_1m(
        signals, data_1m.index, base_timeframe=timeframe
    )

    tp_ticks = int(params.get("tp_ticks", 40))
    sl_ticks = int(params.get("sl_ticks", 20))
    config = _instrument_config(symbol)
    old = VectorizedBacktester(dict(config, trading_day_entries=False)).run(
        data_1m, signals, tp_ticks, sl_ticks, entry_offset_bars=entry_offset_bars
    )
    new = VectorizedBacktester(dict(config, trading_day_entries=True)).run(
        data_1m, signals, tp_ticks, sl_ticks, entry_offset_bars=entry_offset_bars
    )
    _, new_mask = session_masks(data_1m, trading_day_entries=True)
    # session_masks(False) is intentionally the old, calendar-day mask. The true
    # branch returns its force-exit and entry-block arrays separately but equal today.
    legacy_mask, _ = session_masks(data_1m, trading_day_entries=False)

    trades_old = len(old)
    trades_new = len(new)
    profit_old = float(old["Profit"].sum()) if trades_old else 0.0
    profit_new = float(new["Profit"].sum()) if trades_new else 0.0
    dd_old = _max_drawdown(old)
    dd_new = _max_drawdown(new)
    return {
        "status": "ok",
        "bars": int(len(data_1m)),
        "masked_bars_old": int(np.count_nonzero(legacy_mask)),
        "masked_bars_new": int(np.count_nonzero(new_mask)),
        "trades_old": int(trades_old),
        "trades_new": int(trades_new),
        "trades_delta_pct": _pct_delta(float(trades_old), float(trades_new)),
        "net_profit_old": profit_old,
        "net_profit_new": profit_new,
        "net_profit_delta_pct": _pct_delta(profit_old, profit_new),
        "max_dd_old": dd_old,
        "max_dd_new": dd_new,
        "max_dd_delta_pct": _pct_delta(dd_old, dd_new),
        "new_globex_entry_trades": _new_globex_entries(new),
    }


def _run_cell_with_stored_params(
    loader: DataLoader, symbol: str, strategy_name: str, timeframe: str,
    stored_params: Dict[str, Any], days: int
) -> Dict[str, Any]:
    """Run an exported winner cell with defaults filled but stored values preserved."""
    if not isinstance(stored_params, dict) or not stored_params:
        raise ValueError("cell params must be a non-empty object")
    strategy = get_strategy(strategy_name)
    # A winner can predate a schema addition.  Registered defaults fill only those
    # absent fields; update order makes every stored value authoritative.  The cell's
    # dedicated timeframe field is the panel contract and supplies the effective
    # base_timeframe exactly as _default_params() does in the legacy path.
    params = _default_params(strategy, timeframe)
    params.update(stored_params)
    params["base_timeframe"] = timeframe
    data_1m, strategy_data = _load_strategy_data(
        loader, symbol, strategy, timeframe, days
    )
    signals = strategy.generate_signals(strategy_data, params)
    signals, entry_offset_bars = align_signals_to_1m(
        signals, data_1m.index, base_timeframe=timeframe
    )

    tp_ticks = int(params.get("tp_ticks", 40))
    sl_ticks = int(params.get("sl_ticks", 20))
    config = _instrument_config(symbol)
    old = VectorizedBacktester(dict(config, trading_day_entries=False)).run(
        data_1m, signals, tp_ticks, sl_ticks, entry_offset_bars=entry_offset_bars
    )
    new = VectorizedBacktester(dict(config, trading_day_entries=True)).run(
        data_1m, signals, tp_ticks, sl_ticks, entry_offset_bars=entry_offset_bars
    )
    _, new_mask = session_masks(data_1m, trading_day_entries=True)
    legacy_mask, _ = session_masks(data_1m, trading_day_entries=False)

    trades_old = len(old)
    trades_new = len(new)
    profit_old = float(old["Profit"].sum()) if trades_old else 0.0
    profit_new = float(new["Profit"].sum()) if trades_new else 0.0
    dd_old = _max_drawdown(old)
    dd_new = _max_drawdown(new)
    return {
        "status": "ok",
        "bars": int(len(data_1m)),
        "masked_bars_old": int(np.count_nonzero(legacy_mask)),
        "masked_bars_new": int(np.count_nonzero(new_mask)),
        "trades_old": int(trades_old),
        "trades_new": int(trades_new),
        "trades_delta_pct": _pct_delta(float(trades_old), float(trades_new)),
        "net_profit_old": profit_old,
        "net_profit_new": profit_new,
        "net_profit_delta_pct": _pct_delta(profit_old, profit_new),
        "max_dd_old": dd_old,
        "max_dd_new": dd_new,
        "max_dd_delta_pct": _pct_delta(dd_old, dd_new),
        "new_globex_entry_trades": _new_globex_entries(new),
    }


def _format_pct(value: Optional[float]) -> str:
    return "n/a" if value is None else "%+.2f%%" % value


def _print_summary(cells: Sequence[Dict[str, Any]]) -> None:
    print("instrument strategy       status  old/new trades  old/new profit  trade delta  profit delta")
    for cell in cells:
        label = "%s %-14s" % (cell["instrument"], cell["strategy"])
        if cell["status"] != "ok":
            print("%-25s error   %s" % (label, cell["error"]))
            continue
        print(
            "%-25s ok      %4d/%-4d      %10.2f/%-10.2f  %10s  %11s"
            % (
                label,
                cell["trades_old"],
                cell["trades_new"],
                cell["net_profit_old"],
                cell["net_profit_new"],
                _format_pct(cell["trades_delta_pct"]),
                _format_pct(cell["net_profit_delta_pct"]),
            )
        )


def _distribution(values: Sequence[Optional[float]]) -> Dict[str, Optional[float]]:
    finite = [value for value in values if value is not None and np.isfinite(value)]
    if not finite:
        return {key: None for key in ("min", "p25", "median", "p75", "max")}
    points = np.percentile(np.asarray(finite, dtype=float), [0, 25, 50, 75, 100])
    return dict(zip(("min", "p25", "median", "p75", "max"), map(float, points)))


def _write_markdown(path: Path, report: Dict[str, Any]) -> None:
    cells = report["cells"]
    successful = [cell for cell in cells if cell["status"] == "ok"]
    lines = [
        "# #1388 Session-entry parity panel",
        "",
        "| Instrument | Strategy | Trades old/new | Profit old/new | Trade delta | Profit delta |",
        "|---|---|---:|---:|---:|---:|",
    ]
    for cell in cells:
        if cell["status"] == "ok":
            lines.append(
                "| {instrument} | {strategy} | {trades_old}/{trades_new} | "
                "{net_profit_old:.2f}/{net_profit_new:.2f} | {trades_delta} | {profit_delta} |".format(
                    trades_delta=_format_pct(cell["trades_delta_pct"]),
                    profit_delta=_format_pct(cell["net_profit_delta_pct"]),
                    **cell
                )
            )
        else:
            lines.append("| %s | %s | error | error | error | `%s` |" % (
                cell["instrument"], cell["strategy"], cell["error"].replace("`", "'")))

    lines.extend(["", "## Delta distribution", ""])
    for key in ("trades_delta_pct", "net_profit_delta_pct"):
        distribution = _distribution([cell[key] for cell in successful])
        lines.append("### %s" % key)
        lines.append("min / p25 / median / p75 / max: %s" % " / ".join(
            "n/a" if value is None else "%.2f%%" % value
            for value in distribution.values()
        ))
        lines.append("")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    parser = argparse.ArgumentParser(description="Issue #1388 session-entry parity panel")
    parser.add_argument("--instruments", default="GC,ES,NQ", help="Comma-separated instruments")
    # Names must exist in the strategy REGISTRY (engine/src/strategies/__init__.py),
    # not the archetype vocabulary — an archetype label like "stop_breakout" is not a
    # registered strategy and the panel will report the cell as an error.
    parser.add_argument("--strategies", default="trend_mtf,donchian,orb,mr,session_mom", help="Comma-separated strategies")
    parser.add_argument("--days", type=int, default=365, help="Trailing calendar days")
    parser.add_argument("--timeframe", default="5m", help="Base strategy timeframe")
    parser.add_argument("--out", default="/tmp/1388-parity-panel.json", help="JSON report path")
    parser.add_argument("--markdown", default=None, help="Optional markdown summary path")
    parser.add_argument("--cells-file", default=None,
                        help="#1390 exported cell specification; uses stored winner parameters")
    parser.add_argument("--limit", type=int, default=None,
                        help="Run only the first N --cells-file cells (smoke testing)")
    args = parser.parse_args(raw_argv)
    instruments_supplied = any(
        arg == "--instruments" or arg.startswith("--instruments=") for arg in raw_argv
    )
    strategies_supplied = any(
        arg == "--strategies" or arg.startswith("--strategies=") for arg in raw_argv
    )
    if args.days < 1:
        parser.error("--days must be >= 1")
    if args.cells_file is not None and (instruments_supplied or strategies_supplied):
        parser.error("--cells-file is mutually exclusive with --instruments and --strategies")
    if args.cells_file is None and args.limit is not None:
        parser.error("--limit requires --cells-file")
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be >= 1")
    return args


def _load_exported_cells(path: str) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError("cannot read --cells-file %s: %s" % (path, exc))
    if not isinstance(payload, dict) or not isinstance(payload.get("cells"), list):
        raise ValueError("--cells-file must contain a top-level object with a cells list")
    return payload, payload["cells"]


def _run_exported_cells(args: argparse.Namespace) -> int:
    try:
        source, specs = _load_exported_cells(args.cells_file)
    except ValueError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    if args.limit is not None:
        specs = specs[:args.limit]
    if not specs:
        print("error: --cells-file selected zero cells", file=sys.stderr)
        return 2

    loader = DataLoader()
    cells: List[Dict[str, Any]] = []
    total = len(specs)
    for index, spec in enumerate(specs, start=1):
        # Preserve all exporter fields in the report.  The metrics below are added to
        # this independent dict so the input specification itself is never mutated.
        cell = dict(spec) if isinstance(spec, dict) else {"cell_id": "<invalid-cell>"}
        cell_id = cell.get("cell_id", "<missing-cell_id>")
        try:
            if not isinstance(spec, dict):
                raise ValueError("cell must be an object")
            for key in ("cell_id", "instrument", "strategy", "params", "base_timeframe"):
                if key not in spec:
                    raise ValueError("cell missing required field %s" % key)
            cell.update(_run_cell_with_stored_params(
                loader,
                str(spec["instrument"]),
                str(spec["strategy"]),
                str(spec["base_timeframe"]),
                spec["params"],
                args.days,
            ))
        except Exception as exc:
            cell.update(status="error", error="%s: %s" % (type(exc).__name__, exc))
        print("[%d/%d] %s %s" % (index, total, cell_id, cell["status"]))
        cells.append(cell)

    failed = sum(cell["status"] == "error" for cell in cells)
    report = {
        "issue": source.get("issue", 1390),
        "generated_from": source.get("generated_from"),
        "days": args.days,
        "cells": cells,
        "failed_cells": failed,
        "total_cells": len(cells),
    }
    _print_summary(cells)
    Path(args.out).write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    if args.markdown:
        _write_markdown(Path(args.markdown), report)
    if failed:
        print("PANEL DEGRADED: %d/%d cells failed" % (failed, len(cells)))
    if failed == len(cells):
        return 1
    return 2 if failed else 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)
    if args.cells_file is not None:
        return _run_exported_cells(args)

    # Keep this legacy cross-product branch structurally and behaviorally unchanged.
    try:
        instruments = _csv_values(args.instruments, "--instruments")
        strategies = _csv_values(args.strategies, "--strategies")
    except ValueError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2

    loader = DataLoader()
    cells = []
    for instrument in instruments:
        for strategy in strategies:
            cell = {"instrument": instrument, "strategy": strategy}
            try:
                cell.update(_run_cell(loader, instrument, strategy, args.timeframe, args.days))
            except Exception as exc:
                cell.update(status="error", error="%s: %s" % (type(exc).__name__, exc))
            cells.append(cell)

    failed = sum(cell["status"] == "error" for cell in cells)
    report = {
        "issue": 1388,
        "instruments": instruments,
        "strategies": strategies,
        "days": args.days,
        "timeframe": args.timeframe,
        "cells": cells,
        "failed_cells": failed,
        "total_cells": len(cells),
    }
    _print_summary(cells)
    Path(args.out).write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    if args.markdown:
        _write_markdown(Path(args.markdown), report)
    if failed:
        print("PANEL DEGRADED: %d/%d cells failed" % (failed, len(cells)))
    # Any failed cell is a non-zero exit. A partial panel is NOT a pass: a caller that
    # checks only the exit code would otherwise read "0" and treat an incomplete delta
    # distribution as complete evidence — the exact fail-open the loud banner exists to
    # prevent. 2 = partial, 1 = every cell failed.
    if failed == len(cells):
        return 1
    return 2 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
