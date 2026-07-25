"""Hermetic tests for the #1246 fidelity-pair labeling tool."""
from __future__ import annotations

import importlib.util
import json
import re
from pathlib import Path

import pytest


MODULE_PATH = Path(__file__).with_name("label_fidelity_pairs.py")
spec = importlib.util.spec_from_file_location("label_fidelity_pairs", MODULE_PATH)
assert spec and spec.loader
lfp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lfp)

ES = {"tick_size": 0.25, "sl_ticks": 31, "tp_ticks": 32}
GC = {"tick_size": 0.1, "sl_ticks": 52, "tp_ticks": 100}


def pair(seat: int, *, direction: str = "L", basis: float = 0.0, bt_e: float = 100.0,
         bt_x: float = 108.0, lv_e: float = 100.0, lv_x: float = 108.0,
         d_e: float = 0.0, d_x: float = 0.0, d_e_adj: float = 0.0,
         d_x_adj: float = 0.0) -> dict:
    return {"seat": seat, "session": "2026-07-25", "tier": "T1", "direction": direction,
            "basis": basis, "bt_e": bt_e, "bt_x": bt_x, "lv_e": lv_e, "lv_x": lv_x,
            "d_e": d_e, "d_x": d_x, "d_e_adj": d_e_adj, "d_x_adj": d_x_adj,
            "dt_s": None}


def test_worked_bracket_flip_588() -> None:
    source = pair(588, bt_e=7419.0961, bt_x=7427.0961, lv_e=7419.5, lv_x=7411.75)
    result = lfp.classify_pair(source, ES)
    assert result["bt_move_ticks"] == pytest.approx(32.0)
    assert result["live_move_ticks"] == pytest.approx(-31.0)
    assert result["label"] == "BRACKET_FLIP"
    assert abs(result["bt_move_ticks"] - result["live_move_ticks"]) == pytest.approx(63.0)


def test_worked_frame_offset_253() -> None:
    source = pair(253, basis=0.545, bt_e=4085.5667, bt_x=4095.5667,
                  lv_e=4098.3, lv_x=4108.3)
    result = lfp.classify_pair(source, GC)
    assert result["bt_leg"] == result["live_leg"] == "TP"
    assert result["lv_e"] - result["bt_e"] == pytest.approx(12.7333)
    assert result["lv_x"] - result["bt_x"] == pytest.approx(12.7333)
    assert result["label"] == "FRAME_OFFSET"
    assert result["frame_offset_source"] == "contract_frame"
    assert result["label"] != "BRACKET_FLIP"


def test_internal_move_divergence_is_computed_and_null_without_geometry() -> None:
    result = lfp.classify_pair(pair(1, bt_x=105, lv_x=115), ES)
    assert result["internal_move_divergence_ticks"] == pytest.approx(40.0)
    missing = lfp.classify_pair(pair(999), None)
    assert missing["internal_move_divergence_ticks"] is None


def test_genuine_slippage_divergence_summary() -> None:
    # Both moves are OTHER; divergences are 20 and 40 ticks, straddling the 32-tick tail.
    records = [pair(7, bt_x=105, lv_x=110), pair(7, bt_x=105, lv_x=115)]
    report = lfp.analyze_pairs(records, {7: ES})
    expected = {"n_total": 2, "n_both_other": 2, "n_high_divergence": 1,
                "p95_divergence": 39.0, "max_divergence": 40.0}
    assert report["seats"]["7"]["genuine_slippage_divergence"] == expected
    assert report["genuine_slippage_divergence_total"] == expected


def test_genuine_slippage_and_partial_and_missing_geometry() -> None:
    genuine = lfp.classify_pair(pair(1, lv_e=100.1, lv_x=108.1, d_e=1), ES)
    assert genuine["label"] == "GENUINE_SLIPPAGE"
    partial = lfp.classify_pair(pair(1, lv_x=105.0), ES)
    assert partial["label"] == "UNCLASSIFIED"
    assert partial["label_reason"] == "leg_mismatch_partial"
    missing = lfp.classify_pair(pair(999), None)
    assert missing["label"] == "UNCLASSIFIED"
    assert missing["label_reason"] == "missing_geometry"


def test_parser_handles_verbatim_pair_lines_and_summary() -> None:
    text = """noise
PAIR seat=588 sess=2026-06-25 tier=T2 dir=L basis=-0.258263 bt_e=7477.32 lv_e=7470.5 bt_x=7469.19 lv_x=7462.75 d_e=-26.2581 d_x=+24.7382 d_e_adj=-5.0722 d_x_adj=-1.5199 bt_t=1782394320.0 lv_t=1782394359.723548 dt_s=None future=x
PAIR seat=588 sess=2026-07-21 tier=T1 dir=L basis=-0.55003 bt_e=7524.3 lv_e=7523.75 bt_x=7532.3 lv_x=7531.75 d_e=+0.0000 d_x=-0.0000 d_e_adj=+0.7358 d_x_adj=-0.0000 bt_t=1784646240.0 lv_t=1784646262.075362 dt_s=22.1
seat 588: exec_failed matched=73 t0=0 reason=fill-delta breach
"""
    pairs, summaries = lfp.parse_dump(text)
    assert len(pairs) == 2
    assert pairs[0]["dt_s"] is None and pairs[0]["future"] == "x"
    assert pairs[1]["dt_s"] == pytest.approx(22.1)
    assert pairs[0]["d_e"] == pytest.approx(-26.2581)
    assert summaries[588] == {"status": "exec_failed", "matched": 73, "reason": "fill-delta breach"}


def test_gate_replication_and_mixture() -> None:
    assert lfp._percentile([1, 2, 3, 4, 5], 95) == pytest.approx(4.8)
    record = lfp.classify_pair(pair(1, d_e=-9, d_e_adj=2, d_x=8, d_x_adj=-1), ES)
    assert (record["gate_entry"], record["gate_exit"]) == (2, -1)
    verdict = lfp.gate_decision([record], band_ticks=8)
    assert verdict["status"] == "PASS"


def test_tail_deactivation_is_not_a_false_positive() -> None:
    records = [pair(5) for _ in range(19)]
    records.extend([
        pair(5, bt_e=100, bt_x=108, lv_e=100, lv_x=92.25, d_e=40, d_e_adj=40, d_x=0, d_x_adj=0),
        pair(5, bt_e=100, bt_x=108, lv_e=100, lv_x=92.25, d_e=40, d_e_adj=40, d_x=0, d_x_adj=0),
    ])
    report = lfp.analyze_pairs(records, {5: ES}, {5: {"status": "exec_failed", "matched": 21, "reason": "fill"}})
    result = report["seats"]["5"]["mechanisms"]["BRACKET_FLIP"]
    assert result["clears_if_removed"] is True
    assert result["clears_only_because_tail_deactivated"] is True
    assert report["seats"]["5"]["clearing_mechanism"] is None
    assert report["false_positive_rate"] == 0.0


def test_prediction_describes_all_gate_and_genuine_slippage_outcomes() -> None:
    # #1246: prediction is measured by downstream children, so a PASS must not claim a breach.
    clearing_fail = [
        pair(10, lv_x=92.25, d_e=20, d_e_adj=20)
        for _ in range(3)
    ]
    tail_deactivation_fail = [pair(20) for _ in range(19)] + [
        pair(20, lv_x=92.25, d_e=40, d_e_adj=40)
        for _ in range(2)
    ]
    genuine_fail = [
        pair(30, lv_x=105, d_e=20, d_e_adj=20)
        for _ in range(3)
    ]
    masked_pass = [pair(40, d_e=20, d_e_adj=20)] + [
        pair(40, lv_x=92.25) for _ in range(2)
    ]
    clean_pass = [pair(50)]
    report = lfp.analyze_pairs(
        clearing_fail + tail_deactivation_fail + genuine_fail + masked_pass + clean_pass,
        {seat: ES for seat in (10, 20, 30, 40, 50)},
    )

    assert report["seats"]["10"]["prediction"] == (
        "fails on median/entry; removing BRACKET_FLIP pairs clears it — fix BRACKET_FLIP"
    )
    assert report["seats"]["20"]["clearing_mechanism"] is None
    assert report["seats"]["20"]["prediction"] == (
        "fails on p95/entry; no mechanism removal clears it without dropping matched below "
        "the tail floor (20) — breach is not attributable to BRACKET_FLIP or FRAME_OFFSET"
    )
    assert report["seats"]["30"]["prediction"] == (
        "fails on median/entry; no mechanism removal clears it — breach is genuine"
    )
    assert report["seats"]["40"]["prediction"] == (
        "passes the gate but its GENUINE_SLIPPAGE-only subpopulation fails on median/entry "
        "— masked divergence (false negative)"
    )
    assert "breach is genuine" not in report["seats"]["40"]["prediction"]
    assert report["seats"]["50"]["prediction"] == (
        "passes the gate; GENUINE_SLIPPAGE subpopulation is within band — no action"
    )


def test_false_positive_negative_and_empty_denominators() -> None:
    failed = [pair(1, bt_e=100, bt_x=108, lv_e=100, lv_x=92.25, d_e=20, d_e_adj=20) for _ in range(3)]
    passed = [pair(2, d_e=20, d_e_adj=20) for _ in range(2)]
    passed += [pair(2, bt_e=100, bt_x=108, lv_e=120, lv_x=128, basis=0, d_e=0, d_e_adj=0) for _ in range(3)]
    report = lfp.analyze_pairs(failed + passed, {1: ES, 2: ES}, {
        1: {"status": "exec_failed", "matched": 3, "reason": "fill"},
        2: {"status": "execution_verified", "matched": 5, "reason": None},
    })
    assert report["false_positive_rate"] == 1.0
    assert report["false_negative_rate"] == 1.0
    empty = lfp.analyze_pairs([pair(3)], {3: ES}, {})
    assert empty["false_positive_rate"] is None and empty["false_negative_rate"] is None


def test_no_embed_pairs_and_jsonl_implicit_off_keep_hand_sample(tmp_path: Path) -> None:
    dump = tmp_path / "dump.out"
    geometry = tmp_path / "geometry.json"
    no_embed_report = tmp_path / "no-embed.json"
    jsonl_report = tmp_path / "jsonl-report.json"
    pairs_jsonl = tmp_path / "pairs.jsonl"
    dump.write_text(
        "PAIR seat=1 sess=2026-07-25 tier=T1 dir=L basis=0 bt_e=100 lv_e=100 bt_x=108 lv_x=108 d_e=0 d_x=0 d_e_adj=0 d_x_adj=0 dt_s=None\n",
        encoding="utf-8",
    )
    geometry.write_text(json.dumps({"1": ES}), encoding="utf-8")
    common = ["--dump", str(dump), "--geometry-json", str(geometry), "--sample-for-review", "1"]
    assert lfp.main([*common, "--no-embed-pairs", "--report-json", str(no_embed_report)]) == 0
    assert lfp.main([*common, "--pairs-jsonl", str(pairs_jsonl), "--report-json", str(jsonl_report)]) == 0
    for path, expected_path in ((no_embed_report, None), (jsonl_report, str(pairs_jsonl))):
        report = json.loads(path.read_text(encoding="utf-8"))
        assert report["pairs_embedded"] is False
        assert report["pairs_jsonl_path"] == expected_path
        assert "pairs" not in report
        assert len(report["hand_verification"]["pairs"]) == 1
    assert len(pairs_jsonl.read_text(encoding="utf-8").splitlines()) == 1


def test_read_only_path_does_not_touch_db_factory(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*args, **kwargs):
        raise AssertionError("database factory was touched")
    monkeypatch.setattr(lfp, "create_engine", forbidden)
    report = lfp.analyze_pairs([pair(1)], {1: ES}, {})
    assert report["labeled_count"] == 1


def test_persist_shape_with_fake_database(monkeypatch: pytest.MonkeyPatch) -> None:
    class Result:
        rowcount = 1
    class Transaction:
        def __enter__(self): return self
        def __exit__(self, *args): return False
    class FakeDB:
        def __init__(self): self.statement = self.params = None
        def in_transaction(self): return False
        def begin(self): return Transaction()
        def execute(self, statement, params):
            self.statement, self.params = statement, params
            return Result()
    monkeypatch.setattr(lfp, "text", lambda statement: statement)
    report = lfp.analyze_pairs([pair(1)], {1: ES}, {})
    db = FakeDB()
    digest, inserted = lfp.persist_calibration(db, report)
    assert inserted and digest == db.params["calibration_hash"]
    assert re.fullmatch(r"sha256:[0-9a-f]{64}", digest)
    assert db.params["calibration_state"] in {"calibrated", "observe_only"}
    for rate in (db.params["false_positive_rate"], db.params["false_negative_rate"]):
        assert rate is None or 0 <= rate <= 1
    assert json.loads(db.params["report"])["schema_version"] == "fidelity-gate-calibration/v1"


def test_persist_uses_sqlalchemy_text_clause(monkeypatch: pytest.MonkeyPatch) -> None:
    sqlalchemy = pytest.importorskip("sqlalchemy")

    class Result:
        rowcount = 1
    class Transaction:
        def __enter__(self): return self
        def __exit__(self, *args): return False
    class FakeDB:
        def __init__(self): self.statement = None
        def in_transaction(self): return False
        def begin(self): return Transaction()
        def execute(self, statement, params):
            self.statement = statement
            return Result()

    monkeypatch.setattr(lfp, "text", None)
    db = FakeDB()
    lfp.persist_calibration(db, lfp.analyze_pairs([pair(1)], {1: ES}, {}))
    assert isinstance(db.statement, sqlalchemy.sql.elements.TextClause)
    assert not isinstance(db.statement, str)


def _write_reviewable_report(path: Path) -> Path:
    report = lfp.analyze_pairs([pair(1)], {1: ES}, {})
    report["hand_verification"] = {
        "sample_size": 1, "seed": 0, "agreement_rate": None,
        "reviewed": [], "disagreements": [], "pairs": [report["pairs"][0]],
    }
    path.write_text(json.dumps(report), encoding="utf-8")
    return path


def test_apply_review_persists_merged_agreement_rate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    report_path = _write_reviewable_report(tmp_path / "report.json")
    review_path = tmp_path / "review.json"
    review_path.write_text(json.dumps({"agreement_rate": 0.95, "reviewed": [{"index": 0, "agree": True}]}), encoding="utf-8")

    class Result:
        rowcount = 1
    class Transaction:
        def __enter__(self): return self
        def __exit__(self, *args): return False
    class FakeConnection:
        def __init__(self): self.params = None
        def __enter__(self): return self
        def __exit__(self, *args): return False
        def in_transaction(self): return False
        def begin(self): return Transaction()
        def execute(self, statement, params):
            self.params = params
            return Result()
    class FakeEngine:
        def __init__(self): self.connection = FakeConnection()
        def connect(self): return self.connection

    engine = FakeEngine()
    calls: list[tuple[str, bool]] = []
    def fake_create_engine(url, *, pool_pre_ping):
        calls.append((url, pool_pre_ping))
        return engine
    monkeypatch.setattr(lfp, "create_engine", fake_create_engine)
    monkeypatch.setattr(lfp, "text", lambda statement: statement)

    assert lfp.main([
        "--apply-review", str(review_path), "--report-json", str(report_path),
        "--persist-calibration", "--database-url", "postgresql://example/calibration",
    ]) == 0
    assert calls == [("postgresql://example/calibration", True)]
    assert json.loads(engine.connection.params["report"])["hand_verification"]["agreement_rate"] == 0.95


def test_apply_review_without_persistence_does_not_touch_db_factory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    report_path = _write_reviewable_report(tmp_path / "report.json")
    review_path = tmp_path / "review.json"
    review_path.write_text(json.dumps({"agreement_rate": 1.0, "reviewed": [{"index": 0, "agree": True}]}), encoding="utf-8")

    def forbidden(*args, **kwargs):
        raise AssertionError("database factory was touched")
    monkeypatch.setattr(lfp, "create_engine", forbidden)

    assert lfp.main(["--apply-review", str(review_path), "--report-json", str(report_path)]) == 0
