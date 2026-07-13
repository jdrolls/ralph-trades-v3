"""Issue #800: routine data refresh is silent; degenerate refresh stays loud."""

import asyncio
from pathlib import Path

from src.jobs import data_refresh


class _Client:
    def __init__(self, auth):
        pass

    async def close(self):
        pass


class _Fetcher:
    bars_after = 12

    def __init__(self, client):
        self.calls = 0

    def validate_cache(self, symbol):
        self.calls += 1
        bars = 10 if self.calls == 1 else self.bars_after
        return {"valid": True, "bars": bars}

    async def fetch_and_cache(self, symbol, start, end):
        return Path(f"/tmp/{symbol}.parquet")


def _install(monkeypatch, sent):
    monkeypatch.setattr(data_refresh, "get_settings", lambda: object())
    monkeypatch.setattr(data_refresh, "TradovateAuth", lambda: object())
    monkeypatch.setattr(data_refresh, "TradovateClient", _Client)
    monkeypatch.setattr(data_refresh, "TradovateDataFetcher", _Fetcher)
    monkeypatch.setattr(data_refresh, "send_telegram_alert", sent.append)


def test_success_is_telegram_silent(monkeypatch):
    sent = []
    _Fetcher.bars_after = 12
    _install(monkeypatch, sent)

    result = asyncio.run(data_refresh.run_daily_refresh(instruments=["ES.v.0"]))

    assert result["success"] == 1
    assert result["degenerate"] is False
    assert sent == []


def test_zero_bar_failure_stays_loud(monkeypatch):
    sent = []
    _Fetcher.bars_after = 10
    _install(monkeypatch, sent)

    result = asyncio.run(data_refresh.run_daily_refresh(instruments=["ES.v.0"]))

    assert result["degenerate"] is True
    assert len(sent) == 1
    assert "FAILED" in sent[0]
