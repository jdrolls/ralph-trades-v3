import pytest

from src.crosstrade.client import CrossTradeClient


@pytest.mark.asyncio
async def test_lifecycle_reader_uses_bounded_account_marker_path():
    client = CrossTradeClient()
    seen = {}

    async def fake_get(path, **kwargs):
        seen["path"] = path
        return {"success": True, "events": []}

    client.get = fake_get
    await client.get_order_lifecycle("Sim Account", "ralph-marker", limit=200)
    assert seen["path"] == "/accounts/Sim%20Account/orders/ralph-marker/lifecycle?includeFills=true&limit=200"


@pytest.mark.asyncio
async def test_lifecycle_reader_rejects_unbounded_input():
    client = CrossTradeClient()
    with pytest.raises(ValueError):
        await client.get_order_lifecycle("Sim/Account", "marker")
    with pytest.raises(ValueError):
        await client.get_order_lifecycle("Sim", "marker", limit=2001)
