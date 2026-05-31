#!/usr/bin/env python3
"""Stub-harness test for the issue #427 clientId-rotation / no-half-open-leak fix.

Proves the core (A)/(C) fix in scripts/ibkr_backfill.py:connect_ib():
  1. On an Error-326 "clientId already in use" collision, connect_ib rotates to
     the next candidate clientId instead of retrying the same wedged one forever.
  2. connect_ib calls ib.disconnect() on EVERY failed attempt — so a partial
     connect (the half-open socket that re-wedges the slot) never leaks.
  3. A non-collision failure (gateway down) does NOT rotate — it bails after the
     first candidate so the outer wait loop owns backoff.

Runs without a live IB Gateway: ib_async.IB is monkeypatched with a fake that
scripts the connect outcomes. Run on dora's engine venv (has ib_async):
    ~/live/ralph-trades-v3/engine/.venv/bin/python3 \
        scripts/test_ibkr_backfill_client_id_rotation.py
Exit 0 = all pass, non-zero = failure.
"""
import asyncio
import importlib.util
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent


def _load_backfill_module():
    spec = importlib.util.spec_from_file_location(
        "ibkr_backfill_under_test", SCRIPT_DIR / "ibkr_backfill.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _FakeClient:
    def serverVersion(self):
        return 178


class FakeIB:
    """Scriptable fake IB. `outcomes` maps clientId -> "ok" | Exception."""

    outcomes: dict[int, object] = {}
    disconnect_calls: list[int] = []

    def __init__(self):
        self._connected_id = None
        self.client = _FakeClient()

    async def connectAsync(self, host, port, clientId, timeout):
        outcome = type(self).outcomes.get(clientId, RuntimeError("no outcome scripted"))
        if outcome == "ok":
            self._connected_id = clientId
            return self
        # Simulate a failed connect (ib_async leaves the object half-open here).
        raise outcome

    def disconnect(self):
        type(self).disconnect_calls.append(self._connected_id)
        self._connected_id = None


def _err_326():
    return RuntimeError(
        "Error 326, reqId -1: Unable to connect as the client id is already in use."
    )


def _err_gateway_down():
    return ConnectionRefusedError("Connection refused")


def run_case(name, outcomes, expected_id, expect_disconnect_min):
    mod = _load_backfill_module()
    mod.IB = FakeIB  # monkeypatch
    FakeIB.outcomes = outcomes
    FakeIB.disconnect_calls = []

    ib = FakeIB()
    got = asyncio.run(mod.connect_ib(ib, timeout=5))
    assert got == expected_id, f"[{name}] expected clientId {expected_id}, got {got}"
    # Every failed attempt must have called disconnect() (half-open leak guard).
    assert len(FakeIB.disconnect_calls) >= expect_disconnect_min, (
        f"[{name}] expected >= {expect_disconnect_min} disconnect() calls "
        f"(half-open leak guard), got {len(FakeIB.disconnect_calls)}"
    )
    print(f"PASS: {name} -> clientId={got}, disconnects={len(FakeIB.disconnect_calls)}")


def main():
    # Case 1: base id 50 wedged (326), 51 free -> rotate to 51, disconnect called once for the failed 50.
    run_case(
        "rotate past wedged base id",
        outcomes={50: _err_326(), 51: "ok"},
        expected_id=51,
        expect_disconnect_min=1,
    )

    # Case 2: 50 and 51 both wedged, 52 free -> rotate twice, >=2 disconnects.
    run_case(
        "rotate past two wedged ids",
        outcomes={50: _err_326(), 51: _err_326(), 52: "ok"},
        expected_id=52,
        expect_disconnect_min=2,
    )

    # Case 3: base id 50 free immediately -> no rotation needed.
    run_case(
        "base id free",
        outcomes={50: "ok"},
        expected_id=50,
        expect_disconnect_min=0,
    )

    # Case 4: gateway genuinely down (non-collision) -> bail after first candidate,
    #         return None, still disconnect the half-open attempt.
    run_case(
        "gateway down does not rotate",
        outcomes={50: _err_gateway_down(), 51: "ok"},  # 51 would work, but we must NOT reach it
        expected_id=None,
        expect_disconnect_min=1,
    )

    # Case 5: all candidates wedged -> return None.
    all_wedged = {cid: _err_326() for cid in [50, 51, 52, 53, 54]}
    run_case(
        "all candidates wedged -> None",
        outcomes=all_wedged,
        expected_id=None,
        expect_disconnect_min=5,
    )

    print("\nALL TESTS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
