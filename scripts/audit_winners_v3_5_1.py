#!/usr/bin/env python3
"""
Ralph V3.5.1 - Winner Audit Script
Audits existing winners against new qualification criteria and disqualifies non-compliant ones.

New Winner Criteria (V3.5.1):
- Apex pass rate >= 50% (existing)
- Net profit > 0 (existing)
- Profit Factor > 1.2 (NEW)
- Trades per tradeable day > 0.5 (NEW)

Actions:
1. Identifies winners that don't meet new criteria
2. Sets refinement_status='disqualified' for non-compliant winners
3. Logs all changes for review

Usage:
    python scripts/audit_winners_v3_5_1.py --dry-run   # Preview changes
    python scripts/audit_winners_v3_5_1.py             # Apply changes
"""

import os
import sys
from pathlib import Path
from datetime import datetime
import argparse

# Add engine to path for imports
ENGINE_DIR = Path(__file__).parent.parent / "engine"
sys.path.insert(0, str(ENGINE_DIR / "src"))

DB_HOST = os.environ.get("POSTGRES_HOST", "localhost")
DB_USER = os.environ.get("POSTGRES_USER", "ralph")
DB_PASSWORD = os.environ.get("POSTGRES_PASSWORD", "ralph")
DB_NAME = os.environ.get("POSTGRES_DB", "ralph")

# V3.5.1 Winner qualification thresholds
MIN_PROFIT_FACTOR = 1.2
MIN_TRADES_PER_DAY = 0.5


def audit_winners(dry_run: bool = True):
    """Audit existing winners against new criteria."""
    from sqlalchemy import create_engine, text

    db_url = f"postgresql://{DB_USER}:{DB_PASSWORD}@{DB_HOST}:5432/{DB_NAME}"
    engine = create_engine(db_url)

    print("=" * 70)
    print("Ralph V3.5.1 Winner Audit")
    print("=" * 70)
    print(f"Database: {DB_USER}@{DB_HOST}/{DB_NAME}")
    print(
        f"Mode: {'DRY RUN (no changes)' if dry_run else 'LIVE (will update database)'}"
    )
    print(f"\nNew Criteria:")
    print(f"  - Profit Factor > {MIN_PROFIT_FACTOR}")
    print(f"  - Trades per Day > {MIN_TRADES_PER_DAY}")
    print()

    with engine.begin() as conn:
        # First, ensure columns exist and are backfilled
        result = conn.execute(
            text("""
            SELECT column_name FROM information_schema.columns 
            WHERE table_name = 'winners' AND column_name = 'profit_factor'
        """)
        )
        if not result.fetchone():
            print("ERROR: profit_factor column not found in winners table.")
            print("Run migrate_v3_5_1_winner_criteria.sql first.")
            return False

        # Get all winners with their metrics
        result = conn.execute(
            text("""
            SELECT 
                w.id,
                w.name,
                w.strategy_type_id,
                w.instrument_id,
                w.apex_pass_rate,
                w.net_profit,
                w.profit_factor,
                w.trades_per_tradeable_day,
                w.refinement_status,
                w.created_at
            FROM winners w
            WHERE w.refinement_status != 'disqualified'
            ORDER BY w.created_at DESC
        """)
        )

        winners = result.fetchall()

        print(f"Found {len(winners)} active winners to audit\n")

        disqualified = []
        compliant = []
        missing_data = []

        for w in winners:
            win_id, name, strat, inst, apex_pr, net_profit, pf, tpd, status, created = w

            # Check for missing data
            if pf is None or tpd is None:
                missing_data.append(
                    {
                        "id": win_id,
                        "name": name,
                        "strategy": strat,
                        "instrument": inst,
                        "reason": "Missing PF or TPD data",
                    }
                )
                continue

            reasons = []

            # Check profit factor
            if pf < MIN_PROFIT_FACTOR:
                reasons.append(f"PF={pf:.2f} < {MIN_PROFIT_FACTOR}")

            # Check trades per day
            if tpd < MIN_TRADES_PER_DAY:
                reasons.append(f"TPD={tpd:.2f} < {MIN_TRADES_PER_DAY}")

            if reasons:
                disqualified.append(
                    {
                        "id": win_id,
                        "name": name,
                        "strategy": strat,
                        "instrument": inst,
                        "pf": pf,
                        "tpd": tpd,
                        "reasons": reasons,
                    }
                )
            else:
                compliant.append({"id": win_id, "name": name, "pf": pf, "tpd": tpd})

        # Report
        print("-" * 70)
        print("AUDIT RESULTS")
        print("-" * 70)

        print(f"\n{chr(0x2705)} COMPLIANT: {len(compliant)} winners meet new criteria")

        if missing_data:
            print(
                f"\n{chr(0x26A0)} MISSING DATA: {len(missing_data)} winners need backfill"
            )
            for w in missing_data[:5]:
                print(f"   - {w['name']} ({w['strategy']}/{w['instrument']})")
            if len(missing_data) > 5:
                print(f"   ... and {len(missing_data) - 5} more")

        if disqualified:
            print(
                f"\n{chr(0x274C)} DISQUALIFIED: {len(disqualified)} winners fail new criteria"
            )
            print()
            for w in disqualified:
                print(f"   {w['name']}")
                print(f"      Strategy: {w['strategy']}, Instrument: {w['instrument']}")
                print(f"      PF: {w['pf']:.2f}, TPD: {w['tpd']:.2f}")
                print(f"      Reasons: {', '.join(w['reasons'])}")
                print()

        # Apply changes if not dry run
        if not dry_run and disqualified:
            print("-" * 70)
            print("APPLYING CHANGES")
            print("-" * 70)

            ids_to_disqualify = [w["id"] for w in disqualified]

            # Update refinement_status to 'disqualified'
            conn.execute(
                text("""
                    UPDATE winners 
                    SET refinement_status = 'disqualified',
                        status = 'disqualified'
                    WHERE id = ANY(:ids)
                """),
                {"ids": ids_to_disqualify},
            )

            print(
                f"\n{chr(0x2705)} Updated {len(disqualified)} winners to 'disqualified' status"
            )

            # Log the disqualifications
            log_file = (
                Path(__file__).parent
                / f"audit_log_{datetime.now().strftime('%Y%m%d_%H%M%S')}.txt"
            )
            with open(log_file, "w") as f:
                f.write(f"Ralph V3.5.1 Winner Audit Log\n")
                f.write(f"Run at: {datetime.now().isoformat()}\n")
                f.write(
                    f"Criteria: PF > {MIN_PROFIT_FACTOR}, TPD > {MIN_TRADES_PER_DAY}\n\n"
                )
                for w in disqualified:
                    f.write(f"{w['id']}: {w['name']} - {', '.join(w['reasons'])}\n")

            print(f"   Log written to: {log_file}")

        elif dry_run and disqualified:
            print("-" * 70)
            print("DRY RUN - No changes made")
            print("Run without --dry-run to apply changes")
            print("-" * 70)

        print()
        return True


def main():
    parser = argparse.ArgumentParser(
        description="Audit winners against V3.5.1 criteria"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview changes without modifying database",
    )
    args = parser.parse_args()

    success = audit_winners(dry_run=args.dry_run)
    sys.exit(0 if success else 1)


if __name__ == "__main__":
    main()
