#!/usr/bin/env python3
"""Label execution-fidelity PAIR dumps into an auditable JSONL corpus (#1256).

This tool is read-only: it consumes ``execution_verify.py --dump-pairs`` output and
optionally resolves existing per-seat parameters with one read-only database query.
It never invokes execution verification or changes database state. Re-label an existing
corpus offline with ``label_fidelity_pairs.py corpus.jsonl --relabel-corpus --out relabeled.jsonl``.
"""
from __future__ import annotations

import argparse
import importlib
import json
import math
import os
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Iterable, TextIO


def _import_classifier():
    """Import the sibling classifier using the scripts-directory convention."""
    script_dir = os.path.dirname(os.path.abspath(__file__))
    if script_dir not in sys.path:
        sys.path.insert(0, script_dir)
    return importlib.import_module("fidelity_pair_classifier")


_classifier = _import_classifier()
BRACKET_FLIP = _classifier.BRACKET_FLIP
FRAME_OFFSET = _classifier.FRAME_OFFSET
MIS_PAIRED = _classifier.MIS_PAIRED
GENUINE_SLIPPAGE = _classifier.GENUINE_SLIPPAGE
UNCLASSIFIED = _classifier.UNCLASSIFIED
LABELS = _classifier.LABELS
DEFAULT_BAND_TICKS = _classifier.DEFAULT_BAND_TICKS
DEFAULT_LEG_TOLERANCE_TICKS = _classifier.DEFAULT_LEG_TOLERANCE_TICKS
DEFAULT_MIS_PAIRING_DIVERGENCE_MULT = _classifier.DEFAULT_MIS_PAIRING_DIVERGENCE_MULT

_REQUIRED_TOKENS = frozenset({
    "seat", "sess", "tier", "dir", "basis", "bt_e", "lv_e", "bt_x", "lv_x",
    "d_e", "d_x", "d_e_adj", "d_x_adj", "bt_t", "lv_t", "dt_s",
})
_FLOAT_TOKENS = frozenset({
    "basis", "bt_e", "lv_e", "bt_x", "lv_x", "d_e", "d_x", "d_e_adj", "d_x_adj",
})
_OPTIONAL_FLOAT_TOKENS = frozenset({"bt_t", "lv_t", "dt_s"})
# #1265/#1271: the scorer emits the gate deltas it ACTUALLY scored. Retaining them verbatim is
# what lets a labeled corpus judge a fill-model change; re-deriving a mixture here is precisely
# the blindness #1271 removed at the producer. These are absent-tolerant rather than required —
# a dump from a pre-#1271 scorer simply has no such token — but absence is recorded and counted,
# never silently read as "no gate divergence".
_ABSENT_OK_FLOAT_TOKENS = frozenset({"d_e_gate", "d_x_gate"})


def _finite(value: Any) -> bool:
    """True only for a real, usable number -- None and nan/inf are both unusable."""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _parse_float(value: str) -> float:
    return float(value)


def _parse_optional_float(value: str) -> float | None:
    return None if value == "None" else _parse_float(value)


def _parse_pair_line(line: str) -> tuple[dict[str, Any] | None, str | None]:
    """Parse one PAIR line, returning an error instead of raising on bad input."""
    tokens: dict[str, str] = {}
    for token in line.rstrip("\n").split()[1:]:
        if "=" not in token:
            return None, f"token has no '=': {token!r}"
        key, value = token.split("=", 1)
        if not key or key in tokens:
            return None, f"invalid or duplicate token key: {key!r}"
        tokens[key] = value

    missing = sorted(_REQUIRED_TOKENS - tokens.keys())
    if missing:
        return None, f"missing required token(s): {', '.join(missing)}"
    try:
        seat_id = int(tokens["seat"])
        if isinstance(seat_id, bool):
            raise ValueError("seat must be an integer")
        session_date = None if tokens["sess"] == "None" else tokens["sess"]
        if session_date is not None:
            # The dump uses an ISO calendar date. Validate it without converting it, preserving
            # exactly the string supplied by the scorer in the corpus.
            from datetime import date
            date.fromisoformat(session_date)
        tier = tokens["tier"]
        if tier not in {"T0", "T1", "T2"}:
            raise ValueError("tier must be T0, T1, or T2")
        direction = tokens["dir"]
        if direction not in {"L", "S"}:
            raise ValueError("dir must be L or S")
        values: dict[str, Any] = {
            "seat_id": seat_id,
            "session_date": session_date,
            "tier": tier,
            "direction": direction,
            "bt_dir": 1 if direction == "L" else -1,
        }
        for key in _FLOAT_TOKENS:
            values[key] = _parse_float(tokens[key])
        for key in _OPTIONAL_FLOAT_TOKENS:
            values[key] = _parse_optional_float(tokens[key])
        for key in _ABSENT_OK_FLOAT_TOKENS:
            values[key] = _parse_optional_float(tokens[key]) if key in tokens else None
        return values, None
    except (TypeError, ValueError) as exc:
        return None, str(exc)


def _malformed_row(
    line_no: int, error: str, band_ticks: float, leg_tolerance_ticks: float,
    mis_pairing_divergence_mult: float,
) -> dict[str, Any]:
    """Retain a malformed PAIR as an auditable UNCLASSIFIED output row."""
    classification = _classifier.Classification(
        label=UNCLASSIFIED,
        reason="malformed_pair_line",
        mis_pairing_divergence_mult=mis_pairing_divergence_mult,
        tolerance_ticks=leg_tolerance_ticks,
        band_ticks=band_ticks,
        diagnostics={"parse_error": error},
    ).as_dict()
    return {
        "seat_id": None,
        "session_date": None,
        "tier": None,
        "direction": None,
        "bt_dir": None,
        "inputs": {
            "bt_e": None, "bt_x": None, "lv_e": None, "lv_x": None, "basis": None,
            "tick_size": None, "sl_ticks": None, "tp_ticks": None,
            "band_ticks": band_ticks, "leg_tolerance_ticks": leg_tolerance_ticks,
            "mis_pairing_divergence_mult": mis_pairing_divergence_mult,
        },
        "deltas": {"d_e": None, "d_x": None, "d_e_adj": None, "d_x_adj": None},
        "gate": {"d_e_gate": None, "d_x_gate": None, "present": False},
        "timing": {"bt_t": None, "lv_t": None, "dt_s": None},
        "classification": classification,
        "label": classification["label"],
        "source_line_no": line_no,
    }


def _normalize_params_map(payload: Any) -> dict[int, dict[str, Any]]:
    if not isinstance(payload, dict):
        raise ValueError("--params-json must contain an object keyed by seat id")
    resolved: dict[int, dict[str, Any]] = {}
    for raw_seat_id, params in payload.items():
        try:
            seat_id = int(raw_seat_id)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"invalid seat id in --params-json: {raw_seat_id!r}") from exc
        if isinstance(seat_id, bool) or not isinstance(params, dict):
            raise ValueError(f"params for seat {raw_seat_id!r} must be an object")
        resolved[seat_id] = dict(params)
    return resolved


def _load_params_json(path: str) -> dict[int, dict[str, Any]]:
    try:
        with open(path, encoding="utf-8") as fh:
            return _normalize_params_map(json.load(fh))
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        raise RuntimeError(f"unable to load --params-json {path!r}: {exc}") from exc


def _row_value(row: Any, key: str) -> Any:
    try:
        return row._mapping[key]
    except (AttributeError, KeyError, TypeError):
        pass
    try:
        return row[key]
    except (KeyError, TypeError, IndexError):
        return getattr(row, key)


def _resolve_params_from_db(seat_ids: Iterable[int]) -> dict[int, dict[str, Any]]:
    """Resolve requested seats with one SELECT and edge_validate's instrument config."""
    ids = sorted(set(seat_ids))
    if not ids:
        return {}
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    engine_dir = os.path.join(root, "engine")
    if engine_dir not in sys.path:
        sys.path.insert(0, engine_dir)
    try:
        from sqlalchemy import text
        from src.database.connection import SyncSessionLocal
        script_dir = os.path.dirname(os.path.abspath(__file__))
        if script_dir not in sys.path:
            sys.path.insert(0, script_dir)
        ev = importlib.import_module("edge_validate")
        slippage_eta = ev._conservative_slippage_eta()
        db = SyncSessionLocal()
    except Exception as exc:  # imports are intentionally lazy for offline operation
        raise RuntimeError(f"--from-db could not initialize read-only dependencies: {exc}") from exc

    try:
        rows = db.execute(text(
            "SELECT ls.id, w.instrument_id, w.parameters "
            "FROM live_strategies ls JOIN winners w ON ls.winner_id = w.id "
            "WHERE ls.id = ANY(:ids)"
        ), {"ids": ids}).fetchall()
        resolved: dict[int, dict[str, Any]] = {}
        for row in rows:
            seat_id = int(_row_value(row, "id"))
            parameters = _row_value(row, "parameters")
            if isinstance(parameters, str):
                parameters = json.loads(parameters)
            if not isinstance(parameters, dict):
                raise RuntimeError(f"--from-db seat {seat_id} has non-object winners.parameters")
            instrument_id = _row_value(row, "instrument_id")
            config = ev._get_instrument_config(instrument_id, slippage_eta)
            tick_size = config.get("tick_size") if isinstance(config, dict) else None
            if tick_size is None:
                raise RuntimeError(
                    f"--from-db cannot resolve tick_size for seat {seat_id} instrument {instrument_id!r}"
                )
            resolved[seat_id] = {
                "sl_ticks": parameters.get("sl_ticks"),
                "tp_ticks": parameters.get("tp_ticks"),
                "tick_size": tick_size,
                "instrument_id": instrument_id,
            }
        return resolved
    except Exception as exc:
        raise RuntimeError(f"--from-db read-only parameter resolution failed: {exc}") from exc
    finally:
        try:
            db.close()
        except Exception:
            pass


def _missing_params_classification(
    band_ticks: float, leg_tolerance_ticks: float, mis_pairing_divergence_mult: float,
) -> dict[str, Any]:
    return _classifier.Classification(
        label=UNCLASSIFIED,
        reason="missing_seat_params",
        mis_pairing_divergence_mult=mis_pairing_divergence_mult,
        tolerance_ticks=leg_tolerance_ticks,
        band_ticks=band_ticks,
    ).as_dict()


def _row_for_pair(
    pair: dict[str, Any], params: dict[str, Any] | None, line_no: int,
    band_ticks: float, leg_tolerance_ticks: float, mis_pairing_divergence_mult: float,
) -> dict[str, Any]:
    inputs = {
        "bt_e": pair["bt_e"], "bt_x": pair["bt_x"], "lv_e": pair["lv_e"],
        "lv_x": pair["lv_x"], "basis": pair["basis"],
        "tick_size": None if params is None else params.get("tick_size"),
        "sl_ticks": None if params is None else params.get("sl_ticks"),
        "tp_ticks": None if params is None else params.get("tp_ticks"),
        "band_ticks": band_ticks,
        "leg_tolerance_ticks": leg_tolerance_ticks,
        "mis_pairing_divergence_mult": mis_pairing_divergence_mult,
    }
    if params is None:
        classification = _missing_params_classification(
            band_ticks, leg_tolerance_ticks, mis_pairing_divergence_mult,
        )
    else:
        classification = _classifier.classify_pair(
            inputs["bt_e"], inputs["bt_x"], inputs["lv_e"], inputs["lv_x"], pair["bt_dir"],
            inputs["tick_size"], inputs["sl_ticks"], inputs["tp_ticks"], inputs["basis"],
            band_ticks=band_ticks, leg_tolerance_ticks=leg_tolerance_ticks,
            mis_pairing_divergence_mult=mis_pairing_divergence_mult,
        ).as_dict()
    return {
        "seat_id": pair["seat_id"],
        "session_date": pair["session_date"],
        "tier": pair["tier"],
        "direction": pair["direction"],
        "bt_dir": pair["bt_dir"],
        "inputs": inputs,
        "deltas": {key: pair[key] for key in ("d_e", "d_x", "d_e_adj", "d_x_adj")},
        # #1265/#1271: the scorer's own gated values, verbatim. `present` distinguishes "the
        # scorer scored 0.0" from "this dump predates gate emission" — without it a null reads
        # as agreement and the corpus silently understates fill-model divergence.
        "gate": {
            "d_e_gate": pair["d_e_gate"],
            "d_x_gate": pair["d_x_gate"],
            # Keyed on FINITE, not merely non-None. The scorer formats with :+.4f, so an
            # infinite delta renders as "+inf" and parses fine -- but _json_safe writes
            # non-finite floats as null. Keying on `is not None` would then emit
            # present=true beside a null value, which is precisely the ambiguity this flag
            # exists to remove. A non-finite gate is no usable gate.
            "present": _finite(pair["d_e_gate"]) or _finite(pair["d_x_gate"]),
        },
        "timing": {key: pair[key] for key in ("bt_t", "lv_t", "dt_s")},
        "classification": classification,
        "label": classification["label"],
        "source_line_no": line_no,
    }


def _relabel_corpus_row(
    row: dict[str, Any], line_no: int, band_ticks: float, leg_tolerance_ticks: float,
    mis_pairing_divergence_mult: float,
) -> tuple[dict[str, Any], bool]:
    """Reclassify one existing corpus row, preserving every non-label field verbatim."""
    recorded_inputs = row.get("inputs")
    if not isinstance(recorded_inputs, dict):
        raise ValueError("corpus row has no object inputs field")

    inputs = dict(recorded_inputs)
    inputs["mis_pairing_divergence_mult"] = mis_pairing_divergence_mult
    row_band_ticks = inputs.get("band_ticks", band_ticks)
    row_leg_tolerance_ticks = inputs.get("leg_tolerance_ticks", leg_tolerance_ticks)
    missing_params = any(inputs.get(key) is None for key in ("tick_size", "sl_ticks", "tp_ticks"))
    if missing_params:
        classification = _missing_params_classification(
            row_band_ticks, row_leg_tolerance_ticks, mis_pairing_divergence_mult,
        )
    else:
        classification = _classifier.classify_pair(
            inputs.get("bt_e"), inputs.get("bt_x"), inputs.get("lv_e"), inputs.get("lv_x"),
            row.get("bt_dir"), inputs.get("tick_size"), inputs.get("sl_ticks"),
            inputs.get("tp_ticks"), inputs.get("basis"),
            band_ticks=row_band_ticks, leg_tolerance_ticks=row_leg_tolerance_ticks,
            mis_pairing_divergence_mult=mis_pairing_divergence_mult,
        ).as_dict()

    relabeled = dict(row)
    relabeled["inputs"] = inputs
    relabeled["classification"] = classification
    relabeled["label"] = classification["label"]
    return relabeled, missing_params


def _json_safe(value: Any) -> Any:
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, dict):
        return {key: _json_safe(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_json_safe(item) for item in value]
    return value


def _write_jsonl_row(out: TextIO, row: dict[str, Any]) -> None:
    out.write(json.dumps(_json_safe(row), sort_keys=True, allow_nan=False) + "\n")


def _summary_dict(
    total_pair_lines: int, rows_emitted: int, malformed_lines: int,
    missing_params_seats: set[int], label_counts: Counter[str],
    seat_label_counts: dict[int | None, Counter[str]],
    gate_present_rows: int = 0,
) -> dict[str, Any]:
    return {
        "total_pair_lines": total_pair_lines,
        "rows_emitted": rows_emitted,
        "malformed_lines": malformed_lines,
        "missing_params_seats": len(missing_params_seats),
        "gate_present_rows": gate_present_rows,
        # #1271: a corpus with no scorer-emitted gate deltas cannot score a fill-model change.
        # Surfaced as a first-class flag so downstream calibration (#1257) refuses it loudly
        # instead of re-deriving a mixture and reporting a confident, blind FP/FN rate.
        "gate_blind": rows_emitted > 0 and gate_present_rows == 0,
        "label_counts": {label: label_counts[label] for label in LABELS},
        "seat_label_counts": {
            str(seat_id): {label: counts[label] for label in LABELS if counts[label]}
            for seat_id, counts in sorted(
                seat_label_counts.items(), key=lambda item: (-1 if item[0] is None else item[0])
            )
        },
    }


def _print_summary(summary: dict[str, Any]) -> None:
    print("LABEL_FIDELITY_PAIRS_SUMMARY")
    for key in ("total_pair_lines", "rows_emitted", "malformed_lines", "missing_params_seats",
                "gate_present_rows", "gate_blind"):
        print(f"{key}={summary[key]}")
    print("label_counts:")
    for label, count in summary["label_counts"].items():
        print(f"  {label}={count}")
    print("seat_label_counts:")
    for seat_id, counts in summary["seat_label_counts"].items():
        for label, count in counts.items():
            print(f"  seat={seat_id} {label}={count}")


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Label execution_verify --dump-pairs output without changing database state."
    )
    parser.add_argument("pairs_file", nargs="?", default="-", metavar="PAIRS_FILE",
                        help="PAIR dump file, or existing corpus with --relabel-corpus (default: -)")
    parser.add_argument("--out", required=True, help="output JSONL path")
    parser.add_argument("--relabel-corpus", action="store_true",
                        help="reclassify an existing JSONL corpus offline")
    source = parser.add_mutually_exclusive_group(required=False)
    source.add_argument("--params-json", help="offline JSON map of seat parameters")
    source.add_argument("--from-db", action="store_true",
                        help="read seat parameters with one read-only SELECT")
    parser.add_argument("--summary-out", help="optional JSON summary path")
    parser.add_argument("--band-ticks", type=float, default=DEFAULT_BAND_TICKS,
                        help=f"frame-offset basis band in ticks (default: {DEFAULT_BAND_TICKS})")
    parser.add_argument("--leg-tolerance-ticks", type=float, default=DEFAULT_LEG_TOLERANCE_TICKS,
                        help=f"bracket/frame tolerance in ticks (default: {DEFAULT_LEG_TOLERANCE_TICKS})")
    parser.add_argument("--mis-pairing-divergence-mult", type=float,
                        default=DEFAULT_MIS_PAIRING_DIVERGENCE_MULT,
                        help="multiplier on the sl_ticks + tp_ticks bracket span (default: "
                             f"{DEFAULT_MIS_PAIRING_DIVERGENCE_MULT})")
    args = parser.parse_args(argv)
    if not math.isfinite(args.band_ticks) or args.band_ticks < 0:
        parser.error("--band-ticks must be a finite value >= 0")
    if not math.isfinite(args.leg_tolerance_ticks) or args.leg_tolerance_ticks < 0:
        parser.error("--leg-tolerance-ticks must be a finite value >= 0")
    if not math.isfinite(args.mis_pairing_divergence_mult) or args.mis_pairing_divergence_mult < 0:
        parser.error("--mis-pairing-divergence-mult must be a finite value >= 0")
    if args.relabel_corpus:
        if args.params_json or args.from_db:
            parser.error("--relabel-corpus cannot be used with --params-json or --from-db")
    elif not args.params_json and not args.from_db:
        parser.error("exactly one of --params-json or --from-db is required unless --relabel-corpus is set")
    return args


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    try:
        if args.pairs_file == "-":
            input_fh = sys.stdin
            close_input = False
        else:
            input_fh = open(args.pairs_file, encoding="utf-8")
            close_input = True

        parsed_pairs: list[tuple[int, dict[str, Any] | None, str | None]] = []
        if args.relabel_corpus:
            for line_no, line in enumerate(input_fh, start=1):
                try:
                    corpus_row = json.loads(line)
                    if not isinstance(corpus_row, dict):
                        raise ValueError("corpus line must be a JSON object")
                    parsed_pairs.append((line_no, corpus_row, None))
                except (ValueError, json.JSONDecodeError) as exc:
                    parsed_pairs.append((line_no, None, str(exc)))
        else:
            for line_no, line in enumerate(input_fh, start=1):
                if line.startswith("PAIR "):
                    pair, error = _parse_pair_line(line)
                    parsed_pairs.append((line_no, pair, error))
        if close_input:
            input_fh.close()

        valid_ids = [] if args.relabel_corpus else [
            pair["seat_id"] for _, pair, error in parsed_pairs if pair is not None and error is None
        ]
        params_by_seat = (
            {} if args.relabel_corpus else
            (_load_params_json(args.params_json) if args.params_json else _resolve_params_from_db(valid_ids))
        )

        total_pair_lines = len(parsed_pairs)
        malformed_lines = 0
        missing_params_seats: set[int] = set()
        gate_present_rows = 0
        label_counts: Counter[str] = Counter()
        seat_label_counts: dict[int | None, Counter[str]] = defaultdict(Counter)

        with open(args.out, "w", encoding="utf-8") as out:
            for line_no, pair, error in parsed_pairs:
                if pair is None:
                    malformed_lines += 1
                    row = _malformed_row(
                        line_no, error or "unknown parse error", args.band_ticks,
                        args.leg_tolerance_ticks, args.mis_pairing_divergence_mult,
                    )
                elif args.relabel_corpus:
                    try:
                        row, missing_params = _relabel_corpus_row(
                            pair, line_no, args.band_ticks, args.leg_tolerance_ticks,
                            args.mis_pairing_divergence_mult,
                        )
                    except ValueError as exc:
                        malformed_lines += 1
                        row = _malformed_row(
                            line_no, str(exc), args.band_ticks, args.leg_tolerance_ticks,
                            args.mis_pairing_divergence_mult,
                        )
                    else:
                        if missing_params and isinstance(row.get("seat_id"), int) and not isinstance(
                            row["seat_id"], bool
                        ):
                            missing_params_seats.add(row["seat_id"])
                else:
                    params = params_by_seat.get(pair["seat_id"])
                    if params is None:
                        missing_params_seats.add(pair["seat_id"])
                    row = _row_for_pair(
                        pair, params, line_no, args.band_ticks, args.leg_tolerance_ticks,
                        args.mis_pairing_divergence_mult,
                    )
                _write_jsonl_row(out, row)
                label_counts[row["label"]] += 1
                seat_label_counts[row["seat_id"]][row["label"]] += 1
                if (row.get("gate") or {}).get("present"):
                    gate_present_rows += 1

        summary = _summary_dict(total_pair_lines, total_pair_lines, malformed_lines,
                                missing_params_seats, label_counts, seat_label_counts,
                                gate_present_rows)
        if args.summary_out:
            with open(args.summary_out, "w", encoding="utf-8") as summary_out:
                json.dump(summary, summary_out, sort_keys=True, indent=2)
                summary_out.write("\n")
        _print_summary(summary)
        return 0
    except (OSError, RuntimeError) as exc:
        print(f"label_fidelity_pairs: error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
