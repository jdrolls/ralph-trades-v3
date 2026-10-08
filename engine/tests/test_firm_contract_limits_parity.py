"""Keep #2114's SQL contract-limit seed aligned with the Python authority."""

import re
from pathlib import Path

from src.core.firm_configs import ALL_FIRM_CONFIGS, APEX_ACCOUNTS, get_firm_config


MIGRATION = Path(__file__).parents[2] / "scripts/migrate_2026-10-08_2114_grant_seat_role_and_scale.sql"


def _migration_limits() -> dict[tuple[str, int], tuple[int, int]]:
    text = MIGRATION.read_text()
    values = text.split("INSERT INTO firm_contract_limits", 1)[1].split("ON CONFLICT", 1)[0]
    rows = re.findall(
        r"\('([a-z]+)',(\d+),(\d+),(\d+),'engine/src/core/firm_configs\.py'\)", values
    )
    return {(firm, int(size)): (int(eval_max), int(pa_max)) for firm, size, eval_max, pa_max in rows}


def test_firm_contract_limit_seed_exactly_matches_python_configs() -> None:
    configs = {**ALL_FIRM_CONFIGS, "apex": APEX_ACCOUNTS}
    expected = {
        (firm, size): (config.eval_max_contracts, config.pa_max_contracts)
        for firm, accounts in configs.items()
        for size, config in accounts.items()
    }
    seeded = _migration_limits()

    assert seeded.keys() == expected.keys(), (
        f"missing={expected.keys() - seeded.keys()}, extra={seeded.keys() - expected.keys()}"
    )
    assert seeded == expected
    # Exercise the public resolver too, rather than trusting registry shape alone.
    for (firm, size), limits in expected.items():
        config = get_firm_config(firm, size)
        assert limits == (config.eval_max_contracts, config.pa_max_contracts)
