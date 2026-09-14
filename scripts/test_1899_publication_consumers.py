"""Static proof that non-producer score readers use the #1899 current view."""
from pathlib import Path
import re


ROOT = Path(__file__).resolve().parent.parent
CONSUMERS = (
    ROOT / "scripts/run_bulenox_backtest_variant.py",
    ROOT / "scripts/firm_score_staleness_watchdog.sh",
)
RAW_READ = re.compile(r"(?:FROM|JOIN)\s+winner_firm_scores\b(?!_current)", re.I)


def test_script_score_readers_have_no_legacy_fallback():
    for path in CONSUMERS:
        source = path.read_text(encoding="utf-8")
        assert "winner_firm_scores_current" in source, path
        assert not RAW_READ.search(source), path


def test_canonical_rank_cli_has_no_database_or_legacy_score_fallback():
    source = (ROOT / "scripts/rank_funded_candidates.py").read_text(encoding="utf-8")
    assert "/api/opportunities" in source
    assert "get_db" not in source
    assert "winner_firm_scores" not in source
    assert not RAW_READ.search(source)


def test_legacy_manual_scorer_is_dry_run_only_before_database_access():
    source = (ROOT / "scripts/score_winners_for_firms.py").read_text(encoding="utf-8")
    gate = source.index("if not args.dry_run:")
    database = source.index("with get_db() as db:", gate)
    assert gate < database
    assert "persisted manual scoring is retired by economic epoch fencing" in source
