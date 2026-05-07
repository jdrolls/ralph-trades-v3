#!/usr/bin/env python3
"""V4.1.33 backfill — news_safe / news_pct_pnl / news_n_trades_in_lockout.

One-shot backfill that walks every existing `winner_firm_scores` row where
`firm='bulenox'`, re-runs the firm-specific scoring path so news exposure
is computed against the current Bulenox lockout calendar, and UPDATEs the
three news-exposure columns on the row in place.

Idempotent: safe to re-run. Per-row UPDATE is keyed on
(winner_id, firm, account_size); rows that don't exist for 'bulenox' are
skipped (we only touch rows the scoring system already created).

Usage:
    python scripts/backfill_v4-1-33_news_safe.py [--dry-run]
                                                 [--limit N]
                                                 [--winner-id UUID]

Exit codes:
    0  — backfill completed for every targeted row
    1  — fetch / setup error (DB unreachable, no rows found, bad CLI args)
    2  — at least one per-winner scoring/update error (others still completed)

CLI flag conventions mirror scripts/firm_score_worker.py.
"""
from __future__ import annotations

import argparse
import os
import sys
import time
import traceback
from pathlib import Path

# Match firm_score_worker.py — engine/ on the import path so `src.*` resolves.
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "engine"))

from sqlalchemy import text  # noqa: E402

from src.database.connection import get_db  # noqa: E402
from src.core.firm_configs import score_winner_for_firm  # noqa: E402


FIRM = "bulenox"
PROGRESS_EVERY = 10


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Backfill news_safe / news_pct_pnl / news_n_trades_in_lockout "
            "for every existing winner_firm_scores row with firm='bulenox'."
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Compute exposure but skip the UPDATE (still prints results).",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=0,
        help="Cap total rows processed (0 = no cap).",
    )
    parser.add_argument(
        "--winner-id",
        type=str,
        default=None,
        help="Backfill only this winner UUID (still iterates every Bulenox account_size for it).",
    )
    return parser.parse_args()


def _fetch_targets(db, winner_id_filter: str | None) -> list[tuple[str, int]]:
    """Return [(winner_id, account_size)] rows to backfill, in stable order.

    DISTINCT to defend against any duplicate rows; ORDER BY account_size,
    winner_id so re-runs always touch rows in the same order.
    """
    if winner_id_filter:
        sql = text(
            """
            SELECT DISTINCT wfs.winner_id::text AS winner_id,
                            wfs.account_size
            FROM winner_firm_scores wfs
            WHERE wfs.firm = :firm
              AND wfs.winner_id::text = :wid
            ORDER BY wfs.account_size ASC, winner_id ASC
            """
        )
        rows = db.execute(sql, {"firm": FIRM, "wid": winner_id_filter}).fetchall()
    else:
        sql = text(
            """
            SELECT DISTINCT wfs.winner_id::text AS winner_id,
                            wfs.account_size
            FROM winner_firm_scores wfs
            WHERE wfs.firm = :firm
            ORDER BY wfs.account_size ASC, winner_id ASC
            """
        )
        rows = db.execute(sql, {"firm": FIRM}).fetchall()

    return [(r[0], int(r[1])) for r in rows]


def _update_row(
    db,
    winner_id: str,
    account_size: int,
    news_safe: bool | None,
    news_pct_pnl: float | None,
    news_n: int | None,
) -> None:
    """UPDATE the news-exposure columns on the existing row.

    No-op (zero rows affected) if the row was deleted between fetch and
    update — that's fine; we only ever touch rows that exist.
    """
    db.execute(
        text(
            """
            UPDATE winner_firm_scores
               SET news_safe = :s,
                   news_pct_pnl = :p,
                   news_n_trades_in_lockout = :n
             WHERE winner_id::text = :w
               AND firm = :firm
               AND account_size = :as
            """
        ),
        {
            "s": news_safe,
            "p": news_pct_pnl,
            "n": news_n,
            "w": winner_id,
            "firm": FIRM,
            "as": account_size,
        },
    )


def main() -> int:
    args = _parse_args()
    if args.limit < 0:
        print(f"ERROR: --limit must be >= 0, got {args.limit}", file=sys.stderr)
        return 1

    print("V4.1.33 news_safe backfill")
    print(f"  Firm: {FIRM}")
    print(f"  Mode: {'dry-run' if args.dry_run else 'persist'}")
    if args.winner_id:
        print(f"  Single winner: {args.winner_id}")
    if args.limit:
        print(f"  Limit: {args.limit}")
    print()

    started_at = time.monotonic()

    try:
        db_ctx = get_db()
    except Exception as e:
        print(f"ERROR: could not open DB session: {e}", file=sys.stderr)
        return 1

    with db_ctx as db:
        try:
            targets = _fetch_targets(db, args.winner_id)
        except Exception as e:
            print(f"ERROR: target fetch failed: {e}", file=sys.stderr)
            return 1

        if not targets:
            print("No winner_firm_scores rows found for firm='bulenox'.")
            print("Nothing to do.")
            return 1 if args.winner_id is not None else 0

        if args.limit:
            targets = targets[: args.limit]

        total = len(targets)
        print(f"Targets: {total} (winner, account_size) row(s)")
        print()

        scored = 0
        news_safe_true = 0
        news_safe_false = 0
        errors = 0

        for idx, (winner_id, account_size) in enumerate(targets, start=1):
            wid_short = winner_id[:8]
            try:
                result = score_winner_for_firm(
                    winner_id, FIRM, account_size, db,
                )
            except Exception as e:
                errors += 1
                print(
                    f"[{idx}/{total}] {wid_short} {account_size}: "
                    f"score ERROR — {e}"
                )
                # Surface stack only at the first error to keep logs scannable.
                if errors == 1:
                    traceback.print_exc()
                continue

            if result.get("error"):
                errors += 1
                print(
                    f"[{idx}/{total}] {wid_short} {account_size}: "
                    f"score returned error={result['error']}"
                )
                continue

            news_safe = result.get("news_safe")
            news_pct_pnl = result.get("news_pct_pnl")
            news_n = result.get("news_n_trades_in_lockout")

            # The scorer for firm='bulenox' should always populate these
            # (compute_news_exposure has empty-trades + empty-window code
            # paths that return numeric values, never None). If we somehow
            # see all three None here, treat as a per-row error rather than
            # silently writing NULLs.
            if news_safe is None and news_pct_pnl is None and news_n is None:
                errors += 1
                print(
                    f"[{idx}/{total}] {wid_short} {account_size}: "
                    f"scorer returned no news fields — skipping update"
                )
                continue

            if bool(news_safe):
                news_safe_true += 1
            else:
                news_safe_false += 1
            scored += 1

            if not args.dry_run:
                try:
                    _update_row(
                        db,
                        winner_id=winner_id,
                        account_size=account_size,
                        news_safe=(
                            bool(news_safe) if news_safe is not None else None
                        ),
                        news_pct_pnl=(
                            float(news_pct_pnl) if news_pct_pnl is not None else None
                        ),
                        news_n=(int(news_n) if news_n is not None else None),
                    )
                    db.commit()
                except Exception as e:
                    errors += 1
                    # Roll back this row's transaction so the next iteration
                    # starts on a clean session.
                    try:
                        db.rollback()
                    except Exception:
                        pass
                    print(
                        f"[{idx}/{total}] {wid_short} {account_size}: "
                        f"UPDATE failed — {e}"
                    )
                    continue

            if idx % PROGRESS_EVERY == 0 or idx == total:
                pct = (
                    float(news_pct_pnl) * 100.0 if news_pct_pnl is not None else 0.0
                )
                print(
                    f"[{idx}/{total}] {wid_short} {account_size}: "
                    f"news_safe={news_safe} pct_pnl={pct:.2f}% "
                    f"n_in_lockout={news_n}"
                )

        elapsed = time.monotonic() - started_at
        print()
        print(
            "backfill_complete "
            f"total={total} scored={scored} "
            f"news_safe_true={news_safe_true} "
            f"news_safe_false={news_safe_false} "
            f"errors={errors} "
            f"duration_s={elapsed:.1f}"
        )
        if args.dry_run:
            print("(dry-run — no UPDATEs persisted)")

        if errors:
            return 2
        return 0


if __name__ == "__main__":
    sys.exit(main())
