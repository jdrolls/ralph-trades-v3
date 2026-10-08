"""Shared pytest fixtures for the scripts test suite.

`RALPH_TELEGRAM_MODE` (issue #2104) defaults to `off` in production: unset means
no Telegram send. Most tests in this directory were written against the
pre-switch contract and assert that a send was attempted, so the suite runs
under `all` (the previous behavior). Tests that exercise the switch itself
override or delete the variable with their own `monkeypatch`.

Real credentials are still never loaded under pytest — see
`notify._load_telegram_environment` (#1549) — so `all` here only reaches the
stubbed transports each test installs.
"""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _telegram_mode_all(monkeypatch):
    monkeypatch.setenv("RALPH_TELEGRAM_MODE", "all")
