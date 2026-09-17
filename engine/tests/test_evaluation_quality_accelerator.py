"""Differential coverage for the batched timed evaluation replay."""

from datetime import date
import random
from types import SimpleNamespace

import pytest

import src.core.evaluation_quality as quality
from src.core.evaluation_quality import TimedTradePath, evaluate_quality


def _config(drawdown_type: str, daily_loss_limit: float, equality: bool):
    return SimpleNamespace(
        account_size=50_000,
        trailing_drawdown=2_500,
        profit_target=3_000,
        drawdown_type=drawdown_type,
        daily_loss_limit=daily_loss_limit,
        eval_consistency_threshold=0.50,
        eval_consistency_equality_fails=equality,
    )


def _fixture_paths() -> tuple[TimedTradePath, ...]:
    first = date(2025, 1, 2).toordinal()
    rows = []
    for index in range(42):
        day = first + index
        terminal = (
            1_000.0 if index % 7 in {0, 1, 2, 3, 4, 5}
            else -3_000.0 if index % 7 == 6
            else 100.0
        )
        # The alternating large excursion exercises both drawdown and DLL
        # branches while the terminal point remains the verified P&L value.
        middle = -1_100.0 if index % 5 == 0 else -25.0
        rows.append(TimedTradePath(
            session_day=day,
            terminal_profit=terminal,
            path_points=(0.0, middle, terminal),
            entry_session_day=day,
            point_session_days=(day, day, day),
            closed=index % 11 != 0,
        ))
    return tuple(rows)


@pytest.mark.parametrize("drawdown_type", ["intraday", "eod"])
@pytest.mark.parametrize("daily_loss_limit", [0.0, 1_000.0])
@pytest.mark.parametrize("equality", [False, True])
def test_timed_batch_matches_reference_across_rule_branches(
    monkeypatch, drawdown_type, daily_loss_limit, equality,
):
    rows = _fixture_paths()
    decisions = tuple(rows[index].session_day for index in range(0, 42, 2))
    config = _config(drawdown_type, daily_loss_limit, equality)

    monkeypatch.setattr(quality, "_ACCELERATOR_ENABLED", False)
    reference = evaluate_quality(
        rows, decisions, config, data_end_day=rows[-1].session_day,
        horizon_days=10, deadlines=(1, 3, 5, 10),
    )
    monkeypatch.setattr(quality, "_ACCELERATOR_ENABLED", True)
    accelerated = evaluate_quality(
        rows, decisions, config, data_end_day=rows[-1].session_day,
        horizon_days=10, deadlines=(1, 3, 5, 10),
    )
    assert accelerated == reference


def test_timed_batch_preserves_terminal_statuses_and_censoring(monkeypatch):
    rows = _fixture_paths()
    decisions = tuple(rows[index].session_day for index in range(0, 42, 3))
    config = _config("intraday", 0.0, False)
    monkeypatch.setattr(quality, "_ACCELERATOR_ENABLED", True)
    result = evaluate_quality(
        rows, decisions, config, data_end_day=rows[-1].session_day,
        horizon_days=10, deadlines=(1, 3, 10),
    )
    statuses = {item.status for item in result.starts}
    assert {"passed", "failed", "expired", "censored"} <= statuses
    assert len(result.deadlines) == 3


def test_subset_quality_matches_direct_post_discovery_replay(monkeypatch):
    rows = _fixture_paths()
    decisions = tuple(rows[index].session_day for index in range(0, 42, 2))
    forward = decisions[3::2]
    config = _config("eod", 1_000.0, True)
    monkeypatch.setattr(quality, "_ACCELERATOR_ENABLED", True)
    full = evaluate_quality(
        rows, decisions, config, data_end_day=rows[-1].session_day,
        horizon_days=10, deadlines=(1, 3, 5, 10),
    )
    direct = evaluate_quality(
        rows, forward, config, data_end_day=rows[-1].session_day,
        horizon_days=10, deadlines=(1, 3, 5, 10),
    )
    selected = quality.subset_quality(
        full, forward, data_end_day=rows[-1].session_day,
        deadlines=(1, 3, 5, 10),
    )
    assert selected == direct


def test_random_timed_fixtures_match_reference(monkeypatch):
    rng = random.Random(1952)
    first = date(2025, 1, 2).toordinal()
    for _ in range(50):
        rows = []
        current = first
        for index in range(rng.randint(1, 32)):
            current += rng.randint(1, 2)
            day = current
            entry = day - rng.randint(0, min(1, index))
            point_count = rng.randint(2, 12)
            point_days = tuple(sorted(
                [entry + rng.randint(0, day - entry) for _ in range(point_count - 1)]
                + [day]
            ))
            terminal = float(rng.choice((-3_000, -1_000, -100, 100, 500, 1_000, 3_000)))
            points = (0.0,) + tuple(
                float(rng.choice((-500, -100, -10, 10, 100, 500)))
                for _ in range(point_count - 2)
            ) + (terminal,)
            rows.append(TimedTradePath(
                session_day=day, terminal_profit=terminal, path_points=points,
                entry_session_day=entry, point_session_days=point_days,
                closed=rng.choice((True, True, False)),
            ))
        data_end = first + rng.randint(0, 60)
        decisions = tuple(sorted(rng.sample(
            range(first, data_end + 1), rng.randint(1, min(8, data_end - first + 1)),
        )))
        config = _config(
            rng.choice(("intraday", "eod")), rng.choice((0.0, 100.0, 500.0)),
            rng.choice((False, True)),
        )
        horizon = rng.choice((3, 10, 30))
        monkeypatch.setattr(quality, "_ACCELERATOR_ENABLED", False)
        reference = evaluate_quality(
            rows, decisions, config, data_end_day=data_end,
            horizon_days=horizon, deadlines=(1, 3, 10),
        )
        monkeypatch.setattr(quality, "_ACCELERATOR_ENABLED", True)
        accelerated = evaluate_quality(
            rows, decisions, config, data_end_day=data_end,
            horizon_days=horizon, deadlines=(1, 3, 10),
        )
        assert accelerated == reference
