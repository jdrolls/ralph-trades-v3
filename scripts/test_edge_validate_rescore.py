#!/usr/bin/env python3
"""Offline contract tests for the #1474 ``--rescore-validated`` batch.

These tests deliberately use recording stubs: re-scoring an already validated winner
must be testable without a database, a seat table mutation, or a notification transport.
"""
from __future__ import annotations

import contextlib
import os
import sys
import types
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import edge_validate  # noqa: E402


@pytest.fixture(autouse=True)
def sqlalchemy_text_shim(monkeypatch):
    """Keep the SQL-shape tests offline even on a minimal interpreter."""
    sqlalchemy = types.ModuleType("sqlalchemy")
    sqlalchemy.text = lambda sql: sql
    monkeypatch.setitem(sys.modules, "sqlalchemy", sqlalchemy)


class RecordingDb:
    def __init__(self, rowcount=1, rows=None):
        self.rowcount = rowcount
        self.rows = list(rows or [])
        self.calls = []
        self.commits = 0

    def execute(self, sql, params=None):
        self.calls.append((str(sql), dict(params or {})))
        return self

    def fetchall(self):
        return self.rows

    def commit(self):
        self.commits += 1

    def begin_nested(self):
        return contextlib.nullcontext()


def verdict(*, winner_id="winner-1", status="edge_rejected", is_rescore=True,
            batch="june-2026", prior="edge_validated"):
    return {
        "winner_id": winner_id,
        "strategy_type": "trend",
        "instrument": "ES.v.0",
        "edge_status": status,
        "reason": "synthetic",
        "oos_expectancy": -1.25,
        "oos_ci_low": -2.0,
        "oos_trade_count": 31,
        "error": None,
        "is_error_defer": False,
        "is_appeal": False,
        "appeal_consumed": False,
        "appeal_ci_confidence": None,
        "is_rescore": is_rescore,
        "rescore_batch": batch,
        "prior_verdict": prior,
        "edge_gate_version": "edge_validate/2.1",
        "edge_fill_model": "pessimistic+conservative_tp",
        "edge_oos_start": None,
        "edge_oos_end": None,
    }


def persist_kwargs(*, rescore_batch=None):
    return dict(
        gate_version="edge_validate/2.1",
        fill_model="pessimistic+conservative_tp",
        oos_start=None,
        oos_end=None,
        dry_run=False,
        appeal_consumed=False,
        appeal_ci_confidence=None,
        rescore_batch=rescore_batch,
    )


def test_rescore_provenance_stamps_every_result_and_rejects_broken_payload():
    rows = [verdict(winner_id="w-1", batch=None), verdict(winner_id="w-2", batch=None)]
    returned = edge_validate.assert_rescore_provenance(rows, "batch-1474")
    assert returned is rows
    assert [row["rescore_batch"] for row in rows] == ["batch-1474", "batch-1474"]

    # A producer that loses the mode marker would otherwise fall through to the normal
    # UPDATE and silently destroy the only copy of the June verdict.
    missing_mode = verdict()
    missing_mode.pop("is_rescore")
    with pytest.raises(RuntimeError, match="is_rescore"):
        edge_validate.assert_rescore_provenance([missing_mode], "batch-1474")

    # Plumbing can be correct while the payload is not: an absent original verdict is
    # partial provenance, not a nullable convenience value.
    missing_snapshot = verdict()
    missing_snapshot.pop("prior_verdict")
    with pytest.raises(RuntimeError, match="prior_verdict|snapshot|provenance"):
        edge_validate.assert_rescore_provenance([missing_snapshot], "batch-1474")


@pytest.mark.parametrize(
    "mutate, message",
    [
        (lambda r: r.update(is_appeal=True), "both a cohort re-score and an appeal"),
        (lambda r: r.update(rescore_batch=None), "no batch tag"),
        (lambda r: r.update(is_rescore=False), "tag without is_rescore"),
    ],
)
def test_persist_result_refuses_impossible_rescore_combinations(mutate, message):
    row = verdict()
    mutate(row)
    with pytest.raises(RuntimeError, match=message):
        edge_validate.persist_result(RecordingDb(), row, dry_run=False)


def test_rescore_apply_snapshots_old_verdict_and_never_targets_seats():
    db = RecordingDb()
    edge_validate._persist(
        db, "winner-1", "edge_rejected", -1.25, -2.0, 31,
        **persist_kwargs(rescore_batch="june-2026"),
    )
    assert len(db.calls) == 1
    sql, params = db.calls[0]
    normalized = " ".join(sql.split())

    assert "UPDATE winners SET" in normalized
    assert "live_strategies" not in sql
    assert "forward_test_bench" not in sql
    assert params["rtag"] == "june-2026"
    assert params["s"] == "edge_rejected", "new verdict must be written separately"
    for column in (
        "edge_rescore_batch", "edge_rescore_at", "edge_prior_verdict",
        "edge_prior_verdict_at", "edge_prior_gate_version", "edge_prior_fill_model",
        "edge_prior_oos_n", "edge_prior_oos_expectancy", "edge_prior_oos_ci_low",
    ):
        assert column in sql
    for column in (
        "edge_prior_verdict", "edge_prior_verdict_at", "edge_prior_gate_version",
        "edge_prior_fill_model", "edge_prior_oos_n", "edge_prior_oos_expectancy",
        "edge_prior_oos_ci_low",
    ):
        assert f"{column} = COALESCE({column}," in normalized
    assert "edge_prior_verdict = COALESCE(edge_prior_verdict, edge_status)" in normalized
    assert "edge_rescore_batch IS DISTINCT FROM :rtag" in normalized


def test_rescore_apply_refuses_an_already_rescored_row():
    db = RecordingDb(rowcount=0)
    with pytest.raises(RuntimeError, match="already.*re-scored|re-scored by batch"):
        edge_validate._persist(
            db, "winner-1", "edge_rejected", -1.25, -2.0, 31,
            **persist_kwargs(rescore_batch="june-2026"),
        )


def test_legacy_persist_update_is_unchanged_without_rescore_tag():
    db = RecordingDb()
    edge_validate._persist(
        db, "winner-1", "discovered", None, None, 0,
        **persist_kwargs(),
    )
    sql, params = db.calls[0]
    assert sql.strip() == """
            UPDATE winners SET
                edge_status       = :s,
                edge_validated_at = :va,
                edge_scored_at    = :sa,
                edge_gate_version = :gv,
                edge_fill_model   = :fm,
                edge_oos_start    = :os,
                edge_oos_end      = :oe,
                oos_expectancy    = :e,
                oos_ci_low        = :c,
                oos_trade_count   = :n
            WHERE id = :wid
        """.strip()
    assert "rtag" not in params
    assert "edge_rescore" not in sql and "edge_prior" not in sql


def test_rescore_query_is_date_scoped_bounded_and_resumable():
    rows = [
        ("in-range", "trend", "ES.v.0", {}, "2026-01-01", "2026-01-01",
         "edge_validated", "active", 1.0),
    ]
    db = RecordingDb(rows=rows)
    args = SimpleNamespace(
        rescore_validated=True, rescore_from="2026-06-01", rescore_to="2026-07-01",
        rescore_batch_tag="june-2026", rescore_batch_size=17, winner_id=None,
        strategy_id=None, include_all_statuses=False, appeal_batch_size=200, limit=None,
    )
    winners = edge_validate._load_winners(db, args, appeals_enabled=False)
    sql, params = db.calls[0]
    normalized = " ".join(sql.split())
    assert "edge_validated_at >= :rfrom" in normalized
    assert "edge_validated_at < :rto" in normalized
    assert "edge_rescore_batch IS DISTINCT FROM :rtag" in normalized
    assert "ORDER BY edge_validated_at ASC, id ASC LIMIT :rlim" in normalized
    assert params == {"rfrom": "2026-06-01", "rto": "2026-07-01", "rtag": "june-2026", "rlim": 17}
    assert winners[0]["_rescore"] is True
    assert winners[0]["prior_verdict"] == "edge_validated"


def test_seat_warnings_are_per_seat_and_defer_is_not_a_downgrade():
    seats = {
        "winner-1": [
            {"kind": "live", "id": "live-1", "label": "live trend"},
            {"kind": "bench", "id": "bench-1", "label": "bench trend"},
        ],
        "winner-2": [{"kind": "live", "id": "live-2", "label": "unchanged"}],
    }
    warnings = edge_validate.seat_downgrade_warnings(
        [
            verdict(winner_id="winner-1", status="edge_rejected"),
            verdict(winner_id="winner-2", status="edge_validated"),
            verdict(winner_id="winner-3", status="edge_rejected"),
            verdict(winner_id="winner-1", status="discovered"),
        ],
        seats,
    )
    assert [(w["seat_kind"], w["seat_id"], w["winner_id"]) for w in warnings] == [
        ("live", "live-1", "winner-1"), ("bench", "bench-1", "winner-1"),
    ]
    assert all(w["new_status"] == "edge_rejected" for w in warnings)


def test_seat_warning_emission_never_notifies_dry_runs_and_contains_failures(capsys):
    warnings = [
        {"winner_id": "winner-1", "seat_kind": "live", "seat_id": "l-1",
         "seat_label": "live trend", "new_status": "edge_rejected", "reason": "CI"},
        {"winner_id": "winner-1", "seat_kind": "bench", "seat_id": "b-1",
         "seat_label": "bench trend", "new_status": "edge_rejected", "reason": "CI"},
    ]
    calls = []
    edge_validate.emit_seat_downgrade_warnings(warnings, dry_run=True, notifier=calls.append)
    assert calls == []
    assert capsys.readouterr().out.count("RESCORE-SEAT-DOWNGRADE") == 2

    edge_validate.emit_seat_downgrade_warnings(warnings, dry_run=False, notifier=calls.append)
    assert calls == warnings

    def broken_notifier(_warning):
        raise RuntimeError("transport unavailable")

    edge_validate.emit_seat_downgrade_warnings(warnings, dry_run=False, notifier=broken_notifier)
    assert "could not deliver" in capsys.readouterr().out


def test_distribution_report_has_correct_attrition_and_marker_on_every_line():
    winners = [
        {"id": "w1", "strategy_type_id": "trend", "instrument_id": "ES.v.0"},
        {"id": "w2", "strategy_type_id": "meanrev", "instrument_id": "NQ.v.0"},
        {"id": "w3", "strategy_type_id": "trend", "instrument_id": "ES.v.0"},
    ]
    results = [
        verdict(winner_id="w1", status="edge_rejected"),
        verdict(winner_id="w2", status="edge_validated"),
        verdict(winner_id="w3", status="discovered"),
    ]
    warnings = [{"winner_id": "w1", "seat_kind": "live", "seat_id": "l1",
                 "seat_label": "live", "new_status": "edge_rejected", "reason": "CI"}]
    report = edge_validate.rescore_distribution_report(
        winners, results, warnings, batch_tag="june-2026", date_from="2026-06-01",
        date_to="2026-07-01", gate_version="edge_validate/2.1",
        fill_model="pessimistic+conservative_tp", dry_run=True, selected_total=3,
    )
    assert "attrition: 1/2 (50.0%)" in report
    assert "edge_validated -> edge_rejected" in report
    assert "ZERO SEAT MUTATIONS" in report
    assert all(line.startswith(edge_validate.RESCORE_REPORT_MARKER)
               for line in report.splitlines() if line.strip())

    undefined = edge_validate.rescore_distribution_report(
        winners[:1], [verdict(winner_id="w1", status="discovered")], [],
        batch_tag="june-2026", date_from="2026-06-01", date_to="2026-07-01",
        gate_version="edge_validate/2.1", fill_model="pessimistic+conservative_tp",
        dry_run=True,
    )
    assert "attrition: undefined (0 decided verdicts)" in undefined


def test_build_parser_accepts_a_complete_rescore_request():
    parser = edge_validate.build_parser()
    args = parser.parse_args([
        "--rescore-validated", "--rescore-from", "2026-06-01",
        "--rescore-to", "2026-07-01", "--rescore-batch-size", "17",
        "--rescore-batch-tag", "june-2026",
    ])
    assert args.rescore_validated is True
    assert str(args.rescore_from) == "2026-06-01"
    assert str(args.rescore_to) == "2026-07-01"
    assert args.rescore_batch_size == 17
    assert args.rescore_batch_tag == "june-2026"


@pytest.mark.parametrize(
    "argv, error",
    [
        (["--rescore-from", "2026-06-01"], "without --rescore-validated"),
        (["--rescore-validated"], "requires both --rescore-from and --rescore-to"),
        (["--rescore-validated", "--rescore-from", "2026-07-01", "--rescore-to", "2026-06-01"], "must be before"),
        (["--rescore-validated", "--rescore-from", "2026-06-01", "--rescore-to", "2026-07-01", "--include-all-statuses"], "--include-all-statuses"),
        (["--rescore-validated", "--rescore-from", "2026-06-01", "--rescore-to", "2026-07-01", "--tp-optimistic-fill"], "--tp-optimistic-fill"),
        (["--rescore-validated", "--rescore-from", "2026-06-01", "--rescore-to", "2026-07-01", "--winner-id", "w-1"], "--winner-id"),
        (["--rescore-validated", "--rescore-from", "2026-06-01", "--rescore-to", "2026-07-01", "--rescore-batch-size", "0"], "batch-size must be >= 1"),
    ],
)
def test_rescore_argument_gates_refuse_ambiguous_or_unbounded_runs(monkeypatch, capsys, argv, error):
    # All invalid combinations must fail before the DB import; this keeps the gate pure.
    monkeypatch.setattr(sys, "argv", ["edge_validate.py", *argv])
    with pytest.raises(SystemExit):
        edge_validate.main()
    assert error in capsys.readouterr().err


def test_dry_run_persists_nothing_but_prints_distribution_report(monkeypatch, capsys):
    """The report is evidence, not a reason to let --dry-run advance the batch cursor."""
    db = RecordingDb()

    @contextlib.contextmanager
    def get_db():
        yield db

    connection = types.ModuleType("src.database.connection")
    connection.get_db = get_db
    database = types.ModuleType("src.database")
    database.connection = connection
    src = types.ModuleType("src")
    src.database = database
    monkeypatch.setitem(sys.modules, "src", src)
    monkeypatch.setitem(sys.modules, "src.database", database)
    monkeypatch.setitem(sys.modules, "src.database.connection", connection)

    selected = [{"id": "w-1", "edge_status": "edge_validated", "_rescore": True,
                 "strategy_type_id": "trend", "instrument_id": "ES.v.0"}]
    row = verdict(winner_id="w-1", status="edge_rejected", batch=None)
    monkeypatch.setattr(edge_validate, "appeal_schema_present", lambda _db: True)
    monkeypatch.setattr(edge_validate, "_load_winners", lambda _db, _args, **_kw: selected)
    monkeypatch.setattr(edge_validate, "_conservative_slippage_eta", lambda: 0.1)
    monkeypatch.setattr(edge_validate, "compute_all_winner_verdicts", lambda *_args: [row])
    monkeypatch.setattr(edge_validate, "_report_overturn_rate", lambda *_args, **_kw: None)
    monkeypatch.setattr(sys, "argv", [
        "edge_validate.py", "--dry-run", "--rescore-validated",
        "--rescore-from", "2026-06-01", "--rescore-to", "2026-07-01",
    ])

    edge_validate.main()
    assert not any("UPDATE winners" in sql for sql, _params in db.calls)
    assert edge_validate.RESCORE_REPORT_MARKER in capsys.readouterr().out
