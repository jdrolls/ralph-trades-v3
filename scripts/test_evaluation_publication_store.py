"""Independent contract tests for the attended #1926 publication store.

Exercises real product constants and the publication arithmetic.
"""
from dataclasses import dataclass, asdict
import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("evaluation_publication_store", ROOT / "scripts/evaluation_publication_store.py")
store = importlib.util.module_from_spec(spec)
assert spec.loader is not None
spec.loader.exec_module(store)


@dataclass(frozen=True)
class Context:
    platform: str = "tradovate"
    economic_context: str = "purchased_untouched"
    fee_plan: str = "standard"
    evaluation_fee: float = 20.0
    activation_fee: float = 0.0
    horizon_days: int = 30


def attempt(*, net=100.0, trader=100.0, fee=0.0, detail="incremental", kind="cost_activation"):
    return {
        "data_censored": False,
        "trader_cash_received": trader,
        "incremental_prop_costs": fee,
        "net_cash": net,
        "ledger": [{"trader_cash_delta": trader, "transfer_cost_delta": 0.0,
                     "gross_withdrawal": trader, "prop_cost_delta": fee,
                     "kind": kind, "detail": detail}],
    }


def item(*, starts=None, dist=None, mean=None, winner_id="w1"):
    starts = starts or [attempt()]
    dist = dist or [100.0]
    return {
        "source_commit": "rev", "winner_id": winner_id, "winner_mode": "eval", "horizon_days": 30,
        "fee_context": asdict(Context()), "data_start_timestamp": "2026-01-01T00:00:00Z",
        "data_end_timestamp": "2026-01-30T00:00:00Z", "source_snapshot_hash": "source",
        "parameters": {"sl_ticks": 4}, "parameter_hash": "param", "strategy_contracts": 1.0,
        "evaluated_session": "GLOBEX", "research_session_diagnostic": "RTH",
        "backtest_execution_contract": {"cost": {"version": "c1"}, "fill": {"version": "f1"}},
        "dataset_provenance": {"dataset_hash": "d1"}, "sample_count": len(starts),
        "censored_count": 0, "cash_censored_count": 0, "lifecycle_starts": starts,
        "net_cash_distribution": dist, "mean_net_cash": mean if mean is not None else sum(dist) / len(dist),
    }


def test_cash_columns_uses_empirical_quantiles_and_reconciles_ledgers():
    out = store.cash_columns(item(starts=[attempt(net=10, trader=10), attempt(net=90, trader=100, fee=10)], dist=[10, 90]))
    assert out["net_cash_p05"] == pytest.approx(14.0)
    assert out["net_cash_p50"] == pytest.approx(50.0)
    assert out["net_cash_p95"] == pytest.approx(86.0)
    assert out["activation_fees"] == pytest.approx(5.0)
    assert out["net_received_cash"] == pytest.approx(50.0)


def test_cash_columns_rejects_nan_distribution_values():
    with pytest.raises(ValueError):
        store.cash_columns(item(dist=[float("nan")], mean=float("nan")))


def test_purchased_sunk_evaluation_fee_stays_disclosed_and_out_of_incremental_cash():
    sunk = attempt(net=100, trader=100, fee=20, detail="sunk", kind="cost_evaluation")
    sunk["incremental_prop_costs"] = 0.0
    out = store.cash_columns(item(starts=[sunk], dist=[100]))
    # Already-paid evaluation cost is intentionally excluded from future net
    # cash and incremental purchase outlay; the immutable fee_context carries
    # the disclosure separately.
    assert out["evaluation_fees"] == pytest.approx(0.0)
    assert out["expected_purchase_outlay"] == pytest.approx(0.0)


def test_cash_columns_rejects_mismatched_ledger_cash():
    with pytest.raises(ValueError, match="reconcile"):
        store.cash_columns(item(starts=[attempt(net=80, trader=100, fee=10)], dist=[80]))


def test_prepare_rejects_incomplete_inventory_and_source_interval():
    context = Context()
    report = {"source_revision": "rev", "purchase_context": asdict(context), "replays": [],
              "excluded": [], "inventory_count": 0}
    with pytest.raises(ValueError, match="inventory"):
        store.prepare_publication(report, context, "rev")
    bad = item(); bad["data_start_timestamp"] = "2026-02-01T00:00:00Z"
    report = {"source_revision": "rev", "purchase_context": asdict(context), "replays": [bad],
              "excluded": [], "inventory_count": 1}
    with pytest.raises(ValueError, match="source interval"):
        store.prepare_publication(report, context, "rev")


def test_prepare_pins_full_inventory_and_manifest_digest():
    context = Context()
    replay = item()
    report = {"source_revision": "rev", "purchase_context": asdict(context), "replays": [replay],
              "excluded": [{"winner_id": "w2", "reasons": ["unsupported"]}], "inventory_count": 2}
    prepared = store.prepare_publication(report, context, "rev")
    provenance = __import__("json").loads(prepared["rows"][0]["provenance"])
    assert provenance["evaluated_session"] == "GLOBEX"
    assert provenance["research_session_diagnostic"] == "RTH"
    assert "best_session" not in provenance
    assert len(prepared["manifest"]) == 2
    assert prepared["snapshot_hash"] == store.digest(report)
    assert "lifecycle_starts" not in __import__("json").loads(prepared["rows"][0]["lifecycle_result"])
    assert __import__("json").loads(prepared["rows"][0]["lifecycle_starts"]) == replay["lifecycle_starts"]
    assert {entry["status"] for entry in prepared["manifest"]} == {"evaluated", "excluded"}
    with pytest.raises(ValueError, match="exactly once"):
        store.prepare_publication({**report, "inventory_count": 1}, context, "rev")


def test_rejects_mixed_source_revisions_and_negative_costs():
    context = Context()
    replay = item()
    report = {"source_revision": "rev", "purchase_context": asdict(context), "replays": [replay],
              "excluded": [], "inventory_count": 1}
    replay["source_commit"] = "different"
    with pytest.raises(ValueError, match="individual replay"):
        store.prepare_publication(report, context, "rev")
    with pytest.raises(ValueError, match="nonnegative"):
        store.cash_columns(item(starts=[attempt(net=110, trader=100, fee=-10)], dist=[110]))


def test_rejects_research_session_substituted_for_evaluated_session():
    context = Context()
    replay = item()
    replay["evaluated_session"] = "RTH"
    report = {"source_revision": "rev", "purchase_context": asdict(context), "replays": [replay],
              "excluded": [], "inventory_count": 1}
    with pytest.raises(ValueError, match="evaluated_session=GLOBEX"):
        store.prepare_publication(report, context, "rev")
