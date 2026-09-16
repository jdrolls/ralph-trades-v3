#!/usr/bin/env python3
"""Read-only population edge reassessment.

Freezes the eligible population before scoring and writes only local JSON artifacts.
It deliberately uses the edge validator's pure compute function, never its persistence
or notification paths. Rejected rows are scored as a hypothetical first test; terminal
rejects are scored at the appeal confidence as observational controls.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import multiprocessing
import os
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "engine"), str(ROOT / "scripts")]
import edge_validate as ev  # noqa: E402


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                      default=str).encode()).hexdigest()


def jsonable(v):
    if isinstance(v, float) and not math.isfinite(v):
        return None
    if hasattr(v, "isoformat"):
        return v.isoformat()
    if isinstance(v, dict):
        return {str(k): jsonable(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [jsonable(x) for x in v]
    if hasattr(v, "item"):
        return jsonable(v.item())
    if not isinstance(v, (str, int, float, bool, type(None))):
        return str(v)
    return v


def revision():
    return subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, check=True,
                          capture_output=True, text=True).stdout.strip()


def load_population():
    from sqlalchemy import text
    from src.database.connection import get_db
    sql = text("""
      SELECT w.id, w.strategy_type_id, w.instrument_id, w.parameters,
             w.created_at, w.discovery_data_end, w.edge_status, w.status,
             w.apex_potential_score, w.oos_trade_count, w.edge_appeal_count,
             w.edge_first_oos_n, w.winner_mode, w.base_timeframe,
             i.active AS instrument_active
      FROM winners w
      JOIN runs r ON r.id = w.run_id AND r.optimization_mode = w.winner_mode
      JOIN instruments i ON i.id = w.instrument_id AND i.active = true
      WHERE w.status <> 'archived' AND w.winner_mode IN ('eval', 'pa')
      ORDER BY w.winner_mode, w.id
    """)
    with get_db() as db:
        db.execute(text("SET TRANSACTION READ ONLY"))
        return [dict(row._mapping) for row in db.execute(sql)]


def freeze(path: Path, rows, args):
    payload = {
        "contract": "edge-population-reassessment/v1",
        "frozen_at": datetime.now(timezone.utc).isoformat(),
        "source_revision": revision(),
        "selection": "non-archived, active instrument, eval/pa winner_mode, mode-matched run",
        "scoring": {"min_oos_trades": args.min_oos_trades, "ci_confidence": args.ci_confidence,
                    "appeal_ci_confidence": args.appeal_ci_confidence,
                    "ci_bootstrap": args.ci_bootstrap, "ci_seed": args.ci_seed,
                    "expectancy_bound_frac": args.expectancy_bound_frac,
                    "conservative_tp_fill": True, "ci_iid_bootstrap": False},
        "rows": jsonable(rows),
    }
    payload["population_hash"] = digest(payload["rows"])
    payload["manifest_hash"] = digest({k: v for k, v in payload.items() if k != "manifest_hash"})
    write_atomic(path, payload)
    return payload


def write_atomic(path: Path, payload):
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(jsonable(payload), sort_keys=True, indent=2,
                                    allow_nan=False) + "\n")
    temporary.replace(path)


def load_frozen(path: Path):
    payload = json.loads(path.read_text())
    claimed = payload.get("manifest_hash")
    actual = digest({k: v for k, v in payload.items() if k != "manifest_hash"})
    if not claimed or claimed != actual:
        raise SystemExit("frozen manifest hash mismatch")
    current = revision()
    if payload.get("source_revision") != current:
        raise SystemExit("frozen manifest source revision differs from current checkout")
    return payload


def cache_receipt():
    """Hash the preloaded bar frames so a rerun can prove its input cache identity."""
    from src.data.loader import DataLoader
    loader = DataLoader()
    frames = getattr(DataLoader, "_global_cache", {})
    if not frames:
        raise RuntimeError("bar preload produced an empty DataLoader cache")
    entries = []
    import pandas as pd
    for key in sorted(frames, key=str):
        frame = frames[key]
        # Read the source directory on every guard call. The worker processes have
        # copy-on-write caches, so parent cache metadata alone cannot detect a disk
        # replacement between chunks.
        from src.data.loader import source_signature
        fresh_signature = source_signature(loader._matching_source_paths(str(key)))
        loaded_signature = DataLoader._global_cache_signatures.get(key)
        if loaded_signature is None or jsonable(loaded_signature) != jsonable(fresh_signature):
            raise RuntimeError(f"source changed between preload and freeze: {key}")
        values = pd.util.hash_pandas_object(frame, index=True).values.tobytes()
        entries.append({"key": str(key), "rows": len(frame), "columns": list(frame.columns),
                        "start": str(frame.index.min()) if len(frame) else None,
                        "end": str(frame.index.max()) if len(frame) else None,
                        "sha256": hashlib.sha256(values).hexdigest(),
                        "source": jsonable(getattr(DataLoader, "_global_cache_provenance", {}).get(key, {})),
                        "signature": jsonable(fresh_signature)})
    return {"frames": entries, "cache_hash": digest(entries),
            "signature_hash": digest([(e["key"], e["signature"]) for e in entries])}


def source_signature_receipt():
    """Cheap disk identity probe used between chunks (never hashes frame contents)."""
    from src.data.loader import DataLoader, source_signature
    loader = DataLoader()
    frames = getattr(DataLoader, "_global_cache", {})
    if not frames:
        raise RuntimeError("bar preload produced an empty DataLoader cache")
    signatures = [(str(key), jsonable(source_signature(loader._matching_source_paths(str(key)))))
                  for key in sorted(frames, key=str)]
    return {"signature_hash": digest(signatures), "symbols": [key for key, _ in signatures]}


def assert_cache_unchanged(expected, rows):
    current = source_signature_receipt()
    required = {str(r["instrument_id"]).split(".")[0].upper() for r in rows}
    present = {str(key).split(".")[0].upper() for key in current["symbols"]}
    if not required.issubset(present):
        raise RuntimeError(f"preloaded cache missing selected symbols: {sorted(required - present)}")
    if current["signature_hash"] != expected["signature_hash"]:
        raise RuntimeError("bar source/cache signature changed during reassessment")


def score_one(winner, args_dict, eta):
    # Never pass a rejected winner into the appeal state machine for this population
    # observation. It is explicitly labelled a hypothetical first-test result.
    original = winner["edge_status"]
    control = original == "edge_rejected_final"
    w = dict(winner)
    if original in ("edge_rejected", "edge_rejected_final"):
        w["edge_status"] = "discovered"
    args = argparse.Namespace(**args_dict)
    if control:
        # Terminal controls model the stricter second-look bar without entering the
        # appeal state machine or consuming an appeal.
        args.ci_confidence = args.appeal_ci_confidence
    result = ev.compute_winner_verdict(w, args, eta)
    result = jsonable(result)
    result.update({"prior_status": original,
                   "observation_kind": "terminal_stricter_control" if control else
                                       ("rejected_hypothetical_first_test" if original == "edge_rejected"
                                        else "current_or_deferred"),
                   "terminal_control": control})
    return result


def repeat_probe(rows, args_dict, eta):
    """Score a fixed ID-only sample twice to detect nondeterministic computation."""
    selected = []
    for mode in ("eval", "pa"):
        selected.extend(sorted((r for r in rows if r.get("winner_mode") == mode),
                               key=lambda r: str(r["id"]))[:2])
    checks = []
    for row in selected:
        first = score_one(row, args_dict, eta)
        second = score_one(row, args_dict, eta)
        first_hash = digest(first)
        second_hash = digest(second)
        checks.append({"winner_id": str(row["id"]), "mode": row.get("winner_mode"),
                       "first_hash": first_hash, "second_hash": second_hash,
                       "match": first_hash == second_hash})
    return {"contract": "edge-population-repeat/v1", "sample_rule": "first two IDs per mode",
            "checks": checks, "all_match": all(c["match"] for c in checks)}


def main(argv=None):
    p = argparse.ArgumentParser()
    p.add_argument("--manifest", type=Path, required=True)
    p.add_argument("--results", type=Path, required=True)
    p.add_argument("--population-input", type=Path,
                   help="pre-captured JSON array (or {rows:[...]}); avoids a live selection query")
    p.add_argument("--workers", type=int, default=8)
    p.add_argument("--chunk-size", type=int, default=50)
    p.add_argument("--min-oos-trades", type=int, default=ev.DEFAULT_MIN_OOS_TRADES)
    p.add_argument("--ci-confidence", type=float, default=ev.DEFAULT_CI_CONFIDENCE)
    p.add_argument("--appeal-ci-confidence", type=float, default=ev.DEFAULT_APPEAL_CI_CONFIDENCE)
    p.add_argument("--ci-bootstrap", type=int, default=ev.DEFAULT_CI_BOOTSTRAP)
    p.add_argument("--ci-seed", type=int, default=ev.DEFAULT_CI_SEED)
    p.add_argument("--expectancy-bound-frac", type=float, default=ev.DEFAULT_EXPECTANCY_BOUND_FRAC)
    args = p.parse_args(argv)
    if args.workers < 1 or args.chunk_size < 1:
        p.error("workers and chunk-size must be positive")
    if (args.min_oos_trades != ev.DEFAULT_MIN_OOS_TRADES or
            args.ci_confidence != ev.DEFAULT_CI_CONFIDENCE or
            args.appeal_ci_confidence != ev.DEFAULT_APPEAL_CI_CONFIDENCE or
            args.ci_bootstrap != ev.DEFAULT_CI_BOOTSTRAP or
            args.ci_seed != ev.DEFAULT_CI_SEED or
            args.expectancy_bound_frac != ev.DEFAULT_EXPECTANCY_BOUND_FRAC):
        p.error("population contract uses only the registered edge-validator defaults")
    if args.manifest.exists():
        frozen = load_frozen(args.manifest)
        rows = frozen["rows"]
    elif args.population_input:
        captured = json.loads(args.population_input.read_text())
        rows = captured["rows"] if isinstance(captured, dict) else captured
        if not isinstance(rows, list) or not rows:
            raise SystemExit("population input must contain a non-empty rows array")
        frozen = freeze(args.manifest, rows, args)
    else:
        rows = load_population()
        frozen = freeze(args.manifest, rows, args)
    # Load every instrument's bars before any result is observed; fork workers inherit
    # the immutable cache copy. This is also the scorer's established efficient path.
    ev._prepare_for_fork(rows)
    receipt = cache_receipt()
    required_symbols = {str(r["instrument_id"]).split(".")[0].upper() for r in rows}
    present_symbols = {e["key"].split(".")[0].upper() for e in receipt["frames"]}
    if not required_symbols.issubset(present_symbols):
        raise RuntimeError(f"preloaded cache missing selected symbols: {sorted(required_symbols - present_symbols)}")
    if "data_cache_receipt" not in frozen:
        frozen["data_cache_receipt"] = receipt
        frozen["manifest_hash"] = digest({k: v for k, v in frozen.items() if k != "manifest_hash"})
        write_atomic(args.manifest, frozen)
    elif frozen["data_cache_receipt"]["cache_hash"] != receipt["cache_hash"]:
        raise SystemExit("preloaded bar cache hash differs from frozen manifest")
    expected = frozen["manifest_hash"]
    prior = {}
    if args.results.exists():
        for line in args.results.read_text().splitlines():
            if line:
                r = json.loads(line)
                if r.get("manifest_hash") != expected:
                    raise SystemExit("results manifest hash does not match frozen manifest")
                if r["winner_id"] in prior:
                    raise SystemExit("duplicate winner ID in results JSONL")
                prior[r["winner_id"]] = r
    if not set(prior).issubset({str(r["id"]) for r in rows}):
        raise SystemExit("foreign winner ID in results JSONL")
    pending = [r for r in rows if str(r["id"]) not in prior]
    args_dict = vars(ev.build_parser().parse_args([])).copy()
    args_dict.update({"min_oos_trades": args.min_oos_trades,
                      "ci_confidence": args.ci_confidence,
                      "appeal_ci_confidence": args.appeal_ci_confidence,
                      "ci_bootstrap": args.ci_bootstrap, "ci_seed": args.ci_seed,
                      "expectancy_bound_frac": args.expectancy_bound_frac,
                      "dry_run": True, "workers": args.workers,
                      "chunk_size": args.chunk_size})
    eta = ev._conservative_slippage_eta()
    repeat = repeat_probe(rows, args_dict, eta)
    args.results.with_suffix(args.results.suffix + ".repeat.json").write_text(
        json.dumps(repeat, sort_keys=True, indent=2) + "\n")
    if not repeat["all_match"]:
        raise SystemExit("deterministic repeat probe failed")
    ctx = multiprocessing.get_context("fork")
    args.results.parent.mkdir(parents=True, exist_ok=True)
    with args.results.open("a", buffering=1) as out, ProcessPoolExecutor(max_workers=args.workers, mp_context=ctx) as pool:
        for start in range(0, len(pending), args.chunk_size):
            assert_cache_unchanged(receipt, rows)
            futures = {pool.submit(score_one, row, args_dict, eta): row
                       for row in pending[start:start + args.chunk_size]}
            for future in as_completed(futures):
                result = future.result()
                result["manifest_hash"] = expected
                result["durable_status_unchanged"] = True
                out.write(json.dumps(result, sort_keys=True, allow_nan=False) + "\n")
                out.flush(); os.fsync(out.fileno())
            assert_cache_unchanged(receipt, rows)
            print(json.dumps({"checkpoint": start + len(futures), "total": len(rows)}), flush=True)
    all_results = [json.loads(line) for line in args.results.read_text().splitlines() if line]
    manifest_ids = {str(r["id"]) for r in rows}
    result_ids = {str(r["winner_id"]) for r in all_results}
    if result_ids != manifest_ids:
        raise SystemExit(f"incomplete result coverage: {len(result_ids)}/{len(manifest_ids)}")
    summary = {"contract": "edge-population-reassessment-summary/v1",
               "manifest_hash": expected, "total": len(all_results), "by_prior_status": {},
               "by_observed_status": {}}
    for result in all_results:
        prior_status = result.get("prior_status", "unknown")
        observed_status = result.get("edge_status", "unknown")
        summary["by_prior_status"][prior_status] = summary["by_prior_status"].get(prior_status, 0) + 1
        summary["by_observed_status"][observed_status] = summary["by_observed_status"].get(observed_status, 0) + 1
    args.results.with_suffix(args.results.suffix + ".summary.json").write_text(
        json.dumps(summary, sort_keys=True, indent=2) + "\n")
    print(json.dumps({"manifest": str(args.manifest), "results": str(args.results),
                      "population": len(rows), "resumed": len(prior),
                      "scored": len(pending), "manifest_hash": expected}))


if __name__ == "__main__":
    main()
