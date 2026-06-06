"""Tests for deploy-time CrossTrade account-name validation (issue #444)."""

from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest


class _FakeCrossTradeAuth:
    pass


class _FakeCrossTradeClient:
    def __init__(self, auth: object) -> None:
        self.auth = auth

    async def get_accounts(self) -> list[dict[str, str]]:
        return []

    async def close(self) -> None:
        return None


def _fake_get_db() -> object:
    raise AssertionError("resolve_targets should be monkeypatched in these tests")


def _fake_text(sql: str) -> str:
    return sql


def _load_script() -> ModuleType:
    script_path = (
        Path(__file__).resolve().parents[1]
        / "scripts"
        / "validate_deploy_account_names.py"
    )
    spec = importlib.util.spec_from_file_location(
        "validate_deploy_account_names_under_test",
        script_path,
    )
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)

    fake_src = ModuleType("src")
    fake_src.__path__ = []
    fake_database = ModuleType("src.database")
    fake_database.__path__ = []
    fake_connection = ModuleType("src.database.connection")
    fake_connection.get_db = _fake_get_db
    fake_crosstrade = ModuleType("src.crosstrade")
    fake_crosstrade.__path__ = []
    fake_auth = ModuleType("src.crosstrade.auth")
    fake_auth.CrossTradeAuth = _FakeCrossTradeAuth
    fake_client = ModuleType("src.crosstrade.client")
    fake_client.CrossTradeClient = _FakeCrossTradeClient
    fake_sqlalchemy = ModuleType("sqlalchemy")
    fake_sqlalchemy.text = _fake_text

    stub_modules = {
        "src": fake_src,
        "src.database": fake_database,
        "src.database.connection": fake_connection,
        "src.crosstrade": fake_crosstrade,
        "src.crosstrade.auth": fake_auth,
        "src.crosstrade.client": fake_client,
        "sqlalchemy": fake_sqlalchemy,
    }
    originals = {name: sys.modules.get(name) for name in stub_modules}
    try:
        sys.modules.update(stub_modules)
        spec.loader.exec_module(module)
    finally:
        for name, original in originals.items():
            if original is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = original

    return module


def _run_main(
    monkeypatch: pytest.MonkeyPatch,
    *,
    targets: dict[str, list[str]],
    accounts: list[dict[str, Any]] | Exception,
) -> tuple[int, ModuleType]:
    module = _load_script()

    def fake_resolve_targets(**kwargs: object) -> dict[str, list[str]]:
        return targets

    async def fake_fetch_accounts() -> list[dict[str, Any]]:
        if isinstance(accounts, Exception):
            raise accounts
        return accounts

    monkeypatch.setattr(module, "resolve_targets", fake_resolve_targets)
    monkeypatch.setattr(module, "fetch_crosstrade_accounts", fake_fetch_accounts)

    code = asyncio.run(module.main(["--strategy-id", "56"]))
    return code, module


def test_both_match_exits_zero(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    code, _module = _run_main(
        monkeypatch,
        targets={
            "broker_account_names": ["SimCT-1"],
            "follower_account_names": ["APEX2573690000054"],
        },
        accounts=[
            {"name": "SimCT-1"},
            {"name": "APEX2573690000054"},
        ],
    )

    output = capsys.readouterr().out
    assert code == 0
    assert "[OK] all deploy account names verified against CrossTrade /accounts" in output
    assert "[FAIL]" not in output


def test_sim_master_mismatch_exits_one_with_fail_line(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    code, _module = _run_main(
        monkeypatch,
        targets={
            "broker_account_names": ["SimCT-1"],
            "follower_account_names": ["APEX2573690000054"],
        },
        accounts=[
            {"name": "SimCT-2"},
            {"name": "APEX2573690000054"},
        ],
    )

    output = capsys.readouterr().out
    assert code == 1
    assert "[FAIL] broker_account_name=SimCT-1 not found in CrossTrade /accounts" in output


def test_follower_mismatch_exits_one_with_fail_line(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    code, _module = _run_main(
        monkeypatch,
        targets={
            "broker_account_names": ["SimCT-1"],
            "follower_account_names": ["APEX-257369-54"],
        },
        accounts=[
            {"name": "SimCT-1"},
            {"name": "APEX2573690000054"},
        ],
    )

    output = capsys.readouterr().out
    assert code == 1
    assert (
        "[FAIL] follower_account_name=APEX-257369-54 not found in CrossTrade /accounts"
        in output
    )


def test_get_accounts_empty_fails_closed_with_distinct_message(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    code, _module = _run_main(
        monkeypatch,
        targets={
            "broker_account_names": ["SimCT-1"],
            "follower_account_names": ["APEX2573690000054"],
        },
        accounts=[],
    )

    output = capsys.readouterr().out
    assert code == 2
    assert "[FAIL] could not verify: CrossTrade /accounts returned empty" in output


def test_get_accounts_raise_fails_closed_with_distinct_message(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    code, _module = _run_main(
        monkeypatch,
        targets={
            "broker_account_names": ["SimCT-1"],
            "follower_account_names": ["APEX2573690000054"],
        },
        accounts=RuntimeError("ct down"),
    )

    output = capsys.readouterr().out
    assert code == 2
    assert "[FAIL] could not verify: CrossTrade /accounts unavailable (ct down)" in output
