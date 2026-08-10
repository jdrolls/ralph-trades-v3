#!/usr/bin/env python3
"""Re-open fidelity verdicts written by a superseded gate (issue #1544).

THE PROBLEM
-----------
`live_strategies.execution_status` persists forever; the evidence that produced it ages
out of execution_verify.py's staleness window. So a seat demoted to `exec_failed` by a
gate that was later found defective (#1524) or recalibrated (#1174/#1178/#1246/#1526/
#1543) stays demoted with nothing able to re-open it:

  * the nightly scorer's default cohort is `role='bench' AND is_enabled`, and 62 of the
    74 persisted `exec_failed` rows are DISABLED — no run loads them at all;
  * `evidence_velocity_allocator.classifyEvidence` maps `exec_failed` -> `fidelity_failed`
    -> disposition `repair`, and `refresh_bench.benchSeatAccruing` positively EXCLUDES
    `exec_failed`, so the verdict also keeps the seat out of the accruing cohort.

23 of those disabled rows carry reasons only REMOVED gates could have written ("T1 rate
0.870 below threshold 0.900", "live net P&L ... <= floor"). That is a one-way ratchet on
a promotion gate: demoted by a gate we no longer believe in, and permanently unrevisited.

WHAT THIS TOOL DOES — AND WHAT IT POINTEDLY DOES NOT
----------------------------------------------------
It CLEARS the stale verdict: `exec_failed` -> `verifying`, the transition the FT guard
already permits (migrate_2026-06-16 / #1173). That re-admits the seat to the cohorts the
normal pipeline scores, so the CURRENT-gate re-score is performed by the ordinary nightly
scorer — this tool never invents a verdict of its own and can never promote a seat. The
only way back to `execution_verified` remains a full pass of the live gate on real fills.

It does NOT touch `execution_evidence_reset_at`. The issue proposed routing that column,
and reading the live code says it is the wrong lever: `_effective_window_start` floors the
scorer's window at `GREATEST(window_start, execution_evidence_reset_at)`, so stamping it
DISCARDS the seat's accrued evidence. That is correct for its actual purpose — a
winner/seat/session IDENTITY change (#530), where the old fills belong to a different
strategy — and exactly backwards here, where the fills are still valid and it is the
VERDICT that is stale. Stamping it would destroy the very evidence that might exonerate
the seat. Recorded in the PR/issue rather than silently diverging from the issue text.

THE FOUR DECISIONS (#1544 "Decide")
-----------------------------------
1. TRIGGER — gate version, two tiers. `--trigger superseded-gate` (default) selects only
   verdicts whose gate GENERATION no longer exists, determined by
   `live_strategies.execution_gate_version` when present and by prose classification of
   `fail_reason` for pre-stamp rows (scripts/execution_gate_version.py).
   `--trigger version-mismatch` is the wider, self-maintaining form: any stamp that is not
   the current `EXECUTION_GATE_VERSION`, which is the only way to catch a WITHIN-family
   recalibration (a pre-#1543 fill-delta verdict reads identically to a post-#1543 one).
   It is opt-in because on a fleet that has just been backfilled it selects nearly
   everything. `unknown`-generation rows are NEVER selected without `--include-unknown`:
   clearing a blocking verdict we cannot attribute is the laundry cycle, not a fix.
2. PERSIST OR PROPOSE — proposes by default. Every run writes a JSONL proposal and prints
   a summary; `--apply` is required before a single row is written, mirroring how
   #1248/#1524/#1543 all landed opt-in.
3. LAUNDRY-CYCLE BRAKE — `execution_verdict_rescore_audit` carries UNIQUE
   (live_strategy_id, superseded_gate_version): a seat may be re-opened ONCE per
   superseded gate version, never repeatedly until it happens to pass. `--max-resets`
   (default 25) bounds a single run on top of that, and every clear records actor, both
   gate versions, and the full pre-image of the verdict it cleared.
4. MONEY-PATH SCOPE — `role='bench'` is a hard SQL predicate, not a flag: `live`,
   `grandfathered` and `test` seats are structurally unreachable, so no L3-monitored
   money-path seat can have its evidence epoch or verdict moved mid-flight. A seat with an
   OPEN `live_positions` row is refused as well (the gotcha #83 analogue). Say the strength
   of that second guard precisely, because it is weaker than the first: it is a
   check-before-write plus a re-check-after-write in a fresh snapshot, on a row-locked seat —
   NOT mutual exclusion. A position committing in the last instants before COMMIT is still
   possible, because the executor does not lock `live_strategies` when opening one.
   LOCK_SEAT_SQL / POST_CHECK_SQL below carry the full argument, including why that residual
   window cannot cause gotcha #83's harm: a clear disables nothing and touches no position.
   `quarantined` is out of scope: that is a T0 per-trade divergence signal, a different
   claim from a threshold gate, and it deserves its own adjudication.

USAGE
-----
    python3 scripts/execution_verdict_rescore.py                       # propose (default)
    python3 scripts/execution_verdict_rescore.py --apply --max-resets 10
    python3 scripts/execution_verdict_rescore.py \
        --historical-report reports/execution_verify_historical_*.jsonl   # enrich proposal

`--historical-report` optionally consumes the JSONL from
`execution_verify.py --historical-rescore` so each proposal row can show what the CURRENT
gate recomputes for seats that still have in-window evidence. It is advisory context for
the operator; selection never depends on it (an aged-out seat has no row there at all,
and those are precisely the seats this tool exists for).

Exit codes: 0 success (propose or apply) · 1 refused (missing schema, bad args) · 2 DB error.
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from execution_gate_version import (  # noqa: E402
    EXECUTION_GATE_VERSION,
    GEN_UNKNOWN,
    classify_gate_generation,
    is_superseded_generation,
)

ISSUE_REF = "#1544"
PRE_STAMP_PREFIX = "pre-stamp:"

#: Hard-scoped candidate read. `role='bench'` and `execution_status='exec_failed'` are SQL
#: predicates, not post-filters, so a money-path seat is never even fetched.
CANDIDATE_SQL = """
SELECT ls.id,
       ls.winner_id,
       ls.role,
       ls.is_enabled,
       ls.execution_status,
       ls.fail_reason,
       ls.matched_trades,
       ls.pnl_gap,
       ls.updated_at,
       {gate_version_select},
       EXISTS (
           SELECT 1 FROM live_positions lp
            WHERE lp.live_strategy_id = ls.id AND lp.closed_at IS NULL
       ) AS has_open_position
  FROM live_strategies ls
 WHERE ls.role = 'bench'
   AND ls.execution_status = 'exec_failed'
   {seat_filter}
 ORDER BY ls.id
"""

#: Row lock taken before the guards are re-checked. It serializes this clear against every
#: other writer of the SEAT row — the scorer's own `_persist`, the allocator, refresh_bench —
#: so two processes cannot interleave a status change on the same seat.
#:
#: It does NOT make the open-position check atomic, and pretending otherwise would be worse
#: than saying so: the executor does not lock `live_strategies` when it opens a position, so
#: under READ COMMITTED a position inserted after this statement's snapshot is invisible to
#: the `NOT EXISTS` below. The check is therefore check-at-time-of-write, not mutual
#: exclusion. POST_CHECK_SQL below shrinks that window to almost nothing by re-reading the
#: predicate in a fresh snapshot after the write and rolling back on a hit; what is left is
#: only a position committing between that statement and COMMIT. The residual race is also
#: benign by construction — a clear neither disables the seat nor touches the position, it
#: only moves a verdict from `exec_failed` to `verifying` for the nightly scorer to
#: recompute. Gotcha #83's actual harm (the executor stops monitoring a seat that still holds
#: a position) cannot arise, because nothing here disables anything. Closing the window
#: completely would require the position-opening path to take this same lock; that is a
#: change to the money path and is deliberately not made here.
LOCK_SEAT_SQL = """
SELECT ls.id
  FROM live_strategies ls
 WHERE ls.id = :sid
   AND ls.role = 'bench'
   AND ls.execution_status = 'exec_failed'
   FOR UPDATE
"""

#: The clear. The selection predicates are re-asserted here so the write cannot land on a row
#: that left the cohort between the read and the update — re-scored to another status, or
#: moved to `role='live'`. rowcount != 1 means the seat changed underneath us; skip it.
#:
#: `is_enabled` is deliberately NOT a predicate: enabled bench seats are legitimate
#: candidates (12 of the 74 persisted exec_failed rows were enabled on 2026-08-10), so a seat
#: being enabled mid-run changes nothing about whether its stale verdict should be cleared.
#: Role is what separates a promotion candidate from the money path, and role IS asserted.
APPLY_SQL = """
UPDATE live_strategies ls
   SET execution_status = 'verifying',
       fail_reason = :reason,
       execution_gate_version = :gate_version
 WHERE ls.id = :sid
   AND ls.role = 'bench'
   AND ls.execution_status = 'exec_failed'
   AND NOT EXISTS (
       SELECT 1 FROM live_positions lp
        WHERE lp.live_strategy_id = ls.id AND lp.closed_at IS NULL
   )
"""

#: Post-write re-check of the open-position guard, run as its own statement INSIDE the same
#: transaction. Under READ COMMITTED each statement takes a FRESH snapshot, so this sees any
#: position that committed after APPLY_SQL's snapshot — the exact interleaving APPLY_SQL's own
#: NOT EXISTS cannot see. A hit rolls the whole seat back (audit row included), turning an
#: invisible race into a detected-and-aborted one. What remains is only a position committing
#: between this statement and COMMIT, which follows immediately.
POST_CHECK_SQL = """
SELECT 1 FROM live_positions lp
 WHERE lp.live_strategy_id = :sid AND lp.closed_at IS NULL
 LIMIT 1
"""

AUDIT_SQL = """
INSERT INTO execution_verdict_rescore_audit
    (live_strategy_id, winner_id, superseded_gate_version, current_gate_version,
     prior_execution_status, prior_fail_reason, prior_matched_trades, prior_pnl_gap,
     new_execution_status, actor, issue_ref)
VALUES
    (:sid, :winner_id, :superseded, :current, :prior_status, :prior_reason,
     :prior_matched, :prior_pnl_gap, 'verifying', :actor, :issue_ref)
"""


# ── plumbing ─────────────────────────────────────────────────────────────────────────


def _row_get(row: Any, key: str, default: Any = None) -> Any:
    mapping = getattr(row, "_mapping", row)
    try:
        return mapping.get(key, default)
    except AttributeError:
        return getattr(row, key, default)


def _open_session(dsn: Optional[str]):
    """Session factory. `--dsn` for an ephemeral/test DB; otherwise the engine's own."""
    if dsn:
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker

        return sessionmaker(bind=create_engine(dsn, future=True))()
    engine_root = SCRIPT_DIR.parent / "engine"
    if str(engine_root) not in sys.path:
        sys.path.insert(0, str(engine_root))
    from src.database.connection import SyncSessionLocal  # noqa: WPS433

    return SyncSessionLocal()


def _object_exists(db, sql: str, params: Dict[str, Any]) -> bool:
    from sqlalchemy import text

    return bool(db.execute(text(sql), params).scalar())


def _has_gate_version_column(db) -> bool:
    return _object_exists(
        db,
        "SELECT 1 FROM information_schema.columns "
        "WHERE table_name='live_strategies' AND column_name='execution_gate_version'",
        {},
    )


def _has_audit_table(db) -> bool:
    return _object_exists(
        db,
        "SELECT 1 FROM information_schema.tables "
        "WHERE table_name='execution_verdict_rescore_audit'",
        {},
    )


def _echo_db_identity(db) -> None:
    """DB-safety rule 2: name the database and port before any write."""
    from sqlalchemy import text

    row = db.execute(text("SELECT current_database(), inet_server_port()")).fetchone()
    print(f"db={row[0]} port={row[1]}")


# ── classification ───────────────────────────────────────────────────────────────────


def resolve_generation(stamp: Optional[str], fail_reason: Optional[str]) -> str:
    """The gate generation a persisted verdict was written under.

    A real scorer stamp is authoritative. A `pre-stamp:*` value is the migration's prose
    backfill, so the generation it encodes is re-derived from the reason itself (the two
    agree by construction; re-deriving keeps this tool correct even against a DB whose
    backfill predates a change to the patterns).
    """
    if stamp and not stamp.startswith(PRE_STAMP_PREFIX):
        return "current" if stamp == EXECUTION_GATE_VERSION else f"stamped:{stamp}"
    return classify_gate_generation(fail_reason)


def is_candidate(generation: str, stamp: Optional[str], trigger: str,
                 include_unknown: bool) -> tuple[bool, str]:
    """Selection verdict + the reason to record. Returns (selected, why)."""
    if generation == GEN_UNKNOWN:
        if not include_unknown:
            return False, "unattributable-gate (use --include-unknown to adjudicate)"
        return True, "unattributable-gate (explicitly included)"
    if is_superseded_generation(generation):
        return True, f"gate removed: {generation}"
    if trigger == "version-mismatch":
        effective = stamp or ""
        if effective != EXECUTION_GATE_VERSION:
            return True, f"gate version {effective or 'unstamped'} != {EXECUTION_GATE_VERSION}"
        return False, "current gate version"
    return False, "current gate generation"


# ── report ───────────────────────────────────────────────────────────────────────────


def _load_historical_recomputes(path: Optional[str]) -> Dict[int, str]:
    """seat id -> recomputed status, from an execution_verify --historical-rescore JSONL."""
    if not path:
        return {}
    out: Dict[int, str] = {}
    try:
        with open(path, "r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if row.get("record_type") != "seat":
                    continue
                sid = row.get("live_strategy_id")
                if sid is not None and row.get("recomputed_status"):
                    out[int(sid)] = str(row["recomputed_status"])
    except OSError as exc:
        print(f"WARN: could not read --historical-report {path}: {exc} "
              "— proposal continues without recomputed context")
    return out


def _default_report_path() -> str:
    stamp = datetime.utcnow().strftime("%Y%m%dT%H%M%SZ")
    return os.path.join(os.getcwd(), "reports", f"execution_verdict_rescore_{stamp}.jsonl")


def _write_report(path: str, rows: List[Dict[str, Any]], summary: Dict[str, Any]) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, default=str) + "\n")
        handle.write(json.dumps({"record_type": "summary", **summary}, default=str) + "\n")


def _cleared_reason(prior_reason: Optional[str], generation: str) -> str:
    """Annotated reason that PRESERVES the pre-image — the audit row is not the only copy."""
    return (
        f"rescore-cleared ({ISSUE_REF}): verdict written under superseded gate "
        f"'{generation}'; re-scoring under {EXECUTION_GATE_VERSION}. "
        f"Prior verdict: {prior_reason or '(none recorded)'}"
    )


# ── main ─────────────────────────────────────────────────────────────────────────────


def _parse_args(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--apply", action="store_true",
                   help="persist the clears. Without it the run is read-only (default).")
    p.add_argument("--trigger", choices=("superseded-gate", "version-mismatch"),
                   default="superseded-gate",
                   help="superseded-gate (default): only gates that no longer exist. "
                        "version-mismatch: any stamp != the current gate version.")
    p.add_argument("--include-unknown", action="store_true",
                   help="also select verdicts whose gate cannot be attributed. Off by default.")
    p.add_argument("--max-resets", type=int, default=25,
                   help="upper bound on clears in one run (default 25). "
                        "Independent of the one-shot-per-gate-version rule.")
    p.add_argument("--strategy-id", type=int, default=None,
                   help="scope to a single live_strategies.id")
    p.add_argument("--historical-report", default=None,
                   help="execution_verify.py --historical-rescore JSONL, for recomputed context")
    p.add_argument("--report-jsonl", default=None, help="proposal output path")
    p.add_argument("--actor", default=None, help="recorded in the audit trail")
    p.add_argument("--dsn", default=None, help="SQLAlchemy DSN (tests / ephemeral DBs)")
    return p.parse_args(argv)


def main(argv=None) -> int:
    args = _parse_args(argv)
    from sqlalchemy import text
    from sqlalchemy.exc import IntegrityError

    actor = args.actor or f"execution_verdict_rescore.py@{getpass.getuser()}"
    report_path = args.report_jsonl or _default_report_path()
    recomputed = _load_historical_recomputes(args.historical_report)

    print(f"execution_verdict_rescore: {ISSUE_REF} stale-gate verdict re-score path")
    print(f"mode={'APPLY' if args.apply else 'PROPOSE (read-only)'} trigger={args.trigger} "
          f"include_unknown={args.include_unknown} max_resets={args.max_resets} "
          f"gate_version={EXECUTION_GATE_VERSION}")

    try:
        db = _open_session(args.dsn)
    except Exception as exc:  # pragma: no cover - environment dependent
        print(f"ERROR: could not open a database session: {exc}")
        return 2

    try:
        _echo_db_identity(db)
        has_stamp = _has_gate_version_column(db)
        has_audit = _has_audit_table(db)
        if not has_stamp:
            print("NOTE: live_strategies.execution_gate_version absent — classifying from "
                  "fail_reason prose only (apply scripts/migrate_2026-08-10_1544_gate_version_rescore.sql "
                  "for the exact stamp).")
        if args.apply and not has_audit:
            print("REFUSED: --apply needs execution_verdict_rescore_audit (the one-shot brake "
                  "and the audit trail). Apply "
                  "scripts/migrate_2026-08-10_1544_gate_version_rescore.sql first.")
            return 1

        sql = CANDIDATE_SQL.format(
            gate_version_select=("ls.execution_gate_version" if has_stamp
                                 else "NULL::text AS execution_gate_version"),
            seat_filter=("AND ls.id = :sid" if args.strategy_id is not None else ""),
        )
        params = {"sid": args.strategy_id} if args.strategy_id is not None else {}
        seats = db.execute(text(sql), params).fetchall()

        already: Dict[int, set] = {}
        if has_audit and seats:
            for row in db.execute(text(
                "SELECT live_strategy_id, superseded_gate_version "
                "  FROM execution_verdict_rescore_audit"
            )).fetchall():
                already.setdefault(int(row[0]), set()).add(str(row[1]))

        rows: List[Dict[str, Any]] = []
        applied = 0
        skipped_one_shot = 0
        skipped_open_position = 0
        skipped_budget = 0
        write_failures = 0

        for seat in seats:
            sid = int(_row_get(seat, "id"))
            stamp = _row_get(seat, "execution_gate_version")
            prior_reason = _row_get(seat, "fail_reason")
            generation = resolve_generation(stamp, prior_reason)
            selected, why = is_candidate(generation, stamp, args.trigger, args.include_unknown)
            has_open = bool(_row_get(seat, "has_open_position"))
            one_shot_hit = generation in already.get(sid, set())

            record = {
                "record_type": "candidate",
                "live_strategy_id": sid,
                "winner_id": str(_row_get(seat, "winner_id")),
                "role": _row_get(seat, "role"),
                "is_enabled": bool(_row_get(seat, "is_enabled")),
                "stored_status": _row_get(seat, "execution_status"),
                "stored_gate_version": stamp,
                "gate_generation": generation,
                "selected": selected,
                "selection_reason": why,
                "matched_trades": _row_get(seat, "matched_trades"),
                "pnl_gap": _row_get(seat, "pnl_gap"),
                "prior_fail_reason": prior_reason,
                "has_open_position": has_open,
                "already_rescored_for_this_gate": one_shot_hit,
                "recomputed_status": recomputed.get(sid),
                "proposed_status": "verifying" if selected else None,
                "applied": False,
            }

            if not selected:
                rows.append(record)
                continue
            if has_open:
                skipped_open_position += 1
                record["skip_reason"] = "open live_positions row (gotcha #83 analogue)"
                rows.append(record)
                continue
            if one_shot_hit:
                skipped_one_shot += 1
                record["skip_reason"] = "already re-scored once for this gate version"
                rows.append(record)
                continue
            if not args.apply:
                rows.append(record)
                continue
            if applied >= args.max_resets:
                skipped_budget += 1
                record["skip_reason"] = f"--max-resets {args.max_resets} reached"
                rows.append(record)
                continue

            try:
                # Lock the seat row first, then re-assert the guards against the locked row.
                # A seat that moved out of the cohort between the candidate read and here
                # returns no row — skip it rather than clearing a verdict we never graded.
                if db.execute(text(LOCK_SEAT_SQL), {"sid": sid}).fetchone() is None:
                    db.rollback()
                    record["skip_reason"] = "seat left the cohort between read and write"
                    rows.append(record)
                    continue
                db.execute(text(AUDIT_SQL), {
                    "sid": sid,
                    "winner_id": _row_get(seat, "winner_id"),
                    "superseded": generation,
                    "current": EXECUTION_GATE_VERSION,
                    "prior_status": _row_get(seat, "execution_status"),
                    "prior_reason": prior_reason,
                    "prior_matched": _row_get(seat, "matched_trades"),
                    "prior_pnl_gap": _row_get(seat, "pnl_gap"),
                    "actor": actor,
                    "issue_ref": ISSUE_REF,
                })
                result = db.execute(text(APPLY_SQL), {
                    "sid": sid,
                    "reason": _cleared_reason(prior_reason, generation),
                    "gate_version": EXECUTION_GATE_VERSION,
                })
                rowcount = getattr(result, "rowcount", None)
                if rowcount != 1:
                    db.rollback()
                    write_failures += 1
                    record["skip_reason"] = (
                        f"guarded UPDATE touched {rowcount} rows (seat changed under the read)")
                    rows.append(record)
                    continue
                if db.execute(text(POST_CHECK_SQL), {"sid": sid}).fetchone() is not None:
                    db.rollback()
                    skipped_open_position += 1
                    record["skip_reason"] = (
                        "a live_positions row opened during the clear — rolled back")
                    rows.append(record)
                    continue
                db.commit()
                applied += 1
                record["applied"] = True
                print(f"RESCORE_CLEARED seat={sid} generation={generation} "
                      f"exec_failed -> verifying")
            except IntegrityError:
                # The one-shot unique index is the authority; the in-memory `already` map is
                # only a fast path. A race that gets here is correctly refused.
                db.rollback()
                skipped_one_shot += 1
                record["skip_reason"] = "one-shot unique index refused a duplicate re-score"
                rows.append(record)
                continue
            except Exception as exc:
                db.rollback()
                write_failures += 1
                record["skip_reason"] = f"write failed: {exc}"
                rows.append(record)
                continue
            rows.append(record)

        summary = {
            "issue": ISSUE_REF,
            "mode": "apply" if args.apply else "propose",
            "trigger": args.trigger,
            "gate_version": EXECUTION_GATE_VERSION,
            "scanned": len(seats),
            "selected": sum(1 for r in rows if r["selected"]),
            "applied": applied,
            "skipped_one_shot": skipped_one_shot,
            "skipped_open_position": skipped_open_position,
            "skipped_budget": skipped_budget,
            "write_failures": write_failures,
            "actor": actor,
            "report": report_path,
        }
        _write_report(report_path, rows, summary)

        print("RESCORE_SUMMARY " + " ".join(f"{k}={v}" for k, v in summary.items()
                                            if k not in ("issue", "actor")))
        for row in [r for r in rows if r["selected"]][:15]:
            print(f"RESCORE_CANDIDATE seat={row['live_strategy_id']} "
                  f"enabled={row['is_enabled']} generation={row['gate_generation']} "
                  f"matched={row['matched_trades']} applied={row['applied']} "
                  f"reason={row['selection_reason']}")
        if not args.apply and summary["selected"]:
            print(f"PROPOSE-ONLY: {summary['selected']} seat(s) would be re-opened. "
                  "Re-run with --apply to persist.")
        if write_failures:
            print(f"ALARM: {write_failures} clear(s) failed to persist — re-run and inspect.")
            return 2
        return 0
    except Exception as exc:
        try:
            db.rollback()
        except Exception:
            pass
        print(f"ERROR: {exc}")
        return 2
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
