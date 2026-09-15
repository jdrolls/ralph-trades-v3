import math
import pytest
from src.core.performance_evidence import proxy_score


def test_insufficient_observations_are_distinct_from_observed_losses():
    assert proxy_score(-1272.881, 2141.2437, 19) == 0
    assert proxy_score(-1272.881, 2141.2437, 9) is None
    assert proxy_score(3000, 100, 0) is None
    assert proxy_score(500, 1000, 10) == 10


@pytest.mark.parametrize('profit,drawdown,trades', [
    (math.nan, 1, 10), (1, math.inf, 10), (1, -1, 10),
    (1, 1, -1), (1, 1, 10.5), (1, 1, True),
])
def test_invalid_metrics_cannot_be_successful_scores(profit, drawdown, trades):
    with pytest.raises(ValueError):
        proxy_score(profit, drawdown, trades)
