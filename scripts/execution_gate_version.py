#!/usr/bin/env python3
"""Gate-generation identity for persisted execution-fidelity verdicts (issue #1544).

WHY THIS MODULE EXISTS
----------------------
`live_strategies.execution_status` persists forever; the EVIDENCE that produced it
expires out of the scorer's staleness window. A seat demoted to `exec_failed` by a gate
that was later found defective or recalibrated therefore stays demoted with nothing to
re-open it (#1544). To decide "was this verdict written by a gate we still believe in?"
you need the verdict's GATE GENERATION, and until #1544 nothing recorded it.

Two answers live here, in priority order:

1. `EXECUTION_GATE_VERSION` — the stamp `execution_verify.py` writes on every verdict it
   persists (`live_strategies.execution_gate_version`). EXACT, and the only signal that can
   see a WITHIN-family recalibration (e.g. #1543 re-centring the fill-delta tail, #1526's
   direction-aware basis). Only covers verdicts written after the stamp shipped.
2. `classify_gate_generation(fail_reason)` — a closed-set classification of the persisted
   reason PROSE against the reason shapes the current scorer can still emit. This is the
   backfill path for the ~74 verdicts that predate the stamp. It sees a GENERATION change
   (a gate that no longer exists at all) and CANNOT see a within-family recalibration.

Keep (1) authoritative and (2) a fallback. Reason prose is evidence, not a schema.

BUMPING `EXECUTION_GATE_VERSION`
-------------------------------
Bump it whenever the set of conditions that can produce `exec_failed` changes: a gate
added or removed, a floor/threshold/multiplier recalibrated, or the basis/centre a gate
measures against redefined. A bump makes every verdict written under the old value a
re-score candidate for `execution_verdict_rescore.py`, so it is the deliberate,
auditable way to say "verdicts written before this are no longer trustworthy".

Do NOT bump it for a change that cannot alter a verdict (a log line, a diagnostic field,
a refactor). A gratuitous bump makes the whole persisted fleet a candidate.

CURRENT GATE SET (the only `exec_failed` reasons the scorer can emit today)
--------------------------------------------------------------------------
`execution_verify.decide_execution_verdict` returns exec_failed from exactly three sites:
  * `exec_failed: median {entry,exit} fill delta ...`  — median signed per-leg fill delta
  * `exec_failed: {entry,exit} fill-delta p95 ...`     — #1174/#1178 tail guard
  * `exec_failed: bracket-flip direction skew ...`     — #1524 bracket-flip skew
Anything else persisted on a seat was written by a gate that no longer exists: the
pre-#1174 t1_rate tick-band gate and the #736 realized-P&L gates were REMOVED (see the
`# and the legacy t1_rate tick-band gate are REMOVED` comment in execution_verify.py).

This module is stdlib-only ON PURPOSE: `execution_verify.py` is a heavy multi-worker
scorer, and the re-score tool, the migration test, and the unit tests must be able to
read the gate identity without importing it.
"""

from __future__ import annotations

import re
from typing import Dict, List

# ── The stamp ────────────────────────────────────────────────────────────────────────
# Read the bump rules above before changing this. Dated tag + the issue whose gate change
# it records, so `git log -S` finds the diff that justified the value.
EXECUTION_GATE_VERSION = "2026-08-09.fill-delta-centred.1543"

# ── Generation labels ────────────────────────────────────────────────────────────────
GEN_CURRENT = "current"
GEN_LEGACY_T1_RATE = "legacy-t1-rate"
GEN_LEGACY_REALIZED_PNL = "legacy-realized-pnl"
GEN_UNKNOWN = "unknown"

#: Reason shapes the CURRENT gate set can emit. A verdict matching one of these was
#: produced by a gate that still exists, so prose alone cannot call it superseded —
#: only an `execution_gate_version` mismatch can (a within-family recalibration).
CURRENT_REASON_PATTERNS: Dict[str, re.Pattern] = {
    "median-fill-delta": re.compile(r"median\s+(entry|exit)\s+fill\s+delta", re.I),
    "p95-fill-delta": re.compile(r"(entry|exit)\s+fill-delta\s+p95", re.I),
    "bracket-flip-skew": re.compile(r"bracket-flip\s+direction\s+skew", re.I),
}

#: Reason shapes only a REMOVED gate could have written. Each entry names the gate
#: generation that emitted it; matching one is positive evidence that the verdict is
#: unreachable by any future scorer run and can never be re-earned or re-refuted.
SUPERSEDED_REASON_PATTERNS: Dict[str, re.Pattern] = {
    # Pre-#1174: `exec_failed: T1 rate 0.870 below threshold 0.900`. t1_rate is a recorded
    # diagnostic now; no code path turns it into a verdict.
    GEN_LEGACY_T1_RATE: re.compile(r"\bT1\s+rate\s+[0-9.]+\s+below\s+threshold", re.I),
    # #736 realized-P&L gates, removed by #1174 as a winner's-curse hazard. Two shapes:
    #   `live P&L -123 below 0.70xBT 456 (captured ...)`
    #   `live net P&L -123 <= floor 0.0 over 24 matched trade(s)`
    GEN_LEGACY_REALIZED_PNL: re.compile(
        r"\blive\s+(net\s+)?P&L\s+-?[0-9.]+\s+(below|<=)", re.I
    ),
}


def classify_gate_generation(fail_reason: str | None) -> str:
    """Classify a persisted `fail_reason` into the gate generation that wrote it.

    Returns one of `current`, a `legacy-*` label, or `unknown`.

    `unknown` is NOT "probably legacy" — it is "this prose matches neither the current
    gate vocabulary nor a signature we recognise". Treat it as un-adjudicated: the
    re-score tool refuses to act on it unless explicitly asked, because clearing a
    blocking verdict we cannot attribute is exactly the laundry-cycle failure #1544
    warns about.
    """
    if not fail_reason:
        return GEN_UNKNOWN
    text = str(fail_reason)
    # Superseded signatures are checked FIRST and win ties. A legacy reason cannot contain
    # current-gate prose, but ordering it this way means a future reason that quotes both
    # is attributed to the removed gate (fail toward "needs a human", not "still current").
    for generation, pattern in SUPERSEDED_REASON_PATTERNS.items():
        if pattern.search(text):
            return generation
    for pattern in CURRENT_REASON_PATTERNS.values():
        if pattern.search(text):
            return GEN_CURRENT
    return GEN_UNKNOWN


def superseded_generations() -> List[str]:
    """The generation labels that are, by construction, no longer reachable."""
    return sorted(SUPERSEDED_REASON_PATTERNS.keys())


def is_superseded_generation(generation: str) -> bool:
    return generation in SUPERSEDED_REASON_PATTERNS
