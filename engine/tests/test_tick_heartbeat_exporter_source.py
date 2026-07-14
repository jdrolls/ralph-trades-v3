"""Source-contract tests for the NT stale-tick heartbeat exporter.

The AddOn itself compiles only inside NinjaTrader on Windows. These checks keep
the restart-safety invariants reviewable in the normal Python test suite so an
empty seed list or event-only discovery cannot silently return.
"""
from pathlib import Path
import re


SOURCE = (
    Path(__file__).resolve().parents[2]
    / "services"
    / "nt-webhook"
    / "RalphTickHeartbeatExporter.cs"
).read_text(encoding="utf-8")


def _seed_contracts() -> set[str]:
    match = re.search(
        r"SEED_INSTRUMENTS\s*=\s*new string\[\]\s*\{(?P<body>.*?)\};",
        SOURCE,
        re.DOTALL,
    )
    assert match, "SEED_INSTRUMENTS initializer missing"
    return set(re.findall(r'"([A-Z0-9]+\s+[A-Z]{3}\d{2})"', match.group("body")))


def test_restart_seed_list_covers_current_enabled_roots():
    contracts = _seed_contracts()
    roots = {contract.split()[0] for contract in contracts}

    assert roots == {
        "ES", "GC", "M2K", "MES", "MGC", "MNQ",
        "NQ", "PL", "RTY", "SI", "UB", "YM",
    }


def test_account_reconnect_rescans_existing_orders_and_positions():
    assert "DiscoverExistingAccountInstruments(e.Account);" in SOURCE
    assert "foreach (Order order in acct.Orders)" in SOURCE
    assert "foreach (Position position in acct.Positions)" in SOURCE
    assert "TrySubscribeInstrument(order.Instrument);" in SOURCE
    assert "TrySubscribeInstrument(position.Instrument);" in SOURCE
