"""Regression pins for the shared subtractive copier-fill vocabulary (#1371)."""

from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path

_MODULE = Path(__file__).resolve().parents[2] / "scripts" / "copier_fill_classes.py"
_SPEC = importlib.util.spec_from_file_location("copier_fill_classes", _MODULE)
assert _SPEC is not None and _SPEC.loader is not None
classes = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = classes
_SPEC.loader.exec_module(classes)


class CopierFillClassesTests(unittest.TestCase):
    def test_master_predicate_is_null_safe_and_subtractive(self) -> None:
        predicate = classes.master_fill_predicate()
        self.assertIn("ne.classification IS NULL OR ne.classification NOT IN", predicate)
        for excluded in ("mirror", "copy_path_canary_mirror", "pre_session_test", "possibly_external"):
            self.assertIn(f"'{excluded}'", predicate)
        for master_class in (
            "matched_position_backfill", "matched_order", "matched_position", "partial_fill",
        ):
            self.assertNotIn(master_class, predicate)

    def test_backfill_is_not_excluded_from_master_fills(self) -> None:
        self.assertNotIn("matched_position_backfill", classes.NON_MASTER_FILL_CLASSIFICATIONS)

    def test_quoted_classification_is_rejected_by_sql_literal_helper(self) -> None:
        with self.assertRaises(ValueError):
            classes._quoted_literals(("unsafe'class",))


if __name__ == "__main__":
    unittest.main()
