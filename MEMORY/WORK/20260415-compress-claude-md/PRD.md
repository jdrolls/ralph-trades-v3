---
task: Compress CLAUDE.md by moving fixed-bug gotchas to KNOWN_ISSUES.md
slug: 20260415-compress-claude-md
effort: Standard
phase: complete
progress: 10/10
mode: algorithm
started: 2026-04-15T00:00:00Z
updated: 2026-04-15T00:00:00Z
---

## Context

CLAUDE.md has grown to 286 lines / 43KB. The Critical Gotchas section (#1–68) has become a full changelog — most entries describe bugs that are now fixed and live in the codebase. This bloats every AI context load.

**Plan:** Keep actionable gotchas (traps that can still be triggered by future changes). Move historical fix records to docs/KNOWN_ISSUES.md. Compress verbose descriptions to 2–3 lines max.

**Anti-criteria:** Do NOT remove active behavioral rules. Do NOT break existing docs structure.

### Risks
- Some "fixed" gotchas contain rules about how code MUST be written going forward — these must stay
- KNOWN_ISSUES.md is 1020 lines — we append, not overwrite

## Criteria

- [ ] ISC-1: CLAUDE.md under 180 lines after compression
- [ ] ISC-2: All gotchas with "FIXED" label moved to KNOWN_ISSUES.md
- [ ] ISC-3: Gotcha #55 (never name variable `signal`) remains in CLAUDE.md
- [ ] ISC-4: Gotcha #38 (INSTRUMENT_CONFIG) remains in CLAUDE.md
- [ ] ISC-5: Gotcha #44 (_QUARTERLY set) remains in CLAUDE.md
- [ ] ISC-6: Gotcha #17 (instrument_id not live_instrument_id) remains in CLAUDE.md
- [ ] ISC-7: Gotchas #1-13 (core operational rules) remain in CLAUDE.md
- [ ] ISC-8: Moved entries appended to KNOWN_ISSUES.md under new section header
- [ ] ISC-9: CLAUDE.md still valid markdown with no broken structure
- [ ] ISC-10: Build commands, Architecture, Key Directories, Deployment sections untouched

## Decisions

**Gotchas to KEEP in CLAUDE.md (actionable traps):**
1, 2, 2a, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 15, 16, 17, 18, 19, 20, 21, 26, 28, 29, 30(self-maintaining), 38, 44, 45(trimmed), 47, 48, 50(trimmed), 51, 52(trimmed), 55, 56, 57, 58, 59, 62, 63, 68

**Gotchas to MOVE to KNOWN_ISSUES.md (historical fixes):**
14(V4.0.6), 22, 23, 25, 27, 30(computed exits), 31, 32, 33, 34, 35, 36, 37, 39, 40, 41, 42, 43, 46, 49, 53, 54, 60, 61, 64, 65, 66, 67

## Verification
