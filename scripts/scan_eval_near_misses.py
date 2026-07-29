#!/usr/bin/env python3
"""Historical eval near-miss scan — issue #342, parent #336 Phase 4.

One-shot scan over `nt_account_snapshots` for the last 30 days. Surfaces
any prop-farm account currently still in `status='eval'` whose `cash_value`
exceeded `account_size + profit_target_amount` at any point during the
window — the system may have missed eval passes beyond the 2026-05-20
Bulenox one that originated parent issue #336 (the eval-pass we lost when
the balance crossed the target on a closed-P&L basis and then took another
trade that drove it back below before the system noticed).

For each finding the report includes:
  - account_id, account_name, firm
  - account_size, profit_target_amount, target_balance
  - peak_balance, overshoot, peak_observed_at (timestamps in MT)
  - open_position_at_peak: which live_positions rows straddled the peak
    (`opened_at <= peak < closed_at`, or `opened_at <= peak` and still open)
  - consecutive above-target snapshots (count + duration) — the
    "how long was it above target" answer

Output:
  - Markdown report saved to `MEMORY/REPORTS/eval-near-misses/YYYY-MM-DD.md`
    (date in MT per principal preferences)
  - Telegram digest with one-line summary per finding
  - stdout summary

Telegram silent-failure guard (per parent memory
`feedback_curl_silent_telegram_failure.md`): captures `%{http_code}`
equivalent (`requests.Response.status_code`) and branches loudly on
non-200. Emits STARTING and OK/FAILED:<code> audit lines so silence is
diagnostic.

Postgres TZ-cast trap (per `feedback_postgres_tz_cast_date_trap.md`):
the source SQL uses `NOW() - INTERVAL '30 days'` against
`observed_at TIMESTAMPTZ` — that's timezone-correct (Postgres compares
TIMESTAMPTZ properly regardless of session TZ). For report-naming and
display we use `AT TIME ZONE 'America/Denver'` to land MT business days
rather than UTC days from the dora host's perspective.

Schema notes (probed 2026-05-21 against dora):
  - The issue body's SQL references `nt_accounts` for the join, but that
    table does not exist in this schema. `nt_account_snapshots` has
    `account_name` directly, so we join on `account_name` like the
    Phase-2 eval_threshold_monitor does.
  - `nt_account_snapshots.cash_value` is the closed-P&L balance per
    gotcha #82 / PR #209.
  - `live_positions.opened_at` / `closed_at` are `TIMESTAMP WITHOUT
    TIME ZONE` (treat as UTC).
  - `prop_farm_accounts → sim_account_id → live_strategies → live_positions`
    is the path from a PFA to its in-flight position rows.

Usage:
    python3 scripts/scan_eval_near_misses.py
    python3 scripts/scan_eval_near_misses.py --dry-run
    python3 scripts/scan_eval_near_misses.py --days 14
    python3 scripts/scan_eval_near_misses.py --no-telegram
    python3 scripts/scan_eval_near_misses.py --report-dir /tmp/foo

Acceptance criteria:
  - [x] Script exists at scripts/scan_eval_near_misses.py
  - [x] Runs once on dora and produces a report
  - [x] Report Telegrammed to operator with one-line summary per finding
  - [x] Any finding triggers an operator decision pointer (Phase 3 CLI #341)
  - [x] Telegram failure paths emit FAILED:<code> not silent OK

Refs: #342, #336 (parent), gotcha #82, gotcha #83,
feedback_curl_silent_telegram_failure.md,
feedback_postgres_tz_cast_date_trap.md.
"""
from __future__ import annotations

import argparse
import datetime as dt
import logging
import os
import re
import sys
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any, Optional

# Make `from src...` imports work whether the script is invoked from the
# repo root (`python3 scripts/scan_eval_near_misses.py`) or as a module
# (`python -m scripts.scan_eval_near_misses`).
_REPO_ROOT = Path(__file__).resolve().parent.parent
_ENGINE_SRC = _REPO_ROOT / "engine"
if str(_ENGINE_SRC) not in sys.path:
    sys.path.insert(0, str(_ENGINE_SRC))

from notify import notify  # noqa: E402
from sqlalchemy import text  # noqa: E402

from src.database.connection import get_db  # noqa: E402

log = logging.getLogger(__name__)

# Telegram config from environment.
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
TELEGRAM_HTTP_TIMEOUT = 10

DEFAULT_REPORT_DIR = _REPO_ROOT / "MEMORY" / "REPORTS" / "eval-near-misses"


# Source SQL adapted from issue #342 body. Differences from the issue's
# verbatim SQL — both are schema-driven:
#   1. `nt_accounts` table does not exist in this schema; join on
#      `account_name` directly against `nt_account_snapshots`.
#   2. Issue used MAX(s.balance); the canonical balance column is
#      `cash_value` per gotcha #82.
# These adaptations are documented in the module docstring above.
PEAK_BALANCE_QUERY = text(
    """
    WITH peak_balance AS (
      SELECT
        pfa.id                                  AS account_id,
        pfa.account_name,
        pfa.firm,
        pfa.account_size,
        pfa.profit_target_amount,
        pfa.sim_account_id,
        MAX(s.cash_value)                       AS peak_balance,
        MAX(s.cash_value)
          - (pfa.account_size + pfa.profit_target_amount)
                                                AS overshoot
      FROM prop_farm_accounts pfa
      JOIN nt_account_snapshots s
        ON s.account_name = pfa.account_name
      WHERE pfa.status = 'eval'
        AND pfa.profit_target_amount IS NOT NULL
        AND s.observed_at >= NOW() - (:days || ' days')::INTERVAL
      GROUP BY pfa.id, pfa.account_name, pfa.firm,
               pfa.account_size, pfa.profit_target_amount,
               pfa.sim_account_id
    )
    SELECT * FROM peak_balance
    WHERE peak_balance >= account_size + profit_target_amount
    ORDER BY overshoot DESC;
    """
)

# Latest timestamp at which the peak was observed for one account.
# `cash_value` is the same precision the GROUP-BY MAX returned, so an
# exact equality match is safe.
PEAK_OBSERVED_AT_QUERY = text(
    """
    SELECT s.observed_at, s.cash_value
      FROM nt_account_snapshots s
     WHERE s.account_name = :account_name
       AND s.cash_value = :peak_balance
       AND s.observed_at >= NOW() - (:days || ' days')::INTERVAL
     ORDER BY s.observed_at DESC
     LIMIT 1;
    """
)

# Was there an open position at peak? An "open at peak" position is one
# where `opened_at <= peak_observed_at` AND (`closed_at IS NULL`
# OR `closed_at > peak_observed_at`).
#
# `live_positions.opened_at` / `closed_at` are TIMESTAMP WITHOUT TIME
# ZONE — we strip the peak's TZ before binding to avoid PG's mixed-TZ
# comparison surprises.
OPEN_POSITION_AT_PEAK_QUERY = text(
    """
    SELECT lp.id, lp.live_strategy_id, lp.contract_symbol, lp.quantity,
           lp.opened_at, lp.closed_at, lp.realized_pnl
      FROM live_positions lp
      JOIN live_strategies ls ON ls.id = lp.live_strategy_id
     WHERE ls.sim_account_id = :sim_account_id
       AND lp.opened_at <= :peak_naive
       AND (lp.closed_at IS NULL OR lp.closed_at > :peak_naive)
     ORDER BY lp.opened_at DESC;
    """
)

# All snapshots in the scan window for one account — used to compute the
# consecutive-above-target run-length (longest contiguous run, total
# count, total duration).
SNAPSHOTS_FOR_ACCOUNT_QUERY = text(
    """
    SELECT s.cash_value, s.observed_at
      FROM nt_account_snapshots s
     WHERE s.account_name = :account_name
       AND s.observed_at >= NOW() - (:days || ' days')::INTERVAL
     ORDER BY s.observed_at ASC;
    """
)


# --- dataclasses -----------------------------------------------------------


@dataclass
class OpenPositionAtPeak:
    position_id: int
    strategy_id: int
    contract_symbol: str
    quantity: int
    opened_at: dt.datetime
    closed_at: Optional[dt.datetime]
    realized_pnl: Optional[Decimal]


@dataclass
class AboveTargetRun:
    count: int                 # total snapshots above target in the window
    longest_streak: int        # longest consecutive above-target run
    total_duration_s: int      # total seconds spent above target
    longest_streak_duration_s: int  # seconds in the longest streak


@dataclass
class NearMiss:
    account_id: int
    account_name: str
    firm: str
    account_size: Decimal
    profit_target_amount: Decimal
    target_balance: Decimal
    peak_balance: Decimal
    overshoot: Decimal
    peak_observed_at_utc: Optional[dt.datetime]
    peak_observed_at_mt: Optional[dt.datetime]
    sim_account_id: Optional[int]
    open_positions_at_peak: list[OpenPositionAtPeak] = field(default_factory=list)
    above_target_run: Optional[AboveTargetRun] = None


# --- helpers ---------------------------------------------------------------


def to_decimal(value: Any) -> Decimal:
    if value is None:
        return Decimal("0")
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Scan last N days of nt_account_snapshots for missed eval "
            "passes — accounts currently in status='eval' whose cash_value "
            "crossed account_size + profit_target_amount at any point."
        )
    )
    parser.add_argument(
        "--days",
        type=int,
        default=30,
        help="Look-back window in days (default: 30).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print would-be report path and Telegram body without writing or sending.",
    )
    parser.add_argument(
        "--no-telegram",
        action="store_true",
        help="Skip Telegram POST (report still written to disk).",
    )
    parser.add_argument(
        "--report-dir",
        type=str,
        default=str(DEFAULT_REPORT_DIR),
        help=f"Report output directory (default: {DEFAULT_REPORT_DIR}).",
    )
    return parser.parse_args()


def send_telegram(message: str, no_telegram: bool) -> tuple[bool, str]:
    """POST to Telegram with HTTP-code branching.

    Returns (ok, audit_line). The audit line is one of:
      - "STARTING: message length=<N>"  (always emitted on entry)
      - "OK"                              (200)
      - "SKIPPED:<reason>"
      - "FAILED:<code>"                   (non-200 or exception)

    Never returns True on a non-200 response. Per
    feedback_curl_silent_telegram_failure.md: silence is diagnostic, not
    success.
    """
    audit_starting = f"STARTING: message length={len(message)}"
    log.info("telegram_send: %s", audit_starting)

    if no_telegram:
        return True, "SKIPPED:--no-telegram"
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        log.warning(
            "telegram_send: SKIPPED — TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID env vars missing"
        )
        return False, "SKIPPED:env_missing"

    alert_type = (
        "eval_near_miss_scan_failure"
        if "FAILED" in message
        else "eval_near_miss_scan_digest"
    )
    severity = "CRITICAL" if alert_type == "eval_near_miss_scan_failure" else "DIGEST"
    date_match = re.search(r"\d{4}-\d{2}-\d{2}", message)
    subject_id = date_match.group(0) if date_match else "-"
    try:
        delivered = notify(
            alert_type,
            subject_id,
            severity,
            message,
            source="scripts/scan_eval_near_misses.py",
            parse_mode="HTML",
            timeout=TELEGRAM_HTTP_TIMEOUT,
        )
        if not delivered:
            log.error("telegram_send: FAILED:delivery")
            return False, "FAILED:delivery"
        log.info("telegram_send: OK")
        return True, "OK"
    except Exception as exc:
        log.error("telegram_send: FAILED:exception type=%s msg=%s", type(exc).__name__, exc)
        return False, f"FAILED:exception:{type(exc).__name__}"


def naive_utc(value: dt.datetime) -> dt.datetime:
    """Convert any datetime to naive-UTC for comparison against
    `live_positions.opened_at` / `closed_at` (TIMESTAMP WITHOUT TIME ZONE).

    Postgres treats TIMESTAMP WITHOUT TIME ZONE values as already-UTC in
    this codebase (gotcha #82 producer writes them as `datetime.utcnow()`),
    so stripping `tzinfo` from a tz-aware UTC datetime is correct.
    """
    if value.tzinfo is None:
        return value
    return value.astimezone(dt.timezone.utc).replace(tzinfo=None)


def to_mt(value: dt.datetime) -> dt.datetime:
    """Convert a UTC (or naive-UTC) datetime to America/Denver (MT)."""
    try:
        from zoneinfo import ZoneInfo
    except ImportError:  # pragma: no cover — python3.9+
        return value
    if value.tzinfo is None:
        value = value.replace(tzinfo=dt.timezone.utc)
    return value.astimezone(ZoneInfo("America/Denver"))


def format_money(value: Decimal) -> str:
    return f"${value:,.2f}"


def fmt_dt_mt(value: Optional[dt.datetime]) -> str:
    if value is None:
        return "n/a"
    mt = to_mt(value)
    return mt.strftime("%Y-%m-%d %H:%M:%S MT")


def fmt_duration(seconds: int) -> str:
    if seconds < 60:
        return f"{seconds}s"
    minutes, sec = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}m {sec}s"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours}h {minutes}m"
    days, hours = divmod(hours, 24)
    return f"{days}d {hours}h {minutes}m"


# --- scan logic ------------------------------------------------------------


def compute_above_target_run(
    snapshots: list[dict[str, Any]],
    target_balance: Decimal,
) -> AboveTargetRun:
    """Walk snapshots ASC by observed_at; tally:
      - count of snapshots >= target
      - longest consecutive streak (snapshot-count)
      - total duration above target (seconds between snapshots in any run)
      - longest streak's duration (seconds)

    Duration is computed by summing the gap between consecutive
    above-target snapshots; the final gap closes against the next snapshot
    (which is below target) or the end of the window if the run is still
    above target at scan time. We don't extend past the last snapshot —
    we only count time we have evidence for.
    """
    count = 0
    longest_streak = 0
    longest_streak_duration_s = 0
    total_duration_s = 0

    current_streak = 0
    current_streak_start_idx: Optional[int] = None

    for i, snap in enumerate(snapshots):
        bal = to_decimal(snap["cash_value"])
        if bal >= target_balance:
            count += 1
            if current_streak == 0:
                current_streak_start_idx = i
            current_streak += 1
        else:
            if current_streak > 0 and current_streak_start_idx is not None:
                streak_start = snapshots[current_streak_start_idx]["observed_at"]
                # Duration = from first above-target snapshot up to (but
                # not including) this below-target snapshot.
                duration_s = int(
                    (snap["observed_at"] - streak_start).total_seconds()
                )
                total_duration_s += duration_s
                if current_streak > longest_streak:
                    longest_streak = current_streak
                    longest_streak_duration_s = duration_s
            current_streak = 0
            current_streak_start_idx = None

    # Run still open at end of window — close it against the last
    # observed_at (its own end).
    if current_streak > 0 and current_streak_start_idx is not None:
        streak_start = snapshots[current_streak_start_idx]["observed_at"]
        last_observed = snapshots[-1]["observed_at"]
        duration_s = int((last_observed - streak_start).total_seconds())
        total_duration_s += duration_s
        if current_streak > longest_streak:
            longest_streak = current_streak
            longest_streak_duration_s = duration_s

    return AboveTargetRun(
        count=count,
        longest_streak=longest_streak,
        total_duration_s=total_duration_s,
        longest_streak_duration_s=longest_streak_duration_s,
    )


def fetch_near_misses(session, days: int) -> list[NearMiss]:
    rows = session.execute(PEAK_BALANCE_QUERY, {"days": str(days)}).fetchall()
    findings: list[NearMiss] = []
    for row in rows:
        rd = dict(row._mapping)
        account_id = int(rd["account_id"])
        account_name = rd["account_name"]
        peak_balance = to_decimal(rd["peak_balance"])
        account_size = to_decimal(rd["account_size"])
        profit_target_amount = to_decimal(rd["profit_target_amount"])
        target_balance = account_size + profit_target_amount
        overshoot = to_decimal(rd["overshoot"])
        sim_account_id = rd.get("sim_account_id")

        # Peak observed-at (most recent observed_at matching the peak value).
        peak_obs_row = session.execute(
            PEAK_OBSERVED_AT_QUERY,
            {
                "account_name": account_name,
                "peak_balance": peak_balance,
                "days": str(days),
            },
        ).fetchone()
        peak_observed_at_utc: Optional[dt.datetime] = (
            dict(peak_obs_row._mapping)["observed_at"] if peak_obs_row else None
        )
        peak_observed_at_mt = (
            to_mt(peak_observed_at_utc) if peak_observed_at_utc else None
        )

        # Open position at peak (if any).
        open_positions: list[OpenPositionAtPeak] = []
        if peak_observed_at_utc and sim_account_id:
            peak_naive = naive_utc(peak_observed_at_utc)
            pos_rows = session.execute(
                OPEN_POSITION_AT_PEAK_QUERY,
                {
                    "sim_account_id": int(sim_account_id),
                    "peak_naive": peak_naive,
                },
            ).fetchall()
            for pos in pos_rows:
                pd = dict(pos._mapping)
                open_positions.append(
                    OpenPositionAtPeak(
                        position_id=int(pd["id"]),
                        strategy_id=int(pd["live_strategy_id"]),
                        contract_symbol=pd["contract_symbol"],
                        quantity=int(pd["quantity"]),
                        opened_at=pd["opened_at"],
                        closed_at=pd["closed_at"],
                        realized_pnl=pd["realized_pnl"],
                    )
                )

        # Above-target run-length stats.
        snap_rows = session.execute(
            SNAPSHOTS_FOR_ACCOUNT_QUERY,
            {"account_name": account_name, "days": str(days)},
        ).fetchall()
        snapshots = [dict(r._mapping) for r in snap_rows]
        above_run = compute_above_target_run(snapshots, target_balance)

        findings.append(
            NearMiss(
                account_id=account_id,
                account_name=account_name,
                firm=rd["firm"],
                account_size=account_size,
                profit_target_amount=profit_target_amount,
                target_balance=target_balance,
                peak_balance=peak_balance,
                overshoot=overshoot,
                peak_observed_at_utc=peak_observed_at_utc,
                peak_observed_at_mt=peak_observed_at_mt,
                sim_account_id=int(sim_account_id) if sim_account_id else None,
                open_positions_at_peak=open_positions,
                above_target_run=above_run,
            )
        )
    return findings


# --- report rendering ------------------------------------------------------


def render_markdown_report(
    findings: list[NearMiss],
    days: int,
    now_mt: dt.datetime,
) -> str:
    header = [
        f"# Eval Near-Miss Scan — {now_mt.strftime('%Y-%m-%d')}",
        "",
        f"- Scan window: last **{days} days** "
        f"(generated {now_mt.strftime('%Y-%m-%d %H:%M:%S MT')})",
        f"- Source: `nt_account_snapshots.cash_value` (gotcha #82, PR #209)",
        f"- Query: `peak_balance >= account_size + profit_target_amount` "
        f"for `prop_farm_accounts WHERE status='eval'`",
        f"- Refs: issue #342 (this scan), #336 (parent — 2026-05-20 "
        f"Bulenox missed eval pass), #341 (Phase 3 manual-claim CLI)",
        "",
    ]

    if not findings:
        header.extend(
            [
                "## Result: no near-misses detected",
                "",
                "Every `status='eval'` account with a non-NULL "
                "`profit_target_amount` stayed at or below "
                "`account_size + profit_target_amount` over the scan window. "
                "No missed eval passes to recover.",
                "",
                "## Operator action",
                "",
                "None required.",
                "",
            ]
        )
        return "\n".join(header)

    header.extend(
        [
            f"## Result: **{len(findings)} near-miss(es)** detected",
            "",
            "Each row below is an account currently still in "
            "`status='eval'` whose `cash_value` exceeded "
            "`account_size + profit_target_amount` at some point in the "
            "scan window. The system may have failed to capture the eval "
            "pass at the moment of crossing.",
            "",
            "## Findings",
            "",
            "| # | Account | Firm | Target | Peak | Overshoot | Peak (MT) | Open Pos. at Peak | Above-Target Snaps |",
            "|---|---------|------|--------|------|-----------|-----------|-------------------|--------------------|",
        ]
    )

    for i, f in enumerate(findings, start=1):
        open_pos_summary = (
            f"{len(f.open_positions_at_peak)} ("
            + ", ".join(
                f"{p.contract_symbol}×{p.quantity}"
                for p in f.open_positions_at_peak
            )
            + ")"
        ) if f.open_positions_at_peak else "0 (flat)"
        run = f.above_target_run
        above_snaps = (
            f"{run.count} (longest={run.longest_streak}, "
            f"dur={fmt_duration(run.longest_streak_duration_s)})"
            if run
            else "n/a"
        )
        header.append(
            f"| {i} | `{f.account_name}` | {f.firm} | "
            f"{format_money(f.target_balance)} | "
            f"{format_money(f.peak_balance)} | "
            f"**{format_money(f.overshoot)}** | "
            f"{fmt_dt_mt(f.peak_observed_at_utc)} | "
            f"{open_pos_summary} | {above_snaps} |"
        )

    header.append("")
    header.append("## Per-finding detail")
    header.append("")

    for i, f in enumerate(findings, start=1):
        header.extend(
            [
                f"### {i}. `{f.account_name}` ({f.firm}) — overshoot {format_money(f.overshoot)}",
                "",
                f"- Account ID: `{f.account_id}` | Sim account ID: "
                f"`{f.sim_account_id if f.sim_account_id is not None else 'n/a'}`",
                f"- Account size: {format_money(f.account_size)}",
                f"- Profit target: {format_money(f.profit_target_amount)}",
                f"- Target balance: {format_money(f.target_balance)}",
                f"- Peak balance: **{format_money(f.peak_balance)}** "
                f"(overshoot {format_money(f.overshoot)})",
                f"- Peak observed at: {fmt_dt_mt(f.peak_observed_at_utc)}",
            ]
        )

        run = f.above_target_run
        if run is not None:
            header.extend(
                [
                    f"- Above-target snapshots in window: **{run.count}** "
                    f"(longest streak: {run.longest_streak} consecutive snapshots, "
                    f"~{fmt_duration(run.longest_streak_duration_s)}; "
                    f"cumulative time above target: ~{fmt_duration(run.total_duration_s)})",
                ]
            )

        if f.open_positions_at_peak:
            header.append("")
            header.append(
                f"**Open positions at peak ({len(f.open_positions_at_peak)}):**"
            )
            header.append("")
            header.append(
                "| Position ID | Strategy | Symbol | Qty | Opened (MT) | Closed (MT) | Realized P&L |"
            )
            header.append(
                "|-------------|----------|--------|-----|-------------|-------------|--------------|"
            )
            for p in f.open_positions_at_peak:
                closed_str = fmt_dt_mt(p.closed_at) if p.closed_at else "(still open)"
                pnl_str = (
                    format_money(p.realized_pnl)
                    if p.realized_pnl is not None
                    else "n/a"
                )
                header.append(
                    f"| {p.position_id} | {p.strategy_id} | {p.contract_symbol} | "
                    f"{p.quantity} | {fmt_dt_mt(p.opened_at)} | {closed_str} | {pnl_str} |"
                )
        else:
            header.append("- Open positions at peak: none (broker was flat at peak)")

        header.append("")

    header.extend(
        [
            "## Operator action",
            "",
            "For each finding above, decide one of:",
            "",
            "1. **Claim the eval pass retroactively** — run the Phase 3 "
            "manual-claim CLI (issue #341) on the account; firm dashboard "
            "screenshot of the peak balance is the evidence.",
            "2. **Confirm we already noticed** — note in this report which "
            "accounts were already handled via another path (manual flatten, "
            "firm-side payout, prior eval-pass workflow).",
            "3. **Defer** — if the account is still active and may peak "
            "again, do nothing and let the live monitor (`eval_threshold_monitor`) "
            "catch the next crossing.",
            "",
            "## Notes",
            "",
            "- The flatness check at peak uses `live_positions` against the PFA's "
            "`sim_account_id`. Broker-side fills (CrossTrade follower) are not "
            "queried here — that requires the broker API at scan time, which "
            "this read-only audit deliberately avoids.",
            "- `consecutive above-target snapshots` is measured against the "
            "60-second `nt_account_snapshots` cadence; a streak of 1 means the "
            "balance was above target for at most ~120 seconds (one snapshot "
            "window + slack).",
            "- Postgres TZ note: `observed_at` is `TIMESTAMPTZ`, so the "
            "`NOW() - INTERVAL '30 days'` comparison is timezone-correct "
            "regardless of session TZ. Display times in this report are "
            "converted to America/Denver.",
            "",
        ]
    )

    return "\n".join(header)


def render_telegram_digest(
    findings: list[NearMiss],
    days: int,
    now_mt: dt.datetime,
    report_path: Path,
) -> str:
    """Plain-text (HTML-safe via parse_mode=HTML, but kept minimal)."""
    if not findings:
        return (
            f"🔍 Eval near-miss scan — {now_mt.strftime('%Y-%m-%d')}\n"
            f"Window: last {days}d\n"
            f"Result: <b>0 near-misses</b> — every eval account stayed "
            f"at-or-below target.\n"
            f"Report: {report_path}"
        )

    lines = [
        f"🚨 Eval near-miss scan — {now_mt.strftime('%Y-%m-%d')}",
        f"Window: last {days}d",
        f"Result: <b>{len(findings)} near-miss(es)</b> detected",
        "",
    ]
    for i, f in enumerate(findings, start=1):
        lines.append(
            f"{i}. <b>{f.account_name}</b> ({f.firm}): peak "
            f"{format_money(f.peak_balance)} vs target "
            f"{format_money(f.target_balance)} "
            f"(overshoot <b>{format_money(f.overshoot)}</b>) at "
            f"{fmt_dt_mt(f.peak_observed_at_utc)}"
        )

    lines.extend(
        [
            "",
            "Decide per finding: claim via Phase 3 CLI (#341), confirm "
            "already-handled, or defer.",
            f"Report: {report_path}",
        ]
    )
    return "\n".join(lines)


# --- main ------------------------------------------------------------------


def run(args: argparse.Namespace) -> int:
    now_utc = dt.datetime.now(dt.timezone.utc)
    now_mt = to_mt(now_utc)

    log.info(
        "scan_eval_near_misses_starting: days=%d dry_run=%s no_telegram=%s "
        "report_dir=%s now_mt=%s",
        args.days,
        args.dry_run,
        args.no_telegram,
        args.report_dir,
        now_mt.isoformat(timespec="seconds"),
    )

    try:
        with get_db() as session:
            findings = fetch_near_misses(session, args.days)
    except Exception as exc:
        log.exception("scan_failed: %s", exc)
        ok, audit = send_telegram(
            f"⚠️ scan_eval_near_misses FAILED at DB read: {exc}",
            args.no_telegram,
        )
        log.info("telegram_audit: %s", audit)
        return 1

    report_text = render_markdown_report(findings, args.days, now_mt)
    report_dir = Path(args.report_dir)
    report_path = report_dir / f"{now_mt.strftime('%Y-%m-%d')}.md"

    if args.dry_run:
        log.info("dry_run: would write report to %s", report_path)
        print(report_text)
        digest = render_telegram_digest(findings, args.days, now_mt, report_path)
        log.info("dry_run: would Telegram digest (length=%d):", len(digest))
        print("--- TELEGRAM DIGEST ---")
        print(digest)
        return 0

    try:
        report_dir.mkdir(parents=True, exist_ok=True)
        report_path.write_text(report_text, encoding="utf-8")
        log.info("report_written: %s (%d bytes)", report_path, len(report_text))
    except OSError as exc:
        log.exception("report_write_failed: %s", exc)
        ok, audit = send_telegram(
            f"⚠️ scan_eval_near_misses report write FAILED: {exc}",
            args.no_telegram,
        )
        log.info("telegram_audit: %s", audit)
        return 1

    digest = render_telegram_digest(findings, args.days, now_mt, report_path)
    ok, audit = send_telegram(digest, args.no_telegram)
    log.info("telegram_audit: %s", audit)
    if not ok and audit.startswith("FAILED"):
        # Loud non-zero exit so cron silence is diagnostic.
        log.error(
            "scan_complete_but_telegram_failed: report=%s findings=%d telegram=%s",
            report_path,
            len(findings),
            audit,
        )
        return 2

    log.info(
        "scan_eval_near_misses_complete: findings=%d report=%s telegram=%s",
        len(findings),
        report_path,
        audit,
    )
    return 0


def main() -> int:
    args = parse_args()
    return run(args)


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
    )
    sys.exit(main())
