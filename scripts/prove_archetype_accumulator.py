#!/usr/bin/env python3
"""
PROOF GATE for the #723 keystone: prove the archetype-pooling accumulator
correct against history BEFORE anyone flips ``INHERITANCE_ENABLED`` True.

This is strictly READ-ONLY. It writes to no table, changes no live strategy
state, and never imports the inheritance write-back path (which does not exist).
It reads ``archetype_shadow_verdicts`` history and answers two questions:

  1. CORRECTNESS  — is every stored verdict reproducible by the REAL producer
     code (``archetype_verify.pool_archetype_evidence``) from its own stored
     contributor seat-rows? (aggregate consistency + status-rule fidelity +
     the never-waived-t0 invariant). A drift here is a real bug -> non-zero exit.

  2. AUTHORIZATION — is there enough PROVEN inheritance evidence, with a
     false-positive rate under SLO, to justify flipping the flag? This is the
     gate the issue mandates. It is decoupled from the exit code: the
     accumulator can be perfectly CORRECT yet not yet AUTHORIZED (today's state:
     zero inheritance events ever produced).

Fidelity rule (graduated FixIssue gotcha): the decision thresholds and the
pooling/status logic are IMPORTED from ``archetype_verify`` and exercised as the
oracle — never re-implemented here — so this gate cannot silently greenlight the
exact drift it exists to catch.
"""

import argparse
import json
import os
import sys
from collections import defaultdict


# --- Real-producer imports (Verifier Fidelity) -----------------------------
# Load archetype_verify so we use the REAL pooling function + REAL thresholds as
# the oracle. archetype_verify itself tolerates a failed execution_verify load
# (forked-constant fallback), and pool_archetype_evidence depends only on the
# module-level ARCHETYPE_* constants, so this import is resilient.
def _load_archetype_verify():
    import importlib.util

    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "archetype_verify.py")
    spec = importlib.util.spec_from_file_location("archetype_verify", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_av = _load_archetype_verify()

POOL_FN = _av.pool_archetype_evidence
THRESHOLDS = {
    "ARCHETYPE_MIN_MATCHED": _av.ARCHETYPE_MIN_MATCHED,
    "ARCHETYPE_MIN_REGIMES": _av.ARCHETYPE_MIN_REGIMES,
    "MIN_DISTINCT_SEATS_M": _av.MIN_DISTINCT_SEATS_M,
    "ARCHETYPE_T1_RATE": _av.ARCHETYPE_T1_RATE,
}

# SLO defaults — the gate the issue (§13 P2) names: "scorer false-positive rate
# under SLO on historical data" + "pooled verdicts match a hand-checked sample".
DEFAULT_FP_SLO = 0.02            # max tolerated inheritance false-positive rate
DEFAULT_MIN_INHERIT_EVENTS = 20  # min proven inheritance events before a flip is authorizable


# --- Pure analysis ---------------------------------------------------------
def _i(value, default=0):
    try:
        return int(value if value is not None else default)
    except Exception:
        return default


def _f(value, default=0.0):
    try:
        return float(value if value is not None else default)
    except Exception:
        return default


def reconstruct_contributors(seat_rows, stored_pooled_regimes):
    """Rebuild the contributor list that the producer pooled, from stored seat-rows.

    seat_t2 and per-seat regime coverage are NOT persisted per row, so we feed
    t2=0 and inject the stored group pooled_regimes onto a single contributor so
    the real pool function's ``max(regimes)`` reproduces the stored value. Regime
    coverage is therefore taken as a given (it is not what this gate audits);
    matched / t0 / t1 / distinct-seats / t1_rate / status ARE audited against the
    real code.
    """
    contributors = []
    # The real pool fn computes pooled_regimes = max(regimes) over ELIGIBLE
    # (matched>0) contributors only. Inject the stored group regime coverage onto
    # the FIRST eligible contributor so the reproduction matches; injecting onto a
    # matched==0 seat would be filtered out and break the regime reconstruction.
    injected = False
    for r in seat_rows:
        matched = _i(r.get("seat_matched"))
        regimes = 0
        if matched > 0 and not injected:
            regimes = _i(stored_pooled_regimes)
            injected = True
        contributors.append(
            {
                "matched": matched,
                "t0": _i(r.get("seat_t0")),
                "t1": _i(r.get("seat_t1")),
                "t2": 0,
                "regimes": regimes,
            }
        )
    return contributors


def stored_group_view(seat_rows):
    """Group-level (replicated-per-row) stored verdict, taken from any one row."""
    r = seat_rows[0]
    return {
        "pooled_matched": _i(r.get("pooled_matched")),
        "pooled_t0": _i(r.get("pooled_t0")),
        "pooled_t1": _i(r.get("pooled_t1")),
        "pooled_regimes": _i(r.get("pooled_regimes")),
        "distinct_seats": _i(r.get("distinct_seats")),
        "pooled_t1_rate": _f(r.get("pooled_t1_rate")),
        "archetype_status": r.get("archetype_status"),
    }


def check_group(seat_rows, pool_fn=POOL_FN):
    """Reproduce one (archetype_key, run_at) group's verdict with the REAL code.

    Returns (recomputed_dict, list_of_discrepancies). Each discrepancy is a real
    fidelity violation that must force a non-zero exit.
    """
    stored = stored_group_view(seat_rows)
    contributors = reconstruct_contributors(seat_rows, stored["pooled_regimes"])
    recomputed = pool_fn(contributors)
    discrepancies = []

    def _cmp(field, rec_key, tol=0):
        sv = stored[field]
        rv = recomputed.get(rec_key)
        if isinstance(sv, float) or isinstance(rv, float):
            if abs(_f(sv) - _f(rv)) > (tol or 1e-9):
                discrepancies.append(f"{field}: stored={sv} recomputed={rv}")
        else:
            if _i(sv) != _i(rv):
                discrepancies.append(f"{field}: stored={sv} recomputed={rv}")

    _cmp("pooled_matched", "pooled_matched")
    _cmp("pooled_t0", "pooled_t0")
    _cmp("pooled_t1", "pooled_t1")
    _cmp("distinct_seats", "distinct_seats")
    _cmp("pooled_t1_rate", "pooled_t1_rate", tol=1e-6)
    if stored["archetype_status"] != recomputed.get("status"):
        discrepancies.append(
            f"archetype_status: stored={stored['archetype_status']} recomputed={recomputed.get('status')}"
        )

    # Never-waive-t0 invariant (S12): a verified group must have zero contributor t0.
    if stored["archetype_status"] == "archetype_verified":
        leak_seats = [
            r.get("live_strategy_id") for r in seat_rows if _i(r.get("seat_t0")) > 0
        ]
        if leak_seats:
            discrepancies.append(
                f"t0_leak: archetype_verified group has contributor(s) with seat_t0>0: {leak_seats}"
            )

    return recomputed, discrepancies


def group_rows(all_rows):
    """Bucket flat shadow rows into (archetype_key, run_at) groups."""
    groups = defaultdict(list)
    for r in all_rows:
        groups[(r.get("archetype_key"), r.get("run_at"))].append(r)
    return groups


def analyze_fp_history(all_rows):
    """Inheritance/pooled false-positive analysis over the full snapshot history.

    A pooled verified verdict at time T asserts every contributor t0==0. It is a
    FALSE POSITIVE if a seat it vouched for later (T' > T) develops seat_t0>0 — a
    fatal divergence the pooled shortcut had greenlit. This is distinguished from
    a COVERAGE-driven un-verification (a key stops verifying only because pooled
    matched coverage fell below the floor, NO contributor t0>0), which is NOT a
    fidelity false-positive.

    Inheritance events are rows where inherited_status == 'inherit_execution_verified';
    the inheritance FP rate is what actually gates the flip.
    """
    # seat_t0 trajectory: per live_strategy_id, ordered list of (run_at, seat_t0, status)
    seat_traj = defaultdict(list)
    for r in all_rows:
        seat_traj[r.get("live_strategy_id")].append(
            (r.get("run_at"), _i(r.get("seat_t0")), r.get("archetype_status"))
        )
    for sid in seat_traj:
        seat_traj[sid].sort(key=lambda x: (x[0] is None, x[0]))

    # Verified contributor instances: (live_strategy_id, run_at) where its group was verified.
    verified_instances = []
    verified_keys = set()
    for (key, run_at), rows in group_rows(all_rows).items():
        if stored_group_view(rows)["archetype_status"] == "archetype_verified":
            verified_keys.add(key)
            for r in rows:
                verified_instances.append((r.get("live_strategy_id"), run_at))

    pooled_fp_events = []
    for sid, run_at in verified_instances:
        for (t_prime, t0_prime, _status) in seat_traj.get(sid, []):
            if t_prime is not None and run_at is not None and t_prime > run_at and t0_prime > 0:
                pooled_fp_events.append(
                    {"live_strategy_id": sid, "verified_at": str(run_at), "fatal_at": str(t_prime), "seat_t0": t0_prime}
                )
                break

    verified_contributor_count = len(verified_instances)
    pooled_fp_rate = (len(pooled_fp_events) / verified_contributor_count) if verified_contributor_count else 0.0

    # Inheritance events — the population that actually gates the flip.
    inherit_events = [r for r in all_rows if r.get("inherited_status") == "inherit_execution_verified"]
    inherit_fp_events = []
    for r in inherit_events:
        sid, run_at = r.get("live_strategy_id"), r.get("run_at")
        for (t_prime, t0_prime, _s) in seat_traj.get(sid, []):
            if t_prime is not None and run_at is not None and t_prime > run_at and t0_prime > 0:
                inherit_fp_events.append({"live_strategy_id": sid, "inherited_at": str(run_at), "fatal_at": str(t_prime)})
                break
    inherit_fp_rate = (len(inherit_fp_events) / len(inherit_events)) if inherit_events else None

    return {
        "verified_keys": sorted(k for k in verified_keys if k),
        "verified_contributor_instances": verified_contributor_count,
        "pooled_fp_events": pooled_fp_events,
        "pooled_fp_rate": pooled_fp_rate,
        "inherit_event_count": len(inherit_events),
        "inherit_fp_events": inherit_fp_events,
        "inherit_fp_rate": inherit_fp_rate,
    }


def latest_run_verified_keys(all_rows):
    runs = [r.get("run_at") for r in all_rows if r.get("run_at") is not None]
    if not runs:
        return 0
    latest = max(runs)
    keys = {
        r.get("archetype_key")
        for r in all_rows
        if r.get("run_at") == latest and r.get("archetype_status") == "archetype_verified"
    }
    return len(keys)


def prove(all_rows, pool_fn=POOL_FN, fp_slo=DEFAULT_FP_SLO, min_inherit_events=DEFAULT_MIN_INHERIT_EVENTS):
    """Run the full proof. Returns a structured verdict dict (no side effects)."""
    groups = group_rows(all_rows)
    fidelity_violations = []
    groups_checked = 0
    for (_key, _run_at), rows in groups.items():
        groups_checked += 1
        _recomputed, discrepancies = check_group(rows, pool_fn=pool_fn)
        for d in discrepancies:
            fidelity_violations.append({"key": _key, "run_at": str(_run_at), "detail": d})

    fp = analyze_fp_history(all_rows)

    # Did the historical FP rate breach SLO? (pooled-level; and inheritance-level if events exist)
    pooled_fp_breach = fp["pooled_fp_rate"] > fp_slo
    inherit_fp_breach = (fp["inherit_fp_rate"] is not None) and (fp["inherit_fp_rate"] > fp_slo)

    fidelity_pass = not fidelity_violations and not pooled_fp_breach and not inherit_fp_breach

    # AUTHORIZATION — decoupled from CORRECTNESS.
    latest_verified = latest_run_verified_keys(all_rows)
    flip_reasons = []
    if fp["inherit_event_count"] < min_inherit_events:
        flip_reasons.append(
            f"only {fp['inherit_event_count']} inheritance event(s) in history (need >= {min_inherit_events})"
        )
    if fp["inherit_fp_rate"] is not None and fp["inherit_fp_rate"] > fp_slo:
        flip_reasons.append(f"inheritance FP rate {fp['inherit_fp_rate']:.3f} > SLO {fp_slo}")
    if latest_verified == 0:
        flip_reasons.append("latest accumulator run verified 0 archetype keys (nothing to inherit now)")
    if not fidelity_pass:
        flip_reasons.append("accumulator fidelity check FAILED")

    flip_authorized = len(flip_reasons) == 0

    return {
        "groups_checked": groups_checked,
        "total_rows": len(all_rows),
        "thresholds": THRESHOLDS,
        "fp_slo": fp_slo,
        "min_inherit_events": min_inherit_events,
        "fidelity_violations": fidelity_violations,
        "fidelity_pass": fidelity_pass,
        "latest_run_verified_keys": latest_verified,
        **fp,
        "flip_authorized": flip_authorized,
        "flip_blocked_reasons": flip_reasons,
    }


# --- DB layer (read-only) --------------------------------------------------
def load_shadow_history(db):
    from sqlalchemy import text

    rows = db.execute(
        text(
            "SELECT id, run_at, archetype_key, live_strategy_id, "
            "pooled_matched, pooled_t0, pooled_t1, pooled_t2, pooled_regimes, "
            "distinct_seats, pooled_t1_rate, archetype_status, "
            "seat_matched, seat_t0, seat_t1, seat_t1_rate, inherited_status "
            "FROM archetype_shadow_verdicts ORDER BY run_at, archetype_key, live_strategy_id"
        )
    ).fetchall()
    out = []
    for r in rows:
        m = r._mapping if hasattr(r, "_mapping") else r
        out.append({k: m[k] for k in m.keys()})
    return out


def _print_human(verdict):
    print("=== ARCHETYPE ACCUMULATOR PROOF GATE (#723, read-only) ===")
    print(f"thresholds: {verdict['thresholds']}")
    print(f"rows={verdict['total_rows']} groups_checked={verdict['groups_checked']}")
    print(f"fidelity_pass={verdict['fidelity_pass']} violations={len(verdict['fidelity_violations'])}")
    for v in verdict["fidelity_violations"][:20]:
        print(f"  FIDELITY VIOLATION [{v['key']} @ {v['run_at']}]: {v['detail']}")
    print(
        f"verified_keys(all-history)={len(verdict['verified_keys'])} "
        f"latest_run_verified_keys={verdict['latest_run_verified_keys']}"
    )
    print(
        f"pooled_fp: {len(verdict['pooled_fp_events'])} event(s), "
        f"rate={verdict['pooled_fp_rate']:.4f} over {verdict['verified_contributor_instances']} verified instances"
    )
    ife = verdict["inherit_fp_rate"]
    print(
        f"inheritance: {verdict['inherit_event_count']} event(s), "
        f"fp_rate={'n/a' if ife is None else f'{ife:.4f}'}"
    )
    print(f"FLIP_AUTHORIZED: {'YES' if verdict['flip_authorized'] else 'NO'}")
    for reason in verdict["flip_blocked_reasons"]:
        print(f"  blocked: {reason}")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Prove the archetype accumulator correct vs history (#723 gate).")
    parser.add_argument("--json", action="store_true", help="emit the verdict as JSON")
    parser.add_argument("--fp-slo", type=float, default=DEFAULT_FP_SLO)
    parser.add_argument("--min-inherit-events", type=int, default=DEFAULT_MIN_INHERIT_EVENTS)
    args = parser.parse_args(argv)

    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    engine_dir = os.path.join(repo_root, "engine")
    if engine_dir not in sys.path:
        sys.path.insert(0, engine_dir)

    from src.database.connection import SyncSessionLocal

    db = SyncSessionLocal()
    try:
        all_rows = load_shadow_history(db)
    finally:
        db.close()

    if not all_rows:
        print("WARN: archetype_shadow_verdicts is empty — nothing to prove (run archetype_verify first).")
        verdict = {
            "groups_checked": 0, "total_rows": 0, "thresholds": THRESHOLDS,
            "fp_slo": args.fp_slo, "min_inherit_events": args.min_inherit_events,
            "fidelity_violations": [], "fidelity_pass": True, "latest_run_verified_keys": 0,
            "verified_keys": [], "verified_contributor_instances": 0,
            "pooled_fp_events": [], "pooled_fp_rate": 0.0,
            "inherit_event_count": 0, "inherit_fp_events": [], "inherit_fp_rate": None,
            "flip_authorized": False,
            "flip_blocked_reasons": ["no shadow history"],
        }
    else:
        verdict = prove(all_rows, fp_slo=args.fp_slo, min_inherit_events=args.min_inherit_events)

    if args.json:
        print(json.dumps(verdict, indent=2, default=str))
    else:
        _print_human(verdict)

    # Exit code reflects CORRECTNESS only. flip_authorized is reported, never the
    # exit code — a correct-but-not-yet-authorized accumulator is exit 0.
    return 0 if verdict["fidelity_pass"] else 1


if __name__ == "__main__":
    sys.exit(main())
