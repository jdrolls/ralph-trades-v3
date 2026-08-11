"""#1544 — gate-generation classification and re-score selection, without a database.

The container test (`execution_verdict_rescore.test.sh`) proves the WRITES are legal and
bounded. This file pins the DECISION that precedes them: which persisted verdict counts as
"written by a gate we no longer believe in".

Three things are asserted, and each of them is a way the re-score path could go quietly
wrong rather than loudly wrong:

1. Every reason shape actually present on the production fleet classifies to the right
   gate generation. The corpus below is verbatim from a 2026-08-10 read of ralph-live's 74
   persisted exec_failed rows, so a classifier change that stops recognising the removed
   t1_rate / realized-P&L gates fails here rather than silently un-selecting 23 seats.
2. Selection refuses what it cannot attribute. An `unknown` generation is never a candidate
   without `--include-unknown`, and a current-generation verdict is never a candidate under
   the default trigger. Clearing a blocking verdict we cannot attribute is not a fix, it is
   the laundry cycle.
3. The migration's SQL backfill and the Python classifier agree on the same corpus. They
   are two implementations of one rule; if they diverge, half the fleet is classified one
   way at backfill time and the other way at selection time, and nothing would say so.

Run:  python3 -m pytest scripts/__tests__/test_execution_verdict_rescore.py -q
"""

from __future__ import annotations

import os
import re
import sys

import pytest

_HERE = os.path.dirname(__file__)
_SCRIPTS = os.path.abspath(os.path.join(_HERE, ".."))
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

from execution_gate_version import (  # noqa: E402
    EXECUTION_GATE_VERSION,
    GEN_CURRENT,
    GEN_LEGACY_REALIZED_PNL,
    GEN_LEGACY_T1_RATE,
    GEN_UNKNOWN,
    classify_gate_generation,
    is_superseded_generation,
)
from execution_verdict_rescore import is_candidate, resolve_generation  # noqa: E402

MIGRATION = os.path.join(_SCRIPTS, "migrate_2026-08-10_1544_gate_version_rescore.sql")

# Verbatim shapes from ralph-live, 2026-08-10 (74 persisted exec_failed rows, 62 disabled).
PRODUCTION_CORPUS = [
    # ── removed gates: the pre-#1174 t1_rate tick-band gate ──
    ("exec_failed: T1 rate 0.870 below threshold 0.900", GEN_LEGACY_T1_RATE),
    ("exec_failed: T1 rate 0.360 below threshold 0.900", GEN_LEGACY_T1_RATE),
    # ── removed gates: the #736 realized-P&L gates ──
    ("exec_failed: live P&L -412.50 below 0.70xBT 980.00 (captured -42% of modeled edge "
     "over 24 matched; t1_rate 0.750, T2 3 diag)", GEN_LEGACY_REALIZED_PNL),
    ("exec_failed: live net P&L -118.00 <= floor 0.0 over 21 matched trade(s) "
     "(t1_rate 0.810, T2 2 diag)", GEN_LEGACY_REALIZED_PNL),
    # ── gates that still exist ──
    ("exec_failed: entry fill-delta p95 107.15 ticks exceeds 4.0x band (32.0) over 63 "
     "matched trade(s) — fat adverse slippage tail (P&L-orthogonal fidelity; median entry "
     "-2t exit -1t)", GEN_CURRENT),
    ("exec_failed: median exit fill delta -8.97 ticks exceeds +/-8.00 band over 25 matched "
     "trade(s) — consistent favorable fill drift", GEN_CURRENT),
    ("exec_failed: bracket-flip direction skew 0.91 over 33 flip(s)", GEN_CURRENT),
]


@pytest.mark.parametrize("reason,expected", PRODUCTION_CORPUS)
def test_production_reasons_classify_to_their_gate(reason, expected):
    assert classify_gate_generation(reason) == expected


def test_removed_gates_are_superseded_and_current_is_not():
    assert is_superseded_generation(GEN_LEGACY_T1_RATE)
    assert is_superseded_generation(GEN_LEGACY_REALIZED_PNL)
    assert not is_superseded_generation(GEN_CURRENT)


def test_unrecognised_and_missing_reasons_are_unknown_not_legacy():
    """`unknown` must never mean "probably safe to clear"."""
    assert classify_gate_generation(None) == GEN_UNKNOWN
    assert classify_gate_generation("") == GEN_UNKNOWN
    assert classify_gate_generation("exec_failed: something nobody wrote down") == GEN_UNKNOWN


def test_a_real_scorer_stamp_beats_the_prose():
    """The stamp is exact; prose is the pre-stamp fallback."""
    current_prose = PRODUCTION_CORPUS[-1][0]
    assert resolve_generation(EXECUTION_GATE_VERSION, current_prose) == "current"
    # A stamp from an older gate version is NOT 'current', even when the prose still looks
    # like a current-family reason — this is the within-family recalibration prose cannot see.
    assert resolve_generation("2026-06-01.older-gate", current_prose) == "stamped:2026-06-01.older-gate"
    # A pre-stamp backfill value defers to the prose classification.
    assert resolve_generation("pre-stamp:legacy-t1-rate",
                              PRODUCTION_CORPUS[0][0]) == GEN_LEGACY_T1_RATE


def test_default_trigger_selects_only_removed_gates():
    selected, why = is_candidate(GEN_LEGACY_T1_RATE, "pre-stamp:legacy-t1-rate",
                                 "superseded-gate", include_unknown=False)
    assert selected and "gate removed" in why

    selected, why = is_candidate(GEN_CURRENT, EXECUTION_GATE_VERSION,
                                 "superseded-gate", include_unknown=False)
    assert not selected


def test_unknown_generation_is_refused_unless_explicitly_included():
    selected, why = is_candidate(GEN_UNKNOWN, None, "superseded-gate", include_unknown=False)
    assert not selected and "--include-unknown" in why
    # Even under the wider trigger: an unattributable verdict is not auto-cleared.
    selected, _ = is_candidate(GEN_UNKNOWN, None, "version-mismatch", include_unknown=False)
    assert not selected
    selected, _ = is_candidate(GEN_UNKNOWN, None, "superseded-gate", include_unknown=True)
    assert selected


def test_version_mismatch_trigger_catches_a_within_family_recalibration():
    """The case prose CANNOT see: a fill-delta verdict from before #1543 re-centred the tail."""
    stamp = "2026-06-01.older-gate"
    generation = resolve_generation(stamp, PRODUCTION_CORPUS[-1][0])
    assert not is_candidate(generation, stamp, "superseded-gate", False)[0]
    selected, why = is_candidate(generation, stamp, "version-mismatch", False)
    assert selected and EXECUTION_GATE_VERSION in why


def test_version_mismatch_selects_a_pre_stamp_current_family_row():
    """The backfill's honesty has to actually pay off.

    A pre-#1544 verdict whose prose looks like a current-gate reason is stamped
    `pre-stamp:current-family`, NOT the current version — precisely so the wider trigger can
    still reach it. Its generation resolves to `current`, so this asserts that the
    version-mismatch branch is evaluated for current-generation rows rather than falling
    through to the default refusal. (Raised as a coverage gap by the round-2 cross-vendor
    review of PR #1550, which read the control flow as falling through; it does not, and
    this test is what makes that non-negotiable.)
    """
    current_prose = PRODUCTION_CORPUS[-1][0]
    stamp = "pre-stamp:current-family"
    generation = resolve_generation(stamp, current_prose)
    assert generation == GEN_CURRENT
    assert not is_candidate(generation, stamp, "superseded-gate", False)[0]
    selected, why = is_candidate(generation, stamp, "version-mismatch", False)
    assert selected, "a pre-stamp current-family row must be reachable by version-mismatch"
    assert stamp in why and EXECUTION_GATE_VERSION in why


def test_version_mismatch_leaves_a_genuinely_current_verdict_alone():
    """The wider trigger is still a trigger, not a select-all."""
    selected, why = is_candidate(GEN_CURRENT, EXECUTION_GATE_VERSION, "version-mismatch", False)
    assert not selected and why == "current gate version"


def _sql_backfill_rules():
    """Extract the migration's CASE arms as (python-regex, stamp) pairs, in SQL order."""
    with open(MIGRATION, encoding="utf-8") as handle:
        sql = handle.read()
    body = sql.split("SET execution_gate_version = CASE", 1)[1].split("END", 1)[0]
    rules = []
    pattern = None
    for raw in body.splitlines():
        line = raw.strip()
        found = re.findall(r"~\*\s*'([^']+)'", line)
        if found:
            alternatives = [f.replace("[[:space:]]", r"\s") for f in found]
            joined = "|".join(f"(?:{alt})" for alt in alternatives)
            pattern = f"(?:{pattern})|(?:{joined})" if pattern else joined
        match = re.search(r"THEN\s+'([^']+)'", line)
        if match and pattern:
            rules.append((re.compile(pattern, re.I), match.group(1)))
            pattern = None
    return rules


def _sql_classify(reason):
    for compiled, stamp in _sql_backfill_rules():
        if compiled.search(reason):
            return stamp
    return "pre-stamp:unknown"


def test_migration_backfill_extraction_found_every_arm():
    """Guard the guard: a parse that silently found nothing would make the parity test vacuous."""
    stamps = [stamp for _, stamp in _sql_backfill_rules()]
    assert stamps == [
        "pre-stamp:legacy-realized-pnl",
        "pre-stamp:legacy-t1-rate",
        "pre-stamp:current-family",
    ], stamps


@pytest.mark.parametrize("reason,expected", PRODUCTION_CORPUS)
def test_sql_backfill_and_python_classifier_agree(reason, expected):
    """Two implementations of one rule. Divergence would split the fleet's classification."""
    expected_stamp = {
        GEN_LEGACY_T1_RATE: "pre-stamp:legacy-t1-rate",
        GEN_LEGACY_REALIZED_PNL: "pre-stamp:legacy-realized-pnl",
        GEN_CURRENT: "pre-stamp:current-family",
    }[expected]
    assert _sql_classify(reason) == expected_stamp


def test_sql_backfill_never_claims_the_current_gate_version():
    """A pre-stamp row must not be stamped as if the scorer wrote it under today's gate.

    Doing so would make the row un-selectable by the version-mismatch trigger forever —
    the exact permanent block #1544 exists to remove.
    """
    with open(MIGRATION, encoding="utf-8") as handle:
        sql = handle.read()
    assert EXECUTION_GATE_VERSION not in sql
    for _, stamp in _sql_backfill_rules():
        assert stamp.startswith("pre-stamp:")
