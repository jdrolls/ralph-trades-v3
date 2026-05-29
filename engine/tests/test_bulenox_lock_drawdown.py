"""
Unit + sim-level tests for issue #404 — Bulenox trailing-drawdown LOCKS.

Background
----------
`engine/src/core/firm_configs.py` Bulenox previously carried
`lock_drawdown_after=0` ("never lock"), which models the $2,500 trailing
drawdown as trailing the high-water mark forever. The live Bulenox master
account contradicts this: the account UI (BX-M103090050562, 2026-05-28) shows

    Auto Liquidate Threshold Value : $50,100   (= start + $100, FIXED once locked)
    Safety Threshold Reserve       : $52,600   (= start + trailing_dd + $100,
                                                 the balance at which the floor locks)

So Bulenox's trailing DD LOCKS at start + $100 once balance reaches
start + trailing_dd + $100. Modeling it as trailing-forever inflates PA
blow rates dramatically (measured ~90% vs a corrected ~49% at 1 contract).

Verified meaning of `lock_drawdown_after`
------------------------------------------
It is a DOLLAR-above-start profit threshold. The trailing floor locks at
`start_balance + lock_drawdown_after` once the high-water mark reaches
`start_balance + trailing_drawdown + lock_drawdown_after`. The value the sim
actually consumes is `max_threshold` — the cap on the trailing floor — which
the legacy `run_sim_numba` / `run_sim_batch_numba` honor directly:

    if new_threshold > max_threshold:
        new_threshold = max_threshold

For Bulenox 50K: lock_drawdown_after=100 -> max_threshold = 50000 + 100 = $50,100,
matching the live Auto Liquidate Threshold exactly.

Scope: this test is strictly Bulenox per issue #404. Other firms (e.g. goat,
flagged in #404 for audit) are out of scope here.
"""

import numpy as np

from src.core.apex import run_sim_numba
from src.core.firm_configs import BULENOX_ACCOUNTS, get_firm_config


def test_bulenox_50k_lock_drawdown_after_is_100():
    """Bulenox 50K floor must lock at start + $100 (Auto Liquidate $50,100)."""
    cfg = BULENOX_ACCOUNTS[50000]
    assert cfg.lock_drawdown_after == 100, (
        "Bulenox 50K must lock its trailing DD at start+$100; "
        "0 (never lock) inflates PA blow rates (#404)."
    )
    # The locked floor (max_threshold) the sim consumes = start + $100 = $50,100.
    assert cfg.account_size + cfg.lock_drawdown_after == 50100


def test_bulenox_100k_lock_drawdown_after_is_100():
    """Same firm-wide Bulenox rule applies to the 100K (locks at $100,100)."""
    cfg = BULENOX_ACCOUNTS[100000]
    assert cfg.lock_drawdown_after == 100
    assert cfg.account_size + cfg.lock_drawdown_after == 100100


def test_bulenox_50k_resolves_through_get_firm_config():
    """The public resolver returns the corrected value too."""
    cfg = get_firm_config("bulenox", 50000)
    assert cfg.firm_name == "bulenox"
    assert cfg.lock_drawdown_after == 100


def _bulenox_50k_sim_args(profits, mode):
    """Build run_sim_numba args for a Bulenox 50K account.

    max_threshold encodes the LOCKED floor: start + lock_drawdown_after.
    """
    cfg = BULENOX_ACCOUNTS[50000]
    start_balance = float(cfg.account_size)
    max_threshold = start_balance + float(cfg.lock_drawdown_after)  # $50,100
    profits = np.asarray(profits, dtype=np.float64)
    # one trade per calendar day, sequential
    dates = np.arange(1, len(profits) + 1, dtype=np.float64)
    mae = np.zeros_like(profits)  # no intra-trade excursion
    return dict(
        profits=profits,
        dates=dates,
        mae=mae,
        start_balance=start_balance,
        target_profit=float(cfg.profit_target),
        trailing_dist=float(cfg.trailing_drawdown),
        max_threshold=max_threshold,
        min_days=1,
        consistency_rule=False,
        mode=mode,
    )


def test_bulenox_floor_locks_at_50100_does_not_trail_past_it():
    """
    Drive the balance well above $52,600 (so under trail-forever the floor
    would climb above $50,100), then drop back toward $50,100. With the floor
    LOCKED at $50,100 the account must SURVIVE; under trail-forever it would
    have blown.

    Sequence (start $50,000):
      +$4,000 -> $54,000  (HWM; trail-forever floor would be $51,500)
      -$3,800 -> $50,200  (above locked $50,100 -> survives;
                           trail-forever floor $51,500 -> would BLOW)
    """
    args = _bulenox_50k_sim_args([4000.0, -3800.0], mode=1)  # survival mode
    success, _duration, total_profit = run_sim_numba(**args)

    # Locked floor at $50,100: ending balance $50,200 > floor -> survived & green.
    assert success == 1.0, (
        "With the floor LOCKED at $50,100 the account ($50,200 ending) must "
        "survive; a trail-forever floor ($51,500) would have blown it."
    )
    assert total_profit == 200.0


def test_bulenox_trail_forever_would_have_blown_same_path():
    """
    Control: feed the SAME path but with max_threshold left uncapped
    (trail-forever, the old lock_drawdown_after=0 behavior). The floor climbs
    to $51,500 and the $50,200 dip blows the account — proving the lock is what
    changes the outcome.
    """
    args = _bulenox_50k_sim_args([4000.0, -3800.0], mode=1)
    # Emulate the OLD behavior: no effective cap on the trailing floor.
    args["max_threshold"] = 1e12
    success, _duration, _total_profit = run_sim_numba(**args)

    assert success == 0.0, (
        "Trail-forever floor ($51,500) must blow on the $50,200 dip — this is "
        "the inflated-blow-rate behavior #404 removes for Bulenox."
    )
