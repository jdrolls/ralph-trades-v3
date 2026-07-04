#!/usr/bin/env python3
"""
V3.14.2: Backfill winners with new viability rule
New rule: P1 >= 70% OR P2 >= 30% OR P3 >= 30%
"""

import os
import sys
import json
from datetime import datetime
from uuid import uuid4

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "engine"))

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

DATABASE_URL = os.environ.get(
    "DATABASE_URL", "postgresql://ralph:ralph@localhost:5432/ralph"
)

engine = create_engine(DATABASE_URL)
Session = sessionmaker(bind=engine)


def backfill_winners():
    """Find runs that qualify under new rule but aren't in winners table."""
    
    with Session() as db:
        query = text("""
            SELECT 
                r.id as run_id,
                r.strategy_type_id,
                r.instrument_id,
                r.parameters,
                r.net_profit,
                r.sharpe_ratio,
                r.profit_factor,
                r.apex_phase1_pr90,
                r.apex_phase2_pr90,
                r.apex_phase3_pr365,
                r.apex_potential_score,
                r.contract_size,
                r.base_timeframe,
                CASE 
                    WHEN r.apex_phase1_pr90 >= 0.70 AND r.apex_phase2_pr90 >= 0.30 AND r.apex_phase3_pr365 >= 0.30 THEN 'All'
                    WHEN r.apex_phase1_pr90 >= 0.70 AND r.apex_phase2_pr90 >= 0.30 THEN 'P1+P2'
                    WHEN r.apex_phase1_pr90 >= 0.70 AND r.apex_phase3_pr365 >= 0.30 THEN 'P1+P3'
                    WHEN r.apex_phase2_pr90 >= 0.30 AND r.apex_phase3_pr365 >= 0.30 THEN 'P2+P3'
                    WHEN r.apex_phase1_pr90 >= 0.70 THEN 'P1-only'
                    WHEN r.apex_phase2_pr90 >= 0.30 THEN 'P2-only'
                    WHEN r.apex_phase3_pr365 >= 0.30 THEN 'P3-only'
                END as category
            FROM runs r
            LEFT JOIN winners w ON w.run_id = r.id
            WHERE r.passed_filter = true
                AND (r.apex_phase1_pr90 >= 0.70 OR r.apex_phase2_pr90 >= 0.30 OR r.apex_phase3_pr365 >= 0.30)
                AND w.id IS NULL
            ORDER BY r.apex_potential_score DESC
        """)
        
        results = db.execute(query).fetchall()
        print(f"Found {len(results)} runs qualifying under new rule without winner entry")
        
        by_category = {}
        for row in results:
            cat = row.category
            if cat not in by_category:
                by_category[cat] = []
            by_category[cat].append(row)
        
        print("\nBy category:")
        for cat, rows in sorted(by_category.items(), key=lambda x: -len(x[1])):
            print(f"  {cat}: {len(rows)}")
        
        inserted = 0
        for row in results:
            p1 = row.apex_phase1_pr90 or 0
            p2 = row.apex_phase2_pr90 or 0
            p3 = row.apex_phase3_pr365 or 0
            
            if p3 >= p2 and p3 >= p1:
                best_phase = 3
                best_pr = p3
            elif p2 >= p1:
                best_phase = 2
                best_pr = p2
            else:
                best_phase = 1
                best_pr = p1
            
            params_json = json.dumps(row.parameters) if isinstance(row.parameters, dict) else row.parameters
            
            insert_query = text("""
                INSERT INTO winners (
                    id, run_id, strategy_type_id, instrument_id, parameters,
                    net_profit, sharpe_ratio, profit_factor,
                    apex_phase, apex_pass_rate, apex_potential_score, 
                    contract_size, base_timeframe, created_at, discovery_data_end
                ) VALUES (
                    :id, :run_id, :strategy_type_id, :instrument_id, CAST(:parameters AS jsonb),
                    :net_profit, :sharpe_ratio, :profit_factor,
                    :apex_phase, :apex_pass_rate, :apex_potential_score,
                    -- #876: seed discovery_data_end = created_at (reuse the same bind)
                    -- so this out-of-band insert can edge-validate; a NULL boundary
                    -- would leave it stuck in the 'discovered' backlog (issue #869).
                    :contract_size, :base_timeframe, :created_at, :created_at
                )
            """)
            
            db.execute(insert_query, {
                "id": str(uuid4()),
                "run_id": str(row.run_id),
                "strategy_type_id": row.strategy_type_id,
                "instrument_id": row.instrument_id,
                "parameters": params_json,
                "net_profit": row.net_profit,
                "sharpe_ratio": row.sharpe_ratio,
                "profit_factor": row.profit_factor,
                "apex_phase": best_phase,
                "apex_pass_rate": best_pr,
                "apex_potential_score": row.apex_potential_score,
                "contract_size": row.contract_size or 1.0,
                "base_timeframe": row.base_timeframe or "1m",
                "created_at": datetime.now(),
            })
            inserted += 1
        
        db.commit()
        print(f"\nInserted {inserted} new winners")
        
        count_query = text("SELECT COUNT(*) FROM winners")
        total = db.execute(count_query).scalar()
        print(f"Total winners now: {total}")


if __name__ == "__main__":
    backfill_winners()
