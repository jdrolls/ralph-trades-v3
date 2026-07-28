"""Offline CLI coverage for the #1256 fidelity-pair labeling corpus."""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
_SCRIPTS = _HERE.parent
sys.dont_write_bytecode = True
_spec = importlib.util.spec_from_file_location(
    "label_fidelity_pairs", _SCRIPTS / "label_fidelity_pairs.py"
)
lfp = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = lfp
assert _spec.loader is not None
_spec.loader.exec_module(lfp)


def pair_line(
    seat: int, *, direction: str = "L", bt_e: float = 100.0, bt_x: float = 101.5,
    lv_e: float = 100.0, lv_x: float = 101.5, basis: float = 0.0,
) -> str:
    return (
        f"PAIR seat={seat} sess=2026-07-14 tier=T1 dir={direction} basis={basis} "
        f"bt_e={bt_e} lv_e={lv_e} bt_x={bt_x} lv_x={lv_x} "
        "d_e=+0.0000 d_x=+0.0000 d_e_adj=+0.0000 d_x_adj=+0.0000 "
        "bt_t=1000.0 lv_t=1060.0 dt_s=60.0"
    )


def run_cli(tmp_path: Path, stream: str, params: dict[str, object]) -> tuple[int, list[dict], dict]:
    pairs_path = tmp_path / "pairs.txt"
    params_path = tmp_path / "params.json"
    out_path = tmp_path / "labeled.jsonl"
    summary_path = tmp_path / "summary.json"
    pairs_path.write_text(stream, encoding="utf-8")
    params_path.write_text(json.dumps(params), encoding="utf-8")
    rc = lfp.main([
        str(pairs_path), "--params-json", str(params_path), "--out", str(out_path),
        "--summary-out", str(summary_path),
    ])
    rows = [json.loads(line) for line in out_path.read_text(encoding="utf-8").splitlines()]
    return rc, rows, json.loads(summary_path.read_text(encoding="utf-8"))


PARAMS = {
    "1": {"sl_ticks": 4, "tp_ticks": 6, "tick_size": 0.25, "instrument_id": "MNQ.v.0"},
    "2": {"sl_ticks": 4, "tp_ticks": 6, "tick_size": 0.25, "instrument_id": "MNQ.v.0"},
    "3": {"sl_ticks": 4, "tp_ticks": 6, "tick_size": 0.25, "instrument_id": "MNQ.v.0"},
}


def test_mixed_stream_emits_one_row_per_pair_and_is_auditable(tmp_path: Path):
    stream = "\n".join([
        "execution_verify: progress line",
        pair_line(1),
        "WARN: unrelated warning",
        pair_line(2, direction="S", bt_e=100.0, bt_x=98.5, lv_e=100.0, lv_x=98.5),
        "SUMMARY total=2",
    ]) + "\n"
    rc, rows, summary = run_cli(tmp_path, stream, PARAMS)

    assert rc == 0
    assert len(rows) == 2
    assert summary["total_pair_lines"] == summary["rows_emitted"] == 2
    assert rows[0]["bt_dir"] == 1
    assert rows[1]["bt_dir"] == -1
    required_inputs = {"bt_e", "bt_x", "lv_e", "lv_x", "basis", "tick_size", "sl_ticks", "tp_ticks"}
    for row in rows:
        assert row["label"] == row["classification"]["label"]
        assert required_inputs <= row["inputs"].keys()
        assert all(row["inputs"][key] is not None for key in required_inputs)
        assert set(row["deltas"]) == {"d_e", "d_x", "d_e_adj", "d_x_adj"}


def test_malformed_pair_is_retained_and_counted(tmp_path: Path):
    rc, rows, summary = run_cli(tmp_path, "PAIR seat=1 sess=2026-07-14\n", PARAMS)

    assert rc == 0
    assert len(rows) == 1
    assert rows[0]["label"] == lfp.UNCLASSIFIED
    assert rows[0]["classification"]["reason"] == "malformed_pair_line"
    assert summary["malformed_lines"] == 1
    assert summary["label_counts"][lfp.UNCLASSIFIED] == 1


def test_missing_params_is_unclassified_retained_and_counted(tmp_path: Path):
    rc, rows, summary = run_cli(tmp_path, pair_line(999) + "\n", PARAMS)

    assert rc == 0
    assert len(rows) == 1
    assert rows[0]["label"] == lfp.UNCLASSIFIED
    assert rows[0]["classification"]["reason"] == "missing_seat_params"
    assert summary["missing_params_seats"] == 1
    assert summary["label_counts"][lfp.UNCLASSIFIED] == 1


def test_end_to_end_classifier_labels_include_every_constructible_label(tmp_path: Path):
    # BRACKET_FLIP: BT long TP (+6t), live long SL (-4t).
    bracket_flip = pair_line(1, bt_e=100.0, bt_x=101.5, lv_e=100.0, lv_x=99.0)
    # FRAME_OFFSET: both long TP legs translated +5.0, residual > 8 ticks (2.0 price).
    frame_offset = pair_line(2, bt_e=200.0, bt_x=201.5, lv_e=205.0, lv_x=206.5)
    # GENUINE_SLIPPAGE: well-formed and neither a flip nor equal-offset frame translation.
    genuine_slippage = pair_line(3, bt_e=300.0, bt_x=301.5, lv_e=300.25, lv_x=302.5)
    rc, rows, summary = run_cli(tmp_path, "\n".join([bracket_flip, frame_offset, genuine_slippage]) + "\n", PARAMS)

    assert rc == 0
    assert [row["label"] for row in rows] == [
        lfp.BRACKET_FLIP, lfp.FRAME_OFFSET, lfp.GENUINE_SLIPPAGE,
    ]
    assert summary["label_counts"][lfp.UNCLASSIFIED] == 0


def test_both_or_neither_parameter_source_is_an_argument_error(tmp_path: Path):
    params_path = tmp_path / "params.json"
    params_path.write_text(json.dumps(PARAMS), encoding="utf-8")
    out_path = tmp_path / "out.jsonl"

    with pytest.raises(SystemExit) as neither:
        lfp.main(["--out", str(out_path)])
    assert neither.value.code != 0
    with pytest.raises(SystemExit) as both:
        lfp.main(["--out", str(out_path), "--params-json", str(params_path), "--from-db"])
    assert both.value.code != 0


def gated_pair_line(seat: int, d_e_gate: str, d_x_gate: str) -> str:
    """A post-#1271 PAIR line: the scorer emits the gate deltas it actually scored."""
    return pair_line(seat) + f" d_e_gate={d_e_gate} d_x_gate={d_x_gate}"


def test_scorer_emitted_gate_deltas_are_retained_verbatim(tmp_path: Path):
    """#1271 emits d_e_gate/d_x_gate; the corpus must keep them, not re-derive a mixture."""
    stream = gated_pair_line(1, "-4.2500", "+7.7500")
    rc, rows, summary = run_cli(tmp_path, stream, PARAMS)
    assert rc == 0
    assert rows[0]["gate"] == {"d_e_gate": -4.25, "d_x_gate": 7.75, "present": True}
    # Retained verbatim -- NOT min(raw, adj) of the +0.0000 deltas on the line.
    assert rows[0]["gate"]["d_e_gate"] != rows[0]["deltas"]["d_e"]
    assert summary["gate_present_rows"] == 1
    assert summary["gate_blind"] is False


def test_pre_1271_dump_without_gate_tokens_is_flagged_gate_blind(tmp_path: Path):
    """A pre-#1271 corpus must announce its blindness, not look complete."""
    stream = "\n".join([pair_line(1), pair_line(2)])
    rc, rows, summary = run_cli(tmp_path, stream, PARAMS)
    assert rc == 0
    assert all(row["gate"] == {"d_e_gate": None, "d_x_gate": None, "present": False} for row in rows)
    assert summary["gate_present_rows"] == 0
    assert summary["gate_blind"] is True


def test_zero_gate_delta_is_distinguished_from_an_absent_one(tmp_path: Path):
    """0.0 means 'the scorer scored zero'; absent means 'unknown'. Conflating them
    understates fill-model divergence, which is the #1265 defect this guards."""
    stream = "\n".join([gated_pair_line(1, "+0.0000", "+0.0000"), pair_line(2)])
    rc, rows, summary = run_cli(tmp_path, stream, PARAMS)
    assert rc == 0
    scored, absent = rows[0], rows[1]
    assert scored["gate"] == {"d_e_gate": 0.0, "d_x_gate": 0.0, "present": True}
    assert absent["gate"]["present"] is False
    assert summary["gate_present_rows"] == 1
    assert summary["gate_blind"] is False


def test_malformed_row_carries_the_gate_block_shape(tmp_path: Path):
    """Every emitted row has the same shape, so a consumer never KeyErrors on 'gate'."""
    rc, rows, _ = run_cli(tmp_path, "PAIR seat=1 garbage", PARAMS)
    assert rc == 0
    assert rows[0]["gate"] == {"d_e_gate": None, "d_x_gate": None, "present": False}


@pytest.mark.parametrize("bad", ["+inf", "-inf", "nan"])
def test_non_finite_gate_is_not_reported_as_present(tmp_path: Path, bad: str):
    """A non-finite gate serializes to null via _json_safe. Reporting present=true beside a
    null value would recreate the ambiguity `present` exists to remove -- so it must be false."""
    stream = pair_line(1) + f" d_e_gate={bad} d_x_gate={bad}"
    rc, rows, summary = run_cli(tmp_path, stream, PARAMS)
    assert rc == 0
    gate = rows[0]["gate"]
    assert gate["d_e_gate"] is None and gate["d_x_gate"] is None
    assert gate["present"] is False, "null value must never be labeled present"
    assert summary["gate_present_rows"] == 0
    assert summary["gate_blind"] is True


def test_one_finite_leg_still_counts_as_present(tmp_path: Path):
    """Half-usable is still usable: one finite leg is real gate evidence."""
    stream = pair_line(1) + " d_e_gate=+inf d_x_gate=-3.2500"
    rc, rows, summary = run_cli(tmp_path, stream, PARAMS)
    assert rc == 0
    assert rows[0]["gate"]["d_x_gate"] == -3.25
    assert rows[0]["gate"]["present"] is True
    assert summary["gate_present_rows"] == 1


@pytest.mark.parametrize("bad", ["-1", "nan"])
def test_mis_pairing_divergence_mult_is_validated(tmp_path: Path, bad: str):
    with pytest.raises(SystemExit) as exc:
        lfp.main(["--out", str(tmp_path / "out.jsonl"), "--relabel-corpus",
                  "--mis-pairing-divergence-mult", bad])
    assert exc.value.code != 0


def test_mis_pairing_divergence_mult_is_recorded_in_emitted_rows(tmp_path: Path):
    rc, rows, _ = run_cli(tmp_path, pair_line(1), PARAMS)
    assert rc == 0
    assert rows[0]["inputs"]["mis_pairing_divergence_mult"] == 1.0


def _corpus_row_for_relabel() -> dict:
    return {
        "seat_id": 1, "session_date": "2026-07-14", "tier": "T1", "direction": "L",
        "bt_dir": 1,
        # BT is +6t; live is +20t. This exceeds the 4t + 6t bracket span without a flip.
        "inputs": {"bt_e": 100.0, "bt_x": 101.5, "lv_e": 100.0, "lv_x": 105.0,
                   "basis": 0.0, "tick_size": 0.25, "sl_ticks": 4.0, "tp_ticks": 6.0,
                   "band_ticks": 8.0, "leg_tolerance_ticks": 2.0},
        "deltas": {"d_e": 1.25, "d_x": 17.5, "d_e_adj": 1.25, "d_x_adj": 17.5},
        "gate": {"d_e_gate": 1.25, "d_x_gate": 17.5, "present": True},
        "timing": {"bt_t": 1000.0, "lv_t": 1060.0, "dt_s": 60.0},
        "classification": {"label": lfp.GENUINE_SLIPPAGE},
        "label": lfp.GENUINE_SLIPPAGE,
        "source_line_no": 77,
    }


def _relabel(tmp_path: Path, rows: list[object], *extra: str) -> tuple[int, list[dict], dict]:
    corpus_path = tmp_path / "corpus.jsonl"
    out_path = tmp_path / "relabeled.jsonl"
    summary_path = tmp_path / "summary.json"
    corpus_path.write_text("\n".join(
        item if isinstance(item, str) else json.dumps(item) for item in rows
    ) + "\n", encoding="utf-8")
    rc = lfp.main([str(corpus_path), "--relabel-corpus", "--out", str(out_path),
                   "--summary-out", str(summary_path), *extra])
    return (rc,
            [json.loads(line) for line in out_path.read_text(encoding="utf-8").splitlines()],
            json.loads(summary_path.read_text(encoding="utf-8")))


def test_relabel_corpus_reclassifies_and_preserves_non_label_fields(tmp_path: Path):
    original = _corpus_row_for_relabel()
    rc, rows, summary = _relabel(tmp_path, [original])
    assert rc == 0
    relabeled = rows[0]
    assert relabeled["label"] == lfp.MIS_PAIRED
    assert relabeled["inputs"]["mis_pairing_divergence_mult"] == 1.0
    for key in ("deltas", "gate", "timing", "seat_id", "source_line_no"):
        assert relabeled[key] == original[key]
    assert summary["gate_present_rows"] == 1 and summary["gate_blind"] is False


def test_relabel_corpus_huge_multiplier_preserves_existing_label_and_fields(tmp_path: Path):
    original = _corpus_row_for_relabel()
    rc, rows, _ = _relabel(tmp_path, [original], "--mis-pairing-divergence-mult", "1000")
    assert rc == 0
    relabeled = rows[0]
    assert relabeled["label"] == original["label"]
    assert {key: relabeled[key] for key in original if key not in {"inputs", "classification", "label"}} == {
        key: original[key] for key in original if key not in {"inputs", "classification", "label"}
    }
    assert {key: relabeled["inputs"][key] for key in original["inputs"]} == original["inputs"]


def test_relabel_corpus_rejects_sources_and_dump_path_still_requires_one(tmp_path: Path):
    params_path = tmp_path / "params.json"
    params_path.write_text(json.dumps(PARAMS), encoding="utf-8")
    out_path = tmp_path / "out.jsonl"
    with pytest.raises(SystemExit):
        lfp.main(["--out", str(out_path), "--relabel-corpus", "--from-db"])
    with pytest.raises(SystemExit):
        lfp.main(["--out", str(out_path), "--relabel-corpus", "--params-json", str(params_path)])
    with pytest.raises(SystemExit):
        lfp.main(["--out", str(out_path)])


def test_relabel_corpus_retains_malformed_and_missing_params_rows(tmp_path: Path):
    missing = _corpus_row_for_relabel()
    missing["seat_id"] = 999
    missing["inputs"]["sl_ticks"] = None
    rc, rows, summary = _relabel(tmp_path, ["not valid json", missing])
    assert rc == 0
    assert [row["label"] for row in rows] == [lfp.UNCLASSIFIED, lfp.UNCLASSIFIED]
    assert rows[1]["classification"]["reason"] == "missing_seat_params"
    assert summary["malformed_lines"] == 1
    assert summary["missing_params_seats"] == 1
