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
from decimal import Decimal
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


def test_category_roster_contract_lists_current_20_categories():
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
        "G_EXECUTION_OUTCOME_DEGRADED",
        "H_PARAMETER_RACE",
        "I_SUPPRESSION_DIVERGENCE",
        "J_SEAT_NO_LIVE_ACCOUNT",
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


def test_bench_category_f_is_extracted_without_hiding_live_finding():
    categories = {
        "F_BUG_PHANTOM_TRADES": [
            {"id": 1291, "type": "donchian", "instr": "MES.v.0"},
            {"id": 77, "type": "orb", "instr": "ES.v.0"},
        ],
        "A_MATCH": [{"id": 1291}],
    }

    observations = M.extract_bench_fidelity_observations(categories, {1291})

    assert observations == [{
        "id": 1291,
        "type": "donchian",
        "instr": "MES.v.0",
        "original_category": "F_BUG_PHANTOM_TRADES",
    }]
    assert categories["F_BUG_PHANTOM_TRADES"] == [
        {"id": 77, "type": "orb", "instr": "ES.v.0"}
    ]
    # Non-F bench rows stay available to the separate parity/summary lanes.
    assert categories["A_MATCH"] == [{"id": 1291}]
    assert M.summarize_category_rollup(categories) == {
        "acceptable_variance": 1,
        "findings": 1,
        "needs_review": 0,
    }


def test_bench_extraction_is_fail_closed_on_malformed_rows():
    malformed = {"F_BUG_EXTRA_TRADES": [None, {}, {"id": "not-an-int"}]}
    observations = M.extract_bench_fidelity_observations(malformed, {1291})
    assert observations == []
    assert malformed["F_BUG_EXTRA_TRADES"] == [None, {}, {"id": "not-an-int"}]


def test_bench_extraction_keeps_non_bar_integrity_findings_loud():
    non_bar_categories = (
        "F_BUG_PHANTOM_DB_FILL",
        "F_BUG_RACE_FILL_MISS",
        "F_BUG_ACCOUNT_COLLISION",
    )
    categories = {
        category: [{"id": 1291, "explanation": category}]
        for category in non_bar_categories
    }

    observations = M.extract_bench_fidelity_observations(categories, {1291})

    assert observations == []
    for category in non_bar_categories:
        assert categories[category] == [{"id": 1291, "explanation": category}]


def test_bench_copy_parity_is_report_only_not_category_f():
    categories = {
        "F_COPY_TRADE_PNL_DIVERGENCE": [{"id": 1291, "explanation": "copy gap"}],
    }

    observations = M.extract_bench_fidelity_observations(categories, {1291})

    assert [row["original_category"] for row in observations] == [
        "F_COPY_TRADE_PNL_DIVERGENCE"
    ]
    assert categories["F_COPY_TRADE_PNL_DIVERGENCE"] == []


def test_bench_extraction_rejects_noncanonical_strategy_ids():
    rows = [{"id": True}, {"id": 1291.9}, {"id": Decimal("1291.0")}]
    categories = {"F_BUG_PHANTOM_TRADES": list(rows)}
    assert M.extract_bench_fidelity_observations(categories, {1, 1291}) == []
    assert categories["F_BUG_PHANTOM_TRADES"] == rows


def test_nt_findings_split_bench_only_but_keep_mixed_and_malformed_loud():
    bench_only = {"kind": "F_BUG_PHANTOM_DB_FILL", "strategy_id": 1291}
    all_bench_collision = {
        "kind": "F_BUG_ACCOUNT_COLLISION", "strategy_ids": [1291, 1292]
    }
    mixed_collision = {
        "kind": "F_BUG_ACCOUNT_COLLISION", "strategy_ids": [1291, 77]
    }
    malformed = {"kind": "F_BUG_RACE_FILL_MISS", "strategy_id": 1291.9}
    degraded = {"kind": "G_NT_PERSISTENCE_RECONCILIATION_DEGRADED"}

    alerting, observations = M.partition_bench_nt_findings(
        [bench_only, all_bench_collision, mixed_collision, malformed, degraded],
        {1291, 1292},
    )

    assert observations == [bench_only, all_bench_collision]
    assert alerting == [mixed_collision, malformed, degraded]


def test_copy_findings_exclude_bench_but_keep_unresolved_identity_loud():
    bench = {
        "kind": "F_COPY_TRADE_PNL_DIVERGENCE", "live_strategy_id": 1291
    }
    live = {"kind": "F_COPY_TRADE_PNL_DIVERGENCE", "live_strategy_id": 77}
    malformed = {
        "kind": "F_COPY_TRADE_PNL_DIVERGENCE", "live_strategy_id": 1291.9
    }
    variance = {"kind": "B_COPY_TRADE_VARIANCE", "live_strategy_id": 77}

    assert M.filter_alerting_copy_trade_findings(
        [bench, live, malformed, variance], {1291}
    ) == [live, malformed]


def test_bench_copy_renderer_is_explicitly_non_alerting(capsys):
    bench = {
        "kind": "F_COPY_TRADE_PNL_DIVERGENCE",
        "live_strategy_id": 1291,
        "source_account": "SimRalph-23",
        "mirror_account": "APEX-TEST",
        "diff": -12.5,
    }
    report_records, observations = M.partition_bench_copy_trade_records(
        [bench], {1291}
    )

    M.print_copy_trade_parity(report_records)
    M.print_bench_copy_trade_observations(observations)
    output = capsys.readouterr().out

    assert "⚠" not in output
    assert "[F_COPY_TRADE_PNL_DIVERGENCE]" not in output
    assert "Bench copy-parity observations (non-alerting): 1" in output
    assert "bench copy observation: sid=1291" in output


def test_bench_extraction_cannot_erase_precollected_source_degradation():
    categories = {
        "F_BUG_PHANTOM_TRADES": [{
            "id": 1291,
            "type": "donchian",
            "instr": "MES.v.0",
            "live_bar_source_degraded": True,
            "live_bar_source_error": "capture_before_bar_completed",
        }],
    }

    degraded = M.collect_live_bar_source_degradation(categories)
    observations = M.extract_bench_fidelity_observations(categories, {1291})

    assert [row["id"] for row in degraded] == [1291]
    assert [row["id"] for row in observations] == [1291]
    assert categories["F_BUG_PHANTOM_TRADES"] == []
    marker = M._format_live_bar_degraded_marker(degraded)
    assert "AUDIT_LIVE_BAR_DEGRADED=true" in marker
    assert "strategies=[1291]" in marker
