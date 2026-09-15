from datetime import datetime, timedelta, timezone

import pytest

from discovery_policy_comparison import compare


def row(i, decision, *, prior=.8, outcome_pass=True, end=None, **kw):
    end = end or (decision + timedelta(days=30))
    f = {"prior_pass5_probability": prior, "total_pass_rate": .8, "failure_upper_bound": .1,
         "recent_net": 100., "trades": 20, "max_drawdown": 900., "nonoverlap_blocks": 2}
    f.update(kw)
    return {"id": str(i), "decision_at": decision.isoformat(), "features_known_at_decision": f,
            "outcome": {"pass5": outcome_pass, "failure": not outcome_pass, "expired": False,
                         "max_drawdown": f["max_drawdown"], "outcome_end": end.isoformat()}}


def test_future_outcome_changes_do_not_change_selection():
    d = datetime(2026, 1, 1, tzinfo=timezone.utc)
    cal = [row(1, d, outcome_pass=True), row(2, d, prior=.7, outcome_pass=False)]
    hold = [row(3, datetime(2026, 4, 1, tzinfo=timezone.utc), prior=.9)]
    a = compare(cal, hold)
    cal[0]["outcome"]["pass5"] = False
    cal[0]["outcome"]["failure"] = True
    b = compare(cal, hold)
    assert a["holdout"]["selected_ids"] == b["holdout"]["selected_ids"]


def test_embargo_rejects_overlapping_outcome_window():
    d = datetime(2026, 1, 1, tzinfo=timezone.utc)
    with pytest.raises(ValueError, match="embargo"):
        compare([row(1, d)], [row(2, d + timedelta(days=31))])
