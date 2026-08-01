from __future__ import annotations

import os
import stat
import sys
import types
from pathlib import Path
from types import SimpleNamespace


# Scripts are standalone modules rather than a package. Match the established
# engine-test import idiom so these tests exercise their production import paths.
SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import check_no_mixed_entry_model as entry_model_checker  # noqa: E402
import execution_verify  # noqa: E402
import migrate_trading_day_entry_admissions as entry_model_migration  # noqa: E402


class _Rows:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return self._rows


def _install_main_import_stubs(monkeypatch, session_factory):
    """Keep CLI-path tests in-process and wholly detached from a database."""
    sqlalchemy = types.ModuleType("sqlalchemy")
    sqlalchemy.text = lambda statement: statement
    connection = types.ModuleType("src.database.connection")
    connection.SyncSessionLocal = session_factory
    monkeypatch.setitem(sys.modules, "sqlalchemy", sqlalchemy)
    monkeypatch.setitem(sys.modules, "src.database.connection", connection)


def test_entry_model_baseline_mismatch_rules():
    assert execution_verify._entry_model_baseline_mismatch(
        "trading_day", "calendar_day"
    ) is True
    # NULL names no prior counterfactual, so this is its first verification.
    assert execution_verify._entry_model_baseline_mismatch("trading_day", None) is False
    assert execution_verify._entry_model_baseline_mismatch(
        "trading_day", "trading_day"
    ) is False


def test_mismatched_entry_model_defers_before_backtest(monkeypatch):
    def unexpected_backtest_import():
        raise AssertionError("entry-model guard must short-circuit before backtesting")

    monkeypatch.setattr(execution_verify, "_import_edge_validate", unexpected_backtest_import)
    seat = {
        "id": 1390,
        "execution_status": "pending",
        "session_entry_model": "trading_day",
        "evidence_entry_model": "calendar_day",
    }

    result = execution_verify.compute_seat_verdict(seat, SimpleNamespace(), 0.0)

    assert result["status"] == "verifying"
    assert "entry_model_baseline_mismatch" in result["reason"]
    assert result["status"] not in {"execution_verified", "exec_failed"}


def test_invalid_session_entry_model_is_an_error_defer():
    result = execution_verify.compute_seat_verdict(
        {
            "id": 1391,
            "execution_status": "pending",
            "session_entry_model": "not_a_real_entry_model",
            "evidence_entry_model": None,
        },
        SimpleNamespace(),
        0.0,
    )

    assert result["status"] == "verifying"
    assert result["is_error_defer"] is True
    assert "invalid session_entry_model" in result["reason"]


def test_checker_flags_over_claims_and_buckets_pending_migration_separately():
    """Over-claiming a model is a violation; awaiting migration is not.

    A row stamped `trading_day` whose pair is NOT admitted claims a model the pair does
    not run — a genuine mixed baseline. The mirror case (admitted pair still stamped
    `calendar_day`) is internally consistent: the stamp truthfully describes calendar-day
    values, so the row is merely awaiting the migration driver. Bucketing that as a hard
    violation would fire thousands of alerts for a correct intermediate state.
    """
    pending = []
    violations = entry_model_checker.collect_violations(
        [
            # Evidence computed under a different model than the seat now trades under —
            # always a hard violation, regardless of admission state.
            {
                "id": "seat-evidence-mismatch",
                "session_entry_model": "calendar_day",
                "evidence_entry_model": "trading_day",
                "verdict": "admitted",
            },
            # Over-claim: stamped trading_day while its pair is rejected.
            {
                "id": "seat-over-claim",
                "session_entry_model": "trading_day",
                "evidence_entry_model": None,
                "verdict": "rejected_dd_headroom",
            },
            # Pending: admitted pair not yet migrated.
            {
                "id": "seat-pending",
                "session_entry_model": "calendar_day",
                "evidence_entry_model": None,
                "verdict": "admitted",
            },
        ],
        [
            {
                "id": "winner-over-claim",
                "metrics_entry_model": "trading_day",
                "verdict": "rejected_no_cushion",
            },
            {
                "id": "winner-pending",
                "metrics_entry_model": "calendar_day",
                "verdict": "admitted",
            },
        ],
        pending,
    )

    assert {item["class"] for item in violations} == {
        "seat_evidence_baseline",
        "seat_admission_model",
        "winner_metrics_baseline",
    }
    assert {item["id"] for item in violations} == {
        "seat-evidence-mismatch",
        "seat-over-claim",
        "winner-over-claim",
    }
    # The pending rows must be surfaced, not swallowed — an invisible pending migration
    # is how the mixed baseline eventually happens. `seat-evidence-mismatch` appears in
    # BOTH buckets by design: its stored evidence is a hard violation, and separately its
    # admitted pair has not been migrated yet. The two checks are independent.
    assert {item["id"] for item in pending} == {
        "seat-evidence-mismatch",
        "seat-pending",
        "winner-pending",
    }
    assert {item["class"] for item in pending} == {
        "seat_admission_model",
        "winner_metrics_baseline",
    }


def test_checker_pending_migration_does_not_fail_the_run():
    """An admitted-but-unmigrated population passes with a non-zero pending count."""
    pending = []
    violations = entry_model_checker.collect_violations(
        [{"id": "s1", "session_entry_model": "calendar_day",
          "evidence_entry_model": None, "verdict": "admitted"}],
        [{"id": "w1", "metrics_entry_model": "calendar_day", "verdict": "admitted"}],
        pending,
    )
    assert violations == []
    assert len(pending) == 2


def test_checker_empty_input_is_a_nonzero_error_not_a_clean_pass(monkeypatch, capsys):
    class EmptyDatabase:
        def __init__(self):
            self.closed = False

        def execute(self, _statement):
            return _Rows([])

        def close(self):
            self.closed = True

    database = EmptyDatabase()
    _install_main_import_stubs(monkeypatch, lambda: database)
    monkeypatch.setattr(entry_model_checker, "send_alert", lambda _result: None)

    assert entry_model_checker.main(["--json"]) == 1

    captured = capsys.readouterr()
    assert "input set empty" in captured.err.lower()
    assert "clean bill of health" in captured.err.lower()
    assert database.closed is True


def test_checker_alerts_warning_on_violation_and_not_on_clean_run(monkeypatch, tmp_path):
    notify_log = tmp_path / "notify.log"
    notify_stub = tmp_path / "notify.sh"
    notify_stub.write_text(
        "#!/bin/sh\nprintf '%s\\n' \"$*\" >> \"$NOTIFY_LOG\"\n",
        encoding="utf-8",
    )
    notify_stub.chmod(notify_stub.stat().st_mode | stat.S_IXUSR)
    assert not notify_stub.is_symlink()
    monkeypatch.setenv("NOTIFY_LOG", str(notify_log))
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ.get("PATH", ""))

    entry_model_checker.send_alert({"verdict": "fail", "violations": [{"class": "test"}]})

    delivered = notify_log.read_text(encoding="utf-8")
    assert "--severity WARNING" in delivered
    assert "--type entry_model_invariant" in delivered

    notify_log.unlink()
    entry_model_checker.send_alert({"verdict": "pass", "violations": []})
    assert not notify_log.exists()


def test_migration_dry_run_has_no_writes_and_prints_zero_seat_counts(monkeypatch, capsys):
    class DryRunDatabase:
        def __init__(self):
            self.statements = []
            self.closed = False

        def execute(self, statement):
            self.statements.append(statement)
            # No admitted pairs makes build_plan return before it inspects seats/winners.
            return _Rows([])

        def close(self):
            self.closed = True

    database = DryRunDatabase()
    _install_main_import_stubs(monkeypatch, lambda: database)

    assert entry_model_migration.main(["--dry-run"]) == 0

    output = capsys.readouterr().out
    assert "mode=dry-run" in output
    assert "seats_admitted=0" in output
    assert "seats_evidence_reset=0" in output
    assert "seats_globex_reachable=0" in output
    assert "DRY_RUN: no database writes performed" in output
    assert database.closed is True
    assert all(
        "UPDATE" not in statement.upper()
        and "INSERT" not in statement.upper()
        and "DELETE" not in statement.upper()
        for statement in database.statements
    )
