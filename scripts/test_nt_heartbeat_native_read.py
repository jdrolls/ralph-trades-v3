import json
from urllib.parse import urlparse

import pytest

from nt_heartbeat_native_read import NativeCrossTradeReader, NativeReadError


class Response:
    def __init__(self, value, status=200, headers=None):
        self._body = value if isinstance(value, bytes) else json.dumps(value).encode()
        self._status = status
        self.headers = headers or {}

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def getcode(self):
        return self._status

    def read(self, limit=-1):
        return self._body if limit < 0 else self._body[:limit]


def make_reader(responses):
    calls = []

    def opener(request, timeout):
        calls.append((request, timeout))
        return responses[len(calls) - 1]

    reader = NativeCrossTradeReader("secret-for-test", opener=opener)
    return reader, calls


def test_accounts_and_strict_account_reads_use_only_expected_get_routes():
    reader, calls = make_reader([
        Response({"success": True, "accounts": [{"id": 1, "name": "A / B", "status": "Enabled"}], "count": 1}),
        Response({"success": True, "name": "A / B", "id": 1}),
        Response({"success": True, "positions": []}),
        Response({"success": True, "orders": []}),
    ])
    assert reader.get_accounts()[0]["name"] == "A / B"
    assert reader.get_account_detail("A / B")["name"] == "A / B"
    assert reader.get_positions(account_name="A / B", raise_on_degraded=True) == []
    assert reader.get_orders(account_name="A / B", raise_on_degraded=True) == []
    assert [urlparse(call[0].full_url).path for call in calls] == [
        "/v1/api/accounts", "/v1/api/accounts/A%20%2F%20B",
        "/v1/api/accounts/A%20%2F%20B/positions", "/v1/api/accounts/A%20%2F%20B/orders",
    ]
    assert all(call[0].method == "GET" and call[1] == 3.0 for call in calls)
    assert calls[0][0].get_header("Authorization") == "Bearer secret-for-test"


@pytest.mark.parametrize("value", [
    {"success": False, "accounts": []}, {"success": True, "accounts": [{"name": "A"}], "count": 2},
    {"success": True, "accounts": [{"name": "A"}, {"name": "A"}]},
    {"success": True, "accounts": [{"id": 1, "name": "A"}, {"id": 1, "name": "B"}]},
    {"success": True, "accounts": ["A"]},
    {"success": True, "accounts": [], "hasMore": False},
    float("nan"),
])
def test_accounts_reject_degraded_duplicate_pagination_and_nonfinite(value):
    if isinstance(value, float):
        response = Response(b'{"success":true,"accounts":[NaN]}')
    else:
        response = Response(value)
    reader, _ = make_reader([response])
    with pytest.raises(NativeReadError):
        reader.get_accounts()


@pytest.mark.parametrize("key", ["positions", "orders"])
def test_strict_rows_reject_missing_success_bad_count_pagination_and_wrong_account(key):
    for value in (
        {key: [], "success": False}, {key: [], "success": True, "count": 1},
        {key: [], "success": True, "next": None},
        {key: [{"account": "OTHER"}], "success": True},
        {key: None, "success": True},
    ):
        reader, _ = make_reader([Response(value)])
        method = reader.get_positions if key == "positions" else reader.get_orders
        with pytest.raises(NativeReadError):
            method(account_name="A", raise_on_degraded=True)


def test_strict_flag_is_required_and_empty_success_is_valid():
    reader, _ = make_reader([Response({"success": True, "positions": []})])
    with pytest.raises(NativeReadError):
        reader.get_positions(account_name="A", raise_on_degraded=False)


def test_detail_identity_and_http_204_are_fail_closed_without_body():
    reader, _ = make_reader([Response({"success": True, "name": "OTHER"})])
    with pytest.raises(NativeReadError) as exc:
        reader.get_account_detail("A")
    assert str(exc.value) == "account_identity_mismatch"
    reader, _ = make_reader([Response(b"", status=204)])
    with pytest.raises(NativeReadError) as exc:
        reader.get_accounts()
    assert str(exc.value) == "http_status"


def test_response_size_is_bounded_and_secret_is_not_in_error():
    reader, _ = make_reader([Response(b"x" * (4 * 1024 * 1024 + 1))])
    with pytest.raises(NativeReadError) as exc:
        reader.get_accounts()
    assert str(exc.value) == "response_too_large"
    assert "secret-for-test" not in str(exc.value)


def test_only_fixed_url_and_credential_are_used():
    reader, calls = make_reader([Response([])])
    reader.get_accounts()
    request = calls[0][0]
    assert request.full_url == "https://app.crosstrade.io/v1/api/accounts"
    assert request.method == "GET"
