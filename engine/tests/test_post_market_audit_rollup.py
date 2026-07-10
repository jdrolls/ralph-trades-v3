"""Tests for the acceptable-variance summary rollup (issue #761 Workstream B).

The post-market audit classifies every strategy into exactly one category. The
benign-by-design BT-vs-live difference classes — perfect matches, feed/timing
drift, and live risk/flat-gate suppressions — must fold into ONE
"matched + acceptable variance" subtotal and NEVER increment the findings tally.
These tests pin that contract on the pure ``summarize_category_rollup`` helper and
on the three category frozensets that are its single source of truth.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path


def load_post_market_audit_module():
    repo_root = Path(__file__).resolve().parents[2]
    script_path = repo_root / "scripts" / "post_market_audit.py"
    spec = importlib.util.spec_from_file_location("post_market_audit", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


M = load_post_market_audit_module()


def _cats(**counts):
    """Build a categories dict (cat -> list of N placeholder strategy dicts)."""
    next_id = 1
    out = {}
    for cat, n in counts.items():
        out[cat] = [{"id": i} for i in range(next_id, next_id + n)]
        next_id += n
    return out


def test_benign_feed_drift_folds_into_matched_never_findings():
    # The three issue-#761 named classes: timing/skip drift, extras isolated,
    # executor-faithful flip — all live under B_DATA_SOURCE / B_DATA_SOURCE_DRIFT.
    cats = _cats(B_DATA_SOURCE=3, B_DATA_SOURCE_DRIFT=2)
    r = M.summarize_category_rollup(cats)
    assert r["acceptable_variance"] == 5
    assert r["findings"] == 0
    assert r["needs_review"] == 0


def test_gate_suppression_and_perfect_match_fold_into_matched():
    cats = _cats(
        A_MATCH=4,
        B_COPY_TRADE_VARIANCE=2,
        C_FLAT_GATE=2,
        D_RISK_GATE=3,
        G_DATA_QUALITY=1,
        LIVE_NO_BT=1,
    )
    r = M.summarize_category_rollup(cats)
    assert r["acceptable_variance"] == 13
    assert r["findings"] == 0


def test_real_bugs_and_suppression_divergence_count_as_findings_only():
    cats = _cats(
        F_BUG_PHANTOM_TRADES=1,
        F_BUG_DIRECTION_MISMATCH=2,
        F_BUG_EXTRA_TRADES=1,
        I_SUPPRESSION_DIVERGENCE=1,
    )
    r = M.summarize_category_rollup(cats)
    assert r["findings"] == 5
    assert r["acceptable_variance"] == 0
    assert r["needs_review"] == 0


def test_degraded_and_unknown_are_needs_review_not_findings_not_matched():
    cats = _cats(G_DATA_QUALITY_DEGRADED=2, UNKNOWN=1, ERROR=1)
    r = M.summarize_category_rollup(cats)
    assert r["needs_review"] == 4
    assert r["findings"] == 0
    assert r["acceptable_variance"] == 0


def test_unknown_category_key_is_ignored_never_a_finding():
    # A future/typo'd category key must not silently inflate any bucket.
    cats = _cats(A_MATCH=1, SOME_FUTURE_CATEGORY=9)
    r = M.summarize_category_rollup(cats)
    assert r["acceptable_variance"] == 1
    assert r["findings"] == 0
    assert r["needs_review"] == 0


def test_rollup_dedupes_strategy_ids_with_bucket_precedence():
    cats = {
        "A_MATCH": [{"id": 101}, {"id": 102}, {"id": 103}],
        "B_COPY_TRADE_VARIANCE": [{"id": 101}, {"id": 104}],
        "F_COPY_TRADE_PNL_DIVERGENCE": [{"id": 101}, {"id": 105}],
        "G_DATA_QUALITY_DEGRADED": [{"id": 102}, {"id": 106}],
        "SOME_FUTURE_CATEGORY": [{"id": 107}],
    }

    r = M.summarize_category_rollup(cats)

    assert r == {
        "acceptable_variance": 2,  # 103 and 104
        "findings": 2,            # 101 promoted over A/B, plus 105
        "needs_review": 2,        # 102 promoted over A, plus 106
    }


def test_bucket_frozensets_are_pairwise_disjoint():
    a, f, n = M.ACCEPTABLE_VARIANCE_CATS, M.FINDING_CATS, M.NEEDS_REVIEW_CATS
    assert a & f == frozenset()
    assert a & n == frozenset()
    assert f & n == frozenset()


def test_category_roster_contract_lists_current_18_categories():
    assert M.CATEGORY_ROSTER == (
        "A_MATCH",
        "B_COPY_TRADE_VARIANCE",
        "B_DATA_SOURCE",
        "B_DATA_SOURCE_DRIFT",
        "C_FLAT_GATE",
        "D_RISK_GATE",
        "E_DEDUP",
        "F_COPY_TRADE_PNL_DIVERGENCE",
        "F_BUG_PHANTOM_TRADES",
        "F_BUG_DIRECTION_MISMATCH",
        "F_BUG_EXTRA_TRADES",
        "G_DATA_QUALITY",
        "G_DATA_QUALITY_DEGRADED",
        "H_PARAMETER_RACE",
        "I_SUPPRESSION_DIVERGENCE",
        "LIVE_NO_BT",
        "UNKNOWN",
        "ERROR",
    )


def test_buckets_cover_the_full_category_roster():
    # Guards against a future category being added to main()'s all_cats roster
    # without a bucket assignment — which would silently drop it from every subtotal.
    roster = set(M.CATEGORY_ROSTER)
    union = M.ACCEPTABLE_VARIANCE_CATS | M.FINDING_CATS | M.NEEDS_REVIEW_CATS
    assert union == roster, f"unbucketed: {roster ^ union}"


def test_empty_categories_yield_zero_subtotals():
    r = M.summarize_category_rollup({})
    assert r == {"acceptable_variance": 0, "findings": 0, "needs_review": 0}
