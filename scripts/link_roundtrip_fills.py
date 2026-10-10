#!/usr/bin/env python3
"""
Round-trip fill linker for issue #505.

Problem
-------
The live executor's reconciler links only ONE leg of a closed round-trip to its
`live_positions` row via `nt_executions.matched_position_id` (the 60s reconciler
links one side; the opposite leg's fill is left `matched_position_id = NULL`,
carrying only `classification = 'matched_order'`). The P2 execution-fidelity
scorer (`execution_verify.py::_load_live_roundtrips`) reads fills ONLY via
`ne.matched_position_id = lp.id`, so a position with one linked leg yields an
entry XOR exit price -> `uncomputable` -> the seat can never be scored.

Fix (standalone, executor untouched)
------------------------------------
For each closed position that already has >= 1 linked fill, derive its
account/instrument from that linked fill, then find the UNMATCHED opposite-leg
fill (same account+instrument, opposite normalized side, within the position's
time window) and link it. One-time backfill AND safe to run on cadence before
`execution_verify`. The live `ralph-live` executor is NOT modified.

Incremental + resumable (#868)
------------------------------
Only SINGLE-LEG positions (missing a side) are real work; a COMPLETE round-trip
(both buy- and sell-normalized legs already linked) needs nothing. Earlier this
loaded EVERY closed position with >=1 linked fill and skipped the complete ones
in Python, re-scanning the whole ~2-month history (~4200 rows, ~99% complete)
every night -> the N+1 loop + verify re-scan blew past the 900s nightly-batch
budget and, because `run()` committed only once at the very end, the SIGTERM
rolled back ALL progress (a zero-commit cliff, no execution_verified since
2026-06-25). Two changes fix it WITHOUT raising the timeout (which would just
move the cliff): (1) `_load_target_positions` excludes complete positions at the
SQL layer (`_SINGLE_LEG_ONLY_CLAUSE`), collapsing the cohort ~4200 -> ~50; and
(2) `run()` commits in chunks (`COMMIT_CHUNK_POSITIONS`) so a timed-out run keeps
the links it already applied and the next run resumes on the remainder.

Safety
------
- DRY-RUN BY DEFAULT. Writes only with `--apply`.
- `verify_linkage()` returns bool; `main()` exits 1 on any failure (money-path
  DB-write discipline) so a `set -e` cron wrapper surfaces failures.
- The verify audit is scoped to the pos_ids `run()` actually examined (#1853) and
  the run re-plans its own DEFERRED positions once at the end, so a concurrent
  reconciler link mid-run or an ambiguity resolved by the run's own later links
  can no longer produce a false residual-fail (the 2026-09-08/09 CRITICAL
  nightly-batch alarms).
- Each UPDATE is scoped `WHERE id=:fid AND matched_position_id IS NULL` with a
  rowcount==1 guard -> never steals an already-linked fill, idempotent on re-run.
- Each candidate fill is consumed at most once per run (no double-linking).
- Fail-safe: any ambiguous/zero-candidate position is SKIPPED (logged), never
  force-linked to a wrong fill (a wrong link would corrupt the round-trip price
  and the downstream verdict).
- Cohort defaults to role='bench' pending/verifying (what P2 scores); `--live`
  ADDS all role='live' seats (#546 — funded gold/silver/etc. round-trips need
  linkage so the PMC metals realized-P&L cross-check / #473-class guard can
  verify the exact funded cohort the guard exists for); `--all` widens to every
  role/status. The bare-script default leaves live seats alone — the nightly
  cron wrapper opts into `--live`.

Live-seat extension (#546)
--------------------------
The bench-only default left LIVE seats' single-leg round-trips permanently
unlinked, so the metals realized-P&L cross-check stayed blind on the funded
gold/silver seats (the seat-243 phantom class). `--live` adds those seats. The
quantity-match assembly rules (`_assemble_leg_fills`) are role-agnostic and DEFER
on any ambiguity, but funded accounts differ from bench sim accounts in two ways
that the extension hardens against (both Forge CRITICALs):
  1. PROVENANCE — funded accounts carry unmatched external/manual/test fills
     (`possibly_external` / `orphan` / `mirror` / `pre_session_test`) that bench
     does not. `_candidate_fills` therefore restricts the pool to
     `classification = 'matched_order'` (the real unlinked-leg class) so a stray
     external fill can never be bound as a fabricated leg.
  2. CONCURRENCY — ralph-live trades funded seats OVERNIGHT, when this linker's
     timer fires; its reconciler / nt_recovery write the same columns with
     different guards. The live arm therefore only considers positions closed
     more than `LIVE_SETTLE_MARGIN` ago, after which no executor path touches the
     fills and the `matched_position_id IS NULL` guard is the sole writer's gate.
Live seats are pending/grandfathered/execution_verified (NOT pending/verifying
like bench), so `--live` carries no execution_status restriction on the live arm.
"""

import sys, os, argparse
from datetime import timedelta


# ═══════════════════════════════════════════════════════════════════════════════
# Constants (PRD §13-adjacent tunables)
# ═══════════════════════════════════════════════════════════════════════════════

# How far BEFORE opened_at an open-leg fill may sit (NT exec timestamp can slightly
# precede the position's recorded opened_at).
OPEN_TOL_SECS = 120
# How far AFTER closed_at a close-leg fill may sit.
CLOSE_TOL_SECS = 300
# Max time gap between a missing leg's expected timestamp (opened_at / closed_at) and the
# nearest candidate fill that we will accept as THIS position's leg. A position's own
# open/close fill is ~simultaneous with opened_at/closed_at (seconds); a fill farther than
# this is almost certainly a NEIGHBOR round-trip's stray fill that merely fell inside the
# generous candidacy window. Reject it -> the leg stays unlinked -> the round-trip stays
# uncomputable -> DEFER, never a wrong-fill link that would corrupt the round-trip price
# and the T0/T1/T2 verdict (code-review #506: neighbor cross-link in dense sessions).
MAX_LEG_DELTA_SECS = 120
# A backfill that links 0 rows across a non-empty candidate cohort is suspicious;
# surfaced as a WARN, not a hard failure (a fully-linked cohort is also 0 links).

# Resumable chunked-commit granularity (#868). run() flushes progress every this-many
# newly-completed positions (not just once at the end) so a mid-run SIGTERM — e.g. the 900s
# nightly-batch per-job budget — keeps the links already applied instead of rolling back the
# whole run (the zero-progress cliff). Each link is an idempotent scoped IS-NULL UPDATE, so a
# resumed next run re-processes only the still-incomplete remainder. With the #868 single-leg
# cohort filter the real cohort is small (~50), so this rarely fires today; it is the durability
# floor for a large backlog (e.g. after a multi-day bench freeze) so a bigger cohort can never
# reintroduce the all-or-nothing timeout cliff.
COMMIT_CHUNK_POSITIONS = 200


# ═══════════════════════════════════════════════════════════════════════════════
# Pure helpers
# ═══════════════════════════════════════════════════════════════════════════════

def _norm_side(side) -> str:
    """Collapse Long/Short and Buy/Sell onto the same buy/sell axis (mirrors
    execution_verify._norm_side — a long fill IS a buy, a short fill IS a sell)."""
    s = str(side).strip().lower() if side is not None else ""
    if s in ("buy", "long", "b"):
        return "buy"
    if s in ("sell", "short", "s"):
        return "sell"
    return s


def _epoch(ts):
    try:
        return ts.timestamp() if hasattr(ts, "timestamp") else float(ts)
    except Exception:
        return None


def _cand_qty(c):
    """Best-effort positive int contract quantity of a candidate fill, or None if it
    carries no usable quantity (e.g. the pure-logic tests, or a NULL nt_executions.quantity).
    None disables quantity-matching for that leg -> single-nearest fallback (the #505 path)."""
    q = c.get("quantity") if isinstance(c, dict) else None
    if q is None:
        return None
    try:
        qi = abs(int(q))
    except (TypeError, ValueError):
        return None
    return qi if qi > 0 else None


def _assemble_leg_fills(eligible, leg_size):
    """Decide which fill id(s) compose ONE missing leg (#508 multi-contract / split-fill fix).

    eligible: list of (delta_secs, fill_id, qty_or_None), already filtered to same-side,
              unconsumed, within MAX_LEG_DELTA_SECS, and sorted nearest-first.
    leg_size: abs(position.quantity) — the contract count this leg must total.

    The rule is UNAMBIGUOUS by construction — it never greedily guesses a subset (PR #510
    review: greedy nearest-first could silently pick a wrong subset when a neighbor fill is
    in-window). Cases, in order:

      1. NO eligible fill carries a usable quantity (the pure-logic / NULL-column case):
         link the single nearest fill ONLY if leg_size == 1 (one fill IS the leg); a multi-lot
         leg with no reliable quantities cannot be assembled -> DEFER.
      2. SOME but not all eligible fills carry a quantity (mixed known/NULL): ambiguous — a
         single-nearest fallback here would link ONE fill for a multi-lot leg (a partial leg
         -> wrong weighted price; PR #510 Forge CRITICAL). DEFER.
      3. EVERY eligible fill carries a quantity (the production path — nt_executions.quantity
         is populated): the eligible set is already same-side and within MAX_LEG_DELTA_SECS of
         the leg's expected time, so when their quantities sum EXACTLY to leg_size they ALL
         compose the leg unambiguously -> link all. Otherwise (sum > leg_size means an extra
         neighbor-round-trip fill is in-window; sum < leg_size means the leg is incompletely
         filled) there is no unambiguous assembly -> DEFER.

    DEFER (return []) leaves the round-trip uncomputable and never links a wrong-quantity
    subset that would skew execution_verify._weighted and corrupt the T0/T1/T2 verdict."""
    if not eligible:
        return []
    if all(q is None for (_d, _i, q) in eligible):
        # No reliable quantities. Single-nearest is safe only for a 1-contract leg.
        return [eligible[0][1]] if leg_size == 1 else []
    if any(q is None for (_d, _i, q) in eligible):
        # Mixed known/unknown quantities -> cannot reconcile safely -> DEFER (never partial-link).
        return []
    total = sum(q for (_d, _i, q) in eligible)
    if total == leg_size:
        return [cid for (_d, cid, _q) in eligible]  # all eligible compose the leg, unambiguously
    # Extra (neighbor) or incomplete leg -> no unambiguous assembly -> DEFER.
    return []


def plan_links_for_position(pos, linked_fills, candidate_fills, consumed):
    """Pure planner: given one position, its already-linked fills, and the pool of
    UNMATCHED candidate fills (same account+instrument, already time-windowed), decide
    which candidate fill id(s) to link for each MISSING leg.

    pos: dict with quantity (signed), opened_at, closed_at (datetimes).
    linked_fills: list of dicts with 'side'.
    candidate_fills: list of dicts with 'id','side','nt_time' (+ optional 'quantity').
    consumed: set of fill ids already claimed this run (mutated: claimed ids added).

    Returns a list of fill ids to link to this position. A missing leg may resolve to MORE
    than one fill when it was filled across >1 execution and they reconcile to the position's
    contract size (#508). Fail-safe: a leg is SKIPPED (no ids contributed, leaving the
    round-trip uncomputable -> DEFER) when it has zero eligible candidates, when its only
    candidates are already consumed, when the nearest candidate is farther than
    MAX_LEG_DELTA_SECS from the leg's expected time (a likely neighbor-round-trip fill), OR
    when its candidate quantities cannot reconcile EXACTLY to the leg size. A leg is never
    linked to an already-consumed fill, never force-linked to a too-distant fill, and never
    linked to a wrong-quantity subset. Candidates are consumed only when the leg is accepted."""
    try:
        qty = int(pos.get("quantity") or 0)
    except Exception:
        qty = 0
    if qty == 0:
        return []

    leg_size = abs(qty)
    open_side = "buy" if qty > 0 else "sell"
    close_side = "sell" if qty > 0 else "buy"

    present = {_norm_side(f.get("side")) for f in linked_fills}
    opened_at = pos.get("opened_at")
    closed_at = pos.get("closed_at")

    to_link = []
    # (missing leg side, the timestamp that leg should sit nearest to)
    legs = []
    if open_side not in present:
        legs.append((open_side, opened_at))
    if close_side not in present:
        legs.append((close_side, closed_at))

    for leg_side, target_ts in legs:
        target_e = _epoch(target_ts)
        if target_e is None:
            continue
        # Eligible candidates for THIS leg: same normalized side, unconsumed, and within
        # MAX_LEG_DELTA_SECS of the leg's expected timestamp. The candidacy window
        # (_candidate_fills SQL) is generous; this MAX_LEG_DELTA_SECS bound is the tight
        # ACCEPTANCE threshold that keeps a neighbor round-trip's stray fill out.
        eligible = []
        for c in candidate_fills:
            cid = c.get("id")
            if cid in consumed:
                continue
            if _norm_side(c.get("side")) != leg_side:
                continue
            # #2174: a fill the reconciler matched to a Ralph live_orders row is an ENTRY
            # fill (every live_order is a Bracket entry). It can never be this position's
            # CLOSE leg — on a same-strategy reversal the next position's entry sits
            # seconds from this one's closed_at and would otherwise be proximity-linked
            # as the exit. Since the reconciler now stamps entry links on closed positions,
            # positions whose real exit is the NULL-classified #2049 session flatten join
            # this cohort; this keeps their exit leg DEFERRED instead of mis-linked.
            if leg_side == close_side and c.get("matched_order_id") is not None:
                continue
            ce = _epoch(c.get("nt_time"))
            if ce is None:
                continue
            delta = abs(ce - target_e)
            if delta <= MAX_LEG_DELTA_SECS:
                eligible.append((delta, cid, _cand_qty(c)))
        if not eligible:
            continue
        eligible.sort(key=lambda t: t[0])  # nearest first

        chosen = _assemble_leg_fills(eligible, leg_size)
        # Consume only on acceptance — a DEFERRED leg leaves its candidates free for other
        # positions (and for the same leg on a later run with more fills present).
        for cid in chosen:
            consumed.add(cid)
            to_link.append(cid)
    return to_link


# ═══════════════════════════════════════════════════════════════════════════════
# DB
# ═══════════════════════════════════════════════════════════════════════════════

def _row_get(row, key, default=None):
    try:
        return row._mapping.get(key, default)
    except Exception:
        pass
    try:
        return row.get(key, default)
    except Exception:
        pass
    try:
        return getattr(row, key)
    except Exception:
        return default


# How long a LIVE position must have been CLOSED before the linker will touch its fills
# (#546, Forge CRITICAL-2 — concurrency settle margin). The live executor's writers act only
# near real time: the 60s reconciler (60s window) and nt_recovery (fires up to ~120s after the
# NT exec, executor.py:6611 — UPDATE ... WHERE id AND reconciled_at IS NULL, no rowcount check)
# both link matched_position_id/reconciled_at on funded accounts that ralph-live trades
# OVERNIGHT (the 22:35 UTC timer fires during the open Globex session, #643). Their guard
# columns differ from the linker's (`matched_position_id IS NULL`), so they are NOT mutually
# exclusive — a lost-update could mis-attribute a fill or silently 0-row a recovery link. A
# position closed longer ago than this margin has been fully reconciled (that is WHY it has >=1
# linked leg) and no executor path will re-touch its fills, so the linker is the sole writer and
# the existing IS NULL guard is sufficient — no concurrency window, no advisory lock needed. The
# margin is >>10x the ~120s recovery window; the cost is that a live position closed within the
# margin waits for the next nightly run (harmless for a nightly attestation). Bench (sim
# accounts, quiescent at run time) keeps its existing no-margin behavior to avoid any regression.
LIVE_SETTLE_MARGIN = "30 minutes"


def _cohort_role_clause(args) -> str:
    """SQL role/status filter for the target-position cohort. Pure (no DB) so the cohort
    selection is unit-testable for each flag combination (#546).

    Modes, in precedence order:
      * --all  -> "" (no role/status restriction; EVERY role incl. 'test', every status).
      * --live -> bench pending/verifying (UNCHANGED) PLUS role='live' seats whose position
        CLOSED more than LIVE_SETTLE_MARGIN ago. Live-seat round-trips need linkage so the PMC
        metals realized-P&L cross-check / #473-class guard can verify the funded gold/silver
        cohort it exists for (#546). Live seats are pending/grandfathered/execution_verified
        (NOT pending/verifying), so the live arm carries NO execution_status restriction. The
        closed_at settle margin keeps the linker off fills the live executor's reconciler /
        nt_recovery might still be writing on funded accounts during the open Globex session
        (Forge CRITICAL-2). 'test' seats are NOT included by --live.
      * default -> role='bench' pending/verifying (what P2 scores; bare-script behavior
        unchanged, backward-compatible)."""
    if args.all:
        return ""
    if getattr(args, "live", False):
        return ("AND ((ls.role = 'bench' AND ls.execution_status IN ('pending','verifying')) "
                f"OR (ls.role = 'live' AND lp.closed_at < NOW() - INTERVAL '{LIVE_SETTLE_MARGIN}'))")
    return "AND ls.role = 'bench' AND ls.execution_status IN ('pending','verifying')"


# Incremental-cohort filter (#868). A closed round-trip is COMPLETE (needs no linking) once its
# matched fills carry BOTH a buy-normalized and a sell-normalized side; only SINGLE-LEG positions
# (missing one side) are real work for the linker. Excluding complete positions at the SQL layer
# collapses the nightly cohort from the entire closed-position history (~4200 rows, ~99% already
# complete, re-scanned every night -> the 900s nightly-batch timeout with ZERO progress committed)
# to only the ~50 positions genuinely missing a leg. The side buckets mirror _norm_side EXACTLY
# (buy/long/b vs sell/short/s) so a genuinely single-leg position — even one carrying two
# same-side linked fills — is still selected; no linkable gap is ever skipped. This is the
# "process only what isn't done" half of the issue's incremental/resumable fix; the chunked
# commit in run() is the resumable half.
# TRIM(LOWER(...)) mirrors _norm_side's `.strip().lower()` EXACTLY, so a whitespace-padded side
# ('  Buy ') normalizes identically in SQL and Python — a match here is a strict subset of what
# _norm_side calls a leg, so the clause can NEVER exclude a position that still needs a leg linked.
_SINGLE_LEG_ONLY_CLAUSE = (
    "AND NOT ("
    "EXISTS (SELECT 1 FROM nt_executions ne WHERE ne.matched_position_id = lp.id "
    "AND TRIM(LOWER(ne.side)) IN ('buy','long','b')) "
    "AND EXISTS (SELECT 1 FROM nt_executions ne WHERE ne.matched_position_id = lp.id "
    "AND TRIM(LOWER(ne.side)) IN ('sell','short','s')))"
)


def _load_target_positions(db, args):
    """Closed positions in the cohort that have >= 1 linked fill (so account/instrument
    are derivable) AND are still missing a leg (#868 single-leg-only filter — complete
    round-trips are excluded at the SQL layer so the nightly loop never re-scans them)."""
    from sqlalchemy import text

    role_clause = _cohort_role_clause(args)
    sid_clause = "AND lp.live_strategy_id = :sid" if args.strategy_id is not None else ""
    limit_clause = " LIMIT :limit" if args.limit is not None else ""

    params = {}
    if args.strategy_id is not None:
        params["sid"] = args.strategy_id
    if args.limit is not None:
        params["limit"] = args.limit

    rows = db.execute(
        text(
            "SELECT lp.id AS pos_id, lp.quantity AS quantity, "
            "lp.opened_at AS opened_at, lp.closed_at AS closed_at "
            "FROM live_positions lp "
            "JOIN live_strategies ls ON ls.id = lp.live_strategy_id "
            "WHERE lp.closed_at IS NOT NULL "
            "AND EXISTS (SELECT 1 FROM nt_executions ne WHERE ne.matched_position_id = lp.id) "
            f"{_SINGLE_LEG_ONLY_CLAUSE} "
            f"{role_clause} {sid_clause} "
            "ORDER BY lp.opened_at" + limit_clause
        ),
        params,
    ).fetchall()
    return rows


def _linked_fills(db, pos_id):
    from sqlalchemy import text
    return db.execute(
        text(
            "SELECT id, account, instrument, side, nt_time "
            "FROM nt_executions WHERE matched_position_id = :pid"
        ),
        {"pid": pos_id},
    ).fetchall()


def _candidate_fills(db, account, instrument, win_start, win_end):
    """UNMATCHED, REAL-LEG fills for the same account+instrument inside the window.

    Provenance gate (#546, Forge CRITICAL): the candidate pool is restricted to
    `classification = 'matched_order'` — the class the live reconciler assigns to a genuine
    unlinked opposite leg (see module docstring). Funded (role='live') accounts ALSO carry
    same-account unmatched fills classified `possibly_external` / `orphan` / `mirror` /
    `pre_session_test` / `partial_fill` (matched_position_id left NULL); the side+time+quantity
    assembly is NOT a provenance gate, so without this filter an external/manual fill that
    happened to be opposite-side, same contract count, within MAX_LEG_DELTA_SECS of a leg's
    expected time would be relabeled `matched_position_backfill` and bound to the position —
    fabricating a round-trip price and a false execution_verified verdict, and feeding a
    fabricated round-trip to the PMC metals realized-P&L cross-check (defeating the exact
    #473-class phantom-P&L guard this work exists to serve). Bench sim accounts rarely carry
    external fills, which is why the bench-only default never hit this; the funded extension
    does. Tightening to matched_order is strictly safer for bench too (it never links a real
    leg that wasn't matched_order — verified against prod: every legit candidate is
    matched_order; the only excluded rows are pre_session_test / possibly_external)."""
    from sqlalchemy import text
    return db.execute(
        text(
            "SELECT id, side, price, quantity, nt_time, matched_order_id "
            "FROM nt_executions "
            "WHERE matched_position_id IS NULL "
            "AND classification = 'matched_order' "
            "AND LOWER(account) = LOWER(:account) "
            "AND instrument = :instrument "
            "AND nt_time BETWEEN :ws AND :we "
            "ORDER BY nt_time"
        ),
        {"account": account, "instrument": instrument, "ws": win_start, "we": win_end},
    ).fetchall()


def _link_fill(db, fill_id, pos_id):
    """Scoped, single-row guarded link. Returns True iff exactly one row updated."""
    from sqlalchemy import text
    res = db.execute(
        text(
            "UPDATE nt_executions "
            "SET matched_position_id = :pid, reconciled_at = NOW(), "
            "    classification = 'matched_position_backfill' "
            "WHERE id = :fid AND matched_position_id IS NULL"
        ),
        {"pid": pos_id, "fid": fill_id},
    )
    rc = getattr(res, "rowcount", None)
    if rc is None:
        # Cannot confirm a single-row write -> treat as failure (fail-safe).
        raise RuntimeError(f"link_roundtrip_fills: UPDATE on nt_execution {fill_id} returned unknown rowcount")
    if rc != 1:
        raise RuntimeError(
            f"link_roundtrip_fills: scoped UPDATE on nt_execution {fill_id} touched {rc} rows (expected 1)"
        )
    return True


# ═══════════════════════════════════════════════════════════════════════════════
# Orchestration
# ═══════════════════════════════════════════════════════════════════════════════

def run(db, args):
    """Plan + (optionally) apply links. Returns a result dict.

    The result carries `examined_ids` — the pos_id set this run actually loaded and
    processed — so `verify_linkage` audits ONLY that set (#1853). Verify re-loads the
    cohort in post-apply state; without scoping it, a position that became single-leg
    AFTER `run()` took its snapshot (e.g. the live reconciler linked its first leg
    mid-run) is flagged as a residual the run never had a chance to process — a false
    nightly-batch FAILED alarm (2026-09-08: 7 such positions -> CRITICAL alert #1853)."""
    positions = _load_target_positions(db, args)
    consumed = set()
    examined_ids = set()
    planned = 0
    applied = 0
    positions_completed = 0
    skipped_no_candidate = 0
    examined = 0
    commits = 0
    last_committed_completed = 0
    # Positions the main pass DEFERRED while still single-leg (skipped_no_candidate).
    # Re-planned once after the loop (#1853): this run's OWN later links can resolve an
    # earlier position's qty ambiguity (2026-09-09: pos 18048 deferred on 2 eligible
    # fills; a later position consumed one of them; single-pass never revisited -> verify
    # saw the now-unambiguous candidate and FAILED the batch on the run's own artifacts).
    deferred = []

    for prow in positions:
        examined += 1
        pos_id = _row_get(prow, "pos_id")
        examined_ids.add(pos_id)
        linked = _linked_fills(db, pos_id)
        if not linked:
            # Defensive: the EXISTS clause guarantees >=1, but a concurrent change could
            # remove it. No anchor fill -> cannot derive account/instrument -> skip.
            continue
        anchor = linked[0]
        account = _row_get(anchor, "account")
        instrument = _row_get(anchor, "instrument")
        opened_at = _row_get(prow, "opened_at")
        closed_at = _row_get(prow, "closed_at")
        if account is None or instrument is None or opened_at is None or closed_at is None:
            continue

        win_start = opened_at - timedelta(seconds=OPEN_TOL_SECS)
        win_end = closed_at + timedelta(seconds=CLOSE_TOL_SECS)
        candidates = _candidate_fills(db, account, instrument, win_start, win_end)

        pos = {
            "quantity": _row_get(prow, "quantity"),
            "opened_at": opened_at,
            "closed_at": closed_at,
        }
        linked_dicts = [{"side": _row_get(f, "side")} for f in linked]
        cand_dicts = [
            {"id": _row_get(c, "id"), "side": _row_get(c, "side"), "nt_time": _row_get(c, "nt_time"),
             "quantity": _row_get(c, "quantity"), "matched_order_id": _row_get(c, "matched_order_id")}
            for c in candidates
        ]
        to_link = plan_links_for_position(pos, linked_dicts, cand_dicts, consumed)

        if not to_link:
            # Already complete (both legs present) OR no eligible candidate. Distinguish:
            present = {_norm_side(_row_get(f, "side")) for f in linked}
            if len(present) < 2:
                skipped_no_candidate += 1
                deferred.append((pos_id, pos))
            continue

        planned += len(to_link)
        if args.apply:
            for fid in to_link:
                _link_fill(db, fid, pos_id)
                applied += 1
        positions_completed += 1

        # Resumable chunked commit (#868): flush every COMMIT_CHUNK_POSITIONS write-bearing
        # positions so a mid-run timeout keeps the links already applied (idempotent scoped
        # IS-NULL UPDATEs -> the next run resumes on the remainder), instead of the single
        # end-of-loop commit whose SIGTERM rolls back the entire run.
        if args.apply and (positions_completed - last_committed_completed) >= COMMIT_CHUNK_POSITIONS:
            db.commit()
            commits += 1
            last_committed_completed = positions_completed

    # ── Fixpoint re-pass (#1853) ─────────────────────────────────────────────
    # ONE extra pass over the positions the main loop DEFERRED, with FRESH
    # linked-fills + candidate queries. The main loop processes positions strictly in
    # opened_at order with a single shared `consumed` set, so a DEFERRED position can
    # have its ambiguity resolved by a LATER position's link (its competing neighbor
    # fill gets consumed). The single pass never revisits it, and verify_linkage —
    # which re-plans against the post-apply state — would then FAIL the whole batch on
    # a candidate that became unambiguous through this run's own work. Re-planning
    # once reaches the same fixpoint the verify audit asserts, inside the run itself.
    # Same planner, same consumed set, same guards (scoped IS-NULL UPDATE, consume-
    # only-on-accept) — no new write semantics, strictly the run's own deferred work.
    for pos_id, pos in deferred:
        linked = _linked_fills(db, pos_id)
        if not linked:
            continue
        present = {_norm_side(_row_get(f, "side")) for f in linked}
        if len(present) >= 2:
            continue  # completed since the main pass (by this run's own links)
        anchor = linked[0]
        account = _row_get(anchor, "account")
        instrument = _row_get(anchor, "instrument")
        opened_at = pos.get("opened_at")
        closed_at = pos.get("closed_at")
        if account is None or instrument is None or opened_at is None or closed_at is None:
            continue
        win_start = opened_at - timedelta(seconds=OPEN_TOL_SECS)
        win_end = closed_at + timedelta(seconds=CLOSE_TOL_SECS)
        candidates = _candidate_fills(db, account, instrument, win_start, win_end)
        linked_dicts = [{"side": _row_get(f, "side")} for f in linked]
        cand_dicts = [
            {"id": _row_get(c, "id"), "side": _row_get(c, "side"), "nt_time": _row_get(c, "nt_time"),
             "quantity": _row_get(c, "quantity"), "matched_order_id": _row_get(c, "matched_order_id")}
            for c in candidates
        ]
        to_link = plan_links_for_position(pos, linked_dicts, cand_dicts, consumed)
        if not to_link:
            continue
        planned += len(to_link)
        if args.apply:
            for fid in to_link:
                _link_fill(db, fid, pos_id)
                applied += 1
        positions_completed += 1

    if args.apply:
        db.commit()
        commits += 1

    return {
        "examined": examined,
        "examined_ids": examined_ids,
        "planned_links": planned,
        "applied_links": applied,
        "positions_completed": positions_completed,
        "skipped_no_candidate": skipped_no_candidate,
        "commits": commits,
    }


def verify_linkage(db, args, examined_ids=None) -> bool:
    """Post-apply audit: in the cohort, assert NO closed position retained a single-leg
    state THAT had a linkable candidate (i.e. the backfill actually closed the gaps it
    could). Returns True on success. Fail-safe: any exception -> False.

    `examined_ids` (#1853) scopes the audit to the positions `run()` actually loaded
    and processed. Verify re-loads the cohort AFTER the apply; a position that became
    single-leg mid-run (the live reconciler linked its first leg between `run()`'s
    snapshot and this re-load) is cohort-visible NOW but was never eligible for THIS
    run — flagging it is a false FAILED alarm (2026-09-08: exactly this produced 7
    phantom residuals -> CRITICAL alert #1853). Skipped positions are reported and
    left for the next run's cohort. None (legacy callers) audits the full cohort.

    A position legitimately still single-leg because no candidate fill exists is NOT a
    failure (that is the #503 'no ground truth' class, which correctly DEFERS downstream).
    """
    try:
        positions = _load_target_positions(db, args)
        consumed = set()
        residual_fixable = 0
        not_examined = 0
        for prow in positions:
            pos_id = _row_get(prow, "pos_id")
            if examined_ids is not None and pos_id not in examined_ids:
                # Became cohort-eligible only after run()'s snapshot — next run's work.
                not_examined += 1
                continue
            linked = _linked_fills(db, pos_id)
            if not linked:
                continue
            present = {_norm_side(_row_get(f, "side")) for f in linked}
            if len(present) >= 2:
                continue  # both legs linked — good
            anchor = linked[0]
            account = _row_get(anchor, "account")
            instrument = _row_get(anchor, "instrument")
            opened_at = _row_get(prow, "opened_at")
            closed_at = _row_get(prow, "closed_at")
            if not (account and instrument and opened_at and closed_at):
                continue
            win_start = opened_at - timedelta(seconds=OPEN_TOL_SECS)
            win_end = closed_at + timedelta(seconds=CLOSE_TOL_SECS)
            candidates = _candidate_fills(db, account, instrument, win_start, win_end)
            pos = {"quantity": _row_get(prow, "quantity"), "opened_at": opened_at, "closed_at": closed_at}
            linked_dicts = [{"side": _row_get(f, "side")} for f in linked]
            cand_dicts = [
                {"id": _row_get(c, "id"), "side": _row_get(c, "side"), "nt_time": _row_get(c, "nt_time"),
                 "quantity": _row_get(c, "quantity"), "matched_order_id": _row_get(c, "matched_order_id")}
                for c in candidates
            ]
            if plan_links_for_position(pos, linked_dicts, cand_dicts, consumed):
                residual_fixable += 1
        if not_examined:
            print(f"[INFO] verify_linkage: {not_examined} cohort position(s) became single-leg after this run's "
                  f"snapshot (concurrent reconciler links) — left for the next run, not audited here")
        if residual_fixable:
            print(f"[FAIL] verify_linkage: {residual_fixable} position(s) still single-leg with a linkable candidate")
            return False
        print("[OK] verify_linkage: no residual single-leg positions with a linkable candidate")
        return True
    except Exception as exc:
        print(f"[FAIL] verify_linkage: audit error: {exc}")
        return False


# ═══════════════════════════════════════════════════════════════════════════════
# CLI
# ═══════════════════════════════════════════════════════════════════════════════

def _parse_args(argv=None):
    p = argparse.ArgumentParser(description="Link unmatched opposite-leg fills to closed round-trip positions (#505).")
    p.add_argument("--apply", action="store_true", help="write links (default: dry-run, no writes)")
    p.add_argument("--all", action="store_true", help="widen cohort to every role/status (incl. 'test')")
    p.add_argument("--live", action="store_true",
                   help="ADD all role='live' seats to the bench cohort (#546 — funded metals cross-check coverage)")
    p.add_argument("--strategy-id", type=int, default=None)
    p.add_argument("--limit", type=int, default=None)
    return p.parse_args(argv)


def main(argv=None):
    args = _parse_args(argv)

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    engine_dir = os.path.join(root, "engine")
    if engine_dir not in sys.path:
        sys.path.insert(0, engine_dir)

    from src.database.connection import get_db

    print("link_roundtrip_fills: round-trip fill linker (#505, +live #546)")
    print(f"apply={args.apply} all={args.all} live={args.live} strategy_id={args.strategy_id} limit={args.limit}")

    with get_db() as db:
        result = run(db, args)
        print(
            "SUMMARY "
            f"examined={result['examined']} planned_links={result['planned_links']} "
            f"applied_links={result['applied_links']} positions_completed={result['positions_completed']} "
            f"skipped_no_candidate={result['skipped_no_candidate']} commits={result['commits']}"
        )
        if result["examined"] > 0 and result["planned_links"] == 0:
            # examined counts ONLY single-leg positions now (#868), so a non-zero examined with
            # zero planned means every incomplete position lacks a linkable candidate (the #503
            # no-ground-truth DEFER class), not "already fully linked" (those are excluded upstream).
            print("WARN: 0 links planned across a non-empty single-leg cohort (no linkable candidates — DEFER)")

        ok = True
        if args.apply:
            # Scope the audit to what THIS run examined (#1853) — the post-apply cohort
            # re-load can contain positions run() never had a chance to process.
            ok = verify_linkage(db, args, result.get("examined_ids"))

    if not ok:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
