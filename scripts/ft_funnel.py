#!/usr/bin/env python3
"""
FT-pipeline daily funnel surface (issue #489, PRD §9.6).

The daily inspectable surface: at a glance, what's `verified`, what's `pending` (and the
concrete blocker — trades/regimes remaining), and what `failed` (and the T0 reason), RANKED
BY ACTION-NEEDED rather than a flat status dump. Verified-and-idle + grandfathered rows are
demoted to the bottom of the view.

Reads (no writes — pure read surface):
  * live_strategies.execution_status (+ t0/t1/t2 counts, matched_trades, regime_buckets_covered,
    fail_reason, execution_verified_at)  — the per-SEAT execution gate (written by execution_verify.py).
  * winners.edge_status                  — the per-WINNER edge gate (written by edge_validate.py).

Outputs (one run = the morning surface):
  * stdout: per-row detail (ranked) + a `SUMMARY verified=.. pending=.. failed=.. ..` line.
  * a delimited `===FT_FUNNEL_MSG_*===` block: the morning Telegram message the cron wrapper
    (ft-funnel-wrapper.sh) forwards verbatim (HTML, already escaped here).
  * `--json`: the full funnel as JSON (the data source for a future dashboard view).

Fail-safe: the pure classification/ranking helpers never raise; the DB read in main() exits 1
on any error so the cron wrapper surfaces it (silence-is-diagnostic). An empty cohort prints a
benign "no FT seats" surface and exits 0.
"""

import sys, os, argparse, json, html

# Verdict thresholds — MIRROR execution_verify.py (DEFAULT_MIN_MATCHED / DEFAULT_MIN_REGIMES).
# Used only to derive the human "N more trades / K more regimes" hint; the authoritative
# blocker for sessions/coverage is the persisted live_strategies.fail_reason the scorer wrote.
DEFAULT_MIN_MATCHED = 20
DEFAULT_MIN_REGIMES = 2   # keep in sync with execution_verify.DEFAULT_MIN_REGIMES (restored 1->2, #835)

# Status -> funnel bucket.
_VERIFIED = "verified"
_PENDING = "pending"
_FAILED = "failed"
_GRANDFATHERED = "grandfathered"
_OTHER = "other"

# Action-needed ordering (lower sorts first). Failed needs operator intervention; pending is
# watched (sub-sorted closest-to-verify first); verified-and-idle + grandfathered are demoted.
_BUCKET_RANK = {_FAILED: 0, _PENDING: 1, _VERIFIED: 2, _GRANDFATHERED: 3, _OTHER: 4}


# ═══════════════════════════════════════════════════════════════════════════════
# Pure helpers (no DB — fully unit-tested, never raise)
# ═══════════════════════════════════════════════════════════════════════════════

def _g(row, key, default=None):
    """Defensive get across dict / SQLAlchemy Row / attribute access."""
    try:
        return row._mapping.get(key, default)
    except Exception:
        pass
    try:
        v = row.get(key, default)
        return v
    except Exception:
        pass
    try:
        return getattr(row, key)
    except Exception:
        return default


def _int(v, default=0):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def classify_seat(status):
    """Map live_strategies.execution_status -> funnel bucket."""
    s = (str(status).strip().lower() if status is not None else "")
    if s == "execution_verified":
        return _VERIFIED
    if s in ("pending", "verifying"):
        return _PENDING
    if s in ("exec_failed", "quarantined"):
        return _FAILED
    if s == "grandfathered":
        return _GRANDFATHERED
    return _OTHER


def pending_remaining(row, min_matched=DEFAULT_MIN_MATCHED, min_regimes=DEFAULT_MIN_REGIMES):
    """(matched_remaining, regimes_remaining) for a pending seat — the concrete blocker counts."""
    matched = _int(_g(row, "matched_trades"))
    regimes = _int(_g(row, "regime_buckets_covered"))
    return max(0, min_matched - matched), max(0, min_regimes - regimes)


def pending_blocker(row, min_matched=DEFAULT_MIN_MATCHED, min_regimes=DEFAULT_MIN_REGIMES):
    """Human blocker string for a pending seat (AC: trades/regimes remaining). When the column
    counts are already satisfied but the seat is still pending (e.g. sessions/coverage), fall
    back to the scorer's persisted fail_reason (the authoritative reason the columns don't carry)."""
    m_rem, r_rem = pending_remaining(row, min_matched, min_regimes)
    parts = []
    if m_rem > 0:
        parts.append(f"need {m_rem} more matched trade" + ("s" if m_rem != 1 else ""))
    if r_rem > 0:
        parts.append(f"need {r_rem} more regime bucket" + ("s" if r_rem != 1 else ""))
    if parts:
        return "; ".join(parts)
    fr = (_g(row, "fail_reason") or "")
    fr = str(fr).strip()
    return fr or "awaiting first verify pass"


def failed_reason(row):
    """T0 reason for a failed (exec_failed/quarantined) seat."""
    fr = (_g(row, "fail_reason") or "")
    fr = str(fr).strip()
    return fr or "(no reason recorded — see execution_verify log)"


def bench_context(row):
    """Optional active forward_test_bench context for a failed bench seat."""
    bench_id = _g(row, "bench_row_id")
    if bench_id is None:
        return None
    return {
        "bench_row_id": bench_id,
        "firm": _g(row, "firm"),
        "forward_score_eval": _g(row, "forward_score_eval"),
        "sim_trade_count": _int(_g(row, "sim_trade_count")),
    }


def format_bench_context(ctx):
    if not ctx:
        return ""
    parts = [f"bench#{ctx.get('bench_row_id')}"]
    firm = ctx.get("firm")
    if firm:
        parts.append(str(firm))
    score = ctx.get("forward_score_eval")
    if score is not None:
        parts.append(f"eval={score}")
    parts.append(f"sim_trades={_int(ctx.get('sim_trade_count'))}")
    return " · ".join(parts)


def _label(row):
    seat = _g(row, "seat_id")
    inst = _g(row, "instrument") or _g(row, "instrument_id") or "?"
    return f"seat#{seat} {inst}"


def enrich_row(row, min_matched=DEFAULT_MIN_MATCHED, min_regimes=DEFAULT_MIN_REGIMES):
    """Build the funnel record for one seat row (pure; never raises)."""
    bucket = classify_seat(_g(row, "execution_status"))
    rec = {
        "seat_id": _g(row, "seat_id"),
        "instrument": _g(row, "instrument") or _g(row, "instrument_id"),
        "role": _g(row, "role"),
        "execution_status": _g(row, "execution_status"),
        "edge_status": _g(row, "edge_status"),
        "bucket": bucket,
        "matched_trades": _int(_g(row, "matched_trades")),
        "regime_buckets_covered": _int(_g(row, "regime_buckets_covered")),
        "t0": _int(_g(row, "t0_count")),
        "t1": _int(_g(row, "t1_count")),
        "t2": _int(_g(row, "t2_count")),
        "verified_at": str(_g(row, "execution_verified_at")) if _g(row, "execution_verified_at") else None,
        "label": _label(row),
        # #724 (AC-9): the diversity-cap / payout-unsafe reason blocking this seat's promotion
        # to live (only populated for a promotable bench seat; None otherwise).
        "promotion_block": (str(_g(row, "promotion_block")).strip() or None)
        if _g(row, "promotion_block") is not None else None,
    }
    if bucket == _PENDING:
        m_rem, r_rem = pending_remaining(row, min_matched, min_regimes)
        rec["matched_remaining"] = m_rem
        rec["regimes_remaining"] = r_rem
        rec["blocker"] = pending_blocker(row, min_matched, min_regimes)
    elif bucket == _FAILED:
        rec["reason"] = failed_reason(row)
        ctx = bench_context(row)
        if ctx:
            rec.update(ctx)
            rec["bench_context"] = ctx
    return rec


def _sort_key(rec):
    """Action-needed sort key. Pending sub-sorts by closest-to-verify (fewest remaining first).
    A verified bench seat that is promotion-BLOCKED (#724) is actionable — a deployable strategy
    held back by a diversity cap / payout-unsafe exclude — so it ranks just below FAILED, above
    the plain verified-idle rows."""
    if rec["bucket"] == _VERIFIED and rec.get("promotion_block"):
        return (0.5, _int(rec.get("seat_id")), 0, 0)
    brank = _BUCKET_RANK.get(rec["bucket"], 9)
    if rec["bucket"] == _PENDING:
        return (brank, rec.get("matched_remaining", 0), rec.get("regimes_remaining", 0), _int(rec.get("seat_id")))
    return (brank, _int(rec.get("seat_id")), 0, 0)


def build_funnel(rows, min_matched=DEFAULT_MIN_MATCHED, min_regimes=DEFAULT_MIN_REGIMES):
    """Build the ranked funnel from raw seat rows. Pure; never raises."""
    enriched = [enrich_row(r, min_matched, min_regimes) for r in (rows or [])]
    enriched.sort(key=_sort_key)
    counts = {_VERIFIED: 0, _PENDING: 0, _FAILED: 0, _GRANDFATHERED: 0, _OTHER: 0}
    for rec in enriched:
        counts[rec["bucket"]] = counts.get(rec["bucket"], 0) + 1
    counts["total"] = len(enriched)
    return {"counts": counts, "rows": enriched}


# ═══════════════════════════════════════════════════════════════════════════════
# Rendering
# ═══════════════════════════════════════════════════════════════════════════════

def summary_line(funnel):
    c = funnel["counts"]
    return (f"SUMMARY verified={c[_VERIFIED]} pending={c[_PENDING]} failed={c[_FAILED]} "
            f"grandfathered={c[_GRANDFATHERED]} other={c[_OTHER]} total={c['total']}")


def render_stdout(funnel):
    lines = []
    for rec in funnel["rows"]:
        if rec["bucket"] == _PENDING:
            detail = rec.get("blocker", "")
        elif rec["bucket"] == _FAILED:
            detail = "T0: " + rec.get("reason", "")
            ctx = format_bench_context(rec.get("bench_context"))
            if ctx:
                detail += " · " + ctx
        elif rec["bucket"] == _VERIFIED and rec.get("promotion_block"):
            detail = "READY · promotion BLOCKED: " + rec["promotion_block"]
        elif rec["bucket"] == _VERIFIED:
            detail = "verified-idle" + (" (edge_validated)" if rec.get("edge_status") == "edge_validated" else f" (edge={rec.get('edge_status')})")
        else:
            detail = rec["bucket"]
        lines.append(f"  [{rec['bucket']:<13}] {rec['label']:<22} {detail}")
    return "\n".join(lines)


def render_telegram(funnel, max_pending=6):
    """The morning Telegram message (HTML; dynamic text escaped here so the wrapper forwards
    it verbatim). Failed rows are shown in full (they need attention); pending shows the
    closest-to-verify few; verified-idle + grandfathered are summarized as counts (demoted)."""
    c = funnel["counts"]
    esc = html.escape
    out = [f"🔭 <b>FT Funnel</b> — verified {c[_VERIFIED]} · pending {c[_PENDING]} · "
           f"failed {c[_FAILED]} · grandfathered {c[_GRANDFATHERED]}"]

    failed = [r for r in funnel["rows"] if r["bucket"] == _FAILED]
    if failed:
        out.append("🔴 <b>FAILED</b> (needs attention):")
        for r in failed:
            ctx = format_bench_context(r.get("bench_context"))
            suffix = f" — {esc(ctx)}" if ctx else ""
            out.append(f" • {esc(r['label'])} — T0: {esc(r.get('reason', ''))}{suffix}")

    # #724 (AC-9): verified bench seats held back from live by a diversity cap / payout-unsafe
    # exclude — deployable strategies the operator should see (the book is concentrated/starved).
    blocked = [r for r in funnel["rows"] if r["bucket"] == _VERIFIED and r.get("promotion_block")]
    if blocked:
        out.append("⛔ <b>PROMOTION-BLOCKED</b> (verified, held off live):")
        for r in blocked:
            out.append(f" • {esc(r['label'])} — {esc(r['promotion_block'])}")

    pending = [r for r in funnel["rows"] if r["bucket"] == _PENDING]
    if pending:
        out.append("🟡 <b>PENDING</b> (closest to verify):")
        for r in pending[:max_pending]:
            out.append(f" • {esc(r['label'])} — {esc(r.get('blocker', ''))}")
        if len(pending) > max_pending:
            out.append(f" • …and {len(pending) - max_pending} more pending")

    idle = c[_VERIFIED] + c[_GRANDFATHERED]
    if idle:
        out.append(f"✅ verified-idle {c[_VERIFIED]} · grandfathered {c[_GRANDFATHERED]} (demoted/exempt)")
    if c["total"] == 0:
        out.append("(no FT-pipeline seats in cohort)")
    return "\n".join(out)


_MSG_START = "===FT_FUNNEL_MSG_START==="
_MSG_END = "===FT_FUNNEL_MSG_END==="


# ═══════════════════════════════════════════════════════════════════════════════
# DB
# ═══════════════════════════════════════════════════════════════════════════════

def _has_promotion_cap_fn(db):
    """True iff promotion_cap_block_reason() (#724) is installed on this DB. Feature-detected
    so the funnel still renders on a pre-migration DB instead of erroring out."""
    from sqlalchemy import text
    try:
        return bool(db.execute(
            text("SELECT EXISTS(SELECT 1 FROM pg_proc WHERE proname='promotion_cap_block_reason')")
        ).scalar())
    except Exception:
        return False


def load_seats(db):
    """The FT-pipeline cohort: enabled bench seats (the verification funnel) plus enabled
    grandfathered/live seats (shown demoted/exempt for context). winners + instruments are
    LEFT-joined so a seat with a missing winner still renders (label falls back to ids).

    #724 (AC-9): for a PROMOTABLE bench seat (execution_verified + edge_validated), surface the
    promotion blocker — the diversity-cap / payout-unsafe reason promote_live_strategy() would
    apply — so the operator sees WHY a verified seat isn't being promoted to live. Computed via
    the SAME single source of cap truth (promotion_cap_block_reason); NULL when nothing blocks.
    Feature-detected so a pre-migration DB degrades to the plain surface (no annotation)."""
    from sqlalchemy import text
    if _has_promotion_cap_fn(db):
        promotion_block_col = (
            "CASE WHEN ls.role='bench' AND ls.execution_status='execution_verified' "
            "AND w.edge_status='edge_validated' THEN promotion_cap_block_reason(ls.id) END "
            "AS promotion_block "
        )
    else:
        promotion_block_col = "NULL::text AS promotion_block "
    return db.execute(
        text(
            "SELECT ls.id AS seat_id, ls.role AS role, ls.execution_status AS execution_status, "
            "ls.is_enabled AS is_enabled, ls.t0_count AS t0_count, ls.t1_count AS t1_count, "
            "ls.t2_count AS t2_count, ls.matched_trades AS matched_trades, "
            "ls.regime_buckets_covered AS regime_buckets_covered, ls.fail_reason AS fail_reason, "
            "ls.execution_verified_at AS execution_verified_at, ls.winner_id AS winner_id, "
            "w.edge_status AS edge_status, w.strategy_type_id AS strategy_type_id, "
            "COALESCE(i.symbol, w.instrument_id) AS instrument, "
            "ftb.id AS bench_row_id, ftb.firm AS firm, "
            "ftb.forward_score_eval AS forward_score_eval, ftb.sim_trade_count AS sim_trade_count, "
            + promotion_block_col +
            "FROM live_strategies ls "
            "LEFT JOIN winners w ON ls.winner_id = w.id "
            "LEFT JOIN instruments i ON w.instrument_id = i.id "
            "LEFT JOIN forward_test_bench ftb "
            "  ON ftb.winner_id = ls.winner_id "
            " AND ftb.sim_account_id = ls.sim_account_id "
            " AND ftb.status = 'testing' "
            "WHERE ls.role IN ('bench', 'live') AND ls.is_enabled = true "
            "ORDER BY ls.id"
        )
    ).fetchall()


# ═══════════════════════════════════════════════════════════════════════════════
# CLI
# ═══════════════════════════════════════════════════════════════════════════════

def _parse_args(argv=None):
    p = argparse.ArgumentParser(description="FT-pipeline daily funnel surface (#489).")
    p.add_argument("--json", action="store_true", help="emit the funnel as JSON (dashboard data source)")
    p.add_argument("--min-matched", type=int, default=DEFAULT_MIN_MATCHED,
                   help="matched-trade gate (mirror execution_verify --min-matched) for the blocker hint")
    p.add_argument("--min-regimes", type=int, default=DEFAULT_MIN_REGIMES,
                   help="regime-bucket gate (mirror execution_verify --min-regimes) for the blocker hint")
    return p.parse_args(argv)


def main(argv=None):
    args = _parse_args(argv)

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    engine_dir = os.path.join(root, "engine")
    if engine_dir not in sys.path:
        sys.path.insert(0, engine_dir)

    try:
        from src.database.connection import get_db
        with get_db() as db:
            rows = load_seats(db)
    except Exception as exc:
        # Read-only surface: a DB/load error is loud (exit 1) so the cron wrapper FAILEDs —
        # never a silent empty funnel that reads as "all clear".
        print(f"ERROR: ft_funnel could not load seats: {exc}", file=sys.stderr)
        return 1

    funnel = build_funnel(rows, args.min_matched, args.min_regimes)

    if args.json:
        print(json.dumps(funnel, default=str, indent=2))
        return 0

    detail = render_stdout(funnel)
    if detail:
        print(detail)
    print(_MSG_START)
    print(render_telegram(funnel))
    print(_MSG_END)
    print(summary_line(funnel))
    return 0


if __name__ == "__main__":
    sys.exit(main())
