"""Issue #2105: the canary-session observation step crashed every audit run.

``audit_complete`` compared ``nt_coverage_max_ts`` against an aware 17:00-ET
close. ``parse_nt_grid_export_ts_from_filename`` deliberately returns *naive*
UTC (and the ``parse_nt_executions`` fallback is naive too), so the comparison
raised ``TypeError: can't compare offset-naive and offset-aware datetimes`` and
the whole canary evidence surface degraded on 2026-10-05/06/07 in production.
The 16:05-ET export can never reach a 17:00-ET close anyway, so the global
gate is gone and coverage is judged per seat inside ``emit_observations``.
"""
from __future__ import annotations

import ast
import importlib.util
import inspect
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "post_market_audit.py"


def load_post_market_audit_module():
    spec = importlib.util.spec_from_file_location("post_market_audit", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


audit = load_post_market_audit_module()
PROD_CSV = "/home/ubuntu/live/ninjatrader/backtests/NinjaTrader Grid 2026-10-07 04-05 PM.csv"


def _emit_observations_call() -> ast.Call:
    calls = [
        node for node in ast.walk(ast.parse(SCRIPT.read_text()))
        if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "emit_observations"
    ]
    assert len(calls) == 1
    return calls[0]


def _kwarg(call: ast.Call, name: str) -> ast.expr:
    return next(k.value for k in call.keywords if k.arg == name)


def test_prod_filename_coverage_does_not_raise_in_audit_complete_expression():
    """Evaluate main()'s real ``audit_complete`` expression on the 2026-10-07 inputs."""
    coverage = audit.parse_nt_grid_export_ts_from_filename(PROD_CSV)
    assert coverage == datetime(2026, 10, 7, 20, 5) and coverage.tzinfo is None
    expr = ast.Expression(_kwarg(_emit_observations_call(), "audit_complete"))
    scope = dict(
        args=SimpleNamespace(run_backtests=True), warnings=[], csv_skipped=False,
        log_info={}, nt_coverage_max_ts=coverage, target_date=date(2026, 10, 7),
        nt_findings=[], live_bar_degraded=False, audit_degradation={}, orphans=[],
    )
    complete = eval(compile(expr, str(SCRIPT), "eval"), vars(audit), scope)
    assert complete is True  # per-seat coverage is enforced by the producer
    scope["nt_coverage_max_ts"] = None
    assert not eval(compile(expr, str(SCRIPT), "eval"), vars(audit), scope)


def test_coverage_is_passed_to_canary_producer_and_utcnow_is_gone():
    call = _emit_observations_call()
    assert ast.unparse(_kwarg(call, "nt_coverage_max_ts")) == "nt_coverage_max_ts"
    source = inspect.getsource(audit)
    assert "nt_coverage_max_ts >= ET.localize" not in source
    assert "datetime.utcnow()" not in source
