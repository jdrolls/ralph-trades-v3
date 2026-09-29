#!/usr/bin/env python3
"""Regression for CrossTrade get_positions raise_on_degraded (#677).

A degraded but non-raising /positions body (204 / null / error envelope lacking a
'positions' key) was silently normalized to [] by client.get_positions — so a
consumer that treats [] as 'confirmed flat' (the follower-liveness heartbeat) fails
OPEN. With raise_on_degraded=True the malformed body must RAISE CrossTradeAPIError;
a genuine {positions:[],success:true} empty must stay a clean [] read; and the
default (False) must preserve every existing caller's []-on-degraded behavior.

Imports httpx via the client -> run on the real engine venv (dora), not depless.
Run:  python3 -m pytest engine/tests/test_crosstrade_get_positions_degraded.py
      (also runnable standalone: python3 engine/tests/test_crosstrade_get_positions_degraded.py)
"""
import asyncio

from src.crosstrade.auth import CrossTradeAuth
from src.crosstrade.client import CrossTradeClient, CrossTradeAPIError


def _client_returning(body, calls=None):
    c = CrossTradeClient(CrossTradeAuth())

    async def _fake_get(path):   # replace the HTTP layer; get_positions calls self.get
        if calls is not None:
            calls.append(path)
        return body
    c.get = _fake_get
    return c


def _get_positions(body, **kw):
    return asyncio.run(_client_returning(body).get_positions(**kw))


def test_degraded_body_raises_when_strict():
    for bad in ({}, {"success": False, "error": "down"}, {"count": 0},
                {"positions": [], "count": 0, "success": 1},
                {"positions": [], "count": 0, "success": "true"},
                None, 0, "oops"):
        raised = False
        try:
            _get_positions(bad, raise_on_degraded=True)
        except CrossTradeAPIError:
            raised = True
        assert raised, f"expected CrossTradeAPIError for degraded body {bad!r}"


def test_confirmed_empty_does_not_raise_when_strict():
    """A genuine empty read ({positions:[],success:true}) is confirmed-flat, not
    degraded -> returns [] even in strict mode (no false COPIER_UNREACHABLE)."""
    assert _get_positions({"positions": [], "count": 0, "success": True},
                          raise_on_degraded=True) == []


def test_explicit_failure_with_empty_positions_raises_when_strict():
    body = {"positions": [], "count": 0, "success": False, "error": "upstream unavailable"}
    try:
        _get_positions(body, raise_on_degraded=True)
    except CrossTradeAPIError:
        pass
    else:
        raise AssertionError("explicit failure envelope must not masquerade as confirmed flat")

    assert _get_positions(body) == []


def test_dict_with_positions_returned_when_strict():
    body = {"positions": [{"account": "A", "instrument": "MES JUN26",
                           "marketPosition": "Long", "quantity": 1}],
            "count": 1, "success": True}
    assert _get_positions(body, raise_on_degraded=True) == body["positions"]


def test_global_bare_list_fails_strict_because_completeness_is_unproven():
    body = [{"account": "A", "instrument": "MES JUN26", "marketPosition": "Long",
             "quantity": 1}]
    try:
        _get_positions(body, raise_on_degraded=True)
    except CrossTradeAPIError:
        pass
    else:
        raise AssertionError("global bare list lacks success/count completeness metadata")


def test_global_count_must_be_exact_integer_and_match_rows():
    rows = [{"account": "A", "instrument": "MES JUN26"}]
    bodies = [{"positions": rows, "success": True}]
    bodies.extend(
        {"positions": rows, "count": count, "success": True}
        for count in (None, 0, 2, -1, 1.0, True, "1")
    )
    for body in bodies:
        try:
            _get_positions(body, raise_on_degraded=True)
        except CrossTradeAPIError:
            pass
        else:
            raise AssertionError(f"invalid positions count accepted: {body.get('count')!r}")


def test_account_scoped_positions_follow_documented_envelope_without_count():
    rows = [{"account": "A", "instrument": "MES JUN26"}]
    calls = []
    client = _client_returning({"positions": rows, "success": True}, calls)
    assert asyncio.run(client.get_positions("A / B", raise_on_degraded=True)) == rows
    assert calls == ["/accounts/A%20%2F%20B/positions"]


def test_account_scoped_positions_require_documented_success_flag():
    for body in ({"positions": []}, {"positions": [], "success": False},
                 {"positions": [], "success": "true"}):
        client = _client_returning(body)
        try:
            asyncio.run(client.get_positions("SimRalph-4", raise_on_degraded=True))
        except CrossTradeAPIError:
            pass
        else:
            raise AssertionError(f"malformed account-scoped response accepted: {body!r}")


def test_keyed_but_non_list_raises_when_strict():
    """#898 gap-4: a body that CARRIES the 'positions' key but whose value is not a
    list ({'positions': null}, or an error envelope keying it to a non-list) used to
    slip past the "'positions' in result" check and return a non-list (None) even in
    strict mode. Now it RAISES in strict mode."""
    for bad in ({"positions": None},
                {"positions": None, "success": False, "error": "down"},
                {"positions": {"unexpected": "shape"}},
                {"positions": "oops"}):
        raised = False
        try:
            _get_positions(bad, raise_on_degraded=True)
        except CrossTradeAPIError:
            raised = True
        assert raised, f"expected CrossTradeAPIError for keyed-but-non-list body {bad!r}"


def test_keyed_but_non_list_normalizes_to_empty_when_not_strict():
    """#898 gap-4: in the default (non-strict) mode a keyed-but-non-list value
    normalizes to [] — never a non-list (the function is typed -> list[dict])."""
    assert _get_positions({"positions": None}) == []
    assert _get_positions({"positions": {"unexpected": "shape"}}) == []
    assert _get_positions({"positions": "oops"}) == []


def test_default_off_preserves_empty_normalization():
    """Every existing caller (default raise_on_degraded=False) keeps the
    []-on-degraded behavior byte-for-byte — zero blast radius."""
    assert _get_positions({"success": False}) == []
    assert _get_positions(None) == []
    assert _get_positions({}) == []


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
