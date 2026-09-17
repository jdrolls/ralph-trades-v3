"""Regression tests for the #1952 discovery refresh liveness watchdog."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import subprocess
import sys
from datetime import datetime, timedelta, timezone


SCRIPT = Path(__file__).with_name("discovery-refresh-watchdog.sh")


def _timestamp(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _write_progress(path: Path, started_at: datetime | None) -> None:
    path.parent.mkdir(parents=True)
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        if started_at is not None:
            db.execute(
                "INSERT INTO meta(key, value) VALUES (?, ?)",
                ("started_at", json.dumps(_timestamp(started_at))),
            )


def _run_watchdog(
    tmp_path: Path,
    *,
    publication_age_hours: float,
    active_age_hours: float,
    missing_started_at: bool = False,
    malformed_completion: bool = False,
):
    now = datetime.now(timezone.utc)
    engine_dir = tmp_path / "engine"
    run_root = engine_dir / "state" / "discovery_refresh"
    run_root.mkdir(parents=True)
    receipt = engine_dir / "data" / "discovery_receipts" / "latest.json"
    receipt.parent.mkdir(parents=True)
    receipt.write_text(
        json.dumps(
            {
                "generation_id": "generation-test",
                "session_cutoff": _timestamp(now - timedelta(hours=1)),
            }
        )
    )

    completed_at = now - timedelta(hours=publication_age_hours)
    completed_dir = run_root / "published-run"
    completed_dir.mkdir()
    (completed_dir / "completion.json").write_text(
        json.dumps(
            {
                "status": "published",
                "completed_at": _timestamp(completed_at),
                "publication_id": "publication-test",
            }
        )
    )
    if malformed_completion:
        malformed_dir = run_root / "malformed-published-run"
        malformed_dir.mkdir()
        (malformed_dir / "completion.json").write_text("{not-json")
    _write_progress(
        run_root / "incomplete-run" / "progress.sqlite3",
        None if missing_started_at else now - timedelta(hours=active_age_hours),
    )

    # Run a copied script so the notification endpoint is hermetic and cannot
    # contact production during a failure-path test.
    script_dir = tmp_path / "bin"
    script_dir.mkdir()
    script = script_dir / SCRIPT.name
    shutil.copy2(SCRIPT, script)
    notify = script_dir / "notify.sh"
    notify.write_text("#!/bin/sh\nexit 0\n")
    notify.chmod(notify.stat().st_mode | stat.S_IXUSR)

    env = os.environ.copy()
    env.update(
        {
            "DISCOVERY_REFRESH_PYTHON": sys.executable,
            "RALPH_ENGINE_DIR": str(engine_dir),
            "DISCOVERY_REFRESH_RUN_ROOT": str(run_root),
            "DISCOVERY_REFRESH_RECEIPT": str(receipt),
        }
    )
    return subprocess.run(
        ["/bin/bash", str(script)],
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )


def test_superseded_incomplete_run_does_not_block_recovery(tmp_path: Path) -> None:
    result = _run_watchdog(
        tmp_path,
        publication_age_hours=1,
        active_age_hours=15,
    )

    assert result.returncode == 0, result.stderr
    assert "publication=publication-test" in result.stdout


def test_newer_stuck_run_still_alerts(tmp_path: Path) -> None:
    result = _run_watchdog(
        tmp_path,
        publication_age_hours=16,
        active_age_hours=15,
    )

    assert result.returncode == 1
    assert "active run deadline exceeded" in result.stderr
    assert "incomplete-run active beyond 14h" in result.stderr


def test_missing_started_at_fails_closed(tmp_path: Path) -> None:
    result = _run_watchdog(
        tmp_path,
        publication_age_hours=1,
        active_age_hours=15,
        missing_started_at=True,
    )

    assert result.returncode == 1
    assert "incomplete-run active-run metadata unreadable" in result.stderr


def test_malformed_completion_is_visible_but_valid_publication_recovers(
    tmp_path: Path,
) -> None:
    result = _run_watchdog(
        tmp_path,
        publication_age_hours=1,
        active_age_hours=15,
        malformed_completion=True,
    )

    assert result.returncode == 0, result.stderr
    assert "publication=publication-test" in result.stdout
    assert "WARN|cannot read published completion malformed-published-run" in result.stderr
