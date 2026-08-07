"""Issue #1414 item 3: broker-side account joins use COALESCE(broker_account_name, name)."""

from __future__ import annotations

import os
from pathlib import Path
import re


SKIPPED_DIRECTORY_NAMES = {
    ".git",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    ".next",
    "dist",
    "build",
}
BROKER_SIDE_SUFFIXES = {".py", ".ts", ".sql", ".md"}
DEAD_JOIN_PATTERN = re.compile(
    r"(?:account|sim_account)[a-z_]*\s*=\s*(?:sa|s)\.name\b"
)


# Markers that identify the repo root. Deliberately NOT `.git`: the canonical way
# engine tests are verified on ralph-discovery is `git archive HEAD | tar -x`, which
# strips `.git` entirely. Anchoring on `.git` made this guard SKIP in exactly the
# harness that runs it — a fail-open guard is not a guard (the vacuous-gate class,
# ralph #1100). These markers survive `git archive`.
REPO_ROOT_MARKERS = ("engine", "scripts", "docs")

# Sentinel proving the scan actually reached the real source tree. If the walk
# completes without seeing this line, the scan was vacuous and the test FAILS
# rather than passing on an empty input set.
SENTINEL_PATH = Path("engine/src/jobs/fill_parity_check.py")
SENTINEL_LINE = "COALESCE(sa.broker_account_name, sa.name)"


def find_repo_root(start: Path) -> Path | None:
    """Return the closest ancestor holding every REPO_ROOT_MARKERS entry."""
    resolved_start = start.resolve()
    for candidate in (resolved_start, *resolved_start.parents):
        if all((candidate / marker).is_dir() for marker in REPO_ROOT_MARKERS):
            return candidate
    return None


def find_dead_joins(text: str, path: Path) -> list[tuple[Path, int, str]]:
    """Return bare sim-account-name broker joins in one source text value."""
    offenders: list[tuple[Path, int, str]] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        if DEAD_JOIN_PATTERN.search(line) and "COALESCE(" not in line.upper():
            offenders.append((path, lineno, line.strip()))
    return offenders


def scan_repo_for_dead_joins(repo_root: Path) -> list[tuple[Path, int, str]]:
    """Scan source and runbook files, excluding generated and dependency trees."""
    this_test = Path(__file__).resolve()
    offenders: list[tuple[Path, int, str]] = []

    for directory, subdirectories, filenames in os.walk(repo_root):
        subdirectories[:] = [
            name for name in subdirectories if name not in SKIPPED_DIRECTORY_NAMES
        ]
        for filename in filenames:
            path = Path(directory, filename)
            if path.suffix not in BROKER_SIDE_SUFFIXES or path.resolve() == this_test:
                continue
            try:
                text = path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                continue
            offenders.extend(find_dead_joins(text, path))

    return offenders


def test_no_broker_side_join_uses_bare_sim_account_name() -> None:
    repo_root = find_repo_root(Path(__file__).parent)
    assert repo_root is not None, (
        "could not locate the repo root by walking up from this test looking for "
        f"{REPO_ROOT_MARKERS}. This guard FAILS rather than skips: a guard that "
        "silently no-ops is worse than no guard."
    )

    sentinel = repo_root / SENTINEL_PATH
    assert SENTINEL_LINE in sentinel.read_text(encoding="utf-8"), (
        f"scan sentinel missing — {SENTINEL_PATH} does not contain "
        f"{SENTINEL_LINE!r}. Either the fix regressed or the scan is pointed at "
        "the wrong tree; either way this guard is not proving what it claims."
    )

    offenders = scan_repo_for_dead_joins(repo_root)

    assert not offenders, (
        "Broker-side account joins must use COALESCE(sa.broker_account_name, sa.name):\n"
        + "\n".join(
            f"{path}:{lineno}: {line} — use COALESCE(sa.broker_account_name, sa.name)"
            for path, lineno, line in offenders
        )
    )


def test_dead_join_detection_is_load_bearing() -> None:
    sample = """\
WHERE account = sa.name
WHERE account = COALESCE(sa.broker_account_name, sa.name)
"""

    offenders = find_dead_joins(sample, Path("synthetic.sql"))

    assert offenders == [(Path("synthetic.sql"), 1, "WHERE account = sa.name")]
