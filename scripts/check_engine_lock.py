#!/usr/bin/env python3
"""Fail if engine/pyproject.toml dependencies are missing from the lockfile.

Compares PEP 503-normalized names from ``[project].dependencies`` against
``engine/requirements.lock``. ``--dev`` also requires
``[project.optional-dependencies].dev`` in ``engine/requirements-dev.lock``.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence


_REQ_NAME = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)")
_LOCK_NAME = re.compile(
    r"^([A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[^\]]*\])?\s*==\s*\S+"
)


def pep503_name(name: str) -> str:
    """Normalize a distribution name per PEP 503."""
    return re.sub(r"[-_.]+", "-", name).lower()


def requirement_project_name(spec: str) -> str:
    """Return the project name from a PEP 508 requirement string."""
    raw = spec.split("#", 1)[0].split(";", 1)[0].strip()
    match = _REQ_NAME.match(raw)
    if not match:
        raise ValueError(f"unable to parse requirement name: {spec!r}")
    return match.group(1)


def find_repo_root(start: Path | None = None) -> Path:
    """Resolve repo root as the parent of ``engine/`` or the git toplevel."""
    here = start if start is not None else Path(__file__).resolve()
    cursor = here if here.is_dir() else here.parent
    for candidate in [cursor, *cursor.parents]:
        if (candidate / "engine" / "pyproject.toml").is_file():
            return candidate
    git_root = _git_toplevel(cursor)
    if git_root is not None and (git_root / "engine" / "pyproject.toml").is_file():
        return git_root
    raise FileNotFoundError(
        "Unable to resolve repo root (parent of engine/ or git toplevel)"
    )


def _git_toplevel(cwd: Path) -> Path | None:
    try:
        completed = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=cwd,
            check=False,
            capture_output=True,
            text=True,
        )
    except OSError:
        return None
    if completed.returncode != 0:
        return None
    toplevel = completed.stdout.strip()
    return Path(toplevel) if toplevel else None


def load_pyproject_dependencies(
    pyproject: Path, *, extra: str | None = None
) -> tuple[str, ...]:
    """Return declared project names from pyproject.toml (declaration order)."""
    with pyproject.open("rb") as handle:
        data = tomllib.load(handle)
    project = data.get("project") or {}
    if extra is None:
        specs = project.get("dependencies") or []
    else:
        optionals = project.get("optional-dependencies") or {}
        if extra not in optionals:
            raise KeyError(
                f"{pyproject} has no [project.optional-dependencies].{extra}"
            )
        specs = optionals[extra]
    names: list[str] = []
    seen: set[str] = set()
    for spec in specs:
        if not isinstance(spec, str):
            continue
        name = requirement_project_name(spec)
        key = pep503_name(name)
        if key in seen:
            continue
        seen.add(key)
        names.append(name)
    return tuple(names)


def load_lock_names(lock_path: Path) -> set[str]:
    """Return PEP 503 names from ``name==version`` lock lines."""
    names: set[str] = set()
    for line in lock_path.read_text(encoding="utf-8").splitlines():
        stripped = line.split("#", 1)[0].strip()
        if not stripped or stripped.startswith("-"):
            continue
        stripped = stripped.split(";", 1)[0].strip()
        match = _LOCK_NAME.match(stripped)
        if match:
            names.add(pep503_name(match.group(1)))
    return names


def missing_from_lock(
    required_names: Sequence[str], locked_names: set[str]
) -> tuple[str, ...]:
    """Return declared names whose PEP 503 form is absent from the lock."""
    return tuple(
        name for name in required_names if pep503_name(name) not in locked_names
    )


@dataclass(frozen=True)
class LockCheckResult:
    missing: tuple[str, ...]
    error: str | None = None

    @property
    def ok(self) -> bool:
        return not self.missing and self.error is None


def check(*, include_dev: bool = False, root: Path | None = None) -> LockCheckResult:
    """Compare pyproject runtime (and optional dev) deps against lockfiles."""
    repo = root if root is not None else find_repo_root()
    pyproject = repo / "engine" / "pyproject.toml"
    runtime_lock = repo / "engine" / "requirements.lock"
    if not pyproject.is_file():
        return LockCheckResult(missing=(), error=f"missing pyproject: {pyproject}")
    if not runtime_lock.is_file():
        return LockCheckResult(missing=(), error=f"missing lock file: {runtime_lock}")

    missing = missing_from_lock(
        load_pyproject_dependencies(pyproject),
        load_lock_names(runtime_lock),
    )

    if include_dev:
        dev_lock = repo / "engine" / "requirements-dev.lock"
        if not dev_lock.is_file():
            return LockCheckResult(
                missing=(),
                error=(
                    f"--dev requested but {dev_lock} does not exist. "
                    "Compile [project.optional-dependencies].dev into "
                    "engine/requirements-dev.lock."
                ),
            )
        try:
            dev_required = load_pyproject_dependencies(pyproject, extra="dev")
        except KeyError as exc:
            return LockCheckResult(missing=(), error=str(exc))
        missing = missing + missing_from_lock(dev_required, load_lock_names(dev_lock))

    return LockCheckResult(missing=missing)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dev",
        action="store_true",
        help=(
            "Also require [project.optional-dependencies].dev in "
            "engine/requirements-dev.lock"
        ),
    )
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        result = check(include_dev=args.dev)
    except FileNotFoundError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if result.error:
        print(result.error, file=sys.stderr)
        return 1
    if result.missing:
        print("MISSING:")
        for name in result.missing:
            print(name)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
