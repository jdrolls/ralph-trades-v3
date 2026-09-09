#!/usr/bin/env python3
"""Import every runtime dependency declared in engine/pyproject.toml.

Run after the locked environment is installed. Exit 1 if any import fails.
"""

from __future__ import annotations

import argparse
import importlib
import sys
from pathlib import Path
from typing import Sequence

_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from check_engine_lock import (  # noqa: E402
    find_repo_root,
    load_pyproject_dependencies,
    pep503_name,
)

# Keys are PEP 503 names; values are the importable module.
_IMPORT_NAME_OVERRIDES = {
    "pandas-market-calendars": "pandas_market_calendars",
    "psycopg2-binary": "psycopg2",
    "python-dotenv": "dotenv",
    "scikit-learn": "sklearn",
    "scikit-optimize": "skopt",
    "ib-async": "ib_async",
    "pydantic-settings": "pydantic_settings",
}

HEAVY_MODULES = frozenset(
    {
        "numba",
        "sklearn",
        "skopt",
        "vectorbt",
        "databento",
        "ib_async",
        "hmmlearn",
    }
)


def requirement_to_module(name: str) -> str:
    """Map a requirement/project name to its importable module."""
    normalized = pep503_name(name)
    if normalized in _IMPORT_NAME_OVERRIDES:
        return _IMPORT_NAME_OVERRIDES[normalized]
    return normalized.replace("-", "_")


def check_imports(
    *,
    skip_heavy: bool = False,
    root: Path | None = None,
) -> list[tuple[str, str, BaseException | None]]:
    """Return (requirement, module, error-or-None) for each runtime dependency."""
    repo = root if root is not None else find_repo_root()
    pyproject = repo / "engine" / "pyproject.toml"
    results: list[tuple[str, str, BaseException | None]] = []
    for req_name in load_pyproject_dependencies(pyproject):
        module = requirement_to_module(req_name)
        if skip_heavy and module in HEAVY_MODULES:
            continue
        try:
            importlib.import_module(module)
        except Exception as exc:  # noqa: BLE001 — surface any import failure
            results.append((req_name, module, exc))
        else:
            results.append((req_name, module, None))
    return results


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--skip-heavy",
        action="store_true",
        help=(
            "Skip heavy modules "
            f"({', '.join(sorted(HEAVY_MODULES))}) for a lighter CI job"
        ),
    )
    args = parser.parse_args(list(argv) if argv is not None else None)
    failed = False
    for req_name, module, error in check_imports(skip_heavy=args.skip_heavy):
        if error is None:
            print(f"OK {module}")
        else:
            print(f"FAIL {req_name}: {error}")
            failed = True
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
