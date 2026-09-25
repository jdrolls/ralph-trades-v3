# Prop Farming Plan — Index

All documents for the Ralph Trades prop farming strategy.

| File                                             | Contents                                                         |
| ------------------------------------------------ | ---------------------------------------------------------------- |
| [01-ANALYSIS.md](01-ANALYSIS.md)                 | Red team analysis, first principles validation, risk matrix      |
| [02-PLAN.md](02-PLAN.md)                         | The 4-phase plan, weekly checklist, strategy selection framework (v1.1 — 2026-04-23) |
| [03-FIRM-COMPARISON.md](03-FIRM-COMPARISON.md)   | Prop firm cost comparison, rules, payout structures              |
| [04-PA-SURVIVAL-DATA.md](04-PA-SURVIVAL-DATA.md) | PA survival rates from Ralph's backtester — the key validation   |
| [05-DASHBOARD-SPEC.md](05-DASHBOARD-SPEC.md)     | Dashboard requirements for prop farm tracking                    |
| [06-FIRM-SCORING-PRD.md](06-FIRM-SCORING-PRD.md) | PRD for automated nightly firm-scoring + staleness detection     |
| [07-ADD-NEW-FIRM-RUNBOOK.md](07-ADD-NEW-FIRM-RUNBOOK.md) | Repeatable checklist for adding a new prop firm           |
| [08-FLYWHEEL-POLICY.md](08-FLYWHEEL-POLICY.md)   | Per-firm withdrawal policy (Apex/Tradeify/MFFU/Lucid) — 2026-04-23 |
| [09-FIRM-VERIFICATION-GATE.md](09-FIRM-VERIFICATION-GATE.md) | Binary criterion for trusting a firm with scaled capital — 2026-04-23 |
| [10-FIRM-EXPANSION-RESEARCH.md](10-FIRM-EXPANSION-RESEARCH.md) | Browser-verified research on 12 candidate firms — 2026-04-23 |
| [19-ACTIVATION-CONTRACT.md](19-ACTIVATION-CONTRACT.md) | Owner-directed activation doctrine (#2022): configured execution, diagnostic-only internal vetoes, and rollout proof requirements |
| [16-INSTRUMENT-AVAILABILITY-MATRIX.md](16-INSTRUMENT-AVAILABILITY-MATRIX.md) | Per-firm tradable/payout instrument matrix (#698) — generated from `engine/src/core/firm_instrument_matrix.py`, drift-tested — 2026-06-20 |

## Evidence-velocity shadow gate (#1099)

The read-only shadow gate evaluates persisted allocator plans and requires three distinct completed NY RTH sessions with at least one clean, fresh, unapplied `observe` plan each. It validates the plan schema, action/change-cap, and allocation-lane invariants. Weekend and holiday plans collapse onto the most recent completed session after the 16:15 ET settle margin, so reruns cannot inflate session count.

```bash
bun scripts/evidence_velocity_shadow_gate.ts --as-of "$(date -u +%Y-%m-%dT%H:%M:%SZ)" --assert
```

A green verdict is a precondition for bounded-write activation, not activation itself; the evaluator cannot write or arm anything.

**Operational drill documentation:** See [../forward-testing/SHADOW_ROLLOUT_DRILL.md](../forward-testing/SHADOW_ROLLOUT_DRILL.md) for the complete three-session shadow rollout evidence template and staged activation drill runbook (#1098 GAP-4).

**Created:** 2026-04-12
**Last updated:** 2026-04-23 (added docs 08–10, flywheel policy + verification gate + firm expansion research)
**Status:** v1.1 — flywheel policy in force, 4 firms active (Apex/Tradeify/MFFU/Lucid)
