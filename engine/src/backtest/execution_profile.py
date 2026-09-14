"""Versioned transaction-cost and fill assumptions for research backtests.

The backtest kernel consumes one full round-trip cost per contract.  This module
is the only adapter from human-facing per-side/all-in rates and named fill
profiles into that kernel contract.  Keeping the normalization outside the
fill switches prevents a change in stop/limit modelling from silently changing
commissions (issue #1900).
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping
from dataclasses import asdict, dataclass, replace
from datetime import date
from typing import Any, Literal

CostBasis = Literal["per_side", "round_trip"]
RateKind = Literal["all_in", "commission_only"]

CORRECTED_COST_MODEL_VERSION = "round-trip-cost/v2"
LEGACY_COST_MODEL_VERSION = "legacy-single-charge/v1"
BASELINE_FILL_MODEL_VERSION = "explicit-baseline-fill/v2"
STRESS_FILL_MODEL_VERSION = "explicit-stress-fill/v2"
LEGACY_FILL_MODEL_VERSION = "legacy-fill/v1"


def _finite_non_negative(value: Any, field: str) -> float:
    if isinstance(value, bool):
        raise TypeError(f"{field} must be a finite number")
    try:
        result = float(value)
    except (TypeError, ValueError) as error:
        raise TypeError(f"{field} must be a finite number") from error
    if not math.isfinite(result) or result < 0.0:
        raise ValueError(f"{field} must be finite and non-negative")
    return result


def _canonical_hash(value: Mapping[str, Any]) -> str:
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _boolean(value: Any, field: str) -> bool:
    if not isinstance(value, bool):
        raise TypeError(f"{field} must be boolean")
    return value


@dataclass(frozen=True)
class TransactionCostModel:
    """Declared brokerage cost and its normalized kernel value.

    ``commission`` uses ``fee_basis``.  Exchange/regulatory components are
    separately per-side and may only accompany a component-only commission;
    an all-in rate already contains them.
    """

    version: str
    currency: str
    instrument: str
    product: str
    contract_unit: str
    fee_basis: CostBasis
    rate_kind: RateKind
    commission: float
    exchange_regulatory_per_side: float
    effective_from: str | None
    evidence_source: str
    economically_verified: bool
    effective_through: str | None = None
    evidence_sample_count: int = 0

    def __post_init__(self) -> None:
        if not self.version.strip():
            raise ValueError("cost model version is required")
        if self.currency != "USD":
            raise ValueError("only USD transaction costs are supported")
        if not self.instrument.strip() or not self.product.strip():
            raise ValueError("instrument and product are required")
        if self.contract_unit != "one_contract":
            raise ValueError("contract_unit must be 'one_contract'")
        if self.fee_basis not in ("per_side", "round_trip"):
            raise ValueError("fee_basis must be 'per_side' or 'round_trip'")
        if self.rate_kind not in ("all_in", "commission_only"):
            raise ValueError("rate_kind must be 'all_in' or 'commission_only'")
        object.__setattr__(
            self, "commission", _finite_non_negative(self.commission, "commission")
        )
        object.__setattr__(
            self,
            "exchange_regulatory_per_side",
            _finite_non_negative(
                self.exchange_regulatory_per_side,
                "exchange_regulatory_per_side",
            ),
        )
        if self.rate_kind == "all_in" and self.exchange_regulatory_per_side != 0.0:
            raise ValueError("all_in rates cannot add exchange/regulatory components")
        for field_name, field_value in (
            ("effective_from", self.effective_from),
            ("effective_through", self.effective_through),
        ):
            if field_value is not None:
                try:
                    date.fromisoformat(field_value)
                except (TypeError, ValueError) as error:
                    raise ValueError(f"{field_name} must be an ISO date") from error
        if (
            self.effective_from is not None
            and self.effective_through is not None
            and self.effective_from > self.effective_through
        ):
            raise ValueError("effective_from must not follow effective_through")
        if (
            isinstance(self.evidence_sample_count, bool)
            or not isinstance(self.evidence_sample_count, int)
            or self.evidence_sample_count < 0
        ):
            raise ValueError("evidence_sample_count must be a non-negative integer")
        if not self.evidence_source.strip():
            raise ValueError("cost evidence_source is required")
        if not isinstance(self.economically_verified, bool):
            raise TypeError("economically_verified must be boolean")

    @property
    def round_trip_per_contract(self) -> float:
        commission = self.commission * (2.0 if self.fee_basis == "per_side" else 1.0)
        return commission + 2.0 * self.exchange_regulatory_per_side

    def assumptions(self) -> dict[str, Any]:
        result = asdict(self)
        result["round_trip_per_contract"] = self.round_trip_per_contract
        return result

    @property
    def identity_hash(self) -> str:
        return _canonical_hash(self.assumptions())


@dataclass(frozen=True)
class FillModel:
    """Explicit mechanics supported by the current vectorized kernel."""

    version: str
    name: str
    stop_gap_model: Literal["at_stop", "observed_open"]
    tp_limit_model: Literal["touch", "trade_through"]
    entry_slippage_model: Literal["volatility_impact"]
    stop_slippage_model: Literal["volatility_impact"]
    forced_close_slippage_model: Literal["volatility_impact"]
    time_of_day_impact: bool
    spread_model: Literal["included_in_slippage"]
    intrabar_order: Literal["stop_first"]
    evidence_source: str
    calibration_start: str | None = None
    calibration_end: str | None = None
    calibration_sample_count: int = 0
    unsupported_cases: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not self.version.strip() or not self.name.strip():
            raise ValueError("fill model version and name are required")
        if self.stop_gap_model not in ("at_stop", "observed_open"):
            raise ValueError("unsupported stop_gap_model")
        if self.tp_limit_model not in ("touch", "trade_through"):
            raise ValueError("unsupported tp_limit_model")
        if self.entry_slippage_model != "volatility_impact":
            raise ValueError("unsupported entry_slippage_model")
        if self.stop_slippage_model != "volatility_impact":
            raise ValueError("unsupported stop_slippage_model")
        if self.forced_close_slippage_model != "volatility_impact":
            raise ValueError("unsupported forced_close_slippage_model")
        if not isinstance(self.time_of_day_impact, bool):
            raise TypeError("time_of_day_impact must be boolean")
        if self.spread_model != "included_in_slippage":
            raise ValueError("unsupported spread_model")
        if self.intrabar_order != "stop_first":
            raise ValueError("unsupported intrabar_order")
        if not self.evidence_source.strip():
            raise ValueError("fill evidence_source is required")
        for field_name, field_value in (
            ("calibration_start", self.calibration_start),
            ("calibration_end", self.calibration_end),
        ):
            if field_value is not None:
                try:
                    date.fromisoformat(field_value)
                except (TypeError, ValueError) as error:
                    raise ValueError(f"{field_name} must be an ISO date") from error
        if (
            self.calibration_start is not None
            and self.calibration_end is not None
            and self.calibration_start > self.calibration_end
        ):
            raise ValueError("calibration_start must not follow calibration_end")
        if (
            isinstance(self.calibration_sample_count, bool)
            or not isinstance(self.calibration_sample_count, int)
            or self.calibration_sample_count < 0
        ):
            raise ValueError("calibration_sample_count must be a non-negative integer")
        if not isinstance(self.unsupported_cases, tuple) or any(
            not isinstance(case, str) or not case.strip()
            for case in self.unsupported_cases
        ):
            raise ValueError("unsupported_cases must be a tuple of non-empty strings")

    def assumptions(self) -> dict[str, Any]:
        return asdict(self)

    @property
    def identity_hash(self) -> str:
        return _canonical_hash(self.assumptions())


FILL_PROFILES: dict[str, FillModel] = {
    "baseline": FillModel(
        version=BASELINE_FILL_MODEL_VERSION,
        name="baseline",
        stop_gap_model="observed_open",
        tp_limit_model="touch",
        entry_slippage_model="volatility_impact",
        stop_slippage_model="volatility_impact",
        forced_close_slippage_model="volatility_impact",
        time_of_day_impact=False,
        spread_model="included_in_slippage",
        intrabar_order="stop_first",
        evidence_source="mechanical-order-semantics; calibration pending #1901",
        unsupported_cases=(
            "partial fills",
            "queue position",
            "spread separated from impact",
        ),
    ),
    "stress": FillModel(
        version=STRESS_FILL_MODEL_VERSION,
        name="stress",
        stop_gap_model="observed_open",
        tp_limit_model="trade_through",
        entry_slippage_model="volatility_impact",
        stop_slippage_model="volatility_impact",
        forced_close_slippage_model="volatility_impact",
        time_of_day_impact=True,
        spread_model="included_in_slippage",
        intrabar_order="stop_first",
        evidence_source="bounded sensitivity scenario; not an empirical tariff",
        unsupported_cases=(
            "partial fills",
            "queue position",
            "volatility calibration pending #1901",
        ),
    ),
    "historical": FillModel(
        version=LEGACY_FILL_MODEL_VERSION,
        name="historical",
        stop_gap_model="at_stop",
        tp_limit_model="touch",
        entry_slippage_model="volatility_impact",
        stop_slippage_model="volatility_impact",
        forced_close_slippage_model="volatility_impact",
        time_of_day_impact=False,
        spread_model="included_in_slippage",
        intrabar_order="stop_first",
        evidence_source="legacy replay only; not verified current execution evidence",
        unsupported_cases=("all empirical calibration",),
    ),
}


def resolve_fill_model(config: Mapping[str, Any]) -> FillModel:
    """Resolve a named/explicit profile, retaining legacy switches as adapters."""
    if "fill_model" in config and "fill_profile" in config:
        raise ValueError("fill_model cannot be mixed with fill_profile")
    raw = config.get("fill_model", config.get("fill_profile"))
    if raw is not None and "realistic_fill" in config:
        raise ValueError("explicit fill profiles cannot be mixed with realistic_fill")
    if isinstance(raw, FillModel):
        model = raw
    elif isinstance(raw, Mapping):
        values = dict(raw)
        if "unsupported_cases" in values and isinstance(
            values["unsupported_cases"], list
        ):
            values["unsupported_cases"] = tuple(values["unsupported_cases"])
        model = FillModel(**values)
    elif isinstance(raw, str):
        try:
            model = FILL_PROFILES[raw]
        except KeyError as error:
            raise ValueError(f"unknown fill profile: {raw}") from error
    elif raw is not None:
        raise TypeError("fill_model must be a FillModel, mapping, or profile name")
    else:
        # New callers get the mechanically feasible baseline.  The old boolean
        # remains a replay adapter, but it never affects transaction costs.
        if "realistic_fill" in config:
            enabled = _boolean(config.get("realistic_fill"), "realistic_fill")
            model = FILL_PROFILES["stress" if enabled else "historical"]
        else:
            # A bare legacy dictionary is replayed with its old fill mechanics;
            # only its incorrectly bundled fee units are corrected. New callers
            # use build_instrument_backtest_config(), whose default is explicit.
            model = FILL_PROFILES["historical"]

    overrides: dict[str, Any] = {}
    if "conservative_tp_fill" in config:
        overrides["tp_limit_model"] = (
            "trade_through"
            if _boolean(config["conservative_tp_fill"], "conservative_tp_fill")
            else "touch"
        )
    if "tod_slippage" in config:
        overrides["time_of_day_impact"] = _boolean(
            config["tod_slippage"], "tod_slippage"
        )
    if "stop_gap_through" in config:
        overrides["stop_gap_model"] = (
            "observed_open"
            if _boolean(config["stop_gap_through"], "stop_gap_through")
            else "at_stop"
        )
    if not overrides:
        return model

    resolved = replace(model, **overrides)
    # A version string must never claim the untouched named profile when a
    # legacy compatibility flag changed its mechanics.  The hash remains the
    # exact identity; this readable version makes mixed artifacts obvious even
    # to consumers that display only the version column.
    return replace(
        resolved,
        version=(
            f"{model.version}+stop-{resolved.stop_gap_model}"
            f"+tp-{resolved.tp_limit_model}"
            f"+tod-{'on' if resolved.time_of_day_impact else 'off'}"
        ),
        name=f"{model.name}-custom",
    )


def resolve_transaction_cost(config: Mapping[str, Any]) -> TransactionCostModel:
    """Normalize explicit or legacy fee input to one full round trip."""
    raw_model = config.get("cost_model")
    legacy_cost_fields = {
        "fee",
        "fee_basis",
        "fee_rate_kind",
        "fee_exchange_nfa_per_side",
        "normalized_round_trip_fee",
    }
    if raw_model is not None and legacy_cost_fields.intersection(config):
        raise ValueError("cost_model cannot be mixed with legacy fee fields")
    if isinstance(raw_model, TransactionCostModel):
        return raw_model
    if isinstance(raw_model, Mapping):
        return TransactionCostModel(**dict(raw_model))
    if raw_model is not None:
        raise TypeError("cost_model must be a TransactionCostModel or mapping")

    symbol = str(config.get("symbol") or "UNKNOWN").split(".")[0]
    if "normalized_round_trip_fee" in config:
        if "fee" in config or "fee_exchange_nfa_per_side" in config:
            raise ValueError(
                "normalized_round_trip_fee cannot be mixed with legacy fee fields"
            )
        return TransactionCostModel(
            version=str(
                config.get("cost_model_version") or CORRECTED_COST_MODEL_VERSION
            ),
            currency="USD",
            instrument=symbol,
            product=str(config.get("product") or symbol),
            contract_unit="one_contract",
            fee_basis="round_trip",
            rate_kind="all_in",
            commission=_finite_non_negative(
                config["normalized_round_trip_fee"], "normalized_round_trip_fee"
            ),
            exchange_regulatory_per_side=0.0,
            effective_from=config.get("fee_effective_from"),
            evidence_source=str(
                config.get("fee_evidence_source") or "pre-normalized caller contract"
            ),
            economically_verified=config.get("fee_economically_verified", False),
            effective_through=config.get("fee_effective_through"),
            evidence_sample_count=config.get("fee_evidence_sample_count", 0),
        )

    fee_provided = "fee" in config
    fee = config.get("fee", 4.0)
    basis = config.get("fee_basis", "per_side" if fee_provided else "round_trip")
    if basis not in ("per_side", "round_trip"):
        raise ValueError("fee_basis must be 'per_side' or 'round_trip'")
    rate_kind = config.get("fee_rate_kind", "commission_only")
    return TransactionCostModel(
        version=str(config.get("cost_model_version") or CORRECTED_COST_MODEL_VERSION),
        currency=str(config.get("fee_currency") or "USD"),
        instrument=symbol,
        product=str(config.get("product") or symbol),
        contract_unit="one_contract",
        fee_basis=basis,
        rate_kind=rate_kind,
        commission=_finite_non_negative(fee, "fee"),
        exchange_regulatory_per_side=_finite_non_negative(
            config.get("fee_exchange_nfa_per_side", 0.0),
            "fee_exchange_nfa_per_side",
        ),
        effective_from=config.get("fee_effective_from"),
        evidence_source=str(
            config.get("fee_evidence_source")
            or (
                "legacy configured rate; component verification pending"
                if fee_provided
                else "legacy unknown-instrument fallback"
            )
        ),
        economically_verified=config.get("fee_economically_verified", False),
        effective_through=config.get("fee_effective_through"),
        evidence_sample_count=config.get("fee_evidence_sample_count", 0),
    )


def resolve_execution_assumptions(
    config: Mapping[str, Any],
) -> tuple[TransactionCostModel, FillModel]:
    return resolve_transaction_cost(config), resolve_fill_model(config)


def execution_assumptions(
    cost: TransactionCostModel,
    fill: FillModel,
    *,
    tick_size: float,
    point_value: float,
    slippage_eta: float,
    time_of_day_contract: Mapping[str, Any],
    contract_quantity: float = 1.0,
) -> dict[str, Any]:
    quantity = _finite_non_negative(contract_quantity, "contract_quantity")
    if quantity == 0.0:
        raise ValueError("contract_quantity must be positive")
    tick = _finite_non_negative(tick_size, "tick_size")
    point = _finite_non_negative(point_value, "point_value")
    eta = _finite_non_negative(slippage_eta, "slippage_eta")
    if tick == 0.0 or point == 0.0:
        raise ValueError("tick_size and point_value must be positive")
    result = {
        "cost": cost.assumptions(),
        "fill": fill.assumptions(),
        "pricing": {
            "tick_size": tick,
            "point_value_usd": point,
        },
        "slippage": {
            "eta": eta,
            "time_of_day": dict(time_of_day_contract),
        },
        "quantity": {
            "contract_quantity": quantity,
            "unit": "mini_contract_equivalent",
        },
    }
    result["identity_hash"] = _canonical_hash(result)
    return result


def build_instrument_backtest_config(
    symbol: str,
    instrument_config: Mapping[str, Any],
    *,
    slippage_eta: float,
    fill_profile: str | FillModel = "baseline",
    historical_replay: bool = False,
) -> dict[str, Any]:
    """Build the common caller config from the Apex instrument table.

    ``historical_replay`` is intentionally explicit.  It preserves old score
    reproduction until #1899 performs the fenced producer migration; it must
    never be described as corrected/current economic evidence.
    """
    base = symbol.split(".")[0]
    if not instrument_config:
        raise ValueError(f"No economically declared instrument config for {base}")
    point_value = _finite_non_negative(
        instrument_config.get("point_value"), "point_value"
    )
    tick_value = _finite_non_negative(instrument_config.get("tick_value"), "tick_value")
    if point_value == 0.0 or tick_value == 0.0:
        raise ValueError("point_value and tick_value must be positive")
    eta = _finite_non_negative(slippage_eta, "slippage_eta")
    if historical_replay:
        return {
            "symbol": base,
            "tick_size": tick_value / point_value,
            "point_value": point_value,
            "normalized_round_trip_fee": _finite_non_negative(
                instrument_config.get("fee"), "fee"
            ),
            "cost_model_version": LEGACY_COST_MODEL_VERSION,
            "fee_evidence_source": "legacy single-charge replay; not corrected economics",
            "fee_economically_verified": False,
            "fee_effective_through": None,
            "fee_evidence_sample_count": 0,
            "slippage_eta": eta,
            "fill_profile": "historical",
        }
    return {
        "symbol": base,
        "tick_size": tick_value / point_value,
        "point_value": point_value,
        "fee": instrument_config.get("fee"),
        "fee_basis": instrument_config.get("fee_basis", "per_side"),
        "fee_rate_kind": instrument_config.get("fee_rate_kind", "commission_only"),
        "fee_exchange_nfa_per_side": instrument_config.get(
            "fee_exchange_nfa_per_side", 0.0
        ),
        "fee_currency": instrument_config.get("fee_currency", "USD"),
        "fee_effective_from": instrument_config.get("fee_effective_from"),
        "fee_effective_through": instrument_config.get("fee_effective_through"),
        "fee_evidence_source": instrument_config.get(
            "fee_evidence_source",
            "legacy instrument table; component verification pending",
        ),
        "fee_economically_verified": instrument_config.get(
            "fee_economically_verified", False
        ),
        "fee_evidence_sample_count": instrument_config.get(
            "fee_evidence_sample_count", 0
        ),
        "slippage_eta": eta,
        "fill_model": fill_profile,
    }
