# Documentation Audit - Ralph Trades V3.5

**Generated:** 2026-01-25
**Branch:** feature/3.5-delta-docs
**Task:** D1 - Document Audit

---

## Executive Summary

| Category | Count | Action |
|----------|-------|--------|
| KEEP | 8 | Maintain in current location |
| DUPLICATE | 21 | Consolidate to docs/ only |
| ARCHIVE | 18 | Move to docs/archive/ |
| DELETE | 3 | Remove (truly obsolete) |

**Total Files Found:** 50 .md files across repo

---

## Category: KEEP (Active, Authoritative)

These files stay in their current location. They are the source of truth.

| File | Location | Reason |
|------|----------|--------|
| `AGENTS.md` | root | AI Agent entry point (referenced by AGENTS.md convention) |
| `README.md` | root | Repo entry point |
| `PLAN_v3-5.md` | root | Current active plan |
| `CHANGELOG.md` | root | Active changelog |
| `engine/README.md` | engine/ | Engine-specific docs |
| `docs/INDEX.md` | docs/ | Documentation index |
| `docs/CHANGELOG_V3-4-6.md` | docs/ | Latest version changelog |

---

## Category: DUPLICATE (Root <-> docs/)

These files exist in both root and docs/. **Action: Keep docs/ version, delete root version.**

| Root File | docs/ File | Decision |
|-----------|------------|----------|
| `agents.md` | `docs/agents.md` | DELETE root (AGENTS.md is canonical) |
| `AI_AGENT_ONBOARDING.md` | `docs/AI_AGENT_ONBOARDING.md` | DELETE root |
| `APEX_INTEGRATION.md` | `docs/APEX_INTEGRATION.md` | DELETE root |
| `CHANGELOG_V3-4-5.md` | `docs/CHANGELOG_V3-4-5.md` | DELETE root, ARCHIVE docs/ copy |
| `DATABASE_REFERENCE.md` | `docs/DATABASE_REFERENCE.md` | DELETE root |
| `DEPLOYMENT_STATUS.md` | `docs/DEPLOYMENT_STATUS.md` | DELETE root |
| `DEVELOPER_HANDOFF.md` | `docs/DEVELOPER_HANDOFF.md` | DELETE root |
| `EXTENDING.md` | `docs/EXTENDING.md` | DELETE root |
| `INDEX.md` | `docs/INDEX.md` | DELETE root (docs/ is canonical) |
| `INFRASTRUCTURE.md` | `docs/INFRASTRUCTURE.md` | DELETE root |
| `KNOWN_ISSUES.md` | `docs/KNOWN_ISSUES.md` | DELETE root |
| `PLAN_V3-4.md` | `docs/PLAN_V3-4.md` | DELETE both, ARCHIVE one |
| `PLAN_V3-4-1.md` | `docs/PLAN_V3-4-1.md` | DELETE both, ARCHIVE one |
| `PLAN_v3-4-2.md` | `docs/PLAN_v3-4-2.md` | DELETE both, ARCHIVE one |
| `PLAN_v3-4-3.md` | `docs/PLAN_v3-4-3.md` | DELETE both, ARCHIVE one |
| `PROJECT_OVERVIEW.md` | `docs/PROJECT_OVERVIEW.md` | DELETE root |
| `QUICKSTART.md` | `docs/QUICKSTART.md` | DELETE root |
| `REFINEMENT.md` | `docs/REFINEMENT.md` | DELETE root |
| `RUNBOOK.md` | `docs/RUNBOOK.md` | DELETE root |
| `UPDATE_REPORT_V3.3.md` | `docs/UPDATE_REPORT_V3.3.md` | DELETE root, ARCHIVE docs/ copy |
| `V4_ROADMAP.md` | `docs/V4_ROADMAP.md` | DELETE root |

---

## Category: ARCHIVE (Historical Reference)

Move to `docs/archive/` for historical reference.

### Already in archive/ (duplicated in root and docs/)

| File | Action |
|------|--------|
| `archive/AI_AGENT_STATUS_REPORT.md` | DELETE (keep docs/archive copy) |
| `archive/PHASE4_REPORT.md` | DELETE (keep docs/archive copy) |
| `archive/PLAN_PHASE4.md` | DELETE (keep docs/archive copy) |
| `archive/ROBUSTNESS_UPGRADE.md` | DELETE (keep docs/archive copy) |
| `archive/SESSION_REPORT.md` | DELETE (keep docs/archive copy) |
| `archive/UPDATE_REPORT_V3.2.md` | DELETE (keep docs/archive copy) |
| `archive/UPDATE_REPORT_V3.2.1.md` | DELETE (keep docs/archive copy) |
| `archive/UPDATE_REPORT_V3.2.2.md` | DELETE (keep docs/archive copy) |
| `archive/UPDATE_REPORT_V3.2.3.md` | DELETE (keep docs/archive copy) |
| `archive/UPDATE_REPORT_V3.2.4.md` | DELETE (keep docs/archive copy) |
| `archive/UPDATE_REPORT_V3.2.5.md` | DELETE (keep docs/archive copy) |

### Move to archive/

| File | Reason |
|------|--------|
| `PLAN_V3-4.md` | Superseded by V3.5 |
| `PLAN_V3-4-1.md` | Superseded by V3.5 |
| `PLAN_v3-4-2.md` | Superseded by V3.5 |
| `PLAN_v3-4-3.md` | Superseded by V3.5 |
| `CHANGELOG_V3-4-5.md` | Historical |
| `UPDATE_REPORT_V3.3.md` | Historical |
| `AI_AGENT_PROMPT.md` | Superseded by AGENTS.md |

---

## Category: DELETE (Obsolete)

These files add no value and should be removed entirely.

| File | Reason |
|------|--------|
| `agents.md` (lowercase) | Duplicate of AGENTS.md |
| Root `archive/` directory | Duplicate of docs/archive/ |
| Sync conflict files | Temp files from syncthing |

---

## Target Structure (Post-Cleanup)

```
ralph-trades-v3/
  AGENTS.md              <- AI Agent entry point
  README.md              <- Repo entry point  
  PLAN_v3-5.md           <- Current plan
  CHANGELOG.md           <- Active changelog
  
  docs/
    INDEX.md             <- Documentation index
    QUICKSTART.md
    APEX_INTEGRATION.md
    DATABASE_REFERENCE.md
    INFRASTRUCTURE.md
    RUNBOOK.md
    DEVELOPER_HANDOFF.md
    EXTENDING.md
    PROJECT_OVERVIEW.md
    KNOWN_ISSUES.md
    V4_ROADMAP.md
    CHANGELOG_V3-4-6.md
    
    archive/
      plans/
        PLAN_V3-4.md
        PLAN_V3-4-1.md
        PLAN_v3-4-2.md
        PLAN_v3-4-3.md
        PLAN_PHASE4.md
      reports/
        UPDATE_REPORT_V3.2.md
        UPDATE_REPORT_V3.2.1.md
        ... (all v3.2.x reports)
        UPDATE_REPORT_V3.3.md
        CHANGELOG_V3-4-5.md
        AI_AGENT_STATUS_REPORT.md
        PHASE4_REPORT.md
        SESSION_REPORT.md
      legacy/
        AI_AGENT_ONBOARDING.md
        AI_AGENT_PROMPT.md
        ROBUSTNESS_UPGRADE.md
        DEPLOYMENT_STATUS.md
        REFINEMENT.md
  
  engine/
    README.md            <- Engine-specific docs
```

---

## Implementation Script

See: `scripts/cleanup_docs.sh`

```bash
# Run with: bash scripts/cleanup_docs.sh
# Safe mode (preview): bash scripts/cleanup_docs.sh --dry-run
```

---

## Next Steps

1. [x] Create audit document
2. [x] Create cleanup script
3. [ ] Run cleanup script
4. [ ] Update AGENTS.md with V3.5 info
5. [ ] Commit: `docs: [D3] execute documentation cleanup`
