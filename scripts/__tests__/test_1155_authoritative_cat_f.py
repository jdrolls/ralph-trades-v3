"""#1155 — Category F/I verdicts are category-derived, never prose-derived.

Run under the engine venv:
    engine/.venv/bin/python -m pytest scripts/__tests__/test_1155_authoritative_cat_f.py -q
"""
import datetime
import importlib.util
import os
import sys

_HERE = os.path.dirname(__file__)
_SCRIPTS = os.path.abspath(os.path.join(_HERE, ".."))
sys.path.insert(0, _SCRIPTS)
sys.path.insert(0, os.path.abspath(os.path.join(_SCRIPTS, "..", "engine")))

_spec = importlib.util.spec_from_file_location(
    "pma", os.path.join(_SCRIPTS, "post_market_audit.py")
)
pma = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pma)


def _rows(count, start_id, explanation):
    return [
        {"id": strategy_id, "explanation": explanation}
        for strategy_id in range(start_id, start_id + count)
    ]


def test_degraded_rows_do_not_count_as_findings():
    categories = {
        "G_DATA_QUALITY_DEGRADED": _rows(
            25, 1, "F_BUG_PHANTOM_TRADES: 2 live trades with 0 BT"
        ),
        "F_COPY_TRADE_PNL_DIVERGENCE": _rows(6, 26, "real copy-trade divergence"),
        "A_MATCH": _rows(40, 32, "matched"),
    }

    assert pma.summarize_category_rollup(categories)["findings"] == 6


def test_all_degraded_session_has_zero_findings():
    categories = {
        "G_DATA_QUALITY_DEGRADED": _rows(
            43, 1, "F_BUG_PHANTOM_TRADES: 2 live trades with 0 BT"
        )
    }

    assert pma.summarize_category_rollup(categories)["findings"] == 0


def test_real_fbug_still_counts():
    categories = {
        "F_BUG_PHANTOM_TRADES": _rows(1, 1, "2 live trades with 0 BT")
    }

    assert pma.summarize_category_rollup(categories)["findings"] == 1


def test_bt_data_degraded_explanation_carries_visible_prefix():
    source_path = os.path.join(_SCRIPTS, "post_market_audit.py")
    with open(source_path, encoding="utf-8") as source_file:
        source = source_file.read()

    assert (
        'explanation = f"[BT DATA DEGRADED] {divergence_cat}: '
        '{divergence_explanation}; {error}"'
    ) in source
