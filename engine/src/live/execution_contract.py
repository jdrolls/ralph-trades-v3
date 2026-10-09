"""Issue #1901 part C: the frozen execution contract for a live seat.

A contract is the deterministic, hashable statement of *what a seat executes*:
winner/run identity and parameters, instrument -> live contract mapping,
declared and resolved sizing, bar source/aggregation, session/calendar, order
type and entry timing, bracket rounding, position/reentry behavior and
strategy-native limits (``executable``); the cost/fill identity the winner was
selected under (``cost_model``); and links to other evidence identities such as
the archetype execution fingerprint (``links``).

Three hashes are exposed so that a cost-model update is never confused with an
executable change:

* ``executable_hash`` — only the ``executable`` section;
* ``cost_hash`` — only the ``cost_model`` section;
* ``contract_hash`` — the whole contract (the append-only row identity).

Persistence lives in ``live_strategy_execution_contracts`` (migration
``scripts/migrate_2026-10-09_1901_execution_contracts.sql``). The first row per
seat is the historical reference; mutable current ``winners.parameters`` can
never silently replace it. ``compare_to_first_contract`` reports drift against
that first row.

Writer contract (executor): ``schedule_contract_recording`` is a plain ``def``
that never awaits and never raises. The write runs on a dedicated single
worker thread (not the default executor the order path uses), bounded by
``SET LOCAL statement_timeout/lock_timeout``, single-flight, insert-if-absent.
It is evidence only: nothing here gates, resizes, or alters trading.

Several fields are *declarations* of current live mechanics (bar aggregation,
bracket rounding, contract-mapping rule). They mirror the executor/CrossTrade
code paths cited inline; changing those mechanics requires bumping the
corresponding version string so the contract reflects the change.
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import copy
import datetime as _dt
import hashlib
import json
import logging
import math
import os
import uuid
from types import SimpleNamespace
from collections.abc import Iterable, Mapping
from contextlib import AbstractContextManager, contextmanager
from decimal import Decimal
from typing import Any, Callable, Optional

log = logging.getLogger(__name__)

SCHEMA_VERSION = "live-execution-contract/v1"
SOURCE_EXECUTOR_LOAD = "executor_load"
SOURCE_BACKFILL = "backfill"
RECORDED_BY_EXECUTOR = "engine/src/live/executor.py:load_strategies"

# Declared live mechanics (see module docstring). Each cites its code path.
BAR_FEED = "ibkr"  # src.tradovate.ibkr_feed.IBKRFeed — completed 1m bars only (#243)
BASE_BAR = "1m"
BAR_AGGREGATION = (
    "executor._resample_live_bars_with_coverage(label=left,closed=left)"
    "+filter_selection_eligible+completed_tail(#578)"
)
BAR_AGGREGATION_VERSION = "live-bar-aggregation/v1"
BRACKET_UNIT = "broker_ticks_from_fill"  # CrossTrade take_profit/stop_loss=<N>ticks
BRACKET_TICK_ROUNDING = "int(winner.parameters[tp_ticks|sl_ticks]) truncation toward zero"
LIMIT_PRICE_ROUNDING = "round(round(price/tick_size)*tick_size, 6) half-even"
BRACKET_ROUNDING_VERSION = "bracket-rounding/v1"
QUANTITY_RULE = (
    "contract_size<1 and feed id in MINI_INSTRUMENT_MAP -> mini x round(contract_size*10); "
    "else int(contract_size)"
)
CONTRACT_MAPPING_RULE = (
    "canonical_ibkr_instrument_id(winner.instrument_id) -> MINI_INSTRUMENT_MAP (micro) -> "
    "crosstrade._instrument_for_nt front-month"
)
CONTRACT_MAPPING_VERSION = "instrument_roll_mapping/v1"
REENTRY_RULE = "flat-only re-entry bounded by max_positions and max_entries_per_day"
ORDER_TIF = "day"

_DEFAULT_ORDER_SETTINGS = {
    "ralph_crosstrade_order_format": "atomic",
    "ralph_crosstrade_limit_format_seats": "",
    "ralph_crosstrade_limit_buffer_ticks": 4,
}

# Write bounds. The write is evidence; a slow DB must degrade it, never the loop.
STATEMENT_TIMEOUT = "2s"
LOCK_TIMEOUT = "500ms"
_KILL_SWITCH_ENV = "RALPH_EXECUTION_CONTRACT_RECORDING"


# ---------------------------------------------------------------------------
# Canonical JSON + hashing
# ---------------------------------------------------------------------------


def _norm(value: Any) -> Any:
    """Normalize to a JSON value whose canonical text is representation-free."""
    if value is None or isinstance(value, (bool, str, int)):
        return value
    if isinstance(value, (float, Decimal)):
        number = float(value)
        if not math.isfinite(number):
            return str(value)
        if number == int(number) and abs(number) < 2**53:
            return int(number)
        return number
    if isinstance(value, Mapping):
        return {str(k): _norm(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_norm(v) for v in value]
    if isinstance(value, (set, frozenset)):
        return sorted(_norm(v) for v in value)
    if isinstance(value, _dt.time):
        return value.isoformat()
    if isinstance(value, (_dt.datetime, _dt.date)):
        return value.isoformat()
    if isinstance(value, uuid.UUID):
        return str(value)
    return str(value)


def canonical_json(value: Any) -> str:
    return json.dumps(_norm(value), sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def sha256_identity(value: Any) -> str:
    return "sha256:" + hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def contract_hashes(contract: Mapping[str, Any]) -> dict[str, str]:
    return {
        "contract_hash": sha256_identity(contract),
        "executable_hash": sha256_identity(contract.get("executable")),
        "cost_hash": sha256_identity(contract.get("cost_model")),
    }


# ---------------------------------------------------------------------------
# Pure builder
# ---------------------------------------------------------------------------


def _get(row: Optional[Mapping[str, Any]], key: str, default: Any = None) -> Any:
    if not row:
        return default
    value = row.get(key, default)
    return default if value is None else value


def _int_ticks(params: Mapping[str, Any], key: str) -> int:
    """Mirror executor ``int(strategy.parameters.get(key, 0) or 0)``."""
    try:
        return int(float(params.get(key, 0) or 0))
    except (TypeError, ValueError):
        return 0


def _max_entries_per_day(params: Mapping[str, Any]) -> int:
    """Mirror executor ``_coerce_max_entries_per_day``."""
    try:
        return int(params.get("max_entries_per_day", 10))
    except (TypeError, ValueError):
        return 10


def resolve_entry_order_format(
    strategy_id: int, has_followers: bool, settings: Mapping[str, Any]
) -> str:
    """Mirror ``StrategyExecutor._resolve_crosstrade_order_format`` (parity-tested)."""
    try:
        seats_raw = str(settings.get("ralph_crosstrade_limit_format_seats", "") or "")
        limit_seats = {tok.strip() for tok in seats_raw.split(",") if tok.strip()}
        if str(strategy_id) in limit_seats:
            fmt = "limit"
        else:
            default = str(settings.get("ralph_crosstrade_order_format", "atomic") or "atomic")
            fmt = "limit" if default.strip().lower() == "limit" else "atomic"
        if fmt == "limit" and has_followers:
            return "atomic"
        return fmt
    except Exception:  # noqa: BLE001 - executor fails safe to atomic too
        return "atomic"


def order_settings_from_config() -> dict[str, Any]:
    try:
        from src.config import get_settings

        s = get_settings()
        return {key: getattr(s, key, default) for key, default in _DEFAULT_ORDER_SETTINGS.items()}
    except Exception:  # noqa: BLE001
        return dict(_DEFAULT_ORDER_SETTINGS)


def _strategy_required_timeframes(strategy_type_id: Any) -> Any:
    """Executor-effective timeframes come from the strategy module, not winners."""
    try:
        from src.strategies import get_strategy

        return list(getattr(get_strategy(str(strategy_type_id)), "required_timeframes", ["1m"]))
    except Exception:  # noqa: BLE001
        return "unavailable"


def _session_view(session: Any) -> dict[str, Any]:
    return {
        "timezone": getattr(session, "timezone", None),
        "start": getattr(session, "start_time", None),
        "end": getattr(session, "end_time", None),
        "trading_days": list(getattr(session, "trading_days", None) or []),
        "flatten_minutes_before_close": getattr(session, "flatten_minutes_before_close", None),
        "no_new_entries_minutes": getattr(session, "no_new_entries_minutes", None),
    }


def _orders_view(params: Mapping[str, Any], *, entry_timing_mode: Any, order_format: str,
                 limit_buffer_ticks: Any, tick_size: float) -> dict[str, Any]:
    tp_ticks = _int_ticks(params, "tp_ticks")
    sl_ticks = _int_ticks(params, "sl_ticks")
    if tp_ticks > 0 and sl_ticks > 0:
        entry_order_type = "marketable_limit" if order_format == "limit" else "market"
    else:
        entry_order_type = "market_unbracketed"
    buffer = None
    if entry_order_type == "marketable_limit":
        try:
            buffer = max(0, int(limit_buffer_ticks))
        except (TypeError, ValueError):
            buffer = 4
    return {
        "entry_timing_mode": entry_timing_mode or "signal_close",
        "entry_order_format": order_format,
        "entry_order_type": entry_order_type,
        "limit_buffer_ticks": buffer,
        "tp_ticks": tp_ticks,
        "sl_ticks": sl_ticks,
        "tick_size": tick_size,
    }


def loaded_view_from_strategy(
    strategy: Any, *, broker: str, order_format: str, limit_buffer_ticks: Any,
) -> dict[str, Any]:
    """Immutable snapshot of what the executor ACTUALLY loaded for one seat.

    Called synchronously in ``load_strategies`` from the in-memory LiveStrategy,
    so the recorded contract is the loaded one even if the DB row changes before
    the background write runs. Returns a deep, normalized (JSON-only) copy.
    """
    params = dict(getattr(strategy, "parameters", None) or {})
    contract_size = float(getattr(strategy, "contract_size", None) or 1.0)
    feed = getattr(strategy, "instrument_id", None)
    live_instrument = getattr(strategy, "live_instrument_id", None)
    return _norm({
        "live_strategy_id": int(strategy.id),
        "winner_id": getattr(strategy, "winner_id", None),
        "winner_name": getattr(strategy, "winner_name", None),
        "strategy_type_id": getattr(strategy, "strategy_type_id", None),
        "parameters": params,
        "required_timeframes": _strategy_required_timeframes(getattr(strategy, "strategy_type_id", None)),
        "assignment": {
            "sim_account_id": getattr(strategy, "sim_account_id", None),
            "broker_account_name": getattr(strategy, "broker_account_name", None),
            "role": getattr(strategy, "role", None),
            "executor_revision": getattr(strategy, "executor_revision", None) or "stable",
            "broker": broker,
        },
        "instrument": {
            "winner_instrument_id": getattr(strategy, "winner_instrument_id", None) or feed,
            "feed_instrument_id": feed,
            "live_instrument_id": live_instrument or feed,
            "mini_translated": live_instrument is not None,
            "point_value": getattr(strategy, "point_value", None),
        },
        "sizing": {
            "declared_contract_size": contract_size,
            "resolved_quantity": getattr(strategy, "live_quantity", None) or int(contract_size),
        },
        "session": _session_view(getattr(strategy, "session", None)),
        "orders": _orders_view(
            params, entry_timing_mode=getattr(strategy, "entry_timing_mode", None),
            order_format=order_format, limit_buffer_ticks=limit_buffer_ticks,
            tick_size=float(getattr(strategy, "tick_size", 0.0) or 0.0)),
        "position": {
            "max_positions": getattr(strategy, "max_positions", None),
            "max_entries_per_day": getattr(strategy, "max_entries_per_day", None),
        },
        "limits": {
            "daily_loss_limit": getattr(strategy, "daily_loss_limit", None),
            "max_drawdown": getattr(strategy, "max_drawdown", None),
        },
        "configuration_fingerprint": getattr(strategy, "configuration_fingerprint", None) or None,
    })


def resolve_loaded_view(
    live_strategy_row: Mapping[str, Any],
    winner_row: Mapping[str, Any],
    instrument_config: Mapping[str, Any],
    *,
    mini_instrument_config: Optional[Mapping[str, Any]] = None,
    has_followers: bool = False,
    broker: str = "crosstrade",
    order_settings: Optional[Mapping[str, Any]] = None,
    configuration_fingerprint: Optional[str] = None,
) -> dict[str, Any]:
    """The view ``executor.load_strategies`` would load from these DB rows.

    Mirrors the executor's hydration (parity-tested against
    ``loaded_view_from_strategy``); used by backfill and the drift report.
    """
    from src.config import MINI_INSTRUMENT_MAP
    from src.live.session import get_session_config
    from src.tradovate.instrument_identity import canonical_ibkr_instrument_id

    settings = dict(_DEFAULT_ORDER_SETTINGS)
    settings.update(order_settings or {})
    ls, w = live_strategy_row, winner_row
    params = w.get("parameters") or {}
    if isinstance(params, str):
        params = json.loads(params)
    winner_instrument_id = w.get("instrument_id")
    feed = canonical_ibkr_instrument_id(winner_instrument_id)
    contract_size = float(ls.get("contract_size") or 1.0)
    point_value = float(_get(instrument_config, "point_value", 20.0) or 20.0)
    tick_size = float(_get(instrument_config, "tick_value", 12.5) or 12.5) / point_value
    live_instrument = None
    quantity = int(contract_size)
    if contract_size < 1.0 and feed in MINI_INSTRUMENT_MAP:
        live_instrument = MINI_INSTRUMENT_MAP[feed]
        quantity = int(round(contract_size * 10))
        if mini_instrument_config and mini_instrument_config.get("point_value"):
            point_value = float(mini_instrument_config["point_value"])
            tick_size = float(mini_instrument_config.get("tick_value") or 1.25) / point_value
    strategy = SimpleNamespace(
        id=int(ls["id"]),
        winner_id=w.get("id") or ls.get("winner_id"),
        winner_name=w.get("name") or "",
        strategy_type_id=w.get("strategy_type_id"),
        parameters=params,
        sim_account_id=ls.get("sim_account_id"),
        broker_account_name=ls.get("broker_account_name") or "",
        role=ls.get("role") if ls.get("role") in ("live", "bench", "test") else "",
        executor_revision=(ls.get("executor_revision")
                           if ls.get("executor_revision") in ("stable", "canary") else "stable"),
        winner_instrument_id=winner_instrument_id,
        instrument_id=feed,
        live_instrument_id=live_instrument,
        point_value=point_value,
        contract_size=contract_size,
        live_quantity=quantity if live_instrument else None,
        session=get_session_config(
            session_start=ls.get("session_start"), session_end=ls.get("session_end"),
            trading_days=ls.get("trading_days"), instrument=winner_instrument_id),
        entry_timing_mode=ls.get("entry_timing_mode") or "signal_close",
        tick_size=tick_size,
        max_positions=ls.get("max_positions"),
        max_entries_per_day=_max_entries_per_day(params),
        daily_loss_limit=(float(ls["daily_loss_limit"])
                          if ls.get("daily_loss_limit") is not None else None),
        max_drawdown=float(ls["max_drawdown"]) if ls.get("max_drawdown") is not None else None,
        configuration_fingerprint=configuration_fingerprint,
    )
    return loaded_view_from_strategy(
        strategy, broker=broker,
        order_format=resolve_entry_order_format(strategy.id, has_followers, settings),
        limit_buffer_ticks=settings.get("ralph_crosstrade_limit_buffer_ticks", 4),
    )


def build_execution_contract(
    loaded_view: Mapping[str, Any],
    winner_row: Mapping[str, Any],
    instrument_config: Mapping[str, Any],
    *,
    run_row: Optional[Mapping[str, Any]] = None,
    archetype_row: Optional[Mapping[str, Any]] = None,
    live_strategy_row: Optional[Mapping[str, Any]] = None,
) -> dict[str, Any]:
    """Compose the frozen contract. Pure and deterministic; no I/O.

    ``executable`` behavior comes ONLY from ``loaded_view`` (what the executor
    loaded). ``winner_row``/``run_row`` contribute selection provenance,
    ``instrument_config`` the cost economics, ``archetype_row`` the links.
    """
    from src.utils.trading_calendar import TRADING_SESSION_CALENDAR_VERSION

    view = _norm(loaded_view)
    w = winner_row or {}
    run = run_row or None
    params = view.get("parameters") or {}
    run_execution_contract = _get(run, "execution_contract")
    if isinstance(run_execution_contract, str):
        run_execution_contract = json.loads(run_execution_contract)
    orders = dict(view["orders"])
    bracket = {
        "tp_ticks": orders.pop("tp_ticks"),
        "sl_ticks": orders.pop("sl_ticks"),
        "tick_size": orders.pop("tick_size"),
        "unit": BRACKET_UNIT,
        "tick_rounding": BRACKET_TICK_ROUNDING,
        "limit_price_rounding": LIMIT_PRICE_ROUNDING,
        "rounding_version": BRACKET_ROUNDING_VERSION,
    }
    executable = {
        "strategy": {
            "winner_id": view.get("winner_id"),
            "winner_name": view.get("winner_name"),
            "strategy_type_id": view.get("strategy_type_id"),
            "parameters": params,
            "source": {
                "run_id": _norm(w.get("run_id")),
                "refined_run_id": _norm(w.get("refined_run_id")),
                "run_found": run is not None,
                "code_revision": _get(run, "code_revision"),
                "dataset_hash": _get(run, "dataset_hash"),
                "engine_version": _get(run, "engine_version"),
                "rule_version": w.get("rule_version"),
                "selection_base_timeframe": w.get("base_timeframe"),
                "selection_required_timeframes": list(w.get("required_timeframes") or []),
            },
        },
        "assignment": view["assignment"],
        "instrument": {
            **view["instrument"],
            "selection_source_contract_policy": _get(run, "source_contract_policy"),
            "mapping_rule": CONTRACT_MAPPING_RULE,
            "mapping_version": CONTRACT_MAPPING_VERSION,
        },
        "sizing": {
            **view["sizing"],
            "winner_contract_size": w.get("contract_size"),
            "quantity_rule": QUANTITY_RULE,
        },
        "bars": {
            "feed": BAR_FEED,
            "base_bar": BASE_BAR,
            # Executor-effective: strategy.parameters["base_timeframe"] (default 1m).
            "base_timeframe": params.get("base_timeframe", "1m"),
            "required_timeframes": view.get("required_timeframes"),
            "aggregation": BAR_AGGREGATION,
            "aggregation_version": BAR_AGGREGATION_VERSION,
        },
        "session": {
            **view["session"],
            "best_session": w.get("best_session"),
            "session_selected_window": w.get("session_selected_window"),
            "calendar": {
                "live": TRADING_SESSION_CALENDAR_VERSION,
                "selection": _get(run, "calendar_version"),
            },
        },
        "orders": {**orders, "tif": ORDER_TIF, "bracket": bracket},
        "position": {**view["position"], "reentry": REENTRY_RULE},
        "limits": view["limits"],
    }
    cost_model = {
        "selection_execution_contract": run_execution_contract,
        "selection_execution_contract_hash": _get(run_execution_contract, "identity_hash")
        if isinstance(run_execution_contract, Mapping) else None,
        "selection_fill_model_version": _get(run, "fill_model_version"),
        "winner_evaluation": {
            "edge_fill_model": w.get("edge_fill_model"),
            "edge_gate_version": w.get("edge_gate_version"),
            "metric_version": w.get("metric_version"),
            "metrics_entry_model": w.get("metrics_entry_model"),
        },
        "instrument_economics": {
            "fee": _get(instrument_config, "fee"),
            "slippage_ticks": _get(instrument_config, "slippage_ticks"),
            "slippage_pessimistic_ticks": _get(instrument_config, "slippage_pessimistic_ticks"),
        },
    }
    links = {
        "archetype": {
            "archetype_key": _get(archetype_row, "archetype_key",
                                  (live_strategy_row or {}).get("archetype_key")),
            "execution_fingerprint": _get(archetype_row, "execution_fingerprint"),
            "key_schema_version": _get(archetype_row, "key_schema_version"),
            "fingerprint_schema_version": _get(archetype_row, "fingerprint_schema_version"),
        },
    }
    return _norm({
        "schema": SCHEMA_VERSION,
        "live_strategy_id": int(view["live_strategy_id"]),
        "executable": executable,
        "cost_model": cost_model,
        "links": links,
    })


def view_from_inputs(
    inputs: Mapping[str, Any], *, broker: str = "crosstrade",
    order_settings: Optional[Mapping[str, Any]] = None,
) -> dict[str, Any]:
    return resolve_loaded_view(
        inputs["live_strategy"], inputs["winner"], inputs["instrument"],
        mini_instrument_config=inputs.get("mini_instrument"),
        has_followers=bool(inputs.get("has_followers")),
        broker=broker, order_settings=order_settings,
        configuration_fingerprint=inputs.get("configuration_fingerprint"),
    )


def contract_from_inputs(inputs: Mapping[str, Any], loaded_view: Mapping[str, Any]) -> dict[str, Any]:
    return build_execution_contract(
        loaded_view, inputs["winner"], inputs["instrument"],
        run_row=inputs.get("run"), archetype_row=inputs.get("archetype"),
        live_strategy_row=inputs.get("live_strategy"),
    )


def build_from_inputs(
    inputs: Mapping[str, Any], *, broker: str = "crosstrade",
    order_settings: Optional[Mapping[str, Any]] = None,
) -> dict[str, Any]:
    """DB-only path (backfill/report): resolve the loaded view, then compose."""
    return contract_from_inputs(
        inputs, view_from_inputs(inputs, broker=broker, order_settings=order_settings))


def snapshot_matches_db(loaded_view: Mapping[str, Any], inputs: Mapping[str, Any]) -> bool:
    """Guard for the async writer: the winner/assignment the provenance is read
    from must still be the one that was loaded. Otherwise skip; the executor
    reloads on that change and records the new contract then."""
    view = _norm(loaded_view)
    winner = inputs.get("winner") or {}
    params = winner.get("parameters") or {}
    if isinstance(params, str):
        params = json.loads(params)
    if _norm(winner.get("id")) != view.get("winner_id"):
        return False
    if canonical_json(params) != canonical_json(view.get("parameters") or {}):
        return False
    loaded_fp = view.get("configuration_fingerprint")
    db_fp = inputs.get("configuration_fingerprint")
    if loaded_fp and db_fp and loaded_fp != db_fp:
        return False
    return True


# ---------------------------------------------------------------------------
# Drift comparison (pure)
# ---------------------------------------------------------------------------


class _Missing:
    """Sentinel: an absent key is distinct from an explicit null."""

    def __repr__(self) -> str:
        return "<missing>"


MISSING = _Missing()


def _flatten(value: Any, prefix: str = "") -> dict[str, Any]:
    if isinstance(value, Mapping) and value:
        out: dict[str, Any] = {}
        for key, sub in value.items():
            out.update(_flatten(sub, f"{prefix}.{key}" if prefix else str(key)))
        return out
    return {prefix: value}


def _report_value(value: Any) -> Any:
    return "<missing>" if value is MISSING else value


def diff_contracts(reference: Mapping[str, Any], candidate: Mapping[str, Any]) -> dict[str, list]:
    result: dict[str, list] = {}
    for section in ("executable", "cost_model", "links"):
        ref = _flatten(_norm(reference.get(section, {})))
        cur = _flatten(_norm(candidate.get(section, {})))
        changes = []
        for path in sorted(set(ref) | set(cur)):
            before, after = ref.get(path, MISSING), cur.get(path, MISSING)
            if before is MISSING and after is MISSING:
                continue
            if before is MISSING or after is MISSING or canonical_json(before) != canonical_json(after):
                changes.append({"path": path, "reference": _report_value(before),
                                "current": _report_value(after)})
        result[section] = changes
    ref_schema = reference.get("schema", MISSING)
    cur_schema = candidate.get("schema", MISSING)
    result["schema"] = (
        [] if ref_schema is not MISSING and cur_schema is not MISSING and ref_schema == cur_schema
        else [{"path": "schema", "reference": _report_value(ref_schema),
               "current": _report_value(cur_schema)}]
    )
    return result


# Executable-section paths read from winners columns that the #1901 frozen-
# winner trigger deliberately leaves writable (research re-rank by
# session_grid_score, refinement provenance link). The executor never loads
# them, so a change confined to them is provenance, not executable drift.
PERMITTED_PROVENANCE_PATHS = frozenset({
    "session.best_session",
    "session.session_selected_window",
    "strategy.source.refined_run_id",
})


def classify_drift(diff: Optional[Mapping[str, list]]) -> str:
    if diff is None:
        return "no_contract"
    executable = diff.get("executable") or []
    provenance = [c for c in executable if c.get("path") in PERMITTED_PROVENANCE_PATHS]
    if diff.get("schema") or len(provenance) != len(executable):
        return "executable_drift"
    if diff.get("cost_model"):
        return "cost_only_drift"
    if provenance:
        return "provenance_only_drift"
    if diff.get("links"):
        return "link_only_drift"
    return "match"


# ---------------------------------------------------------------------------
# DB loader (read-only)
# ---------------------------------------------------------------------------

LOADER_SQL = """
SELECT ls.id AS ls_id, ls.winner_id AS ls_winner_id, ls.sim_account_id AS ls_sim_account_id,
       ls.role AS ls_role, ls.contract_size AS ls_contract_size,
       ls.max_positions AS ls_max_positions, ls.daily_loss_limit AS ls_daily_loss_limit,
       ls.max_drawdown AS ls_max_drawdown, ls.session_start AS ls_session_start,
       ls.session_end AS ls_session_end, ls.trading_days AS ls_trading_days,
       ls.entry_timing_mode AS ls_entry_timing_mode, ls.executor_revision AS ls_executor_revision,
       ls.archetype_key AS ls_archetype_key,
       COALESCE(sa.broker_account_name, sa.name) AS ls_broker_account_name,
       w.id AS w_id, w.name AS w_name, w.strategy_type_id AS w_strategy_type_id,
       w.instrument_id AS w_instrument_id, w.parameters AS w_parameters, w.run_id AS w_run_id,
       w.refined_run_id AS w_refined_run_id, w.base_timeframe AS w_base_timeframe,
       w.required_timeframes AS w_required_timeframes, w.best_session AS w_best_session,
       w.session_selected_window AS w_session_selected_window,
       w.contract_size AS w_contract_size, w.rule_version AS w_rule_version,
       w.edge_fill_model AS w_edge_fill_model, w.edge_gate_version AS w_edge_gate_version,
       w.metric_version AS w_metric_version, w.metrics_entry_model AS w_metrics_entry_model,
       i.id AS i_id, i.point_value AS i_point_value, i.tick_value AS i_tick_value, i.fee AS i_fee,
       i.slippage_ticks AS i_slippage_ticks,
       i.slippage_pessimistic_ticks AS i_slippage_pessimistic_ticks,
       r.id AS r_id, r.code_revision AS r_code_revision, r.dataset_hash AS r_dataset_hash,
       r.engine_version AS r_engine_version, r.calendar_version AS r_calendar_version,
       r.fill_model_version AS r_fill_model_version,
       r.source_contract_policy AS r_source_contract_policy,
       r.provenance -> 'execution_contract' AS r_execution_contract,
       av.archetype_key AS av_archetype_key, av.execution_fingerprint AS av_execution_fingerprint,
       av.key_schema_version AS av_key_schema_version,
       av.fingerprint_schema_version AS av_fingerprint_schema_version,
       EXISTS (
           SELECT 1 FROM prop_farm_accounts pfa
           WHERE pfa.sim_account_id = ls.sim_account_id
             AND pfa.account_name IS NOT NULL
             AND pfa.status IN ('eval', 'eval_passed', 'pa_pending',
                                'pa_active', 'funded', 'payout_received')
       ) AS has_followers
  FROM live_strategies ls
  JOIN winners w ON w.id = ls.winner_id
  JOIN instruments i ON i.id = w.instrument_id
  LEFT JOIN sim_accounts sa ON sa.id = ls.sim_account_id
  LEFT JOIN runs r ON r.id = w.run_id
  LEFT JOIN archetype_verdicts av ON av.archetype_key = ls.archetype_key
 WHERE (CAST(:all_ids AS boolean) OR ls.id = ANY(CAST(:ids AS integer[])))
   AND (NOT CAST(:enabled_only AS boolean) OR ls.is_enabled = TRUE)
 ORDER BY ls.id
"""


def _row_dict(row: Any) -> dict[str, Any]:
    mapping = getattr(row, "_mapping", row)
    return dict(mapping)


def _prefixed(row: Mapping[str, Any], prefix: str) -> dict[str, Any]:
    return {k[len(prefix):]: v for k, v in row.items() if k.startswith(prefix)}


def _config_fingerprints(db, ids: list[int]) -> dict[int, Optional[str]]:
    from sqlalchemy import text

    present = db.execute(text(
        "SELECT to_regprocedure('live_strategy_configuration_fingerprint(integer,jsonb)') IS NOT NULL"
    )).scalar()
    if present is not True or not ids:
        return {}
    rows = db.execute(text(
        "SELECT id, live_strategy_configuration_fingerprint(id) AS fp "
        "FROM live_strategies WHERE id = ANY(CAST(:ids AS integer[]))"
    ), {"ids": ids}).fetchall()
    return {int(_row_dict(r)["id"]): _row_dict(r)["fp"] for r in rows}


def load_contract_inputs(
    db, live_strategy_ids: Optional[Iterable[int]] = None, *, enabled_only: bool = True,
) -> list[dict[str, Any]]:
    """Read every input the builder needs for the given seats (read-only)."""
    from sqlalchemy import text

    from src.config import MINI_INSTRUMENT_MAP
    from src.tradovate.instrument_identity import canonical_ibkr_instrument_id

    ids = [int(i) for i in live_strategy_ids] if live_strategy_ids is not None else []
    rows = [
        _row_dict(r) for r in db.execute(text(LOADER_SQL), {
            "all_ids": live_strategy_ids is None, "ids": ids, "enabled_only": enabled_only,
        }).fetchall()
    ]
    mini_ids = sorted({
        MINI_INSTRUMENT_MAP[canonical_ibkr_instrument_id(r["w_instrument_id"])]
        for r in rows
        if canonical_ibkr_instrument_id(r["w_instrument_id"]) in MINI_INSTRUMENT_MAP
    })
    minis: dict[str, dict[str, Any]] = {}
    if mini_ids:
        for m in db.execute(text(
            "SELECT id, point_value, tick_value FROM instruments WHERE id = ANY(CAST(:ids AS text[]))"
        ), {"ids": mini_ids}).fetchall():
            m = _row_dict(m)
            minis[m["id"]] = m
    fingerprints = _config_fingerprints(db, [int(r["ls_id"]) for r in rows])

    inputs = []
    for row in rows:
        ls = _prefixed(row, "ls_")
        winner = _prefixed(row, "w_")
        run = _prefixed(row, "r_") if row.get("r_id") is not None else None
        archetype = _prefixed(row, "av_") if row.get("av_archetype_key") is not None else None
        feed = canonical_ibkr_instrument_id(winner["instrument_id"])
        inputs.append({
            "live_strategy": ls,
            "winner": winner,
            "instrument": _prefixed(row, "i_"),
            "mini_instrument": minis.get(MINI_INSTRUMENT_MAP.get(feed, "")),
            "run": run,
            "archetype": archetype,
            "has_followers": bool(row.get("has_followers")),
            "configuration_fingerprint": fingerprints.get(int(ls["id"])),
        })
    return inputs


# ---------------------------------------------------------------------------
# Append-only writer
# ---------------------------------------------------------------------------

_INSERT_SQL = """
INSERT INTO live_strategy_execution_contracts
    (live_strategy_id, schema_version, contract_hash, executable_hash, cost_hash,
     contract, source, recorded_by, configuration_fingerprint, winner_id)
VALUES (:live_strategy_id, :schema_version, :contract_hash, :executable_hash, :cost_hash,
        CAST(:contract AS jsonb), :source, :recorded_by, :configuration_fingerprint,
        CAST(:winner_id AS uuid))
ON CONFLICT (live_strategy_id, contract_hash) DO NOTHING
"""


def _table_present(db) -> bool:
    from sqlalchemy import text

    return db.execute(text(
        "SELECT to_regclass('live_strategy_execution_contracts') IS NOT NULL"
    )).scalar() is True


def _insert_one(db, contract: Mapping[str, Any], *, source: str, recorded_by: str,
                configuration_fingerprint: Optional[str]) -> int:
    from sqlalchemy import text

    hashes = contract_hashes(contract)
    result = db.execute(text(_INSERT_SQL), {
        "live_strategy_id": contract["live_strategy_id"],
        "schema_version": SCHEMA_VERSION,
        **hashes,
        "contract": canonical_json(contract),
        "source": source,
        "recorded_by": recorded_by,
        "configuration_fingerprint": configuration_fingerprint,
        "winner_id": contract["executable"]["strategy"]["winner_id"],
    })
    return int(getattr(result, "rowcount", 0) or 0)


def insert_contracts(db, inputs: list[dict[str, Any]], *, source: str, recorded_by: str,
                     broker: str, order_settings: Mapping[str, Any]) -> int:
    """DB-only path (backfill): resolve each seat's view from the DB rows."""
    inserted = 0
    for item in inputs:
        contract = build_from_inputs(item, broker=broker, order_settings=order_settings)
        inserted += _insert_one(db, contract, source=source, recorded_by=recorded_by,
                                configuration_fingerprint=item.get("configuration_fingerprint"))
    return inserted


# ---------------------------------------------------------------------------
# Isolated writer connection (never the trading pool)
# ---------------------------------------------------------------------------

WRITER_CONNECT_TIMEOUT_SECONDS = 3
_writer_engine_obj = None


def _writer_engine():
    """A dedicated NullPool engine: one short-lived connection per write, never
    a checkout from ``src.database.connection.sync_engine`` (pool_size=3), so an
    evidence write can never starve the event loop's synchronous DB access."""
    global _writer_engine_obj
    if _writer_engine_obj is None:
        from sqlalchemy import create_engine
        from sqlalchemy.pool import NullPool

        from src.config import get_settings

        _writer_engine_obj = create_engine(
            get_settings().database_url,
            poolclass=NullPool,
            connect_args={"connect_timeout": WRITER_CONNECT_TIMEOUT_SECONDS,
                          "application_name": "ralph-execution-contract-writer"},
        )
    return _writer_engine_obj


@contextmanager
def _default_session_factory(statement_timeout: str = STATEMENT_TIMEOUT,
                             lock_timeout: str = LOCK_TIMEOUT):
    from sqlalchemy.orm import Session

    from src.database.connection import apply_hot_path_timeouts

    with Session(_writer_engine()) as session, session.begin():
        apply_hot_path_timeouts(session, statement_timeout, lock_timeout)
        yield session


def record_contracts_sync(
    loaded_views: Iterable[Mapping[str, Any]], *, source: str = SOURCE_EXECUTOR_LOAD,
    recorded_by: str = RECORDED_BY_EXECUTOR,
    session_factory: Optional[Callable[..., AbstractContextManager]] = None,
) -> Optional[int]:
    """Best-effort bounded write of contracts for frozen executor-loaded views.

    Executable fields come only from ``loaded_views`` (captured synchronously at
    load). The DB is read only for provenance/cost/links, and a seat whose
    winner/assignment changed since load is skipped (see ``snapshot_matches_db``).
    Returns inserted count, 0 if the table is absent, None on any failure.
    Never raises.
    """
    views = [dict(v) for v in loaded_views]
    try:
        if not views:
            return 0
        factory = session_factory or _default_session_factory
        inserted = stale = 0
        with factory(statement_timeout=STATEMENT_TIMEOUT, lock_timeout=LOCK_TIMEOUT) as db:
            if not _table_present(db):
                return 0
            ids = [int(v["live_strategy_id"]) for v in views]
            inputs = {int(i["live_strategy"]["id"]): i
                      for i in load_contract_inputs(db, ids, enabled_only=False)}
            built: list[tuple[int, dict[str, Any]]] = []
            for view in views:
                item = inputs.get(int(view["live_strategy_id"]))
                if item is None:
                    stale += 1
                    continue
                if not snapshot_matches_db(view, item):
                    stale += 1
                    try:
                        # Executable fields come only from the loaded view, so
                        # the drift check stays valid for a stale snapshot.
                        built.append((int(view["live_strategy_id"]),
                                      contract_from_inputs(item, view)))
                    except Exception:  # noqa: BLE001 - never blocks the write
                        pass
                    continue
                contract = contract_from_inputs(item, view)
                built.append((int(view["live_strategy_id"]), contract))
                inserted += _insert_one(
                    db, contract, source=source,
                    recorded_by=recorded_by,
                    configuration_fingerprint=view.get("configuration_fingerprint"))
            # #1901 GAP-1: observational check against the seat's FIRST
            # contract (the frozen reference). Log-only; no gating.
            if built:
                warn_frozen_contract_drift(
                    _read_first_contracts_isolated(db, [sid for sid, _ in built]), built)
        if stale:
            log.info("execution_contracts_snapshot_stale: skipped=%d (recorded at next reload)", stale)
        if inserted:
            log.info("execution_contracts_recorded: inserted=%d seats=%d", inserted, len(views))
        return inserted
    except Exception as exc:  # noqa: BLE001 - evidence write must never propagate
        log.warning("execution_contracts_record_failed: seats=%d error=%s: %s",
                    len(views), type(exc).__name__, str(exc)[:200])
        return None


_pool: Optional[concurrent.futures.ThreadPoolExecutor] = None
_inflight: Optional[asyncio.Future] = None


def _executor_pool() -> concurrent.futures.ThreadPoolExecutor:
    """Dedicated single thread: never competes with the order path's
    default-executor ``asyncio.to_thread`` workers."""
    global _pool
    if _pool is None:
        _pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="execution-contract")
    return _pool


def recording_enabled() -> bool:
    """Kill switch: ``RALPH_EXECUTION_CONTRACT_RECORDING=0|false|off|no`` disables
    the writer. Checked by the executor BEFORE any snapshot work."""
    try:
        return os.environ.get(_KILL_SWITCH_ENV, "1").strip().lower() not in {"0", "false", "off", "no"}
    except Exception:  # noqa: BLE001
        return False


def schedule_contract_recording(loaded_views: Iterable[Mapping[str, Any]]) -> bool:
    """Schedule the write off the event loop. Never awaits, never raises.

    ``loaded_views`` must be the frozen ``loaded_view_from_strategy`` snapshots;
    they are deep-copied here so later in-memory mutation cannot leak in.
    Returns True when scheduled; False when disabled, no loop is running, a
    previous write is still in flight (single-flight: the next load retries),
    or scheduling itself failed.
    """
    global _inflight
    try:
        if not recording_enabled():
            return False
        loop = asyncio.get_running_loop()
    except Exception:  # noqa: BLE001 - includes RuntimeError (no running loop)
        return False
    try:
        if _inflight is not None and not _inflight.done():
            log.info("execution_contracts_record_skipped: previous write still in flight")
            return False
        frozen = copy.deepcopy([dict(v) for v in loaded_views])
        future = loop.run_in_executor(_executor_pool(), lambda: record_contracts_sync(frozen))
        future.add_done_callback(_consume_result)
        _inflight = future
        return True
    except Exception as exc:  # noqa: BLE001
        log.warning("execution_contracts_schedule_failed: error=%s", type(exc).__name__)
        return False


def _consume_result(future: asyncio.Future) -> None:
    try:
        if not future.cancelled():
            future.exception()
    except Exception:  # noqa: BLE001
        pass


async def wait_for_pending_recording(timeout: float) -> None:
    """Test/shutdown helper: wait (bounded) for an in-flight write."""
    future = _inflight
    if future is None or future.done():
        return
    try:
        await asyncio.wait_for(asyncio.shield(future), timeout)
    except Exception:  # noqa: BLE001
        pass


# ---------------------------------------------------------------------------
# Read-only comparison + backfill planning
# ---------------------------------------------------------------------------

_ROW_COLUMNS = ("id, contract_hash, executable_hash, cost_hash, contract, source, "
                "recorded_by, recorded_at")


def _summary(row: Optional[Mapping[str, Any]]) -> Optional[dict[str, Any]]:
    if row is None:
        return None
    return {k: _norm(row[k]) for k in ("id", "contract_hash", "executable_hash", "cost_hash",
                                        "source", "recorded_by", "recorded_at")}


def compare_to_first_contract(
    db, live_strategy_id: int, *, broker: str = "crosstrade",
    order_settings: Optional[Mapping[str, Any]] = None,
) -> dict[str, Any]:
    """Drift between the FIRST recorded contract and the contract the current DB
    state would produce. Read-only."""
    from sqlalchemy import text

    settings = order_settings if order_settings is not None else order_settings_from_config()
    sid = int(live_strategy_id)
    first = db.execute(text(
        f"SELECT {_ROW_COLUMNS} FROM live_strategy_execution_contracts "
        "WHERE live_strategy_id = :sid ORDER BY recorded_at, id LIMIT 1"), {"sid": sid}).fetchone()
    latest = db.execute(text(
        f"SELECT {_ROW_COLUMNS} FROM live_strategy_execution_contracts "
        "WHERE live_strategy_id = :sid ORDER BY recorded_at DESC, id DESC LIMIT 1"),
        {"sid": sid}).fetchone()
    count = db.execute(text(
        "SELECT count(*) FROM live_strategy_execution_contracts WHERE live_strategy_id = :sid"),
        {"sid": sid}).scalar()
    first = _row_dict(first) if first is not None else None
    latest = _row_dict(latest) if latest is not None else None

    inputs = load_contract_inputs(db, [sid], enabled_only=False)
    current = build_from_inputs(inputs[0], broker=broker, order_settings=settings) if inputs else None
    current_summary = {"available": current is not None}
    if current is not None:
        current_summary.update(contract_hashes(current))

    diff = None
    if first is not None and current is not None:
        reference = first["contract"]
        if isinstance(reference, str):
            reference = json.loads(reference)
        diff = diff_contracts(reference, current)
    status = classify_drift(diff)
    if first is not None and current is None:
        status = "current_unavailable"
    return {
        "live_strategy_id": sid,
        "status": status,
        "recorded_count": int(count or 0),
        "first": _summary(first),
        "latest": _summary(latest),
        "current": current_summary,
        "drift": diff,
    }


FIRST_CONTRACTS_SQL = """
SELECT DISTINCT ON (live_strategy_id)
       live_strategy_id, id, contract_hash, executable_hash, cost_hash, contract,
       source, recorded_by, recorded_at
  FROM live_strategy_execution_contracts
 WHERE live_strategy_id = ANY(CAST(:ids AS integer[]))
 ORDER BY live_strategy_id, recorded_at, id
"""


def load_first_contracts(db, live_strategy_ids: Iterable[int]) -> dict[int, dict[str, Any]]:
    """The FIRST persisted contract per seat — the frozen historical reference.

    Read-only. Returns ``{live_strategy_id: row}`` where ``row["contract"]`` is
    the decoded contract dict; seats with no row are absent. Returns ``{}`` when
    the table does not exist yet. Raises on DB errors (callers decide how to
    degrade).
    """
    from sqlalchemy import text

    ids = sorted({int(i) for i in live_strategy_ids})
    if not ids or not _table_present(db):
        return {}
    out: dict[int, dict[str, Any]] = {}
    for raw in db.execute(text(FIRST_CONTRACTS_SQL), {"ids": ids}).fetchall():
        row = _row_dict(raw)
        contract = row.get("contract")
        if isinstance(contract, str):
            contract = json.loads(contract)
        row["contract"] = contract
        out[int(row["live_strategy_id"])] = row
    return out


# Executable paths that are selection PROVENANCE read from mutable winner
# metadata (research re-rank / refinement links), not behavior the executor
# loads. A change there is not a change in what the seat trades.
_PROVENANCE_PREFIXES = (
    "strategy.source.",
    "instrument.selection_source_contract_policy",
    "sizing.winner_contract_size",
    "session.best_session",
    "session.session_selected_window",
    "session.calendar.selection",
)
# Seat assignment (role, broker account, canary revision) is seat routing, not
# the strategy; it is reported by compare_to_first_contract, not here.
_ASSIGNMENT_PREFIX = "assignment."


def executable_behavior_drift(
    reference: Mapping[str, Any], candidate: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Executable-section differences that change WHAT the seat trades.

    Pure. Drops provenance-only and assignment paths from
    ``diff_contracts(...)["executable"]``; a schema change counts as drift.
    """
    diff = diff_contracts(reference, candidate)
    changes = [
        change for change in diff["executable"]
        if not change["path"].startswith(_ASSIGNMENT_PREFIX)
        and not any(change["path"] == p or change["path"].startswith(p)
                    for p in _PROVENANCE_PREFIXES)
    ]
    return list(diff["schema"]) + changes


_drift_warned: set[tuple[int, str]] = set()


def warn_frozen_contract_drift(
    firsts: Mapping[int, Mapping[str, Any]], built: Iterable[tuple[int, Mapping[str, Any]]],
) -> int:
    """Log ``frozen_contract_executable_drift`` once per (seat, executable_hash)
    when the loaded contract differs from the seat's FIRST recorded contract.

    Pure apart from logging: never gates, never raises, never writes.
    """
    warned = 0
    try:
        for sid, contract in built:
            first = firsts.get(sid)
            if first is None or not isinstance(first.get("contract"), Mapping):
                continue
            drift = executable_behavior_drift(first["contract"], contract)
            if not drift:
                continue
            key = (int(sid), contract_hashes(contract)["executable_hash"])
            if key in _drift_warned:
                continue
            _drift_warned.add(key)
            warned += 1
            log.warning(
                "frozen_contract_executable_drift: live_strategy_id=%d first_contract_id=%s "
                "first_executable_hash=%s loaded_executable_hash=%s paths=%s",
                key[0], first.get("id"), first.get("executable_hash"), key[1],
                canonical_json([{"path": d["path"], "first": d["reference"],
                                 "loaded": d["current"]} for d in drift[:20]])[:1500],
            )
    except Exception as exc:  # noqa: BLE001 - drift check is evidence only
        log.warning("frozen_contract_drift_check_failed: error=%s: %s",
                    type(exc).__name__, str(exc)[:200])
    return warned


def _read_first_contracts_isolated(db, ids: list[int]) -> dict[int, dict[str, Any]]:
    """``load_first_contracts`` inside a SAVEPOINT so a failed read can never
    abort the surrounding evidence-write transaction. Never raises."""
    try:
        with db.begin_nested():
            return load_first_contracts(db, ids)
    except Exception as exc:  # noqa: BLE001
        log.warning("frozen_contract_drift_check_failed: error=%s: %s",
                    type(exc).__name__, str(exc)[:200])
        return {}


def plan_backfill(db, *, broker: str = "crosstrade",
                  order_settings: Optional[Mapping[str, Any]] = None) -> list[dict[str, Any]]:
    """Contracts the backfill would record for enabled seats (read-only)."""
    from sqlalchemy import text

    settings = order_settings if order_settings is not None else order_settings_from_config()
    plans = []
    for item in load_contract_inputs(db, None, enabled_only=True):
        contract = build_from_inputs(item, broker=broker, order_settings=settings)
        hashes = contract_hashes(contract)
        exists = db.execute(text(
            "SELECT EXISTS (SELECT 1 FROM live_strategy_execution_contracts "
            "WHERE live_strategy_id = :sid AND contract_hash = :h)"),
            {"sid": contract["live_strategy_id"], "h": hashes["contract_hash"]}).scalar()
        has_any = db.execute(text(
            "SELECT EXISTS (SELECT 1 FROM live_strategy_execution_contracts "
            "WHERE live_strategy_id = :sid)"), {"sid": contract["live_strategy_id"]}).scalar()
        plans.append({
            "live_strategy_id": contract["live_strategy_id"],
            "hashes": hashes,
            "already_recorded": bool(exists),
            "seat_has_contract": bool(has_any),
            "input": item,
        })
    return plans
