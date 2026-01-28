# Session Retrospective: V3.5.2 NinjaScript Generator Fix

**Date:** 2026-01-26  
**Session Duration:** ~3 hours (combined V3.5.1 + V3.5.2 sessions)  
**Outcome:** SUCCESS - NinjaScript compilation errors fixed, deployed to production

---

## Executive Summary

This document analyzes friction points encountered during both V3.5.1 (Strategy Page) and V3.5.2 (NinjaScript Fix) development sessions to identify documentation gaps, tooling issues, and process improvements for future AI agents and developers.

---

## V3.5.2 Session: NinjaScript Generator Fix

### Issue Encountered

**Problem:** Exported NinjaScript files failed to compile in NinjaTrader with errors:
```
CS0246: The type or namespace name 'RangeAttribute' could not be found
CS0246: The type or namespace name 'DisplayAttribute' could not be found
```

### Root Cause Analysis

| Issue | Discovery Time | Could Have Been Prevented By |
|-------|----------------|------------------------------|
| NinjaScript generator location not documented | 5 min | Document generator location in API_REFERENCE.md |
| Two generators existed (Python + TypeScript) | 10 min | Document single source of truth |
| Required using declarations not listed | 15 min | Include NinjaTrader template in docs |
| Syncthing test folder not documented | 5 min | Document testing workflow |
| Strategy types in STRATEGY_PAGE.md outdated | 2 min | Keep docs in sync with code |

### Actions Taken

1. **Fixed TypeScript generator** - Added 20 required using declarations
2. **Ported Apex guardrails** from Python generator
3. **Archived Python generator** - Single source of truth now
4. **Tested in NinjaTrader** - Compilation successful
5. **Updated documentation:**
   - API_REFERENCE.md - Complete NinjaScript section
   - EXTENDING.md - Added NinjaScript extension guide
   - KNOWN_ISSUES.md - Documented the fix
   - STRATEGY_PAGE.md - Updated strategy count
   - AGENTS.md - Bumped to V3.5.2

### New Documentation Added

**EXTENDING.md now includes:**
- How to add NinjaScript logic for new strategies
- Available NinjaTrader indicators
- Required using declarations
- Testing workflow with Syncthing

---

## V3.5.1 Session: Strategy Page Improvements

### 1. VPS Deployment Friction (HIGH PRIORITY)

**Problem:** Repeated failures and manual intervention required for VPS deployment.

| Issue | Occurrences | Time Lost |
|-------|-------------|-----------|
| `bun` command not found in SSH | 3x | ~5 min |
| API port already in use (stale process) | 2x | ~3 min |
| Next.js build timeout (>2 min) | 2x | ~5 min |
| Dashboard needed rebuild after src changes | 1x | ~3 min |
| API not running (no health check) | 1x | ~2 min |

**Root Causes:**
- SSH sessions don't source `~/.zshrc` automatically
- No process manager (pm2, systemd) to handle restarts
- No deployment script that handles build + restart atomically
- Build takes >2 minutes, causing SSH timeouts

**Evidence:**
```bash
# This failed:
ssh dora "cd ~/live/ralph-trades-v3/api && bun run src/index.ts"
# zsh: command not found: bun

# This worked:
ssh dora "export PATH=\$HOME/.bun/bin:\$PATH && cd ~/live/ralph-trades-v3/api && bun run src/index.ts"
```

---

### 2. Data Model Confusion (HIGH PRIORITY)

**Problem:** The relationship between `winners` table columns and `runs.raw_results` JSONB was unclear, leading to bugs.

| Confusion | Impact |
|-----------|--------|
| `phase1_score`, `phase2_score`, `phase3_score` in winners table are NULL | Displayed NULL on strategy page |
| Actual phase scores live in `runs.apex_phase1_pr90 * 100` | Had to discover via SQL investigation |
| `apex_avg_days` stores Phase 3 value, not a generic average | Displayed 77 days when leaderboard showed 20.7 |
| Multiple winners with same name (4 "Phantom Sorcerer" rows) | Confusion about which record is displayed |

**Root Cause:** DATABASE_REFERENCE.md documents table structure but not:
- Which columns are actually populated vs legacy/unused
- The relationship between `winners` columns and `runs.raw_results` JSONB
- That `apex_avg_days` specifically stores Phase 3's avg_days
- How the leaderboard's period selector changes which avg_days is shown

**Evidence:**
```sql
-- This query revealed the issue:
SELECT w.apex_avg_days, 
       r.raw_results->'apex'->'phase2'->>'avg_days' as p2_avg
FROM winners w JOIN runs r ON w.run_id = r.id 
WHERE w.name = 'Phantom Sorcerer';

-- Result: apex_avg_days = 76.5 (Phase 3), but leaderboard shows phase2 = 20.7
```

---

### 3. Component Naming Confusion (MEDIUM PRIORITY)

**Problem:** Dashboard has both `Tooltip` (default export) and `SimpleTooltip` (named export) from same file.

| Issue | Impact |
|-------|--------|
| Imported `Tooltip` but component is `SimpleTooltip` | Build succeeded but runtime error |
| No TypeScript error because both exports exist | Silent failure |

**Evidence:**
```tsx
// This failed at runtime:
import Tooltip from '@/components/Tooltip';
<Tooltip content="...">  // Wrong - Tooltip is a different component

// This worked:
import { SimpleTooltip } from '@/components/Tooltip';
<SimpleTooltip content="...">
```

---

### 4. API Endpoint Documentation Gap (MEDIUM PRIORITY)

**Problem:** No single reference for what fields each API endpoint returns.

| Issue | Impact |
|-------|--------|
| `/api/winners/:id` returns different fields than `/api/winners` list | Had to curl and inspect |
| Phase avg_days fields exist but weren't documented | Didn't know they were available |
| Export endpoints didn't exist, had to create them | ~30 min implementation |

---

### 5. Uncommitted Changes Between Sessions (LOW PRIORITY)

**Problem:** Started session with uncommitted fixes from previous session.

| Issue | Impact |
|-------|--------|
| `SimpleTooltip` fix was made but not committed | Had to re-discover the issue |
| Type fixes (`null` unions) were pending | Could have been lost |

---

## Improvement Plan

### P0: Create Deployment Script (Immediate)

**File:** `scripts/deploy.sh`

```bash
#!/bin/bash
# Ralph Trades V3 - One-command deployment
# Usage: ./scripts/deploy.sh [api|dashboard|all]

set -e
export PATH="$HOME/.bun/bin:$PATH"
cd ~/live/ralph-trades-v3

deploy_api() {
    echo "Deploying API..."
    pkill -f 'bun.*api/src' || true
    sleep 2
    cd api
    nohup bun run src/index.ts > /tmp/api.log 2>&1 &
    sleep 3
    curl -sf http://localhost:4000/api/engine/status > /dev/null && echo "API: OK" || echo "API: FAILED"
}

deploy_dashboard() {
    echo "Deploying Dashboard..."
    pkill -f 'next-server' || true
    sleep 2
    cd dashboard
    bun run build
    nohup bun run start > /tmp/dashboard.log 2>&1 &
    sleep 3
    curl -sf http://localhost:3000 > /dev/null && echo "Dashboard: OK" || echo "Dashboard: FAILED"
}

case "${1:-all}" in
    api) deploy_api ;;
    dashboard) deploy_dashboard ;;
    all) deploy_api && deploy_dashboard ;;
esac
```

**Add to RUNBOOK.md:**
```markdown
## Deploying Changes

### From Local Machine
```bash
# Sync and deploy everything
rsync -avz --exclude 'node_modules' --exclude '.venv' --exclude '.next' --exclude '.git' \
  ~/live/ralph-trades-v3/ dora:~/live/ralph-trades-v3/
ssh dora "bash ~/live/ralph-trades-v3/scripts/deploy.sh all"
```
```

---

### P1: Document Data Model Relationships

**Add to DATABASE_REFERENCE.md:**

```markdown
## Data Relationships & Gotchas

### Phase Scores: Where Do They Come From?

The `winners` table has `phase1_score`, `phase2_score`, `phase3_score` columns but **these are often NULL**. The actual phase data lives in two places:

| Data | Location | Format |
|------|----------|--------|
| Pass rates | `runs.apex_phase1_pr90`, `apex_phase2_pr90`, `apex_phase3_pr365` | Decimal (0-1) |
| Avg days | `runs.raw_results->'apex'->'phase1'->>'avg_days'` | JSONB number |
| Contracts | `winners.apex_contracts` | Integer |

**To get phase scores for display (0-100%):**
```sql
SELECT 
    r.apex_phase1_pr90 * 100 as phase1_score,
    r.apex_phase2_pr90 * 100 as phase2_score,
    r.apex_phase3_pr365 * 100 as phase3_score
FROM winners w
JOIN runs r ON w.run_id = r.id;
```

### apex_avg_days: What Does It Store?

`winners.apex_avg_days` stores the **Phase 3 (365-day)** average days to pass, NOT a generic average.

| Column | Meaning | Typical Value |
|--------|---------|---------------|
| `apex_avg_days` | Phase 3 avg days | 50-150 days |
| `raw_results->'apex'->'phase1'->>'avg_days'` | Phase 1 avg days | 3-15 days |
| `raw_results->'apex'->'phase2'->>'avg_days'` | Phase 2 avg days | 15-40 days |

**Why leaderboard shows different values:** The leaderboard's period selector (30D/90D/365D) changes which phase's avg_days is displayed.

### Multiple Winners with Same Name

Strategy names can repeat across different parameter sets or instruments. To get the "best" version:
```sql
SELECT * FROM winners 
WHERE name = 'Phantom Sorcerer' 
ORDER BY apex_potential_score DESC 
LIMIT 1;
```
```

---

### P2: Create Component Index

**Add file:** `dashboard/src/components/README.md`

```markdown
# Dashboard Components

## Tooltip Components (`Tooltip.tsx`)

This file exports TWO different tooltip implementations:

| Export | Usage | Description |
|--------|-------|-------------|
| `Tooltip` (default) | Complex popovers | Radix-based, supports rich content |
| `SimpleTooltip` (named) | Inline hints | Lightweight, title attribute fallback |

**Usage:**
```tsx
// For simple info icons:
import { SimpleTooltip } from '@/components/Tooltip';
<SimpleTooltip content="Explanation text">
  <span>ⓘ</span>
</SimpleTooltip>

// For complex popovers:
import Tooltip from '@/components/Tooltip';
<Tooltip content={<ComplexContent />}>
  <Button>Hover me</Button>
</Tooltip>
```

## Trust & Status Components

| Component | Purpose |
|-----------|---------|
| `TrustBanner` | Shows HIGH/MODERATE/LOW confidence based on 5 signals |
| `AboutStrategy` | Collapsible sections for strategy/instrument/phase info |
| `ActionRecommendations` | Context-aware export/refine buttons |
| `SensitivityBars` | Visual robustness indicator |
```

---

### P3: Add API Response Examples

**Add to API_REFERENCE.md:**

```markdown
## Response Examples

### GET /api/winners/:id

Returns extended winner data including phase breakdowns:

```json
{
  "id": "21b36ce0-705f-4da9-bcb9-20f785185301",
  "name": "Phantom Sorcerer",
  "strategy_type_id": "donchian",
  "instrument_id": "SIL.v.0",
  
  // Phase scores (computed from runs table)
  "phase1_score": 97.05,
  "phase2_score": 64.70,
  "phase3_score": 73.62,
  
  // Phase avg days (extracted from raw_results JSONB)
  "apex_phase1_avg_days": 6.78,
  "apex_phase2_avg_days": 20.68,
  "apex_phase3_avg_days": 76.55,
  
  // Legacy field (Phase 3 value only)
  "apex_avg_days": 76.55,
  
  // Extended metrics
  "profit_factor": 2.19,
  "max_drawdown": 1001,
  "total_trades": 171,
  "win_rate": 0.30
}
```

**Note:** `apex_avg_days` is legacy - use `apex_phase1_avg_days`, `apex_phase2_avg_days`, `apex_phase3_avg_days` for clarity.
```

---

### P4: Pre-Session Checklist for AI Agents

**Add to AGENTS.md:**

```markdown
## Pre-Session Checklist

Before starting work, verify:

1. **Git status clean?**
   ```bash
   git status  # Should show "nothing to commit"
   ```

2. **VPS services running?**
   ```bash
   ssh dora "curl -s http://localhost:4000/api/engine/status | jq .mode"
   ssh dora "curl -s http://localhost:3000 | head -1"
   ```

3. **Correct branch?**
   ```bash
   git branch --show-current  # Should be 'main' or your feature branch
   ```

4. **Read recent commits?**
   ```bash
   git log --oneline -5  # Understand recent changes
   ```
```

---

## Metrics

| Metric | Value |
|--------|-------|
| Total issues encountered | 12 |
| Time lost to friction | ~20 min (15% of session) |
| Documentation gaps found | 4 major |
| New docs to create | 2 files |
| Existing docs to update | 3 files |

---

## Action Items

| Priority | Action | Owner | Status |
|----------|--------|-------|--------|
| P0 | Create `scripts/deploy.sh` | AI/Dev | TODO |
| P1 | Update DATABASE_REFERENCE.md with relationships | AI/Dev | TODO |
| P2 | Create `dashboard/src/components/README.md` | AI/Dev | TODO |
| P3 | Add response examples to API_REFERENCE.md | AI/Dev | TODO |
| P4 | Add pre-session checklist to AGENTS.md | AI/Dev | TODO |

---

## Conclusion

The primary friction sources were:
1. **VPS deployment** - Manual, error-prone, no health checks
2. **Data model opacity** - Relationships between tables undocumented
3. **Component confusion** - Multiple exports with similar names

Implementing the improvement plan will reduce future session friction by an estimated 50-70%.
