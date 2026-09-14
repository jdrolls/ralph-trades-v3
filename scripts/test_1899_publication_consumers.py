"""Static proof that non-producer score readers use the #1899 current view."""
from pathlib import Path
import re


ROOT = Path(__file__).resolve().parent.parent
CONSUMERS = (
    ROOT / "scripts/run_bulenox_backtest_variant.py",
    ROOT / "scripts/rank_funded_candidates.py",
)
RAW_READ = re.compile(r"(?:FROM|JOIN)\s+winner_firm_scores\b(?!_current)", re.I)


def test_script_score_readers_have_no_legacy_fallback():
    for path in CONSUMERS:
        source = path.read_text(encoding="utf-8")
        assert "winner_firm_scores_current" in source, path
        assert not RAW_READ.search(source), path
