"""Parity-suite conftest (#1901 part A).

Two jobs, both about making the critical parity assertions EXECUTE everywhere:

1. ``ib_async`` stub.  ``src.live.executor`` imports ``src.tradovate.ibkr_feed``
   which hard-requires ``ib_async`` at import time.  The parity replay never
   touches IBKR (the market-data feed is a deterministic fake), so a missing
   optional broker dependency must not turn the whole suite into silent skips.
   The stub is injected ONLY when the real package cannot be imported; when it is
   installed, the real module is used and nothing here changes.  The stub's
   classes raise on instantiation so any accidental real-IBKR use fails loudly
   instead of pretending to work.

2. Pollution immunity.  Some sibling test modules replace ``numpy``/``pandas``/
   ``src.config``/``src.database.connection`` in ``sys.modules`` with MagicMocks
   at import time.  The parity suite is meant to be run on its own (see
   ``scripts/run_parity_suite.sh``), but if it is ever collected after such a
   module we drop the mocks so the real code under test is what runs.
"""
from __future__ import annotations

import importlib
import sys
import types


def _drop_if_mocked(mod: str) -> None:
    cur = sys.modules.get(mod)
    if cur is not None and type(cur).__name__ in {"MagicMock", "Mock", "NonCallableMagicMock"}:
        for key in [k for k in list(sys.modules) if k == mod or k.startswith(mod + ".")]:
            sys.modules.pop(key, None)


for _m in ("numpy", "pandas", "src.config", "src.database.connection", "src.live.executor"):
    _drop_if_mocked(_m)


class _IbAsyncUnavailable:
    """Placeholder for an ib_async class. Instantiation is a loud failure."""

    def __init__(self, *args, **kwargs):  # pragma: no cover - must never run in parity tests
        raise RuntimeError(
            "ib_async stub: the #1901 parity suite must not use the real IBKR feed"
        )


def _install_ib_async_stub() -> bool:
    """Install a minimal ``ib_async`` module iff the real one is unavailable.

    Returns True when the stub was installed (exposed for the harness self-test).
    """
    try:
        importlib.import_module("ib_async")
        return False
    except ImportError:
        pass
    stub = types.ModuleType("ib_async")
    stub.__dict__["__parity_stub__"] = True
    for name in ("IB", "ContFuture", "BarData", "Contract", "Future", "util"):
        setattr(stub, name, type(name, (_IbAsyncUnavailable,), {}))
    sys.modules["ib_async"] = stub
    return True


IB_ASYNC_STUBBED = _install_ib_async_stub()


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "divergence_open(id): strict repro of a reported, not-yet-fixed live-vs-backtest "
        "divergence (#1901). Fails until fixed; scripts/run_parity_suite.sh deselects these "
        "explicitly and lists them by name.",
    )
