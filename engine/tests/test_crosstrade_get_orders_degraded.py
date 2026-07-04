#!/usr/bin/env python3
"""Regression for CrossTrade get_orders raise_on_degraded (#841).

Sibling of test_crosstrade_get_positions_degraded.py (#677). A degraded but
non-raising /orders body (204 / null / error envelope lacking an 'orders' key) was
silently normalized to [] by client.get_orders — so a consumer that treats [] as
'no resting bracket legs' (the #841 recovered-seat leftover-leg net) fails OPEN and
leaves a resting leg uncleared → phantom re-entry on a now-flat seat. With
raise_on_degraded=True the malformed body must RAISE CrossTradeAPIError; a genuine
{orders:[],success:true} empty must stay a clean [] read; and the default (False)
must preserve every existing caller's []-on-degraded behavior.

Imports httpx via the client -> run on the real engine venv (dora), not depless.
Run:  python3 -m pytest engine/tests/test_crosstrade_get_orders_degraded.py
"""
import asyncio

from src.crosstrade.auth import CrossTradeAuth
from src.crosstrade.client import CrossTradeClient, CrossTradeAPIError


def _client_returning(body):
    c = CrossTradeClient(CrossTradeAuth())

    async def _fake_get(path):   # replace the HTTP layer; get_orders calls self.get
        return body
    c.get = _fake_get
    return c


def _get_orders(body, **kw):
    return asyncio.run(_client_returning(body).get_orders(**kw))


def test_degraded_body_raises_when_strict():
    for bad in ({}, {"success": False, "error": "down"}, {"count": 0}, None, 0, "oops"):
        raised = False
        try:
            _get_orders(bad, raise_on_degraded=True)
        except CrossTradeAPIError:
            raised = True
        assert raised, f"expected CrossTradeAPIError for degraded body {bad!r}"


def test_confirmed_empty_does_not_raise_when_strict():
    """A genuine empty read ({orders:[],success:true}) is confirmed-no-orders, not
    degraded -> returns [] even in strict mode (no false leftover-leg page)."""
    assert _get_orders({"orders": [], "count": 0, "success": True},
                       raise_on_degraded=True) == []


def test_dict_with_orders_returned_when_strict():
    body = {"orders": [{"orderId": "aaa", "instrument": "MES JUN26",
                        "orderType": "stop"}],
            "success": True}
    assert _get_orders(body, raise_on_degraded=True) == body["orders"]


def test_bare_list_returned_when_strict():
    body = [{"orderId": "aaa", "instrument": "MES JUN26", "orderType": "stop"}]
    assert _get_orders(body, raise_on_degraded=True) == body


def test_default_off_preserves_empty_normalization():
    """Every existing caller (default raise_on_degraded=False) keeps the
    []-on-degraded behavior byte-for-byte — zero blast radius."""
    assert _get_orders({"success": False}) == []
    assert _get_orders(None) == []
    assert _get_orders({}) == []


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    p = f = 0
    for fn in fns:
        try:
            fn(); p += 1; print(f"PASS {fn.__name__}")
        except Exception as e:  # noqa: BLE001
            f += 1
            import traceback
            print(f"FAIL {fn.__name__}: {e!r}"); traceback.print_exc()
    print(f"\n{p} passed, {f} failed")
    raise SystemExit(1 if f else 0)
