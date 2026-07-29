"""Guard against NameError-at-runtime defects in the scripts layer (#1310 follow-up).

The #1310 notification migration rewrote ~63 callers and introduced FIVE separate
missing-import defects that shipped to production green:

    scripts/update_prop_farm_balances.py:405  undefined name 're'   (money path)
    scripts/scan_eval_near_misses.py:304      undefined name 're'
    scripts/bulk_refresh_winners.py:52        undefined name 'notify'
    scripts/daily_digest.py:530               undefined name 'notify'
    scripts/post_market_audit.py:5203         undefined name 'notify'

Every one of them is a NameError raised only when the alert path actually fires —
which is to say, only during an incident. In update_prop_farm_balances.py the
NameError sat above the try:, escaped the handler, and would have aborted the run
before session.commit(), silently leaving every account balance stale.

None of these files has a unit test that exercises its send path, so the whole
suite was green while five scripts were broken. A one-line static check catches
the entire class for free.

This is deliberately narrow: ONLY "undefined name" is asserted. Unused imports,
line length, and style are not this test's business — a noisy guard gets skipped.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent.parent

# Directories whose modules run as standalone scripts under systemd timers and
# cron, where a NameError surfaces only at alert time.
TARGET_GLOBS = (
    "scripts/*.py",
    "engine/src/jobs/*.py",
    "services/nt-webhook/*.py",
)


def _targets() -> list[str]:
    files: list[str] = []
    for pattern in TARGET_GLOBS:
        files.extend(str(p) for p in sorted(REPO_ROOT.glob(pattern)))
    return files


def test_no_undefined_names() -> None:
    """No module in the scripts layer may reference an unbound name."""
    pytest.importorskip(
        "pyflakes",
        reason="pyflakes not installed; this guard runs locally and in CI, not on the VPS boxes",
    )

    files = _targets()
    assert files, f"no target files found under {REPO_ROOT} — globs are wrong"

    proc = subprocess.run(
        [sys.executable, "-m", "pyflakes", *files],
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
    )

    # pyflakes exits 1 when it reports anything at all, including unused imports.
    # Only undefined names are in scope here.
    undefined = [
        line for line in proc.stdout.splitlines() if "undefined name" in line
    ]

    assert not undefined, (
        "Undefined name(s) found — these raise NameError at runtime, typically "
        "only when an alert path fires:\n  "
        + "\n  ".join(undefined)
        + "\n\nAdd the missing import. See #1310 for why this guard exists."
    )
