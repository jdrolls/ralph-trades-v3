#!/usr/bin/env python3
"""
PROOF GATE for the #723 keystone: prove the archetype-pooling accumulator
correct against history BEFORE anyone flips ``INHERITANCE_ENABLED`` True.

Strictly READ-ONLY. Writes to no table, changes no live state, never imports the
inheritance write-back path (which does not exist). It reads
``archetype_shadow_verdicts`` history and answers two decoupled questions:

  1. CORRECTNESS — is every stored verdict reproducible from authoritative inputs
     using the REAL producer rule (thresholds + ``decide_inheritance`` imported
     from ``archetype_verify``)? This covers: independent recomputation of the
     pooled aggregates from the contributor seat-rows, the pooled status rule,
     the never-waived-t0 invariant, intra-group replication consistency, AND
     re-derivation of every ``inherited_status`` (the flip-gating population is
     RE-DERIVED, never trusted from storage). A drift is a real bug -> exit 1.

  2. AUTHORIZATION — is there enough PROVEN inheritance evidence, with a
     false-positive rate under SLO AND proven post-inheritance survival (no
     censored events), to justify flipping the flag? Reported as ``flip_authorized``
     and decoupled from the exit code: a perfectly correct accumulator can be
     correct yet not authorized (today: zero inheritance events ever produced).

Audit boundary (made honest, not circular): per-seat ``t2`` and per-seat regime
coverage are NOT persisted on shadow rows and the snapshot-time values are
unrecoverable, so ``pooled_t2``, the regime COUNT, and #989's per-seat inheritance
regime floor cannot be independently recomputed. The status recompute uses the
stored ``pooled_regimes`` as a TRUSTED input — which still catches a
status-vs-its-own-inputs inconsistency, but cannot catch a corrupted regime count
itself. The inheritance recompute neutralizes only the missing regime-floor input;
a stored ``inherit_pending`` vs rederived ``inherit_execution_verified`` split is
counted as an audit-boundary hit. These limitations are surfaced as
``regime_coverage_audited: false`` and
``inherited_regime_floor_audited: false`` so any future flip decision is made
eyes-open. The #795 ``verified_seats`` input (per-seat ``seat_execution_status``
== ``execution_verified``) IS persisted and therefore fully recomputable — it is
NOT part of the audit boundary (issue #871 task 3: no schema change needed).

Criteria-epoch fidelity (issue #871): the producer's pooled-status RULE has changed
over the shadow history, so a single fixed recompute rule cannot reproduce every
stored verdict — a stored verdict is only reproducible with the rule IN FORCE at
its ``run_at``. This gate is therefore EPOCH-AWARE: it judges each snapshot by the
producer rule that wrote it (see ``_rule_for_run_at``). Two documented rule changes
segment the history:

  * ``EPOCH_795`` (#795, 2026-06-25): the pooled quality gate switched from
    ``pooled_t1_rate >= ARCHETYPE_T1_RATE`` to ``verified_seats >= M`` (#736
    execution_verified count); ``pooled_t1_rate`` was demoted to a diagnostic.
  * ``EPOCH_835`` (#835, 2026-07-02): ``DEFAULT_MIN_REGIMES`` (the regime floor)
    was raised 1 -> 2.

The CURRENT-epoch branch uses the IMPORTED live constants + ``decide_inheritance``
from ``archetype_verify`` as the oracle (verifier-fidelity: the current recompute
cannot silently drift from the producer). The HISTORICAL branches carry the frozen,
documented rule literals for their epoch — that is what "faithful to the rule at
write time" means, and it is the point, not re-implementation of the current rule.
"""

import argparse
import json
import os
import sys
from collections import defaultdict


# --- Real-producer imports (Verifier Fidelity) -----------------------------
def _load_archetype_verify():
    import importlib.util

    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "archetype_verify.py")
    spec = importlib.util.spec_from_file_location("archetype_verify", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_av = _load_archetype_verify()

# Imported REAL rule constants + the REAL inheritance decision.
ARCHETYPE_MIN_MATCHED = _av.ARCHETYPE_MIN_MATCHED
ARCHETYPE_MIN_REGIMES = _av.ARCHETYPE_MIN_REGIMES
MIN_DISTINCT_SEATS_M = _av.MIN_DISTINCT_SEATS_M
ARCHETYPE_T1_RATE = _av.ARCHETYPE_T1_RATE
INHERIT_MIN_REGIMES = _av.INHERIT_MIN_REGIMES
decide_inheritance = _av.decide_inheritance
instrument_root = _av.instrument_root
GOLD_GATED_ROOTS = _av.GOLD_GATED_ROOTS

THRESHOLDS = {
    "ARCHETYPE_MIN_MATCHED": ARCHETYPE_MIN_MATCHED,
    "ARCHETYPE_MIN_REGIMES": ARCHETYPE_MIN_REGIMES,
    "MIN_DISTINCT_SEATS_M": MIN_DISTINCT_SEATS_M,
    "ARCHETYPE_T1_RATE": ARCHETYPE_T1_RATE,
}

DEFAULT_FP_SLO = 0.02
DEFAULT_MIN_INHERIT_EVENTS = 20

# --- Criteria-epoch machinery (issue #871) ---------------------------------
# The producer's pooled-status RULE changed at these two deploys, so each stored
# snapshot must be judged by the rule in force at its run_at (see module docstring).
# run_at is a `timestamp WITHOUT time zone` column storing UTC, so these boundaries
# are NAIVE UTC datetimes and every parsed run_at is normalized to naive-UTC before
# comparison (avoids the tz-naive-vs-aware TypeError class). Boundaries are the PR
# merge timestamps; discovery runs land ~20:xx UTC, comfortably clear of both
# 22:58Z (#795) and 02:55Z (#835), so every real run partitions unambiguously
# (validated against live data 2026-07-03).
from datetime import datetime, timezone, date as _date  # noqa: E402

EPOCH_795 = datetime(2026, 6, 25, 22, 58, 41)  # #795 merge: t1_rate gate -> verified_seats gate
EPOCH_835 = datetime(2026, 7, 2, 2, 55, 45)    # #835 merge: DEFAULT_MIN_REGIMES 1 -> 2

# Historical regime floor before #835 raised it. Frozen literal = the rule at write time.
_LEGACY_MIN_REGIMES = 1

# A pooled-status rule: which regime floor applies and which quality axis gates.
# axis "t1_rate"        -> pooled_t1_rate >= ARCHETYPE_T1_RATE  (pre-#795)
# axis "verified_seats" -> verified_seats >= MIN_DISTINCT_SEATS_M  (#795+, #736)
_Rule = __import__("collections").namedtuple("_Rule", ["min_regimes", "axis", "epoch"])

# Current epoch uses the IMPORTED live constant so it cannot drift from the producer.
_CURRENT_RULE = _Rule(min_regimes=ARCHETYPE_MIN_REGIMES, axis="verified_seats", epoch="C(current)")


def _parse_run_at(run_at):
    """Normalize a shadow-row run_at to a NAIVE-UTC datetime, or None if unparseable.

    Accepts datetime / date / ISO-ish str. An aware datetime is converted to UTC then
    stripped to naive (the DB column is `timestamp WITHOUT time zone`, stored UTC).
    Returns None for values that are not real timestamps (synthetic test sentinels
    like "snap-000"); callers treat None as the legacy pre-#795 epoch.
    """
    if run_at is None:
        return None
    if isinstance(run_at, datetime):
        dt = run_at
    elif isinstance(run_at, _date):
        dt = datetime(run_at.year, run_at.month, run_at.day)
    elif isinstance(run_at, str):
        s = run_at.strip()
        # ISO first — fromisoformat honors +HH:MM / -HH:MM offsets and (via the Z swap)
        # Zulu. Do NOT pre-strip the offset: truncating a POSITIVE offset would parse the
        # value as naive-UTC and mis-epoch it near a boundary. strptime is the fallback for
        # date-only / no-offset forms older Pythons' fromisoformat rejects.
        dt = None
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S",
                        "%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
                try:
                    dt = datetime.strptime(s, fmt)
                    break
                except ValueError:
                    continue
            if dt is None:
                return None
    else:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _rule_for_run_at(run_at):
    """Return the producer pooled-status rule in force at run_at (epoch-aware).

    An unparseable run_at (synthetic sentinel) maps to the legacy pre-#795 epoch:
    production run_at is always a real timestamp, so this only affects test fixtures
    that operate in the historical t1_rate world.
    """
    dt = _parse_run_at(run_at)
    if dt is None or dt < EPOCH_795:
        return _Rule(min_regimes=_LEGACY_MIN_REGIMES, axis="t1_rate", epoch="A(pre-#795)")
    if dt < EPOCH_835:
        return _Rule(min_regimes=_LEGACY_MIN_REGIMES, axis="verified_seats", epoch="B(#795..#835)")
    return _CURRENT_RULE


def _status_from_rule(rec, regimes, rule):
    """Apply one epoch's pooled-status rule to recomputed aggregates + trusted regimes.

    Mirrors archetype_verify.pool_archetype_evidence's check list; matched/seats/t1
    thresholds always use the imported live constants (unchanged across epochs), while
    the regime floor and the quality axis come from `rule` (the two axes that #795/#835
    versioned). The regime COUNT stays a TRUSTED stored input (audit boundary).

    LOAD-BEARING ASSUMPTION: only the regime floor (#835) and the quality axis (#795)
    are epoch-versioned. ARCHETYPE_MIN_MATCHED and MIN_DISTINCT_SEATS_M are treated as
    epoch-INVARIANT — if either had ever changed, historical snapshots would be
    silently mis-judged. This is empirically safe: an un-modeled threshold change would
    leave residual irreproducible verdicts, and the gate runs clean (0 violations across
    all 1419 historical groups, 2026-07-03). Re-validate this assumption before adding a
    new epoch if either constant changes; add its boundary to _rule_for_run_at.
    """
    if rule.axis == "t1_rate":
        quality_ok = rec["pooled_t1_rate"] >= ARCHETYPE_T1_RATE
    else:
        quality_ok = rec["verified_seats"] >= MIN_DISTINCT_SEATS_M
    checks_pass = (
        rec["pooled_matched"] >= ARCHETYPE_MIN_MATCHED
        and regimes >= rule.min_regimes
        and rec["distinct_seats"] >= MIN_DISTINCT_SEATS_M
        and rec["every_contributor_t0_zero"]
        and quality_ok
    )
    return "archetype_verified" if checks_pass else "archetype_unverified"

# Group-level fields that MUST be identical across every seat-row of a (key, run_at)
# group (the producer replicates them per row).
_GROUP_FIELDS = (
    "pooled_matched", "pooled_t0", "pooled_t1", "pooled_t2",
    "pooled_regimes", "distinct_seats", "pooled_t1_rate", "archetype_status",
)
# Proof-critical fields where a NULL / non-numeric is a fidelity violation, not a silent 0.
_REQUIRED_INT_FIELDS = (
    "pooled_matched", "pooled_t0", "pooled_t1", "pooled_regimes",
    "distinct_seats", "seat_matched", "seat_t0", "seat_t1",
)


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


def _coerce_required(row, violations, ctx):
    """Flag NULL/non-numeric proof-critical fields as fidelity violations (MED-1)."""
    for field in _REQUIRED_INT_FIELDS:
        v = row.get(field)
        if v is None or (isinstance(v, str) and not v.strip().lstrip("-").isdigit()):
            violations.append({**ctx, "detail": f"required field {field} is NULL/non-numeric: {v!r}"})
    if row.get("archetype_status") is None:
        violations.append({**ctx, "detail": "required field archetype_status is NULL"})


# --- Pure analysis ---------------------------------------------------------
def recompute_pooled(seat_rows, stored_pooled_regimes, rule=None):
    """Independently recompute the pooled aggregates + status from contributor rows.

    The AGGREGATE recompute (matched / t0 / t1 / distinct_seats / t1_rate /
    verified_seats) is rule-INDEPENDENT — pure sums over the persisted seat columns.
    The STATUS label is rule-DEPENDENT and epoch-versioned: `rule` selects which
    producer pooled-status rule to apply (default = the CURRENT imported rule).
    Callers that judge a stored snapshot pass ``_rule_for_run_at(run_at)`` so each
    verdict is reproduced by the rule in force when it was written (issue #871).

    The regime COUNT is not recoverable per-seat, so the regime axis uses the stored
    pooled_regimes as a trusted input (module docstring "Audit boundary"). The #795
    ``verified_seats`` input IS recoverable — counted here from the persisted
    ``seat_execution_status``.
    """
    if rule is None:
        rule = _CURRENT_RULE
    eligible = [r for r in seat_rows if _i(r.get("seat_matched")) > 0]
    pooled_matched = sum(_i(r.get("seat_matched")) for r in eligible)
    pooled_t0 = sum(_i(r.get("seat_t0")) for r in eligible)
    pooled_t1 = sum(_i(r.get("seat_t1")) for r in eligible)
    distinct_seats = len(eligible)
    # never-waive-t0: any contributor t0>0 over ALL rows (matches producer)
    any_contributor_t0 = any(_i(r.get("seat_t0")) > 0 for r in seat_rows)
    every_contributor_t0_zero = (not any_contributor_t0) and bool(eligible)
    pooled_t1_rate = (pooled_t1 / pooled_matched) if pooled_matched > 0 else 0.0
    # #795/#736: count eligible contributors whose persisted per-seat verdict is the
    # 'execution_verified' literal — the recoverable input to the current status gate.
    verified_seats = sum(
        1 for r in eligible if r.get("seat_execution_status") == "execution_verified"
    )
    regimes = _i(stored_pooled_regimes)

    rec = {
        "pooled_matched": pooled_matched,
        "pooled_t0": pooled_t0,
        "pooled_t1": pooled_t1,
        "distinct_seats": distinct_seats,
        "pooled_t1_rate": pooled_t1_rate,
        "verified_seats": verified_seats,
        "every_contributor_t0_zero": every_contributor_t0_zero,
    }
    rec["status"] = _status_from_rule(rec, regimes, rule)
    rec["rule_epoch"] = rule.epoch
    return rec


def _seat_dict(row):
    """Build the seat dict shape decide_inheritance expects, from a shadow row."""
    return {
        "t0": _i(row.get("seat_t0")),
        "matched": _i(row.get("seat_matched")),
        "t1": _i(row.get("seat_t1")),
        "edge_status": row.get("seat_edge_status"),
        "execution_status": row.get("seat_execution_status"),
        # Per-seat regimes are not persisted on shadow rows, so #989's floor
        # cannot be reproduced. Neutralize only that unrecoverable branch so
        # the imported oracle's recoverable branches drive re-derivation.
        "regimes": INHERIT_MIN_REGIMES,
    }


def check_group(key, run_at, seat_rows, audit_boundary_counts=None):
    """Audit one group; return violations and optionally tally audit-boundary hits."""
    violations = []
    ctx = {"key": key, "run_at": str(run_at)}

    # MED-1: proof-critical NULL coercion.
    for r in seat_rows:
        _coerce_required(r, violations, ctx)

    # HIGH-1: intra-group replication consistency — every row must carry identical group fields.
    first = seat_rows[0]
    for r in seat_rows[1:]:
        for field in _GROUP_FIELDS:
            if r.get(field) != first.get(field):
                violations.append({**ctx, "detail": f"intra-group {field} disagreement: {first.get(field)!r} vs {r.get(field)!r}"})
                break

    stored = {
        "pooled_matched": _i(first.get("pooled_matched")),
        "pooled_t0": _i(first.get("pooled_t0")),
        "pooled_t1": _i(first.get("pooled_t1")),
        "pooled_regimes": _i(first.get("pooled_regimes")),
        "distinct_seats": _i(first.get("distinct_seats")),
        "pooled_t1_rate": _f(first.get("pooled_t1_rate")),
        "archetype_status": first.get("archetype_status"),
    }
    # Judge the stored status by the producer rule IN FORCE at this snapshot's run_at
    # (issue #871 criteria-epoch fidelity). The aggregate/value checks below are
    # rule-independent and stay enforced over ALL history.
    rule = _rule_for_run_at(run_at)
    rec = recompute_pooled(seat_rows, stored["pooled_regimes"], rule)

    for field in ("pooled_matched", "pooled_t0", "pooled_t1", "distinct_seats"):
        if stored[field] != rec[field]:
            violations.append({**ctx, "detail": f"{field}: stored={stored[field]} recomputed={rec[field]}"})
    if abs(stored["pooled_t1_rate"] - rec["pooled_t1_rate"]) > 1e-6:
        violations.append({**ctx, "detail": f"pooled_t1_rate: stored={stored['pooled_t1_rate']} recomputed={rec['pooled_t1_rate']}"})
    if stored["archetype_status"] != rec["status"]:
        violations.append({**ctx, "detail": f"archetype_status: stored={stored['archetype_status']} recomputed={rec['status']} (rule epoch {rule.epoch})"})

    # Never-waive-t0 (S12): a verified group must have zero contributor seat_t0.
    if stored["archetype_status"] == "archetype_verified":
        leak = [r.get("live_strategy_id") for r in seat_rows if _i(r.get("seat_t0")) > 0]
        if leak:
            violations.append({**ctx, "detail": f"t0_leak: archetype_verified group has contributor(s) seat_t0>0: {leak}"})

    # CRITICAL-2: RE-DERIVE inherited_status with the REAL decide_inheritance; flag drift.
    root = instrument_root(key.split("|")[0] if key else None)
    gold_gated = root in GOLD_GATED_ROOTS
    for r in seat_rows:
        stored_inh = r.get("inherited_status")
        if stored_inh is None:
            continue  # nullable; covered by required-field logic only for numeric fields
        rederived, _reason = decide_inheritance(_seat_dict(r), stored["archetype_status"], gold_gated)
        if rederived != stored_inh:
            if (
                stored_inh == "inherit_pending"
                and rederived == "inherit_execution_verified"
            ):
                # The producer may have applied #989's per-seat regime floor, but
                # that input is not persisted on shadow rows. All recoverable
                # branches still passed through the imported oracle above.
                if audit_boundary_counts is not None:
                    key_name = "inherited_regime_floor_boundary_hits"
                    audit_boundary_counts[key_name] = (
                        audit_boundary_counts.get(key_name, 0) + 1
                    )
                continue
            violations.append({
                **ctx,
                "detail": f"inherited_status re-derivation mismatch on seat {r.get('live_strategy_id')}: stored={stored_inh} rederived={rederived}",
            })
    return violations


def group_rows(all_rows):
    groups = defaultdict(list)
    for r in all_rows:
        groups[(r.get("archetype_key"), r.get("run_at"))].append(r)
    return groups


def _seat_trajectories(all_rows):
    """Per live_strategy_id: time-ordered (run_at, seat_t0, archetype_key, archetype_status)."""
    traj = defaultdict(list)
    for r in all_rows:
        traj[r.get("live_strategy_id")].append(
            (r.get("run_at"), _i(r.get("seat_t0")), r.get("archetype_key"), r.get("archetype_status"))
        )
    for sid in traj:
        traj[sid].sort(key=lambda x: (x[0] is None, x[0]))
    return traj


def analyze_fp_history(all_rows, require_survival=True):
    """False-positive + censored-survival analysis over the full snapshot history.

    pooled FP: a (seat, key) verified at T whose SAME-key trajectory later (>= T,
    excluding the verifying row) shows seat_t0>0 — a fatal the pooled verdict
    vouched against. Attribution is per (live_strategy_id, archetype_key) (MED-2).

    inheritance: rows with inherited_status=='inherit_execution_verified'. For each,
    classify (CRITICAL-3): FATAL (later/same-snapshot seat_t0>0), SURVIVED (a
    strictly-later snapshot with seat_t0==0), or CENSORED (no strictly-later
    observation at all -> survival unproven). A coverage-driven un-verification
    (matched drops, t0 stays 0) is SURVIVED/clean, never an FP.
    """
    traj = _seat_trajectories(all_rows)

    verified_instances = []  # (sid, key, run_at)
    verified_keys = set()
    for (key, run_at), rows in group_rows(all_rows).items():
        if rows[0].get("archetype_status") == "archetype_verified":
            verified_keys.add(key)
            for r in rows:
                verified_instances.append((r.get("live_strategy_id"), key, run_at))

    def _later_fatal(sid, key, at, inclusive):
        for (t, t0, k, _s) in traj.get(sid, []):
            if k != key:
                continue
            if t is None or at is None:
                continue
            same = (t == at)
            if (t > at) or (inclusive and same):
                # exclude the anchor row itself (its own t0 was asserted 0 at decision time)
                if same and t0 == 0:
                    continue
                if t0 > 0:
                    return t
        return None

    def _strictly_later_clean(sid, key, at):
        for (t, t0, k, _s) in traj.get(sid, []):
            if k != key or t is None or at is None:
                continue
            if t > at and t0 == 0:
                return True
        return False

    pooled_fp = []
    for sid, key, at in verified_instances:
        f = _later_fatal(sid, key, at, inclusive=False)
        if f is not None:
            pooled_fp.append({"live_strategy_id": sid, "key": key, "verified_at": str(at), "fatal_at": str(f)})
    pooled_fp_rate = (len(pooled_fp) / len(verified_instances)) if verified_instances else 0.0

    inherit_events = [r for r in all_rows if r.get("inherited_status") == "inherit_execution_verified"]
    fatal, survived, censored = [], [], []
    for r in inherit_events:
        sid, key, at = r.get("live_strategy_id"), r.get("archetype_key"), r.get("run_at")
        f = _later_fatal(sid, key, at, inclusive=True)
        if f is not None:
            fatal.append({"live_strategy_id": sid, "inherited_at": str(at), "fatal_at": str(f)})
        elif _strictly_later_clean(sid, key, at):
            survived.append({"live_strategy_id": sid, "inherited_at": str(at)})
        else:
            censored.append({"live_strategy_id": sid, "inherited_at": str(at)})
    inherit_fp_rate = (len(fatal) / len(inherit_events)) if inherit_events else None

    return {
        "verified_keys": sorted(k for k in verified_keys if k),
        "verified_contributor_instances": len(verified_instances),
        "pooled_fp_events": pooled_fp,
        "pooled_fp_rate": pooled_fp_rate,
        "inherit_event_count": len(inherit_events),
        "inherit_fatal_events": fatal,
        "inherit_survived_events": len(survived),
        "inherit_censored_events": censored,
        "inherit_fp_rate": inherit_fp_rate,
    }


def latest_run_verified_keys(all_rows):
    runs = [r.get("run_at") for r in all_rows if r.get("run_at") is not None]
    if not runs:
        return 0
    latest = max(runs)
    return len({
        r.get("archetype_key") for r in all_rows
        if r.get("run_at") == latest and r.get("archetype_status") == "archetype_verified"
    })


def prove(all_rows, fp_slo=DEFAULT_FP_SLO, min_inherit_events=DEFAULT_MIN_INHERIT_EVENTS):
    """Run the full proof. Returns a structured verdict dict (no side effects)."""
    fidelity_violations = []
    audit_boundary_counts = {"inherited_regime_floor_boundary_hits": 0}
    groups_checked = 0
    epoch_group_counts = defaultdict(int)
    for (key, run_at), rows in group_rows(all_rows).items():
        groups_checked += 1
        epoch_group_counts[_rule_for_run_at(run_at).epoch] += 1
        fidelity_violations.extend(check_group(key, run_at, rows, audit_boundary_counts))

    fp = analyze_fp_history(all_rows)
    pooled_fp_breach = fp["pooled_fp_rate"] > fp_slo
    # Zero-tolerance (S12 never-waive-t0): ANY proven post-inheritance fatal fails the gate
    # regardless of rate — a real-money inheritance flip cannot tolerate even one seat that
    # inherited execution_verified and then went t0>0. The SLO governs only the softer
    # pooled-scorer false-positive rate (§13 P2), not the actual promotion population.
    inherit_fatal_count = len(fp["inherit_fatal_events"])
    inherit_fp_breach = inherit_fatal_count > 0
    fidelity_pass = not fidelity_violations and not pooled_fp_breach and not inherit_fp_breach

    latest_verified = latest_run_verified_keys(all_rows)
    flip_reasons = []
    if fp["inherit_event_count"] < min_inherit_events:
        flip_reasons.append(f"only {fp['inherit_event_count']} inheritance event(s) in history (need >= {min_inherit_events})")
    if len(fp["inherit_censored_events"]) > 0:
        flip_reasons.append(f"{len(fp['inherit_censored_events'])} inheritance event(s) CENSORED — no proven post-inheritance survival")
    if inherit_fatal_count > 0:
        flip_reasons.append(f"{inherit_fatal_count} proven inheritance fatal(s) — zero-tolerance block (rate {fp['inherit_fp_rate']:.3f})")
    if latest_verified == 0:
        flip_reasons.append("latest accumulator run verified 0 archetype keys (nothing to inherit now)")
    if not fidelity_pass:
        flip_reasons.append("accumulator fidelity check FAILED")

    return {
        "groups_checked": groups_checked,
        "total_rows": len(all_rows),
        "thresholds": THRESHOLDS,
        "fp_slo": fp_slo,
        "min_inherit_events": min_inherit_events,
        # Honest audit boundaries: pooled regimes/t2 and the per-seat inheritance
        # regime floor are not independently recomputable from shadow rows.
        "regime_coverage_audited": False,
        "pooled_t2_audited": False,
        "inherited_regime_floor_audited": False,
        "inherited_regime_floor_boundary_hits": audit_boundary_counts[
            "inherited_regime_floor_boundary_hits"
        ],
        # Criteria-epoch fidelity (#871): each snapshot judged by the rule at its run_at.
        "status_epoch_aware": True,
        "status_rule_epochs": dict(epoch_group_counts),
        "fidelity_violations": fidelity_violations,
        "fidelity_pass": fidelity_pass,
        "latest_run_verified_keys": latest_verified,
        **fp,
        "flip_authorized": len(flip_reasons) == 0,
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
            "seat_matched, seat_t0, seat_t1, seat_t1_rate, "
            "seat_execution_status, seat_edge_status, inherited_status "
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
    print(f"audit boundary: regime_coverage_audited={verdict['regime_coverage_audited']} pooled_t2_audited={verdict['pooled_t2_audited']}")
    print(
        "inheritance regime-floor audit boundary: "
        f"audited={verdict['inherited_regime_floor_audited']} "
        f"hits={verdict['inherited_regime_floor_boundary_hits']}"
    )
    print(f"status epoch-aware={verdict.get('status_epoch_aware')} groups-by-epoch={verdict.get('status_rule_epochs')}")
    print(f"fidelity_pass={verdict['fidelity_pass']} violations={len(verdict['fidelity_violations'])}")
    for v in verdict["fidelity_violations"][:25]:
        print(f"  FIDELITY VIOLATION [{v.get('key')} @ {v.get('run_at')}]: {v.get('detail')}")
    print(f"verified_keys(all-history)={len(verdict['verified_keys'])} latest_run_verified_keys={verdict['latest_run_verified_keys']}")
    print(f"pooled_fp: {len(verdict['pooled_fp_events'])} event(s), rate={verdict['pooled_fp_rate']:.4f} over {verdict['verified_contributor_instances']} verified instances")
    ife = verdict["inherit_fp_rate"]
    print(
        f"inheritance: {verdict['inherit_event_count']} event(s) "
        f"[fatal={len(verdict['inherit_fatal_events'])} survived={verdict['inherit_survived_events']} "
        f"censored={len(verdict['inherit_censored_events'])}] fp_rate={'n/a' if ife is None else f'{ife:.4f}'}"
    )
    print(f"FLIP_AUTHORIZED: {'YES' if verdict['flip_authorized'] else 'NO'}")
    for reason in verdict["flip_blocked_reasons"]:
        print(f"  blocked: {reason}")


def empty_verdict(allow_empty, fp_slo=DEFAULT_FP_SLO, min_inherit_events=DEFAULT_MIN_INHERIT_EVENTS):
    """Verdict for an empty shadow table. HIGH-2: empty is a proof FAILURE by default."""
    ok = bool(allow_empty)
    return {
        "groups_checked": 0, "total_rows": 0, "thresholds": THRESHOLDS,
        "fp_slo": fp_slo, "min_inherit_events": min_inherit_events,
        "regime_coverage_audited": False, "pooled_t2_audited": False,
        "inherited_regime_floor_audited": False,
        "inherited_regime_floor_boundary_hits": 0,
        "status_epoch_aware": True, "status_rule_epochs": {},
        "fidelity_violations": [] if ok else [{"key": None, "run_at": None, "detail": "empty archetype_shadow_verdicts — no proof data (use --allow-empty to treat as benign)"}],
        "fidelity_pass": ok, "latest_run_verified_keys": 0,
        "verified_keys": [], "verified_contributor_instances": 0,
        "pooled_fp_events": [], "pooled_fp_rate": 0.0,
        "inherit_event_count": 0, "inherit_fatal_events": [], "inherit_survived_events": 0,
        "inherit_censored_events": [], "inherit_fp_rate": None,
        "flip_authorized": False,
        "flip_blocked_reasons": ["no shadow history" + ("" if ok else " (proof FAILURE — empty table)")],
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Prove the archetype accumulator correct vs history (#723 gate).")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--fp-slo", type=float, default=DEFAULT_FP_SLO)
    parser.add_argument("--min-inherit-events", type=int, default=DEFAULT_MIN_INHERIT_EVENTS)
    parser.add_argument("--allow-empty", action="store_true",
                        help="treat an empty shadow table as a non-failure (default: empty history is a proof FAILURE)")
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
        # HIGH-2: empty history is a proof FAILURE by default — a wrong/unpopulated DB
        # must NOT report a successful proof to CI/release automation.
        verdict = empty_verdict(args.allow_empty, args.fp_slo, args.min_inherit_events)
    else:
        verdict = prove(all_rows, fp_slo=args.fp_slo, min_inherit_events=args.min_inherit_events)

    if args.json:
        print(json.dumps(verdict, indent=2, default=str))
    else:
        _print_human(verdict)

    # Exit code reflects CORRECTNESS only. flip_authorized is reported separately.
    return 0 if verdict["fidelity_pass"] else 1


if __name__ == "__main__":
    sys.exit(main())
